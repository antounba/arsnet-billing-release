"""Time helpers. All timestamps are stored as naive local time (APP_TIMEZONE)."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import get_settings


def tz() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def now() -> datetime:
    """Current local time (naive, in APP_TIMEZONE)."""
    return datetime.now(tz()).replace(tzinfo=None, microsecond=0)


def today() -> date:
    return now().date()


def start_of_day(d: date) -> datetime:
    return datetime(d.year, d.month, d.day)


def start_of_month(d: date) -> datetime:
    return datetime(d.year, d.month, 1)


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    import calendar

    day = min(d.day, calendar.monthrange(y, m)[1])
    return date(y, m, day)


def month_starts(n: int, ref: date | None = None) -> list[date]:
    """Return the first day of the last n months (oldest first), including the current one."""
    ref = ref or today()
    first = date(ref.year, ref.month, 1)
    return [add_months(first, -i) for i in range(n - 1, -1, -1)]


__all__ = ["now", "today", "start_of_day", "start_of_month", "add_months", "month_starts", "timedelta"]
