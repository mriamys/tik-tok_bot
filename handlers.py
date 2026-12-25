import asyncio
import html
import logging
import math
import re
from datetime import datetime

from aiogram import F, Router, exceptions
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import db
import worker

logger = logging.getLogger(__name__)

SUPPORTS_REPLY_STYLE = "style" in getattr(KeyboardButton, "model_fields", {})
TIKTOK_PROFILE_RE = re.compile(r"^https://www\.tiktok\.com/@[A-Za-z0-9._]{1,64}$")

# Единый Router с глобальным фильтром ADMIN_ID на ВСЕ апдейты (исключает обход авторизации)
router = Router(name="admin_router")
router.message.filter(F.from_user.id == config.ADMIN_ID)
router.callback_query.filter(F.from_user.id == config.ADMIN_ID)
router.inline_query.filter(F.from_user.id == config.ADMIN_ID)


# --- ТИПИЗИРОВАННЫЕ CALLBACK DATA ---
class ListCB(CallbackData, prefix="list"):
    flt: str
    page: int


class AccCB(CallbackData, prefix="acc"):
    acc_id: int
    flt: str
    page: int


class ConfirmDelCB(CallbackData, prefix="cdel"):
    acc_id: int
    flt: str
    page: int


class DoDelCB(CallbackData, prefix="ddel"):
    acc_id: int
    flt: str
    page: int


class CancelDelCB(CallbackData, prefix="cancel"):
    acc_id: int
    flt: str
    page: int


class ScanCB(CallbackData, prefix="scan"):
    acc_id: int


class MuteCB(CallbackData, prefix="mute"):
    acc_id: int


def make_reply_btn(text: str, style: str = None, **kwargs) -> KeyboardButton:
    if style and SUPPORTS_REPLY_STYLE:
        kwargs["style"] = style
    return KeyboardButton(text=text, **kwargs)


def get_main_keyboard() -> ReplyKeyboardMarkup:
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
        return [
            a for a in all_accs
            if (not a["full_scraped"] or a["is_processing"]) and a["consecutive_fails"] == 0
        ]
    return all_accs


async def render_accounts_list(
    target: Message | CallbackQuery,
    page: int = 0,
    flt: str = "all",
    force_new_message: bool = False,
):
    all_accs = await asyncio.to_thread(db.get_accounts_detailed, worker.processing_accounts)
    total_cnt = len(all_accs)
    prob_cnt = sum(1 for a in all_accs if a["consecutive_fails"] > 0)
    scan_cnt = sum(
        1 for a in all_accs
        if (not a["full_scraped"] or a["is_processing"]) and a["consecutive_fails"] == 0
    )

    filtered = _filter_accounts(all_accs, flt)
    items_per_page = 10
    total_pages = math.ceil(len(filtered) / items_per_page) if filtered else 1
    page = max(0, min(page, total_pages - 1))

    start_idx = page * items_per_page
    current_accounts = filtered[start_idx : start_idx + items_per_page]

    kb = InlineKeyboardBuilder()
    kb.row(
        worker.make_inline_btn(
            f"Все ({total_cnt})",
            style="primary" if flt == "all" else None,
            callback_data=ListCB(flt="all", page=0).pack(),
        ),
        worker.make_inline_btn(
            f"🔴 ({prob_cnt})",
            style="danger" if flt == "prob" else None,
            callback_data=ListCB(flt="prob", page=0).pack(),
        ),
        worker.make_inline_btn(
            f"⏳ ({scan_cnt})",
            style="primary" if flt == "scan" else None,
            callback_data=ListCB(flt="scan", page=0).pack(),
        ),
    )

    if current_accounts:
        acc_buttons = [
            worker.make_inline_btn(
                _format_acc_button_label(acc),
                callback_data=AccCB(acc_id=acc["id"], flt=flt, page=page).pack(),
            )
            for acc in current_accounts
        ]
        for i in range(0, len(acc_buttons), 2):
            kb.row(*acc_buttons[i : i + 2])

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(worker.make_inline_btn("⬅️ Назад", callback_data=ListCB(flt=flt, page=page - 1).pack()))
        nav_row.append(worker.make_inline_btn(f"{page + 1} / {total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(worker.make_inline_btn("Вперёд ➡️", callback_data=ListCB(flt=flt, page=page + 1).pack()))
        kb.row(*nav_row)

    kb.row(
        worker.make_inline_btn("🔍 Быстрый поиск", style="primary", switch_inline_query_current_chat=""),
        worker.make_inline_btn("🔄 Обновить", callback_data=ListCB(flt=flt, page=page).pack()),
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

    if isinstance(target, Message) or force_new_message:
        msg = target if isinstance(target, Message) else target.message
        await msg.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        try:
            await target.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        except exceptions.TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                logger.warning(f"Не удалось обновить список: {e}")


async def render_account_card(
    target: Message | CallbackQuery,
    account_id: int,
    flt: str = "all",
    page: int = 0,
) -> bool:
    """Показывает карточку аккаунта. Возвращает True, если callback уже обработан."""
    acc = await asyncio.to_thread(db.get_account_by_id, account_id, worker.processing_accounts)
    if not acc:
        if isinstance(target, CallbackQuery):
            await target.answer("Аккаунт не найден (возможно, уже удалён).", show_alert=True)
            await render_accounts_list(target, page=0, flt=flt)
            return True
        await target.answer("❌ Аккаунт не найден.")
        return False

    uname = html.escape(acc["username"])
    safe_url = html.escape(acc["url"], quote=True)

    if acc["consecutive_fails"] > 0:
        status_line = f"🔴 <b>Проблема</b> (ошибок подряд: {acc['consecutive_fails']})"
    elif acc["is_processing"]:
        status_line = "⏳ <b>Идёт сканирование прямо сейчас</b>"
    elif not acc["full_scraped"]:
        status_line = "⏳ <b>В очереди на полное сканирование</b>"
    else:
        status_line = "🟢 <b>Работает штатно</b>"

    lines = [
        f"👤 <b><a href='{safe_url}'>@{uname}</a></b>\n",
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
        worker.make_inline_btn("🔗 Открыть TikTok", url=acc["url"]),
        worker.make_inline_btn("🔄 Сканировать", style="success", callback_data=ScanCB(acc_id=acc["id"]).pack()),
    )
    if acc["consecutive_fails"] > 0:
        kb.row(
            worker.make_inline_btn("🔕 Отложить на 7 дн.", callback_data=MuteCB(acc_id=acc["id"]).pack()),
            worker.make_inline_btn("🗑 Удалить", style="danger", callback_data=ConfirmDelCB(acc_id=acc["id"], flt=flt, page=page).pack()),
        )
    else:
        kb.row(
            worker.make_inline_btn("🗑 Удалить", style="danger", callback_data=ConfirmDelCB(acc_id=acc["id"], flt=flt, page=page).pack()),
        )
    kb.row(worker.make_inline_btn("⬅️ К списку", callback_data=ListCB(flt=flt, page=page).pack()))

    if isinstance(target, Message):
        await target.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML", disable_web_page_preview=True)
    else:
        try:
            await target.message.edit_text(
                text, reply_markup=kb.as_markup(), parse_mode="HTML", disable_web_page_preview=True
            )
        except exceptions.TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                logger.warning(f"Не удалось отредактировать карточку: {e}")
    return False


async def render_stats(message: Message):
    s = await asyncio.to_thread(db.get_stats, worker.processing_accounts)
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
            worker.make_inline_btn(
                f"🔴 Открыть проблемные ({s['problem_accounts']})",
                style="danger",
                callback_data=ListCB(flt="prob", page=0).pack(),
            )
        )
    kb.row(worker.make_inline_btn("📋 Все аккаунты", style="primary", callback_data=ListCB(flt="all", page=0).pack()))
    await message.answer(stats_text, reply_markup=kb.as_markup(), parse_mode="HTML")


async def handle_search_query(message: Message, query: str):
    q = query.strip().lstrip("@").lower()
    all_accs = await asyncio.to_thread(db.get_accounts_detailed, worker.processing_accounts)
    matches = [a for a in all_accs if q in a["username"].lower()]

    if not matches:
        await message.answer(
            f"🔍 По запросу <b>{html.escape(query)}</b> ничего не найдено.\n"
            "Попробуйте ввести часть ника или отправьте ссылку <code>https://www.tiktok.com/@username</code> для добавления.",
            parse_mode="HTML",
        )
        return

    if len(matches) == 1:
        await render_account_card(message, matches[0]["id"])
        return

    kb = InlineKeyboardBuilder()
    for acc in matches[:20]:
        kb.button(
            text=_format_acc_button_label(acc),
            callback_data=AccCB(acc_id=acc["id"], flt="all", page=0).pack(),
        )
    kb.adjust(2)

    await message.answer(
        f"🔍 <b>Найдено аккаунтов: {len(matches)}</b> (показано до 20):\nНажмите на нужный:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


# --- КОМАНДЫ ---
@router.message(Command("start"))
async def start_cmd(message: Message):
    logger.info(f"Получена команда /start от {message.from_user.id}")
    await message.answer("👋 Бот управления TikTok ссылками", reply_markup=get_main_keyboard())
    await render_accounts_list(message, page=0, flt="all")


@router.message(Command("manage", "list"))
async def list_cmd(message: Message):
    await render_accounts_list(message, page=0, flt="all")


@router.message(Command("problems"))
async def problems_cmd(message: Message):
    await render_accounts_list(message, page=0, flt="prob")


@router.message(Command("stats"))
async def stats_cmd(message: Message):
    await render_stats(message)


@router.message(Command("search"))
async def search_cmd(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        await handle_search_query(message, parts[1].strip())
    else:
        kb = InlineKeyboardBuilder()
        kb.row(worker.make_inline_btn("🔍 Живой поиск", style="primary", switch_inline_query_current_chat=""))
        await message.answer(
            "🔍 Напишите <code>/search ник</code> или просто отправьте часть ника в чат.",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )


@router.message(Command("rescan"))
async def rescan_cmd(message: Message):
    await asyncio.to_thread(db.reset_all_accounts_for_rescan)
    await message.answer(
        "🔄 <b>Все аккаунты поставлены в очередь на полное сканирование!</b>\n\n"
        "Бот проверит каждый профиль от самого первого видео до последнего и докачает всё, что пропустил.",
        parse_mode="HTML",
    )
    logger.info("Администратор запустил /rescan.")


# --- INLINE SEARCH ---
@router.inline_query()
async def inline_query_handler(inline_query: InlineQuery):
    q = (inline_query.query or "").strip().lstrip("@").lower()
    all_accs = await asyncio.to_thread(db.get_accounts_detailed, worker.processing_accounts)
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
                input_message_content=InputTextMessageContent(message_text=f"@{acc['username']}"),
            )
        )

    await inline_query.answer(results, cache_time=2, is_personal=True)


# --- CALLBACKS ---
@router.callback_query(F.data == "noop")
async def noop_callback(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(ListCB.filter())
async def list_callback(callback: CallbackQuery, callback_data: ListCB):
    await render_accounts_list(callback, page=callback_data.page, flt=callback_data.flt)
    await callback.answer()


@router.callback_query(AccCB.filter())
async def acc_card_callback(callback: CallbackQuery, callback_data: AccCB):
    answered = await render_account_card(callback, callback_data.acc_id, flt=callback_data.flt, page=callback_data.page)
    if not answered:
        await callback.answer()


@router.callback_query(ConfirmDelCB.filter())
async def confirm_delete_callback(callback: CallbackQuery, callback_data: ConfirmDelCB):
    acc = await asyncio.to_thread(db.get_account_by_id, callback_data.acc_id, worker.processing_accounts)
    if not acc:
        await callback.answer("Аккаунт уже удалён.", show_alert=True)
        await render_accounts_list(callback, page=0, flt=callback_data.flt)
        return

    safe_url = html.escape(acc["url"], quote=True)
    text = (
        f"❓ <b>Удалить аккаунт из отслеживания?</b>\n\n"
        f"👤 <a href='{safe_url}'>@{html.escape(acc['username'])}</a>\n"
        f"🎬 Отправлено видео: <b>{acc['sent_count']}</b>"
    )
    kb = InlineKeyboardBuilder()
    kb.row(
        worker.make_inline_btn(
            "✅ Да, удалить",
            style="danger",
            callback_data=DoDelCB(acc_id=callback_data.acc_id, flt=callback_data.flt, page=callback_data.page).pack(),
        ),
        worker.make_inline_btn(
            "❌ Отмена",
            callback_data=CancelDelCB(acc_id=callback_data.acc_id, flt=callback_data.flt, page=callback_data.page).pack(),
        ),
    )
    try:
        await callback.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML", disable_web_page_preview=True)
    except exceptions.TelegramBadRequest:
        await callback.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML", disable_web_page_preview=True)
    await callback.answer()


@router.callback_query(DoDelCB.filter())
async def delete_callback(callback: CallbackQuery, callback_data: DoDelCB):
    deleted_url = await asyncio.to_thread(db.delete_account_by_id, callback_data.acc_id)
    if deleted_url:
        uname = deleted_url.replace("https://www.tiktok.com/@", "")
        await callback.answer(f"✅ Удалено: @{uname}", show_alert=True)
        logger.info(f"Удалена ссылка: {deleted_url}")
    else:
        await callback.answer("❌ Аккаунт уже удалён", show_alert=True)
    await render_accounts_list(callback, page=callback_data.page, flt=callback_data.flt)


@router.callback_query(CancelDelCB.filter())
async def cancel_delete_callback(callback: CallbackQuery, callback_data: CancelDelCB):
    answered = await render_account_card(callback, callback_data.acc_id, flt=callback_data.flt, page=callback_data.page)
    if not answered:
        await callback.answer()


@router.callback_query(ScanCB.filter())
async def scan_callback(callback: CallbackQuery, callback_data: ScanCB):
    acc = await asyncio.to_thread(db.get_account_by_id, callback_data.acc_id, worker.processing_accounts)
    if not acc:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    if acc["url"] in worker.processing_accounts:
        await callback.answer("⏳ Этот аккаунт уже сканируется!", show_alert=True)
        return
    await asyncio.to_thread(db.reset_account_for_rescan, acc["url"])
    worker.spawn_background_task(worker.process_single_account(callback.bot, acc["url"], full_scan=True))
    await callback.answer(f"🚀 Запущено сканирование @{acc['username']}", show_alert=True)


@router.callback_query(MuteCB.filter())
async def mute_callback(callback: CallbackQuery, callback_data: MuteCB):
    acc = await asyncio.to_thread(db.get_account_by_id, callback_data.acc_id, worker.processing_accounts)
    if not acc:
        await callback.answer("Аккаунт не найден.", show_alert=True)
        return
    await asyncio.to_thread(db.mute_account_notifications, acc["url"], 7)
    await callback.answer(f"🔕 Напоминания для @{acc['username']} отложены на 7 дней", show_alert=True)


# --- ТЕКСТОВЫЕ КНОПКИ, ДОБАВЛЕНИЕ И ПОИСК ---
@router.message(F.text)
async def text_handler(message: Message):
    text = message.text.strip()

    if text in ("➕ Добавить", "➕ Добавить ссылку"):
        await message.answer(
            "📝 Отправьте ссылку на аккаунт TikTok в формате:\n"
            "<code>https://www.tiktok.com/@username</code>",
            parse_mode="HTML",
        )
        return

    if text in ("📋 Аккаунты", "📋 Список"):
        await render_accounts_list(message, page=0, flt="all")
        return

    if text == "🔴 Проблемные":
        await render_accounts_list(message, page=0, flt="prob")
        return

    if text == "🔍 Поиск":
        kb = InlineKeyboardBuilder()
        kb.row(worker.make_inline_btn("🔍 Открыть живой поиск", style="primary", switch_inline_query_current_chat=""))
        await message.answer(
            "🔍 <b>Поиск аккаунта</b>\n\n"
            "Просто напишите часть ника прямо сюда в чат (например: <code>kalat</code>) — "
            "или нажмите кнопку ниже для живого поиска (если включён Inline Mode в @BotFather).",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )
        return

    if text == "📊 Статистика":
        await render_stats(message)
        return

    if text == "🔄 Перепроверить всё":
        await rescan_cmd(message)
        return

    if text.startswith("/"):
        return

    if text.startswith("https://www.tiktok.com/@"):
        clean_url = text.split("?")[0].rstrip("/")
        if not TIKTOK_PROFILE_RE.match(clean_url):
            await message.answer(
                "⚠️ Некорректная ссылка на профиль TikTok.\n"
                "Нужен формат: <code>https://www.tiktok.com/@username</code>",
                parse_mode="HTML",
            )
            return

        if await asyncio.to_thread(db.add_account, clean_url):
            await message.answer(
                f"✅ Ссылка добавлена: {html.escape(clean_url)}\n"
                "🚀 Запускаю полное сканирование профиля со всеми видео в канал...",
                parse_mode="HTML",
            )
            logger.info(f"Добавлена новая ссылка: {clean_url}. Запуск полного сканирования...")
            worker.spawn_background_task(worker.process_single_account(message.bot, clean_url, full_scan=True))
        else:
            acc_id = await asyncio.to_thread(db.get_account_id_by_url, clean_url)
            await message.answer(f"⚠️ Ссылка уже существует: {html.escape(clean_url)}", parse_mode="HTML")
            if acc_id:
                await render_account_card(message, acc_id)
        return

    if 2 <= len(text) <= 40 and " " not in text:
        await handle_search_query(message, text)
