"""The operations dashboard's page reads (§10): metric series, incidents over
time and their history, servers and storage, approvals, search, policies.

Read-only, like `gateway.domain.dashboard`. Every list is bounded, and every
filter is applied in SQL where the data is large (incidents, metrics).
"""

from __future__ import annotations

import datetime as dt
import time
from collections import defaultdict
from typing import Any

from sqlalchemy import func, or_, select

from numi.gateway.domain.dashboard import (
    MAINTENANCE_KIND,
    _aware,
    _enum,
    _incident_item,
    _iso,
    environments_of,
)
from numi.gateway.infrastructure.db.models import (
    ApprovalEventRecord,
    ApprovalRecord,
    AuditEventRecord,
    IncidentRecord,
    MetricSampleRecord,
)

SERIES_METRICS = (
    "connections",
    "connection_pct",
    "blocked_sessions",
    "long_running_queries",
    "host_cpu_percent",
    "health_check_ms",
)
RANGES_HOURS = (6, 24, 168, 336)  # 6 h, 24 h, 7 d, 14 d (samples are kept 14 days)
MAX_POINTS = 120
TIMELINE_BUCKETS = 24
DB_SIZE_PREFIX = "db_size_mb:"
_PRIORITIES = ("P1", "P2", "P3", "P4")


# --- display names --------------------------------------------------------------------------

_NAMES: dict[str, tuple[str, float]] = {}
_NAME_TTL_SECONDS = 600


async def display_names(state, subjects) -> dict[str, str]:
    """subject id -> a person's display name (cached), Numi's own principal by
    its configured name, anything unresolvable as itself."""
    out: dict[str, str] = {}
    now = time.monotonic()
    for subject in {s for s in subjects if s}:
        if state.autonomy is not None and subject == state.autonomy.principal_subject_id:
            out[subject] = state.autonomy.principal_display_name
            continue
        cached = _NAMES.get(subject)
        if cached and cached[1] > now:
            out[subject] = cached[0]
            continue
        name = subject
        try:
            identity = await state.identity_provider.refresh(subject)
            if identity is not None and identity.display_name:
                name = identity.display_name
        except Exception:  # noqa: BLE001 — a directory hiccup shows the id instead
            pass
        _NAMES[subject] = (name, now + _NAME_TTL_SECONDS)
        out[subject] = name
    return out


# --- metric series ----------------------------------------------------------------------------


async def metric_series(
    state,
    session,
    *,
    metric: str,
    hours: int,
    now: dt.datetime,
    environment: str | None = None,
    server_id: str | None = None,
) -> dict[str, Any]:
    start = now - dt.timedelta(hours=hours)
    envs = environments_of(state)
    servers = [
        sid
        for sid, env in envs.items()
        if (environment is None or env == environment) and (server_id is None or sid == server_id)
    ]
    rows = await session.execute(
        select(MetricSampleRecord.server_id, MetricSampleRecord.value, MetricSampleRecord.ts)
        .where(
            MetricSampleRecord.metric == metric,
            MetricSampleRecord.ts >= start,
            MetricSampleRecord.server_id.in_(servers),
        )
        .order_by(MetricSampleRecord.ts)
    )
    points: dict[str, list] = defaultdict(list)
    for sid, value, ts in rows:
        points[sid].append((_aware(ts), value))
    width = (now - start) / MAX_POINTS
    series = {}
    for sid, values in points.items():
        buckets: dict[int, list[float]] = defaultdict(list)
        for at, value in values:
            if at is not None:
                buckets[max(0, min(int((at - start) / width), MAX_POINTS - 1))].append(value)
        series[sid] = [
            [(start + width * (i + 0.5)).isoformat(), round(sum(v) / len(v), 2)]
            for i, v in sorted(buckets.items())
        ]
    return {
        "metric": metric,
        "hours": hours,
        "start": start.isoformat(),
        "end": now.isoformat(),
        "series": series,
    }


# --- incidents ------------------------------------------------------------------------------


async def incident_timeline(
    state, session, *, hours: int, now: dt.datetime, environment: str | None = None
) -> dict[str, Any]:
    """Open incidents (maintenance excluded) at the end of each bucket, by priority."""
    start = now - dt.timedelta(hours=hours)
    envs = environments_of(state)
    stmt = (
        select(IncidentRecord)
        .where(
            IncidentRecord.kind.is_not(None),
            IncidentRecord.kind != MAINTENANCE_KIND,
            or_(IncidentRecord.detected_at <= now, IncidentRecord.created_at <= now),
            or_(
                IncidentRecord.status == "OPEN",
                IncidentRecord.resolved_at >= start,
                IncidentRecord.updated_at >= start,
            ),
        )
        .limit(5000)
    )
    incidents = [
        i
        for i in (await session.execute(stmt)).scalars()
        if environment is None or envs.get(i.server_id or "") == environment
    ]
    width = (now - start) / TIMELINE_BUCKETS
    buckets = []
    for b in range(TIMELINE_BUCKETS):
        end = start + width * (b + 1)
        counts = {p: 0 for p in _PRIORITIES}
        for i in incidents:
            opened = _aware(i.detected_at or i.created_at)
            closed = _aware(i.resolved_at) or (_aware(i.updated_at) if i.status != "OPEN" else None)
            if opened is not None and opened <= end and (closed is None or closed > end):
                counts[i.priority if i.priority in counts else "P4"] += 1
        buckets.append({"end": end.isoformat(), **counts})
    return {"hours": hours, "buckets": buckets}


async def incident_spans(
    state, session, *, hours: int, now: dt.datetime, environment: str | None = None
) -> dict[str, Any]:
    """Each incident (maintenance excluded) open at any point in the window,
    from detection to recovery, for the incident timeline: one row per
    server, worst priority first."""
    start = now - dt.timedelta(hours=hours)
    envs = environments_of(state)
    stmt = (
        select(IncidentRecord)
        .where(
            IncidentRecord.kind.is_not(None),
            IncidentRecord.kind != MAINTENANCE_KIND,
            or_(IncidentRecord.detected_at <= now, IncidentRecord.created_at <= now),
            or_(
                IncidentRecord.status == "OPEN",
                IncidentRecord.resolved_at >= start,
                IncidentRecord.updated_at >= start,
            ),
        )
        .order_by(IncidentRecord.detected_at.desc())
        .limit(500)
    )
    items = []
    for i in (await session.execute(stmt)).scalars():
        if environment is not None and envs.get(i.server_id or "") != environment:
            continue
        opened = _aware(i.detected_at or i.created_at)
        closed = _aware(i.resolved_at) or (_aware(i.updated_at) if i.status != "OPEN" else None)
        if opened is None or opened > now or (closed is not None and closed < start):
            continue
        items.append(
            {
                "incident_id": i.incident_id,
                "server_id": i.server_id,
                "kind": i.kind,
                "title": i.title,
                "priority": i.priority if i.priority in _PRIORITIES else "P4",
                "state": _enum(i.state),
                "start": _iso(opened),
                "end": _iso(closed),
                "open": closed is None,
            }
        )
    worst: dict[str, str] = {}
    for item in items:
        server = item["server_id"] or "?"
        worst[server] = min(worst.get(server, "P9"), item["priority"])
    servers = sorted(worst, key=lambda s: (worst[s], s))
    return {"hours": hours, "start": _iso(start), "end": _iso(now), "servers": servers, "items": items}


async def incident_list(
    state,
    session,
    *,
    now: dt.datetime,
    status: str = "all",
    priority: str | None = None,
    kind: str | None = None,
    server_id: str | None = None,
    environment: str | None = None,
    q: str | None = None,
    hours: int = 336,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    clauses = [IncidentRecord.kind.is_not(None), IncidentRecord.created_at >= now - dt.timedelta(hours=hours)]
    if status == "open":
        clauses.append(IncidentRecord.status == "OPEN")
    elif status == "closed":
        clauses.append(IncidentRecord.status != "OPEN")
    if priority:
        clauses.append(IncidentRecord.priority == priority)
    if kind:
        clauses.append(IncidentRecord.kind == kind)
    if server_id:
        clauses.append(IncidentRecord.server_id == server_id)
    if environment:
        servers = [sid for sid, env in environments_of(state).items() if env == environment]
        clauses.append(IncidentRecord.server_id.in_(servers))
    if q:
        like = f"%{q.strip()}%"
        clauses.append(
            or_(
                IncidentRecord.title.ilike(like),
                IncidentRecord.summary.ilike(like),
                IncidentRecord.server_id.ilike(like),
                IncidentRecord.incident_id.ilike(like),
            )
        )
    total = (
        await session.execute(select(func.count()).select_from(IncidentRecord).where(*clauses))
    ).scalar_one()
    records = (
        await session.execute(
            select(IncidentRecord)
            .where(*clauses)
            .order_by(IncidentRecord.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars()
    items = [
        _incident_item(i, now) | {"status": i.status, "resolved_at": _iso(i.resolved_at)} for i in records
    ]
    if status == "open":
        order = {r["incident_id"]: n for n, r in enumerate(_by_priority_items(items, now))}
        items.sort(key=lambda r: order[r["incident_id"]])
    return {"total": total, "page": page, "page_size": page_size, "items": items}


def _by_priority_items(items: list[dict], now: dt.datetime) -> list[dict]:
    rank = {"P1": 0, "P2": 1, "P3": 2, "P4": 3}
    return sorted(
        items, key=lambda i: (i["maintenance"], rank.get(i["priority"] or "", 9), i["detected_at"] or "")
    )


# --- servers and storage ----------------------------------------------------------------------


async def storage(
    state, session, *, now: dt.datetime, environment: str | None = None
) -> list[dict[str, Any]]:
    """Each database's latest size and its growth over the last 7 days."""
    envs = environments_of(state)
    rows = await session.execute(
        select(
            MetricSampleRecord.server_id,
            MetricSampleRecord.metric,
            MetricSampleRecord.value,
            MetricSampleRecord.ts,
        )
        .where(
            MetricSampleRecord.metric.like(f"{DB_SIZE_PREFIX}%"),
            MetricSampleRecord.ts >= now - dt.timedelta(days=7),
        )
        .order_by(MetricSampleRecord.ts)
    )
    first: dict[tuple[str, str], tuple] = {}
    last: dict[tuple[str, str], tuple] = {}
    for sid, metric, value, ts in rows:
        if environment is not None and envs.get(sid) != environment:
            continue
        key = (sid, metric[len(DB_SIZE_PREFIX) :])
        first.setdefault(key, (_aware(ts), value))
        last[key] = (_aware(ts), value)
    out = []
    for key, (at, size) in last.items():
        start_at, start_size = first[key]
        days = (at - start_at).total_seconds() / 86400 if at and start_at else 0
        out.append(
            {
                "server_id": key[0],
                "environment": envs.get(key[0]),
                "database": key[1],
                "size_mb": round(size, 1),
                "growth_mb_per_day": round((size - start_size) / days, 2) if days >= 0.5 else None,
                "measured_at": _iso(at),
            }
        )
    return sorted(out, key=lambda r: -r["size_mb"])


# --- approvals ---------------------------------------------------------------------------------


async def approvals(
    state, session, *, now: dt.datetime, environment: str | None = None, hours: int = 168
) -> dict[str, Any]:
    records = list(
        (
            await session.execute(
                select(ApprovalRecord)
                .where(ApprovalRecord.created_at >= now - dt.timedelta(hours=hours))
                .order_by(ApprovalRecord.created_at.desc())
                .limit(200)
            )
        ).scalars()
    )
    records = [
        a for a in records if environment is None or (a.target or {}).get("environment") == environment
    ]
    ids = [a.approval_id for a in records]
    events: dict[str, list] = defaultdict(list)
    if ids:
        for e in (
            await session.execute(
                select(ApprovalEventRecord)
                .where(ApprovalEventRecord.approval_id.in_(ids))
                .order_by(ApprovalEventRecord.created_at)
            )
        ).scalars():
            events[e.approval_id].append(e)
    names = await display_names(
        state,
        [a.actor_subject_id for a in records]
        + [a.approver_1_subject_id for a in records]
        + [a.approver_2_subject_id for a in records]
        + [e.actor_subject_id for es in events.values() for e in es],
    )

    def item(a: ApprovalRecord) -> dict[str, Any]:
        target = a.target or {}
        expires = _aware(a.expires_at)
        status = a.status
        if status in ("PENDING", "AWAITING_SECOND_APPROVAL") and expires is not None and expires <= now:
            status = "EXPIRED"
        return {
            "approval_id": a.approval_id,
            "tool_id": a.tool_id,
            "server_id": target.get("instance"),
            "environment": target.get("environment"),
            "database": target.get("database"),
            "session_id": target.get("session_id"),
            "risk_level": (a.risk or {}).get("risk_level"),
            "status": status,
            "dual_approval": bool(a.requires_dual_approval),
            "requested_by": names.get(a.actor_subject_id, a.actor_subject_id),
            "approvers": [names.get(s, s) for s in (a.approver_1_subject_id, a.approver_2_subject_id) if s],
            "created_at": _iso(a.created_at),
            "expires_at": _iso(expires),
            "decided_at": _iso(a.decided_at),
            "events": [
                {
                    "at": _iso(e.created_at),
                    "event_type": e.event_type,
                    "by": names.get(e.actor_subject_id, e.actor_subject_id),
                }
                for e in events.get(a.approval_id, [])
            ],
        }

    items = [item(a) for a in records]
    return {
        "pending": [i for i in items if i["status"] in ("PENDING", "AWAITING_SECOND_APPROVAL")],
        "decided": [i for i in items if i["status"] not in ("PENDING", "AWAITING_SECOND_APPROVAL")],
    }


# --- search ---------------------------------------------------------------------------------------


async def search(state, session, *, q: str, now: dt.datetime, limit: int = 8) -> dict[str, Any]:
    needle = q.strip().lower()
    if len(needle) < 2:
        return {"servers": [], "databases": [], "incidents": [], "audit": []}
    servers = [
        {"server_id": s.id, "environment": _enum(s.environment), "platform": _enum(s.platform)}
        for s in state.server_registry.all()
        if needle in s.id.lower() or any(needle in a.lower() for a in s.aliases)
    ][:limit]
    databases = []
    for catalog in await state.catalog_store.all():
        for db in catalog.databases:
            if needle in db.name.lower():
                databases.append({"server_id": catalog.server_id, "database": db.name})
    like = f"%{q.strip()}%"
    incidents = (
        await session.execute(
            select(IncidentRecord)
            .where(
                IncidentRecord.kind.is_not(None),
                or_(
                    IncidentRecord.title.ilike(like),
                    IncidentRecord.summary.ilike(like),
                    IncidentRecord.incident_id.ilike(like),
                ),
            )
            .order_by(IncidentRecord.created_at.desc())
            .limit(limit)
        )
    ).scalars()
    audit = (
        await session.execute(
            select(AuditEventRecord)
            .where(
                AuditEventRecord.created_at >= now - dt.timedelta(days=30),
                ~AuditEventRecord.tool_id.like("database.get%"),
                or_(
                    AuditEventRecord.tool_id.ilike(like),
                    AuditEventRecord.target["instance"].as_string().ilike(like),
                    AuditEventRecord.target["database"].as_string().ilike(like),
                    AuditEventRecord.audit_event_id.ilike(like),
                ),
            )
            .order_by(AuditEventRecord.created_at.desc())
            .limit(limit)
        )
    ).scalars()
    return {
        "servers": servers,
        "databases": databases[:limit],
        "incidents": [
            {"incident_id": i.incident_id, "title": i.title, "server_id": i.server_id, "status": i.status}
            for i in incidents
        ],
        "audit": [
            {
                "audit_event_id": e.audit_event_id,
                "event_type": e.event_type,
                "tool_id": e.tool_id,
                "server_id": (e.target or {}).get("instance"),
                "at": _iso(e.created_at),
            }
            for e in audit
        ],
    }


# --- policies ---------------------------------------------------------------------------------------


def policies(state) -> dict[str, Any]:
    described = state.policy_engine.describe()
    autonomy = state.autonomy
    return {
        **described,
        "autonomy": None
        if autonomy is None
        else {
            "enabled": autonomy.enabled,
            "max_level": autonomy.max_level,
            "levels": autonomy.levels,
            "server_overrides": autonomy.server_overrides,
            "limits": {
                "max_actions_per_server_per_hour": autonomy.max_actions_per_server_per_hour,
                "breaker_failure_threshold": autonomy.breaker_failure_threshold,
                "breaker_open_minutes": autonomy.breaker_open_minutes,
            },
        },
    }
