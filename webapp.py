import asyncio
import hashlib
import hmac
import logging
import os
import re
import time
from collections import defaultdict, deque
from urllib.parse import parse_qsl

from aiohttp import web

import config
import db
import tiktok

logger = logging.getLogger(__name__)

WEBAPP_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp.html")
RATE_LIMIT_MAX_REQ = 60
RATE_LIMIT_WINDOW_SEC = 60.0

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://telegram.org; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' https: data:; "
    "connect-src 'self'; "
    "frame-ancestors https://web.telegram.org https://*.telegram.org;"
)


def verify_telegram_init_data(init_data: str, bot_token: str, max_age_sec: int = 86400) -> bool:
    """Проверяет криптографическую подпись Telegram WebApp initData (HMAC-SHA256)."""
    if not init_data or not bot_token:
        return False
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return False

        auth_date = int(pairs.get("auth_date", "0"))
        if auth_date <= 0 or abs(time.time() - auth_date) > max_age_sec:
            return False

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected_hash, received_hash)
    except Exception:
        return False


def _parse_non_negative_int(raw: str, default: int, max_val: int = 100000) -> int | None:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except (ValueError, TypeError):
        return None
    if val < 0:
        return None
    return min(val, max_val)


def create_webapp(
    get_video_url_cb=None,
    on_stats_fetched_cb=None,
    is_known_video_cb=None,
    bot_token: str = None,
    require_init_data: bool = True,
    spawn_task_cb=None,
) -> web.Application:
    """Создаёт защищённое aiohttp-приложение для Telegram Mini App."""
    token_for_hmac = bot_token if bot_token is not None else config.BOT_TOKEN
    known_checker = is_known_video_cb or db.is_known_video

    # Читаем HTML один раз при старте (без блокирующего I/O на каждый запрос)
    cached_html = ""
    if os.path.exists(WEBAPP_HTML_PATH):
        with open(WEBAPP_HTML_PATH, "r", encoding="utf-8") as f:
            cached_html = f.read()

    # In-memory per-IP rate limiter
    ip_hits: dict[str, deque] = defaultdict(deque)

    @web.middleware
    async def security_middleware(request: web.Request, handler):
        if request.path.startswith("/api/"):
            # 1. Rate-limit per IP
            client_ip = (
                request.headers.get("CF-Connecting-IP")
                or request.headers.get("X-Real-IP")
                or request.remote
                or "unknown"
            )
            now = time.monotonic()
            q = ip_hits[client_ip]
            while q and now - q[0] > RATE_LIMIT_WINDOW_SEC:
                q.popleft()
            if len(q) >= RATE_LIMIT_MAX_REQ:
                return web.json_response({"error": "Слишком много запросов. Подождите немного."}, status=429)
            q.append(now)

            # 2. Проверка подписи Telegram WebApp initData
            if require_init_data:
                init_data = request.headers.get("X-Telegram-Init-Data", "")
                if not verify_telegram_init_data(init_data, token_for_hmac):
                    return web.json_response(
                        {"error": "Откройте окно через кнопку под видео в Telegram."},
                        status=401,
                    )

        resp = await handler(request)
        if request.path == "/":
            resp.headers["Content-Security-Policy"] = CSP_HEADER
            resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    app = web.Application(middlewares=[security_middleware])

    async def index_handler(request: web.Request):
        if cached_html:
            return web.Response(text=cached_html, content_type="text/html")
        return web.Response(text="webapp.html not found", status=404)

    async def health_handler(request: web.Request):
        return web.json_response({"ok": True})

    async def _check_known_video(video_id: str):
        if not video_id:
            return web.json_response({"error": "invalid video_id"}, status=400)
        if known_checker:
            known = await asyncio.to_thread(known_checker, video_id)
            if not known:
                return web.json_response({"error": "Видео не найдено в базе бота"}, status=404)
        return None

    async def video_stats_handler(request: web.Request):
        video_id = re.sub(r"[^0-9]", "", request.match_info.get("video_id", ""))
        err_resp = await _check_known_video(video_id)
        if err_resp:
            return err_resp

        force = request.query.get("force") == "1"
        stored_url = await asyncio.to_thread(get_video_url_cb, video_id) if get_video_url_cb else None
        data, from_cache = await asyncio.to_thread(tiktok.fetch_tiktok_video_stats, video_id, stored_url, force)

        if data.get("error"):
            return web.json_response(data, status=502)

        # Синхронизируем кнопку в канале только при свежем запросе (не на cache hit)
        if not from_cache and on_stats_fetched_cb and data.get("stats"):
            coro = on_stats_fetched_cb(video_id, data["stats"])
            if spawn_task_cb:
                spawn_task_cb(coro)
            else:
                asyncio.create_task(coro)

        return web.json_response(data)

    async def comments_handler(request: web.Request):
        video_id = re.sub(r"[^0-9]", "", request.match_info.get("video_id", ""))
        err_resp = await _check_known_video(video_id)
        if err_resp:
            return err_resp

        cursor = _parse_non_negative_int(request.query.get("cursor"), default=0)
        count = _parse_non_negative_int(request.query.get("count"), default=20, max_val=50)
        if cursor is None or count is None or count < 1:
            return web.json_response({"error": "invalid cursor or count"}, status=400)

        force = request.query.get("force") == "1"
        data = await asyncio.to_thread(tiktok.fetch_tiktok_comments, video_id, cursor, count, force)
        status = 502 if data.get("error") else 200
        return web.json_response(data, status=status)

    async def replies_handler(request: web.Request):
        video_id = re.sub(r"[^0-9]", "", request.match_info.get("video_id", ""))
        comment_id = re.sub(r"[^0-9]", "", request.match_info.get("comment_id", ""))
        err_resp = await _check_known_video(video_id)
        if err_resp:
            return err_resp
        if not comment_id:
            return web.json_response({"error": "invalid comment_id"}, status=400)

        cursor = _parse_non_negative_int(request.query.get("cursor"), default=0)
        count = _parse_non_negative_int(request.query.get("count"), default=10, max_val=30)
        if cursor is None or count is None or count < 1:
            return web.json_response({"error": "invalid cursor or count"}, status=400)

        data = await asyncio.to_thread(tiktok.fetch_tiktok_replies, video_id, comment_id, cursor, count)
        status = 502 if data.get("error") else 200
        return web.json_response(data, status=status)

    app.router.add_get("/", index_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/api/video/{video_id}", video_stats_handler)
    app.router.add_get("/api/comments/{video_id}", comments_handler)
    app.router.add_get("/api/replies/{video_id}/{comment_id}", replies_handler)
    return app


async def start_webapp_server(
    port: int = 8095,
    get_video_url_cb=None,
    on_stats_fetched_cb=None,
    spawn_task_cb=None,
):
    app = create_webapp(
        get_video_url_cb=get_video_url_cb,
        on_stats_fetched_cb=on_stats_fetched_cb,
        spawn_task_cb=spawn_task_cb,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"🌐 Mini App сервер запущен на http://0.0.0.0:{port}")
    return runner
