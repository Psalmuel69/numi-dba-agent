"""The weekly operational review (Stage 5 / M5.4).

Posted to the incident channel once a week (WEEKLY_REVIEW_DAY /
WEEKLY_REVIEW_HOUR_UTC, default Monday 07:00 UTC) and on demand with
`/review`. The data comes from the Gateway's `/v1/autonomy/review` (what's
open, recurring, waiting on a human, maintenance, success measures);
backups come from the monitor's own latest reads. One LLM call turns the
per-playbook rollup into improvement proposals, which are only ever
proposals: nothing here changes a playbook, a threshold or a policy.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from numi.common.config import Settings
from numi.common.observability import get_logger

logger = get_logger(__name__)

WEEKLY_REVIEW_JOB_ID = "numi-weekly-review"
_MAX_LINES = 5
_MISFIRE_GRACE_SECONDS = 3600
# A backup this old on a production SQL Server is flagged (the same limit
# as the BACKUP_STALE detector).
_BACKUP_MAX_AGE_HOURS = 26.0


async def weekly_review(tool_client, *, monitor=None, llm=None, days: int = 7) -> str:
    data = await tool_client.autonomy_review(days=days)
    now = dt.datetime.now(dt.UTC)
    sections = [
        f"📋 **Weekly review** — the last {data.get('window_days', days)} day(s), "
        f"{now:%Y-%m-%d %H:%M} UTC",
        _open_section(data.get("open_incidents") or {}),
        _recurring_section(data.get("recurring") or []),
        _approvals_section(data.get("outstanding_approvals") or {}),
        _maintenance_section(data.get("maintenance") or {}),
        _backups_section(monitor, now),
        _measures_section(data.get("metrics") or {}, data.get("rates") or {}),
    ]
    if llm is not None:
        sections.append(await _proposals_section(llm, data))
    return "\n\n".join(s for s in sections if s)


# -- sections ------------------------------------------------------------------


def _open_section(open_: dict[str, Any]) -> str:
    items = open_.get("items") or []
    by_priority = open_.get("by_priority") or {}
    if not items:
        return "**Open now** — nothing."
    counts = " · ".join(f"{p} {by_priority[p]}" for p in sorted(by_priority))
    lines = [f"**Open now** — {sum(by_priority.values())} ({counts})"]
    for i in items[:_MAX_LINES]:
        seen = f", seen {i['occurrences']}×" if (i.get("occurrences") or 1) > 1 else ""
        lines.append(
            f"• [{i.get('priority') or '—'}] {i.get('title')} — {i.get('state')}, "
            f"{_age(i.get('age_hours'))} old{seen} (`{i.get('incident_id')}`)"
        )
    if len(items) > _MAX_LINES:
        lines.append(f"• …and {len(items) - _MAX_LINES} more (`/incidents`)")
    return "\n".join(lines)


def _recurring_section(recurring: list[dict[str, Any]]) -> str:
    if not recurring:
        return "**Recurring** — nothing came back 3 or more times."
    lines = ["**Recurring** (3 or more times in the window)"]
    for r in recurring[:_MAX_LINES]:
        lines.append(
            f"• {_kind(r.get('kind'))} on {r.get('server_id')} — {r.get('count')}×: "
            f"{r.get('resolved_by_numi', 0)} fixed by Numi, {r.get('recovered_on_their_own', 0)} "
            f"cleared on their own, {r.get('escalated', 0)} escalated"
        )
    return "\n".join(lines)


def _approvals_section(approvals: dict[str, Any]) -> str:
    cards = approvals.get("pending_cards") or []
    waiting = approvals.get("incidents_awaiting_approval") or []
    if not cards and not waiting:
        return "**Waiting on a human** — nothing."
    lines = [
        f"**Waiting on a human** — {len(cards)} pending approval card(s), "
        f"{len(waiting)} incident(s) awaiting approval"
    ]
    for c in cards[:_MAX_LINES]:
        where = "/".join(p for p in (c.get("server_id"), c.get("database")) if p)
        lines.append(f"• {c.get('tool_id')} on {where or 'unknown target'}, {c.get('age_minutes')} min old")
    return "\n".join(lines)


def _maintenance_section(maintenance: dict[str, Any]) -> str:
    planned = maintenance.get("planned") or 0
    if not planned:
        return "**Maintenance** — nothing was planned."
    by_status = maintenance.get("by_status") or {}
    compliance = maintenance.get("compliance")
    lines = [
        f"**Maintenance** — {planned} item(s) planned, {by_status.get('done', 0)} done, "
        f"{by_status.get('not_needed', 0)} no longer needed"
        + (f" · {compliance:.0%} completed" if compliance is not None else "")
    ]
    for s in maintenance.get("servers") or []:
        rest = ", ".join(f"{n} {status.replace('_', ' ')}" for status, n in sorted(s["items"].items()))
        lines.append(f"• {s.get('server_id')} ({s.get('state')}): {rest}")
    return "\n".join(lines)


def _backups_section(monitor, now: dt.datetime) -> str:
    reads = getattr(monitor, "latest_backups", None)
    servers = getattr(monitor, "servers", None) or []
    if reads is None or not servers:
        return ""
    lines = ["**Backups** (from the monitor's latest reads)"]
    for server in servers:
        read = reads.get(server.server_id)
        lines.append(f"• {server.server_id}: {backup_line(server, read, now)}")
    return "\n".join(lines)


def backup_line(server, read, now: dt.datetime) -> str:
    if read is None:
        return "not read yet"
    taken_at, result = read
    if not result.ok:
        return f"couldn't read it ({result.message or result.error_code or 'unavailable'})"
    rows = result.rows
    if server.platform == "sqlserver":
        full = [r for r in rows if str(r.get("type")) == "D" and r.get("backup_finish_date")]
        if not full:
            flag = "⚠️ " if server.environment == "production" else ""
            return f"{flag}no full backup in the recent backup history"
        newest = max(full, key=lambda r: str(r["backup_finish_date"]))
        hours = _hours_since(newest["backup_finish_date"], now)
        stale = hours is not None and hours > _BACKUP_MAX_AGE_HOURS and server.environment == "production"
        return (
            f"{'⚠️ ' if stale else ''}last full backup {_age(hours)} ago "
            f"({newest.get('database_name')})"
        )
    if server.platform == "postgresql":
        row = rows[0] if rows else {}
        archived, failed = int(row.get("archived_count") or 0), int(row.get("failed_count") or 0)
        if not archived and not failed:
            return "no WAL archiving here — backups (if any) are taken outside the database"
        last = _hours_since(row.get("last_archived_time"), now)
        failing = failed and str(row.get("last_failed_time") or "") > str(row.get("last_archived_time") or "")
        return (
            f"{'⚠️ WAL archiving is failing; ' if failing else ''}last WAL archived "
            f"{_age(last)} ago, {failed} failure(s) since the counters were reset"
        )
    return "no built-in backup record for this engine"


def _measures_section(metrics: dict[str, Any], rates: dict[str, Any]) -> str:
    actions = metrics.get("autonomous_actions", 0)
    verified = metrics.get("verified", 0)
    judged = rates.get("diagnoses_judged", 0)
    lines = [
        "**Measures**",
        f"• {metrics.get('incidents_detected', 0)} incident(s) · {actions} unattended action(s), "
        f"{verified} verified ({_pct(metrics.get('verification_success_rate'))})",
        f"• Escalation rate {_pct(rates.get('escalation_rate'))} · human intervention "
        f"{_pct(rates.get('human_intervention_rate'))} · repeat incidents "
        f"{_pct(rates.get('repeat_incident_rate'))}",
        f"• Policy violations: {rates.get('policy_violations', 0)} "
        f"({_pct(rates.get('policy_violation_rate'))} of Numi's own attempts) · false positives: "
        f"{metrics.get('false_positives', 0)}",
        "• Root-cause accuracy: "
        + (
            f"{rates.get('diagnoses_right', 0)}/{judged} ({_pct(rates.get('root_cause_accuracy'))})"
            if judged
            else "no DBA feedback yet — `/incident <id> diagnosis-right` or `diagnosis-wrong`"
        ),
    ]
    mttr = metrics.get("mean_minutes_to_resolve")
    if mttr is not None:
        lines.append(f"• Mean time to resolve: {mttr} min")
    return "\n".join(lines)


_PROPOSALS_HEADER = "**Playbook proposals** (suggestions only — nothing is changed until a DBA does it)"


async def _proposals_section(llm, data: dict[str, Any]) -> str:
    playbooks = data.get("playbooks") or []
    if not playbooks:
        return f"{_PROPOSALS_HEADER}\n• No investigated incidents in the window — nothing to learn from yet."
    compact = json.dumps(
        {
            "playbooks": playbooks,
            "recurring": [
                {k: r.get(k) for k in ("kind", "server_id", "count", "resolved_by_numi", "escalated")}
                for r in data.get("recurring") or []
            ],
            "rates": data.get("rates") or {},
        },
        default=str,
    )
    try:
        text = (await llm.propose_playbook_improvements(review_data=compact) or "").strip()
    except Exception as exc:  # noqa: BLE001 — the rest of the review still goes out
        logger.warning("weekly_review_proposals_failed", error_type=type(exc).__name__)
        return f"{_PROPOSALS_HEADER}\n• Couldn't produce proposals this time (the LLM call failed)."
    return f"{_PROPOSALS_HEADER}\n{text or '• Nothing stands out this week.'}"


# -- schedule -----------------------------------------------------------------


def schedule_weekly_review(monitor, settings: Settings) -> AsyncIOScheduler | None:
    """The weekly post, on the digest's scheduler pattern. Only when the
    monitor runs and has a channel to post in; None otherwise."""
    channel = settings.incident_slack_channel or settings.daily_report_slack_channel
    if not getattr(monitor, "enabled", False) or not channel:
        logger.info("weekly_review_disabled")
        return None
    scheduler = AsyncIOScheduler(timezone=dt.UTC)
    scheduler.add_job(
        monitor.post_weekly_review,
        CronTrigger(
            day_of_week=settings.weekly_review_day,
            hour=settings.weekly_review_hour_utc,
            minute=0,
            timezone=dt.UTC,
        ),
        id=WEEKLY_REVIEW_JOB_ID,
        name="Numi weekly operational review",
        coalesce=True,
        max_instances=1,
        misfire_grace_time=_MISFIRE_GRACE_SECONDS,
        replace_existing=True,
    )
    scheduler.start()
    logger.info(
        "weekly_review_scheduled", day=settings.weekly_review_day, hour_utc=settings.weekly_review_hour_utc
    )
    return scheduler


# -- helpers ------------------------------------------------------------------


def _pct(value) -> str:
    return f"{value:.0%}" if isinstance(value, int | float) else "n/a"


def _age(hours) -> str:
    if hours is None:
        return "an unknown time"
    if hours < 1:
        return f"{hours * 60:.0f} min"
    if hours < 48:
        return f"{hours:.1f} h"
    return f"{hours / 24:.1f} days"


def _hours_since(value, now: dt.datetime) -> float | None:
    if not value:
        return None
    try:
        then = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=dt.UTC)
    return max((now - then).total_seconds() / 3600, 0.0)


def _kind(kind) -> str:
    return str(kind or "incident").replace("_", " ").lower()
