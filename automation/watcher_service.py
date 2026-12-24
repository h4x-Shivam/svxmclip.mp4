"""Continuous YouTube Watcher Service for SupoClip Production Automation.

Features:
- Polls configured YouTube RSS feeds every 600s (configurable)
- Dynamic channel loading from channels.txt without restarting
- Skips active livestreams / incomplete broadcasts
- Submits completed VODs to SupoClip API with HMAC signed headers
- Automated ffprobe Quality Assurance on all generated clips
- Direct Telegram delivery of MP4 files with inline review buttons
- On approval: automated platform publishing with creator attribution
- Atomic persistent tracking in seen.json and decisions.json
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
from dotenv import load_dotenv

from .qa_validator import QAValidator
from .publishing_adapter import PublishingManager, PublishRequest
from .telegram_bot import ClipReviewItem, TelegramBotService

# Load environment
load_dotenv()
load_dotenv(Path(__file__).parent.parent.parent / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("watcher_service")

# Atom namespaces
ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


class WatcherService:
    def __init__(
        self,
        api_url: Optional[str] = None,
        poll_interval: int = 600,
        data_dir: Optional[Path] = None,
    ):
        default_api_url = "http://backend:8000" if os.path.exists("/.dockerenv") else "http://localhost:8000"
        self.api_url = (api_url or os.getenv("SUPOCLIP_API_URL") or default_api_url).rstrip("/")
        self.poll_interval = int(os.getenv("WATCHER_POLL_INTERVAL", poll_interval))
        self.data_dir = data_dir or (Path("/app/data") if os.path.exists("/.dockerenv") else Path(__file__).parent.parent.parent.parent)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.channels_file = self.data_dir / "channels.txt"
        self.seen_file = self.data_dir / "seen.json"
        self.decisions_file = self.data_dir / "decisions.json"
        self.history_file = self.data_dir / "publishing_history.json"

        self.auth_secret = os.getenv("BACKEND_AUTH_SECRET", "").strip()
        if not self.auth_secret:
            logger.warning("BACKEND_AUTH_SECRET is not set; authenticated backend API requests will fail.")
        self.user_id = os.getenv("SUPOCLIP_USER_ID", "watcher_bot").strip()

        # Quality Assurance
        self.qa_validator = QAValidator()

        # Publishing Manager
        self.publishing_manager = PublishingManager(history_file=self.history_file)

        # Telegram Bot
        tg_token = os.getenv("TG_TOKEN", "").strip()
        tg_chat = os.getenv("TG_CHAT", "").strip()
        self.telegram = TelegramBotService(
            token=tg_token,
            chat_id=tg_chat,
            decisions_file=self.decisions_file,
            on_decision_callback=self._handle_user_decision,
        )

        logger.info("WatcherService initialized. Polling interval: %ds. API URL: %s", self.poll_interval, self.api_url)

    def _handle_user_decision(self, action: str, clip_id: str, clip_info: Dict[str, Any]) -> None:
        """Handle inline button callback from Telegram."""
        logger.info("User decision received: '%s' for clip %s", action, clip_id)

        if action == "approve":
            file_path = Path(clip_info.get("file_path", ""))
            request = PublishRequest(
                clip_id=clip_id,
                task_id=clip_info.get("task_id", ""),
                file_path=file_path,
                title=clip_info.get("hook_title", f"Clip {clip_id[:8]}"),
                virality_score=clip_info.get("virality_score", 0),
                duration_seconds=clip_info.get("duration_seconds", 0.0),
                source_url=clip_info.get("source_url", ""),
                channel_name=clip_info.get("channel_name", "Creator"),
            )
            result = self.publishing_manager.publish_approved_clip(request)
            if result.success:
                link_line = f"\nLink: {result.post_url}" if result.post_url else ""
                self.telegram.send_message(
                    f"🚀 <b>Published Successfully!</b>\n\n"
                    f"Clip: <b>{html.escape(request.title)}</b>\n"
                    f"Platform: <code>{result.platform}</code>\n"
                    f"Post ID: <code>{result.post_id}</code>{link_line}"
                )
            else:
                self.telegram.send_message(
                    f"❌ <b>Publishing Failed:</b> {result.error_message}\n"
                    f"Clip ID: <code>{clip_id}</code>"
                )

    def get_auth_headers(self) -> Dict[str, str]:
        """Generate HMAC-SHA256 signed headers for SupoClip backend API."""
        now = str(int(time.time()))
        payload = f"{self.user_id}:{now}".encode("utf-8")
        signature = hmac.new(self.auth_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        return {
            "x-supoclip-user-id": self.user_id,
            "x-supoclip-ts": now,
            "x-supoclip-signature": signature,
            "Content-Type": "application/json",
        }

    def load_channels(self) -> List[str]:
        """Read YouTube channels dynamically from channels.txt."""
        channels: List[str] = []
        if not self.channels_file.exists():
            # Create a template channels.txt
            with open(self.channels_file, "w", encoding="utf-8") as f:
                f.write("# Add YouTube Channel IDs (one per line)\n# Example:\n# UC_x5XG1OV2P6uZZ5FSM9Ttw\n")
            logger.info("Created template channels file at %s", self.channels_file)

        try:
            with open(self.channels_file, "r", encoding="utf-8") as f:
                for line in f:
                    c = line.lstrip("\ufeff").strip()
                    if c and not c.startswith("#"):
                        channels.append(c)
        except Exception as e:
            logger.error("Error reading %s: %s", self.channels_file, e)

        # Environment variable fallback
        env_c = os.getenv("CHANNELS") or os.getenv("YOUTUBE_CHANNELS")
        if env_c:
            for item in env_c.split(","):
                val = item.strip()
                if val and val not in channels:
                    channels.append(val)

        return channels

    def channel_to_feed_url(self, channel_identifier: str) -> str:
        """Convert channel ID or handle to YouTube Atom RSS feed URL."""
        if channel_identifier.startswith("http://") or channel_identifier.startswith("https://"):
            if "feeds/videos.xml" in channel_identifier:
                return channel_identifier

        cid = channel_identifier.strip().lstrip("@")
        if cid.startswith("UC") and len(cid) == 24:
            return f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"

        # Default channel_id parameter
        return f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"

    def load_seen(self) -> Dict[str, Any]:
        """Load seen videos dictionary atomically."""
        if self.seen_file.exists():
            try:
                with open(self.seen_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("Could not read %s: %s", self.seen_file, e)
        return {"processed_ids": [], "videos": {}}

    def save_seen(self, data: Dict[str, Any]) -> None:
        """Atomically persist seen.json."""
        temp = self.seen_file.with_suffix(".tmp")
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            temp.replace(self.seen_file)
        except Exception as e:
            logger.error("Failed to save %s: %s", self.seen_file, e)
            temp.unlink(missing_ok=True)

    def is_live_stream_or_unavailable(self, video_id: str) -> bool:
        """Examine public watch page to detect ongoing live streams or unavailable videos."""
        url = f"https://www.youtube.com/watch?v={video_id}"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        try:
            r = requests.get(url, headers=headers, timeout=12)
            if r.status_code == 404:
                return True
            content = r.text
            if '"isLive":true' in content or '"liveBroadcastDetails"' in content:
                # Active broadcast
                if '"isLiveNow":true' in content or '"isUpcoming":true' in content:
                    return True
        except Exception as e:
            logger.warning("Transient error checking live status for %s: %s", video_id, e)
        return False

    def fetch_channel_videos(self, feed_url: str) -> List[Dict[str, str]]:
        """Fetch video entries from channel RSS feed with yt-dlp fallback."""
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        try:
            r = requests.get(feed_url, headers=headers, timeout=20)
            if r.status_code == 200:
                root = ET.fromstring(r.content)
                author_elem = root.find("atom:author/atom:name", ATOM_NS)
                channel_name = author_elem.text if author_elem is not None and author_elem.text else "Streamer"

                videos = []
                for entry in root.findall("atom:entry", ATOM_NS):
                    vid_elem = entry.find("yt:videoId", ATOM_NS)
                    title_elem = entry.find("atom:title", ATOM_NS)
                    if vid_elem is not None and vid_elem.text:
                        v_id = vid_elem.text.strip()
                        title = title_elem.text.strip() if title_elem is not None and title_elem.text else f"Video {v_id}"
                        videos.append({
                            "id": v_id,
                            "title": title,
                            "url": f"https://www.youtube.com/watch?v={v_id}",
                            "channel_name": channel_name,
                        })
                return videos
            else:
                logger.warning("RSS fetch returned HTTP %d for %s; falling back to yt-dlp flat extraction", r.status_code, feed_url)
        except Exception as e:
            logger.warning("Failed to parse feed %s: %s; falling back to yt-dlp", feed_url, e)

        # Fallback to yt-dlp flat extraction
        try:
            import yt_dlp
            target_url = feed_url
            if "channel_id=" in feed_url:
                cid = feed_url.split("channel_id=")[-1]
                target_url = f"https://www.youtube.com/channel/{cid}/videos"

            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "playlist_items": "1-10",
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
                channel_name = info.get("channel") or info.get("uploader") or "Streamer"
                videos = []
                for item in info.get("entries", []) or []:
                    if item and item.get("id"):
                        videos.append({
                            "id": item["id"],
                            "title": item.get("title", f"Video {item['id']}"),
                            "url": f"https://www.youtube.com/watch?v={item['id']}",
                            "channel_name": channel_name,
                        })
                if videos:
                    logger.info("Successfully fetched %d videos via yt-dlp fallback for %s", len(videos), channel_name)
                return videos
        except Exception as exc:
            logger.error("yt-dlp flat extraction failed for %s: %s", feed_url, exc)
            return []

    def submit_task(self, video_url: str) -> Optional[str]:
        """Submit video to SupoClip API.

        Returns:
            task_id string on success
            "SKIP_PERMANENT" if video should be permanently skipped (too long, unavailable)
            None on transient failure (should retry next cycle)
        """
        endpoint = f"{self.api_url}/tasks/"
        headers = self.get_auth_headers()
        clip_length = os.getenv("CLIP_LENGTH", "auto").strip().lower()
        if clip_length not in ("auto", "short", "medium"):
            clip_length = "auto"
        body = {
            "source": {"url": video_url},
            "output_format": "vertical",
            "clip_length": clip_length,
            "workflow": "highlights",
        }
        try:
            r = requests.post(endpoint, headers=headers, json=body, timeout=30)
            if r.status_code in (200, 201):
                task_id = r.json().get("task_id")
                logger.info("Task created successfully: %s", task_id)
                return task_id
            # Permanent skip conditions — no point retrying these
            detail = {}
            try:
                detail = r.json().get("detail", {})
            except Exception:
                pass
            code = detail.get("code", "") if isinstance(detail, dict) else ""
            if r.status_code == 422 and code in ("VIDEO_TOO_LONG", "YOUTUBE_AGE_RESTRICTED",
                                                  "YOUTUBE_GEO_RESTRICTED", "VIDEO_UNAVAILABLE"):
                logger.warning("Permanently skipping video (HTTP %d %s): %s", r.status_code, code, video_url)
                return "SKIP_PERMANENT"
            logger.error("Failed to create task (HTTP %d): %s", r.status_code, r.text[:300])
        except Exception as e:
            logger.error("Error submitting task: %s", e)
        return None

    def poll_task_to_completion(self, task_id: str, poll_s: int = 15, max_wait_s: int = 3600) -> Optional[Dict[str, Any]]:
        """Poll task until status is completed or error."""
        endpoint = f"{self.api_url}/tasks/{task_id}"
        start = time.time()
        last_progress = None

        logger.info("Monitoring task %s every %ds...", task_id, poll_s)
        while time.time() - start < max_wait_s:
            try:
                headers = self.get_auth_headers()
                r = requests.get(endpoint, headers=headers, timeout=15)
                if r.status_code == 200:
                    task = r.json()
                    status = task.get("status")
                    progress = task.get("progress", 0)
                    msg = task.get("progress_message", "")

                    if progress != last_progress:
                        logger.info("Task %s: %s (%d%%) - %s", task_id, status, progress, msg)
                        last_progress = progress

                    if status == "completed":
                        return task
                    elif status in ("error", "cancelled"):
                        logger.error("Task %s ended with error: %s", task_id, msg)
                        return None
            except Exception as e:
                logger.warning("Transient polling error for %s: %s", task_id, e)

            time.sleep(poll_s)

        logger.error("Task %s timed out after %ds", task_id, max_wait_s)
        return None

    def fetch_task_clips(self, task_id: str) -> List[Dict[str, Any]]:
        """Fetch all generated clips for task."""
        endpoint = f"{self.api_url}/tasks/{task_id}/clips"
        headers = self.get_auth_headers()
        try:
            r = requests.get(endpoint, headers=headers, timeout=20)
            if r.status_code == 200:
                return r.json().get("clips", [])
        except Exception as e:
            logger.error("Error fetching clips for %s: %s", task_id, e)
        return []

    def locate_clip_file(self, task_id: str, clip_id: str, filename: str) -> Optional[Path]:
        """Locate physical MP4 file on disk, or download it from backend if remote."""
        # Check standard upload paths in container
        candidates = [
            Path(f"/app/uploads/clips/{filename}"),
            Path(f"/app/clips/{filename}"),
            Path(f"d:/Clipping/supoclip/backend/uploads/clips/{filename}"),
            Path(f"d:/Clipping/uploads/clips/{filename}"),
        ]
        for c in candidates:
            if c.exists() and c.stat().st_size > 0:
                return c

        # If running outside container volume, download via API endpoint to local cache
        cache_dir = self.data_dir / "clip_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / filename
        if target.exists() and target.stat().st_size > 0:
            return target

        download_url = f"{self.api_url}/tasks/{task_id}/clips/{clip_id}/file"
        headers = self.get_auth_headers()
        logger.info("Fetching clip file from API: %s -> %s", download_url, target)
        try:
            with requests.get(download_url, headers=headers, stream=True, timeout=60) as resp:
                if resp.status_code == 200:
                    with open(target, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=65536):
                            f.write(chunk)
                    return target
        except Exception as e:
            logger.error("Failed to download clip file %s: %s", clip_id, e)

        return None

    def process_new_video(self, video: Dict[str, str], seen_data: Dict[str, Any]) -> None:
        """Process a single newly finished VOD through the entire automated pipeline."""
        video_id = video["id"]
        title = video["title"]
        url = video["url"]
        channel_name = video.get("channel_name", "Creator")

        logger.info("Starting processing for new VOD: '%s' (%s)", title, video_id)

        # 1. Skip ongoing livestreams
        if self.is_live_stream_or_unavailable(video_id):
            logger.info("Skipping '%s': stream is ongoing or unavailable.", title)
            return

        # 2. Submit task
        task_id = self.submit_task(url)
        if not task_id:
            logger.error("Submission failed for '%s'", title)
            return
        if task_id == "SKIP_PERMANENT":
            # Mark as seen so we never attempt this video again
            seen_data["processed_ids"].append(video_id)
            seen_data.setdefault("videos", {})[video_id] = {
                "title": title, "url": url, "channel_name": channel_name,
                "skipped": True, "skip_reason": "permanent_rejection",
                "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self.save_seen(seen_data)
            return

        # 3. Poll to completion
        task = self.poll_task_to_completion(task_id)
        if not task:
            logger.error("Processing failed for task %s ('%s')", task_id, title)
            return

        # 4. Fetch clips
        clips = task.get("clips") or self.fetch_task_clips(task_id)
        logger.info("Task %s produced %d clips.", task_id, len(clips))

        # 5. Telegram summary
        self.telegram.send_vod_summary(
            streamer_name=channel_name,
            source_title=title,
            source_url=url,
            total_clips=len(clips),
        )

        # 6. QA Verification & Telegram Delivery per clip
        valid_clips_count = 0
        for clip in clips:
            c_id = clip["id"]
            filename = clip.get("filename", f"clip_{c_id}.mp4")
            hook_title = clip.get("hook_title") or clip.get("title") or f"Clip {c_id[:8]}"
            virality = clip.get("virality_score", 0)
            duration = float(clip.get("duration", 0.0))

            file_path = self.locate_clip_file(task_id, c_id, filename)
            if not file_path:
                logger.error("Could not locate MP4 file for clip %s (%s)", c_id, filename)
                continue

            # Phase 3: QA Verification
            qa_res = self.qa_validator.validate_clip(
                clip_id=c_id,
                file_path=file_path,
                clip_metadata=clip,
                source_attribution={"source_url": url, "channel_title": channel_name},
            )
            if not qa_res.passed:
                logger.error("Clip %s failed QA checks! Withholding from review: %s", c_id, qa_res.errors)
                self.telegram.send_message(
                    f"⚠️ <b>Clip QA Alert</b>\nClip <code>{c_id}</code> failed QA checks and was withheld from approval queue.\nErrors: {html.escape(str(qa_res.errors))}"
                )
                continue

            valid_clips_count += 1
            review_item = ClipReviewItem(
                clip_id=c_id,
                task_id=task_id,
                file_path=file_path,
                hook_title=hook_title,
                virality_score=virality,
                duration_seconds=duration,
                start_time=clip.get("start_time", "00:00"),
                end_time=clip.get("end_time", "00:00"),
                scores={
                    "hook": clip.get("hook_score", 0),
                    "engagement": clip.get("engagement_score", 0),
                    "value": clip.get("value_score", 0),
                    "shareability": clip.get("shareability_score", 0),
                },
                source_url=url,
                channel_name=channel_name,
            )

            # Phase 2: Deliver actual MP4 with inline buttons
            self.telegram.send_clip_for_review(review_item, download_base_url=self.api_url)

        # 7. Atomically update seen.json
        seen_data["processed_ids"].append(video_id)
        seen_data.setdefault("videos", {})[video_id] = {
            "title": title,
            "url": url,
            "channel_name": channel_name,
            "task_id": task_id,
            "clips_count": len(clips),
            "valid_clips_count": valid_clips_count,
            "processed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self.save_seen(seen_data)
        logger.info("Successfully processed and recorded VOD %s in seen.json", video_id)

    @staticmethod
    def _parse_iso8601_duration(duration: str) -> int:
        """Convert ISO-8601 duration (e.g. PT1H12M30S) to seconds."""
        match = re.fullmatch(r"P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration or "")
        if not match:
            return 0
        days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
        return days * 86400 + hours * 3600 + minutes * 60 + seconds

    def search_youtube_videos(self, query: str, max_results: int = 10) -> List[Dict[str, Any]]:
        """Search YouTube for recent most-viewed recorded streams matching query.

        Prefers YouTube Data API v3 (eventType=completed, order=viewCount) and falls
        back to yt-dlp search if the API key is missing or returns an error.
        """
        api_key = os.getenv("YOUTUBE_DATA_API_KEY", "").strip()
        lookback_days = int(os.getenv("SEARCH_LOOKBACK_DAYS", "90"))
        min_duration_s = int(os.getenv("SEARCH_MIN_DURATION_SECONDS", "300"))   # skip Shorts/clips < 5m
        max_duration_s = int(os.getenv("PRO_YOUTUBE_MAX_VIDEO_DURATION", "5400"))  # match backend 90m limit

        published_after = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - lookback_days * 86400)
        )

        if api_key:
            try:
                candidate_ids: List[str] = []
                # 1) Prioritize completed livestreams sorted by view count, then also fetch
                #    general high-view videos (many completed livestreams exceed the 90m backend limit).
                for event_type in ("completed", None):
                    params: Dict[str, Any] = {
                        "part": "snippet",
                        "type": "video",
                        "q": query,
                        "order": "viewCount",
                        "publishedAfter": published_after,
                        "maxResults": 25,
                        "key": api_key,
                    }
                    if event_type:
                        params["eventType"] = event_type
                    resp = requests.get("https://www.googleapis.com/youtube/v3/search", params=params, timeout=20)
                    if resp.status_code != 200:
                        logger.warning("YouTube Data API search returned HTTP %d (eventType=%s): %s",
                                       resp.status_code, event_type, resp.text[:200])
                        continue
                    for item in resp.json().get("items", []):
                        vid = item.get("id", {}).get("videoId")
                        if vid and vid not in candidate_ids:
                            candidate_ids.append(vid)

                if candidate_ids:
                    # Fetch duration, views, and live status to filter out active streams & too-long VODs
                    details_resp = requests.get(
                        "https://www.googleapis.com/youtube/v3/videos",
                        params={
                            "part": "snippet,contentDetails,statistics",
                            "id": ",".join(candidate_ids[:50]),
                            "key": api_key,
                        },
                        timeout=20,
                    )
                    if details_resp.status_code == 200:
                        videos: List[Dict[str, Any]] = []
                        for item in details_resp.json().get("items", []):
                            snippet = item.get("snippet", {})
                            if snippet.get("liveBroadcastContent", "none") != "none":
                                continue
                            dur_s = self._parse_iso8601_duration(
                                item.get("contentDetails", {}).get("duration", "")
                            )
                            if dur_s < min_duration_s or dur_s > max_duration_s:
                                continue
                            views = int(item.get("statistics", {}).get("viewCount", 0) or 0)
                            vid = item["id"]
                            videos.append({
                                "id": vid,
                                "title": snippet.get("title", f"Video {vid}"),
                                "url": f"https://www.youtube.com/watch?v={vid}",
                                "channel_name": snippet.get("channelTitle", "Streamer"),
                                "view_count": views,
                                "duration": dur_s,
                            })
                        videos.sort(key=lambda v: v["view_count"], reverse=True)
                        logger.info(
                            "Search '%s' found %d recent recorded VOD(s) (5m-%dm, last %dd) via YouTube Data API.",
                            query, len(videos[:max_results]), max_duration_s // 60, lookback_days,
                        )
                        return videos[:max_results]
            except Exception as exc:
                safe_err = re.sub(r"key=[^&\s\"'<>]+", "key=[redacted]", str(exc))
                logger.warning("YouTube Data API search failed for '%s': %s; falling back to yt-dlp", query, safe_err)

        # Fallback: yt-dlp flat search
        try:
            import yt_dlp
            ydl_opts = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"ytsearch25:{query}", download=False)
                videos = []
                for item in info.get("entries", []) or []:
                    if not item or not item.get("id"):
                        continue
                    dur_s = int(item.get("duration") or 0)
                    if dur_s and (dur_s < min_duration_s or dur_s > max_duration_s):
                        continue
                    if item.get("live_status") in ("is_live", "is_upcoming"):
                        continue
                    vid = item["id"]
                    videos.append({
                        "id": vid,
                        "title": item.get("title", f"Video {vid}"),
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "channel_name": item.get("channel") or item.get("uploader") or "Streamer",
                        "view_count": int(item.get("view_count") or 0),
                        "duration": dur_s,
                    })
                videos.sort(key=lambda v: v["view_count"], reverse=True)
                logger.info("Search '%s' found %d recorded VOD(s) via yt-dlp fallback.", query, len(videos[:max_results]))
                return videos[:max_results]
        except Exception as exc:
            logger.error("yt-dlp search failed for '%s': %s", query, exc)
            return []

    def run_polling_cycle(self) -> None:
        """Run a single polling cycle across all channels/search queries in channels.txt."""
        channels = self.load_channels()
        if not channels:
            logger.warning("No channels configured in %s. Add channels to begin monitoring.", self.channels_file)
            return

        seen_data = self.load_seen()
        processed_ids = set(seen_data.get("processed_ids", []))

        logger.info("Polling %d source(s)... Seen: %d videos", len(channels), len(processed_ids))

        for entry in channels:
            if entry.lower().startswith("search:"):
                query = entry.split(":", 1)[1].strip()
                if not query:
                    continue
                videos = self.search_youtube_videos(query)
            else:
                feed_url = self.channel_to_feed_url(entry)
                videos = self.fetch_channel_videos(feed_url)

            for video in videos:
                vid = video["id"]
                if vid in processed_ids:
                    continue  # Deduplication guarantee

                self.process_new_video(video, seen_data)
                processed_ids.add(vid)

    def run_forever(self) -> None:
        """Main continuous execution loop (Phase 1)."""
        logger.info("Starting continuous WatcherService daemon...")
        self.telegram.start_polling_in_background()

        try:
            while True:
                try:
                    self.run_polling_cycle()
                except Exception as exc:
                    logger.error("Unhandled error in polling cycle: %s", exc, exc_info=True)

                logger.info("Cycle complete. Sleeping for %d seconds...", self.poll_interval)
                time.sleep(self.poll_interval)
        except (KeyboardInterrupt, SystemExit):
            logger.info("Stopping WatcherService...")
            self.telegram.stop_polling()


def main():
    parser = argparse.ArgumentParser(description="SupoClip Production Automation Watcher")
    parser.add_argument("--interval", type=int, default=600, help="Polling interval in seconds (default: 600)")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    args = parser.parse_args()

    service = WatcherService(poll_interval=args.interval)
    if args.once:
        logger.info("Running single watcher cycle (--once)...")
        service.run_polling_cycle()
    else:
        service.run_forever()


if __name__ == "__main__":
    main()
