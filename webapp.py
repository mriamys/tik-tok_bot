import asyncio
import json
import logging
import os
import re
import time
from aiohttp import web
from curl_cffi import requests as cffi_requests

logger = logging.getLogger(__name__)

WEBAPP_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp.html")
_STATS_CACHE = {}  # video_id -> (ts, data)
_CACHE_TTL = 30  # seconds


def _make_session():
    return cffi_requests.Session(impersonate="chrome")


def fetch_tiktok_video_stats(video_id: str, video_url: str = None) -> dict:
    """
    Получить живую статистику и метаданные видео TikTok без кукисов через curl_cffi.
    Возвращает dict: {video_id, video_url, author, desc, stats: {playCount, diggCount, commentCount, shareCount, collectCount}}.
    """
    now = time.time()
    cached = _STATS_CACHE.get(video_id)
    if cached and (now - cached[0]) < _CACHE_TTL:
        return cached[1]

    target_url = video_url or f"https://www.tiktok.com/@_/video/{video_id}"
    try:
        s = _make_session()
        resp = s.get(target_url, timeout=15, allow_redirects=True)
        final_url = str(resp.url) if resp.url else target_url
        m = re.search(
            r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
            resp.text,
        )
        if not m:
            return {"video_id": video_id, "video_url": final_url, "stats": {}}

        data = json.loads(m.group(1))
        item = (
            data.get("__DEFAULT_SCOPE__", {})
            .get("webapp.video-detail", {})
            .get("itemInfo", {})
            .get("itemStruct", {})
        )
        raw_stats = item.get("stats") or {}
        stats = {
            "playCount": int(raw_stats.get("playCount") or 0),
            "diggCount": int(raw_stats.get("diggCount") or 0),
            "commentCount": int(raw_stats.get("commentCount") or 0),
            "shareCount": int(raw_stats.get("shareCount") or 0),
            "collectCount": int(raw_stats.get("collectCount") or 0),
        }
        author_obj = item.get("author") or {}
        author = author_obj.get("uniqueId") or author_obj.get("nickname") or "TikTok"
        desc = item.get("desc") or ""
        canonical_url = (
            f"https://www.tiktok.com/@{author_obj.get('uniqueId')}/video/{video_id}"
            if author_obj.get("uniqueId")
            else final_url
        )

        result = {
            "video_id": video_id,
            "video_url": canonical_url,
            "author": author,
            "desc": desc,
            "stats": stats,
        }
        _STATS_CACHE[video_id] = (now, result)
        return result
    except Exception as e:
        logger.error(f"Ошибка получения живой статистики для {video_id}: {e}")
        return {"video_id": video_id, "video_url": target_url, "stats": {}}


def _extract_first_url(obj) -> str:
    """Извлекает первый доступный URL из TikTok-объекта с url_list."""
    if not isinstance(obj, dict):
        return ""
    urls = obj.get("url_list") or []
    return str(urls[0]) if urls else ""


def _parse_comment_item(cm: dict) -> dict:
    user = cm.get("user") or {}
    avatar_url = (
        _extract_first_url(user.get("avatar_thumb"))
        or _extract_first_url(user.get("avatar_medium"))
        or _extract_first_url(user.get("avatar_larger"))
    )

    # Картинки, прикреплённые к комментарию (image_list)
    images = []
    for img_item in (cm.get("image_list") or []):
        if not isinstance(img_item, dict):
            continue
        origin = _extract_first_url(img_item.get("origin_url"))
        medium = _extract_first_url(img_item.get("medium_url")) or _extract_first_url(img_item.get("crop_url"))
        thumb = medium or origin
        full = origin or medium
        if thumb:
            images.append({"thumb": thumb, "full": full})

    # Стикеры и гифки в комментарии (sticker)
    sticker_url = ""
    sticker = cm.get("sticker")
    if isinstance(sticker, dict):
        sticker_url = (
            _extract_first_url(sticker.get("animate_url"))
            or _extract_first_url(sticker.get("static_url"))
            or _extract_first_url(sticker.get("thumbnail"))
        )

    return {
        "cid": str(cm.get("cid") or ""),
        "author": user.get("nickname") or user.get("unique_id") or "Пользователь",
        "username": user.get("unique_id") or "",
        "avatar": avatar_url,
        "text": cm.get("text") or "",
        "images": images,
        "sticker": sticker_url,
        "likes": int(cm.get("digg_count") or 0),
        "reply_count": int(cm.get("reply_comment_total") or 0),
        "create_time": int(cm.get("create_time") or 0),
        "is_author": bool(cm.get("label_type") == 1),
    }


def fetch_tiktok_comments(video_id: str, cursor: int = 0, count: int = 20) -> dict:
    """Получить комментарии TikTok по aweme_id."""
    try:
        s = _make_session()
        api_url = (
            f"https://www.tiktok.com/api/comment/list/"
            f"?aid=1988&aweme_id={video_id}&count={count}&cursor={cursor}"
        )
        headers = {"Referer": f"https://www.tiktok.com/@_/video/{video_id}"}
        resp = s.get(api_url, headers=headers, timeout=15)
        data = resp.json()
        raw_comments = data.get("comments") or []
        comments = [_parse_comment_item(c) for c in raw_comments]
        return {
            "comments": comments,
            "total": data.get("total"),
            "cursor": int(data.get("cursor") or (cursor + len(comments))),
            "has_more": bool(data.get("has_more")),
        }
    except Exception as e:
        logger.error(f"Ошибка загрузки комментариев для {video_id}: {e}")
        return {"comments": [], "total": 0, "cursor": cursor, "has_more": False}


def fetch_tiktok_replies(video_id: str, comment_id: str, cursor: int = 0, count: int = 10) -> dict:
    """Получить ответы на конкретный комментарий TikTok."""
    try:
        s = _make_session()
        api_url = (
            f"https://www.tiktok.com/api/comment/list/reply/"
            f"?aid=1988&item_id={video_id}&comment_id={comment_id}&count={count}&cursor={cursor}"
        )
        headers = {"Referer": f"https://www.tiktok.com/@_/video/{video_id}"}
        resp = s.get(api_url, headers=headers, timeout=15)
        data = resp.json()
        raw_replies = data.get("comments") or []
        replies = [_parse_comment_item(c) for c in raw_replies]
        return {
            "replies": replies,
            "cursor": int(data.get("cursor") or (cursor + len(replies))),
            "has_more": bool(data.get("has_more")),
        }
    except Exception as e:
        logger.error(f"Ошибка загрузки ответов на комментарий {comment_id}: {e}")
        return {"replies": [], "cursor": cursor, "has_more": False}


def create_webapp(get_video_url_cb=None, on_stats_fetched_cb=None) -> web.Application:
    """Создаёт aiohttp-приложение для Telegram Mini App."""
    app = web.Application()

    async def index_handler(request: web.Request):
        if os.path.exists(WEBAPP_HTML_PATH):
            with open(WEBAPP_HTML_PATH, "r", encoding="utf-8") as f:
                return web.Response(text=f.read(), content_type="text/html")
        return web.Response(text="webapp.html not found", status=404)

    async def health_handler(request: web.Request):
        return web.json_response({"ok": True})

    async def video_stats_handler(request: web.Request):
        video_id = re.sub(r"[^0-9]", "", request.match_info.get("video_id", ""))
        if not video_id:
            return web.json_response({"error": "invalid video_id"}, status=400)

        stored_url = None
        if get_video_url_cb:
            stored_url = await asyncio.to_thread(get_video_url_cb, video_id)

        data = await asyncio.to_thread(fetch_tiktok_video_stats, video_id, stored_url)

        # Синхронизируем кнопку под постом в канале свежими цифрами в фоне
        if on_stats_fetched_cb and data.get("stats"):
            asyncio.create_task(on_stats_fetched_cb(video_id, data["stats"]))

        return web.json_response(data)

    async def comments_handler(request: web.Request):
        video_id = re.sub(r"[^0-9]", "", request.match_info.get("video_id", ""))
        if not video_id:
            return web.json_response({"error": "invalid video_id"}, status=400)
        cursor = int(request.query.get("cursor", "0") or 0)
        count = min(50, max(1, int(request.query.get("count", "20") or 20)))
        data = await asyncio.to_thread(fetch_tiktok_comments, video_id, cursor, count)
        return web.json_response(data)

    async def replies_handler(request: web.Request):
        video_id = re.sub(r"[^0-9]", "", request.match_info.get("video_id", ""))
        comment_id = re.sub(r"[^0-9]", "", request.match_info.get("comment_id", ""))
        if not video_id or not comment_id:
            return web.json_response({"error": "invalid params"}, status=400)
        cursor = int(request.query.get("cursor", "0") or 0)
        count = min(30, max(1, int(request.query.get("count", "10") or 10)))
        data = await asyncio.to_thread(fetch_tiktok_replies, video_id, comment_id, cursor, count)
        return web.json_response(data)

    app.router.add_get("/", index_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/api/video/{video_id}", video_stats_handler)
    app.router.add_get("/api/comments/{video_id}", comments_handler)
    app.router.add_get("/api/replies/{video_id}/{comment_id}", replies_handler)
    return app


async def start_webapp_server(port: int = 8095, get_video_url_cb=None, on_stats_fetched_cb=None):
    """Запускает встроенный веб-сервер Mini App в текущем asyncio loop."""
    app = create_webapp(get_video_url_cb=get_video_url_cb, on_stats_fetched_cb=on_stats_fetched_cb)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"🌐 Mini App сервер запущен на http://0.0.0.0:{port}")
    return runner
