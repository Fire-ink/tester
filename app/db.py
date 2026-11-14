"""Хранилище заявок на SQLite.

Модель данных:
- users     — клиенты, написавшие боту (id = Telegram user id);
- tickets   — заявки; у клиента одновременно не более одной открытой заявки;
- messages  — переписка внутри заявки: 'in' — от клиента, 'out' — ответ оператора.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    chat_id     INTEGER NOT NULL,
    username    TEXT,
    first_name  TEXT,
    last_name   TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    unread      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tickets_user_status ON tickets(user_id, status);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id       INTEGER NOT NULL REFERENCES tickets(id),
    direction       TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    text            TEXT NOT NULL,
    author          TEXT,
    tg_message_id   INTEGER,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_ticket ON messages(ticket_id, id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class User:
    id: int
    chat_id: int
    username: str | None
    first_name: str | None
    last_name: str | None
    created_at: str

    @property
    def display_name(self) -> str:
        name = " ".join(p for p in (self.first_name, self.last_name) if p)
        if self.username:
            name = f"{name} (@{self.username})" if name else f"@{self.username}"
        return name or f"id {self.id}"


@dataclass
class Ticket:
    id: int
    user_id: int
    status: str
    unread: int
    created_at: str
    updated_at: str
    user: User | None = None
    last_message: str | None = None


@dataclass
class Message:
    id: int
    ticket_id: int
    direction: str
    text: str
    author: str | None
    tg_message_id: int | None
    created_at: str


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    # --- users -------------------------------------------------------------

    async def upsert_user(
        self,
        user_id: int,
        chat_id: int,
        username: str | None,
        first_name: str | None,
        last_name: str | None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO users (id, chat_id, username, first_name, last_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                chat_id = excluded.chat_id,
                username = excluded.username,
                first_name = excluded.first_name,
                last_name = excluded.last_name
            """,
            (user_id, chat_id, username, first_name, last_name, _now()),
        )
        await self.conn.commit()

    async def get_user(self, user_id: int) -> User | None:
        async with self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
        return User(**dict(row)) if row else None

    # --- tickets -----------------------------------------------------------

    async def get_open_ticket(self, user_id: int) -> Ticket | None:
        async with self.conn.execute(
            "SELECT * FROM tickets WHERE user_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
            (user_id,),
        ) as cur:
            row = await cur.fetchone()
        return Ticket(**dict(row)) if row else None

    async def add_incoming_message(
        self, user_id: int, text: str, tg_message_id: int | None
    ) -> tuple[Ticket, bool]:
        """Сохраняет сообщение клиента в открытую заявку (или создаёт новую).

        Возвращает (заявка, создана_ли_новая).
        """
        now = _now()
        ticket = await self.get_open_ticket(user_id)
        created = ticket is None
        if created:
            cur = await self.conn.execute(
                "INSERT INTO tickets (user_id, status, unread, created_at, updated_at) "
                "VALUES (?, 'open', 0, ?, ?)",
                (user_id, now, now),
            )
            ticket_id = cur.lastrowid
        else:
            ticket_id = ticket.id

        await self.conn.execute(
            "INSERT INTO messages (ticket_id, direction, text, tg_message_id, created_at) "
            "VALUES (?, 'in', ?, ?, ?)",
            (ticket_id, text, tg_message_id, now),
        )
        await self.conn.execute(
            "UPDATE tickets SET unread = unread + 1, updated_at = ? WHERE id = ?",
            (now, ticket_id),
        )
        await self.conn.commit()
        result = await self.get_ticket(ticket_id)
        assert result is not None
        return result, created

    async def add_outgoing_message(
        self, ticket_id: int, text: str, author: str, tg_message_id: int | None
    ) -> Message:
        now = _now()
        cur = await self.conn.execute(
            "INSERT INTO messages (ticket_id, direction, text, author, tg_message_id, created_at) "
            "VALUES (?, 'out', ?, ?, ?, ?)",
            (ticket_id, text, author, tg_message_id, now),
        )
        await self.conn.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (now, ticket_id))
        await self.conn.commit()
        return Message(
            id=cur.lastrowid,
            ticket_id=ticket_id,
            direction="out",
            text=text,
            author=author,
            tg_message_id=tg_message_id,
            created_at=now,
        )

    async def get_ticket(self, ticket_id: int) -> Ticket | None:
        async with self.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        ticket = Ticket(**dict(row))
        ticket.user = await self.get_user(ticket.user_id)
        return ticket

    async def list_tickets(self, status: str | None = None) -> list[Ticket]:
        query = """
            SELECT t.*,
                   u.chat_id AS u_chat_id, u.username AS u_username,
                   u.first_name AS u_first_name, u.last_name AS u_last_name,
                   u.created_at AS u_created_at,
                   (SELECT text FROM messages m WHERE m.ticket_id = t.id
                     ORDER BY m.id DESC LIMIT 1) AS last_message
            FROM tickets t JOIN users u ON u.id = t.user_id
        """
        params: tuple = ()
        if status:
            query += " WHERE t.status = ?"
            params = (status,)
        query += " ORDER BY t.unread > 0 DESC, t.updated_at DESC"

        async with self.conn.execute(query, params) as cur:
            rows = await cur.fetchall()

        tickets = []
        for row in rows:
            r = dict(row)
            user = User(
                id=r["user_id"],
                chat_id=r.pop("u_chat_id"),
                username=r.pop("u_username"),
                first_name=r.pop("u_first_name"),
                last_name=r.pop("u_last_name"),
                created_at=r.pop("u_created_at"),
            )
            tickets.append(Ticket(**r, user=user))
        return tickets

    async def set_status(self, ticket_id: int, status: str) -> None:
        if status not in ("open", "closed"):
            raise ValueError(f"Unknown status: {status}")
        await self.conn.execute(
            "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?",
            (status, _now(), ticket_id),
        )
        await self.conn.commit()

    async def mark_read(self, ticket_id: int) -> None:
        await self.conn.execute("UPDATE tickets SET unread = 0 WHERE id = ?", (ticket_id,))
        await self.conn.commit()

    # --- messages ----------------------------------------------------------

    async def list_messages(self, ticket_id: int, after_id: int = 0) -> list[Message]:
        async with self.conn.execute(
            "SELECT * FROM messages WHERE ticket_id = ? AND id > ? ORDER BY id",
            (ticket_id, after_id),
        ) as cur:
            rows = await cur.fetchall()
        return [Message(**dict(r)) for r in rows]
