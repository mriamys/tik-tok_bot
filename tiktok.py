import glob
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime
from curl_cffi import requests as cffi_requests

import config
import media

logger = logging.getLogger(__name__)

MAX_PHOTO_BYTES = 15 * 1024 * 1024  # 15 MB per image safety cap


class BoundedTTLCache:
    """Потокобезопасный ограниченный TTL-кэш без утечки памяти."""

    def __init__(self, maxsize: int = 500, ttl: float = 30.0):
        self.maxsize = maxsize
        self.ttl = ttl
        self._data: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if not entry:
                return None
            ts, val = entry
            if now - ts >= self.ttl:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return val

    def set(self, key, val):
        now = time.time()
        with self._lock:
            self._data[key] = (now, val)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)


_stats_cache = BoundedTTLCache(maxsize=500, ttl=30.0)
_comments_cache = BoundedTTLCache(maxsize=300, ttl=60.0)


def clean_hashtags(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"#\S+", "", text).strip()
    return re.sub(r"\n\s*\n", "\n", text)


def format_timestamp(timestamp, date_str) -> str:
    if timestamp:
        try:
            return datetime.fromtimestamp(int(timestamp)).strftime("%d.%m.%Y")
        except Exception:
            pass
    if date_str and len(str(date_str)) == 8:
        d = str(date_str)
        return f"{d[6:8]}.{d[4:6]}.{d[0:4]}"
    return datetime.now().strftime("%d.%m.%Y")


def classify_ytdlp_error(stderr: str) -> str:
    """Переводит техническую ошибку yt-dlp в понятную причину на русском."""
    cleaned = (stderr or "").strip()
    if not cleaned:
        return "Пустой ответ от TikTok"
    low = cleaned.lower()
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
    lines = cleaned.splitlines()
    return (lines[0] if lines else cleaned)[:160]


def _extract_first_url(obj, prefer_web_format: bool = False) -> str:
    if not isinstance(obj, dict):
        return ""
    urls = obj.get("url_list") or []
    if not urls:
        return ""
    if prefer_web_format:
        for u in urls:
            low = str(u).lower().split("?")[0]
            if low.endswith((".jpeg", ".jpg", ".webp", ".awebp", ".png", ".gif")):
                return str(u)
    return str(urls[0])


def _extract_resolution_url(url_group) -> str:
    """Извлекает URL из TikTok-группы разрешений (mid/high/low_resolution_url или прямой url_list)."""
    if not isinstance(url_group, dict):
        return ""
    direct = _extract_first_url(url_group)
    if direct:
        return direct
    for key in ("mid_resolution_url", "high_resolution_url", "low_resolution_url"):
        u = _extract_first_url(url_group.get(key))
        if u:
            return u
    return ""


def _extract_sticker_url(cm: dict) -> str:
    """Извлекает URL гифки/видео-стикера из cmt_sticker_struct или legacy sticker."""
    for field in ("cmt_sticker_struct", "sticker"):
        st = cm.get(field)
        if not isinstance(st, dict):
            continue
        for key in ("animated_url", "animate_url", "static_url", "thumbnail"):
            u = _extract_resolution_url(st.get(key))
            if u:
                return u
    return ""


def _fetch_rehydration_json(url: str) -> tuple[dict, str]:
    """Единый парсер __UNIVERSAL_DATA_FOR_REHYDRATION__ через curl_cffi с закрытием сессии."""
    with cffi_requests.Session(impersonate="chrome") as s:
        resp = s.get(url, timeout=15, allow_redirects=True)
        final_url = str(resp.url) if resp.url else url
        m = re.search(
            r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
            resp.text,
        )
        if not m:
            return {}, final_url
        return json.loads(m.group(1)), final_url


def fetch_tiktok_video_stats(video_id: str, video_url: str = None, force: bool = False) -> tuple[dict, bool]:
    """
    Возвращает кортеж (data_dict, from_cache).
    При ошибке включает поле 'error'.
    """
    if not force:
        cached = _stats_cache.get(video_id)
        if cached is not None:
            return cached, True

    target_url = video_url or f"https://www.tiktok.com/@_/video/{video_id}"
    try:
        data, final_url = _fetch_rehydration_json(target_url)
        item = (
            data.get("__DEFAULT_SCOPE__", {})
            .get("webapp.video-detail", {})
            .get("itemInfo", {})
            .get("itemStruct", {})
        )
        if not item:
            return {"video_id": video_id, "video_url": final_url, "stats": {}, "error": "Данные видео недоступны"}, False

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
        _stats_cache.set(video_id, result)
        return result, False
    except Exception as e:
        logger.error(f"Ошибка получения живой статистики для {video_id}: {e}")
        return {"video_id": video_id, "video_url": target_url, "stats": {}, "error": "Ошибка соединения с TikTok"}, False


def _parse_comment_item(cm: dict) -> dict:
    user = cm.get("user") or {}
    avatar_url = (
        _extract_first_url(user.get("avatar_thumb"))
        or _extract_first_url(user.get("avatar_medium"))
        or _extract_first_url(user.get("avatar_larger"))
    )

    images = []
    for img_item in (cm.get("image_list") or []):
        if not isinstance(img_item, dict):
            continue
        origin = _extract_first_url(img_item.get("origin_url"), prefer_web_format=True)
        medium = (
            _extract_first_url(img_item.get("medium_url"), prefer_web_format=True)
            or _extract_first_url(img_item.get("crop_url"), prefer_web_format=True)
        )
        thumb = medium or origin
        full = origin or medium
        if thumb:
            images.append({"thumb": thumb, "full": full})

    sticker_url = _extract_sticker_url(cm)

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


def fetch_tiktok_comments(video_id: str, cursor: int = 0, count: int = 20, force: bool = False) -> dict:
    cache_key = (video_id, cursor, count)
    if not force:
        cached = _comments_cache.get(cache_key)
        if cached is not None:
            return cached

    try:
        with cffi_requests.Session(impersonate="chrome") as s:
            api_url = (
                f"https://www.tiktok.com/api/comment/list/"
                f"?aid=1988&aweme_id={video_id}&count={count}&cursor={cursor}"
            )
            headers = {"Referer": f"https://www.tiktok.com/@_/video/{video_id}"}
            resp = s.get(api_url, headers=headers, timeout=15)
            data = resp.json()

        raw_comments = data.get("comments") or []
        comments = [_parse_comment_item(c) for c in raw_comments]
        next_cursor = int(data.get("cursor") or (cursor + len(comments)))
        # Защита от бесконечного цикла пагинации, если TikTok вернул пустой список с has_more=true
        has_more = bool(data.get("has_more")) and len(comments) > 0 and next_cursor > cursor

        result = {
            "comments": comments,
            "total": data.get("total"),
            "cursor": next_cursor,
            "has_more": has_more,
        }
        _comments_cache.set(cache_key, result)
        return result
    except Exception as e:
        logger.error(f"Ошибка загрузки комментариев для {video_id}: {e}")
        return {"comments": [], "total": None, "cursor": cursor, "has_more": False, "error": "Не удалось загрузить комментарии"}


def fetch_tiktok_replies(video_id: str, comment_id: str, cursor: int = 0, count: int = 10) -> dict:
    try:
        with cffi_requests.Session(impersonate="chrome") as s:
            api_url = (
                f"https://www.tiktok.com/api/comment/list/reply/"
                f"?aid=1988&item_id={video_id}&comment_id={comment_id}&count={count}&cursor={cursor}"
            )
            headers = {"Referer": f"https://www.tiktok.com/@_/video/{video_id}"}
            resp = s.get(api_url, headers=headers, timeout=15)
            data = resp.json()

        raw_replies = data.get("comments") or []
        replies = [_parse_comment_item(c) for c in raw_replies]
        next_cursor = int(data.get("cursor") or (cursor + len(replies)))
        has_more = bool(data.get("has_more")) and len(replies) > 0 and next_cursor > cursor
        return {
            "replies": replies,
            "cursor": next_cursor,
            "has_more": has_more,
        }
    except Exception as e:
        logger.error(f"Ошибка загрузки ответов на комментарий {comment_id}: {e}")
        return {"replies": [], "cursor": cursor, "has_more": False, "error": "Не удалось загрузить ответы"}


def download_tiktok_photos(video_url: str, video_id: str, job_dir: str):
    """Скачивание фото-карусели (photomode) через единый curl_cffi с лимитом размера."""
    try:
        data, _ = _fetch_rehydration_json(video_url)
        item_struct = (
            data.get("__DEFAULT_SCOPE__", {})
            .get("webapp.video-detail", {})
            .get("itemInfo", {})
            .get("itemStruct", {})
        )
        image_post = item_struct.get("imagePost") or item_struct.get("imagePostInfo")
        if not image_post:
            return None

        images = image_post.get("images") or []
        if not images:
            return None

        downloaded_images = []
        with cffi_requests.Session(impersonate="chrome") as s:
            for idx, img in enumerate(images[:10]):
                urls = (img.get("imageURL") or {}).get("urlList") or []
                if not urls:
                    continue
                img_path = os.path.join(job_dir, f"{video_id}_img_{idx}.jpg")
                try:
                    resp = s.get(urls[0], timeout=15)
                    if resp.status_code == 200 and 0 < len(resp.content) <= MAX_PHOTO_BYTES:
                        with open(img_path, "wb") as f:
                            f.write(resp.content)
                        downloaded_images.append(img_path)
                except Exception as e:
                    logger.error(f"Не удалось сохранить фото {urls[0]}: {e}")

        if not downloaded_images:
            return None

        author_obj = item_struct.get("author") or {}
        author = author_obj.get("nickname") or author_obj.get("uniqueId") or "TikTok"
        desc = item_struct.get("desc") or ""
        ts = item_struct.get("createTime")
        raw_stats = item_struct.get("stats") or {}
        return {
            "images": downloaded_images,
            "title": clean_hashtags(desc),
            "date": format_timestamp(ts, None),
            "author": author,
            "stats": {
                "playCount": int(raw_stats.get("playCount") or 0),
                "diggCount": int(raw_stats.get("diggCount") or 0),
                "commentCount": int(raw_stats.get("commentCount") or 0),
            },
        }
    except Exception as e:
        logger.error(f"Ошибка загрузки фотопоста {video_id}: {e}")
        return None


def _cookies_args() -> list[str]:
    if os.path.exists(config.COOKIES_FILE) and os.path.getsize(config.COOKIES_FILE) > 0:
        return ["--cookies", config.COOKIES_FILE]
    return []


def get_channel_videos(url: str, full_scan: bool = False) -> tuple[list[dict], str]:
    """Получение списка публикаций канала через yt-dlp --impersonate chrome."""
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
    cmd.extend(_cookies_args())
    cmd.append(url)

    try:
        result = media.run_cmd(cmd, timeout=timeout_sec)
        if result.returncode != 0 and not result.stdout.strip():
            logger.error(f"Ошибка yt-dlp для {url}: {result.stderr[:200]}")
            return [], classify_ytdlp_error(result.stderr)

        entries = []
        for line in result.stdout.strip().split("\n"):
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


def process_and_download(video_url: str, video_id: str, job_dir: str):
    """
    Скачивание и подготовка видео/фотопоста в изолированной папке job_dir.
    Предпочитает готовые H.264 потоки < 48 MB, чтобы избежать лишнего перекодирования.
    """
    filename_template = os.path.join(job_dir, f"{video_id}.%(ext)s")
    temp_file = os.path.join(job_dir, f"{video_id}_temp.mp4")
    final_file = os.path.join(job_dir, f"{video_id}.mp4")
    thumb_file = os.path.join(job_dir, f"{video_id}_thumb.jpg")

    format_selector = (
        "bestvideo[vcodec^=avc1][filesize<48M]+bestaudio/"
        "best[vcodec^=avc1][filesize<48M]/"
        "best[filesize<48M]/"
        "bestvideo+bestaudio/best"
    )

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "-f", format_selector,
        "-o", filename_template,
        "--merge-output-format", "mp4",
        "--quiet",
        "--no-playlist",
        "--impersonate", "chrome",
        *_cookies_args(),
        "--dump-json",
        "--no-simulate",
        video_url,
    ]

    try:
        result = media.run_cmd(cmd, timeout=300)
        info = {}
        for line in result.stdout.strip().split("\n"):
            if line.startswith("{"):
                try:
                    info = json.loads(line)
                except json.JSONDecodeError:
                    pass

        # Ищем скачанный видеофайл (поддержка и .mp4, и одиночных .webm/.mkv)
        downloaded_video = final_file if os.path.exists(final_file) else None
        if not downloaded_video:
            for cand in glob.glob(os.path.join(job_dir, f"{video_id}.*")):
                ext = os.path.splitext(cand)[1].lower()
                if ext in (".mp4", ".mkv", ".webm", ".mov"):
                    downloaded_video = cand
                    break

        if downloaded_video:
            os.replace(downloaded_video, temp_file)
            if media.reprocess_video_ffmpeg(temp_file, final_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
            else:
                logger.warning(f"ffmpeg не сработал, отправляем оригинал {video_id}")
                os.replace(temp_file, final_file)

            media.generate_thumbnail(final_file, thumb_file)

            raw_title = info.get("title") or info.get("description") or ""
            author = info.get("uploader") or info.get("channel") or "TikTok"
            return {
                "type": "video",
                "file_path": final_file,
                "thumb_path": thumb_file if os.path.exists(thumb_file) else None,
                "title": clean_hashtags(raw_title),
                "date": format_timestamp(info.get("timestamp"), info.get("upload_date")),
                "author": author,
                "stats": {
                    "playCount": int(info.get("view_count") or 0),
                    "diggCount": int(info.get("like_count") or 0),
                    "commentCount": int(info.get("comment_count") or 0),
                },
            }

        # Фотопост (карусель)
        logger.info(f"Видео {video_id} не обнаружено, проверяем на фотопост (photomode)...")
        photo_data = download_tiktok_photos(video_url, video_id, job_dir)
        if photo_data:
            logger.info(f"✅ Фотопост {video_id} загружен ({len(photo_data['images'])} фото)")
            return {
                "type": "photos",
                "images": photo_data["images"],
                "title": photo_data["title"],
                "date": photo_data["date"],
                "author": photo_data["author"],
                "stats": photo_data.get("stats") or {},
            }

        logger.error(f"Публикация {video_id} не загружена. Stderr: {result.stderr[:200]}")
    except subprocess.TimeoutExpired:
        logger.error(f"Таймаут (300с) при скачивании {video_url}")
    except Exception as e:
        logger.error(f"Ошибка скачивания {video_url}: {e}")

    return None
