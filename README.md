<p align="center">
  <b>🇬🇧 English</b> • <a href="README.ru.md">🇷🇺 Русский</a> • <a href="README.uk.md">🇺🇦 Українська</a>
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
  - Remuxes MP4 streams with `-c:v copy -c:a copy -movflags +faststart` (falling back to `libx264` CRF 17 when copy fails), probes exact width/height via `ffprobe`, and generates a 320px JPEG thumbnail for proper Telegram streaming.
  - Automatically compresses videos exceeding `49 MB` down to ~`45 MB` to stay within the Telegram Bot API file-size limit.
- **SQLite State & Error Resilience**:
  - Tracks monitored accounts, sent posts, and retryable failed downloads (skipped after 3 failures) in `videos.db`.
  - Alerts `ADMIN_ID` if a tracked TikTok account fails 10 consecutive checks.
- **Daily Database Backup**:
  - Sends `videos.db` to `ADMIN_ID` every day at `05:00` and writes rotating logs to `bot.log`.

## Commands & Usage

All management commands and buttons are restricted to `ADMIN_ID`:

| Command / Button | Description |
| --- | --- |
| `/start` | Display the admin reply keyboard and paginated list of tracked accounts |
| `/manage` / `📋 Список` | Browse tracked TikTok accounts with pagination and avatar-confirmed deletion |
| `➕ Добавить ссылку` | Prompt to send a `https://www.tiktok.com/@username` URL and immediately run a full scan |
| `📊 Статистика` | Show total tracked accounts and total sent publications |
| `/rescan` / `🔄 Перепроверить всё` | Reset `full_scraped` flags so all accounts undergo a full rescan |

## Tech Stack

- **Language**: Python 3.11+
- **Bot Framework**: `aiogram` 3.x
- **Downloading & Scraping**: `yt-dlp`, `curl_cffi`, `requests`, `beautifulsoup4`
- **Media Processing**: `ffmpeg`, `ffprobe`
- **Database & Config**: `sqlite3`, `python-dotenv`, `RotatingFileHandler`
- **Deployment**: Docker & Docker Compose

## Setup & Deployment

### 1. Configure Environment Variables

Copy `.env.example` to `.env` and fill in your values:

```env
BOT_TOKEN=your_bot_token_here
CHANNEL_ID=-100123456789
ADMIN_ID=123456789
CHECK_INTERVAL=1800
DELAY_BETWEEN_UPLOADS=20
```

- `BOT_TOKEN` — Telegram bot token (the bot must be an administrator in `CHANNEL_ID`)
- `CHANNEL_ID` — Target Telegram channel ID
- `ADMIN_ID` — Telegram user ID allowed to manage accounts and receive backups/alerts
- `CHECK_INTERVAL` — Polling interval in seconds (default `1800`)
- `DELAY_BETWEEN_UPLOADS` — Delay between consecutive channel posts in seconds (default `20`)

> **Note**: Optionally place a Netscape-format `tiktok_cookies.txt` file in the project root if TikTok restricts unauthenticated scraping.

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
├── main.py              # Bot handlers, TikTok scraper, FFmpeg pipeline, SQLite & scheduler
├── requirements.txt     # Python dependencies
├── .env.example         # Example environment configuration
├── Dockerfile           # Container image (Python 3.11 slim + ffmpeg)
├── docker-compose.yml   # Docker Compose service configuration
├── start.sh             # Optional bash restart loop script
├── LICENSE              # Apache License 2.0
└── NOTICE               # Attribution notice
```

## License & Attribution

This project is licensed under the **Apache License, Version 2.0** — see the [LICENSE](LICENSE) and [NOTICE](NOTICE) files for details.

- **Original Author**: [mriamys](https://github.com/mriamys)
- **Original Repository**: [https://github.com/mriamys/tik-tok_bot](https://github.com/mriamys/tik-tok_bot)

If you find this project useful, feel free to star or fork the repository on GitHub while keeping the attribution notices intact.
