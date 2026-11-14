from datetime import datetime

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, Update, User

from app.bot.handlers import create_router
from app.config import Settings
from app.db import Database


class RecordingSession(BaseSession):
    """Сессия-заглушка: вместо HTTP-запросов к Telegram запоминает вызовы."""

    def __init__(self):
        super().__init__()
        self.calls = []

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            return Message(
                message_id=1000 + len(self.calls),
                date=datetime.now(),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
            )
        return True

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):  # pragma: no cover
        yield b""


@pytest.fixture
async def env():
    db = Database(":memory:")
    await db.connect()
    settings = Settings(
        bot_token="1:test", admin_password="x", secret_key="k", admin_chat_id=-100500
    )
    session = RecordingSession()
    bot = Bot("123:ABC", session=session)
    dp = Dispatcher()
    dp.include_router(create_router(db, settings))
    yield db, bot, dp, session
    await db.close()


def update(update_id, text, user_id=7):
    user = User(id=user_id, is_bot=False, first_name="Пётр", username="petr")
    return Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=datetime.now(),
            chat=Chat(id=user_id, type="private"),
            from_user=user,
            text=text,
        ),
    )


async def test_client_message_creates_ticket_and_notifies_admin(env):
    db, bot, dp, session = env

    await dp.feed_update(bot, update(1, "Хочу оформить заказ"))
    await dp.feed_update(bot, update(2, "Доставка в Москву"))

    [ticket] = await db.list_tickets("open")
    assert ticket.user.display_name == "Пётр (@petr)"
    assert [m.text for m in await db.list_messages(ticket.id)] == [
        "Хочу оформить заказ",
        "Доставка в Москву",
    ]

    sent = [(c.chat_id, c.text) for c in session.calls if isinstance(c, SendMessage)]
    # клиенту — подтверждение (только на первое сообщение), админу — уведомление
    assert len(sent) == 2
    assert sent[0][0] == 7 and f"№{ticket.id}" in sent[0][1]
    assert sent[1][0] == -100500 and "Хочу оформить заказ" in sent[1][1]


async def test_start_does_not_create_ticket(env):
    db, bot, dp, session = env
    await dp.feed_update(bot, update(1, "/start"))
    assert await db.list_tickets() == []
    assert "Здравствуйте" in session.calls[0].text
