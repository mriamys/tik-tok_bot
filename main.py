import sys
import html
import logging
import asyncio
import os
from dotenv import load_dotenv

# Загрузка переменных окружения
load_dotenv()
import sqlite3
import glob
import re
import subprocess
from datetime import datetime, timedelta
import urllib.request
import math
import requests
from bs4 import BeautifulSoup
import json
from logging.handlers import RotatingFileHandler

from aiogram import Bot, Dispatcher, exceptions
from aiogram.types import (
    FSInputFile, Message, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardButton,
    URLInputFile, InputMediaPhoto, BotCommand,
    InlineQuery, InlineQueryResultArticle, InputTextMessageContent
)
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder

from webapp import fetch_tiktok_video_stats, start_webapp_server

# --- КОНФИГУРАЦИЯ ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
BOT_USERNAME = os.getenv("BOT_USERNAME", "download_dme_bot")
MINIAPP_SHORT_NAME = os.getenv("MINIAPP_SHORT_NAME", "comments")
WEBAPP_PORT = int(os.getenv("WEBAPP_PORT", "8095"))
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "-1003334578127"))
ADMIN_ID = int(os.getenv("ADMIN_ID", "723550550"))  # Ваш ID для управления ссылками
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "1800"))
DELAY_BETWEEN_UPLOADS = int(os.getenv("DELAY_BETWEEN_UPLOADS", "20"))
MAX_FILE_SIZE_MB = 49  # Лимит Телеграма для ботов (50 МБ минус запас)
FAIL_ALERT_THRESHOLD = int(os.getenv("FAIL_ALERT_THRESHOLD", "10"))
FAIL_REPEAT_HOURS = int(os.getenv("FAIL_REPEAT_HOURS", "24"))
COOKIES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tiktok_cookies.txt")
DB_PATH = "videos.db"

# Поддержка цветных кнопок Telegram Bot API (aiogram 3.31+)
SUPPORTS_INLINE_STYLE = "style" in getattr(InlineKeyboardButton, "model_fields", {})
SUPPORTS_REPLY_STYLE = "style" in getattr(KeyboardButton, "model_fields", {})

# Блокировки для исключения параллельного дублирования скачиваний
processing_accounts = set()
_upload_lock = None


def get_upload_lock():
    """Ленивое создание asyncio.Lock для последовательного скачивания и отправки в канал."""
    global _upload_lock
    if _upload_lock is None:
        _upload_lock = asyncio.Lock()
    return _upload_lock


def make_inline_btn(text: str, style: str = None, **kwargs) -> InlineKeyboardButton:
    """Создаёт InlineKeyboardButton с поддержкой цветного стиля Bot API."""
    if style and SUPPORTS_INLINE_STYLE:
        kwargs["style"] = style
    return InlineKeyboardButton(text=text, **kwargs)


def make_reply_btn(text: str, style: str = None, **kwargs) -> KeyboardButton:
    """Создаёт KeyboardButton с поддержкой цветного стиля Bot API."""
    if style and SUPPORTS_REPLY_STYLE:
        kwargs["style"] = style
    return KeyboardButton(text=text, **kwargs)


# --- ЛОГИРОВАНИЕ ---
log_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
log_file = 'bot.log'

file_handler = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding='utf-8')
file_handler.setFormatter(log_formatter)
file_handler.setLevel(logging.INFO)

console_handler = logging.StreamHandler()
console_handler.setFormatter(log_formatter)
console_handler.setLevel(logging.INFO)

logging.basicConfig(
    level=logging.INFO,
    handlers=[file_handler, console_handler]
)
logger = logging.getLogger(__name__)


# --- БАЗА ДАННЫХ ---
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sent_videos (
            video_id TEXT PRIMARY KEY,
            account_url TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tiktok_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT UNIQUE NOT NULL,
            full_scraped INTEGER DEFAULT 0
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS failed_videos (
            video_id TEXT PRIMARY KEY,
            fail_count INTEGER DEFAULT 1,
            last_fail_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS account_failures (
            url TEXT PRIMARY KEY,
            consecutive_fails INTEGER DEFAULT 0,
            notified INTEGER DEFAULT 0,
            last_fail_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_notified_at TEXT,
            last_error TEXT,
            muted_until TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS channel_posts (
            video_id TEXT PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            video_url TEXT NOT NULL,
            posted_at TEXT NOT NULL,
            last_updated_at TEXT,
            last_plays INTEGER DEFAULT 0,
            last_likes INTEGER DEFAULT 0,
            last_comments INTEGER DEFAULT 0
        )
    """)
    # Миграция tiktok_accounts
    cursor.execute("PRAGMA table_info(tiktok_accounts)")
    acc_cols = [row[1] for row in cursor.fetchall()]
    if "full_scraped" not in acc_cols:
        cursor.execute("ALTER TABLE tiktok_accounts ADD COLUMN full_scraped INTEGER DEFAULT 0")

    # Миграция account_failures (повторные уведомления, причина ошибки, отложение)
    cursor.execute("PRAGMA table_info(account_failures)")
    fail_cols = [row[1] for row in cursor.fetchall()]
    if "last_notified_at" not in fail_cols:
        cursor.execute("ALTER TABLE account_failures ADD COLUMN last_notified_at TEXT")
    if "last_error" not in fail_cols:
        cursor.execute("ALTER TABLE account_failures ADD COLUMN last_error TEXT")
    if "muted_until" not in fail_cols:
        cursor.execute("ALTER TABLE account_failures ADD COLUMN muted_until TEXT")

    conn.commit()
    conn.close()


def is_video_sent(video_id):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT video_id FROM sent_videos WHERE video_id = ?", (video_id,))
    result = cursor.fetchone()
    conn.close()
    return result is not None


def mark_video_sent(video_id, account_url):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO sent_videos (video_id, account_url) VALUES (?, ?)", (video_id, account_url))
    conn.commit()
    conn.close()


def save_channel_post(video_id: str, chat_id: int, message_id: int, video_url: str, stats: dict = None):
    """Сохраняет ID сообщения поста в канале для автообновления статистики под видео."""
    st = stats or {}
    now_iso = datetime.now().isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO channel_posts
            (video_id, chat_id, message_id, video_url, posted_at, last_updated_at, last_plays, last_likes, last_comments)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(video_id) DO UPDATE SET
            chat_id = excluded.chat_id,
            message_id = excluded.message_id,
            video_url = excluded.video_url,
            last_updated_at = excluded.last_updated_at,
            last_plays = excluded.last_plays,
            last_likes = excluded.last_likes,
            last_comments = excluded.last_comments
        """,
        (
            str(video_id),
            int(chat_id),
            int(message_id),
            video_url,
            now_iso,
            now_iso,
            int(st.get("playCount") or 0),
            int(st.get("diggCount") or 0),
            int(st.get("commentCount") or 0),
        ),
    )
    conn.commit()
    conn.close()


def get_channel_post(video_id: str):
    """Возвращает (chat_id, message_id, video_url, last_plays, last_likes, last_comments) или None."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT chat_id, message_id, video_url, last_plays, last_likes, last_comments FROM channel_posts WHERE video_id = ?",
        (str(video_id),),
    )
    row = cursor.fetchone()
    conn.close()
    return row


def get_stored_video_url(video_id: str):
    """Находит URL видео по video_id в channel_posts или sent_videos."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT video_url FROM channel_posts WHERE video_id = ?", (str(video_id),))
    row = cursor.fetchone()
    if row and row[0]:
        conn.close()
        return row[0]
    cursor.execute("SELECT account_url FROM sent_videos WHERE video_id = ?", (str(video_id),))
    row = cursor.fetchone()
    conn.close()
    if row and row[0]:
        return f"{row[0].rstrip('/')}/video/{video_id}"
    return None


def update_channel_post_stats_db(video_id: str, plays: int, likes: int, comments: int):
    now_iso = datetime.now().isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE channel_posts
        SET last_updated_at = ?, last_plays = ?, last_likes = ?, last_comments = ?
        WHERE video_id = ?
        """,
        (now_iso, int(plays), int(likes), int(comments), str(video_id)),
    )
    conn.commit()
    conn.close()


def get_posts_due_for_stats_refresh(max_items: int = 15):
    """
    Возвращает свежие посты (до 48 часов), для которых пора обновить кнопку со статистикой:
    - возраст < 1 ч -> каждые 15 мин
    - возраст < 6 ч -> каждый 1 ч
    - возраст < 24 ч -> каждые 3 ч
    - возраст <= 48 ч -> каждые 12 ч
    """
    now = datetime.now()
    cutoff = (now - timedelta(hours=48)).isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT video_id, chat_id, message_id, video_url, posted_at, last_updated_at,
               last_plays, last_likes, last_comments
        FROM channel_posts
        WHERE posted_at >= ?
        ORDER BY posted_at DESC
        """,
        (cutoff,),
    )
    rows = cursor.fetchall()
    conn.close()

    due = []
    for row in rows:
        vid, chat_id, msg_id, url, posted_at, last_upd, plays, likes, comms = row
        try:
            posted_dt = datetime.fromisoformat(posted_at)
            age_hours = (now - posted_dt).total_seconds() / 3600.0
            last_dt = datetime.fromisoformat(last_upd) if last_upd else posted_dt
            since_upd_min = (now - last_dt).total_seconds() / 60.0
        except ValueError:
            continue

        if age_hours < 1:
            interval_min = 15
        elif age_hours < 6:
            interval_min = 60
        elif age_hours < 24:
            interval_min = 180
        else:
            interval_min = 720

        if since_upd_min >= interval_min:
            due.append(row)
            if len(due) >= max_items:
                break
    return due


def format_compact_number(n) -> str:
    """Форматирует числа вида 12450 -> 12.4K, 1500000 -> 1.5M."""
    try:
        n = int(n or 0)
    except (ValueError, TypeError):
        return "0"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return str(n)


def get_miniapp_url(video_id: str) -> str:
    """Прямая ссылка на Mini App шторку комментариев поверх канала."""
    return f"https://t.me/{BOT_USERNAME}/{MINIAPP_SHORT_NAME}?startapp=v_{video_id}"


def build_video_channel_markup(video_id: str, stats: dict = None):
    """Кнопка под постом в канале: живые метрики + открытие шторки комментариев."""
    st = stats or {}
    plays = int(st.get("playCount") or 0)
    likes = int(st.get("diggCount") or 0)
    comms = int(st.get("commentCount") or 0)

    if plays > 0 or likes > 0 or comms > 0:
        label = f"👁 {format_compact_number(plays)}  •  ❤️ {format_compact_number(likes)}  •  💬 {format_compact_number(comms)}"
    else:
        label = "💬 Комментарии и статистика"

    kb = InlineKeyboardBuilder()
    kb.row(make_inline_btn(label, url=get_miniapp_url(video_id)))
    return kb.as_markup()


def is_account_fully_scraped(account_url):
    """Проверяет, было ли выполнено полное сканирование всех видео профиля."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT full_scraped FROM tiktok_accounts WHERE url = ?", (account_url,))
    row = cursor.fetchone()
    conn.close()
    return bool(row and row[0] == 1)


def mark_account_fully_scraped(account_url):
    """Отмечает аккаунт как полностью просканированный."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("UPDATE tiktok_accounts SET full_scraped = 1 WHERE url = ?", (account_url,))
    conn.commit()
    conn.close()


def reset_account_for_rescan(account_url):
    """Сбрасывает флаг полного сканирования для одного аккаунта."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("UPDATE tiktok_accounts SET full_scraped = 0 WHERE url = ?", (account_url,))
    conn.commit()
    conn.close()


def reset_all_accounts_for_rescan():
    """Сбрасывает флаг полного сканирования для всех аккаунтов."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("UPDATE tiktok_accounts SET full_scraped = 0")
    conn.commit()
    conn.close()


def get_all_accounts():
    """Получить все URL аккаунтов из базы."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT url FROM tiktok_accounts ORDER BY url")
    accounts = [row[0] for row in cursor.fetchall()]
    conn.close()
    return accounts


def get_accounts_detailed():
    """
    Возвращает список словарей по всем аккаунтам:
    id, url, username, full_scraped, sent_count, consecutive_fails,
    last_error, last_notified_at, muted_until, is_processing.
    """
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT
            a.id,
            a.url,
            COALESCE(a.full_scraped, 0),
            COALESCE(s.cnt, 0),
            COALESCE(f.consecutive_fails, 0),
            f.last_error,
            f.last_notified_at,
            f.muted_until
        FROM tiktok_accounts a
        LEFT JOIN (
            SELECT account_url, COUNT(*) AS cnt
            FROM sent_videos
            GROUP BY account_url
        ) s ON s.account_url = a.url
        LEFT JOIN account_failures f ON f.url = a.url
        ORDER BY
            CASE WHEN COALESCE(f.consecutive_fails, 0) > 0 THEN 0 ELSE 1 END,
            a.url ASC
    """)
    rows = cursor.fetchall()
    conn.close()

    result = []
    for row in rows:
        acc_id, url, full_scraped, sent_cnt, fails, last_err, last_notif, muted_until = row
        username = url.replace("https://www.tiktok.com/@", "")
        result.append({
            "id": acc_id,
            "url": url,
            "username": username,
            "full_scraped": bool(full_scraped),
            "sent_count": sent_cnt,
            "consecutive_fails": fails,
            "last_error": last_err or "",
            "last_notified_at": last_notif,
            "muted_until": muted_until,
            "is_processing": url in processing_accounts,
        })
    return result


def get_account_by_id(account_id: int):
    """Получить подробную информацию по одному аккаунту по его ID."""
    for acc in get_accounts_detailed():
        if acc["id"] == account_id:
            return acc
    return None


def get_account_id_by_url(url: str):
    """Получить ID аккаунта по URL."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM tiktok_accounts WHERE url = ?", (url,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else None


def get_stats():
    """Получить расширенную статистику базы данных."""
    detailed = get_accounts_detailed()
    total_accounts = len(detailed)
    problem_accounts = sum(1 for a in detailed if a["consecutive_fails"] > 0)
    scanning_accounts = sum(
        1 for a in detailed if (not a["full_scraped"] or a["is_processing"]) and a["consecutive_fails"] == 0
    )
    healthy_accounts = total_accounts - problem_accounts - scanning_accounts

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM sent_videos")
    total_sent = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM failed_videos WHERE fail_count >= 3")
    total_failed_videos = cursor.fetchone()[0]
    conn.close()

    return {
        "total_accounts": total_accounts,
        "healthy_accounts": healthy_accounts,
        "problem_accounts": problem_accounts,
        "scanning_accounts": scanning_accounts,
        "total_sent": total_sent,
        "total_failed_videos": total_failed_videos,
    }


def add_account(url):
    """Добавить новый аккаунт."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO tiktok_accounts (url, full_scraped) VALUES (?, 0)", (url,))
        conn.commit()
        conn.close()
        return True
    except sqlite3.IntegrityError:
        conn.close()
        return False


def delete_account(url):
    """Удалить аккаунт."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM tiktok_accounts WHERE url = ?", (url,))
    affected = cursor.rowcount
    cursor.execute("DELETE FROM account_failures WHERE url = ?", (url,))
    conn.commit()
    conn.close()
    return affected > 0


def delete_account_by_id(account_id: int):
    """Удалить аккаунт по ID. Возвращает URL удалённого аккаунта или None."""
    acc = get_account_by_id(account_id)
    if not acc:
        return None
    if delete_account(acc["url"]):
        return acc["url"]
    return None


def is_video_failed(video_id):
    """Проверить, слишком ли много попыток скачать видео."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT fail_count FROM failed_videos WHERE video_id = ?", (video_id,))
    result = cursor.fetchone()
    conn.close()
    return bool(result and result[0] >= 3)  # Пропускаем видео после 3 неудачных попыток


def mark_video_failed(video_id):
    """Отметить видео как не скачиваемое."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO failed_videos (video_id, fail_count)
        VALUES (?, 1)
        ON CONFLICT(video_id) DO UPDATE SET
            fail_count = fail_count + 1,
            last_fail_time = CURRENT_TIMESTAMP
    """, (video_id,))
    conn.commit()
    conn.close()


def record_account_success(url):
    """Сбросить счётчик неудач для аккаунта (видео найдены)."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE account_failures
        SET consecutive_fails = 0, notified = 0, last_notified_at = NULL,
            last_error = NULL, muted_until = NULL
        WHERE url = ?
        """,
        (url,),
    )
    conn.commit()
    conn.close()


def record_account_failure(url, error_reason: str = ""):
    """
    Увеличить счётчик последовательных неудач для аккаунта и сохранить причину.
    Возвращает (consecutive_fails, last_notified_at, muted_until).
    """
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO account_failures (url, consecutive_fails, notified, last_error)
        VALUES (?, 1, 0, ?)
        ON CONFLICT(url) DO UPDATE SET
            consecutive_fails = consecutive_fails + 1,
            last_fail_time = CURRENT_TIMESTAMP,
            last_error = CASE WHEN excluded.last_error != '' THEN excluded.last_error ELSE account_failures.last_error END
        """,
        (url, error_reason),
    )
    conn.commit()
    cursor.execute(
        "SELECT consecutive_fails, last_notified_at, muted_until FROM account_failures WHERE url = ?",
        (url,),
    )
    row = cursor.fetchone()
    conn.close()
    return row if row else (0, None, None)


def mark_account_notified(url):
    """Записать время последнего уведомления об аккаунте."""
    now_iso = datetime.now().isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE account_failures SET notified = 1, last_notified_at = ? WHERE url = ?",
        (now_iso, url),
    )
    conn.commit()
    conn.close()


def mute_account_notifications(url, days: int = 7):
    """Отложить повторные уведомления для аккаунта на указанное количество дней."""
    until_iso = (datetime.now() + timedelta(days=days)).isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO account_failures (url, consecutive_fails, notified, muted_until)
        VALUES (?, 0, 1, ?)
        ON CONFLICT(url) DO UPDATE SET muted_until = excluded.muted_until
        """,
        (url, until_iso),
    )
    conn.commit()
    conn.close()
    return until_iso


def should_notify_account_down(fails: int, last_notified_at: str, muted_until: str) -> bool:
    """
    Решает, нужно ли отправлять уведомление (первичное или повторное) о неработающем аккаунте.
    """
    if fails < FAIL_ALERT_THRESHOLD:
        return False

    now = datetime.now()
    if muted_until:
        try:
            if now < datetime.fromisoformat(muted_until):
                return False
        except ValueError:
            pass

    if not last_notified_at:
        return True

    try:
        last_dt = datetime.fromisoformat(last_notified_at)
        return (now - last_dt) >= timedelta(hours=FAIL_REPEAT_HOURS)
    except ValueError:
        return True


# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
def clean_hashtags(text):
    if not text:
        return ""
    text = re.sub(r'#\S+', '', text).strip()
    return re.sub(r'\n\s*\n', '\n', text)


def build_caption(date_str: str, title: str, author: str, video_url: str, max_len: int = 1024) -> str:
    """
    Собирает безопасную HTML-подпись для Telegram с экранированием спецсимволов
    и строгим соблюдением лимита Telegram в 1024 символа.
    """
    safe_date = html.escape(str(date_str or ""), quote=False)
    safe_author = html.escape(str(author or "TikTok"), quote=False)
    safe_url = html.escape(str(video_url or ""), quote=True)

    header = f"📅 <b>{safe_date}</b>\n"
    footer = f"\n\n👤 Канал: <b>{safe_author}</b>\nИсточник: <a href='{safe_url}'>TikTok</a>"

    # Лимит Telegram считается по длине итогового текста (без тегов), но учитываем запас
    plain_overhead = len(f"📅 {date_str}\n\n\n👤 Канал: {author}\nИсточник: TikTok")
    max_title_chars = max(0, max_len - plain_overhead - 20)

    clean_t = (title or "").strip()
    if len(clean_t) > max_title_chars:
        clean_t = clean_t[:max(0, max_title_chars - 1)].rstrip() + "…"

    safe_title = html.escape(clean_t, quote=False)
    caption = f"{header}{safe_title}{footer}" if safe_title else f"{header.rstrip()}{footer}"
    return caption


def classify_ytdlp_error(stderr: str) -> str:
    """Переводит техническую ошибку yt-dlp в понятную причину на русском."""
    if not stderr:
        return "Пустой ответ от TikTok"
    low = stderr.lower()
    if "private" in low or "10222" in low:
        return "🔒 Приватный аккаунт (или скрыты все видео)"
    if "does not have any videos" in low:
        return "📭 На профиле нет видео"
    if "10221" in low or "suspended" in low or "banned" in low:
        return "🚫 Аккаунт заблокирован TikTok"
    if "209002" in low or "not exist" in low or "couldn't find" in low or "unable to extract secondary user id" in low:
        return "❓ Аккаунт удалён, заблокирован или сменил ник"
    if "timed out" in low or "timeout" in low:
        return "⏱ Таймаут ответа от TikTok"
    first_line = stderr.strip().splitlines()[0]
    return first_line[:160]


def format_timestamp(timestamp, date_str):
    if timestamp:
        try:
            dt = datetime.fromtimestamp(timestamp)
            return dt.strftime("%d.%m.%Y")
        except Exception:
            pass
    if date_str and len(date_str) == 8:
        return f"{date_str[6:8]}.{date_str[4:6]}.{date_str[0:4]}"
    return datetime.now().strftime("%d.%m.%Y")


def cleanup_files(video_id):
    """Удаление всех временных файлов, связанных с video_id."""
    files = glob.glob(f"{video_id}*")
    for f in files:
        try:
            os.remove(f)
        except Exception as e:
            logger.error(f"Не удалось удалить {f}: {e}")


def get_video_dimensions(file_path):
    """Получить реальные размеры видео через ffprobe."""
    try:
        cmd = [
            'ffprobe', '-v', 'error',
            '-select_streams', 'v:0',
            '-show_entries', 'stream=width,height',
            '-of', 'csv=p=0', file_path
        ]
        result = subprocess.run(
            cmd,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=10
        )
        if result.returncode == 0:
            w, h = result.stdout.strip().split(',')
            return int(w), int(h)
    except Exception as e:
        logger.error(f"Ошибка получения размеров {file_path}: {e}")
    return None, None


def generate_thumbnail(video_file, thumb_file):
    """
    Генерация JPEG-превью для видео (макс. 320px по длинной стороне).
    Telegram требует thumbnail <= 320x320, JPEG.
    """
    try:
        cmd = [
            'ffmpeg', '-i', video_file,
            '-ss', '00:00:01.000',
            '-vframes', '1',
            '-vf', r'scale=if(gt(iw\,ih)\,320\,-2):if(gt(iw\,ih)\,-2\,320)',
            '-q:v', '3',
            '-y',
            thumb_file
        ]
        result = subprocess.run(
            cmd,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=30
        )
        if result.returncode == 0 and os.path.exists(thumb_file):
            logger.info(f"✅ Thumbnail создан: {thumb_file}")
            return True
        else:
            logger.warning(f"Не удалось создать thumbnail: {result.stderr}")
            return False
    except Exception as e:
        logger.error(f"Ошибка создания thumbnail: {e}")
        return False


def reprocess_video_ffmpeg(input_file, output_file):
    """
    Ремуксинг видео для совместимости с Telegram без потери качества.
    1. Копируем видео- и аудиопотоки без перекодирования (-c copy).
    2. Устанавливаем movflags +faststart для быстрого стриминга.
    3. Если copy-режим не сработал, делаем быстрый re-encode (CRF 20, preset fast).
    """
    try:
        cmd_copy = [
            "ffmpeg",
            "-i", input_file,
            "-c:v", "copy",
            "-c:a", "copy",
            "-movflags", "+faststart",
            "-y",
            output_file,
        ]

        logger.info(f"Запуск ffmpeg ремуксинг (copy): {input_file} -> {output_file}")
        result = subprocess.run(
            cmd_copy,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=120
        )

        if result.returncode == 0 and os.path.exists(output_file):
            logger.info(f"✅ Видео ремукснуто без потерь: {output_file}")
            return True

        logger.warning(f"Copy-режим не удался, пробуем re-encode: {result.stderr[:300]}")

        cmd_reencode = [
            "ffmpeg",
            "-i", input_file,
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-crf", "20",
            "-preset", "fast",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            "-y",
            output_file,
        ]

        logger.info(f"Запуск ffmpeg re-encode: {input_file} -> {output_file}")
        result = subprocess.run(
            cmd_reencode,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=600
        )

        if result.returncode == 0:
            logger.info(f"✅ Видео переобработано: {output_file}")
            return True

        logger.error(f"❌ Ошибка ffmpeg re-encode: {result.stderr}")
        return False

    except Exception as e:
        logger.error(f"Ошибка при переобработке видео: {e}")
        return False


def compress_video_to_size(input_file, output_file, target_mb=44):
    """
    Быстрое сжатие видео до требуемого размера (в МБ).
    Использует -preset veryfast (в 4-5 раз быстрее стандартного) и при низком битрейте
    масштабирует до 720p, чтобы уложиться в таймаут на VPS без потери чёткости.
    """
    try:
        cmd_dur = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'csv=p=0', input_file
        ]
        res = subprocess.run(
            cmd_dur,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=10
        )
        dur_str = res.stdout.strip()
        if not dur_str:
            return False
        duration = float(dur_str)
        if duration <= 0:
            return False

        audio_kbps = 96 if duration > 300 else 128
        target_bitrate_kbps = int((target_mb * 8192) / duration) - audio_kbps
        if target_bitrate_kbps < 200:
            target_bitrate_kbps = 200

        cmd_compress = [
            'ffmpeg', '-i', input_file,
            '-c:v', 'libx264',
            '-preset', 'veryfast',
            '-pix_fmt', 'yuv420p',
        ]
        if target_bitrate_kbps < 1000:
            cmd_compress.extend(['-vf', "scale='min(720,iw)':-2"])

        cmd_compress.extend([
            '-b:v', f'{target_bitrate_kbps}k',
            '-maxrate', f'{int(target_bitrate_kbps * 1.4)}k',
            '-bufsize', f'{target_bitrate_kbps * 2}k',
            '-c:a', 'aac',
            '-b:a', f'{audio_kbps}k',
            '-movflags', '+faststart',
            '-y', output_file
        ])
        result = subprocess.run(
            cmd_compress,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=600
        )
        return result.returncode == 0 and os.path.exists(output_file)
    except Exception as e:
        logger.error(f"Ошибка сжатия {input_file}: {e}")
        return False


# --- ФУНКЦИИ TIKTOK ---
def get_tiktok_avatar(username):
    """Пытаемся вытащить аватарку аккаунта через парсинг страницы."""
    url = f"https://www.tiktok.com/@{username}"
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
        'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7'
    }
    try:
        response = requests.get(url, headers=headers, timeout=10)
        soup = BeautifulSoup(response.text, 'html.parser')
        data_script = soup.find('script', id='__UNIVERSAL_DATA_FOR_REHYDRATION__')

        if data_script and data_script.string:
            data = json.loads(data_script.string)
            user_detail = data.get('__DEFAULT_SCOPE__', {}).get('webapp.user-detail', {})
            user_info = user_detail.get('userInfo', {}).get('user', {})
            avatar_url = user_info.get('avatarLarger') or user_info.get('avatarMedium') or user_info.get('avatarThumb')
            return avatar_url
    except Exception as e:
        logger.error(f"Ошибка получения аватарки {username}: {e}")
    return None


def download_tiktok_photos(video_url, video_id):
    """
    Скачивание фото для постов-каруселей (photomode / слайдшоу) TikTok.
    Возвращает структуру со списком локальных путей к изображениям или None.
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    }
    req = urllib.request.Request(video_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            html_body = resp.read().decode('utf-8', errors='ignore')

        m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', html_body)
        if not m:
            return None
        data = json.loads(m.group(1))
        detail = data.get('__DEFAULT_SCOPE__', {}).get('webapp.video-detail', {})
        item_struct = detail.get('itemInfo', {}).get('itemStruct', {})

        image_post = item_struct.get('imagePost') or item_struct.get('imagePostInfo')
        if not image_post:
            return None

        images = image_post.get('images', [])
        if not images:
            return None

        downloaded_images = []
        for idx, img in enumerate(images[:10]):
            urls = img.get('imageURL', {}).get('urlList', [])
            if not urls:
                continue
            img_url = urls[0]
            img_path = f"{video_id}_img_{idx}.jpg"
            try:
                img_req = urllib.request.Request(img_url, headers=headers)
                with urllib.request.urlopen(img_req, timeout=15) as img_resp:
                    with open(img_path, 'wb') as f:
                        f.write(img_resp.read())
                if os.path.exists(img_path) and os.path.getsize(img_path) > 0:
                    downloaded_images.append(img_path)
            except Exception as e:
                logger.error(f"Не удалось сохранить фото {img_url}: {e}")

        if not downloaded_images:
            return None

        author = (
            item_struct.get('author', {}).get('nickname')
            or item_struct.get('author', {}).get('uniqueId')
            or "TikTok"
        )
        desc = item_struct.get('desc', '')
        ts = item_struct.get('createTime')
        clean_title = clean_hashtags(desc)
        final_date = format_timestamp(ts, None)

        raw_stats = item_struct.get('stats') or {}
        photo_stats = {
            'playCount': int(raw_stats.get('playCount') or 0),
            'diggCount': int(raw_stats.get('diggCount') or 0),
            'commentCount': int(raw_stats.get('commentCount') or 0),
        }

        return {
            'images': downloaded_images,
            'title': clean_title,
            'date': final_date,
            'author': author,
            'stats': photo_stats
        }
    except Exception as e:
        logger.error(f"Ошибка загрузки фотопоста {video_id}: {e}")
        return None


def get_channel_videos(url, full_scan=False):
    """
    Получение списка видеороликов с канала.
    Возвращает кортеж (entries, error_reason).
    """
    timeout_sec = 600 if full_scan else 60

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--dump-json",
        "--flat-playlist",
        "--ignore-errors",
        "--quiet",
        "--impersonate", "chrome",
    ]
    if not full_scan:
        cmd.extend(["--playlist-end", "30"])

    if os.path.exists(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0:
        cmd.extend(["--cookies", COOKIES_FILE])

    cmd.append(url)

    try:
        result = subprocess.run(
            cmd,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=timeout_sec
        )
        if result.returncode != 0 and not result.stdout.strip():
            logger.error(f"Ошибка yt-dlp для {url}: {result.stderr[:200]}")
            return [], classify_ytdlp_error(result.stderr)

        entries = []
        for line in result.stdout.strip().split('\n'):
            if line:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        if not entries:
            return [], classify_ytdlp_error(result.stderr)
        return entries, ""
    except subprocess.TimeoutExpired:
        logger.error(f"Таймаут ({timeout_sec}с) при получении видео для {url}")
        return [], f"⏱ Таймаут ({timeout_sec}с) при получении списка видео"
    except Exception as e:
        logger.error(f"Ошибка выполнения yt-dlp для {url}: {e}")
        return [], str(e)[:160]


def process_and_download(video_url, video_id):
    """
    Скачивание и обработка публикации TikTok (видео или фото-карусель).
    """
    cleanup_files(video_id)
    filename_template = f"{video_id}.%(ext)s"
    temp_file = f"{video_id}_temp.mp4"
    final_file = f"{video_id}.mp4"
    thumb_file = f"{video_id}_thumb.jpg"

    cookies_args = []
    if os.path.exists(COOKIES_FILE) and os.path.getsize(COOKIES_FILE) > 0:
        cookies_args = ["--cookies", COOKIES_FILE]

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", "bestvideo+bestaudio/best",
        "-o", filename_template,
        "--merge-output-format", "mp4",
        "--quiet",
        "--no-playlist",
        "--impersonate", "chrome",
        *cookies_args,
        "--dump-json",
        "--no-simulate",
        video_url
    ]

    try:
        result = subprocess.run(
            cmd,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            capture_output=True,
            text=True,
            timeout=300
        )

        info = {}
        for line in result.stdout.strip().split('\n'):
            if line.startswith('{'):
                try:
                    info = json.loads(line)
                except json.JSONDecodeError:
                    pass

        # Вариант 1: Успешно скачалось видео
        if os.path.exists(final_file):
            os.rename(final_file, temp_file)

            if reprocess_video_ffmpeg(temp_file, final_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
            else:
                logger.warning(f"ffmpeg не сработал, отправляем оригинальное видео {video_id}")
                os.rename(temp_file, final_file)

            generate_thumbnail(final_file, thumb_file)

            raw_title = info.get('title', '') or info.get('description', '')
            clean_title = clean_hashtags(raw_title)
            author = info.get('uploader') or info.get('channel') or "TikTok"
            ts = info.get('timestamp')
            d_str = info.get('upload_date')
            final_date = format_timestamp(ts, d_str)

            video_stats = {
                'playCount': int(info.get('view_count') or 0),
                'diggCount': int(info.get('like_count') or 0),
                'commentCount': int(info.get('comment_count') or 0),
            }

            return {
                'type': 'video',
                'file_path': final_file,
                'title': clean_title,
                'date': final_date,
                'author': author,
                'stats': video_stats
            }

        # Вариант 2: Проверяем на фотопост (фотокарусель / слайдшоу)
        logger.info(f"Видео {video_id} не обнаружено, проверяем на фотопост (photomode)...")
        photo_data = download_tiktok_photos(video_url, video_id)
        if photo_data:
            logger.info(f"✅ Фотопост {video_id} успешно загружен ({len(photo_data['images'])} фото)")
            return {
                'type': 'photos',
                'images': photo_data['images'],
                'title': photo_data['title'],
                'date': photo_data['date'],
                'author': photo_data['author'],
                'stats': photo_data.get('stats') or {}
            }

        logger.error(f"Публикация {video_id} не была загружена. Stderr: {result.stderr[:200]}")

    except subprocess.TimeoutExpired:
        logger.error(f"Таймаут (300с) при скачивании публикации {video_url}")
    except Exception as e:
        logger.error(f"Ошибка скачивания {video_url}: {e}")

    return None


# --- ЛОГИКА СКАЧИВАНИЯ И ОТПРАВКИ ПУБЛИКАЦИЙ ---
async def process_single_account(bot: Bot, account: str, full_scan: bool = False):
    """
    Обработать один аккаунт:
    получить список видео, отфильтровать уже отправленные, скачать и отправить в канал.
    При full_scan=True собираются абсолютно все видео аккаунта без ограничений.
    """
    if account in processing_accounts:
        logger.info(f"Аккаунт {account} уже обрабатывается в другой задаче, пропускаем дубль.")
        return

    processing_accounts.add(account)
    try:
        logger.info(f"Проверяем: {account} (полный_скан={full_scan})")
        videos, error_reason = await asyncio.to_thread(get_channel_videos, account, full_scan)

        if not videos:
            fails, last_notified_at, muted_until = await asyncio.to_thread(
                record_account_failure, account, error_reason
            )
            logger.warning(
                f"Нет видео для {account} (подряд неудач: {fails}, причина: {error_reason})"
            )
            if should_notify_account_down(fails, last_notified_at, muted_until):
                is_repeat = bool(last_notified_at)
                await notify_admin_account_down(bot, account, fails, error_reason, is_repeat=is_repeat)
                await asyncio.to_thread(mark_account_notified, account)
            return

        # Видео получены — сбрасываем счётчик неудач для аккаунта
        await asyncio.to_thread(record_account_success, account)

        # Хронологический порядок: от старых к новым
        videos_sorted = list(reversed(videos))

        # Выделяем только неотправленные и несбойные
        new_entries = []
        for entry in videos_sorted:
            video_id = entry.get("id")
            video_url = entry.get("url")
            if not video_id or not video_url:
                continue
            if is_video_sent(video_id):
                continue
            if is_video_failed(video_id):
                continue
            new_entries.append(entry)

        if new_entries:
            logger.info(f"Найдено новых публикаций для {account}: {len(new_entries)} из {len(videos)} обнаруженных")
        else:
            logger.info(f"Для {account} нет новых публикаций (всего на канале {len(videos)})")

        upload_lock = get_upload_lock()
        for entry in new_entries:
            video_id = entry.get("id")
            video_url = entry.get("url")

            async with upload_lock:
                # Повторная проверка под блокировкой исключает гонку и повторную отправку
                if is_video_sent(video_id) or is_video_failed(video_id):
                    continue

                logger.info(f"Обрабатываю публикацию: {video_id}")

                result = await asyncio.to_thread(process_and_download, video_url, video_id)

                if result:
                    post_type = result.get('type')
                    title = result.get('title', '')
                    date_str = result.get('date', '')
                    author = result.get('author', 'TikTok')
                    initial_stats = result.get('stats') or {}

                    caption = build_caption(date_str, title, author, video_url)

                    try:
                        if post_type == 'video':
                            file_path = result.get('file_path')
                            file_size_mb = os.path.getsize(file_path) / (1024 * 1024)

                            if file_size_mb > MAX_FILE_SIZE_MB:
                                logger.warning(
                                    f"Файл {file_path} ({file_size_mb:.2f} MB) превышает {MAX_FILE_SIZE_MB} MB. Сжимаем видео (в фоне)..."
                                )
                                compressed_file = f"{video_id}_comp.mp4"
                                compressed_ok = await asyncio.to_thread(
                                    compress_video_to_size, file_path, compressed_file, 44
                                )
                                if compressed_ok and os.path.exists(compressed_file):
                                    try:
                                        os.remove(file_path)
                                    except OSError:
                                        pass
                                    file_path = compressed_file
                                    file_size_mb = os.path.getsize(file_path) / (1024 * 1024)
                                    logger.info(f"✅ Видео сжато до {file_size_mb:.2f} MB")
                                else:
                                    logger.warning(f"Не удалось сжать {file_path}. Отмечаем попытку как неудачную.")
                                    mark_video_failed(video_id)
                                    cleanup_files(video_id)
                                    continue

                            video_input = FSInputFile(file_path)
                            w, h = await asyncio.to_thread(get_video_dimensions, file_path)
                            kwargs = {}
                            if w and h:
                                kwargs["width"] = w
                                kwargs["height"] = h

                            thumb_path = f"{video_id}_thumb.jpg"
                            if os.path.exists(thumb_path):
                                kwargs["thumbnail"] = FSInputFile(thumb_path)

                            sent_msg = await bot.send_video(
                                chat_id=CHANNEL_ID,
                                video=video_input,
                                caption=caption,
                                parse_mode="HTML",
                                supports_streaming=True,
                                reply_markup=build_video_channel_markup(video_id, initial_stats),
                                **kwargs,
                            )
                            mark_video_sent(video_id, account)
                            save_channel_post(video_id, CHANNEL_ID, sent_msg.message_id, video_url, initial_stats)
                            logger.info(f"Видео {video_id} отправлено.")

                        elif post_type == 'photos':
                            images = result.get('images', [])
                            if len(images) == 1:
                                sent_msg = await bot.send_photo(
                                    chat_id=CHANNEL_ID,
                                    photo=FSInputFile(images[0]),
                                    caption=caption,
                                    parse_mode="HTML",
                                    reply_markup=build_video_channel_markup(video_id, initial_stats),
                                )
                                save_channel_post(video_id, CHANNEL_ID, sent_msg.message_id, video_url, initial_stats)
                            else:
                                # Для медиагрупп Telegram не поддерживает inline-кнопки — добавляем ссылку в подпись
                                miniapp_link = f"\n💬 <a href='{get_miniapp_url(video_id)}'>Комментарии и статистика</a>"
                                album_caption = caption + miniapp_link if len(caption) + len(miniapp_link) <= 1024 else caption
                                media = [
                                    InputMediaPhoto(
                                        media=FSInputFile(img),
                                        caption=album_caption if idx == 0 else None,
                                        parse_mode="HTML"
                                    )
                                    for idx, img in enumerate(images[:10])
                                ]
                                await bot.send_media_group(chat_id=CHANNEL_ID, media=media)

                            mark_video_sent(video_id, account)
                            logger.info(f"Фотопост {video_id} отправлен.")

                    except exceptions.TelegramRetryAfter as e:
                        logger.warning(f"Лимит Telegram. Ждем {e.retry_after} сек.")
                        await asyncio.sleep(e.retry_after)
                        cleanup_files(video_id)
                        continue
                    except Exception as e:
                        logger.error(f"Ошибка отправки публикации {video_id}: {e}")
                    finally:
                        cleanup_files(video_id)
                        await asyncio.sleep(DELAY_BETWEEN_UPLOADS)
                else:
                    logger.error(f"Не удалось скачать публикацию {video_id}. Отмечаем как неудачную.")
                    mark_video_failed(video_id)
                    cleanup_files(video_id)

        if full_scan:
            await asyncio.to_thread(mark_account_fully_scraped, account)
            logger.info(f"✅ Полное сканирование для {account} завершено.")
    finally:
        processing_accounts.discard(account)


async def check_videos(bot: Bot, dp: Dispatcher):
    """Основной периодический цикл проверки всех аккаунтов."""
    try:
        while True:
            accounts = await asyncio.to_thread(get_all_accounts)

            for account in accounts:
                is_scraped = await asyncio.to_thread(is_account_fully_scraped, account)
                needs_full = not is_scraped
                await process_single_account(bot, account, full_scan=needs_full)

            logger.info(f"Пауза {CHECK_INTERVAL} сек.")
            await asyncio.sleep(CHECK_INTERVAL)
    except asyncio.CancelledError:
        logger.info("Цикл скачивания видео остановлен.")


async def sync_channel_post_button(bot: Bot, video_id: str, stats: dict):
    """Обновляет кнопку со статистикой под постом в канале, если цифры изменились."""
    post = await asyncio.to_thread(get_channel_post, video_id)
    if not post:
        return
    chat_id, message_id, _, last_plays, last_likes, last_comms = post
    plays = int(stats.get("playCount") or 0)
    likes = int(stats.get("diggCount") or 0)
    comms = int(stats.get("commentCount") or 0)

    if plays == 0 and likes == 0 and comms == 0:
        return

    if (plays, likes, comms) == (last_plays, last_likes, last_comms):
        await asyncio.to_thread(update_channel_post_stats_db, video_id, plays, likes, comms)
        return

    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=build_video_channel_markup(video_id, stats),
        )
        await asyncio.to_thread(update_channel_post_stats_db, video_id, plays, likes, comms)
    except exceptions.TelegramBadRequest as e:
        err = str(e).lower()
        if "message is not modified" in err:
            await asyncio.to_thread(update_channel_post_stats_db, video_id, plays, likes, comms)
        else:
            logger.debug(f"Не удалось обновить кнопку для {video_id}: {e}")
    except exceptions.TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
    except Exception as e:
        logger.debug(f"Ошибка обновления кнопки для {video_id}: {e}")


async def refresh_recent_post_stats(bot: Bot):
    """Фоновое автообновление статистики под свежими постами (до 48 часов)."""
    try:
        await asyncio.sleep(30)
        while True:
            due_posts = await asyncio.to_thread(get_posts_due_for_stats_refresh, 15)
            for row in due_posts:
                vid, _, _, url, _, _, _, _, _ = row
                data = await asyncio.to_thread(fetch_tiktok_video_stats, vid, url)
                stats = data.get("stats") or {}
                if stats:
                    await sync_channel_post_button(bot, vid, stats)
                await asyncio.sleep(2)
            await asyncio.sleep(600)
    except asyncio.CancelledError:
        logger.info("Задача автообновления статистики остановлена.")


async def daily_db_backup(bot: Bot):
    """Отправляет бэкап базы данных каждый день в 5 утра."""
    try:
        while True:
            now = datetime.now()
            target_time = now.replace(hour=5, minute=0, second=0, microsecond=0)
            if now >= target_time:
                target_time += timedelta(days=1)

            sleep_seconds = (target_time - now).total_seconds()
            logger.info(
                f"Запланирована отправка бэкапа БД через {sleep_seconds / 3600:.2f} часов "
                f"(в {target_time.strftime('%Y-%m-%d %H:%M:%S')})"
            )

            await asyncio.sleep(sleep_seconds)

            if os.path.exists(DB_PATH):
                try:
                    document = FSInputFile(DB_PATH)
                    await bot.send_document(
                        chat_id=ADMIN_ID,
                        document=document,
                        caption=f"📦 Ежедневный бэкап базы данных (5:00)\nДата: {datetime.now().strftime('%Y-%m-%d')}"
                    )
                    logger.info("Бэкап базы данных успешно отправлен админу.")
                except Exception as e:
                    logger.error(f"Ошибка при отправке бэкапа: {e}")
            else:
                logger.warning("Файл videos.db не найден для бэкапа.")

            await asyncio.sleep(60)
    except asyncio.CancelledError:
        logger.info("Задача бэкапа остановлена.")


# --- КЛАВИАТУРА И УДОБНЫЙ ИНТЕРФЕЙС БОТА (Вариант А: Bot API 2026) ---
async def get_main_keyboard():
    kb = [
        [
            make_reply_btn("📋 Аккаунты", style="primary"),
            make_reply_btn("🔴 Проблемные", style="danger"),
        ],
        [
            make_reply_btn("➕ Добавить", style="success"),
            make_reply_btn("🔍 Поиск"),
        ],
        [
            make_reply_btn("📊 Статистика"),
            make_reply_btn("🔄 Перепроверить всё"),
        ],
    ]
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True)


def _format_acc_button_label(acc: dict) -> str:
    """Короткая подпись кнопки аккаунта со статусом."""
    uname = acc["username"]
    if len(uname) > 18:
        uname = uname[:17] + "…"
    if acc["consecutive_fails"] > 0:
        return f"🔴 {uname} ({acc['consecutive_fails']}❌)"
    if acc["is_processing"] or not acc["full_scraped"]:
        return f"⏳ {uname}"
    return f"🟢 {uname}"


def _filter_accounts(all_accs: list, flt: str) -> list:
    if flt == "prob":
        return [a for a in all_accs if a["consecutive_fails"] > 0]
    if flt == "scan":
        return [a for a in all_accs if (not a["full_scraped"] or a["is_processing"]) and a["consecutive_fails"] == 0]
    return all_accs


async def handle_manage_links(
    message_or_callback,
    page: int = 0,
    flt: str = "all",
    force_new_message: bool = False,
):
    """Показать удобный список аккаунтов с фильтрами, цветными кнопками и поиском."""
    if isinstance(message_or_callback, Message):
        user_id = message_or_callback.from_user.id
        event = message_or_callback
    else:
        user_id = message_or_callback.from_user.id
        event = message_or_callback.message

    if user_id != ADMIN_ID:
        me = await message_or_callback.bot.get_me()
        if user_id != me.id:
            if isinstance(message_or_callback, Message):
                await message_or_callback.answer("❌ Доступ запрещен.")
            else:
                await message_or_callback.answer("❌ Доступ запрещен.", show_alert=True)
            return

    all_accs = get_accounts_detailed()
    total_cnt = len(all_accs)
    prob_cnt = sum(1 for a in all_accs if a["consecutive_fails"] > 0)
    scan_cnt = sum(1 for a in all_accs if (not a["full_scraped"] or a["is_processing"]) and a["consecutive_fails"] == 0)

    filtered = _filter_accounts(all_accs, flt)
    ITEMS_PER_PAGE = 10
    total_pages = math.ceil(len(filtered) / ITEMS_PER_PAGE) if filtered else 1

    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    start_idx = page * ITEMS_PER_PAGE
    current_accounts = filtered[start_idx:start_idx + ITEMS_PER_PAGE]

    kb = InlineKeyboardBuilder()

    # Вкладки-фильтры сверху
    kb.row(
        make_inline_btn(
            f"Все ({total_cnt})",
            style="primary" if flt == "all" else None,
            callback_data="list_all_0",
        ),
        make_inline_btn(
            f"🔴 ({prob_cnt})",
            style="danger" if flt == "prob" else None,
            callback_data="list_prob_0",
        ),
        make_inline_btn(
            f"⏳ ({scan_cnt})",
            style="primary" if flt == "scan" else None,
            callback_data="list_scan_0",
        ),
    )

    # Кнопки аккаунтов (по 2 в ряд, клик открывает карточку аккаунта)
    if current_accounts:
        acc_buttons = [
            make_inline_btn(
                _format_acc_button_label(acc),
                callback_data=f"acc_{acc['id']}_{flt}_{page}",
            )
            for acc in current_accounts
        ]
        for i in range(0, len(acc_buttons), 2):
            kb.row(*acc_buttons[i:i + 2])

    # Пагинация
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(make_inline_btn("⬅️ Назад", callback_data=f"list_{flt}_{page - 1}"))
        nav_row.append(make_inline_btn(f"{page + 1} / {total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(make_inline_btn("Вперёд ➡️", callback_data=f"list_{flt}_{page + 1}"))
        kb.row(*nav_row)

    # Нижняя строка: живой поиск + обновить
    kb.row(
        make_inline_btn("🔍 Быстрый поиск", style="primary", switch_inline_query_current_chat=""),
        make_inline_btn("🔄 Обновить", callback_data=f"list_{flt}_{page}"),
    )

    flt_titles = {
        "all": "Все аккаунты",
        "prob": "Проблемные аккаунты",
        "scan": "В процессе сканирования",
    }
    text = f"📋 <b>{flt_titles.get(flt, 'Аккаунты')} ({len(filtered)})</b>\n"
    if total_pages > 1:
        text += f"Страница {page + 1} из {total_pages}\n"
    text += "\n"
    if filtered:
        text += "Нажмите на аккаунт, чтобы открыть карточку, или просто напишите часть ника для поиска."
    elif flt == "prob":
        text += "✅ Проблемных аккаунтов нет — все работают штатно!"
    elif flt == "scan":
        text += "✅ Все аккаунты уже полностью просканированы."
    else:
        text += "📝 Список аккаунтов пуст. Отправьте ссылку вида https://www.tiktok.com/@username"

    if isinstance(message_or_callback, Message) or force_new_message:
        await event.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        try:
            await message_or_callback.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        except exceptions.TelegramBadRequest:
            pass


async def handle_account_card(message_or_callback, account_id: int, flt: str = "all", page: int = 0):
    """Показать карточку одного аккаунта со статусом, ошибками и кнопками действий."""
    acc = get_account_by_id(account_id)
    if not acc:
        if isinstance(message_or_callback, CallbackQuery):
            await message_or_callback.answer("Аккаунт не найден (возможно, уже удалён).", show_alert=True)
            await handle_manage_links(message_or_callback, page=0, flt=flt)
        else:
            await message_or_callback.answer("❌ Аккаунт не найден.")
        return

    uname = html.escape(acc["username"])
    url = acc["url"]

    if acc["consecutive_fails"] > 0:
        status_line = f"🔴 <b>Проблема</b> (ошибок подряд: {acc['consecutive_fails']})"
    elif acc["is_processing"]:
        status_line = "⏳ <b>Идёт сканирование прямо сейчас</b>"
    elif not acc["full_scraped"]:
        status_line = "⏳ <b>В очереди на полное сканирование</b>"
    else:
        status_line = "🟢 <b>Работает штатно</b>"

    lines = [
        f"👤 <b><a href='{url}'>@{uname}</a></b>\n",
        f"Статус: {status_line}",
        f"🎬 Отправлено публикаций: <b>{acc['sent_count']}</b>",
        f"📦 Полный скан: {'✅ Выполнен' if acc['full_scraped'] else '⏳ Не завершён'}",
    ]

    if acc["last_error"]:
        lines.append(f"⚠️ Причина: <i>{html.escape(acc['last_error'])}</i>")

    if acc["muted_until"]:
        try:
            until_dt = datetime.fromisoformat(acc["muted_until"])
            if until_dt > datetime.now():
                lines.append(f"🔕 Напоминания отложены до: <b>{until_dt.strftime('%d.%m.%Y %H:%M')}</b>")
        except ValueError:
            pass

    text = "\n".join(lines)

    kb = InlineKeyboardBuilder()
    kb.row(
        make_inline_btn("🔗 Открыть TikTok", url=url),
        make_inline_btn("🔄 Сканировать", style="success", callback_data=f"scan_{acc['id']}"),
    )
    if acc["consecutive_fails"] > 0:
        kb.row(
            make_inline_btn("🔕 Отложить на 7 дн.", callback_data=f"mute_{acc['id']}"),
            make_inline_btn("🗑 Удалить", style="danger", callback_data=f"cdel_{acc['id']}_{flt}_{page}"),
        )
    else:
        kb.row(
            make_inline_btn("🗑 Удалить", style="danger", callback_data=f"cdel_{acc['id']}_{flt}_{page}"),
        )
    kb.row(
        make_inline_btn("⬅️ К списку", callback_data=f"list_{flt}_{page}"),
    )

    if isinstance(message_or_callback, Message):
        await message_or_callback.answer(
            text, reply_markup=kb.as_markup(), parse_mode="HTML", disable_web_page_preview=True
        )
    else:
        try:
            await message_or_callback.message.edit_text(
                text, reply_markup=kb.as_markup(), parse_mode="HTML", disable_web_page_preview=True
            )
        except exceptions.TelegramBadRequest:
            await message_or_callback.message.answer(
                text, reply_markup=kb.as_markup(), parse_mode="HTML", disable_web_page_preview=True
            )


async def handle_confirm_delete(callback: CallbackQuery):
    """Показать аватарку и запросить подтверждение удаления аккаунта."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Доступ запрещен.", show_alert=True)
        return

    parts = callback.data.split("_")
    account_id = int(parts[1])
    flt = parts[2] if len(parts) > 2 else "all"
    page = int(parts[3]) if len(parts) > 3 else 0

    acc = get_account_by_id(account_id)
    if not acc:
        await callback.answer("Аккаунт уже удалён.", show_alert=True)
        await handle_manage_links(callback, page=0, flt=flt)
        return

    username = acc["username"]
    await callback.answer()
    try:
        await callback.message.edit_text(f"⏳ Загрузка информации о @{username}...")
    except exceptions.TelegramBadRequest:
        pass

    avatar_url = await asyncio.to_thread(get_tiktok_avatar, username)
    text = (
        f"❓ <b>Удалить аккаунт из отслеживания?</b>\n\n"
        f"👤 <a href='{acc['url']}'>@{html.escape(username)}</a>\n"
        f"🎬 Отправлено видео: <b>{acc['sent_count']}</b>"
    )

    kb = InlineKeyboardBuilder()
    kb.row(
        make_inline_btn("✅ Да, удалить", style="danger", callback_data=f"ddel_{account_id}_{flt}_{page}"),
        make_inline_btn("❌ Отмена", callback_data=f"cancel_{account_id}_{flt}_{page}"),
    )

    try:
        await callback.message.delete()
    except exceptions.TelegramBadRequest:
        pass

    if avatar_url:
        try:
            photo = URLInputFile(avatar_url)
            await callback.message.answer_photo(
                photo=photo,
                caption=text,
                reply_markup=kb.as_markup(),
                parse_mode="HTML"
            )
            return
        except Exception as e:
            logger.error(f"Не удалось отправить фото {avatar_url}: {e}")

    await callback.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


async def handle_delete_callback(callback: CallbackQuery):
    """Обработка окончательного удаления аккаунта."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Доступ запрещен.", show_alert=True)
        return

    parts = callback.data.split("_")
    account_id = int(parts[1])
    flt = parts[2] if len(parts) > 2 else "all"
    page = int(parts[3]) if len(parts) > 3 else 0

    deleted_url = delete_account_by_id(account_id)
    if deleted_url:
        uname = deleted_url.replace("https://www.tiktok.com/@", "")
        await callback.answer(f"✅ Удалено: @{uname}", show_alert=True)
        logger.info(f"Удалена ссылка: {deleted_url}")
    else:
        await callback.answer("❌ Аккаунт уже удалён", show_alert=True)

    try:
        await callback.message.delete()
    except exceptions.TelegramBadRequest:
        pass

    await handle_manage_links(callback.message, page=page, flt=flt, force_new_message=True)


async def handle_cancel_delete(callback: CallbackQuery):
    """Отмена удаления — возврат к карточке/списку."""
    parts = callback.data.split("_")
    account_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    flt = parts[2] if len(parts) > 2 else "all"
    page = int(parts[3]) if len(parts) > 3 else 0

    try:
        await callback.message.delete()
    except exceptions.TelegramBadRequest:
        pass

    if account_id:
        await handle_account_card(callback.message, account_id, flt=flt, page=page)
    else:
        await handle_manage_links(callback.message, page=0, flt="all", force_new_message=True)


async def handle_scan_account_callback(callback: CallbackQuery):
    """Запуск немедленного полного сканирования выбранного аккаунта."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Доступ запрещен.", show_alert=True)
        return

    account_id = int(callback.data.split("_")[1])
    acc = get_account_by_id(account_id)
    if not acc:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return

    if acc["url"] in processing_accounts:
        await callback.answer("⏳ Этот аккаунт уже сканируется!", show_alert=True)
        return

    reset_account_for_rescan(acc["url"])
    asyncio.create_task(process_single_account(callback.bot, acc["url"], full_scan=True))
    await callback.answer(f"🚀 Запущено сканирование @{acc['username']}", show_alert=True)


async def handle_mute_account_callback(callback: CallbackQuery):
    """Отложить повторные уведомления для аккаунта на 7 дней."""
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Доступ запрещен.", show_alert=True)
        return

    account_id = int(callback.data.split("_")[1])
    acc = get_account_by_id(account_id)
    if not acc:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return

    mute_account_notifications(acc["url"], days=7)
    await callback.answer(f"🔕 Напоминания для @{acc['username']} отложены на 7 дней", show_alert=True)


async def handle_search_query(message: Message, query: str):
    """Мгновенный поиск аккаунтов по части ника прямо в чате."""
    q = query.strip().lstrip("@").lower()
    all_accs = get_accounts_detailed()
    matches = [a for a in all_accs if q in a["username"].lower()]

    if not matches:
        await message.answer(
            f"🔍 По запросу <b>{html.escape(query)}</b> ничего не найдено.\n"
            "Попробуйте ввести часть ника или отправьте ссылку <code>https://www.tiktok.com/@username</code> для добавления.",
            parse_mode="HTML",
        )
        return

    if len(matches) == 1:
        await handle_account_card(message, matches[0]["id"])
        return

    kb = InlineKeyboardBuilder()
    for acc in matches[:20]:
        kb.button(
            text=_format_acc_button_label(acc),
            callback_data=f"acc_{acc['id']}_all_0",
        )
    kb.adjust(2)

    await message.answer(
        f"🔍 <b>Найдено аккаунтов: {len(matches)}</b> (показано до 20):\nНажмите на нужный:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


async def handle_stats(message: Message):
    """Показать расширенную статистику с быстрым переходом к проблемным."""
    s = get_stats()
    stats_text = (
        "📊 <b>Статистика работы бота</b>\n\n"
        f"👥 Всего аккаунтов: <b>{s['total_accounts']}</b>\n"
        f"  🟢 Работают штатно: <b>{s['healthy_accounts']}</b>\n"
        f"  ⏳ В сканировании: <b>{s['scanning_accounts']}</b>\n"
        f"  🔴 Проблемные: <b>{s['problem_accounts']}</b>\n\n"
        f"🎬 Отправлено публикаций: <b>{s['total_sent']}</b>\n"
        f"⚠️ Пропущено сбойных видео: <b>{s['total_failed_videos']}</b>"
    )

    kb = InlineKeyboardBuilder()
    if s["problem_accounts"] > 0:
        kb.row(
            make_inline_btn(
                f"🔴 Открыть проблемные ({s['problem_accounts']})",
                style="danger",
                callback_data="list_prob_0",
            )
        )
    kb.row(make_inline_btn("📋 Все аккаунты", style="primary", callback_data="list_all_0"))

    await message.answer(stats_text, reply_markup=kb.as_markup(), parse_mode="HTML")


async def handle_add_request(message: Message):
    """Запрос на добавление ссылки."""
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        "📝 Отправьте ссылку на аккаунт TikTok в формате:\n"
        "<code>https://www.tiktok.com/@username</code>",
        parse_mode="HTML",
    )


async def handle_text_input(message: Message):
    """Обработка ввода текста админом."""
    if message.from_user.id != ADMIN_ID or not message.text:
        return

    text = message.text.strip()

    if text in ("➕ Добавить", "➕ Добавить ссылку"):
        await handle_add_request(message)
        return

    if text in ("📋 Аккаунты", "📋 Список"):
        await handle_manage_links(message, page=0, flt="all")
        return

    if text == "🔴 Проблемные":
        await handle_manage_links(message, page=0, flt="prob")
        return

    if text == "🔍 Поиск":
        kb = InlineKeyboardBuilder()
        kb.row(make_inline_btn("🔍 Открыть живой поиск", style="primary", switch_inline_query_current_chat=""))
        await message.answer(
            "🔍 <b>Поиск аккаунта</b>\n\n"
            "Просто напишите часть ника прямо сюда в чат (например: <code>kalat</code> или <code>kseniya</code>) — "
            "или нажмите кнопку ниже для живого поиска (если включён Inline Mode в @BotFather).",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )
        return

    if text == "📊 Статистика":
        await handle_stats(message)
        return

    if text == "🔄 Перепроверить всё" or text == "/rescan":
        reset_all_accounts_for_rescan()
        await message.answer(
            "🔄 <b>Все аккаунты поставлены в очередь на полное сканирование!</b>\n\n"
            "Бот проверит каждый профиль от самого первого видео до последнего и докачает всё, что пропустил.",
            parse_mode="HTML"
        )
        logger.info("Администратор запустил тотальную перепроверку всех аккаунтов.")
        return

    if text.startswith('/'):
        return

    if text.startswith('https://www.tiktok.com/@'):
        clean_url = text.split('?')[0].rstrip('/')
        if add_account(clean_url):
            await message.answer(
                f"✅ Ссылка добавлена: {clean_url}\n"
                "🚀 Запускаю полное сканирование профиля со всеми видео в канал..."
            )
            logger.info(f"Добавлена новая ссылка: {clean_url}. Запуск полного сканирования...")
            asyncio.create_task(process_single_account(message.bot, clean_url, full_scan=True))
        else:
            acc_id = get_account_id_by_url(clean_url)
            if acc_id:
                await message.answer(f"⚠️ Ссылка уже существует: {clean_url}")
                await handle_account_card(message, acc_id)
            else:
                await message.answer(f"⚠️ Ссылка уже существует: {clean_url}")
        return

    # Любой короткий текст без пробелов (или @username) воспринимаем как быстрый поиск по аккаунтам
    if 2 <= len(text) <= 40 and " " not in text:
        await handle_search_query(message, text)


async def handle_inline_query(inline_query: InlineQuery):
    """Живой поиск по аккаунтам через Inline Mode (@bot query)."""
    if inline_query.from_user.id != ADMIN_ID:
        await inline_query.answer([], cache_time=1)
        return

    q = (inline_query.query or "").strip().lstrip("@").lower()
    all_accs = get_accounts_detailed()
    matches = [a for a in all_accs if q in a["username"].lower()] if q else all_accs

    results = []
    for acc in matches[:30]:
        if acc["consecutive_fails"] > 0:
            icon = "🔴"
            desc = f"Ошибка ({acc['consecutive_fails']}❌) • {acc['last_error'] or 'Недоступен'}"
        elif acc["is_processing"] or not acc["full_scraped"]:
            icon = "⏳"
            desc = f"В сканировании • Видео: {acc['sent_count']}"
        else:
            icon = "🟢"
            desc = f"Работает • Видео: {acc['sent_count']}"

        results.append(
            InlineQueryResultArticle(
                id=str(acc["id"]),
                title=f"{icon} @{acc['username']}",
                description=desc[:100],
                input_message_content=InputTextMessageContent(
                    message_text=f"@{acc['username']}"
                ),
            )
        )

    await inline_query.answer(results, cache_time=2, is_personal=True)


async def notify_admin_account_down(
    bot: Bot,
    account_url: str,
    fails: int = 10,
    error_reason: str = "",
    is_repeat: bool = False,
):
    """Отправить первичное или повторное уведомление админу с кнопками быстрого действия."""
    username = account_url.replace("https://www.tiktok.com/@", "")
    acc_id = get_account_id_by_url(account_url)
    title_prefix = "🔁 <b>Повторное напоминание: аккаунт не работает</b>" if is_repeat else "⚠️ <b>Аккаунт перестал отвечать</b>"

    reason_block = f"\nПричина: <i>{html.escape(error_reason)}</i>" if error_reason else ""
    text = (
        f"{title_prefix}\n\n"
        f"👤 <a href='{account_url}'>@{html.escape(username)}</a>\n"
        f"❌ Ошибок подряд: <b>{fails}</b>"
        f"{reason_block}\n\n"
        f"Напоминание будет приходить раз в {FAIL_REPEAT_HOURS} ч., пока аккаунт не заработает или не будет удалён."
    )

    kb = InlineKeyboardBuilder()
    if acc_id:
        kb.row(
            make_inline_btn("🗑 Удалить аккаунт", style="danger", callback_data=f"cdel_{acc_id}_prob_0"),
            make_inline_btn("🔄 Проверить сейчас", style="primary", callback_data=f"scan_{acc_id}"),
        )
        kb.row(
            make_inline_btn("🔕 Отложить на 7 дней", callback_data=f"mute_{acc_id}"),
            make_inline_btn("👤 Карточка", callback_data=f"acc_{acc_id}_prob_0"),
        )

    try:
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=text,
            reply_markup=kb.as_markup() if acc_id else None,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        logger.info(f"Уведомление админу (повтор={is_repeat}): аккаунт {account_url} недоступен ({fails} ошибок)")
    except Exception as e:
        logger.error(f"Не удалось отправить уведомление админу: {e}")


async def setup_bot_commands(bot: Bot):
    """Регистрация чистого меню команд / в клиенте Telegram."""
    commands = [
        BotCommand(command="start", description="🏠 Главное меню"),
        BotCommand(command="list", description="📋 Все аккаунты"),
        BotCommand(command="problems", description="🔴 Проблемные аккаунты"),
        BotCommand(command="search", description="🔍 Поиск аккаунта"),
        BotCommand(command="stats", description="📊 Статистика"),
        BotCommand(command="rescan", description="🔄 Перепроверить все аккаунты"),
    ]
    try:
        await bot.set_my_commands(commands)
    except Exception as e:
        logger.warning(f"Не удалось установить меню команд: {e}")


async def main():
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    @dp.message(Command("manage", "list"))
    async def manage_cmd(message: Message):
        await handle_manage_links(message, page=0, flt="all")

    @dp.message(Command("problems"))
    async def problems_cmd(message: Message):
        await handle_manage_links(message, page=0, flt="prob")

    @dp.message(Command("stats"))
    async def stats_cmd(message: Message):
        if message.from_user.id == ADMIN_ID:
            await handle_stats(message)

    @dp.message(Command("search"))
    async def search_cmd(message: Message):
        if message.from_user.id != ADMIN_ID:
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            await handle_search_query(message, parts[1].strip())
        else:
            kb = InlineKeyboardBuilder()
            kb.row(make_inline_btn("🔍 Живой поиск", style="primary", switch_inline_query_current_chat=""))
            await message.answer(
                "🔍 Напишите <code>/search ник</code> или просто отправьте часть ника в чат.",
                reply_markup=kb.as_markup(),
                parse_mode="HTML",
            )

    @dp.message(Command("start"))
    async def start_cmd(message: Message):
        logger.info(f"Получена команда /start от {message.from_user.id}")
        await message.answer("👋 Бот управления TikTok ссылками", reply_markup=await get_main_keyboard())
        await handle_manage_links(message, page=0, flt="all")

    @dp.message(Command("rescan"))
    async def rescan_cmd(message: Message):
        if message.from_user.id == ADMIN_ID:
            reset_all_accounts_for_rescan()
            await message.answer(
                "🔄 <b>Все аккаунты поставлены в очередь на полное сканирование!</b>\n\n"
                "Бот проверит каждый профиль от самого первого видео до последнего и докачает всё, что пропустил.",
                parse_mode="HTML"
            )
            logger.info("Администратор запустил /rescan.")

    @dp.inline_query()
    async def inline_query_handler(inline_query: InlineQuery):
        await handle_inline_query(inline_query)

    @dp.callback_query(lambda c: c.data == "noop")
    async def noop_callback(callback: CallbackQuery):
        await callback.answer()

    @dp.callback_query(lambda c: c.data.startswith("list_"))
    async def list_callback(callback: CallbackQuery):
        parts = callback.data.split("_")
        flt = parts[1] if len(parts) > 1 else "all"
        page = int(parts[2]) if len(parts) > 2 else 0
        await handle_manage_links(callback, page=page, flt=flt)
        await callback.answer()

    @dp.callback_query(lambda c: c.data.startswith("acc_"))
    async def acc_card_callback(callback: CallbackQuery):
        parts = callback.data.split("_")
        account_id = int(parts[1])
        flt = parts[2] if len(parts) > 2 else "all"
        page = int(parts[3]) if len(parts) > 3 else 0
        await handle_account_card(callback, account_id, flt=flt, page=page)
        await callback.answer()

    @dp.callback_query(lambda c: c.data.startswith("cdel_"))
    async def confirm_delete_callback(callback: CallbackQuery):
        await handle_confirm_delete(callback)

    @dp.callback_query(lambda c: c.data.startswith("ddel_"))
    async def delete_callback(callback: CallbackQuery):
        await handle_delete_callback(callback)

    @dp.callback_query(lambda c: c.data.startswith("cancel_"))
    async def cancel_delete_callback(callback: CallbackQuery):
        await handle_cancel_delete(callback)

    @dp.callback_query(lambda c: c.data.startswith("scan_"))
    async def scan_callback(callback: CallbackQuery):
        await handle_scan_account_callback(callback)

    @dp.callback_query(lambda c: c.data.startswith("mute_"))
    async def mute_callback(callback: CallbackQuery):
        await handle_mute_account_callback(callback)

    @dp.message()
    async def text_handler(message: Message):
        await handle_text_input(message)

    init_db()
    await setup_bot_commands(bot)
    logger.info("Бот запущен v10.0 (Mini App комментариев + Живая статистика + Удобный UI + Повторные уведомления)")

    async def on_webapp_stats(video_id: str, stats: dict):
        await sync_channel_post_button(bot, video_id, stats)

    webapp_runner = await start_webapp_server(
        port=WEBAPP_PORT,
        get_video_url_cb=get_stored_video_url,
        on_stats_fetched_cb=on_webapp_stats,
    )

    polling_task = asyncio.create_task(dp.start_polling(bot))
    video_check_task = asyncio.create_task(check_videos(bot, dp))
    backup_task = asyncio.create_task(daily_db_backup(bot))
    stats_task = asyncio.create_task(refresh_recent_post_stats(bot))

    try:
        await polling_task
    finally:
        logger.info("Останавливаем задачи...")
        video_check_task.cancel()
        backup_task.cancel()
        stats_task.cancel()
        await webapp_runner.cleanup()
        try:
            await asyncio.gather(video_check_task, backup_task, stats_task)
        except asyncio.CancelledError:
            logger.info("Задачи остановлены.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")

    logger.info("Перезапуск бота...")
    sys.exit(1)
