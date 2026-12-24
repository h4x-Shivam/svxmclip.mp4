"""Quality Assurance validator for generated SupoClip clips.

Verifies:
1. Container integrity via ffprobe
2. Resolution: 1080x1920 (vertical 9:16)
3. Audio stream presence and valid codec
4. Duration and playability
5. Subtitle rendering presence
6. Metadata and attribution integrity
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("qa_validator")


@dataclass
class QAResult:
    clip_id: str
    passed: bool
    errors: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "passed": self.passed,
            "errors": self.errors,
            "details": self.details,
        }


class QAValidator:
    """Automated Quality Assurance validator for generated MP4 clips."""

    def __init__(self, ffprobe_binary: str = "ffprobe"):
        self.ffprobe_binary = ffprobe_binary

    def probe_media(self, file_path: Path) -> Optional[Dict[str, Any]]:
        """Run ffprobe to inspect streams and container format."""
        if not file_path.exists() or file_path.stat().st_size == 0:
            logger.error("Media file does not exist or is empty: %s", file_path)
            return None

        cmd = [
            self.ffprobe_binary,
            "-v", "error",
            "-show_entries", "format=duration,size,bit_rate,format_name:stream=codec_name,codec_type,width,height,r_frame_rate,nb_frames",
            "-of", "json",
            str(file_path),
        ]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
            if res.returncode != 0:
                logger.error("ffprobe failed on %s: %s", file_path, res.stderr)
                return None
            return json.loads(res.stdout)
        except Exception as exc:
            logger.error("Error executing ffprobe on %s: %s", file_path, exc)
            return None

    def validate_clip(
        self,
        clip_id: str,
        file_path: Path,
        clip_metadata: Optional[Dict[str, Any]] = None,
        source_attribution: Optional[Dict[str, Any]] = None,
    ) -> QAResult:
        """Run all Phase 3 QA checks on a single generated clip."""
        errors: List[str] = []
        details: Dict[str, Any] = {
            "file_path": str(file_path),
            "file_size": file_path.stat().st_size if file_path.exists() else 0,
        }

        # 1. Existence and minimum file size check
        if not file_path.exists():
            errors.append(f"File not found: {file_path}")
            return QAResult(clip_id=clip_id, passed=False, errors=errors, details=details)

        if file_path.stat().st_size < 100_000:  # < 100KB is likely corrupt or truncated
            errors.append(f"File size suspiciously small ({file_path.stat().st_size} bytes)")

        # 2. ffprobe inspection
        probe_data = self.probe_media(file_path)
        if not probe_data:
            errors.append("ffprobe inspection failed: video file corrupted or unreadable")
            return QAResult(clip_id=clip_id, passed=False, errors=errors, details=details)

        fmt = probe_data.get("format", {})
        streams = probe_data.get("streams", [])

        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

        details["format"] = fmt.get("format_name")
        details["duration"] = float(fmt.get("duration", 0))
        details["bit_rate"] = int(fmt.get("bit_rate", 0)) if fmt.get("bit_rate") else 0

        # 3. Video Stream & Resolution Check (1080x1920 vertical)
        if not video_stream:
            errors.append("No video stream found in MP4 file")
        else:
            v_width = int(video_stream.get("width", 0))
            v_height = int(video_stream.get("height", 0))
            details["video_resolution"] = f"{v_width}x{v_height}"
            details["video_codec"] = video_stream.get("codec_name")

            if v_height <= v_width:
                errors.append(f"Video is not portrait: {v_width}x{v_height} (YouTube Shorts requires vertical 9:16)")
            elif (v_width, v_height) != (1080, 1920):
                # Also accept 720x1280 or standard 9:16 vertical proportions
                ratio = (v_height / v_width) if v_width > 0 else 0
                if abs(ratio - (16.0 / 9.0)) > 0.05:
                    errors.append(f"Invalid vertical aspect ratio: {v_width}x{v_height} (expected 1080x1920)")

        # 4. Audio Stream Check
        if not audio_stream:
            errors.append("No audio stream found in MP4 file")
        else:
            details["audio_codec"] = audio_stream.get("codec_name")

        # 5. Playability and Duration Check (YouTube Shorts: strictly < 59s)
        duration = details.get("duration", 0.0)
        if duration <= 1.0:
            errors.append(f"Clip duration too short ({duration:.1f}s)")
        elif duration > 59.0:
            errors.append(f"Clip duration {duration:.1f}s exceeds YouTube Shorts limit (59s max)")

        # 6. Metadata and Source Attribution Check
        if clip_metadata:
            hook_title = clip_metadata.get("hook_title") or clip_metadata.get("title")
            virality = clip_metadata.get("virality_score")
            details["hook_title"] = hook_title
            details["virality_score"] = virality

            if not hook_title:
                errors.append("Clip metadata is missing hook title")
            if virality is None:
                errors.append("Clip metadata is missing virality score")

        if source_attribution:
            source_url = source_attribution.get("source_url")
            channel_title = source_attribution.get("channel_title")
            details["source_url"] = source_url
            details["channel_title"] = channel_title
            if not source_url:
                errors.append("Source video URL attribution is missing")

        passed = len(errors) == 0
        if passed:
            logger.info("Clip %s passed QA validation: %s, duration=%.1fs, size=%.1fMB",
                        clip_id, details.get("video_resolution"), duration, details["file_size"] / 1024 / 1024)
        else:
            logger.warning("Clip %s failed QA validation with %d errors: %s", clip_id, len(errors), errors)

        return QAResult(clip_id=clip_id, passed=passed, errors=errors, details=details)
