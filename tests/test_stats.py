from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from app import stats
from app.db import Database

MSK = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)  # 15:00 МСК


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def row(created, closed=None, by=None, first=None):
    return {
        "id": 0,
        "created_at": iso(created),
        "closed_at": iso(closed) if closed else None,
        "closed_by": by,
        "status": "closed" if closed else "open",
        "first_response_at": iso(first) if first else None,
    }


def test_compute_counts_and_durations():
    day = timedelta(days=1)
    rows = {
        "tickets": [
            # создана и разобрана в периоде: ответ через 10 мин, закрыта через 2 ч
            row(NOW - day, NOW - day + timedelta(hours=2), "anna", NOW - day + timedelta(minutes=10)),
            # создана до периода, разобрана в периоде — считается в «Разобрано», но не в «Поступило»
            row(NOW - 40 * day, NOW - 2 * day, "ivan", NOW - 39 * day),
            # новая, без ответа
            row(NOW - timedelta(hours=1)),
        ],
        "replies": {"anna": 3, "ivan": 1},
        "open_now": 1,
        "waiting_now": 1,
    }
    s = stats.compute(rows, days=30, tz=MSK, now=NOW)
    assert (s.received, s.closed) == (2, 2)
    assert s.first_response_median == timedelta(minutes=10)
    assert s.answered_share == 0.5
    assert [(o.name, o.closed, o.replies) for o in s.operators] == [("anna", 1, 3), ("ivan", 1, 1)]
    assert len(s.buckets) == 30 and s.bucket_kind == "day"
    assert sum(b.received for b in s.buckets) == 2
    assert sum(b.closed for b in s.buckets) == 2


def test_day_boundaries_use_local_timezone():
    # 22:30 UTC 13 ноября = 01:30 МСК 14 ноября → попадает в «сегодня»
    late = datetime(2026, 11, 13, 22, 30, tzinfo=timezone.utc)
    s = stats.compute(
        {"tickets": [row(late)], "replies": {}, "open_now": 1, "waiting_now": 1}, 7, MSK, NOW
    )
    assert s.buckets[-1].label == "14 ноя" and s.buckets[-1].received == 1


def test_long_periods_grouped_by_week():
    s = stats.compute({"tickets": [], "replies": {}, "open_now": 0, "waiting_now": 0}, 90, MSK, NOW)
    assert s.bucket_kind == "week"
    assert all(b.start.weekday() == 0 for b in s.buckets)


def test_format_duration():
    f = stats.format_duration
    assert f(None) == "—"
    assert f(timedelta(seconds=20)) == "< 1 мин"
    assert f(timedelta(minutes=45)) == "45 мин"
    assert f(timedelta(hours=3, minutes=5)) == "3 ч 5 мин"
    assert f(timedelta(days=2, hours=4)) == "2 д 4 ч"


async def test_migration_adds_closed_columns(tmp_path):
    """База из первой версии (без closed_at/closed_by) мигрирует при запуске."""
    path = tmp_path / "old.db"
    engine = sa.create_engine(f"sqlite:///{path}")
    with engine.begin() as c:
        c.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, "
                          "username TEXT, first_name TEXT, last_name TEXT, created_at TEXT NOT NULL)")
        c.exec_driver_sql("CREATE TABLE tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
                          "status TEXT NOT NULL DEFAULT 'open', unread INTEGER NOT NULL DEFAULT 0, "
                          "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        c.exec_driver_sql("INSERT INTO users VALUES (1, 1, NULL, 'A', NULL, '2026-11-01T00:00:00+00:00')")
        c.exec_driver_sql("INSERT INTO tickets (user_id, status, unread, created_at, updated_at) VALUES "
                          "(1, 'closed', 0, '2026-11-01T00:00:00+00:00', '2026-11-02T00:00:00+00:00')")
    engine.dispose()

    db = Database(str(path))
    ticket = await db.get_ticket(1)
    assert ticket.closed_at == "2026-11-02T00:00:00+00:00"  # заполнено из updated_at
    await db.set_status(1, "open")
    await db.set_status(1, "closed", operator="anna")
    ticket = await db.get_ticket(1)
    assert ticket.closed_by == "anna" and ticket.closed_at
    await db.close()
