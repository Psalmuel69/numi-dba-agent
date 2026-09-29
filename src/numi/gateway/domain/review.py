"""The weekly operational review's data (Stage 5 / M5.4).

What's open and how old, what keeps coming back, what is waiting on a
human, how maintenance went, the design brief's success measures, and a
compact per-playbook rollup the Agent hands to an LLM for improvement
proposals (never applied automatically). Read-only: computed from records
the Gateway already keeps, and nothing here changes any state.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from typing import Any

from sqlalchemy import select

from numi.gateway.infrastructure.db.models import (
    ApprovalRecord,
    InvestigationRecord,
    LlmDecisionEventRecord,
)

MAINTENANCE_KIND = "MAINTENANCE_DUE"
# The Agent marks an incident recurring at 3 sightings of its fingerprint in
# 7 days (agent.autonomy); the review lists the same ones.
RECURRING_THRESHOLD = 3
FEEDBACK_EVENT = "DIAGNOSIS_FEEDBACK"
ESCALATED_EVENT = "ESCALATED"
# Refusals that mean "policy doesn't allow this", as opposed to autonomy
# limits, preconditions or a busy dependency (reported as autonomy_denials).
POLICY_VIOLATION_CODES = frozenset(
    {
        "POLICY_DENIED",
        "UNAUTHORIZED",
        "SECURITY_BLOCKED",
        "SEPARATION_OF_DUTIES_VIOLATION",
        "CHANGE_TICKET_REQUIRED",
    }
)
_PRIORITY_ORDER = {"P1": 0, "P2": 1, "P3": 2, "P4": 3}
_MAX_LISTED = 25


async def build_review(
    state,
    session,
    *,
    since: dt.datetime,
    now: dt.datetime,
    autonomous_executions: int,
    autonomous_denials: list,
) -> dict[str, Any]:
    store = state.incident_store
    window = await store.list_incidents(since=since, limit=5000)
    open_now = await store.list_incidents(open_only=True, limit=1000)
    events = await store.events_since(since=since, event_types=[FEEDBACK_EVENT, ESCALATED_EVENT])
    incidents = [i for i in window if i.kind != MAINTENANCE_KIND]
    tasks = {i.incident_id: i for i in [*window, *open_now] if i.kind == MAINTENANCE_KIND}
    feedback = latest_feedback(events)
    escalated = {e.incident_id for e in events if e.event_type == ESCALATED_EVENT}
    return {
        "window_days": max(1, round((now - since).total_seconds() / 86400)),
        "generated_at": now.isoformat(),
        "open_incidents": open_incidents([i for i in open_now if i.kind != MAINTENANCE_KIND], now),
        "recurring": recurring(incidents),
        "outstanding_approvals": await outstanding_approvals(session, open_now, now),
        "maintenance": maintenance(list(tasks.values())),
        "rates": rates(incidents, escalated, feedback, autonomous_executions, autonomous_denials),
        "playbooks": await playbooks(session, incidents, escalated, feedback, events),
    }


def latest_feedback(events) -> dict[str, str]:
    """incident_id -> "right" | "wrong": the latest DBA verdict wins."""
    verdicts: dict[str, str] = {}
    for e in events:
        if e.event_type == FEEDBACK_EVENT and (e.payload or {}).get("verdict") in ("right", "wrong"):
            verdicts[e.incident_id] = e.payload["verdict"]
    return verdicts


def open_incidents(open_now, now: dt.datetime) -> dict[str, Any]:
    ordered = sorted(
        open_now,
        key=lambda i: (_PRIORITY_ORDER.get(i.priority or "", 9), _aware(i.detected_at) or now),
    )
    return {
        "by_priority": dict(Counter(i.priority or "unprioritised" for i in open_now)),
        "items": [
            {
                "incident_id": i.incident_id,
                "server_id": i.server_id,
                "kind": i.kind,
                "priority": i.priority,
                "state": i.state,
                "title": i.title,
                "age_hours": _hours(now, i.detected_at),
                "occurrences": i.occurrences or 1,
            }
            for i in ordered[:_MAX_LISTED]
        ],
    }


def recurring(incidents) -> list[dict[str, Any]]:
    groups: dict[str, list] = defaultdict(list)
    for i in incidents:
        if i.fingerprint:
            groups[i.fingerprint].append(i)
    out = []
    for fingerprint, members in groups.items():
        if len(members) < RECURRING_THRESHOLD:
            continue
        states = Counter(m.state for m in members)
        out.append(
            {
                "fingerprint": fingerprint,
                "server_id": members[0].server_id,
                "kind": members[0].kind,
                "count": len(members),
                "resolved_by_numi": states.get("RESOLVED", 0),
                "recovered_on_their_own": states.get("RECOVERED", 0),
                "escalated": states.get("ESCALATED", 0),
                "last_detected": max(
                    (t for t in (_aware(m.detected_at) for m in members) if t is not None),
                    default=None,
                ),
            }
        )
    for r in out:
        r["last_detected"] = r["last_detected"].isoformat() if r["last_detected"] else None
    return sorted(out, key=lambda r: -r["count"])[:_MAX_LISTED]


async def outstanding_approvals(session, open_now, now: dt.datetime) -> dict[str, Any]:
    stmt = (
        select(ApprovalRecord)
        .where(
            ApprovalRecord.status.in_(("PENDING", "AWAITING_SECOND_APPROVAL")),
            ApprovalRecord.expires_at > now,
        )
        .order_by(ApprovalRecord.created_at.asc())
        .limit(_MAX_LISTED)
    )
    pending = list((await session.execute(stmt)).scalars().all())
    return {
        "pending_cards": [
            {
                "approval_id": a.approval_id,
                "tool_id": a.tool_id,
                "server_id": (a.target or {}).get("instance"),
                "database": (a.target or {}).get("database"),
                "status": a.status,
                "age_minutes": round((now - (_aware(a.created_at) or now)).total_seconds() / 60),
            }
            for a in pending
        ],
        "incidents_awaiting_approval": [
            i.incident_id for i in open_now if i.state == "AWAITING_APPROVAL"
        ],
    }


def maintenance(tasks) -> dict[str, Any]:
    totals: Counter = Counter()
    servers = []
    for task in sorted(tasks, key=lambda t: t.server_id or ""):
        items = (task.evidence or {}).get("items") or []
        counts = Counter(str(i.get("status")) for i in items)
        totals.update(counts)
        servers.append({"server_id": task.server_id, "state": task.state, "items": dict(counts)})
    planned = sum(totals.values())
    return {
        "planned": planned,
        "done": totals.get("done", 0),
        "compliance": round(
            (totals.get("done", 0) + totals.get("not_needed", 0)) / planned, 3
        )
        if planned
        else None,
        "by_status": dict(totals),
        "servers": servers,
    }


def rates(incidents, escalated, feedback, executions: int, denials: list) -> dict[str, Any]:
    """The brief's §9 measures that aren't already in /autonomy/status."""
    n = len(incidents)
    ids = {i.incident_id for i in incidents}
    fingerprints = {i.fingerprint for i in incidents if i.fingerprint}
    escalated_here = escalated & ids
    human = escalated_here | {i.incident_id for i in incidents if i.approval_id}
    judged = {k: v for k, v in feedback.items() if k in ids}
    right = sum(1 for v in judged.values() if v == "right")
    violations = sum(1 for d in denials if d.error_code in POLICY_VIOLATION_CODES)
    attempts = executions + len(denials)
    return {
        "incidents": n,
        # Share of incidents that were a repeat of one already seen in the window.
        "repeat_incident_rate": _rate(n - len(fingerprints), n) if fingerprints else None,
        # Needed a person: escalated to a DBA, or an action waited on an approval.
        "human_intervention_rate": _rate(len(human), n),
        "escalation_rate": _rate(len(escalated_here), n),
        # Numi's own attempts refused as against policy (limits and
        # preconditions are counted separately, under autonomy_denials).
        "policy_violation_rate": _rate(violations, attempts),
        "policy_violations": violations,
        # DBA feedback: /incident <id> diagnosis-right | diagnosis-wrong.
        "root_cause_accuracy": _rate(right, len(judged)),
        "diagnoses_judged": len(judged),
        "diagnoses_right": right,
    }


async def playbooks(session, incidents, escalated, feedback, events) -> list[dict[str, Any]]:
    """Per playbook: how its incidents went — the input for improvement
    proposals. Small by design (no raw evidence or DBA text)."""
    investigated = {i.incident_id: i.investigation_id for i in incidents if i.investigation_id}
    playbook_of: dict[str, str] = {}
    rejections: dict[str, Counter] = defaultdict(Counter)
    if investigated:
        inv_ids = list(set(investigated.values()))
        rows = await session.execute(
            select(InvestigationRecord.investigation_id, InvestigationRecord.playbook_id).where(
                InvestigationRecord.investigation_id.in_(inv_ids)
            )
        )
        playbook_of = {inv: (pb or "freeform") for inv, pb in rows.all()}
        decisions = await session.execute(
            select(LlmDecisionEventRecord.investigation_id, LlmDecisionEventRecord.event_type).where(
                LlmDecisionEventRecord.investigation_id.in_(inv_ids)
            )
        )
        for inv, event_type in decisions.all():
            if event_type.startswith("conclusion_rejected_"):
                rejections[inv][event_type.removeprefix("conclusion_rejected_")] += 1
    reasons: dict[str, Counter] = defaultdict(Counter)
    for e in events:
        if e.event_type == ESCALATED_EVENT and (e.payload or {}).get("reason"):
            reasons[e.incident_id][e.payload["reason"]] += 1

    stats: dict[str, dict[str, Any]] = {}
    for i in incidents:
        inv = investigated.get(i.incident_id)
        key = playbook_of.get(inv, "freeform") if inv else "not investigated"
        s = stats.setdefault(
            key,
            {
                "playbook": key,
                "incidents": 0,
                "kinds": Counter(),
                "resolved": 0,
                "recovered": 0,
                "escalated": 0,
                "false_positives": 0,
                "diagnosis_right": 0,
                "diagnosis_wrong": 0,
                "rejected_conclusions": Counter(),
                "escalation_reasons": Counter(),
            },
        )
        s["incidents"] += 1
        s["kinds"][i.kind] += 1
        s["resolved"] += i.state == "RESOLVED"
        s["recovered"] += i.state == "RECOVERED"
        s["escalated"] += i.incident_id in escalated
        s["false_positives"] += bool(i.false_positive)
        verdict = feedback.get(i.incident_id)
        if verdict:
            s[f"diagnosis_{verdict}"] += 1
        if inv:
            s["rejected_conclusions"].update(rejections.get(inv, Counter()))
        s["escalation_reasons"].update(reasons.get(i.incident_id, Counter()))
    out = []
    for s in sorted(stats.values(), key=lambda s: -s["incidents"]):
        out.append(
            {
                **s,
                "kinds": dict(s["kinds"].most_common(3)),
                "rejected_conclusions": dict(s["rejected_conclusions"]),
                "escalation_reasons": dict(s["escalation_reasons"].most_common(3)),
            }
        )
    return out


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def _hours(now: dt.datetime, then: dt.datetime | None) -> float | None:
    then = _aware(then)
    return round((now - then).total_seconds() / 3600, 1) if then else None
