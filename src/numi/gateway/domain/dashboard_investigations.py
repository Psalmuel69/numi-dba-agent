"""The dashboard's Investigations page: the working behind every answer.

Chat replies carry only the result (summary, root cause, recommendation,
verification). Everything else is here: the question, the playbook, every
tool called and its outcome, the evidence, each draft conclusion that was
rejected and why, and the final conclusion. Recorded silently by the Agent
on the investigation's timeline (TOOL_CALLED, DRAFT_REJECTED, CONCLUDED,
ENDED_WITHOUT_CONCLUSION); investigations from before that are shown from
what the investigation itself stored (evidence lines, results, findings).
"""

from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict
from typing import Any

from sqlalchemy import or_, select

from numi.gateway.domain.dashboard import _iso, _source
from numi.gateway.domain.dashboard_pages import display_names
from numi.gateway.infrastructure.db.models import (
    IncidentRecord,
    InvestigationEventRecord,
    InvestigationRecord,
)

SOURCES = ("chat", "monitor", "alert", "daily digest")
_RUNNING = ("INVESTIGATING", "AWAITING_CLARIFICATION")
_DRAFT_NOTE = re.compile(
    r"^\(a draft conclusion(?P<what>.*?) was rejected(?: on review)?(?: — (?P<why>.*))?\)$"
)
_EVIDENCE_LINE = re.compile(r"^(?P<tool>database\.[a-z_]+)(?P<rest>[^:]*):\s*(?P<message>.*)$")
# "database.get_health: Completed." says nothing the checks table doesn't.
_BARE_COMPLETED = re.compile(r"^database\.[a-z_]+(?: \([a-z]+\))?: Completed\.$")
_MAX_ROWS = 20


def source_of(record: InvestigationRecord) -> str:
    source = _source(record.conversation_id)
    if source in ("Slack", "Teams"):
        return "chat"
    if source == "monitor" and not (record.problem or "").startswith("Numi's monitor detected"):
        return "alert"  # the alert webhook runs the same triggered investigation
    return source


async def investigation_list(
    state,
    session,
    *,
    now: dt.datetime,
    hours: int = 168,
    source: str | None = None,
    status: str | None = None,
    environment: str | None = None,
    q: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    clauses = [InvestigationRecord.updated_at >= now - dt.timedelta(hours=hours)]
    if environment:
        clauses.append(InvestigationRecord.environment == environment)
    if status == "running":
        clauses.append(InvestigationRecord.status.in_(_RUNNING))
    elif status == "concluded":
        clauses.append(InvestigationRecord.status.like("CONCLUDED%"))
    if q:
        like = f"%{q.strip()}%"
        clauses.append(
            or_(
                InvestigationRecord.problem.ilike(like),
                InvestigationRecord.server_id.ilike(like),
                InvestigationRecord.investigation_id.ilike(like),
            )
        )
    stmt = select(InvestigationRecord).where(*clauses).order_by(InvestigationRecord.updated_at.desc())
    records = [r for r in (await session.execute(stmt.limit(2000))).scalars()]
    if source:
        records = [r for r in records if source_of(r) == source]
    total = len(records)
    start = (max(page, 1) - 1) * page_size
    shown = records[start : start + page_size]
    events = await _events(session, [r.investigation_id for r in shown])
    names = await display_names(state, [r.user_subject_id for r in shown])
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [_summary_item(r, events.get(r.investigation_id, []), names) for r in shown],
    }


async def investigation_detail(state, session, investigation_id: str) -> dict[str, Any] | None:
    record = await session.get(InvestigationRecord, investigation_id)
    if record is None:
        return None
    events = (await _events(session, [investigation_id])).get(investigation_id, [])
    names = await display_names(state, [record.user_subject_id])
    incident = (
        await session.execute(
            select(IncidentRecord.incident_id)
            .where(IncidentRecord.investigation_id == investigation_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    target = record.target or {}
    concluded = next((e.payload for e in reversed(events) if e.event_type == "CONCLUDED"), None)
    ended = next((e.payload for e in reversed(events) if e.event_type == "ENDED_WITHOUT_CONCLUSION"), None)
    asked = _asked(events)
    # Numi's own reading of the question (without any context appended to
    # it), shown when it differs from the DBA's words.
    reading = (record.problem or "").split("\n\n", 1)[0].strip()
    return {
        **_summary_item(record, events, names),
        "problem": asked or record.problem or "",
        "understood_as": reading if asked and reading and reading != asked.strip() else None,
        "database": target.get("database"),
        "incident_id": incident,
        "conclusion": _conclusion(record, concluded),
        "ended_without_conclusion": ended,
        "tools": _tools(record, events),
        "drafts": _drafts(record, events),
        "evidence": [
            e
            for e in (record.evidence or [])
            if isinstance(e, str) and not e.startswith("(") and not _BARE_COMPLETED.match(e)
        ],
    }


# --- pieces ----------------------------------------------------------------------------------


async def _events(session, ids: list[str]) -> dict[str, list[InvestigationEventRecord]]:
    by_id: dict[str, list[InvestigationEventRecord]] = defaultdict(list)
    if not ids:
        return by_id
    rows = await session.execute(
        select(InvestigationEventRecord)
        .where(InvestigationEventRecord.investigation_id.in_(ids))
        .order_by(InvestigationEventRecord.created_at)
    )
    for e in rows.scalars():
        by_id[e.investigation_id].append(e)
    return by_id


def _asked(events) -> str | None:
    """The DBA's own words (recorded by the Agent for chat investigations)."""
    return next(
        ((e.payload or {}).get("message") for e in events if e.event_type == "ASKED"), None
    )


def _summary_item(r: InvestigationRecord, events, names: dict[str, str]) -> dict[str, Any]:
    tools = [e for e in events if e.event_type == "TOOL_CALLED"]
    if tools:
        checks = len(tools)
        failed = sum(1 for e in tools if (e.payload or {}).get("status") not in ("EXECUTED", None))
    else:
        lines = [e for e in (r.evidence or []) if isinstance(e, str) and _EVIDENCE_LINE.match(e)]
        checks = len(lines)
        failed = sum(1 for e in lines if not e.rstrip().endswith("Completed.") and "Completed." not in e)
    drafts = sum(1 for e in events if e.event_type == "DRAFT_REJECTED") or sum(
        1 for e in (r.evidence or []) if isinstance(e, str) and e.startswith("(a draft conclusion")
    )
    concluded = next((e.payload for e in reversed(events) if e.event_type == "CONCLUDED"), None)
    headline = (concluded or {}).get("summary") or (str(r.findings[-1]) if r.findings else "")
    problem = (_asked(events) or r.problem or "").strip().splitlines()
    return {
        "investigation_id": r.investigation_id,
        "source": source_of(r),
        "user": names.get(r.user_subject_id, r.user_subject_id),
        "server_id": r.server_id,
        "environment": r.environment,
        "playbook_id": r.playbook_id,
        "status": r.status,
        "problem_line": (problem[0] if problem else "")[:240],
        "conclusion_line": headline[:300],
        "checks": checks,
        "failed_checks": failed,
        "drafts_rejected": drafts,
        "created_at": _iso(r.created_at),
        "updated_at": _iso(r.updated_at),
    }


def _conclusion(r: InvestigationRecord, concluded: dict | None) -> dict[str, Any] | None:
    if concluded:
        return {
            k: concluded.get(k)
            for k in ("summary", "root_cause", "confidence", "recommendation", "verification")
        }
    if r.findings or r.recommendations:
        return {
            "summary": None,
            "root_cause": str(r.findings[-1]) if r.findings else None,
            "confidence": None,
            "recommendation": str(r.recommendations[-1]) if r.recommendations else None,
            "verification": None,
        }
    return None


def _result_sample(result: dict) -> dict[str, Any]:
    rows = result.get("rows") if isinstance(result, dict) else None
    rows = rows if isinstance(rows, list) else []
    return {
        "columns": (result or {}).get("columns")
        or (list(rows[0]) if rows and isinstance(rows[0], dict) else []),
        "rows": rows[:_MAX_ROWS],
        "row_count": (result or {}).get("row_count", len(rows)),
        "truncated": len(rows) > _MAX_ROWS or bool((result or {}).get("truncated")),
    }


def _tools(r: InvestigationRecord, events) -> list[dict[str, Any]]:
    """Each tool call in order, with its outcome and (for those that
    returned rows) a sample of the result."""
    results: dict[str, list[dict]] = defaultdict(list)
    for a in r.actions or []:
        if isinstance(a, dict) and a.get("tool_id"):
            results[str(a["tool_id"])].append(a.get("result") or {})
    taken: dict[str, int] = defaultdict(int)

    def result_for(tool_id: str, ok: bool) -> dict | None:
        if not ok or taken[tool_id] >= len(results[tool_id]):
            return None
        taken[tool_id] += 1
        return _result_sample(results[tool_id][taken[tool_id] - 1])

    calls = [e for e in events if e.event_type == "TOOL_CALLED"]
    if calls:
        out = []
        for e in calls:
            p = e.payload or {}
            ok = p.get("status") == "EXECUTED"
            # A re-check after an approved action keeps no result of its own.
            stored = ok and not p.get("recheck")
            out.append(
                {
                    "at": _iso(e.created_at),
                    "tool_id": p.get("tool_id"),
                    "server_id": p.get("server_id"),
                    "database": p.get("database"),
                    "status": p.get("status"),
                    "failure_code": p.get("failure_code"),
                    "message": p.get("message"),
                    "row_count": p.get("row_count"),
                    "duration_ms": p.get("duration_ms"),
                    "reason": p.get("reason"),
                    "recheck": bool(p.get("recheck")),
                    "result": result_for(str(p.get("tool_id")), stored),
                }
            )
        return out
    # Recorded before tool calls had their own events: the evidence lines.
    out = []
    for line in r.evidence or []:
        m = _EVIDENCE_LINE.match(line) if isinstance(line, str) else None
        if not m:
            continue
        message = m.group("message").strip()
        ok = message.startswith("Completed")
        rest = m.group("rest")
        status = "EXECUTED" if ok else ("NOT_AVAILABLE" if "not available" in rest else "FAILED")
        out.append(
            {
                "at": None,
                "tool_id": m.group("tool"),
                "server_id": r.server_id,
                "database": (r.target or {}).get("database"),
                "status": status,
                "failure_code": None,
                "message": message,
                "row_count": None,
                "duration_ms": None,
                "reason": None,
                "recheck": "re-check" in rest,
                "result": result_for(m.group("tool"), ok and "re-check" not in rest),
            }
        )
    return out


def _drafts(r: InvestigationRecord, events) -> list[dict[str, Any]]:
    recorded = [e for e in events if e.event_type == "DRAFT_REJECTED"]
    if recorded:
        return [{"at": _iso(e.created_at), **(e.payload or {})} for e in recorded]
    out = []
    for line in r.evidence or []:
        m = _DRAFT_NOTE.match(line) if isinstance(line, str) else None
        if m:
            what = (m.group("what") or "").strip()
            out.append(
                {
                    "at": None,
                    "check": "review"
                    if "on review" in line
                    else "grounding"
                    if "naming" in what
                    else "check",
                    "reason": (m.group("why") or what or "Rejected").strip(),
                    "summary": None,
                    "root_cause": None,
                    "recommendation": None,
                }
            )
    return out
