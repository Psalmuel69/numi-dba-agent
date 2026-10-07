"""The operational dashboard's data (§10): what Numi is monitoring,
investigating, executing, waiting on approval for and escalating.

Read-only, computed from records the Gateway already keeps (incidents and
their timelines, investigations, approvals, the audit log, metric samples),
and served only to the dashboard service under its own token audience.
Server hosts and ports are never included.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter, defaultdict
from typing import Any

from sqlalchemy import and_, func, select

from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.tool import OperationType
from numi.gateway.domain.autonomy import (
    AUTONOMOUS_ACTION_OUTCOME,
    AUTONOMOUS_EXECUTION,
    FAILED_OUTCOMES,
    autonomy_events,
)
from numi.gateway.infrastructure.db.models import (
    ApprovalRecord,
    AuditEventRecord,
    IncidentEventRecord,
    IncidentRecord,
    InvestigationRecord,
    MetricSampleRecord,
)

MAINTENANCE_KIND = "MAINTENANCE_DUE"
# A server whose latest probe is older than this is no longer being watched
# (the slowest configured interval is minutes, not hours).
MONITORED_WITHIN = dt.timedelta(minutes=15)
METRICS_WINDOW = dt.timedelta(hours=24)
SERIES_WINDOW = dt.timedelta(hours=6)
SERIES_POINTS = 72
CARD_METRICS = (
    "connections",
    "connection_pct",
    "blocked_sessions",
    "long_running_queries",
    "host_cpu_percent",
    "sql_cpu_percent",
    "memory_grants_pending",
    "page_life_expectancy",
    "total_size_mb",
)
SERIES_METRICS = ("connections", "host_cpu_percent", "blocked_sessions")
ACTIVE_INVESTIGATION = frozenset({"INVESTIGATING", "AWAITING_CLARIFICATION"})
# An investigation still "running" after this long has stalled (a restart
# mid-run); it is listed as recent, not active.
ACTIVE_WITHIN = dt.timedelta(minutes=30)
PENDING_APPROVAL = ("PENDING", "AWAITING_SECOND_APPROVAL")
_PRIORITY_ORDER = {"P1": 0, "P2": 1, "P3": 2, "P4": 3}
_LISTED = 25


def environments_of(state) -> dict[str, str]:
    """server id -> environment, from the server registry."""
    return {s.id: _enum(s.environment) for s in state.server_registry.all()}


async def build_overview(
    state, session, *, now: dt.datetime, environment: str | None = None
) -> dict[str, Any]:
    envs = environments_of(state)

    def keep(server_id: str | None) -> bool:
        return environment is None or envs.get(server_id or "") == environment

    open_incidents = [
        i
        for i in await state.incident_store.list_incidents(open_only=True, limit=500)
        if i.kind and keep(i.server_id)
    ]
    recent = await state.incident_store.list_incidents(since=now - dt.timedelta(hours=24), limit=500)
    closed_24h = [i for i in recent if i.status != "OPEN" and keep(i.server_id)]
    latest, series = await _metrics(session, now)
    approvals = [
        a
        for a in await _pending_approvals(session, open_incidents, now)
        if keep(a["server_id"]) or (environment is not None and a.get("environment") == environment)
    ]
    investigations = await _investigations(session, now, environment=environment)
    executions = await _executions(state, session, now, environment=environment)
    incidents = [_incident_item(i, now) for i in _by_priority(open_incidents, now)]
    servers, unmonitored = _servers(state, open_incidents, latest, series, now, environment=environment)
    open_kinds = Counter(i.kind for i in open_incidents)
    return {
        "environment": environment,
        "generated_at": now.isoformat(),
        "autonomy": await _autonomy(state, session, now),
        "summary": {
            "servers_monitored": sum(1 for s in servers if s["status"] != "stale"),
            "servers_healthy": sum(1 for s in servers if s["status"] == "ok"),
            "servers_down_or_stale": sum(1 for s in servers if s["status"] in ("down", "stale")),
            "open_incidents": sum(1 for i in incidents if not i["maintenance"]),
            "by_priority": dict(Counter(i["priority"] or "P4" for i in incidents if not i["maintenance"])),
            "escalated": sum(1 for i in incidents if i["state"] == "ESCALATED" and not i["maintenance"]),
            # Maintenance tasks are counted apart from incidents: an escalated
            # task (an item expired, failed or needs a change ticket) wants a
            # DBA's review, but it is not an outage.
            "maintenance_open": sum(1 for i in incidents if i["maintenance"]),
            "maintenance_needs_review": sum(
                1 for i in incidents if i["maintenance"] and i["state"] == "ESCALATED"
            ),
            "awaiting_approval": len(approvals),
            "investigations_running": len(investigations["active"]),
            "actions_24h": len(executions["recent"]),
            "resolved_24h": sum(1 for i in closed_24h if i.kind != MAINTENANCE_KIND),
        },
        # Healthy / Warning / Critical / Unknown, one count per watched server.
        "health": dict(Counter(_health(s) for s in servers)),
        # Open problems by kind, and what the latest probes see right now.
        "problems": {
            "blocking_chains": open_kinds.get("BLOCKING_CHAIN", 0),
            "blocked_sessions_now": int(sum(s["metrics"].get("blocked_sessions", 0) for s in servers)),
            "long_running_queries": open_kinds.get("LONG_RUNNING_QUERY", 0),
            "long_queries_now": int(sum(s["metrics"].get("long_running_queries", 0) for s in servers)),
            "storage_pressure": open_kinds.get("CAPACITY_RISK", 0),
            "replication_issues": open_kinds.get("REPLICATION_LAG", 0),
            "backup_failures": open_kinds.get("BACKUP_STALE", 0),
            "resource_pressure": open_kinds.get("CPU_PRESSURE", 0) + open_kinds.get("MEMORY_PRESSURE", 0),
            "unreachable": open_kinds.get("SERVER_UNREACHABLE", 0) + open_kinds.get("MONITORING_BLIND", 0),
            "failed_executions_24h": executions["last_24h"]["failed"],
        },
        "servers": servers,
        "unmonitored_servers": unmonitored,
        "incidents": incidents,
        "recently_closed": [
            _incident_item(i, now) for i in closed_24h if i.kind and i.kind != MAINTENANCE_KIND
        ][:10],
        "approvals": approvals,
        "investigations": investigations,
        "executions": executions,
        "activity": [a for a in await _activity(session, now) if keep(a["server_id"])],
    }


def _health(server: dict[str, Any]) -> str:
    if server["status"] == "stale":
        return "unknown"
    if server["status"] == "down" or server["worst_priority"] in ("P1", "P2"):
        return "critical"
    if server["status"] == "attention":
        return "warning"
    return "healthy"


async def build_incident_detail(state, session, incident_id: str, *, now: dt.datetime) -> dict | None:
    incident = await state.incident_store.get(incident_id)
    if incident is None or not incident.kind:
        return None
    events = await state.incident_store.events(incident_id, limit=200)
    investigation = None
    if incident.investigation_id:
        record = await session.get(InvestigationRecord, incident.investigation_id)
        if record is not None:
            investigation = {
                "investigation_id": record.investigation_id,
                "status": record.status,
                "playbook_id": record.playbook_id,
                "findings": [str(f)[:600] for f in (record.findings or [])][:10],
                "recommendations": [str(r)[:600] for r in (record.recommendations or [])][:10],
                "evidence": [str(e)[:300] for e in (record.evidence or [])][:20],
            }
    action = incident.candidate_action or {}
    return {
        **_incident_item(incident, now),
        "summary": incident.summary or "",
        "diagnosis": incident.diagnosis or "",
        "evidence": incident.evidence or {},
        "candidate_action": {
            "tool_id": action.get("tool_id"),
            "description": action.get("description"),
        }
        if action
        else None,
        "resolved_at": _iso(incident.resolved_at),
        "investigation": investigation,
        "events": [
            {
                "at": _iso(e.created_at),
                "event_type": e.event_type,
                "detail": event_detail(e.event_type, e.payload or {}, 600),
            }
            for e in sorted(events, key=lambda e: _aware(e.created_at) or now)
        ],
    }


# --- servers and metrics ------------------------------------------------------------


async def _metrics(session, now: dt.datetime):
    """Each server's latest value per card metric (last 24 h), and a
    downsampled 6-hour series for the trend lines."""
    since = now - METRICS_WINDOW
    newest = (
        select(
            MetricSampleRecord.server_id,
            MetricSampleRecord.metric,
            func.max(MetricSampleRecord.ts).label("ts"),
        )
        .where(MetricSampleRecord.ts >= since, MetricSampleRecord.metric.in_(CARD_METRICS))
        .group_by(MetricSampleRecord.server_id, MetricSampleRecord.metric)
        .subquery()
    )
    rows = await session.execute(
        select(
            MetricSampleRecord.server_id,
            MetricSampleRecord.metric,
            MetricSampleRecord.value,
            MetricSampleRecord.ts,
        ).join(
            newest,
            and_(
                MetricSampleRecord.server_id == newest.c.server_id,
                MetricSampleRecord.metric == newest.c.metric,
                MetricSampleRecord.ts == newest.c.ts,
            ),
        )
    )
    latest: dict[str, dict[str, Any]] = defaultdict(lambda: {"values": {}, "at": None})
    for server_id, metric, value, ts in rows:
        entry = latest[server_id]
        entry["values"][metric] = value
        at = _aware(ts)
        if at is not None and (entry["at"] is None or at > entry["at"]):
            entry["at"] = at

    raw = await session.execute(
        select(
            MetricSampleRecord.server_id,
            MetricSampleRecord.metric,
            MetricSampleRecord.value,
            MetricSampleRecord.ts,
        )
        .where(
            MetricSampleRecord.ts >= now - SERIES_WINDOW,
            MetricSampleRecord.metric.in_(SERIES_METRICS),
        )
        .order_by(MetricSampleRecord.ts)
    )
    points: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for server_id, metric, value, ts in raw:
        points[server_id][metric].append((_aware(ts), value))
    series = {
        sid: {metric: _downsample(values, now) for metric, values in metrics.items()}
        for sid, metrics in points.items()
    }
    return latest, series


def _downsample(values: list, now: dt.datetime) -> list[list]:
    """At most SERIES_POINTS points: the mean of each equal time bucket."""
    start = now - SERIES_WINDOW
    width = SERIES_WINDOW / SERIES_POINTS
    buckets: dict[int, list[float]] = defaultdict(list)
    for at, value in values:
        if at is None:
            continue
        index = min(int((at - start) / width), SERIES_POINTS - 1)
        buckets[max(index, 0)].append(value)
    return [
        [(start + width * (i + 0.5)).isoformat(), round(sum(v) / len(v), 2)]
        for i, v in sorted(buckets.items())
    ]


def _servers(state, open_incidents, latest, series, now: dt.datetime, *, environment: str | None = None):
    by_server: dict[str, list] = defaultdict(list)
    for incident in open_incidents:
        if incident.server_id:
            by_server[incident.server_id].append(incident)
    servers, unmonitored = [], []
    for entry in state.server_registry.all():
        if environment is not None and _enum(entry.environment) != environment:
            continue
        metrics = latest.get(entry.id)
        incidents = [i for i in by_server.get(entry.id, []) if i.kind != MAINTENANCE_KIND]
        # Excluded from monitoring (`monitor: false`) and no longer probed:
        # not watched, so not "Unknown" (found live: a switched-off server
        # with an old maintenance task showed as "No recent probe").
        excluded = getattr(entry, "monitor", None) is False and (
            metrics is None or now - metrics["at"] > MONITORED_WITHIN
        )
        if excluded or (metrics is None and not by_server.get(entry.id)):
            unmonitored.append(
                {
                    "server_id": entry.id,
                    "environment": _enum(entry.environment),
                    "platform": _enum(entry.platform),
                }
            )
            continue
        last = metrics["at"] if metrics else None
        priorities = sorted(i.priority or "P4" for i in incidents)
        if any(i.kind == "SERVER_UNREACHABLE" for i in incidents):
            status = "down"
        elif last is None or now - last > MONITORED_WITHIN:
            status = "stale"
        elif incidents:
            status = "attention"
        else:
            status = "ok"
        servers.append(
            {
                "server_id": entry.id,
                "environment": _enum(entry.environment),
                "platform": _enum(entry.platform),
                "criticality": entry.criticality,
                "status": status,
                "last_probe_at": _iso(last),
                "last_probe_seconds": int((now - last).total_seconds()) if last else None,
                "metrics": (metrics or {}).get("values", {}),
                "series": series.get(entry.id, {}),
                "open_incidents": len(incidents),
                "worst_priority": priorities[0] if priorities else None,
                "maintenance_open": any(i.kind == MAINTENANCE_KIND for i in by_server.get(entry.id, [])),
            }
        )
    order = {"down": 0, "attention": 1, "stale": 2, "ok": 3}
    servers.sort(key=lambda s: (order[s["status"]], s["worst_priority"] or "P9", s["server_id"]))
    return servers, unmonitored


# --- incidents, approvals, investigations, executions, activity ---------------------------


def _by_priority(incidents, now: dt.datetime):
    return sorted(
        incidents,
        key=lambda i: (
            i.kind == MAINTENANCE_KIND,
            _PRIORITY_ORDER.get(i.priority or "", 9),
            _aware(i.detected_at or i.created_at) or now,
        ),
    )


def _incident_item(incident: IncidentRecord, now: dt.datetime) -> dict[str, Any]:
    detected = _aware(incident.detected_at or incident.created_at)
    return {
        "incident_id": incident.incident_id,
        "server_id": incident.server_id,
        "kind": incident.kind,
        "title": incident.title,
        "state": incident.state,
        "severity": incident.severity,
        "priority": incident.priority,
        "occurrences": incident.occurrences or 1,
        "detected_at": _iso(detected),
        "last_seen_at": _iso(incident.last_seen_at),
        "age_minutes": int((now - detected).total_seconds() // 60) if detected else None,
        "group_id": incident.group_id,
        "approval_id": incident.approval_id,
        "maintenance": incident.kind == MAINTENANCE_KIND,
        "headline": (incident.summary or "")[:240],
    }


async def _pending_approvals(session, open_incidents, now: dt.datetime) -> list[dict[str, Any]]:
    records = (
        await session.execute(
            select(ApprovalRecord)
            .where(ApprovalRecord.status.in_(PENDING_APPROVAL), ApprovalRecord.expires_at > now)
            .order_by(ApprovalRecord.expires_at.asc())
            .limit(_LISTED)
        )
    ).scalars()
    by_approval = {i.approval_id: i.incident_id for i in open_incidents if i.approval_id}
    out = []
    for a in records:
        target = a.target or {}
        expires = _aware(a.expires_at)
        out.append(
            {
                "approval_id": a.approval_id,
                "tool_id": a.tool_id,
                "server_id": target.get("instance"),
                "environment": target.get("environment"),
                "database": target.get("database"),
                "session_id": target.get("session_id"),
                "risk_level": (a.risk or {}).get("risk_level") or (a.risk or {}).get("level"),
                "requested_by": a.actor_subject_id,
                "dual_approval": bool(a.requires_dual_approval),
                "status": a.status,
                "created_at": _iso(a.created_at),
                "expires_at": _iso(expires),
                "expires_in_seconds": int((expires - now).total_seconds()) if expires else None,
                "incident_id": by_approval.get(a.approval_id),
            }
        )
    return out


def _source(conversation_id: str) -> str:
    prefix = (conversation_id or "").split(":", 1)[0]
    return {
        "triggered-investigation": "monitor",
        "scheduled-digest": "daily digest",
        "slack": "Slack",
        "teams": "Teams",
    }.get(prefix, "chat")


async def _investigations(session, now: dt.datetime, *, environment: str | None = None) -> dict[str, list]:
    stmt = select(InvestigationRecord).order_by(InvestigationRecord.updated_at.desc()).limit(40)
    if environment is not None:
        stmt = stmt.where(InvestigationRecord.environment == environment)
    records = list((await session.execute(stmt)).scalars())

    def item(r: InvestigationRecord) -> dict[str, Any]:
        problem = (r.problem or "").strip().splitlines()
        return {
            "investigation_id": r.investigation_id,
            "server_id": r.server_id,
            "environment": r.environment,
            "playbook_id": r.playbook_id,
            "status": r.status,
            "source": _source(r.conversation_id),
            "problem": (problem[0] if problem else "")[:200],
            "finding": (str((r.findings or [""])[0]) if r.findings else "")[:240],
            "created_at": _iso(r.created_at),
            "updated_at": _iso(r.updated_at),
        }

    def running(r: InvestigationRecord) -> bool:
        updated = _aware(r.updated_at)
        return r.status in ACTIVE_INVESTIGATION and updated is not None and now - updated <= ACTIVE_WITHIN

    def finished_or_stalled(r: InvestigationRecord) -> dict[str, Any]:
        entry = item(r)
        # Still "running" long after its last update: it never finished
        # (a restart mid-run, or a run that ended abnormally).
        entry["stalled"] = r.status in ACTIVE_INVESTIGATION
        return entry

    return {
        "active": [item(r) for r in records if running(r)],
        "recent": [finished_or_stalled(r) for r in records if not running(r)][:15],
    }


async def _executions(state, session, now: dt.datetime, *, environment: str | None = None) -> dict[str, Any]:
    since = now - dt.timedelta(hours=24)
    writes = {t.tool_id for t in state.tool_registry.all() if t.operation_type != OperationType.READ}
    scope = [AuditEventRecord.created_at >= since]
    if environment is not None:
        scope.append(AuditEventRecord.target["environment"].as_string() == environment)
    counts = Counter(
        {
            event_type: count
            for event_type, count in await session.execute(
                select(AuditEventRecord.event_type, func.count())
                .where(*scope)
                .group_by(AuditEventRecord.event_type)
            )
        }
    )
    records = (
        await session.execute(
            select(AuditEventRecord)
            .where(
                *scope,
                AuditEventRecord.event_type == "TOOL_CALL_EXECUTED",
                AuditEventRecord.tool_id.in_(writes),
            )
            .order_by(AuditEventRecord.created_at.desc())
            .limit(_LISTED)
        )
    ).scalars()
    autonomous_subject = state.autonomy.principal_subject_id if state.autonomy else None
    recent = []
    for e in records:
        target = e.target or {}
        by_numi = e.channel == AUTONOMOUS_CHANNEL or (
            autonomous_subject is not None and e.actor_subject_id == autonomous_subject
        )
        recent.append(
            {
                "at": _iso(e.created_at),
                "tool_id": e.tool_id,
                "server_id": target.get("instance"),
                "database": target.get("database"),
                "session_id": target.get("session_id"),
                "actor": "Numi" if by_numi else e.actor_subject_id,
                "by_numi": by_numi,
                # Numi acting with no human approval at all.
                "unattended": by_numi and not e.approval_id,
                "approval_id": e.approval_id,
                "result": e.execution_result,
                "duration_ms": e.duration_ms,
            }
        )
    return {
        "recent": recent,
        "last_24h": {
            "tool_calls": counts.get("TOOL_CALL_EXECUTED", 0),
            "denied": counts.get("TOOL_CALL_DENIED", 0),
            "failed": counts.get("TOOL_CALL_FAILED", 0),
            "unattended_actions": counts.get(AUTONOMOUS_EXECUTION, 0),
            "approvals_requested": counts.get("APPROVAL_REQUESTED", 0),
        },
    }


async def _activity(session, now: dt.datetime) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(IncidentEventRecord, IncidentRecord.server_id, IncidentRecord.kind)
        .join(IncidentRecord, IncidentRecord.incident_id == IncidentEventRecord.incident_id)
        .where(IncidentEventRecord.created_at >= now - dt.timedelta(hours=24))
        .order_by(IncidentEventRecord.created_at.desc())
        .limit(30)
    )
    return [
        {
            "at": _iso(event.created_at),
            "incident_id": event.incident_id,
            "server_id": server_id,
            "kind": kind,
            "event_type": event.event_type,
            "detail": event_detail(event.event_type, event.payload or {}, 200),
        }
        for event, server_id, kind in rows
    ]


async def _autonomy(state, session, now: dt.datetime) -> dict[str, Any]:
    config = state.autonomy
    if config is None:
        return {"configured": False}
    since = now - dt.timedelta(minutes=config.breaker_open_minutes)
    outcomes = await autonomy_events(session, AUTONOMOUS_ACTION_OUTCOME, since=since)
    failures = Counter(
        str((o.correlation_ids or {}).get("server_id", ""))
        for o in outcomes
        if o.execution_result in FAILED_OUTCOMES
    )
    return {
        "configured": True,
        "enabled": config.enabled,
        "max_level": config.max_level,
        "breakers_open": sorted(
            sid for sid, n in failures.items() if sid and n >= config.breaker_failure_threshold
        ),
    }


# --- helpers ---------------------------------------------------------------------------------


def event_detail(event_type: str, payload: dict, limit: int) -> str:
    """One readable line for a timeline event, rather than its raw payload."""
    text = ""
    if event_type == "DIAGNOSED":
        findings = payload.get("findings") or []
        text = f"Finding: {findings[0]}" if findings else ""
        if payload.get("status") and payload.get("status") != "ok":
            text = text or f"Investigation ended: {payload['status']}"
    elif event_type == "REMEDIATION_PROPOSED":
        text = str((payload.get("action") or {}).get("description") or "")
    elif event_type == "ACTION_EXECUTED":
        text = "Run by Numi with no approval needed" if payload.get("unattended") else "Run after approval"
    elif event_type in ("RECOVERED", "RESOLVED") and "quiet_probes" in payload:
        text = f"Quiet for {payload['quiet_probes']} probes in a row"
    elif event_type == "MAINTENANCE_PLANNED":
        items = payload.get("items") or []
        text = "; ".join(
            f"{str(i.get('action', '')).replace('_', ' ')} {i.get('table', '')}".strip() for i in items[:5]
        )
    elif event_type == "MAINTENANCE_ITEM":
        text = f"Item {payload.get('item', '?')}: {payload.get('status', '?')}"
    elif event_type == "MAINTENANCE_FINISHED":
        counts = payload.get("counts") or {}
        text = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
    elif isinstance(payload.get("reason"), str) and payload["reason"].isupper():
        text = payload["reason"].replace("_", " ").capitalize()
    text = text.strip()
    if text:
        return text if len(text) <= limit else text[: limit - 1] + "…"
    return _short(payload, limit)


def _short(payload: dict, limit: int) -> str:
    """A payload's gist for a timeline line: its summary, detail or reason if
    it has one, else compact JSON."""
    for key in ("summary", "detail", "reason", "message", "description"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:limit]
    if not payload:
        return ""
    text = json.dumps(payload, default=str, separators=(", ", ": "))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def _iso(value: dt.datetime | None) -> str | None:
    aware = _aware(value)
    return aware.isoformat() if aware else None


def _enum(value: Any) -> str:
    return str(getattr(value, "value", value))
