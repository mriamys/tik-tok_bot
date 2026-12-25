<p align="center">
  <b>🇬🇧 English</b> • <a href="README.ru.md">Русский</a> • <a href="README.uk.md">🇺🇦 Українська</a>
</p>

# TikTok Channel Bot

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/aiogram-3.x-2CA5E0?logo=telegram&logoColor=white" alt="aiogram 3.x">
  <img src="https://img.shields.io/badge/yt--dlp-curl__cffi-FF0000?logo=youtube&logoColor=white" alt="yt-dlp">
  <img src="https://img.shields.io/badge/FFmpeg-Media-007808?logo=ffmpeg&logoColor=white" alt="FFmpeg">
  <img src="https://img.shields.io/badge/SQLite-videos.db-003B57?logo=sqlite&logoColor=white" alt="SQLite">
  <img src="https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white" alt="Docker Compose">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="License: Apache 2.0"></a>
</p>

## Overview

**TikTok Channel Bot** is an automated Telegram channel publisher and TikTok profile monitor built with Python and `aiogram`. It periodically checks a list of tracked TikTok profiles, downloads new videos and photomode carousels via `yt-dlp` (with `curl_cffi` Chrome impersonation), normalizes media with `FFmpeg`/`FFprobe`, and publishes posts chronologically to a target Telegram channel.

## Features

- **Automated Profile Monitoring**:
  - Runs a full profile scan when a new `https://www.tiktok.com/@username` account is added, then polls the latest 30 posts every `CHECK_INTERVAL` seconds.
  - Publishes posts in chronological order (oldest unseen first) with configurable `DELAY_BETWEEN_UPLOADS` and flood-limit (`TelegramRetryAfter`) handling.
- **Video & Photomode Support**:
  - Downloads videos via `yt-dlp` (`--impersonate chrome`, plus optional `tiktok_cookies.txt` if present).
  - Falls back to parsing TikTok photo carousels (photomode) and sending up to 10 images as a Telegram media group.
- **FFmpeg & FFprobe Pipeline**:
  - Prefers native H.264 `<48 MB` streams via `yt-dlp`, remuxes MP4 streams with `-c:v copy -c:a copy -movflags +faststart` (falling back to `libx264` CRF 20 when copy fails), probes exact width/height via `ffprobe`, and generates a 320px JPEG thumbnail for proper Telegram streaming.
  - Automatically compresses videos exceeding `49 MB` down to ~`44 MB` (`-preset veryfast`, non-blocking) with post-compression size verification.
- **Telegram Mini App & Live Post Stats**:
  - Attaches an inline button (`👁 Views • ❤️ Likes • 💬 Comments`) under every published video/photo opening a native Telegram Mini App (`webapp.py` + `webapp.html`) over the channel with live stats, TikTok comments, replies pagination, comment images (with lightbox), and GIFs/stickers.
  - Automatically refreshes stats buttons on recent posts (48h decay schedule) and syncs buttons on Mini App open.
  - Secured with Telegram `initData` HMAC-SHA256 verification, known-video allowlisting, CSP headers, and per-IP rate limiting.
- **SQLite WAL State & Error Resilience**:
  - Tracks monitored accounts, sent posts, channel post IDs, and failed downloads in SQLite (`WAL` mode + `busy_timeout`).
  - Sends repeated alerts to `ADMIN_ID` every `FAIL_REPEAT_HOURS` (default 24h) for failing accounts with inline quick-action buttons (Delete / Rescan / Mute 7 days).
- **Atomic Daily Database Backup**:
  - Runs SQLite's online `conn.backup()` + gzip compression and sends `videos_YYYY-MM-DD.db.gz` to `ADMIN_ID` every day at `05:00`.

## Commands & Usage

All management commands, callbacks, and inline queries are restricted to `ADMIN_ID` via a global `aiogram` router filter:

| Command / Button | Description |
| --- | --- |
| `/start` | Display styled admin reply keyboard and filtered account list |
| `/list` / `/manage` / `📋 Аккаунты` | Browse accounts with filters (`All` / `🔴 Problems` / `⏳ Scanning`) and rich account cards |
| `/problems` / `🔴 Проблемные` | Filter directly to failing accounts with error reasons and quick actions |
| `/search` / `🔍 Поиск` | Search accounts by partial username in chat or via Inline Mode |
| `➕ Добавить` | Add a `https://www.tiktok.com/@username` URL and immediately run a full scan |
| `/stats` / `📊 Статистика` | Show healthy/scanning/problem account counts, sent posts, and failed videos |
| `/rescan` / `🔄 Перепроверить всё` | Reset `full_scraped` flags so all accounts undergo a full rescan |

## Tech Stack

- **Language**: Python 3.11+
- **Bot & Mini App**: `aiogram` 3.x, `aiohttp`
- **Downloading & Scraping**: `yt-dlp`, `curl_cffi`
- **Media Processing**: `ffmpeg`, `ffprobe`
- **Database & Config**: `sqlite3` (WAL), `python-dotenv`, `RotatingFileHandler`
- **Deployment**: Non-root Docker, Docker Compose, GitHub Actions CI/CD

## Setup & Deployment

### 1. Configure Environment Variables

Copy `.env.example` to `.env` and fill in your values:

```env
BOT_TOKEN=your_bot_token_here
CHANNEL_ID=-100123456789
ADMIN_ID=123456789
BOT_USERNAME=your_bot_username
MINIAPP_SHORT_NAME=comments
WEBAPP_PORT=8095
CHECK_INTERVAL=1800
DELAY_BETWEEN_UPLOADS=20
FAIL_ALERT_THRESHOLD=10
FAIL_REPEAT_HOURS=24
```

- `BOT_TOKEN` — Telegram bot token (required; bot must be an admin in `CHANNEL_ID`)
- `CHANNEL_ID` — Target Telegram channel ID (required)
- `ADMIN_ID` — Telegram user ID allowed to manage accounts and receive backups/alerts (required)
- `BOT_USERNAME` — Bot username for Mini App direct links (auto-detected if omitted)
- `MINIAPP_SHORT_NAME` — Short name registered via `@BotFather` `/newapp` (default `comments`)
- `WEBAPP_PORT` — Internal/host port for the Mini App web server (default `8095`)
- `CHECK_INTERVAL` — Polling interval in seconds (default `1800`)
- `DELAY_BETWEEN_UPLOADS` — Delay between consecutive channel posts in seconds (default `20`)
- `FAIL_ALERT_THRESHOLD` — Consecutive failures before alerting admin (default `10`)
- `FAIL_REPEAT_HOURS` — Hours between repeated alerts for failing accounts (default `24`)
- `DATA_DIR` / `TMP_DIR` — Optional paths for persistent DB/logs and isolated per-job media scratch space (set automatically in `docker-compose.yml`)

> **Note**: Optionally place a Netscape-format `tiktok_cookies.txt` file in `./data/` if TikTok restricts unauthenticated scraping.

### 2. Run with Docker Compose

Ensure the external `bots-net` Docker network exists (`docker network create bots-net`), then run:

```bash
docker compose up -d --build
```

### 3. Run Locally

Ensure `ffmpeg` and `ffprobe` are installed and available on `PATH`, then run:

```bash
python -m venv venv
# Windows: venv\Scripts\activate | Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
python main.py
```

## Project Structure

```text
tik-tok_bot/
├── main.py                      # Entrypoint, lifecycle wiring & graceful shutdown
├── config.py                    # Env validation, paths & rotating log setup
├── db.py                        # SQLite WAL repository, indexes & atomic gzip backup
├── tiktok.py                    # Unified curl_cffi + yt-dlp client & bounded TTL cache
├── media.py                     # FFmpeg/FFprobe pipeline & isolated temp job dirs
├── worker.py                    # Background loops, upload lock & live stats updater
├── handlers.py                  # Admin Router (global ADMIN_ID filter) & typed callbacks
├── webapp.py                    # Secured aiohttp Mini App API (initData HMAC + rate-limit)
├── webapp.html                  # Telegram Mini App UI (stats, comments, replies, lightbox)
├── requirements.txt             # Python dependencies
├── .env.example                 # Example environment configuration
├── .dockerignore                # Docker build context exclusions
├── Dockerfile                   # Non-root container image (Python 3.11 slim + ffmpeg)
├── docker-compose.yml           # Compose service with ./data volume, limits & healthcheck
├── .github/workflows/deploy.yml # CI syntax check + SSH deploy + health verification
├── LICENSE                      # Apache License 2.0
└── NOTICE                       # Attribution notice
```

## License & Attribution

This project is licensed under the **Apache License, Version 2.0** — see the [LICENSE](LICENSE) and [NOTICE](NOTICE) files for details.

- **Original Author**: [mriamys](https://github.com/mriamys)
- **Original Repository**: [https://github.com/mriamys/tik-tok_bot](https://github.com/mriamys/tik-tok_bot)

If you find this project useful, feel free to star or fork the repository on GitHub while keeping the attribution notices intact.
