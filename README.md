# SupoClip YouTube Shorts Automation Layer

Automated end-to-end **YouTube Shorts** pipeline built on top of open-source [SupoClip](https://github.com/FujiwaraChoki/supoclip).

It continuously discovers trending recorded VODs, submits them to SupoClip for AI highlight clipping & vertical 9:16 reframing, enforces strict **Shorts QA (portrait `1080×1920`, ≤ 59s)** via `ffprobe`, sends MP4 previews to **Telegram** for human-in-the-loop review, and publishes approved clips directly to **YouTube Shorts** with creator attribution.

## Architecture

```text
YouTube RSS / Data API Search
        │
        ▼
watcher_service.py ──(HMAC)──▶ SupoClip API / Worker (yt-dlp + bgutil PO Token + AI clipping)
        │                                       │
        ▼                                       ▼
qa_validator.py (ffprobe: 9:16, ≤59s, H.264/AAC, attribution)
        │
        ▼
telegram_bot.py (MP4 delivery + Approve / Reject / Save buttons)
        │  [Approve & Publish]
        ▼
publishing_adapter.py (YouTube Data API v3 upload, OAuth refresh, deduplication)
```

## What's Inside

- `automation/watcher_service.py` — Continuous polling daemon supporting both channel RSS feeds and `search:` queries (YouTube Data API v3 with `yt-dlp` fallback), live-stream skipping, permanent rejection tracking, and atomic `seen.json` state.
- `automation/qa_validator.py` — Automated `ffprobe` quality gate verifying portrait `9:16` resolution, duration `≤ 59s`, valid video/audio streams, hook title, and creator attribution.
- `automation/telegram_bot.py` — Telegram review bot with direct MP4 upload (50MB fallback link), inline `Approve & Publish` / `Reject` / `Save for Later` buttons, exponential backoff, and token-redacted logging.
- `automation/publishing_adapter.py` — `StagingPublishingAdapter` and `YouTubeShortsAdapter` with encrypted Postgres OAuth token decryption/refresh persistence, hard `59s` upload guard, creator attribution descriptions, and idempotent history tracking.
- `patches/supoclip-diff.patch` — Diff against upstream SupoClip adding the `watcher` Docker service, upgrading `yt-dlp`/`yt-dlp-ejs`, and wiring the `bgutil` PO Token provider (`mweb`/`web_embedded` + `deno`).

## Setup

1. Clone and configure upstream [SupoClip](https://github.com/FujiwaraChoki/supoclip).
2. Copy `automation/` into `supoclip/backend/src/automation/`.
3. Apply the integration patch inside `supoclip/`:
   ```bash
   git apply ../supoclip-yt-automation/patches/supoclip-diff.patch
   ```
4. Copy `.env.example` values into `supoclip/.env` and fill in your credentials.
5. Copy `channels.example.txt` to `channels.txt` and configure your channels or `search:` queries.
6. Start the stack (with `bgutil` enabled for `yt-dlp` PO tokens):
   ```bash
   docker compose --profile youtube-proxy up -d
   ```
7. Open `http://localhost:3107/settings/social` to connect your YouTube channel once via OAuth.
8. Approve incoming Shorts in Telegram to publish straight to your channel.

## Security Notes

- **Never commit** `.env`, `cookies.txt`, `client_secret*.json`, runtime JSON state files, or generated `.mp4` files (all excluded in `.gitignore`).
- Logs redact Telegram bot tokens and YouTube Data API keys on network exceptions.
- `DATABASE_URL` and `BACKEND_AUTH_SECRET` are loaded strictly from environment variables (no hardcoded credentials).

## License & Attribution

> Based on SupoClip. [Original repository](https://github.com/FujiwaraChoki/supoclip) · [Official website](https://www.supoclip.com/)

This repository contains the automation layer built on top of SupoClip (distributed under the **SupoClip Noncommercial Source License v1.0**, Shiori LLC). It is an unofficial community project and is not affiliated with or endorsed by Shiori LLC. See the upstream `LICENSE` file for noncommercial use terms.
