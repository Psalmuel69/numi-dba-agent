"""When a maintenance schedule a DBA asked for in chat runs.

Pure date arithmetic, shared by the Gateway (which decides whether a call
may run under a schedule right now) and the Agent (which starts the runs).
A schedule is one run at a date and time ("once"), or a run at a time of
day on every day ("daily") or on chosen weekdays ("weekly"), in an IANA
timezone, from an optional start date to an optional end date (both
inclusive, in that timezone). Each run may go on for `run_minutes` after
its start."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
KINDS = ("once", "daily", "weekly")
# How far ahead `next_occurrence` looks (a weekly schedule always has one
# within 7 days; this only bounds a schedule that has ended).
_SEARCH_DAYS = 400


@dataclass(frozen=True)
class Cadence:
    kind: str
    time: str
    timezone: str = "UTC"
    date: str | None = None
    days: tuple[str, ...] = ()
    starts_on: str | None = None
    ends_on: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Cadence:
        days = tuple(str(d).lower()[:3] for d in (data.get("days") or ()))
        return cls(
            kind=str(data.get("kind") or "").lower(),
            time=str(data.get("time") or ""),
            timezone=str(data.get("timezone") or "UTC"),
            date=data.get("date") or None,
            days=tuple(d for d in DAYS if d in days),
            starts_on=data.get("starts_on") or None,
            ends_on=data.get("ends_on") or None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "time": self.time,
            "timezone": self.timezone,
            "date": self.date,
            "days": list(self.days),
            "starts_on": self.starts_on,
            "ends_on": self.ends_on,
        }

    @property
    def tz(self) -> dt.tzinfo:
        return ZoneInfo(self.timezone)


def problems(cadence: Cadence) -> list[str]:
    """What is wrong with a cadence, in words a DBA can act on (empty: fine)."""
    found: list[str] = []
    if cadence.kind not in KINDS:
        found.append("say whether it runs once, every day, or on certain days of the week")
    if not _TIME.match(cadence.time or ""):
        found.append("give the time of day it should run (for example 02:00)")
    try:
        ZoneInfo(cadence.timezone)
    except Exception:  # noqa: BLE001 — any unknown or malformed zone name
        found.append(f"'{cadence.timezone}' isn't a timezone I know (use a name like Europe/London)")
    if cadence.kind == "once" and _date(cadence.date) is None:
        found.append("give the date of the run")
    if cadence.kind == "weekly" and not cadence.days:
        found.append("say which days of the week it runs")
    for label, value in (("start date", cadence.starts_on), ("end date", cadence.ends_on)):
        if value and _date(value) is None:
            found.append(f"the {label} '{value}' isn't a date (use YYYY-MM-DD)")
    start, end = _date(cadence.starts_on), _date(cadence.ends_on)
    if start and end and end < start:
        found.append("the end date is before the start date")
    return found


def occurrences(cadence: Cadence, *, after: dt.datetime, until: dt.datetime) -> list[dt.datetime]:
    """Run starts (UTC) with after < start <= until, oldest first."""
    if problems(cadence):
        return []
    tz = cadence.tz
    hour, minute = (int(x) for x in cadence.time.split(":"))
    first, last = after.astimezone(tz).date(), until.astimezone(tz).date()
    out: list[dt.datetime] = []
    day = first - dt.timedelta(days=1)
    while day <= last + dt.timedelta(days=1):
        if _runs_on(cadence, day):
            start = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz).astimezone(dt.UTC)
            if after < start <= until:
                out.append(start)
        day += dt.timedelta(days=1)
    return out


def next_occurrence(cadence: Cadence, now: dt.datetime) -> dt.datetime | None:
    """The first run start after `now`, or None when there are no more."""
    found = occurrences(cadence, after=now, until=now + dt.timedelta(days=_SEARCH_DAYS))
    return found[0] if found else None


def previous_occurrence(cadence: Cadence, now: dt.datetime) -> dt.datetime | None:
    """The latest run start at or before `now` (within the last 400 days)."""
    found = occurrences(cadence, after=now - dt.timedelta(days=_SEARCH_DAYS), until=now)
    return found[-1] if found else None


def current_occurrence(cadence: Cadence, now: dt.datetime, run_minutes: int) -> dt.datetime | None:
    """The start of the run that is open right now (start <= now < start +
    run_minutes), or None between runs."""
    start = previous_occurrence(cadence, now)
    if start is not None and now < start + dt.timedelta(minutes=run_minutes):
        return start
    return None


def finished(cadence: Cadence, now: dt.datetime, run_minutes: int) -> bool:
    """True once no run can start any more and the last one has closed."""
    if next_occurrence(cadence, now) is not None:
        return False
    return current_occurrence(cadence, now, run_minutes) is None


def first_occurrences(cadence: Cadence, now: dt.datetime, count: int) -> list[dt.datetime]:
    """Up to `count` run starts after `now`, for checks like the window."""
    return occurrences(cadence, after=now, until=now + dt.timedelta(days=_SEARCH_DAYS))[:count]


def describe(cadence: Cadence) -> str:
    """'Every night at 02:00 Africa/Lagos, until Sun 8 Nov 2026', ..."""
    zone = cadence.timezone
    if cadence.kind == "once":
        day = _date(cadence.date)
        when = _day_label(day) if day else cadence.date
        return f"Once, on {when} at {cadence.time} {zone}"
    if cadence.kind == "daily":
        text = f"Every day at {cadence.time} {zone}"
    else:
        names = [_DAY_NAMES[DAYS.index(d)] for d in cadence.days]
        if names == list(_DAY_NAMES[:5]):
            days = "weekday (Monday to Friday)"
        elif names == ["Saturday", "Sunday"]:
            days = "Saturday and Sunday"
        else:
            days = ", ".join(names[:-1]) + (f" and {names[-1]}" if len(names) > 1 else names[0])
        text = f"Every {days} at {cadence.time} {zone}"
    start, end = _date(cadence.starts_on), _date(cadence.ends_on)
    if start:
        text += f", from {_day_label(start)}"
    if end:
        text += f", until {_day_label(end)}"
    return text


def _runs_on(cadence: Cadence, day: dt.date) -> bool:
    start, end = _date(cadence.starts_on), _date(cadence.ends_on)
    if (start and day < start) or (end and day > end):
        return False
    if cadence.kind == "once":
        return day == _date(cadence.date)
    if cadence.kind == "weekly":
        return DAYS[day.weekday()] in cadence.days
    return True


def _date(value: str | None) -> dt.date | None:
    if not value:
        return None
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        return None


def _day_label(day: dt.date) -> str:
    return f"{_DAY_NAMES[day.weekday()][:3]} {day.day} {day.strftime('%b %Y')}"
