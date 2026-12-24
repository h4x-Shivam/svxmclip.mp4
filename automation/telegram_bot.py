"""Telegram Bot service for SupoClip clip delivery and review decisions.

Features:
1. Direct MP4 video delivery via Telegram Bot API
2. 50MB file size limit handling (with fallback secure download URL)
3. Inline review buttons: Approve, Reject, Save for later
4. Interactive callback query handling with real-time feedback
5. Persistent decision storage
6. Auto-discovery of chat_id on /start
"""

from __future__ import annotations

import html
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

logger = logging.getLogger("telegram_bot")


@dataclass
class ClipReviewItem:
    clip_id: str
    task_id: str
    file_path: Path
    hook_title: str
    virality_score: int
    duration_seconds: float
    start_time: str
    end_time: str
    scores: Dict[str, int]
    source_url: str
    channel_name: str


class TelegramBotService:
    """Manages Telegram clip delivery, inline buttons, and approval polling."""

    def __init__(
        self,
        token: str,
        chat_id: Optional[str] = None,
        decisions_file: Optional[Path] = None,
        on_decision_callback: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
    ):
        self.token = token.strip()
        self.chat_id = chat_id.strip() if chat_id else ""
        self.api_base = f"https://api.telegram.org/bot{self.token}"
        self.decisions_file = decisions_file or Path("/app/data/decisions.json")
        self.decisions_file.parent.mkdir(parents=True, exist_ok=True)
        self.on_decision = on_decision_callback
        self._polling_stop = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None
        self._clip_registry: Dict[str, Dict[str, Any]] = {}
        self._load_decisions()

    def _load_decisions(self) -> Dict[str, Any]:
        if self.decisions_file.exists():
            try:
                with open(self.decisions_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("Failed to load decisions from %s: %e", self.decisions_file, e)
        return {"decisions": {}, "clips_info": {}}

    def _save_decision(self, clip_id: str, decision: str, meta: Optional[Dict[str, Any]] = None) -> None:
        data = self._load_decisions()
        data.setdefault("decisions", {})[clip_id] = {
            "decision": decision,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "meta": meta or {},
        }
        temp = self.decisions_file.with_suffix(".tmp")
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            temp.replace(self.decisions_file)
            logger.info("Decision '%s' for clip %s persistently saved", decision, clip_id)
        except Exception as e:
            logger.error("Failed to save decisions file: %s", e)
            temp.unlink(missing_ok=True)

    def register_clip(self, clip_id: str, item_dict: Dict[str, Any]) -> None:
        self._clip_registry[clip_id] = item_dict
        data = self._load_decisions()
        data.setdefault("clips_info", {})[clip_id] = item_dict
        temp = self.decisions_file.with_suffix(".tmp")
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            temp.replace(self.decisions_file)
        except Exception:
            temp.unlink(missing_ok=True)

    def get_registered_clip(self, clip_id: str) -> Optional[Dict[str, Any]]:
        if clip_id in self._clip_registry:
            return self._clip_registry[clip_id]
        data = self._load_decisions()
        return data.get("clips_info", {}).get(clip_id)

    def send_message(self, text: str, parse_mode: str = "HTML") -> bool:
        """Send a plain text or HTML message."""
        if not self.token or not self.chat_id:
            logger.warning("Telegram token or chat_id not set. Cannot send message.")
            return False

        url = f"{self.api_base}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": False,
        }
        try:
            resp = requests.post(url, json=payload, timeout=25)
            if resp.status_code == 200:
                return True
            logger.error("Telegram sendMessage error %d: %s", resp.status_code, resp.text)
            return False
        except Exception as e:
            logger.error("Telegram connection error: %s", e)
            return False

    def send_vod_summary(self, streamer_name: str, source_title: str, source_url: str, total_clips: int) -> bool:
        """Send VOD processing summary message."""
        text = (
            f"🎬 <b>SupoClip Processing Complete!</b>\n\n"
            f"👤 <b>Streamer:</b> {html.escape(streamer_name)}\n"
            f"📺 <b>Source:</b> <a href=\"{source_url}\">{html.escape(source_title)}</a>\n"
            f"✂️ <b>Generated Clips:</b> <b>{total_clips}</b>\n\n"
            f"<i>Reviewing each clip below with approval controls:</i>"
        )
        return self.send_message(text)

    def send_clip_for_review(self, item: ClipReviewItem, download_base_url: str = "http://localhost:8000") -> bool:
        """Upload an MP4 clip with inline review buttons."""
        if not self.token or not self.chat_id:
            logger.warning("Telegram token or chat_id not configured. Skipping delivery.")
            return False

        self.register_clip(item.clip_id, {
            "clip_id": item.clip_id,
            "task_id": item.task_id,
            "file_path": str(item.file_path),
            "hook_title": item.hook_title,
            "virality_score": item.virality_score,
            "duration_seconds": item.duration_seconds,
            "source_url": item.source_url,
            "channel_name": item.channel_name,
        })

        # Build inline keyboard buttons
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ Approve & Publish", "callback_data": f"approve:{item.clip_id}"},
                    {"text": "❌ Reject", "callback_data": f"reject:{item.clip_id}"},
                ],
                [
                    {"text": "💾 Save for Later", "callback_data": f"save:{item.clip_id}"},
                ],
            ]
        }

        # Build caption
        safe_title = html.escape(item.hook_title)
        caption = (
            f"🔥 <b>{safe_title}</b>\n\n"
            f"📊 <b>Virality Score:</b> {item.virality_score}/100\n"
            f"🎯 <b>Scores:</b> Hook: {item.scores.get('hook', 0)} | Eng: {item.scores.get('engagement', 0)} | Val: {item.scores.get('value', 0)} | Share: {item.scores.get('shareability', 0)}\n"
            f"⏱ <b>Duration:</b> {item.duration_seconds:.1f}s (from {item.start_time} - {item.end_time})\n"
            f"👤 <b>Channel:</b> {html.escape(item.channel_name)}"
        )

        file_size_mb = item.file_path.stat().st_size / (1024 * 1024) if item.file_path.exists() else 0
        direct_url = f"{download_base_url}/tasks/{item.task_id}/clips/{item.clip_id}/file"

        # Check Telegram 50MB file size limit
        if file_size_mb > 49.5:
            logger.info("Clip %s is %.1fMB (>50MB). Sending download link fallback.", item.clip_id, file_size_mb)
            large_text = (
                f"{caption}\n\n"
                f"⚠️ <i>Video file exceeds Telegram 50MB upload limit ({file_size_mb:.1f}MB).</i>\n"
                f"📥 <a href=\"{direct_url}\"><b>Download MP4 directly</b></a>"
            )
            url = f"{self.api_base}/sendMessage"
            payload = {
                "chat_id": self.chat_id,
                "text": large_text,
                "parse_mode": "HTML",
                "reply_markup": keyboard,
            }
            try:
                r = requests.post(url, json=payload, timeout=30)
                return r.status_code == 200
            except Exception as e:
                logger.error("Failed to send large file message: %s", e)
                return False

        # Send actual video file
        url = f"{self.api_base}/sendVideo"
        logger.info("Uploading MP4 video for clip %s (%.1fMB) to Telegram...", item.clip_id, file_size_mb)

        try:
            with open(item.file_path, "rb") as video_file:
                files = {"video": (item.file_path.name, video_file, "video/mp4")}
                data = {
                    "chat_id": self.chat_id,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "supports_streaming": True,
                    "reply_markup": json.dumps(keyboard),
                }
                resp = requests.post(url, data=data, files=files, timeout=120)
                if resp.status_code == 200:
                    logger.info("Successfully delivered clip %s to Telegram!", item.clip_id)
                    return True
                else:
                    logger.error("Telegram sendVideo failed (%d): %s", resp.status_code, resp.text)
                    return False
        except Exception as exc:
            logger.error("Exception delivering clip %s video to Telegram: %s", item.clip_id, exc)
            return False

    def answer_callback(self, callback_id: str, text: str) -> None:
        """Acknowledge a callback button press."""
        url = f"{self.api_base}/answerCallbackQuery"
        try:
            requests.post(url, json={"callback_query_id": callback_id, "text": text}, timeout=10)
        except Exception as e:
            logger.warning("Failed to answer callback query: %s", e)

    def edit_message_text(self, chat_id: Any, message_id: int, new_text: str) -> None:
        """Update message text or caption after decision."""
        # Try editMessageCaption first, if not media fallback to editMessageText
        url_caption = f"{self.api_base}/editMessageCaption"
        try:
            r = requests.post(url_caption, json={
                "chat_id": chat_id,
                "message_id": message_id,
                "caption": new_text,
                "parse_mode": "HTML",
            }, timeout=10)
            if r.status_code == 200:
                return
        except Exception:
            pass

        url_text = f"{self.api_base}/editMessageText"
        try:
            requests.post(url_text, json={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": new_text,
                "parse_mode": "HTML",
            }, timeout=10)
        except Exception as e:
            logger.warning("Could not update message %s: %s", message_id, e)

    def poll_updates_forever(self, interval: int = 3) -> None:
        """Long-poll Telegram updates to handle callback query button clicks."""
        offset = 0
        backoff = interval
        logger.info("Started Telegram Bot callback polling...")

        while not self._polling_stop.is_set():
            url = f"{self.api_base}/getUpdates"
            params = {"offset": offset, "timeout": 15}
            try:
                resp = requests.get(url, params=params, timeout=20)
                backoff = interval  # reset on success
                if resp.status_code != 200:
                    time.sleep(backoff)
                    continue

                body = resp.json()
                if not body.get("ok"):
                    time.sleep(backoff)
                    continue

                for update in body.get("result", []):
                    offset = max(offset, update["update_id"] + 1)

                    # 1. Handle user typing /start
                    if "message" in update:
                        msg = update["message"]
                        user_chat_id = str(msg.get("chat", {}).get("id", ""))
                        text = msg.get("text", "")
                        if text == "/start":
                            logger.info("Received /start from user %s", user_chat_id)
                            if not self.chat_id:
                                self.chat_id = user_chat_id
                                logger.info("Auto-configured TG_CHAT to %s!", user_chat_id)
                            self.send_message(
                                "👋 <b>Welcome to SupoClip Bot!</b>\n\n"
                                "Your chat is connected. Generated clips will be delivered here for approval."
                            )

                    # 2. Handle inline button callback query
                    if "callback_query" in update:
                        cq = update["callback_query"]
                        cq_id = cq["id"]
                        data_str = cq.get("data", "")
                        message = cq.get("message", {})
                        msg_id = message.get("message_id")
                        chat = message.get("chat", {})
                        c_id = chat.get("id")

                        if ":" in data_str:
                            action, clip_id = data_str.split(":", 1)
                            clip_info = self.get_registered_clip(clip_id) or {}
                            hook_title = clip_info.get("hook_title", f"Clip {clip_id[:8]}")

                            if action == "approve":
                                self.answer_callback(cq_id, "✅ Clip approved! Queuing for publishing...")
                                self._save_decision(clip_id, "approved", clip_info)
                                updated_caption = f"✅ <b>APPROVED & QUEUED FOR PUBLISHING</b>\n\n🔥 <b>{html.escape(hook_title)}</b>"
                                if msg_id and c_id:
                                    self.edit_message_text(c_id, msg_id, updated_caption)
                                if self.on_decision:
                                    self.on_decision("approve", clip_id, clip_info)

                            elif action == "reject":
                                self.answer_callback(cq_id, "❌ Clip rejected.")
                                self._save_decision(clip_id, "rejected", clip_info)
                                updated_caption = f"❌ <b>REJECTED</b>\n\n🔥 <b>{html.escape(hook_title)}</b>"
                                if msg_id and c_id:
                                    self.edit_message_text(c_id, msg_id, updated_caption)
                                if self.on_decision:
                                    self.on_decision("reject", clip_id, clip_info)

                            elif action == "save":
                                self.answer_callback(cq_id, "💾 Saved to drafts.")
                                self._save_decision(clip_id, "saved", clip_info)
                                updated_caption = f"💾 <b>SAVED FOR LATER</b>\n\n🔥 <b>{html.escape(hook_title)}</b>"
                                if msg_id and c_id:
                                    self.edit_message_text(c_id, msg_id, updated_caption)
                                if self.on_decision:
                                    self.on_decision("save", clip_id, clip_info)

            except Exception as e:
                # SSL EOF and connection errors are transient — back off and retry
                backoff = min(backoff * 2, 60)
                safe_err = str(e).replace(self.token, "[redacted]") if self.token else str(e)
                logger.warning("Error during Telegram update polling (retry in %ds): %s", backoff, safe_err)
                time.sleep(backoff)
                continue

            time.sleep(interval)

    def start_polling_in_background(self) -> None:
        """Start update polling in a dedicated daemon thread."""
        if self._poll_thread and self._poll_thread.is_alive():
            return
        self._polling_stop.clear()
        self._poll_thread = threading.Thread(target=self.poll_updates_forever, daemon=True)
        self._poll_thread.start()
        logger.info("Telegram Bot polling thread started.")

    def stop_polling(self) -> None:
        """Signal polling loop to terminate."""
        self._polling_stop.set()
        if self._poll_thread:
            self._poll_thread.join(timeout=5)
