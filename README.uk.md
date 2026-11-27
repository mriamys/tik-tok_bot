<p align="center">
  <a href="README.md">🇬🇧 English</a> • <a href="README.ru.md">🇷🇺 Русский</a> • <b>🇺🇦 Українська</b>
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

## Огляд

**TikTok Channel Bot** — автоматизований Telegram-бот на Python та `aiogram` для моніторингу профілів TikTok і публікації нових дописів у Telegram-канал. Бот періодично перевіряє відстежувані акаунти, завантажує відео та фото-каруселі через `yt-dlp` (з імітацією Chrome через `curl_cffi`), обробляє медіа за допомогою `FFmpeg`/`FFprobe` та публікує їх у хронологічному порядку.

## Можливості

- **Автоматичний моніторинг профілів**:
  - Повне сканування профілю при додаванні посилання `https://www.tiktok.com/@username` та подальше опитування 30 останніх публікацій кожні `CHECK_INTERVAL` секунд.
  - Хронологічна публікація (від старіших до новіших) із паузою `DELAY_BETWEEN_UPLOADS` та обробкою лімітів Telegram (`TelegramRetryAfter`).
- **Відео та фотопости (photomode)**:
  - Завантаження відео через `yt-dlp` (`--impersonate chrome` та опційно `tiktok_cookies.txt`).
  - Резервний парсинг фото-каруселей TikTok із надсиланням до 10 зображень медіагрупою.
- **Обробка через FFmpeg і FFprobe**:
  - Ремуксинг MP4 без втрати якості (`-c:v copy -c:a copy -movflags +faststart`, у разі помилки — перекодування `libx264` CRF 17), визначення розмірів через `ffprobe` і генерація прев'ю 320px для коректного стримінгу в Telegram.
  - Автоматичне стискання відео понад `49 МБ` до ~`45 МБ` для дотримання ліміту Telegram Bot API.
- **Облік у SQLite та стійкість до збоїв**:
  - Зберігання акаунтів, надісланих постів та лічильників помилок у `videos.db` (відео пропускається після 3 невдалих спроб завантаження).
  - Сповіщення адміністратора `ADMIN_ID`, якщо акаунт не відповідає 10 перевірок поспіль.
- **Щоденний бекап і логування**:
  - Щоденне надсилання `videos.db` адміністратору о `05:00` та ротоване логування у `bot.log`.

## Команди та використання

Усі команди та кнопки керування доступні лише користувачу з `ADMIN_ID`:

| Команда / Кнопка | Опис |
| --- | --- |
| `/start` | Виведення reply-клавіатури адміністратора та списку відстежуваних акаунтів |
| `/manage` / `📋 Список` | Перегляд списку акаунтів із пагінацією та видаленням (із завантаженням аватарки) |
| `➕ Добавить ссылку` | Додавання профілю `https://www.tiktok.com/@username` і запуск повного сканування |
| `📊 Статистика` | Кількість відстежуваних акаунтів та надісланих публікацій |
| `/rescan` / `🔄 Перепроверить всё` | Скидання прапорця `full_scraped` для повної повторної перевірки всіх профілів |

## Стек технологій

- **Мова**: Python 3.11+
- **Фреймворк бота**: `aiogram` 3.x
- **Завантаження та парсинг**: `yt-dlp`, `curl_cffi`, `requests`, `beautifulsoup4`
- **Обробка медіа**: `ffmpeg`, `ffprobe`
- **БД і конфігурація**: `sqlite3`, `python-dotenv`, `RotatingFileHandler`
- **Розгортання**: Docker і Docker Compose

## Встановлення та запуск

### 1. Налаштування змінних середовища

Скопіюйте `.env.example` у `.env` та заповніть значення:

```env
BOT_TOKEN=your_bot_token_here
CHANNEL_ID=-100123456789
ADMIN_ID=123456789
CHECK_INTERVAL=1800
DELAY_BETWEEN_UPLOADS=20
```

- `BOT_TOKEN` — токен Telegram-бота (бот має бути адміністратором каналу `CHANNEL_ID`)
- `CHANNEL_ID` — ID цільового Telegram-каналу
- `ADMIN_ID` — Telegram ID адміністратора для керування посиланнями та отримання бекапів/сповіщень
- `CHECK_INTERVAL` — інтервал між перевірками в секундах (типово `1800`)
- `DELAY_BETWEEN_UPLOADS` — затримка між публікаціями в секундах (типово `20`)

> **Примітка**: за потреби можна розмістити файл `tiktok_cookies.txt` (формат Netscape) у корені проєкту.

### 2. Запуск через Docker Compose

Переконайтеся, що зовнішня мережа `bots-net` створена (`docker network create bots-net`), потім виконайте:

```bash
docker compose up -d --build
```

### 3. Локальний запуск

Переконайтеся, що `ffmpeg` і `ffprobe` встановлені та доступні в `PATH`, потім виконайте:

```bash
python -m venv venv
# Windows: venv\Scripts\activate | Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
python main.py
```

## Структура проєкту

```text
tik-tok_bot/
├── main.py              # Обробники бота, парсер TikTok, пайплайн FFmpeg, SQLite і цикл перевірок
├── requirements.txt     # Залежності Python
├── .env.example         # Приклад файлу змінних середовища
├── Dockerfile           # Образ контейнера (Python 3.11 slim + ffmpeg)
├── docker-compose.yml   # Конфігурація Docker Compose
├── start.sh             # Опційний bash-скрипт перезапуску
├── LICENSE              # Ліцензія Apache 2.0
└── NOTICE               # Повідомлення про авторство
```

## Ліцензія та авторство

Проєкт поширюється за ліцензією **Apache License, Version 2.0** — подробиці у файлах [LICENSE](LICENSE) та [NOTICE](NOTICE).

- **Оригінальний автор**: [mriamys](https://github.com/mriamys)
- **Оригінальний репозиторій**: [https://github.com/mriamys/tik-tok_bot](https://github.com/mriamys/tik-tok_bot)

Якщо проєкт став у пригоді, ви можете поставити зірку або зробити Fork на GitHub зі збереженням повідомлень про авторство.
