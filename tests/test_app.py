from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from tests.conftest import login, make_ticket


# --- db ---------------------------------------------------------------------


async def test_messages_go_to_single_open_ticket(db):
    await db.upsert_user(1, 1, None, "A", None)
    t1, created1 = await db.add_incoming_message(1, "первое", 1)
    t2, created2 = await db.add_incoming_message(1, "второе", 2)
    assert created1 and not created2
    assert t1.id == t2.id
    assert t2.unread == 2

    await db.set_status(t1.id, "closed")
    t3, created3 = await db.add_incoming_message(1, "новый вопрос", 3)
    assert created3 and t3.id != t1.id


async def test_list_tickets_includes_user_and_last_message(db):
    ticket = await make_ticket(db)
    await db.add_outgoing_message(ticket.id, "Ответ", author="admin", tg_message_id=5)
    [listed] = await db.list_tickets("open")
    assert listed.user.display_name == "Иван (@client)"
    assert listed.last_message == "Ответ"


# --- web --------------------------------------------------------------------


async def test_pages_require_login(client):
    r = await client.get("/tickets")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = await client.get("/api/tickets/unread")
    assert r.status_code == 401


async def test_wrong_password_rejected(client):
    r = await client.post("/login", data={"username": "admin", "password": "nope"})
    assert r.headers["location"] == "/login"
    r = await client.get("/tickets")
    assert r.headers["location"] == "/login"


async def test_reply_sends_message_from_bot(client, db, bot):
    ticket = await make_ticket(db)
    await login(client)

    r = await client.get("/tickets")
    assert "Нужна помощь" in r.text

    r = await client.get(f"/tickets/{ticket.id}")
    assert r.status_code == 200
    assert (await db.get_ticket(ticket.id)).unread == 0

    r = await client.post(f"/tickets/{ticket.id}/reply", data={"text": "  Здравствуйте!  "})
    assert r.status_code == 303
    assert bot.sent == [(42, "Здравствуйте!")]

    messages = await db.list_messages(ticket.id)
    assert [(m.direction, m.text, m.author) for m in messages] == [
        ("in", "Нужна помощь", None),
        ("out", "Здравствуйте!", "admin"),
    ]

    r = await client.get(f"/api/tickets/{ticket.id}/messages", params={"after": messages[0].id})
    assert [m["text"] for m in r.json()["messages"]] == ["Здравствуйте!"]


async def test_reply_when_user_blocked_bot(client, db, bot):
    ticket = await make_ticket(db)
    await login(client)
    bot.fail_with = TelegramForbiddenError(
        method=SendMessage(chat_id=42, text="x"), message="Forbidden: bot was blocked by the user"
    )
    await client.post(f"/tickets/{ticket.id}/reply", data={"text": "привет"})
    assert len(await db.list_messages(ticket.id)) == 1  # ответ не сохранён

    r = await client.get(f"/tickets/{ticket.id}")
    assert "заблокировал бота" in r.text


async def test_close_and_reopen(client, db, bot):
    ticket = await make_ticket(db)
    await login(client)

    await client.post(f"/tickets/{ticket.id}/close", data={"notify": "1"})
    assert (await db.get_ticket(ticket.id)).status == "closed"
    assert "закрыта" in bot.sent[-1][1]

    await client.post(f"/tickets/{ticket.id}/reopen")
    assert (await db.get_ticket(ticket.id)).status == "open"


async def test_unknown_ticket_404(client):
    await login(client)
    r = await client.get("/tickets/999")
    assert r.status_code == 404


async def test_webhook_requires_secret(client, settings, dp):
    payload = {"update_id": 1}
    r = await client.post("/telegram/webhook", json=payload)
    assert r.status_code == 403
    r = await client.post(
        "/telegram/webhook",
        json=payload,
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
    )
    assert r.status_code == 403
    assert dp.updates == []

    r = await client.post(
        "/telegram/webhook",
        json=payload,
        headers={"X-Telegram-Bot-Api-Secret-Token": settings.telegram_secret},
    )
    assert r.status_code == 200
    assert [u.update_id for u in dp.updates] == [1]


async def test_set_webhook_from_settings_page(client, bot, settings, monkeypatch):
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "my-bot.vercel.app")
    await login(client)
    r = await client.get("/settings")
    assert "https://my-bot.vercel.app/telegram/webhook" in r.text

    await client.post("/settings/webhook")
    assert bot.webhook["url"] == "https://my-bot.vercel.app/telegram/webhook"
    assert bot.webhook["secret_token"] == settings.telegram_secret


def test_database_url_normalization():
    from app.db import normalize_database_url as n

    assert n("postgres://u:p@h/db?sslmode=require") == "postgresql+psycopg://u:p@h/db?sslmode=require"
    assert n("postgresql://u@h/db") == "postgresql+psycopg://u@h/db"
    assert n("data/bot.db") == "sqlite+aiosqlite:///data/bot.db"


async def test_stats_page(client, db):
    ticket = await make_ticket(db)
    await login(client)
    await client.post(f"/tickets/{ticket.id}/reply", data={"text": "Готово"})
    await client.post(f"/tickets/{ticket.id}/close")
    assert (await db.get_ticket(ticket.id)).closed_by == "admin"

    rows = await db.stats_rows("2000-01-01T00:00:00+00:00")
    assert rows["replies"] == {"admin": 1}
    assert rows["tickets"][0]["first_response_at"] is not None

    r = await client.get("/stats?days=7")
    assert r.status_code == 200
    assert "Разобрано" in r.text and "renderBarChart" in r.text
    r = await client.get("/stats?days=999")  # неизвестный период → 30 дней
    assert r.status_code == 200
