"""Хранилище заявок (SQLAlchemy Core): SQLite локально, PostgreSQL в продакшене.

Модель данных:
- users     — клиенты, написавшие боту (id = Telegram user id);
- tickets   — заявки; у клиента одновременно не более одной открытой заявки;
- messages  — переписка внутри заявки: 'in' — от клиента, 'out' — ответ оператора;
- operators — учётные записи панели (главный администратор задаётся в настройках, не здесь);
- app_settings — настройки, которые меняются из панели (ключ → значение).
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    case,
    event,
    func,
    inspect,
    select,
    true,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

metadata = MetaData()

users = Table(
    "users",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("chat_id", BigInteger, nullable=False),
    Column("username", Text),
    Column("first_name", Text),
    Column("last_name", Text),
    Column("created_at", String(32), nullable=False),
)

tickets = Table(
    "tickets",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("user_id", BigInteger, ForeignKey("users.id"), nullable=False),
    Column("status", String(16), nullable=False, server_default="open"),
    Column("unread", Integer, nullable=False, server_default="0"),
    Column("created_at", String(32), nullable=False),
    Column("updated_at", String(32), nullable=False),
    Column("closed_at", String(32)),
    Column("closed_by", Text),
    CheckConstraint("status IN ('open', 'closed')", name="tickets_status_check"),
    Index("idx_tickets_user_status", "user_id", "status"),
)

messages = Table(
    "messages",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("ticket_id", Integer, ForeignKey("tickets.id"), nullable=False),
    Column("direction", String(8), nullable=False),
    Column("text", Text, nullable=False),
    Column("author", Text),
    Column("tg_message_id", BigInteger),
    Column("created_at", String(32), nullable=False),
    CheckConstraint("direction IN ('in', 'out')", name="messages_direction_check"),
    Index("idx_messages_ticket", "ticket_id", "id"),
)


operators = Table(
    "operators",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("login", String(32), nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("role", String(16), nullable=False, server_default="operator"),
    Column("password_hash", Text, nullable=False),
    Column("is_active", Boolean, nullable=False, server_default=true()),
    Column("created_at", String(32), nullable=False),
    Column("created_by", Text),
    Column("last_login_at", String(32)),
    CheckConstraint("role IN ('admin', 'operator')", name="operators_role_check"),
)


app_settings = Table(
    "app_settings",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=False),
    Column("updated_at", String(32), nullable=False),
)


class OperatorExists(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sqlite_foreign_keys(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys = ON")
    cur.close()


def normalize_database_url(url: str) -> str:
    """Приводит адрес БД к async-драйверу SQLAlchemy.

    - ``postgres://…`` / ``postgresql://…`` (так их выдают Neon/Vercel) → psycopg 3;
    - путь к файлу или ``:memory:`` → SQLite через aiosqlite.
    """
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://"):]
    if "://" not in url:
        return f"sqlite+aiosqlite:///{url}"
    return url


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
    closed_at: str | None = None
    closed_by: str | None = None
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


@dataclass
class Operator:
    id: int
    login: str
    name: str
    role: str
    password_hash: str
    is_active: bool
    created_at: str
    created_by: str | None
    last_login_at: str | None


class Database:
    def __init__(self, url: str) -> None:
        self.url = normalize_database_url(url)
        parsed = make_url(self.url)
        self.dialect = parsed.get_backend_name()

        kwargs: dict = {}
        if self.dialect == "sqlite":
            db_path = parsed.database
            if db_path and db_path != ":memory:":
                os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
            else:
                # одна общая in-memory база на всё приложение (нужно для тестов)
                from sqlalchemy.pool import StaticPool

                kwargs["poolclass"] = StaticPool
        else:
            # Serverless (Vercel): не держим пул между вызовами функции,
            # пулингом занимается сама БД (например, pooled-адрес Neon).
            kwargs["poolclass"] = NullPool

        self.engine: AsyncEngine = create_async_engine(self.url, **kwargs)
        if self.dialect == "sqlite":
            event.listen(self.engine.sync_engine, "connect", _sqlite_foreign_keys)
        self._ready = False
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        """Создаёт таблицы, если их нет. Вызывается автоматически при первом запросе."""
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            async with self.engine.begin() as conn:
                await conn.run_sync(metadata.create_all)
                await self._migrate(conn)
            self._ready = True

    @staticmethod
    async def _migrate(conn: AsyncConnection) -> None:
        """Добавляет колонки, появившиеся после первого релиза (create_all их не добавит)."""
        existing = await conn.run_sync(
            lambda sync_conn: {c["name"] for c in inspect(sync_conn).get_columns("tickets")}
        )
        added = False
        for name, ddl in (("closed_at", "VARCHAR(32)"), ("closed_by", "TEXT")):
            if name not in existing:
                await conn.exec_driver_sql(f"ALTER TABLE tickets ADD COLUMN {name} {ddl}")
                added = True
        if added:
            # для заявок, закрытых до появления колонки, лучшая оценка — время последнего изменения
            await conn.execute(
                update(tickets)
                .where(tickets.c.status == "closed", tickets.c.closed_at.is_(None))
                .values(closed_at=tickets.c.updated_at)
            )

    async def close(self) -> None:
        await self.engine.dispose()

    async def _begin(self):
        await self.connect()
        return self.engine.begin()

    def _insert(self, table: Table):
        return (pg_insert if self.dialect == "postgresql" else sqlite_insert)(table)

    # --- users -------------------------------------------------------------

    async def upsert_user(
        self,
        user_id: int,
        chat_id: int,
        username: str | None,
        first_name: str | None,
        last_name: str | None,
    ) -> None:
        stmt = self._insert(users).values(
            id=user_id,
            chat_id=chat_id,
            username=username,
            first_name=first_name,
            last_name=last_name,
            created_at=_now(),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[users.c.id],
            set_={
                "chat_id": stmt.excluded.chat_id,
                "username": stmt.excluded.username,
                "first_name": stmt.excluded.first_name,
                "last_name": stmt.excluded.last_name,
            },
        )
        async with await self._begin() as conn:
            await conn.execute(stmt)

    async def get_user(self, user_id: int) -> User | None:
        async with await self._begin() as conn:
            row = (await conn.execute(select(users).where(users.c.id == user_id))).mappings().first()
        return User(**row) if row else None

    # --- tickets -----------------------------------------------------------

    @staticmethod
    async def _open_ticket_id(conn: AsyncConnection, user_id: int) -> int | None:
        return (
            await conn.execute(
                select(tickets.c.id)
                .where(tickets.c.user_id == user_id, tickets.c.status == "open")
                .order_by(tickets.c.id.desc())
                .limit(1)
            )
        ).scalar()

    async def get_open_ticket(self, user_id: int) -> Ticket | None:
        async with await self._begin() as conn:
            ticket_id = await self._open_ticket_id(conn, user_id)
        return await self.get_ticket(ticket_id) if ticket_id else None

    async def add_incoming_message(
        self, user_id: int, text: str, tg_message_id: int | None
    ) -> tuple[Ticket, bool]:
        """Сохраняет сообщение клиента в открытую заявку (или создаёт новую).

        Возвращает (заявка, создана_ли_новая).
        """
        now = _now()
        async with await self._begin() as conn:
            ticket_id = await self._open_ticket_id(conn, user_id)
            created = ticket_id is None
            if created:
                ticket_id = (
                    await conn.execute(
                        tickets.insert()
                        .values(user_id=user_id, status="open", unread=0, created_at=now, updated_at=now)
                        .returning(tickets.c.id)
                    )
                ).scalar_one()
            await conn.execute(
                messages.insert().values(
                    ticket_id=ticket_id,
                    direction="in",
                    text=text,
                    tg_message_id=tg_message_id,
                    created_at=now,
                )
            )
            await conn.execute(
                update(tickets)
                .where(tickets.c.id == ticket_id)
                .values(unread=tickets.c.unread + 1, updated_at=now)
            )
        result = await self.get_ticket(ticket_id)
        assert result is not None
        return result, created

    async def add_outgoing_message(
        self, ticket_id: int, text: str, author: str, tg_message_id: int | None
    ) -> Message:
        now = _now()
        values = dict(
            ticket_id=ticket_id,
            direction="out",
            text=text,
            author=author,
            tg_message_id=tg_message_id,
            created_at=now,
        )
        async with await self._begin() as conn:
            msg_id = (
                await conn.execute(messages.insert().values(**values).returning(messages.c.id))
            ).scalar_one()
            await conn.execute(update(tickets).where(tickets.c.id == ticket_id).values(updated_at=now))
        return Message(id=msg_id, **values)

    async def get_ticket(self, ticket_id: int) -> Ticket | None:
        async with await self._begin() as conn:
            row = (
                await conn.execute(select(tickets).where(tickets.c.id == ticket_id))
            ).mappings().first()
        if not row:
            return None
        ticket = Ticket(**row)
        ticket.user = await self.get_user(ticket.user_id)
        return ticket

    async def list_tickets(self, status: str | None = None) -> list[Ticket]:
        last_message = (
            select(messages.c.text)
            .where(messages.c.ticket_id == tickets.c.id)
            .order_by(messages.c.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        query = select(
            tickets,
            users.c.chat_id.label("u_chat_id"),
            users.c.username.label("u_username"),
            users.c.first_name.label("u_first_name"),
            users.c.last_name.label("u_last_name"),
            users.c.created_at.label("u_created_at"),
            last_message.label("last_message"),
        ).join(users, users.c.id == tickets.c.user_id)
        if status:
            query = query.where(tickets.c.status == status)
        query = query.order_by((tickets.c.unread > 0).desc(), tickets.c.updated_at.desc())

        async with await self._begin() as conn:
            rows = (await conn.execute(query)).mappings().all()

        result = []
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
            result.append(Ticket(**r, user=user))
        return result

    async def count_open(self) -> tuple[int, int]:
        """(число открытых заявок, суммарно непрочитанных сообщений в них)."""
        async with await self._begin() as conn:
            row = (
                await conn.execute(
                    select(func.count(), func.coalesce(func.sum(tickets.c.unread), 0)).where(
                        tickets.c.status == "open"
                    )
                )
            ).one()
        return int(row[0]), int(row[1])

    async def set_status(self, ticket_id: int, status: str, operator: str | None = None) -> None:
        if status not in ("open", "closed"):
            raise ValueError(f"Unknown status: {status}")
        now = _now()
        values: dict = {"status": status, "updated_at": now}
        if status == "closed":
            values.update(closed_at=now, closed_by=operator)
        else:
            values.update(closed_at=None, closed_by=None)
        async with await self._begin() as conn:
            await conn.execute(update(tickets).where(tickets.c.id == ticket_id).values(**values))

    async def mark_read(self, ticket_id: int) -> None:
        async with await self._begin() as conn:
            await conn.execute(update(tickets).where(tickets.c.id == ticket_id).values(unread=0))

    # --- messages ----------------------------------------------------------

    async def list_messages(self, ticket_id: int, after_id: int = 0) -> list[Message]:
        async with await self._begin() as conn:
            rows = (
                await conn.execute(
                    select(messages)
                    .where(messages.c.ticket_id == ticket_id, messages.c.id > after_id)
                    .order_by(messages.c.id)
                )
            ).mappings().all()
        return [Message(**r) for r in rows]

    # --- statistics --------------------------------------------------------

    async def stats_rows(self, since: str) -> dict:
        """Сырые данные для статистики за период, начиная с ``since`` (ISO, UTC).

        Возвращает:
        - tickets: заявки, созданные или закрытые в периоде, с временем первого ответа;
        - replies: число ответов операторов в периоде по авторам;
        - open_now / waiting_now: открытых заявок сейчас и сколько из них ждут ответа.
        """
        first_response = (
            select(func.min(messages.c.created_at))
            .where(messages.c.ticket_id == tickets.c.id, messages.c.direction == "out")
            .scalar_subquery()
        )
        last_direction = (
            select(messages.c.direction)
            .where(messages.c.ticket_id == tickets.c.id)
            .order_by(messages.c.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        async with await self._begin() as conn:
            ticket_rows = (
                await conn.execute(
                    select(
                        tickets.c.id,
                        tickets.c.created_at,
                        tickets.c.closed_at,
                        tickets.c.closed_by,
                        tickets.c.status,
                        first_response.label("first_response_at"),
                    ).where((tickets.c.created_at >= since) | (tickets.c.closed_at >= since))
                )
            ).mappings().all()
            reply_rows = (
                await conn.execute(
                    select(messages.c.author, func.count())
                    .where(messages.c.direction == "out", messages.c.created_at >= since)
                    .group_by(messages.c.author)
                )
            ).all()
            open_row = (
                await conn.execute(
                    select(
                        func.count(),
                        func.coalesce(func.sum(case((last_direction == "in", 1), else_=0)), 0),
                    ).where(tickets.c.status == "open")
                )
            ).one()
        return {
            "tickets": [dict(r) for r in ticket_rows],
            "replies": {author or "—": int(n) for author, n in reply_rows},
            "open_now": int(open_row[0]),
            "waiting_now": int(open_row[1]),
        }

    # --- operators ---------------------------------------------------------

    async def create_operator(
        self, login: str, name: str, role: str, password_hash: str, created_by: str | None
    ) -> Operator:
        values = dict(
            login=login,
            name=name,
            role=role,
            password_hash=password_hash,
            is_active=True,
            created_at=_now(),
            created_by=created_by,
        )
        try:
            async with await self._begin() as conn:
                op_id = (
                    await conn.execute(operators.insert().values(**values).returning(operators.c.id))
                ).scalar_one()
        except IntegrityError as e:
            raise OperatorExists(login) from e
        return Operator(id=op_id, last_login_at=None, **values)

    async def _get_operator(self, where) -> Operator | None:
        async with await self._begin() as conn:
            row = (await conn.execute(select(operators).where(where))).mappings().first()
        return Operator(**row) if row else None

    async def get_operator(self, operator_id: int) -> Operator | None:
        return await self._get_operator(operators.c.id == operator_id)

    async def get_operator_by_login(self, login: str) -> Operator | None:
        return await self._get_operator(operators.c.login == login)

    async def list_operators(self) -> list[Operator]:
        async with await self._begin() as conn:
            rows = (
                await conn.execute(
                    select(operators).order_by(
                        operators.c.is_active.desc(), operators.c.role, operators.c.name
                    )
                )
            ).mappings().all()
        return [Operator(**r) for r in rows]

    async def update_operator(self, operator_id: int, **values) -> None:
        allowed = {"name", "role", "password_hash", "is_active", "last_login_at"}
        if not values or set(values) - allowed:
            raise ValueError(f"Нельзя изменить поля: {set(values) - allowed}")
        async with await self._begin() as conn:
            await conn.execute(update(operators).where(operators.c.id == operator_id).values(**values))

    async def touch_operator_login(self, operator_id: int) -> None:
        await self.update_operator(operator_id, last_login_at=_now())

    async def operator_names(self) -> dict[str, str]:
        """login → имя, чтобы показывать в переписке и статистике имена, а не логины."""
        async with await self._begin() as conn:
            rows = (await conn.execute(select(operators.c.login, operators.c.name))).all()
        return {login: name for login, name in rows}

    # --- app settings ------------------------------------------------------

    async def get_setting(self, key: str) -> str | None:
        async with await self._begin() as conn:
            return (
                await conn.execute(select(app_settings.c.value).where(app_settings.c.key == key))
            ).scalar()

    async def set_setting(self, key: str, value: str) -> None:
        stmt = self._insert(app_settings).values(key=key, value=value, updated_at=_now())
        stmt = stmt.on_conflict_do_update(
            index_elements=[app_settings.c.key],
            set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at},
        )
        async with await self._begin() as conn:
            await conn.execute(stmt)
