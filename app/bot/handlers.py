import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from app.config import Settings
from app.db import Database

logger = logging.getLogger(__name__)

GREETING = (
    "Здравствуйте! 👋\n\n"
    "Опишите ваш вопрос или заявку одним или несколькими сообщениями — "
    "оператор ответит вам прямо в этом чате."
)

# Подписи для сообщений без текста (фото, документы и т. п.)
CONTENT_LABELS = {
    "photo": "фото",
    "video": "видео",
    "document": "документ",
    "audio": "аудио",
    "voice": "голосовое сообщение",
    "video_note": "видеосообщение",
    "sticker": "стикер",
    "animation": "GIF",
    "contact": "контакт",
    "location": "геопозиция",
}


def describe_message(message: Message) -> str:
    """Текстовое представление сообщения клиента для хранения и показа в панели."""
    if message.text:
        return message.text
    label = CONTENT_LABELS.get(message.content_type, message.content_type)
    if message.contact:
        c = message.contact
        return f"[{label}] {c.first_name or ''} {c.last_name or ''} {c.phone_number}".strip()
    if message.location:
        return f"[{label}] {message.location.latitude}, {message.location.longitude}"
    caption = message.caption or ""
    return f"[{label}] {caption}".strip()


def create_router(db: Database, settings: Settings) -> Router:
    router = Router(name="client")
    # Бот работает только в личных сообщениях с клиентами
    router.message.filter(F.chat.type == "private")

    @router.message(CommandStart())
    async def on_start(message: Message) -> None:
        await message.answer(GREETING)

    @router.message(Command("status"))
    async def on_status(message: Message) -> None:
        ticket = await db.get_open_ticket(message.from_user.id)
        if ticket:
            await message.answer(f"Ваша заявка №{ticket.id} в работе. Оператор скоро ответит.")
        else:
            await message.answer("У вас нет открытых заявок. Просто напишите сообщение, чтобы создать новую.")

    @router.message()
    async def on_message(message: Message, bot: Bot) -> None:
        user = message.from_user
        if user is None:
            return

        await db.upsert_user(
            user_id=user.id,
            chat_id=message.chat.id,
            username=user.username,
            first_name=user.first_name,
            last_name=user.last_name,
        )
        ticket, created = await db.add_incoming_message(
            user_id=user.id,
            text=describe_message(message),
            tg_message_id=message.message_id,
        )

        if not created:
            return

        await message.answer(
            f"Заявка №{ticket.id} принята ✅\n"
            "Оператор ответит вам здесь. Можете дополнить заявку следующими сообщениями."
        )

        if settings.admin_chat_id:
            name = ticket.user.display_name if ticket.user else str(user.id)
            text = (
                f"🆕 Новая заявка №{ticket.id} от {escape(name)}\n\n"
                f"{escape(describe_message(message)[:500])}"
            )
            if settings.base_url:
                link = f"{settings.base_url}/tickets/{ticket.id}"
                text += f'\n\n<a href="{escape(link)}">Открыть в панели</a>'
            try:
                await bot.send_message(settings.admin_chat_id, text, parse_mode="HTML")
            except Exception:  # уведомление не должно ломать приём заявки
                logger.exception("Не удалось отправить уведомление в ADMIN_CHAT_ID")

    return router
