"""Publishing architecture and platform adapters for approved SupoClip clips.

Supports:
1. Creator attribution preservation
2. Platform-specific title, caption and hashtag generation
3. Idempotent uploads (prevents duplicates)
4. Persistent publishing history and post tracking
5. Verified platform confirmation checks
"""

from __future__ import annotations

import json
import logging
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("publishing_adapter")


@dataclass
class PublishRequest:
    clip_id: str
    task_id: str
    file_path: Path
    title: str
    virality_score: int
    duration_seconds: float
    source_url: str
    channel_name: str
    hashtags: List[str] = field(default_factory=lambda: [
        t.strip().lstrip("#") for t in os.getenv("DEFAULT_YOUTUBE_HASHTAGS", "Shorts,Gaming,GTA6,GTAVI").split(",") if t.strip()
    ])
    privacy: str = field(default_factory=lambda: os.getenv("DEFAULT_YOUTUBE_PRIVACY", "public").strip().lower() or "public")  # public, unlisted, private


@dataclass
class PublishResult:
    success: bool
    platform: str
    post_id: Optional[str] = None
    post_url: Optional[str] = None
    error_message: Optional[str] = None
    timestamp: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "platform": self.platform,
            "post_id": self.post_id,
            "post_url": self.post_url,
            "error_message": self.error_message,
            "timestamp": self.timestamp,
        }


class BasePublishingAdapter(ABC):
    """Abstract base class for platform publishing adapters."""

    @property
    @abstractmethod
    def platform_name(self) -> str:
        pass

    @abstractmethod
    def publish_clip(self, request: PublishRequest) -> PublishResult:
        """Publish a clip to the platform and return confirmed result."""
        pass


class StagingPublishingAdapter(BasePublishingAdapter):
    """Local staging and safe validation publishing adapter.

    Records the approved clip, formatted captions, hashtags, and creator attribution.
    Simulates or stages the post without risk of premature public exposure.
    """

    def __init__(self, staging_dir: Optional[Path] = None):
        self.staging_dir = staging_dir or Path("/app/data/staged_posts")
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    @property
    def platform_name(self) -> str:
        return "staging"

    def publish_clip(self, request: PublishRequest) -> PublishResult:
        if not request.file_path.exists():
            return PublishResult(
                success=False,
                platform=self.platform_name,
                error_message=f"File not found: {request.file_path}",
            )

        post_id = f"stg_{request.clip_id[:8]}_{int(time.time())}"
        post_url = f"http://localhost:8000/staged/{post_id}"

        # Build formatted caption with creator attribution
        formatted_caption = (
            f"{request.title}\n\n"
            f"🎬 Original livestream by {request.channel_name}\n"
            f"🔗 Watch full VOD: {request.source_url}\n\n"
            f"{' '.join('#' + tag.lstrip('#') for tag in request.hashtags)}"
        )

        record = {
            "post_id": post_id,
            "clip_id": request.clip_id,
            "task_id": request.task_id,
            "file_path": str(request.file_path),
            "file_size": request.file_path.stat().st_size,
            "title": request.title,
            "caption": formatted_caption,
            "source_url": request.source_url,
            "channel_name": request.channel_name,
            "privacy": request.privacy,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

        record_file = self.staging_dir / f"{post_id}.json"
        with open(record_file, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)

        logger.info("Successfully staged post %s for clip %s to %s", post_id, request.clip_id, record_file)
        return PublishResult(
            success=True,
            platform=self.platform_name,
            post_id=post_id,
            post_url=post_url,
        )


class YouTubeShortsAdapter(BasePublishingAdapter):
    """Publishes approved clips as YouTube Shorts via YouTube Data API v3."""

    def __init__(self, client_secrets_path: Optional[Path] = None):
        self.client_secrets_path = client_secrets_path

    @property
    def platform_name(self) -> str:
        return "youtube_shorts"

    def publish_clip(self, request: PublishRequest) -> PublishResult:
        # Check file
        if not request.file_path.exists():
            return PublishResult(
                success=False,
                platform=self.platform_name,
                error_message=f"File not found: {request.file_path}",
            )

        # Hard Shorts guard: refuse clips > 59s so we never upload a non-Short video
        max_short_s = float(os.getenv("MAX_SHORT_DURATION_SECONDS", "59.0"))
        if request.duration_seconds and request.duration_seconds > max_short_s:
            return PublishResult(
                success=False,
                platform=self.platform_name,
                error_message=f"Rejected: clip duration {request.duration_seconds:.1f}s exceeds YouTube Shorts limit ({max_short_s:.0f}s).",
            )

        # Build platform-appropriate description with creator attribution
        description = (
            f"{request.title}\n\n"
            f"Original creator: {request.channel_name}\n"
            f"Source video: {request.source_url}\n\n"
            f"Clipped via SupoClip."
        )

        try:
            # Check for linked YouTube account in social_accounts table
            import asyncio
            import asyncpg
            from ..config import get_config
            from ..runtime_settings import decrypt_setting_value, encrypt_setting_value
            from ..social.youtube import YouTubeProvider
            from ..social.base import PublishRequest as SocialPublishRequest

            config = get_config()
            raw_db_url = os.getenv("DATABASE_URL", "").strip()
            if not raw_db_url:
                return PublishResult(
                    success=False,
                    platform=self.platform_name,
                    error_message="DATABASE_URL is not configured in environment.",
                )
            db_url = raw_db_url.replace("postgresql+asyncpg://", "postgresql://")

            async def _fetch_account():
                conn = await asyncpg.connect(db_url)
                try:
                    query = (
                        "SELECT id, access_token_encrypted, refresh_token_encrypted, token_expires_at, external_account_id "
                        "FROM social_accounts WHERE provider = 'youtube' AND status = 'active' AND revoked_at IS NULL "
                        "ORDER BY updated_at DESC LIMIT 1"
                    )
                    return await conn.fetchrow(query)
                finally:
                    await conn.close()

            async def _update_tokens(acc_id, new_access, new_refresh, new_expires_at):
                conn = await asyncpg.connect(db_url)
                try:
                    enc_a = encrypt_setting_value(new_access)
                    if new_refresh:
                        enc_r = encrypt_setting_value(new_refresh)
                        await conn.execute(
                            "UPDATE social_accounts SET access_token_encrypted=$1, refresh_token_encrypted=$2, "
                            "token_expires_at=$3, updated_at=NOW() WHERE id=$4",
                            enc_a, enc_r, new_expires_at, acc_id,
                        )
                    else:
                        await conn.execute(
                            "UPDATE social_accounts SET access_token_encrypted=$1, "
                            "token_expires_at=$2, updated_at=NOW() WHERE id=$3",
                            enc_a, new_expires_at, acc_id,
                        )
                finally:
                    await conn.close()

            row = asyncio.run(_fetch_account())

            if not row:
                err_msg = (
                    "No connected YouTube account found. "
                    "Please link your YouTube channel at http://localhost:3107 before publishing."
                )
                logger.warning(err_msg)
                return PublishResult(
                    success=False,
                    platform=self.platform_name,
                    error_message=err_msg,
                )

            account_id, enc_access, enc_refresh, expires_at, channel_id = row
            access_token = decrypt_setting_value(enc_access)
            refresh_token = decrypt_setting_value(enc_refresh) if enc_refresh else None

            provider = YouTubeProvider(config)
            # Refresh access token if we have a refresh token and persist the updated token
            if refresh_token:
                try:
                    tokens = provider.refresh_tokens(refresh_token)
                    access_token = tokens.access_token
                    asyncio.run(_update_tokens(account_id, tokens.access_token, tokens.refresh_token, tokens.expires_at))
                    logger.info("Refreshed and persisted YouTube OAuth access token for channel %s", channel_id)
                except Exception as rf_err:
                    logger.warning("Token refresh warning: %s; proceeding with current access token", rf_err)

            # Upload video to YouTube via resumable upload
            logger.info("Uploading clip %s (%s) to YouTube channel %s...", request.clip_id, request.title, channel_id)
            social_req = SocialPublishRequest(
                file_path=str(request.file_path),
                title=request.title[:100],
                caption=description,
                hashtags=request.hashtags,
                privacy_level=request.privacy,
            )
            upload_res = provider.publish(access_token, social_req)

            if not upload_res.external_post_id:
                return PublishResult(
                    success=False,
                    platform=self.platform_name,
                    error_message="YouTube upload completed without returning a post ID.",
                )

            return PublishResult(
                success=True,
                platform=self.platform_name,
                post_id=upload_res.external_post_id,
                post_url=upload_res.external_url or f"https://www.youtube.com/shorts/{upload_res.external_post_id}",
            )
        except Exception as exc:
            logger.error("YouTube Shorts upload failed: %s", exc, exc_info=True)
            return PublishResult(
                success=False,
                platform=self.platform_name,
                error_message=str(exc),
            )


class PublishingManager:
    """Manages publishing workflows, adapters, deduplication and history."""

    def __init__(self, history_file: Path, default_adapter: Optional[BasePublishingAdapter] = None):
        self.history_file = history_file
        self.history_file.parent.mkdir(parents=True, exist_ok=True)
        self.adapters: Dict[str, BasePublishingAdapter] = {
            "staging": StagingPublishingAdapter(),
            "youtube_shorts": YouTubeShortsAdapter(),
        }
        self.default_adapter_name = default_adapter.platform_name if default_adapter else os.getenv("PUBLISHING_PLATFORM", "youtube_shorts")

    def load_history(self) -> Dict[str, Any]:
        if self.history_file.exists():
            try:
                with open(self.history_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as exc:
                logger.warning("Could not read history %s: %exc", exc)
        return {"published_clips": {}, "failed_uploads": {}}

    def save_history(self, history: Dict[str, Any]) -> None:
        temp = self.history_file.with_suffix(".tmp")
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(history, f, indent=2)
            temp.replace(self.history_file)
        except Exception as exc:
            logger.error("Failed to save publishing history: %s", exc)
            temp.unlink(missing_ok=True)

    def is_clip_published(self, clip_id: str) -> bool:
        history = self.load_history()
        return clip_id in history.get("published_clips", {})

    def publish_approved_clip(
        self,
        request: PublishRequest,
        platform: Optional[str] = None,
    ) -> PublishResult:
        """Publish an approved clip with deduplication check and persistent history."""
        target_platform = platform or self.default_adapter_name

        # Deduplication check
        history = self.load_history()
        if request.clip_id in history.get("published_clips", {}):
            existing = history["published_clips"][request.clip_id]
            logger.warning("Clip %s was already published to %s (Post ID: %s)",
                           request.clip_id, existing.get("platform"), existing.get("post_id"))
            return PublishResult(
                success=True,
                platform=existing.get("platform", target_platform),
                post_id=existing.get("post_id"),
                post_url=existing.get("post_url"),
            )

        adapter = self.adapters.get(target_platform)
        if not adapter:
            err = f"No adapter configured for platform '{target_platform}'"
            logger.error(err)
            return PublishResult(success=False, platform=target_platform, error_message=err)

        logger.info("Executing publication of approved clip %s to %s", request.clip_id, target_platform)
        result = adapter.publish_clip(request)

        # Update history
        if result.success:
            history.setdefault("published_clips", {})[request.clip_id] = result.to_dict()
            if request.clip_id in history.get("failed_uploads", {}):
                del history["failed_uploads"][request.clip_id]
            logger.info("Clip %s successfully published (Post ID: %s)", request.clip_id, result.post_id)
        else:
            history.setdefault("failed_uploads", {})[request.clip_id] = result.to_dict()
            logger.error("Failed to publish clip %s: %s", request.clip_id, result.error_message)

        self.save_history(history)
        return result
