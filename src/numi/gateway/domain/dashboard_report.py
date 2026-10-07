"""Numi's report card (the dashboard's autonomy page): how its unattended
work has gone over a window.

- What it did with no human in the loop, and whether each fix was confirmed
  by its own fresh re-check.
- Its circuit breakers: their state now, and every time one tripped.
- What it was held back from doing, with the reason the Gateway gave.
- The approvals it asked a human for, and which went unanswered.

Read-only, from records the Gateway already keeps: the gate's audit rows
(AUTONOMOUS_EXECUTION, AUTONOMOUS_ACTION_OUTCOME, denials), incident
timelines and maintenance plans, and approvals.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from statistics import median
from typing import Any

from sqlalchemy import select

from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.tool import OperationType
from numi.gateway.domain.autonomy import (
    AUTONOMOUS_ACTION_OUTCOME,
    AUTONOMOUS_EXECUTION,
    FAILED_OUTCOMES,
    OUTCOME_FAILED,
    OUTCOME_UNRESOLVED,
    OUTCOME_VERIFIED,
    autonomy_events,
)
from numi.gateway.domain.dashboard import _aware, _iso, environments_of
from numi.gateway.infrastructure.db.models import (
    ApprovalRecord,
    AuditEventRecord,
    IncidentEventRecord,
    IncidentRecord,
)

REPORT_DAYS = (7, 30, 90)
_LISTED = 100
_PENDING = ("PENDING", "AWAITING_SECOND_APPROVAL")

# How each unattended action ended.
VERIFIED, UNRESOLVED, FAILED, UNCHECKED = "verified", "unresolved", "failed", "unchecked"
_OUTCOME = {OUTCOME_VERIFIED: VERIFIED, OUTCOME_UNRESOLVED: UNRESOLVED, OUTCOME_FAILED: FAILED}

# Why the gate held Numi back, from the reason the Gateway gave.
_REASON_CODES = {
    "DEPENDENCY_UNAVAILABLE": "Couldn't re-check the problem first",
    "DATABASE_OFFLINE": "The database is offline",
    "POLICY_DENIED": "Policy doesn't allow it",
    "CHANGE_TICKET_REQUIRED": "Needs a change ticket",
    "INVALID_TARGET": "The target wasn't valid",
    "INVALID_ARGUMENTS": "The request wasn't valid",
    "RATE_LIMITED": "Rate limited",
    "SECURITY_BLOCKED": "Blocked for safety",
    "UNAUTHORIZED": "Not authorised",
}
REPEATED = "Came back after earlier fixes"


def reason_category(code: str | None, message: str) -> str:
    text = message.lower()
    if "circuit breaker" in text:
        return "Circuit breaker open"
    if "already acted on its own" in text:
        return "Hourly limit reached"
    if "may only recommend" in text or "switched off" in text:
        return "Only allowed to recommend"
    if "re-check" in text and "failed" in text:
        return _REASON_CODES["DEPENDENCY_UNAVAILABLE"]
    if code == "AUTONOMY_NOT_PERMITTED":
        return "A safety check didn't pass"
    return _REASON_CODES.get(code or "", (code or "Refused").replace("_", " ").capitalize())


def breaker_trips(
    failures: list[dt.datetime], *, threshold: int, open_minutes: int
) -> list[dict[str, Any]]:
    """When one server's breaker opened, replaying the gate's own rule: it
    is open while `threshold` failed or unresolved outcomes fall within the
    last `open_minutes`. Each trip runs until the oldest of those failures
    ages out; a failure while it is still open extends it, not a new trip."""
    window = dt.timedelta(minutes=open_minutes)
    times = sorted(failures)
    trips: list[dict[str, Any]] = []
    for i in range(threshold - 1, len(times)):
        if times[i] - times[i - threshold + 1] > window:
            continue
        closes = times[i - threshold + 1] + window
        if trips and times[i] < trips[-1]["_closes"]:
            trips[-1]["_closes"] = max(trips[-1]["_closes"], closes)
            continue
        trips.append({"at": times[i], "_closes": closes})
    return [{"at": _iso(t["at"]), "until": _iso(t["_closes"])} for t in trips]


async def report_card(
    state, session, *, now: dt.datetime, days: int, environment: str | None = None
) -> dict[str, Any]:
    # Whole UTC days, today included, so the totals and the daily chart agree.
    since = now.replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=days - 1)
    envs = environments_of(state)
    config = state.autonomy

    def env_of(server_id: str, target: dict | None = None) -> str | None:
        return (target or {}).get("environment") or envs.get(server_id)

    def keep(server_id: str, target: dict | None = None) -> bool:
        return environment is None or env_of(server_id, target) == environment

    actions = await _actions(session, since, env_of, keep)
    held_back = await _held_back(state, session, since, env_of, keep)
    approvals = await _approvals(state, session, since, now, keep)
    tally = Counter(a["outcome"] for a in actions)
    judged = tally[VERIFIED] + tally[UNRESOLVED] + tally[FAILED]
    return {
        "window_days": days,
        "since": _iso(since),
        "generated_at": _iso(now),
        "autonomy": _settings(config),
        "headline": {
            "actions": len(actions),
            "by_tool": [
                {"tool_id": t, "count": n}
                for t, n in Counter(a["tool_id"] for a in actions).most_common()
            ],
            "outcomes": {k: tally.get(k, 0) for k in (VERIFIED, UNRESOLVED, FAILED, UNCHECKED)},
            "confirmed_rate": round(tally[VERIFIED] / judged, 3) if judged else None,
            "held_back": len(held_back),
            "approvals_requested": approvals["counts"]["requested"],
            "approvals_expired": approvals["counts"]["expired"],
        },
        "daily": _daily(actions, since, now, days),
        "actions": actions[:_LISTED],
        "breakers": await _breakers(state, session, now, since, keep, actions),
        "held_back": {
            "by_reason": [
                {"reason": r, "count": n}
                for r, n in Counter(h["reason"] for h in held_back).most_common()
            ],
            "items": held_back[:_LISTED],
        },
        "approvals": approvals,
    }


def _settings(config) -> dict[str, Any]:
    if config is None:
        return {"configured": False}
    return {
        "configured": True,
        "enabled": config.enabled,
        "max_level": config.max_level,
        "max_actions_per_server_per_hour": config.max_actions_per_server_per_hour,
        "breaker_failure_threshold": config.breaker_failure_threshold,
        "breaker_open_minutes": config.breaker_open_minutes,
    }


def _request(event) -> str:
    return str((event.correlation_ids or {}).get("request_id", ""))


def _incident_of(request_id: str) -> str | None:
    head = request_id.split(":", 1)[0]
    return head if head.startswith("inc_") else None


async def _actions(session, since, env_of, keep) -> list[dict[str, Any]]:
    """Every action the gate let Numi take unattended, newest first, with
    how it ended: confirmed fixed by a fresh check, still there, failed, or
    not checked (yet)."""
    executions = [
        e
        for e in await autonomy_events(session, AUTONOMOUS_EXECUTION, since=since)
        if keep(str((e.correlation_ids or {}).get("server_id", "")), e.target)
    ]
    if not executions:
        return []
    ids = {_request(e) for e in executions}
    outcomes = {
        _request(o): o
        for o in sorted(
            await autonomy_events(session, AUTONOMOUS_ACTION_OUTCOME, since=since),
            key=lambda o: _aware(o.created_at),
        )
        if _request(o) in ids
    }
    runs: dict[str, AuditEventRecord] = {}
    for r in (
        await session.execute(
            select(AuditEventRecord).where(
                AuditEventRecord.created_at >= since,
                AuditEventRecord.channel == AUTONOMOUS_CHANNEL,
                AuditEventRecord.event_type.in_(("TOOL_CALL_EXECUTED", "TOOL_CALL_FAILED")),
                AuditEventRecord.tool_id.in_(sorted({e.tool_id for e in executions})),
            )
        )
    ).scalars():
        if _request(r) in ids:
            runs[_request(r)] = r

    items = []
    for e in sorted(executions, key=lambda e: _aware(e.created_at), reverse=True):
        rid = _request(e)
        target = e.target or {}
        server_id = str((e.correlation_ids or {}).get("server_id") or target.get("instance") or "")
        outcome, run = outcomes.get(rid), runs.get(rid)
        if outcome is not None:
            result = _OUTCOME.get(outcome.execution_result, FAILED)
        elif run is not None and run.event_type == "TOOL_CALL_FAILED":
            result = FAILED
        else:
            result = UNCHECKED
        checked_after = (
            round((_aware(outcome.created_at) - _aware(e.created_at)).total_seconds())
            if outcome is not None
            else None
        )
        obj = ".".join(p for p in (target.get("schema_name"), target.get("object_name")) if p)
        items.append(
            {
                "at": _iso(e.created_at),
                "tool_id": e.tool_id,
                "server_id": server_id,
                "environment": env_of(server_id, target),
                "database": target.get("database"),
                "object": obj or None,
                "session_id": target.get("session_id"),
                "incident_id": _incident_of(rid),
                "request_id": rid,
                # The action itself in the audit trail (its drill-down shows
                # the whole chain); the gate's own row if it never ran.
                "audit_event_id": (run or e).audit_event_id,
                "outcome": result,
                "checked_after_seconds": checked_after,
            }
        )
    return items


def _daily(actions, since, now, days) -> dict[str, Any]:
    """Unattended actions per UTC day, by how they ended."""
    buckets = []
    for i in range(days):
        day_start = since + dt.timedelta(days=i)
        buckets.append(
            {
                "start": _iso(day_start),
                "end": _iso(min(day_start + dt.timedelta(days=1), now)),
                VERIFIED: 0,
                UNRESOLVED: 0,
                FAILED: 0,
                UNCHECKED: 0,
            }
        )
    for a in actions:
        index = (dt.datetime.fromisoformat(a["at"]) - since).days
        if 0 <= index < len(buckets):
            buckets[index][a["outcome"]] += 1
    return {"hours": days * 24, "buckets": buckets}


async def _breakers(state, session, now, since, keep, actions) -> dict[str, Any]:
    """Per server Numi acted on (or failed on) in the window: its use of the
    hourly limit and its breaker now, plus every trip in the window."""
    config = state.autonomy
    if config is None:
        return {"servers": [], "trips": []}
    window = dt.timedelta(minutes=config.breaker_open_minutes)
    earliest = min(since - window, now - dt.timedelta(hours=1))
    failures: dict[str, list[dt.datetime]] = defaultdict(list)
    for o in await autonomy_events(session, AUTONOMOUS_ACTION_OUTCOME, since=earliest):
        if o.execution_result in FAILED_OUTCOMES:
            failures[str((o.correlation_ids or {}).get("server_id", ""))].append(_aware(o.created_at))
    hourly = Counter(
        str((e.correlation_ids or {}).get("server_id", ""))
        for e in await autonomy_events(session, AUTONOMOUS_EXECUTION, since=now - dt.timedelta(hours=1))
    )
    envs = environments_of(state)
    in_window = Counter(a["server_id"] for a in actions)
    active = set(in_window) | {sid for sid, times in failures.items() if any(t >= since for t in times)}
    servers = []
    for server_id in sorted(sid for sid in active if sid and keep(sid)):
        recent = [t for t in failures.get(server_id, []) if t >= now - window]
        is_open = len(recent) >= config.breaker_failure_threshold
        servers.append(
            {
                "server_id": server_id,
                "environment": envs.get(server_id),
                "actions": in_window.get(server_id, 0),
                "actions_last_hour": hourly.get(server_id, 0),
                "hourly_limit": config.max_actions_per_server_per_hour,
                "failures": sum(1 for t in failures.get(server_id, []) if t >= since),
                "recent_failures": len(recent),
                "threshold": config.breaker_failure_threshold,
                "open": is_open,
                # It closes when enough of those failures age out.
                "open_until": (
                    _iso(sorted(recent)[-config.breaker_failure_threshold] + window) if is_open else None
                ),
            }
        )
    trips = [
        {"server_id": sid, **trip}
        for sid, times in failures.items()
        if sid and keep(sid)
        for trip in breaker_trips(
            times,
            threshold=config.breaker_failure_threshold,
            open_minutes=config.breaker_open_minutes,
        )
        if trip["at"] and dt.datetime.fromisoformat(trip["at"]) >= since
    ]
    return {"servers": servers, "trips": sorted(trips, key=lambda t: t["at"], reverse=True)}


async def _held_back(state, session, since, env_of, keep) -> list[dict[str, Any]]:
    """Writes the Gateway refused Numi, with the reason it gave, plus the
    problems Numi chose not to fix again because they kept coming back."""
    writes = {t.tool_id for t in state.tool_registry.all() if t.operation_type != OperationType.READ}
    denials = [
        d
        for d in (
            await session.execute(
                select(AuditEventRecord).where(
                    AuditEventRecord.created_at >= since,
                    AuditEventRecord.channel == AUTONOMOUS_CHANNEL,
                    AuditEventRecord.event_type == "TOOL_CALL_DENIED",
                    AuditEventRecord.tool_id.in_(sorted(writes)),
                )
            )
        ).scalars()
        if keep(str((d.target or {}).get("instance") or ""), d.target)
    ]
    incident_ids = {i for i in (_incident_of(_request(d)) for d in denials) if i}
    messages: dict[str, str] = {}
    notes: dict[tuple[str, str], str] = {}
    if incident_ids:
        for event in (
            await session.execute(
                select(IncidentEventRecord).where(
                    IncidentEventRecord.incident_id.in_(incident_ids),
                    IncidentEventRecord.event_type == "ACTION_REFUSED",
                )
            )
        ).scalars():
            payload = event.payload or {}
            if payload.get("request_id") and payload.get("message"):
                messages[str(payload["request_id"])] = str(payload["message"])
        # Maintenance keeps each item's latest note on its task. It is the
        # refusal's reason only while the item is still refused or waiting;
        # a later retry overwrites it (found live: "verified" as a reason).
        for incident in (
            await session.execute(select(IncidentRecord).where(IncidentRecord.incident_id.in_(incident_ids)))
        ).scalars():
            for item in (incident.evidence or {}).get("items") or []:
                if not isinstance(item, dict):
                    continue
                note = str(item.get("note") or "")
                if item.get("status") == "refused" or note.startswith("waiting: "):
                    notes[(incident.incident_id, str(item.get("id")))] = note.removeprefix("waiting: ")

    items = []
    for d in denials:
        rid = _request(d)
        incident_id = _incident_of(rid)
        item_id = rid.split(":", 1)[1] if ":" in rid else ""
        message = messages.get(rid) or notes.get((incident_id or "", item_id), "")
        target = d.target or {}
        server_id = str(target.get("instance") or "")
        items.append(
            {
                "at": _iso(d.created_at),
                "tool_id": d.tool_id,
                "server_id": server_id,
                "environment": env_of(server_id, target),
                "reason": reason_category(d.error_code, message),
                "detail": message or None,
                "error_code": d.error_code,
                "incident_id": incident_id,
                "audit_event_id": d.audit_event_id,
            }
        )

    rows = await session.execute(
        select(IncidentEventRecord, IncidentRecord.server_id, IncidentRecord.kind)
        .join(IncidentRecord, IncidentRecord.incident_id == IncidentEventRecord.incident_id)
        .where(
            IncidentEventRecord.created_at >= since,
            IncidentEventRecord.event_type == "REPEATING_AFTER_FIX",
        )
        .order_by(IncidentEventRecord.created_at)
    )
    seen: set[str] = set()
    for event, server_id, kind in rows:
        if event.incident_id in seen or not keep(server_id):
            continue
        seen.add(event.incident_id)
        earlier = len((event.payload or {}).get("earlier_fixes") or [])
        items.append(
            {
                "at": _iso(event.created_at),
                "tool_id": None,
                "kind": kind,
                "server_id": server_id,
                "environment": env_of(server_id),
                "reason": REPEATED,
                "detail": (
                    f"It came back after {earlier} earlier fix{'' if earlier == 1 else 'es'}, "
                    "so Numi escalated it instead of fixing it again."
                ),
                "error_code": None,
                "incident_id": event.incident_id,
                "audit_event_id": None,
            }
        )
    return sorted(items, key=lambda i: i["at"] or "", reverse=True)


def approval_status(record: ApprovalRecord, now: dt.datetime) -> str:
    expires = _aware(record.expires_at)
    if record.status in _PENDING and expires is not None and expires <= now:
        return "EXPIRED"
    return record.status


async def _approvals(state, session, since, now, keep) -> dict[str, Any]:
    """The approvals Numi asked a human for (from incidents and maintenance)."""
    principal = state.autonomy.principal_subject_id if state.autonomy else None
    records = [
        a
        for a in (
            await session.execute(
                select(ApprovalRecord)
                .where(ApprovalRecord.created_at >= since)
                .order_by(ApprovalRecord.created_at.desc())
            )
        ).scalars()
        if (a.request_id.startswith("inc_") or (principal and a.actor_subject_id == principal))
        and keep(str((a.target or {}).get("instance") or ""), a.target)
    ]
    statuses = {a.approval_id: approval_status(a, now) for a in records}
    tally = Counter(statuses.values())
    waits = [
        (_aware(a.decided_at) - _aware(a.created_at)).total_seconds() / 60
        for a in records
        if a.decided_at is not None and statuses[a.approval_id] != "EXPIRED"
    ]

    def item(a: ApprovalRecord) -> dict[str, Any]:
        target = a.target or {}
        return {
            "approval_id": a.approval_id,
            "tool_id": a.tool_id,
            "server_id": target.get("instance"),
            "environment": target.get("environment"),
            "database": target.get("database"),
            "session_id": target.get("session_id"),
            "risk_level": (a.risk or {}).get("risk_level"),
            "status": statuses[a.approval_id],
            "incident_id": _incident_of(a.request_id),
            "created_at": _iso(a.created_at),
            "expires_at": _iso(a.expires_at),
            "decided_at": _iso(a.decided_at),
        }

    return {
        "counts": {
            "requested": len(records),
            "approved": tally.get("APPROVED", 0) + tally.get("EXECUTED", 0),
            "rejected": tally.get("REJECTED", 0),
            "expired": tally.get("EXPIRED", 0),
            "pending": sum(tally.get(s, 0) for s in _PENDING),
        },
        "median_minutes_to_decision": round(median(waits), 1) if waits else None,
        "expired": [item(a) for a in records if statuses[a.approval_id] == "EXPIRED"][:_LISTED],
        "recent": [item(a) for a in records][:_LISTED],
    }
