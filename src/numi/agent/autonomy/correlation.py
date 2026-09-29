"""Correlating incidents that happen together: deterministic rules, no LLM.

Two open incidents on different servers, opened within
`CORRELATION_WINDOW_MINUTES` of each other, belong to one group when

  - the servers are related (`related_servers` in the server registry,
    declared on either side: a shared host, an app tier's databases, a
    primary and its replica), or
  - they are the same kind of problem that usually has a shared cause
    when it hits several servers at once (unreachable, blind, connection
    storms).

Two unrelated blocking chains at the same time are just a coincidence and
stay separate. A group is investigated together: each member's
investigation brief names the others, so the diagnosis can say "this is
the same outage" instead of reporting it N times.
"""

from __future__ import annotations

import datetime as dt

CORRELATION_WINDOW_MINUTES = 10

SHARED_CAUSE_KINDS = frozenset(
    {"SERVER_UNREACHABLE", "MONITORING_BLIND", "CONNECTION_SPIKE", "CONNECTION_SATURATION"}
)


def servers_related(a: str, b: str, servers_by_id: dict) -> bool:
    first, second = servers_by_id.get(a), servers_by_id.get(b)
    return bool(
        (first is not None and b in first.related_servers)
        or (second is not None and a in second.related_servers)
    )


def find_peers(incident, candidates, servers_by_id: dict) -> list:
    """Open incidents that belong in the same group as `incident`."""
    opened = _opened_at(incident)
    window = dt.timedelta(minutes=CORRELATION_WINDOW_MINUTES)
    peers = []
    for other in candidates:
        if other.incident_id == incident.incident_id or not other.is_open:
            continue
        if other.kind == "MAINTENANCE_DUE":  # planned work, not a symptom
            continue
        if not other.server_id or other.server_id == incident.server_id:
            continue
        other_opened = _opened_at(other)
        if opened is not None and other_opened is not None and abs(opened - other_opened) > window:
            continue
        same_shared_cause = other.kind == incident.kind and incident.kind in SHARED_CAUSE_KINDS
        if same_shared_cause or servers_related(incident.server_id, other.server_id, servers_by_id):
            peers.append(other)
    return peers


def _opened_at(incident) -> dt.datetime | None:
    value = incident.detected_at or incident.created_at
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value
