"""Slack status commands for the monitor: `/incidents` and `/incident <id>`.

Views over the Gateway's incident store, plus a DBA's own say on one
incident: a verdict, a false-positive flag, or closing it by hand.
"""

from __future__ import annotations

import datetime as dt

from numi.agent.autonomy.incidents import evidence_lines
from numi.agent.autonomy.priority import rank
from numi.common.models.incident import (
    IncidentEventCreateRequest,
    IncidentState,
    IncidentStateConflict,
    IncidentUpdateRequest,
    IncidentView,
)

_EVENT_LABELS = {
    "DETECTED": "Detected",
    "SEVERITY_RAISED": "Severity raised",
    "NEW_BLOCKER": "Another session became the blocker",
    "RECOVERED": "Recovered on its own",
    "CLOSED_BY_USER": "Closed by a DBA",
    "CLOSED_UNWATCHED": "Closed: server no longer watched",
}

# What `/incident <id> <word>` accepts for closing an incident.
CLOSE_WORDS = frozenset({"close", "closed", "resolve", "resolved", "dismiss"})


async def incidents_command(tool_client) -> str:
    open_incidents = await tool_client.list_incidents(open_only=True, limit=50)
    recent = await tool_client.list_incidents(open_only=False, limit=10)
    closed = [i for i in recent if not i.is_open][:5]
    if not open_incidents and not closed:
        return (
            "No incidents recorded. If monitoring is on, Numi opens one here as soon "
            "as a check finds a problem."
        )
    open_incidents = sorted(
        open_incidents,
        key=lambda i: (rank(i.priority), -(i.detected_at.timestamp() if i.detected_at else 0)),
    )
    lines: list[str] = []
    if open_incidents:
        lines.append(f"**Open incidents ({len(open_incidents)})**, most urgent first")
        lines.extend(f"• {_line(i)}" for i in open_incidents)
    else:
        lines.append("**No open incidents.**")
    if closed:
        lines.append("")
        lines.append("**Recently closed**")
        lines.extend(f"• {_line(i)}" for i in closed)
    lines.append("")
    lines.append("Details and timeline: `/incident <id>`")
    return "\n".join(lines)


async def incident_detail_command(tool_client, incident_id: str) -> str:
    incident = await tool_client.get_incident(incident_id)
    if incident is None or not incident.kind:
        return f"No incident `{incident_id}` found. `/incidents` lists them."
    events = await tool_client.incident_events(incident_id)
    lines = [
        f"**{incident.title}** — `{incident.incident_id}`",
        f"Priority {incident.priority or 'P4'} · state: {_state(incident)} · "
        f"severity {incident.severity} · "
        f"seen on {incident.occurrences or 1} check(s)",
    ]
    if incident.detected_at:
        lines.append(f"Detected {_ts(incident.detected_at)} UTC")
    if incident.resolved_at:
        lines.append(f"Closed {_ts(incident.resolved_at)} UTC")
    if incident.summary:
        lines.append(incident.summary)
    lines.extend(f"• {line}" for line in evidence_lines(incident.kind, incident.evidence or {}))
    if incident.diagnosis:
        lines.append("")
        lines.append(f"**Diagnosis:** {incident.diagnosis}")
    if events:
        lines.append("")
        lines.append("**Timeline**")
        for event in events[-15:]:
            label = _EVENT_LABELS.get(event.event_type, event.event_type.replace("_", " ").capitalize())
            lines.append(f"• {_ts(event.created_at)} — {label}")
    return "\n".join(lines)


def _line(incident: IncidentView) -> str:
    when = _ts(incident.detected_at) if incident.detected_at else "?"
    group = f", group `{incident.group_id}`" if incident.group_id else ""
    return (
        f"**[{incident.priority or 'P4'}]** `{incident.incident_id}` {incident.title} — "
        f"{_state(incident)}, {incident.severity}, since {when} UTC{group}"
    )


def _state(incident: IncidentView) -> str:
    state = incident.state.value if incident.state else incident.status
    text = state.replace("_", " ").lower()
    if incident.false_positive:
        text += " (marked false positive)"
    return text


def _ts(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M")


_LEVEL_WORDS = {3: "on its own", 4: "on its own", 2: "with approval", 1: "recommend only"}


async def autonomy_command(tool_client) -> str:
    """The autonomy policy in force (as the Gateway reads it), breakers,
    and the last week's numbers."""
    status = await tool_client.autonomy_status(window_days=7)
    if not status.get("configured"):
        return (
            "Autonomous operation isn't configured on the Gateway (no config/autonomy.yaml), "
            "so Numi only reports and never acts on its own."
        )
    lines: list[str] = []
    if status.get("enabled"):
        lines.append(f"**Numi autonomy: ON** (max level {status.get('max_level')})")
    else:
        lines.append(
            "**Numi autonomy: OFF** (kill switch) — Numi still detects, investigates and reports, "
            "but won't act on its own."
        )
    principal = status.get("principal") or {}
    lines.append(f"Acts as `{principal.get('subject_id')}` with role {principal.get('role')}.")
    for env, tools in (status.get("levels") or {}).items():
        by_level: dict[str, list[str]] = {}
        for tool, level in sorted(tools.items()):
            by_level.setdefault(_LEVEL_WORDS.get(int(level), "never"), []).append(
                tool.removeprefix("database.")
            )
        parts = [f"{words}: {', '.join(names)}" for words, names in by_level.items()]
        lines.append(f"• **{env}** — " + " · ".join(parts))
    limits = status.get("limits") or {}
    lines.append(
        f"Limits: {limits.get('max_actions_per_server_per_hour')} unattended actions per server "
        f"per hour · breaker opens after {limits.get('breaker_failure_threshold')} failed actions, "
        f"for {limits.get('breaker_open_minutes')} min · a session is only ended if it's idle and "
        f"has blocked others for at least {limits.get('kill_session_min_blocked_seconds')}s."
    )
    open_breakers = [
        f"{sid} ({info.get('recent_failures')} failures)"
        for sid, info in (status.get("servers") or {}).items()
        if info.get("breaker_open")
    ]
    lines.append(
        "Breakers: " + ("OPEN on " + ", ".join(open_breakers) if open_breakers else "all closed")
    )
    m = status.get("metrics") or {}
    kinds = ", ".join(
        f"{k.lower().replace('_', ' ')} {v}" for k, v in (m.get("incidents_by_kind") or {}).items()
    )
    approvals = m.get("human_approvals") or {}
    refusals = dict(m.get("autonomy_denials") or {})
    policy_refusals = refusals.pop("AUTONOMY_NOT_PERMITTED", 0)
    other_refusals = ", ".join(f"{code} {n}" for code, n in sorted(refusals.items()))
    rate = m.get("verification_success_rate")
    lines.append("")
    lines.append(f"**Last {m.get('window_days', 7)} days**")
    lines.append(
        f"• {m.get('incidents_detected', 0)} incidents" + (f" ({kinds})" if kinds else "")
        + f", {m.get('investigations_completed', 0)} investigated"
    )
    lines.append(
        f"• {m.get('autonomous_actions', 0)} fixed on its own, {m.get('verified', 0)} verified"
        + (f" ({rate:.0%} verification success)" if rate is not None else "")
    )
    lines.append(
        f"• {approvals.get('approved', 0)} approved and {approvals.get('rejected', 0)} rejected by "
        f"DBAs · {m.get('escalations', 0)} escalated to DBAs · {policy_refusals} refused by the "
        "autonomy policy"
        + (f" · other refused calls: {other_refusals}" if other_refusals else "")
    )
    mttr = m.get("mean_minutes_to_resolve")
    lines.append(
        f"• {m.get('false_positives', 0)} marked false positive"
        + (f" · {mttr} min mean time to resolve" if mttr is not None else "")
    )
    return "\n".join(lines)


async def maintenance_command(tool_client, monitor=None, *, review: bool = False) -> str:
    """`/maintenance`: open and recent maintenance tasks, item by item.
    `/maintenance review`: run the daily review now on every monitored
    server first."""
    from numi.agent.autonomy.maintenance import MAINTENANCE_KIND, maintenance_lines

    lines: list[str] = []
    if review:
        if monitor is None or not monitor.servers:
            return "Monitoring isn't running here, so there's nothing to review."
        for server in monitor.servers:
            await monitor.review_maintenance(server)
        lines.append(f"Reviewed {len(monitor.servers)} monitored server(s).")
    tasks = [
        i for i in await tool_client.list_incidents(limit=100) if i.kind == MAINTENANCE_KIND
    ]
    open_tasks = [t for t in tasks if t.is_open]
    recent = [t for t in tasks if not t.is_open][:3]
    if not open_tasks and not recent:
        lines.append("No maintenance is planned: nothing needs it right now.")
        return "\n".join(lines)
    for task in [*open_tasks, *recent]:
        state = task.state.value.replace("_", " ").lower() if task.state else task.status
        lines.append(f"**{task.title}** — `{task.incident_id}`, {state}")
        window = (task.evidence or {}).get("window")
        if window and task.is_open:
            lines.append(f"Window: {window}")
        lines.extend(f"• {line}" for line in maintenance_lines(task.evidence or {}))
    return "\n".join(lines)


async def server_maintenance_command(monitor, server_id: str) -> str:
    """A DBA asking what maintenance one server needs: Numi's own review of
    it (every user database), run now unless one just was."""
    from numi.agent.autonomy.maintenance import suggestions_text

    if monitor is None:
        return "Monitoring isn't running here, so Numi has no maintenance review to go by."
    server = next((s for s in monitor.servers if s.server_id == server_id), None)
    if server is None:
        return (
            f"{server_id} isn't monitored, so Numi doesn't review its maintenance. "
            "`/maintenance` lists what the reviews of monitored servers suggest."
        )
    task, reviewed_at = await monitor.current_maintenance(server)
    return suggestions_text(server, task, reviewed_at, propose=monitor.maintenance.proposing)


async def review_command(tool_client, monitor=None, llm=None, *, days: int = 7) -> str:
    from numi.agent.autonomy.review import weekly_review

    return await weekly_review(tool_client, monitor=monitor, llm=llm, days=days)


FEEDBACK_VERDICTS = {
    "diagnosis-right": "right",
    "diagnosis_right": "right",
    "right": "right",
    "diagnosis-wrong": "wrong",
    "diagnosis_wrong": "wrong",
    "wrong": "wrong",
}


async def diagnosis_feedback_command(
    tool_client, incident_id: str, verdict: str, given_by: str, note: str = ""
) -> str:
    """A DBA's verdict on an incident's diagnosis: the input to root-cause
    accuracy in `/review`. The latest verdict per incident counts."""
    incident = await tool_client.get_incident(incident_id)
    if incident is None or not incident.kind:
        return f"No incident `{incident_id}` found. `/incidents` lists them."
    if not incident.diagnosis:
        return f"`{incident_id}` ({incident.title}) has no diagnosis yet — nothing to judge."
    await tool_client.append_incident_event(
        incident_id,
        IncidentEventCreateRequest(
            event_type="DIAGNOSIS_FEEDBACK",
            payload={"verdict": verdict, "by": given_by, "note": note[:300]},
        ),
    )
    return (
        f"Recorded: the diagnosis of `{incident_id}` ({incident.title}) was {verdict}. "
        "It counts towards root-cause accuracy in `/review`."
    )


async def close_incident_command(
    tool_client, incident_id: str, closed_by: str, note: str = ""
) -> str:
    """A DBA closing an incident by hand: it's dealt with, or no longer
    matters. Closed as RECOVERED (cleared without Numi acting), so it
    doesn't count as fixed by Numi in `/review`. Not while Numi is acting
    on it: that remediation or its re-check owns the incident until done."""
    incident = await tool_client.get_incident(incident_id)
    if incident is None or not incident.kind:
        return f"No incident `{incident_id}` found. `/incidents` lists them."
    if not incident.is_open:
        return f"`{incident_id}` ({incident.title}) is already closed."
    if incident.state in (IncidentState.REMEDIATING, IncidentState.VERIFYING):
        return (
            f"Numi is acting on `{incident_id}` ({incident.title}) right now "
            f"({_state(incident)}). Once that's done, close it if it's still open."
        )
    try:
        await tool_client.update_incident(
            incident_id,
            IncidentUpdateRequest(
                expected_state=incident.state,
                state=IncidentState.RECOVERED,
                resolved_at=dt.datetime.now(dt.UTC),
            ),
        )
    except IncidentStateConflict:
        return (
            f"`{incident_id}` changed while closing it. Check `/incident {incident_id}` and "
            "try again."
        )
    await tool_client.append_incident_event(
        incident_id,
        IncidentEventCreateRequest(
            event_type="CLOSED_BY_USER", payload={"by": closed_by, "note": note[:300]}
        ),
    )
    return (
        f"Closed `{incident_id}` ({incident.title}). If a check finds the problem again, "
        "Numi opens a new incident."
    )


async def false_positive_command(tool_client, incident_id: str, flagged_by: str) -> str:
    incident = await tool_client.get_incident(incident_id)
    if incident is None or not incident.kind:
        return f"No incident `{incident_id}` found. `/incidents` lists them."
    await tool_client.update_incident(incident_id, IncidentUpdateRequest(false_positive=True))
    await tool_client.append_incident_event(
        incident_id,
        IncidentEventCreateRequest(event_type="MARKED_FALSE_POSITIVE", payload={"by": flagged_by}),
    )
    return (
        f"Marked `{incident_id}` ({incident.title}) as a false positive. It counts against "
        "detection accuracy in `/autonomy`."
    )
