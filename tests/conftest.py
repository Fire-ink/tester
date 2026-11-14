"""Общие фикстуры тестов."""

import os
from types import SimpleNamespace

import httpx
import pytest

from app import auth
from app.config import Settings
from app.db import Database, metadata
from app.web.app import create_app


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch):
    # 600 000 итераций PBKDF2 в каждом тесте — слишком медленно
    monkeypatch.setattr(auth, "PBKDF2_ITERATIONS", 1_000)


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.fail_with: Exception | None = None
        self.webhook: dict | None = None

    async def get_webhook_info(self):
        return SimpleNamespace(
            url=(self.webhook or {}).get("url", ""),
            pending_update_count=0,
            last_error_message=None,
            last_error_date=None,
        )

    async def set_webhook(self, url, **kwargs):
        self.webhook = {"url": url, **kwargs}
        return True

    async def send_message(self, chat_id: int, text: str, **kwargs):
        if self.fail_with:
            raise self.fail_with
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))


class RecordingDispatcher:
    def __init__(self):
        self.updates = []

    async def feed_update(self, bot, update):
        self.updates.append(update)


@pytest.fixture
def settings() -> Settings:
    return Settings(
        bot_token="1:test", admin_username="admin", admin_password="secret", secret_key="k"
    )


@pytest.fixture
async def db():
    # TEST_DATABASE_URL=postgresql://… — прогнать тесты на Postgres
    url = os.environ.get("TEST_DATABASE_URL", ":memory:")
    database = Database(url)
    if database.dialect == "postgresql":
        async with database.engine.begin() as conn:
            await conn.run_sync(metadata.drop_all)
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def bot() -> FakeBot:
    return FakeBot()


@pytest.fixture
def dp() -> RecordingDispatcher:
    return RecordingDispatcher()


@pytest.fixture
def app(db, bot, settings, dp):
    return create_app(db, bot, settings, dp=dp)


def new_client(app) -> httpx.AsyncClient:
    """Отдельный браузер со своими cookie."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def client(app):
    async with new_client(app) as c:
        yield c


async def login(client, username="admin", password="secret"):
    r = await client.post("/login", data={"username": username, "password": password})
    assert r.status_code == 303 and r.headers["location"] == "/", r.headers.get("location")


async def make_ticket(db, user_id=42, text="Нужна помощь"):
    await db.upsert_user(user_id, user_id, "client", "Иван", None)
    ticket, _ = await db.add_incoming_message(user_id, text, tg_message_id=1)
    return ticket
