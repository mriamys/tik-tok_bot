import logging
import os
import tempfile
from logging.handlers import RotatingFileHandler
from dotenv import load_dotenv

load_dotenv()


def _require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def _require_int_env(name: str) -> int:
    raw = _require_env(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


BOT_TOKEN = _require_env("BOT_TOKEN")
CHANNEL_ID = _require_int_env("CHANNEL_ID")
ADMIN_ID = _require_int_env("ADMIN_ID")

BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
MINIAPP_SHORT_NAME = os.getenv("MINIAPP_SHORT_NAME", "comments").strip()
WEBAPP_PORT = int(os.getenv("WEBAPP_PORT", "8095"))

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "1800"))
DELAY_BETWEEN_UPLOADS = int(os.getenv("DELAY_BETWEEN_UPLOADS", "20"))
MAX_FILE_SIZE_MB = 49  # Telegram Bot API 50 MB limit minus 1 MB margin
FAIL_ALERT_THRESHOLD = int(os.getenv("FAIL_ALERT_THRESHOLD", "10"))
FAIL_REPEAT_HOURS = int(os.getenv("FAIL_REPEAT_HOURS", "24"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", BASE_DIR)
TMP_DIR = os.getenv("TMP_DIR", os.path.join(tempfile.gettempdir(), "tiktok_jobs"))

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)

DB_PATH = os.path.join(DATA_DIR, "videos.db")
LOG_FILE = os.path.join(DATA_DIR, "bot.log")
COOKIES_FILE = os.path.join(DATA_DIR, "tiktok_cookies.txt")


def setup_logging() -> logging.Logger:
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.INFO)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.INFO)

    logging.basicConfig(
        level=logging.INFO,
        handlers=[file_handler, console_handler],
        force=True,
    )
    return logging.getLogger("tiktok_bot")
