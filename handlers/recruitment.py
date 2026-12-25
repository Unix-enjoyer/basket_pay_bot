"""Заявки в хэлперы и последовательное рассмотрение рекрутерами.

Заявки и решения хранятся в SQLite. Только навигация по текущей очереди
хранится в context.user_data; после перезапуска можно начать рассмотрение снова.
Кнопки решений привязаны к конкретному кандидату и сеансу, а не к тексту «Да».
"""

import re
import secrets

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import GROUP_CHAT_ID, RECRUITERS_TEXT
from database import (
    decide_helper_application,
    get_admin_pending_action,
    get_helper_application,
    get_pending_helper_application_ids,
    get_pending_helper_applications,
    is_admin,
    is_helper,
    is_recruiter,
    submit_helper_application,
    sync_recruiter,
)
from handlers.keyboards import get_keyboard_for, RECRUITER_HELP_TEXT
from logger_setup import logger


APPLICATION_PATTERN = re.compile(r"х[эеё]лпер", re.IGNORECASE)
CALLBACK_PREFIX = "helper_review:"
SESSION_KEY = "helper_review_session"


async def group_membership(context, user_id: int):
    """True — участник, False — не участник, None — Telegram не дал проверить."""
    try:
        member = await context.bot.get_chat_member(GROUP_CHAT_ID, user_id)
        if member.status in ("member", "administrator", "creator"):
            return True
        if member.status == "restricted":
            return bool(member.is_member)
        return False
    except TelegramError as exc:
        logger.warning(f"Не удалось проверить членство user_id={user_id}: {exc}")
        return None


async def observe_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Срабатывает до основных обработчиков, включая команды и PDF."""
    user = update.effective_user
    message = update.effective_message
    state = sync_recruiter(user.id, user.username)
    # /start сам показывает актуальную клавиатуру и справку.
    first_word = (message.text or "").split(maxsplit=1)
    if first_word and first_word[0].split("@")[0].lower() == "/start":
        return
    if state == "new":
        # Не заменяем временную клавиатуру Да/Нет во время старого админского диалога.
        if (is_admin(user.id) or is_helper(user.id)) and get_admin_pending_action(user.id):
            await message.reply_text(RECRUITER_HELP_TEXT + "\nЗаверши текущий диалог или открой /start.")
        else:
            await message.reply_text(RECRUITER_HELP_TEXT, reply_markup=get_keyboard_for(user.id))
    elif state == "removed":
        context.user_data.pop(SESSION_KEY, None)
        await message.reply_text("Доступ к рассмотрению заявок изменился.", reply_markup=get_keyboard_for(user.id))


async def apply_to_be_helper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message
    # Для человека с ролью повторной заявки никогда не требуется.
    if is_admin(user.id) or is_helper(user.id):
        await message.reply_text("У тебя уже есть роль администратора или хэлпера.")
        return
    membership = await group_membership(context, user.id)
    if membership is None:
        await message.reply_text("Не удалось проверить членство в группе. Попробуй чуть позже.")
        return
    if not membership:
        await message.reply_text("Заявки принимаются только от участников группы турнира.")
        return
    status, days = submit_helper_application(user.id, user.username, user.full_name)
    replies = {
        "created": "✅ Твоя заявка принята! Дождись решения рекрутеров.",
        "pending": "Твоя заявка уже на рассмотрении.",
        "role": "У тебя уже есть роль администратора или хэлпера.",
        "cooldown": f"Повторно подать заявку можно через {days} дн.",
    }
    await message.reply_text(replies[status])


def _candidate_name(row) -> str:
    return (f"@{row['username']}" if row["username"] else row["full_name"]).replace("\n", " ").replace("\r", " ")


def _review_keyboard(session, application_id: int):
    prefix = f"{CALLBACK_PREFIX}{session['token']}:{application_id}:"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Да", callback_data=prefix + "yes"),
            InlineKeyboardButton("Нет", callback_data=prefix + "no"),
        ],
        [InlineKeyboardButton("Завершить рассмотрение", callback_data=prefix + "stop")],
    ])


async def _show_next(message, context) -> None:
    session = context.user_data.get(SESSION_KEY)
    if session is None:
        return
    ids = session["ids"]
    while session["position"] < len(ids):
        position = session["position"]
        application_id = ids[position]
        row = get_helper_application(application_id)
        if not row or row["status"] != "pending":
            session["position"] += 1
            continue
        name = _candidate_name(row)
        await message.reply_text(
            f"Заявка {position + 1} из {len(ids)}\n\n"
            f"Назначить {name} хэлпером?",
            reply_markup=_review_keyboard(session, application_id),
        )
        return
    context.user_data.pop(SESSION_KEY, None)
    remaining = len(get_pending_helper_application_ids())
    text = "✅ Рассмотрение завершено."
    if remaining:
        text += f"\nНеобработанных заявок: {remaining}. Для продолжения нажми «Рассмотреть заявки»."
    else:
        text += "\nНеобработанных заявок нет."
    await message.reply_text(text)


async def start_review(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message
    # Проверяем настоящий username из обновления Telegram, а не введённый текст.
    sync_recruiter(user.id, user.username)
    if not is_recruiter(user.id):
        await message.reply_text("⛔ Рассматривать заявки могут только рекрутеры.")
        return
    membership = await group_membership(context, user.id)
    if membership is not True:
        await message.reply_text(
            "Не удалось проверить членство в группе. Попробуй чуть позже."
            if membership is None else "⛔ Рассматривать заявки могут только рекрутеры из группы турнира."
        )
        return
    rows = get_pending_helper_applications()
    ids = [row["id"] for row in rows]
    context.user_data.pop(SESSION_KEY, None)
    if not ids:
        await message.reply_text("Необработанных заявок нет.", reply_markup=get_keyboard_for(user.id))
        return
    # Сначала список, затем отдельные вопросы. Разбиваем длинный список,
    # чтобы не превышать лимит длины сообщения Telegram.
    chunk = f"📋 Необработанные заявки ({len(rows)}):"
    for number, row in enumerate(rows, 1):
        line = f"\n{number}. {_candidate_name(row)}"
        if len(chunk) + len(line) > 1600:
            await message.reply_text(chunk)
            chunk = "Продолжение списка:"
        chunk += line
    await message.reply_text(chunk)
    context.user_data[SESSION_KEY] = {
        "token": secrets.token_hex(8),
        "ids": ids,
        "position": 0,
    }
    await _show_next(message, context)


async def _remove_buttons(query) -> None:
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError as exc:
        # Даже если кнопки не удалось убрать, повторное решение будет невозможно.
        logger.warning(f"Не удалось убрать кнопки рассмотрения: {exc}")


async def review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    chat = update.effective_chat
    if chat is None or chat.type != "private" or chat.id != user.id or not isinstance(query.message, Message):
        await query.answer("Эта кнопка доступна только в личном чате.", show_alert=True)
        return
    sync_recruiter(user.id, user.username)
    if not is_recruiter(user.id):
        context.user_data.pop(SESSION_KEY, None)
        await query.answer("У тебя нет прав рекрутера.", show_alert=True)
        return

    # Проверяем, что нажат именно текущий вопрос. Старые кнопки после остановки,
    # нового сеанса или перезапуска не могут обработать следующую заявку.
    session = context.user_data.get(SESSION_KEY)
    parts = (query.data or "").split(":")
    if (
        session is None or len(parts) != 4 or parts[1] != session["token"]
        or session["position"] >= len(session["ids"])
        or parts[2] != str(session["ids"][session["position"]])
        or parts[3] not in ("yes", "no", "stop")
    ):
        await query.answer("Кнопка устарела. Нажми «Рассмотреть заявки».", show_alert=True)
        return

    action = parts[3]
    application_id = session["ids"][session["position"]]
    await query.answer()
    message = query.message
    if action == "stop":
        context.user_data.pop(SESSION_KEY, None)
        await _remove_buttons(query)
        await message.reply_text(
            "Рассмотрение остановлено. Необработанные заявки остались в очереди.",
            reply_markup=get_keyboard_for(user.id),
        )
        return

    membership = await group_membership(context, user.id)
    if membership is not True:
        await message.reply_text(
            "Не удалось проверить членство в группе. Попробуй ещё раз."
            if membership is None else "⛔ Для рассмотрения заявок нужно состоять в группе турнира."
        )
        return

    row = get_helper_application(application_id)
    if row and row["status"] == "pending" and action == "yes":
        membership = await group_membership(context, row["user_id"])
        if membership is not True:
            session["position"] += 1
            await _remove_buttons(query)
            await message.reply_text(
                "Не удалось проверить членство кандидата. Заявка остаётся на рассмотрении."
                if membership is None else
                "Кандидат вышел из группы турнира. Заявка остаётся на рассмотрении до его возвращения."
            )
            await _show_next(message, context)
            return

    # Статус заявки и выдача роли изменяются атомарно. Повторное нажатие,
    # решение другого рекрутера и ручное назначение не выдадут роль повторно.
    result = decide_helper_application(application_id, user.id, approve=action == "yes")
    session["position"] += 1
    await _remove_buttons(query)
    if result in ("approved", "rejected"):
        candidate_id = row["user_id"]
        if result == "approved":
            notice = f"🧢 Ты хэлпер! Обратись за информацией к рекрутерам: {RECRUITERS_TEXT}"
            markup = get_keyboard_for(candidate_id)
            report = "✅ Кандидат назначен хэлпером."
        else:
            notice = "К сожалению, сейчас заявка не одобрена. Повторно подать её можно через неделю."
            markup = None
            report = "Заявка отклонена."
        try:
            await context.bot.send_message(chat_id=candidate_id, text=notice, reply_markup=markup)
        except TelegramError as exc:
            logger.warning(f"Решение по заявке {application_id} сохранено, сообщение не доставлено: {exc}")
            report += "\n⚠️ Уведомление кандидату не доставлено."
        await message.reply_text(report)
    elif result == "forbidden":
        context.user_data.pop(SESSION_KEY, None)
        await message.reply_text("⛔ Доступ к рассмотрению заявок изменился.")
        return
    else:
        await message.reply_text("Эта заявка уже обработана или кандидат уже получил роль.")
    await _show_next(message, context)
