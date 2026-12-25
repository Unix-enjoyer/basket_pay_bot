"""
Центральный диспетчер текстовых сообщений.

Каждое текстовое сообщение (не команда и не файл) проходит через эту
единственную функцию handle_text, которая решает, что с ним делать.
Порядок проверок важен — он построен от самого "узкого" случая к самому
"широкому", чтобы более специфичный сценарий не перебивался общим:

  1. У админа есть незавершённое действие (например, ждём новую цену)?
     -> это сообщение явно адресовано именно этому действию
  2. Кнопки и коды сотрудников.
  3. Заявка в хэлперы по фразе с ключевым словом.
  4. Незавершённая регистрация и кнопка покупки.
  5. Ничего не подошло -> молчим или подсказываем, что делать.
Кнопка рассмотрения заявок обрабатывается отдельно от старых диалогов.
"""

import re

from telegram import Update
from telegram.ext import ContextTypes

from database import is_admin, is_helper, get_admin_pending_action, clear_admin_pending_action, get_pending_purchase
from handlers.keyboards import (
    BTN_BUY_TICKET, BTN_SET_PRICE, BTN_GUEST_LIST, BTN_ADD_GUEST, BTN_REMOVE_GUEST,
    BTN_ADD_ADMIN, BTN_REMOVE_ADMIN, BTN_ADMIN_LIST, BTN_STATS, BTN_CANCEL_LAST_CHECKIN,
    BTN_HELP, BTN_BROADCAST, BTN_STOP_REG, BTN_START_REG, BTN_ADD_HELPER, BTN_REMOVE_HELPER,
    ADMIN_BUTTON_TEXTS, HELPER_BUTTON_TEXTS, LEGACY_BUY_TICKET_TEXTS, BTN_REVIEW_APPLICATIONS,
)
from handlers.buyer import start_purchase, handle_phone_answer
from handlers import admin as admin_handlers
from handlers.recruitment import APPLICATION_PATTERN, apply_to_be_helper, start_review

# Формат кода: 3 латинские буквы + 3 цифры (см. code_generator.py)
CODE_PATTERN = re.compile(r"^[A-Za-z]{3}\d{3}$")

# Диалоги, которые разрешены хэлперу (остальные незавершённые действия у него сбрасываются)
HELPER_ACTIONS = {"add_guest_tag", "add_guest_comment_yn", "add_guest_comment_text"}

# Какая кнопка какую функцию запускает
BUTTON_HANDLERS = {
    BTN_SET_PRICE: admin_handlers.start_set_price,
    BTN_GUEST_LIST: admin_handlers.show_guest_list,
    BTN_ADD_GUEST: admin_handlers.start_add_guest,
    BTN_REMOVE_GUEST: admin_handlers.start_remove_guest,
    BTN_ADD_ADMIN: admin_handlers.show_add_admin_help,
    BTN_REMOVE_ADMIN: admin_handlers.show_remove_admin_help,
    BTN_ADMIN_LIST: admin_handlers.show_admin_list,
    BTN_STATS: admin_handlers.show_stats,
    BTN_CANCEL_LAST_CHECKIN: admin_handlers.cancel_last_checkin,
    BTN_HELP: admin_handlers.help_command,
    BTN_BROADCAST: admin_handlers.start_broadcast,
    BTN_STOP_REG: admin_handlers.stop_registration,
    BTN_START_REG: admin_handlers.start_registration,
    BTN_ADD_HELPER: admin_handlers.show_add_helper_help,
    BTN_REMOVE_HELPER: admin_handlers.show_remove_helper_help,
}


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    text = update.message.text.strip()
    user_is_admin = is_admin(user.id)
    user_is_helper = (not user_is_admin) and is_helper(user.id)

    # Отдельный сценарий рекрутера; решения принимаются inline-кнопками,
    # поэтому не конфликтуют с обычными ответами «Да/Нет» в старых диалогах.
    if text == BTN_REVIEW_APPLICATIONS or text.casefold() == "рассмотреть заявки":
        await start_review(update, context)
        return

    # --- 1. Незавершённое действие админа ---
    if user_is_admin or user_is_helper:
        pending_action = get_admin_pending_action(user.id)
        if user_is_helper and pending_action is not None and pending_action["action"] not in HELPER_ACTIONS:
            clear_admin_pending_action(user.id)
            pending_action = None
        if pending_action is not None:
            action = pending_action["action"]
            if action == "set_price":
                await admin_handlers.handle_set_price_answer(update, context)
                return
            if action == "add_guest_tag":
                await admin_handlers.handle_add_guest_tag_answer(update, context)
                return
            if action == "add_guest_comment_yn":
                await admin_handlers.handle_add_guest_comment_yn_answer(update, context, pending_action["temp_tag"])
                return
            if action == "add_guest_comment_text":
                await admin_handlers.handle_add_guest_comment_text_answer(update, context, pending_action["temp_tag"])
                return
            if action == "remove_guest":
                await admin_handlers.handle_remove_guest_answer(update, context)
                return
            if action == "add_admin_id":
                await admin_handlers.handle_add_admin_id_answer(update, context)
                return
            if action == "remove_admin_id":
                await admin_handlers.handle_remove_admin_id_answer(update, context)
                return
            if action == "broadcast_message":
                await admin_handlers.handle_broadcast_answer(update, context)
                return
            if action == "add_helper_id":
                await admin_handlers.handle_add_helper_id_answer(update, context)
                return
            if action == "remove_helper_id":
                await admin_handlers.handle_remove_helper_id_answer(update, context)
                return
            if action == "price_notify_yn":
                await admin_handlers.handle_price_notify_yn_answer(update, context, pending_action["temp_tag"])
                return

    # --- 2. Кнопки и коды сотрудников ---
    # Они имеют приоритет даже при незавершённой покупке, чтобы новый хэлпер
    # мог работать сразу, не отменяя свою ранее начатую регистрацию.
    if user_is_admin and text in ADMIN_BUTTON_TEXTS:
        handler = BUTTON_HANDLERS[text]
        await handler(update, context)
        return

    if user_is_helper and text in HELPER_BUTTON_TEXTS:
        handler = BUTTON_HANDLERS[text]
        await handler(update, context)
        return

    if (user_is_admin or user_is_helper) and CODE_PATTERN.fullmatch(text):
        await admin_handlers.handle_entry_code(update, context, text.upper())
        return

    # --- 3. Заявка в хэлперы ---
    # Админские диалоги и кнопки намеренно обработаны раньше, чтобы, например,
    # комментарий к гостю или ручное назначение не превратились в заявку.
    if APPLICATION_PATTERN.search(text):
        await apply_to_be_helper(update, context)
        return

    # --- 4. Незавершённая регистрация и покупка ---
    pending_purchase = get_pending_purchase(user.id)
    if pending_purchase is not None and pending_purchase["stage"] == "awaiting_phone":
        await handle_phone_answer(update, context, pending_purchase)
        return

    if text == BTN_BUY_TICKET or text in LEGACY_BUY_TICKET_TEXTS:
        await start_purchase(update, context)
        return

    # --- 5. Ничего не подошло ---
    if pending_purchase is not None and pending_purchase["stage"] == "awaiting_receipt":
        await update.message.reply_text("📎 Пришли чек об оплате файлом в формате PDF.")
    # В остальных случаях молчим — чтобы не спамить людям в ответ на случайные сообщения
