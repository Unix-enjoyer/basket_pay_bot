"""
Обработчик команды /start.
Показывает приветствие и кнопку регистрации.
Если пишет администратор — показывает расширенную клавиатуру с админ-кнопками.
"""

from telegram import Update
from telegram.ext import ContextTypes

from database import is_admin, is_helper, is_recruiter, sync_recruiter
from handlers.keyboards import get_keyboard_for, ADMIN_HELP_TEXT, HELPER_HELP_TEXT, RECRUITER_HELP_TEXT
from logger_setup import logger

WELCOME_TEXT = (
    "🏀 Привет! Здесь можно зарегистрироваться на Баскет Фест. Билет оформляется только на тебя.\n\n"
    "Чтобы начать, нажми кнопку «🎟 Зарегистрироваться»."
)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    logger.info(f"/start от user_id={user.id} (@{user.username})")

    sync_recruiter(user.id, user.username)
    recruiter = is_recruiter(user.id)
    keyboard = get_keyboard_for(user.id)

    if is_admin(user.id):
        await update.message.reply_text(WELCOME_TEXT, reply_markup=keyboard)
        help_text = "🔑 Вы администратор.\n\n" + ADMIN_HELP_TEXT
        if recruiter:
            help_text += "\n\n" + RECRUITER_HELP_TEXT
        await update.message.reply_text(help_text)
    elif is_helper(user.id):
        help_text = "🧢 Привет! Ты хэлпер Баскет Феста.\n\n" + HELPER_HELP_TEXT
        if recruiter:
            help_text += "\n\n" + RECRUITER_HELP_TEXT
        await update.message.reply_text(help_text, reply_markup=keyboard)
    elif recruiter:
        await update.message.reply_text(RECRUITER_HELP_TEXT, reply_markup=keyboard)
    else:
        await update.message.reply_text(WELCOME_TEXT, reply_markup=keyboard)
