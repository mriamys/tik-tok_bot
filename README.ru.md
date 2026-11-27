<p align="center">
  <a href="README.md">🇬🇧 English</a> • <b>🇷🇺 Русский</b> • <a href="README.uk.md">🇺🇦 Українська</a>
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

## Обзор

**TikTok Channel Bot** — автоматизированный Telegram-бот на Python и `aiogram` для мониторинга профилей TikTok и публикации новых постов в Telegram-канал. Бот периодически проверяет отслеживаемые аккаунты, скачивает видео и фото-карусели через `yt-dlp` (с имитацией Chrome через `curl_cffi`), обрабатывает медиафайлы с помощью `FFmpeg`/`FFprobe` и публикует их в хронологическом порядке.

## Возможности

- **Автоматический мониторинг профилей**:
  - Полное сканирование профиля при добавлении ссылки `https://www.tiktok.com/@username` и последующий опрос 30 последних публикаций каждые `CHECK_INTERVAL` секунд.
  - Хронологическая публикация (от старых к новым) с паузой `DELAY_BETWEEN_UPLOADS` и обработкой лимитов Telegram (`TelegramRetryAfter`).
- **Видео и фотопосты (photomode)**:
  - Скачивание видео через `yt-dlp` (`--impersonate chrome` и опционально `tiktok_cookies.txt`).
  - Резервный парсинг фото-каруселей TikTok с отправкой до 10 фотографий медиагруппой.
- **Обработка через FFmpeg и FFprobe**:
  - Ремуксинг MP4 без потери качества (`-c:v copy -c:a copy -movflags +faststart`, при ошибке — перекодирование `libx264` CRF 17), определение размеров через `ffprobe` и генерация превью 320px для корректного стриминга в Telegram.
  - Автоматическое сжатие видео тяжелее `49 МБ` до ~`45 МБ` для соблюдения лимита Telegram Bot API.
- **Учёт в SQLite и устойчивость к сбоям**:
  - Хранение аккаунтов, отправленных постов и счётчиков ошибок в `videos.db` (видео пропускается после 3 неудачных попыток скачивания).
  - Уведомление администратора `ADMIN_ID`, если аккаунт не отвечает 10 проверок подряд.
- **Ежедневный бэкап и логирование**:
  - Ежедневная отправка `videos.db` администратору в `05:00` и ротируемое логирование в `bot.log`.

## Команды и использование

Все команды и кнопки управления доступны только пользователю с `ADMIN_ID`:

| Команда / Кнопка | Описание |
| --- | --- |
| `/start` | Вывод reply-клавиатуры администратора и списка отслеживаемых аккаунтов |
| `/manage` / `📋 Список` | Просмотр списка аккаунтов с пагинацией и удалением (с подгрузкой аватарки) |
| `➕ Добавить ссылку` | Добавление профиля `https://www.tiktok.com/@username` и запуск полного сканирования |
| `📊 Статистика` | Количество отслеживаемых аккаунтов и отправленных публикаций |
| `/rescan` / `🔄 Перепроверить всё` | Сброс флага `full_scraped` для полной перепроверки всех профилей |

## Стек технологий

- **Язык**: Python 3.11+
- **Фреймворк бота**: `aiogram` 3.x
- **Загрузка и парсинг**: `yt-dlp`, `curl_cffi`, `requests`, `beautifulsoup4`
- **Обработка медиа**: `ffmpeg`, `ffprobe`
- **БД и конфигурация**: `sqlite3`, `python-dotenv`, `RotatingFileHandler`
- **Развёртывание**: Docker и Docker Compose

## Установка и запуск

### 1. Настройка переменных окружения

Скопируйте `.env.example` в `.env` и заполните значения:

```env
BOT_TOKEN=your_bot_token_here
CHANNEL_ID=-100123456789
ADMIN_ID=123456789
CHECK_INTERVAL=1800
DELAY_BETWEEN_UPLOADS=20
```

- `BOT_TOKEN` — токен Telegram-бота (бот должен быть администратором канала `CHANNEL_ID`)
- `CHANNEL_ID` — ID целевого Telegram-канала
- `ADMIN_ID` — Telegram ID администратора для управления ссылками и получения бэкапов/уведомлений
- `CHECK_INTERVAL` — интервал между проверками в секундах (по умолчанию `1800`)
- `DELAY_BETWEEN_UPLOADS` — задержка между публикациями в секундах (по умолчанию `20`)

> **Примечание**: при необходимости можно поместить файл `tiktok_cookies.txt` (формат Netscape) в корень проекта.

### 2. Запуск через Docker Compose

Убедитесь, что внешняя сеть `bots-net` создана (`docker network create bots-net`), затем выполните:

```bash
docker compose up -d --build
```

### 3. Локальный запуск

Убедитесь, что `ffmpeg` и `ffprobe` установлены и доступны в `PATH`, затем выполните:

```bash
python -m venv venv
# Windows: venv\Scripts\activate | Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
python main.py
```

## Структура проекта

```text
tik-tok_bot/
├── main.py              # Обработчики бота, парсер TikTok, пайплайн FFmpeg, SQLite и цикл проверок
├── requirements.txt     # Зависимости Python
├── .env.example         # Пример файла переменных окружения
├── Dockerfile           # Образ контейнера (Python 3.11 slim + ffmpeg)
├── docker-compose.yml   # Конфигурация Docker Compose
├── start.sh             # Опциональный bash-скрипт перезапуска
├── LICENSE              # Лицензия Apache 2.0
└── NOTICE               # Уведомление об авторстве
```

## Лицензия и авторство

Проект распространяется под лицензией **Apache License, Version 2.0** — подробности в файлах [LICENSE](LICENSE) и [NOTICE](NOTICE).

- **Оригинальный автор**: [mriamys](https://github.com/mriamys)
- **Оригинальный репозиторий**: [https://github.com/mriamys/tik-tok_bot](https://github.com/mriamys/tik-tok_bot)

Если проект оказался полезен, вы можете поставить звезду или сделать Fork на GitHub с сохранением уведомлений об авторстве.
