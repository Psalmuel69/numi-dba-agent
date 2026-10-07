"""The dashboard's Audit Explorer (§10): the audit trail, filtered, paged,
exported, and one action's whole chain.

Read-only. Rows come from the append-only audit log (gateway.domain.audit);
whether they are intact comes from the hash chain (gateway.domain.audit_chain).
"Routine reads" are read-only tool calls that succeeded, and every read by
Numi's own monitor whatever its outcome (a failing probe becomes an incident
of its own): hidden by default, because they are nearly every row. A person's
refused or failed read still shows.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, func, not_, or_, select

from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.tool import OperationType
from numi.gateway.domain.dashboard import _iso, environments_of
from numi.gateway.domain.dashboard_pages import display_names
from numi.gateway.infrastructure.db.models import ApprovalRecord, AuditEventRecord

EXECUTED = "TOOL_CALL_EXECUTED"
OUTCOME_EVENT = "AUTONOMOUS_ACTION_OUTCOME"
OUTCOMES = {
    "executed": [EXECUTED, "AUTONOMOUS_EXECUTION"],
    "failed": ["TOOL_CALL_FAILED"],
    "refused": ["TOOL_CALL_DENIED"],
    "requested": ["APPROVAL_REQUESTED"],
    "approved": ["APPROVAL_APPROVED"],
    "rejected": ["APPROVAL_REJECTED"],
    "verified": [OUTCOME_EVENT],
}
EXPORT_LIMIT = 100_000
_TOOLS = {
    "database.kill_session": "End session",
    "database.cancel_query": "Cancel query",
    "database.update_statistics": "Update statistics",
    "database.rebuild_index": "Rebuild index",
    "database.create_index": "Create index",
    "database.modify_configuration": "Change a setting",
    "database.restart_instance": "Restart instance",
    "database.failover": "Fail over",
}
_EVENTS = {
    "TOOL_CALL_DENIED": "Refused",
    "TOOL_CALL_FAILED": "Failed",
    "APPROVAL_REQUESTED": "Approval requested",
    "APPROVAL_APPROVED": "Approved",
    "APPROVAL_REJECTED": "Rejected",
    "AUTONOMOUS_EXECUTION": "Numi acted",
}


@dataclass
class AuditFilters:
    q: str | None = None
    user: str | None = None
    environment: str | None = None
    risk: str | None = None
    channel: str | None = None
    outcome: str | None = None
    include_reads: bool = False
    since: dt.datetime | None = None
    until: dt.datetime | None = None


def tool_label(tool_id: str) -> str:
    if tool_id in _TOOLS:
        return _TOOLS[tool_id]
    name = tool_id.removeprefix("database.").replace("_", " ")
    return name[:1].upper() + name[1:]


def action_label(event_type: str, tool_id: str, result: str = "") -> str:
    if event_type == OUTCOME_EVENT:
        return f"Verification of {tool_label(tool_id).lower()}" if tool_id else "Verification"
    if event_type == EXECUTED:
        return tool_label(tool_id)
    prefix = _EVENTS.get(event_type)
    if prefix and tool_id:
        return f"{prefix}: {tool_label(tool_id).lower()}"
    words = event_type.replace("_", " ").lower()
    return words[:1].upper() + words[1:]


def _read_tools(state) -> list[str]:
    return [t.tool_id for t in state.tool_registry.all() if t.operation_type == OperationType.READ]


async def _clauses(state, f: AuditFilters) -> list:
    clauses: list = []
    if not f.include_reads:
        clauses.append(
            not_(
                and_(
                    AuditEventRecord.tool_id.in_(_read_tools(state)),
                    or_(
                        AuditEventRecord.event_type == EXECUTED,
                        AuditEventRecord.channel == AUTONOMOUS_CHANNEL,
                    ),
                )
            )
        )
    if f.since is not None:
        clauses.append(AuditEventRecord.created_at >= f.since)
    if f.until is not None:
        clauses.append(AuditEventRecord.created_at < f.until)
    if f.environment:
        clauses.append(AuditEventRecord.target["environment"].as_string() == f.environment)
    if f.channel:
        clauses.append(AuditEventRecord.channel == ("" if f.channel == "none" else f.channel))
    if f.outcome and f.outcome in OUTCOMES:
        clauses.append(AuditEventRecord.event_type.in_(OUTCOMES[f.outcome]))
    if f.risk:
        approvals_at_risk = select(ApprovalRecord.approval_id).where(
            ApprovalRecord.risk["risk_level"].as_string() == f.risk
        )
        clauses.append(
            or_(
                AuditEventRecord.risk["risk_level"].as_string() == f.risk,
                AuditEventRecord.approval_id.in_(approvals_at_risk),
            )
        )
    if f.q:
        like = f"%{f.q.strip()}%"
        clauses.append(
            or_(
                AuditEventRecord.tool_id.ilike(like),
                AuditEventRecord.event_type.ilike(like),
                AuditEventRecord.target["instance"].as_string().ilike(like),
                AuditEventRecord.target["database"].as_string().ilike(like),
                AuditEventRecord.audit_event_id.ilike(like),
                AuditEventRecord.approval_id.ilike(like),
            )
        )
    return clauses


async def _user_clause(state, session, f: AuditFilters, clauses: list) -> bool:
    """Filter by a person's name or id. Returns False when nobody matches."""
    if not f.user:
        return True
    needle = f.user.strip().lower()
    subjects = [
        s
        for (s,) in await session.execute(
            select(AuditEventRecord.actor_subject_id)
            .where(*clauses)
            .group_by(AuditEventRecord.actor_subject_id)
        )
        if s
    ]
    names = await display_names(state, subjects)
    matching = [s for s in subjects if needle in s.lower() or needle in names.get(s, "").lower()]
    if not matching:
        return False
    clauses.append(AuditEventRecord.actor_subject_id.in_(matching))
    return True


async def _rows(state, session, records: list[AuditEventRecord]) -> list[dict[str, Any]]:
    """Table rows: names, labels, risk (an approval decision carries its
    approval's), and verification (the outcome recorded for that request)."""
    approval_ids = {r.approval_id for r in records if r.approval_id}
    approvals: dict[str, ApprovalRecord] = {}
    if approval_ids:
        approvals = {
            a.approval_id: a
            for a in (
                await session.execute(
                    select(ApprovalRecord).where(ApprovalRecord.approval_id.in_(approval_ids))
                )
            ).scalars()
        }
    request_ids = {
        (r.correlation_ids or {}).get("request_id")
        for r in records
        if r.event_type == EXECUTED and (r.correlation_ids or {}).get("request_id")
    }
    verified: dict[str, str] = {}
    if request_ids:
        for o in (
            await session.execute(
                select(AuditEventRecord).where(
                    AuditEventRecord.event_type == OUTCOME_EVENT,
                    AuditEventRecord.created_at >= min(r.created_at for r in records) - dt.timedelta(days=1),
                )
            )
        ).scalars():
            rid = (o.correlation_ids or {}).get("request_id")
            if rid and rid in request_ids:
                verified[str(rid)] = o.execution_result
    names = await display_names(state, [r.actor_subject_id for r in records])
    envs = environments_of(state)
    out = []
    for r in records:
        target = r.target or {}
        approval = approvals.get(r.approval_id or "")
        risk = (r.risk or {}).get("risk_level") or (
            (approval.risk or {}).get("risk_level") if approval else None
        )
        environment = target.get("environment") or (
            (approval.target or {}).get("environment") if approval else None
        )
        # An outcome row names its server only among its correlation ids.
        server = (
            target.get("instance")
            or ((approval.target or {}).get("instance") if approval else None)
            or (r.correlation_ids or {}).get("server_id")
            or None
        )
        environment = environment or envs.get(server or "")
        database = target.get("database") or ((approval.target or {}).get("database") if approval else None)
        request_id = (r.correlation_ids or {}).get("request_id")
        if r.event_type == EXECUTED:
            execution = "EXECUTED"
        elif r.event_type == "TOOL_CALL_FAILED":
            execution = "FAILED"
        elif r.event_type == "TOOL_CALL_DENIED":
            execution = "DATABASE_OFFLINE" if r.error_code == "DATABASE_OFFLINE" else "REFUSED"
        else:
            execution = None
        out.append(
            {
                "audit_event_id": r.audit_event_id,
                "at": _iso(r.created_at),
                "user": names.get(r.actor_subject_id, r.actor_subject_id),
                "subject_id": r.actor_subject_id,
                "channel": r.channel or None,
                "event_type": r.event_type,
                "tool_id": r.tool_id,
                "action": action_label(r.event_type, r.tool_id, r.execution_result),
                "server_id": server,
                "database": database,
                "session_id": target.get("session_id"),
                "environment": environment,
                "risk_level": risk,
                "policy": r.policy_decision or None,
                "execution": execution,
                "error_code": r.error_code,
                "verification": r.execution_result
                if r.event_type == OUTCOME_EVENT
                else verified.get(request_id or ""),
                "approval_id": r.approval_id,
                "request_id": request_id,
                "incident_id": (r.correlation_ids or {}).get("incident_id") or None,
                "investigation_id": (r.correlation_ids or {}).get("investigation_id") or None,
                "duration_ms": r.duration_ms,
                "seq": r.seq,
                "sealed": r.row_hash is not None,
            }
        )
    return out


async def audit_page(
    state, session, f: AuditFilters, *, page: int = 1, page_size: int = 50
) -> dict[str, Any]:
    clauses = await _clauses(state, f)
    if not await _user_clause(state, session, f, clauses):
        return {"total": 0, "page": page, "page_size": page_size, "items": []}
    total = (
        await session.execute(select(func.count()).select_from(AuditEventRecord).where(*clauses))
    ).scalar_one()
    records = list(
        (
            await session.execute(
                select(AuditEventRecord)
                .where(*clauses)
                .order_by(AuditEventRecord.created_at.desc(), AuditEventRecord.audit_event_id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars()
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": await _rows(state, session, records),
    }


async def audit_facets(state, session, *, now: dt.datetime) -> dict[str, Any]:
    """What the filter dropdowns offer: the last 30 days' users and channels."""
    since = now - dt.timedelta(days=30)
    subjects = [
        s
        for (s,) in await session.execute(
            select(AuditEventRecord.actor_subject_id)
            .where(AuditEventRecord.created_at >= since)
            .group_by(AuditEventRecord.actor_subject_id)
        )
        if s
    ]
    channels = [
        c
        for (c,) in await session.execute(
            select(AuditEventRecord.channel)
            .where(AuditEventRecord.created_at >= since)
            .group_by(AuditEventRecord.channel)
        )
    ]
    names = await display_names(state, subjects)
    return {
        "users": sorted(
            ({"subject_id": s, "name": names.get(s, s)} for s in subjects), key=lambda u: u["name"].lower()
        ),
        "channels": sorted({c or "none" for c in channels}),
        "environments": sorted(
            {str(getattr(s.environment, "value", s.environment)) for s in state.server_registry.all()}
        ),
        "risk_levels": ["LOW", "MEDIUM", "HIGH", "CRITICAL"],
        "outcomes": list(OUTCOMES),
    }


async def audit_detail(state, session, audit_event_id: str) -> dict[str, Any] | None:
    """One event and the whole chain it belongs to: the same request, the
    same approval, and the outcome Numi recorded for it."""
    record = await session.get(AuditEventRecord, audit_event_id)
    if record is None:
        return None
    ids = record.correlation_ids or {}
    request_id = ids.get("request_id")
    links = [AuditEventRecord.audit_event_id == audit_event_id]
    if record.approval_id:
        links.append(AuditEventRecord.approval_id == record.approval_id)
    window = [
        AuditEventRecord.created_at >= record.created_at - dt.timedelta(days=2),
        AuditEventRecord.created_at <= record.created_at + dt.timedelta(days=2),
    ]
    related = list((await session.execute(select(AuditEventRecord).where(or_(*links), *window))).scalars())
    if request_id:
        for candidate in (await session.execute(select(AuditEventRecord).where(*window))).scalars():
            if (candidate.correlation_ids or {}).get("request_id") == request_id and candidate not in related:
                related.append(candidate)
    related.sort(key=lambda r: (r.created_at, r.audit_event_id))
    approval = await session.get(ApprovalRecord, record.approval_id) if record.approval_id else None
    approval_view = None
    if approval is not None:
        names = await display_names(
            state, [approval.actor_subject_id, approval.approver_1_subject_id, approval.approver_2_subject_id]
        )
        approval_view = {
            "approval_id": approval.approval_id,
            "status": approval.status,
            "requested_by": names.get(approval.actor_subject_id, approval.actor_subject_id),
            "approvers": [
                names.get(s, s) for s in (approval.approver_1_subject_id, approval.approver_2_subject_id) if s
            ],
            "dual_approval": bool(approval.requires_dual_approval),
            "risk": approval.risk or {},
            "policy": approval.policy or {},
            "created_at": _iso(approval.created_at),
            "expires_at": _iso(approval.expires_at),
            "decided_at": _iso(approval.decided_at),
        }
    [row] = await _rows(state, session, [record])
    return {
        "event": row
        | {
            "risk": record.risk or {},
            "arguments_hash": record.arguments_hash,
            "identity_provider": record.identity_provider,
            "agent_version": record.agent_version,
            "prev_hash": record.prev_hash,
            "row_hash": record.row_hash,
            "correlation_ids": ids,
        },
        "chain": await _rows(state, session, related),
        "approval": approval_view,
    }


CSV_COLUMNS = (
    "at",
    "user",
    "subject_id",
    "channel",
    "action",
    "event_type",
    "tool_id",
    "server_id",
    "database",
    "environment",
    "risk_level",
    "policy",
    "execution",
    "verification",
    "approval_id",
    "request_id",
    "incident_id",
    "audit_event_id",
    "seq",
)


async def audit_csv(state, session_factory, f: AuditFilters) -> AsyncIterator[str]:
    """The filtered view as CSV, newest first, at most EXPORT_LIMIT rows."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    yield buffer.getvalue()
    async with session_factory() as session:
        clauses = await _clauses(state, f)
        if not await _user_clause(state, session, f, clauses):
            return
        offset = 0
        while offset < EXPORT_LIMIT:
            records = list(
                (
                    await session.execute(
                        select(AuditEventRecord)
                        .where(*clauses)
                        .order_by(AuditEventRecord.created_at.desc(), AuditEventRecord.audit_event_id.desc())
                        .offset(offset)
                        .limit(1000)
                    )
                ).scalars()
            )
            if not records:
                return
            buffer.seek(0)
            buffer.truncate()
            for row in await _rows(state, session, records):
                writer.writerow(["" if row.get(c) is None else row.get(c) for c in CSV_COLUMNS])
            yield buffer.getvalue()
            offset += len(records)
