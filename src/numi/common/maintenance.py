"""Maintenance windows: shared by the Gateway's policy engine (an
availability-impacting change outside the window is never auto-approved)
and the Agent's maintenance runner (planned maintenance only ever runs
inside it). Computed purely from configuration and the clock — the LLM
never declares a window open."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

# Never maintained by Numi: the engines' own and the cloud providers'.
SYSTEM_DATABASES = frozenset(
    {
        "master",
        "model",
        "msdb",
        "tempdb",
        "template0",
        "template1",
        "_aiven",
        "rdsadmin",
        "azure_maintenance",
        "azure_sys",
        "cloudsqladmin",
    }
)


def is_within_maintenance_window(
    window: dict | None, now_utc: dt.datetime | None = None
) -> bool:
    """True inside the window, and when no window is configured (then
    nothing is restricted by one). Handles windows that wrap midnight."""
    window = window or {}
    if not window.get("start") or not window.get("end"):
        return True
    now_utc = now_utc or dt.datetime.now(dt.UTC)
    tz: dt.tzinfo
    try:
        tz = ZoneInfo(window.get("timezone", "UTC"))
    except Exception:  # noqa: BLE001 — an unknown zone falls back to UTC
        tz = dt.UTC
    local_now = now_utc.astimezone(tz)
    start_h, start_m = (int(x) for x in window["start"].split(":"))
    end_h, end_m = (int(x) for x in window["end"].split(":"))
    start = local_now.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
    end = local_now.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
    if start <= end:
        return start <= local_now <= end
    return local_now >= start or local_now <= end


def describe_window(window: dict | None) -> str:
    window = window or {}
    if not window.get("start") or not window.get("end"):
        return "any time (no maintenance window configured)"
    return f"{window['start']}–{window['end']} {window.get('timezone', 'UTC')}"
