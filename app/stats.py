"""Статистика по заявкам за период.

«Разобранная» заявка — закрытая оператором. Считаем по времени закрытия,
поэтому заявка, созданная до периода и закрытая в нём, тоже попадает в «Разобрано».
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

PERIODS = {7: "7 дней", 30: "30 дней", 90: "90 дней"}


@dataclass
class Bucket:
    start: date
    label: str
    received: int = 0
    closed: int = 0


@dataclass
class OperatorRow:
    name: str
    closed: int = 0
    replies: int = 0


@dataclass
class Stats:
    days: int
    bucket_kind: str  # "day" | "week"
    received: int
    closed: int
    open_now: int
    waiting_now: int
    first_response_median: timedelta | None
    first_response_avg: timedelta | None
    resolution_median: timedelta | None
    answered_share: float | None  # доля заявок периода, получивших ответ
    buckets: list[Bucket] = field(default_factory=list)
    operators: list[OperatorRow] = field(default_factory=list)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def period_start(days: int, tz: ZoneInfo, now: datetime | None = None) -> datetime:
    """Начало периода: полночь (по местному времени) `days - 1` дней назад."""
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    first_day = now.date() - timedelta(days=days - 1)
    return datetime.combine(first_day, datetime.min.time(), tzinfo=tz)


MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]


def _label(d: date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}"


def compute(rows: dict, days: int, tz: ZoneInfo, now: datetime | None = None) -> Stats:
    start = period_start(days, tz, now)
    today = (now or datetime.now(timezone.utc)).astimezone(tz).date()

    # Короткие периоды — по дням, длинные — по неделям (с понедельника)
    bucket_kind = "day" if days <= 31 else "week"
    buckets: dict[date, Bucket] = {}
    d = start.date()
    if bucket_kind == "week":
        d -= timedelta(days=d.weekday())
    step = timedelta(days=1 if bucket_kind == "day" else 7)
    while d <= today:
        buckets[d] = Bucket(start=d, label=_label(d))
        d += step

    def bucket_for(dt: datetime) -> Bucket | None:
        local = dt.astimezone(tz).date()
        if bucket_kind == "week":
            local -= timedelta(days=local.weekday())
        return buckets.get(local)

    received = closed = 0
    first_responses: list[timedelta] = []
    resolutions: list[timedelta] = []
    answered = 0
    operators: dict[str, OperatorRow] = {}

    for t in rows["tickets"]:
        created = _parse(t["created_at"])
        closed_at = _parse(t["closed_at"]) if t["status"] == "closed" else None
        first_resp = _parse(t["first_response_at"])

        if created and created >= start:
            received += 1
            if b := bucket_for(created):
                b.received += 1
            if first_resp:
                answered += 1
                first_responses.append(first_resp - created)

        if closed_at and closed_at >= start:
            closed += 1
            if b := bucket_for(closed_at):
                b.closed += 1
            if created:
                resolutions.append(closed_at - created)
            name = t["closed_by"] or "—"
            operators.setdefault(name, OperatorRow(name)).closed += 1

    for name, n in rows["replies"].items():
        operators.setdefault(name, OperatorRow(name)).replies += n

    def avg(xs: list[timedelta]) -> timedelta | None:
        return sum(xs, timedelta()) / len(xs) if xs else None

    return Stats(
        days=days,
        bucket_kind=bucket_kind,
        received=received,
        closed=closed,
        open_now=rows["open_now"],
        waiting_now=rows["waiting_now"],
        first_response_median=median(first_responses) if first_responses else None,
        first_response_avg=avg(first_responses),
        resolution_median=median(resolutions) if resolutions else None,
        answered_share=(answered / received) if received else None,
        buckets=list(buckets.values()),
        operators=sorted(operators.values(), key=lambda o: (-o.closed, -o.replies, o.name)),
    )


def format_duration(td: timedelta | None) -> str:
    if td is None:
        return "—"
    minutes = int(td.total_seconds() // 60)
    if minutes < 1:
        return "< 1 мин"
    if minutes < 60:
        return f"{minutes} мин"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"
    days, hours = divmod(hours, 24)
    return f"{days} д {hours} ч" if hours else f"{days} д"
