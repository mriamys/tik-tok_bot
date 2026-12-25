import asyncio
import html
import logging
import os
from datetime import datetime

from aiogram import Bot, exceptions
from aiogram.types import FSInputFile, InlineKeyboardButton, InputMediaPhoto
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import db
import media
import tiktok

logger = logging.getLogger(__name__)

SUPPORTS_INLINE_STYLE = "style" in getattr(InlineKeyboardButton, "model_fields", {})

processing_accounts: set[str] = set()
background_tasks: set[asyncio.Task] = set()
_upload_lock: asyncio.Lock | None = None
_download_sem: asyncio.Semaphore | None = None


def get_upload_lock() -> asyncio.Lock:
    global _upload_lock
    if _upload_lock is None:
        _upload_lock = asyncio.Lock()
    return _upload_lock


def get_download_sem() -> asyncio.Semaphore:
    global _download_sem
    if _download_sem is None:
        _download_sem = asyncio.Semaphore(2)
    return _download_sem


def spawn_background_task(coro) -> asyncio.Task:
    """Создаёт отслеживаемую фоновую задачу с логированием исключений."""
    task = asyncio.create_task(coro)
    background_tasks.add(task)

    def _done(t: asyncio.Task):
        background_tasks.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc:
                logger.error(f"Необработанная ошибка в фоновой задаче: {exc}", exc_info=exc)

    task.add_done_callback(_done)
    return task


def make_inline_btn(text: str, style: str = None, **kwargs) -> InlineKeyboardButton:
    if style and SUPPORTS_INLINE_STYLE:
        kwargs["style"] = style
    return InlineKeyboardButton(text=text, **kwargs)


def format_compact_number(n) -> str:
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
    uname = config.BOT_USERNAME or "download_dme_bot"
    return f"https://t.me/{uname}/{config.MINIAPP_SHORT_NAME}?startapp=v_{video_id}"


def build_video_channel_markup(video_id: str, stats: dict = None):
    st = stats or {}
    plays = int(st.get("playCount") or 0)
    likes = int(st.get("diggCount") or 0)
    comms = int(st.get("commentCount") or 0)

    if plays > 0 or likes > 0 or comms > 0:
        label = (
            f"👁 {format_compact_number(plays)}  •  "
            f"❤️ {format_compact_number(likes)}  •  "
            f"💬 {format_compact_number(comms)}"
        )
    else:
        label = "💬 Комментарии и статистика"

    kb = InlineKeyboardBuilder()
    kb.row(make_inline_btn(label, url=get_miniapp_url(video_id)))
    return kb.as_markup()


def build_caption(
    date_str: str,
    title: str,
    author: str,
    video_url: str,
    extra_link_html: str = "",
    extra_link_plain: str = "",
    max_len: int = 1024,
) -> str:
    """
    Собирает безопасную HTML-подпись с экранированием спецсимволов и строгим
    соблюдением лимита Telegram 1024 символа по итоговому отображаемому тексту.
    """
    safe_date = html.escape(str(date_str or ""), quote=False)
    safe_author = html.escape(str(author or "TikTok"), quote=False)
    safe_url = html.escape(str(video_url or ""), quote=True)

    header = f"📅 <b>{safe_date}</b>\n"
    footer = f"\n\n👤 Канал: <b>{safe_author}</b>\nИсточник: <a href='{safe_url}'>TikTok</a>{extra_link_html}"

    plain_overhead = len(f"📅 {date_str}\n\n\n👤 Канал: {author}\nИсточник: TikTok{extra_link_plain}")
    max_title_chars = max(0, max_len - plain_overhead - 20)

    clean_t = (title or "").strip()
    if len(clean_t) > max_title_chars:
        clean_t = clean_t[: max(0, max_title_chars - 1)].rstrip() + "…"

    safe_title = html.escape(clean_t, quote=False)
    return f"{header}{safe_title}{footer}" if safe_title else f"{header.rstrip()}{footer}"


async def notify_admin_account_down(
    bot: Bot,
    account_url: str,
    fails: int = 10,
    error_reason: str = "",
    is_repeat: bool = False,
):
    username = account_url.replace("https://www.tiktok.com/@", "")
    acc_id = await asyncio.to_thread(db.get_account_id_by_url, account_url)
    title_prefix = (
        "🔁 <b>Повторное напоминание: аккаунт не работает</b>"
        if is_repeat
        else "⚠️ <b>Аккаунт перестал отвечать</b>"
    )
    reason_block = f"\nПричина: <i>{html.escape(error_reason)}</i>" if error_reason else ""
    safe_url = html.escape(account_url, quote=True)
    text = (
        f"{title_prefix}\n\n"
        f"👤 <a href='{safe_url}'>@{html.escape(username)}</a>\n"
        f"❌ Ошибок подряд: <b>{fails}</b>"
        f"{reason_block}\n\n"
        f"Напоминание будет приходить раз в {config.FAIL_REPEAT_HOURS} ч., пока аккаунт не заработает или не будет удалён."
    )

    kb = InlineKeyboardBuilder()
    if acc_id:
        kb.row(
            make_inline_btn("🗑 Удалить аккаунт", style="danger", callback_data=f"cdel:{acc_id}:prob:0"),
            make_inline_btn("🔄 Проверить сейчас", style="primary", callback_data=f"scan:{acc_id}"),
        )
        kb.row(
            make_inline_btn("🔕 Отложить на 7 дней", callback_data=f"mute:{acc_id}"),
            make_inline_btn("👤 Карточка", callback_data=f"acc:{acc_id}:prob:0"),
        )

    try:
        await bot.send_message(
            chat_id=config.ADMIN_ID,
            text=text,
            reply_markup=kb.as_markup() if acc_id else None,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        logger.info(f"Уведомление админу (повтор={is_repeat}): {account_url} недоступен ({fails} ошибок)")
    except Exception as e:
        logger.error(f"Не удалось отправить уведомление админу: {e}")


async def _send_prepared_post(
    bot: Bot,
    account: str,
    video_id: str,
    video_url: str,
    result: dict,
) -> tuple[bool, bool]:
    """
    Отправляет подготовленную публикацию в канал.
    Возвращает (sent_ok, was_transient_error).
    На TelegramRetryAfter ждёт retry_after и повторяет отправку тем же файлом.
    """
    post_type = result.get("type")
    title = result.get("title", "")
    date_str = result.get("date", "")
    author = result.get("author", "TikTok")
    initial_stats = result.get("stats") or {}

    async def _do_send():
        if post_type == "video":
            file_path = result["file_path"]
            caption = build_caption(date_str, title, author, video_url)
            w, h = await asyncio.to_thread(media.get_video_dimensions, file_path)
            kwargs = {}
            if w and h:
                kwargs["width"] = w
                kwargs["height"] = h
            thumb_path = result.get("thumb_path")
            if thumb_path and os.path.exists(thumb_path):
                kwargs["thumbnail"] = FSInputFile(thumb_path)

            sent_msg = await bot.send_video(
                chat_id=config.CHANNEL_ID,
                video=FSInputFile(file_path),
                caption=caption,
                parse_mode="HTML",
                supports_streaming=True,
                reply_markup=build_video_channel_markup(video_id, initial_stats),
                **kwargs,
            )
            await asyncio.to_thread(db.mark_video_sent, video_id, account)
            await asyncio.to_thread(
                db.save_channel_post, video_id, config.CHANNEL_ID, sent_msg.message_id, video_url, initial_stats
            )
            logger.info(f"Видео {video_id} отправлено.")
            return

        if post_type == "photos":
            images = result.get("images") or []
            if len(images) == 1:
                caption = build_caption(date_str, title, author, video_url)
                sent_msg = await bot.send_photo(
                    chat_id=config.CHANNEL_ID,
                    photo=FSInputFile(images[0]),
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=build_video_channel_markup(video_id, initial_stats),
                )
                await asyncio.to_thread(
                    db.save_channel_post, video_id, config.CHANNEL_ID, sent_msg.message_id, video_url, initial_stats
                )
            else:
                miniapp_html = f"\n💬 <a href='{html.escape(get_miniapp_url(video_id), quote=True)}'>Комментарии и статистика</a>"
                miniapp_plain = "\n💬 Комментарии и статистика"
                album_caption = build_caption(
                    date_str, title, author, video_url,
                    extra_link_html=miniapp_html,
                    extra_link_plain=miniapp_plain,
                )
                media_group = [
                    InputMediaPhoto(
                        media=FSInputFile(img),
                        caption=album_caption if idx == 0 else None,
                        parse_mode="HTML",
                    )
                    for idx, img in enumerate(images[:10])
                ]
                await bot.send_media_group(chat_id=config.CHANNEL_ID, media=media_group)

            await asyncio.to_thread(db.mark_video_sent, video_id, account)
            logger.info(f"Фотопост {video_id} отправлен.")

    for attempt in range(2):
        try:
            await _do_send()
            return True, False
        except exceptions.TelegramRetryAfter as e:
            logger.warning(f"Лимит Telegram ({video_id}). Ждем {e.retry_after} сек.")
            await asyncio.sleep(e.retry_after)
            if attempt == 1:
                return False, True
        except (exceptions.TelegramBadRequest, exceptions.TelegramEntityTooLarge) as e:
            logger.error(f"Постоянная ошибка Telegram для {video_id}: {e}")
            await asyncio.to_thread(db.mark_video_failed, video_id)
            return False, False
        except Exception as e:
            logger.error(f"Ошибка отправки публикации {video_id}: {e}")
            await asyncio.to_thread(db.mark_video_failed, video_id)
            return False, True
    return False, True


async def process_single_account(bot: Bot, account: str, full_scan: bool = False):
    """Обработать один аккаунт: получить список, скачать/подготовить и отправить новые публикации."""
    if account in processing_accounts:
        logger.info(f"Аккаунт {account} уже обрабатывается в другой задаче, пропускаем дубль.")
        return

    processing_accounts.add(account)
    had_transient_error = False
    try:
        logger.info(f"Проверяем: {account} (полный_скан={full_scan})")
        videos, error_reason = await asyncio.to_thread(tiktok.get_channel_videos, account, full_scan)

        if not videos:
            fails, last_notified_at, muted_until = await asyncio.to_thread(
                db.record_account_failure, account, error_reason
            )
            logger.warning(f"Нет видео для {account} (подряд неудач: {fails}, причина: {error_reason})")
            if db.should_notify_account_down(fails, last_notified_at, muted_until):
                await notify_admin_account_down(
                    bot, account, fails, error_reason, is_repeat=bool(last_notified_at)
                )
                await asyncio.to_thread(db.mark_account_notified, account)
            return

        await asyncio.to_thread(db.record_account_success, account)

        # Батчевая фильтрация одним запросом в БД вместо тысяч синхронных открытий
        sent_ids, failed_ids = await asyncio.to_thread(db.get_skip_video_ids)
        new_entries = [
            e for e in reversed(videos)
            if e.get("id") and e.get("url")
            and str(e["id"]) not in sent_ids
            and str(e["id"]) not in failed_ids
        ]

        if new_entries:
            logger.info(f"Найдено новых публикаций для {account}: {len(new_entries)} из {len(videos)}")
        else:
            logger.info(f"Для {account} нет новых публикаций (всего на канале {len(videos)})")

        upload_lock = get_upload_lock()
        dl_sem = get_download_sem()

        for entry in new_entries:
            video_id = str(entry["id"])
            video_url = entry["url"]

            if await asyncio.to_thread(db.is_video_sent, video_id) or await asyncio.to_thread(db.is_video_failed, video_id):
                continue

            job_dir = await asyncio.to_thread(media.create_job_dir, video_id)
            try:
                # 1. Скачивание и сжатие вне upload_lock (ограничено семафором=2)
                async with dl_sem:
                    logger.info(f"Обрабатываю публикацию: {video_id}")
                    result = await asyncio.to_thread(tiktok.process_and_download, video_url, video_id, job_dir)
                    if not result:
                        logger.error(f"Не удалось скачать публикацию {video_id}. Отмечаем как неудачную.")
                        await asyncio.to_thread(db.mark_video_failed, video_id)
                        continue

                    if result.get("type") == "video":
                        file_path = result["file_path"]
                        file_size_mb = await asyncio.to_thread(lambda p: os.path.getsize(p) / (1024 * 1024), file_path)
                        if file_size_mb > config.MAX_FILE_SIZE_MB:
                            logger.warning(
                                f"Файл {video_id} ({file_size_mb:.2f} MB) > {config.MAX_FILE_SIZE_MB} MB. Сжимаем..."
                            )
                            comp_path = os.path.join(job_dir, f"{video_id}_comp.mp4")
                            ok = await asyncio.to_thread(media.compress_video_to_size, file_path, comp_path, 44)
                            if ok and os.path.exists(comp_path):
                                comp_mb = await asyncio.to_thread(lambda p: os.path.getsize(p) / (1024 * 1024), comp_path)
                                if comp_mb <= config.MAX_FILE_SIZE_MB:
                                    result["file_path"] = comp_path
                                    logger.info(f"✅ Видео {video_id} сжато до {comp_mb:.2f} MB")
                                else:
                                    logger.warning(
                                        f"Видео {video_id} после сжатия всё ещё {comp_mb:.2f} MB > {config.MAX_FILE_SIZE_MB} MB. Пропускаем."
                                    )
                                    await asyncio.to_thread(db.mark_video_failed, video_id)
                                    continue
                            else:
                                logger.warning(f"Не удалось сжать {video_id}. Отмечаем попытку как неудачную.")
                                await asyncio.to_thread(db.mark_video_failed, video_id)
                                continue

                # 2. Последовательная отправка в Telegram + пауза под upload_lock
                async with upload_lock:
                    if await asyncio.to_thread(db.is_video_sent, video_id):
                        continue
                    sent_ok, transient = await _send_prepared_post(bot, account, video_id, video_url, result)
                    if transient:
                        had_transient_error = True
                    if sent_ok:
                        await asyncio.sleep(config.DELAY_BETWEEN_UPLOADS)
            finally:
                await asyncio.to_thread(media.remove_job_dir, job_dir)

        if full_scan and not had_transient_error:
            await asyncio.to_thread(db.mark_account_fully_scraped, account)
            logger.info(f"✅ Полное сканирование для {account} завершено.")
        elif full_scan and had_transient_error:
            logger.warning(f"Полное сканирование {account} завершено с временными ошибками — повторим в следующем цикле.")
    finally:
        processing_accounts.discard(account)


async def sync_channel_post_button(bot: Bot, video_id: str, stats: dict):
    """Обновляет кнопку со статистикой под постом в канале, если цифры изменились."""
    post = await asyncio.to_thread(db.get_channel_post, video_id)
    if not post:
        return
    chat_id, message_id, _, last_plays, last_likes, last_comms = post
    plays = int(stats.get("playCount") or 0)
    likes = int(stats.get("diggCount") or 0)
    comms = int(stats.get("commentCount") or 0)

    if plays == 0 and likes == 0 and comms == 0:
        return

    if (plays, likes, comms) == (last_plays, last_likes, last_comms):
        await asyncio.to_thread(db.update_channel_post_stats_db, video_id, plays, likes, comms)
        return

    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=build_video_channel_markup(video_id, stats),
        )
        await asyncio.to_thread(db.update_channel_post_stats_db, video_id, plays, likes, comms)
    except exceptions.TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            await asyncio.to_thread(db.update_channel_post_stats_db, video_id, plays, likes, comms)
        else:
            logger.debug(f"Не удалось обновить кнопку для {video_id}: {e}")
    except exceptions.TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after)
    except Exception as e:
        logger.debug(f"Ошибка обновления кнопки для {video_id}: {e}")


async def check_videos(bot: Bot):
    """Основной периодический цикл проверки всех аккаунтов (устойчив к исключениям)."""
    try:
        while True:
            try:
                accounts = await asyncio.to_thread(db.get_all_accounts)
                for account in accounts:
                    try:
                        is_scraped = await asyncio.to_thread(db.is_account_fully_scraped, account)
                        await process_single_account(bot, account, full_scan=not is_scraped)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        logger.error(f"Ошибка при обработке аккаунта {account}: {e}", exc_info=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Ошибка в основном цикле check_videos: {e}", exc_info=True)

            logger.info(f"Пауза {config.CHECK_INTERVAL} сек.")
            await asyncio.sleep(config.CHECK_INTERVAL)
    except asyncio.CancelledError:
        logger.info("Цикл скачивания видео остановлен.")


async def refresh_recent_post_stats(bot: Bot):
    """Фоновое автообновление статистики под свежими постами до 48 часов (устойчиво к исключениям)."""
    try:
        await asyncio.sleep(30)
        while True:
            try:
                due_posts = await asyncio.to_thread(db.get_posts_due_for_stats_refresh, 15)
                for row in due_posts:
                    vid, _, _, url, _, _, _, _, _ = row
                    data, _ = await asyncio.to_thread(tiktok.fetch_tiktok_video_stats, vid, url)
                    stats = data.get("stats") or {}
                    if stats:
                        await sync_channel_post_button(bot, vid, stats)
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Ошибка в цикле refresh_recent_post_stats: {e}", exc_info=True)
            await asyncio.sleep(600)
    except asyncio.CancelledError:
        logger.info("Задача автообновления статистики остановлена.")


async def daily_db_backup(bot: Bot):
    """Атомарный сжатый бэкап SQLite каждый день в 5:00 утра."""
    try:
        while True:
            now = datetime.now()
            target_time = now.replace(hour=5, minute=0, second=0, microsecond=0)
            if now >= target_time:
                from datetime import timedelta
                target_time += timedelta(days=1)

            sleep_seconds = (target_time - now).total_seconds()
            logger.info(
                f"Запланирована отправка бэкапа БД через {sleep_seconds / 3600:.2f} ч. "
                f"(в {target_time.strftime('%Y-%m-%d %H:%M:%S')})"
            )
            await asyncio.sleep(sleep_seconds)

            backup_gz = os.path.join(config.TMP_DIR, f"videos_{datetime.now().strftime('%Y-%m-%d')}.db.gz")
            try:
                if os.path.exists(config.DB_PATH):
                    await asyncio.to_thread(db.backup_db_gzip, backup_gz)
                    await bot.send_document(
                        chat_id=config.ADMIN_ID,
                        document=FSInputFile(backup_gz),
                        caption=f"📦 Ежедневный бэкап БД (5:00)\nДата: {datetime.now().strftime('%Y-%m-%d')}",
                    )
                    logger.info("Атомарный бэкап БД успешно отправлен админу.")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Ошибка при отправке бэкапа: {e}")
            finally:
                if os.path.exists(backup_gz):
                    try:
                        os.remove(backup_gz)
                    except OSError:
                        pass

            await asyncio.sleep(60)
    except asyncio.CancelledError:
        logger.info("Задача бэкапа остановлена.")
