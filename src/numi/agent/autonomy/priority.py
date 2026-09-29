"""Incident priority, P1 (most urgent) to P4: deterministic, from how bad the
condition is and how much the server matters — never from the LLM.

    score = severity (CRITICAL 4, HIGH 3, MEDIUM 2, LOW 1)
          + environment (production +2, uat +1)
          + server criticality (critical +2, high +1, low -1)
          + classification (restricted / confidential +1)
          + blast radius (10+ blocked sessions, or 95%+ of connections: +1)

    P1 >= 7,  P2 5-6,  P3 3-4,  P4 <= 2

So a blocking chain on a high-criticality, restricted production server is
P1; the same chain on a low-criticality dev server is P4.
"""

from __future__ import annotations

from typing import Any

_SEVERITY = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}
_ENVIRONMENT = {"production": 2, "uat": 1}
_CRITICALITY = {"critical": 2, "high": 1, "low": -1}
_SENSITIVE = frozenset({"restricted", "confidential"})

PRIORITIES = ("P1", "P2", "P3", "P4")
RANK = {p: i for i, p in enumerate(PRIORITIES, start=1)}


def priority_for(*, severity: str, server, evidence: dict[str, Any] | None) -> str:
    score = _SEVERITY.get((severity or "").upper(), 1)
    score += _ENVIRONMENT.get(server.environment, 0)
    score += _CRITICALITY.get((server.criticality or "").lower(), 0)
    if (server.classification or "").lower() in _SENSITIVE:
        score += 1
    if _wide_blast_radius(evidence or {}):
        score += 1
    if score >= 7:
        return "P1"
    if score >= 5:
        return "P2"
    if score >= 3:
        return "P3"
    return "P4"


def rank(priority: str | None) -> int:
    """Lower is more urgent; unknown sorts last."""
    return RANK.get(priority or "", len(PRIORITIES) + 1)


def most_urgent(*priorities: str | None) -> str:
    known = [p for p in priorities if p in RANK]
    return min(known, key=rank) if known else "P4"


def _wide_blast_radius(evidence: dict[str, Any]) -> bool:
    try:
        if int(evidence.get("total_blocked_sessions") or 0) >= 10:
            return True
        if float(evidence.get("utilization_pct") or 0) >= 95:
            return True
    except (TypeError, ValueError):
        return False
    return False
