"""Slack status commands for the monitor: `/incidents` and `/incident <id>`.

Read-only views over the Gateway's incident store; they never change an
incident's state.
"""

from __future__ import annotations

import datetime as dt

from numi.agent.autonomy.incidents import evidence_lines
from numi.common.models.incident import IncidentView

_EVENT_LABELS = {
    "DETECTED": "Detected",
    "SEVERITY_RAISED": "Severity raised",
    "RECOVERED": "Recovered on its own",
}


async def incidents_command(tool_client) -> str:
    open_incidents = await tool_client.list_incidents(open_only=True, limit=50)
    recent = await tool_client.list_incidents(open_only=False, limit=10)
    closed = [i for i in recent if not i.is_open][:5]
    if not open_incidents and not closed:
        return (
            "No incidents recorded. If monitoring is on, Numi opens one here as soon "
            "as a check finds a problem."
        )
    lines: list[str] = []
    if open_incidents:
        lines.append(f"**Open incidents ({len(open_incidents)})**")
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
        f"State: {_state(incident)} · severity {incident.severity} · "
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
    return (
        f"`{incident.incident_id}` {incident.title} — {_state(incident)}, "
        f"{incident.severity}, since {when} UTC"
    )


def _state(incident: IncidentView) -> str:
    state = incident.state.value if incident.state else incident.status
    text = state.replace("_", " ").lower()
    if incident.false_positive:
        text += " (marked false positive)"
    return text


def _ts(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M")
