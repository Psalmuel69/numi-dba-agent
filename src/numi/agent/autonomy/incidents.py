"""Incident lifecycle: signals in, persisted incidents and Slack threads out.

The Gateway's incident store is the source of truth, and every cycle reads
the server's open incidents from it rather than trusting a local cache.
That makes restarts and outside changes (a DBA marking a false positive)
safe by construction: nothing here survives a restart except the quiet
counters, which just start again.

  new signal, no open incident with its fingerprint  -> open one, post it
  signal again while its incident is open            -> bump occurrences
                                                        and last_seen only;
                                                        post nothing unless
                                                        severity went up
  kind evaluated and quiet for K cycles in a row     -> RECOVERED, post it

An incident in REMEDIATING or VERIFYING belongs to whatever is acting on
it; the monitor never closes it underneath that.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Protocol

from numi.agent.autonomy.detectors import Detection, Signal
from numi.agent.autonomy.probes import MonitoredServer
from numi.common.ids import new_id
from numi.common.models.incident import (
    IncidentCreateRequest,
    IncidentEventCreateRequest,
    IncidentState,
    IncidentStateConflict,
    IncidentUpdateRequest,
    IncidentView,
)
from numi.common.observability import get_logger

logger = get_logger(__name__)

_SEVERITY_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}

# States whose incident is being acted on; the monitor leaves them alone.
_OWNED_STATES = frozenset({IncidentState.REMEDIATING, IncidentState.VERIFYING})


class IncidentNotifier(Protocol):
    async def post(
        self, *, channel_id: str, text: str, thread_ts: str = "", approval_card=None
    ) -> str | None: ...


class IncidentManager:
    def __init__(
        self,
        *,
        tool_client,
        notifier: IncidentNotifier | None,
        channel_id: str,
        recovery_quiet_probes: int = 2,
    ):
        self._tools = tool_client
        self._notifier = notifier
        self._channel_id = channel_id
        self._recovery_quiet_probes = recovery_quiet_probes
        # incident_id -> consecutive evaluated-and-quiet cycles.
        self._quiet: dict[str, int] = {}

    async def process(self, server: MonitoredServer, detection: Detection) -> list[IncidentView]:
        """Apply one cycle's detection for one server. Returns the incidents
        opened this cycle."""
        open_incidents = await self._tools.list_incidents(
            open_only=True, server_id=server.server_id, limit=100
        )
        by_fingerprint = {i.fingerprint: i for i in open_incidents if i.fingerprint}
        fired = {s.fingerprint: s for s in detection.signals}
        evaluated = {k.value for k in detection.evaluated}

        opened: list[IncidentView] = []
        for fingerprint, signal in fired.items():
            existing = by_fingerprint.get(fingerprint)
            if existing is not None:
                self._quiet.pop(existing.incident_id, None)
                await self._resight(existing, signal)
            else:
                opened.append(await self._open(server, signal))

        for incident in open_incidents:
            if incident.fingerprint in fired or incident.kind not in evaluated:
                continue
            if incident.state in _OWNED_STATES:
                continue
            quiet = self._quiet.get(incident.incident_id, 0) + 1
            self._quiet[incident.incident_id] = quiet
            if quiet >= self._recovery_quiet_probes:
                await self._recover(incident, quiet)
        return opened

    # ------------------------------------------------------------------

    async def _open(self, server: MonitoredServer, signal: Signal) -> IncidentView:
        now = dt.datetime.now(dt.UTC)
        incident = await self._tools.create_incident(
            IncidentCreateRequest(
                incident_id=new_id("inc"),
                server_id=signal.server_id,
                kind=signal.kind.value,
                fingerprint=signal.fingerprint,
                severity=signal.severity,
                title=signal.title,
                summary=signal.summary,
                evidence=signal.evidence,
                source="monitor",
                state=IncidentState.DETECTED,
                detected_at=now,
            )
        )
        logger.info(
            "incident_opened",
            incident_id=incident.incident_id,
            server_id=signal.server_id,
            kind=signal.kind.value,
            severity=signal.severity,
        )
        await self.record(
            incident.incident_id,
            "DETECTED",
            {"summary": signal.summary, "evidence": signal.evidence},
        )
        thread_ts = await self._post(format_opened(incident, server, signal))
        if thread_ts:
            incident = (
                await self._tools.update_incident(
                    incident.incident_id, IncidentUpdateRequest(slack_thread_ts=thread_ts)
                )
                or incident
            )
        return incident

    async def _resight(self, incident: IncidentView, signal: Signal) -> None:
        severity_raised = _SEVERITY_RANK.get(signal.severity, 0) > _SEVERITY_RANK.get(
            incident.severity, 0
        )
        await self._tools.update_incident(
            incident.incident_id,
            IncidentUpdateRequest(
                last_seen_at=dt.datetime.now(dt.UTC),
                occurrences=(incident.occurrences or 1) + 1,
                evidence=signal.evidence,
                summary=signal.summary,
                severity=signal.severity if severity_raised else None,
            ),
        )
        if severity_raised:
            await self.record(
                incident.incident_id,
                "SEVERITY_RAISED",
                {"from": incident.severity, "to": signal.severity, "summary": signal.summary},
            )
            await self._post(
                f"Severity raised from {incident.severity} to **{signal.severity}**: {signal.summary}",
                thread_ts=incident.slack_thread_ts or "",
            )

    async def _recover(self, incident: IncidentView, quiet: int) -> None:
        now = dt.datetime.now(dt.UTC)
        self._quiet.pop(incident.incident_id, None)
        try:
            await self._tools.update_incident(
                incident.incident_id,
                IncidentUpdateRequest(
                    expected_state=incident.state, state=IncidentState.RECOVERED, resolved_at=now
                ),
            )
        except IncidentStateConflict:
            # The responder moved it on (e.g. it is now being remediated)
            # since this cycle read it; that transition wins.
            return
        await self.record(incident.incident_id, "RECOVERED", {"quiet_probes": quiet})
        logger.info(
            "incident_recovered", incident_id=incident.incident_id, server_id=incident.server_id
        )
        opened_for = _since(incident.detected_at or incident.created_at, now)
        seen = incident.occurrences or 1
        acted = " and Numi took no action" if not incident.action_request_ids else ""
        await self._post(
            f"✅ **Recovered** — the condition is gone ({quiet} clean checks in a row){acted}. "
            f"Open for {opened_for}; seen on {seen} check{'s' if seen != 1 else ''}.",
            thread_ts=incident.slack_thread_ts or "",
        )

    async def post_in_thread(self, incident: IncidentView, text: str, *, approval_card=None) -> None:
        """Reply in the incident's Slack thread (or as a top-level message
        if it never got one, e.g. Slack was down when it opened)."""
        await self._post(text, thread_ts=incident.slack_thread_ts or "", approval_card=approval_card)

    async def record(self, incident_id: str, event_type: str, payload: dict[str, Any]) -> None:
        await self._tools.append_incident_event(
            incident_id, IncidentEventCreateRequest(event_type=event_type, payload=payload)
        )

    async def _post(self, text: str, *, thread_ts: str = "", approval_card=None) -> str | None:
        if self._notifier is None or not self._channel_id:
            return None
        extra = {"approval_card": approval_card} if approval_card is not None else {}
        try:
            return await self._notifier.post(
                channel_id=self._channel_id, text=text, thread_ts=thread_ts, **extra
            )
        except Exception as exc:  # noqa: BLE001 — Slack being down must not stop monitoring
            logger.warning("incident_post_failed", error_type=type(exc).__name__, error=str(exc))
            return None


# --------------------------------------------------------------------------
# Rendering (Markdown; Channels converts it to Slack's own format)
# --------------------------------------------------------------------------


def format_opened(incident: IncidentView, server: MonitoredServer, signal: Signal) -> str:
    lines = [
        f"🚨 **{signal.title}** — {signal.severity}, {server.environment}",
        signal.summary,
    ]
    lines.extend(f"• {line}" for line in evidence_lines(signal.kind.value, signal.evidence))
    lines.append(f"Incident `{incident.incident_id}` — updates will follow in this thread.")
    return "\n".join(lines)


def evidence_lines(kind: str, evidence: dict[str, Any]) -> list[str]:
    if kind == "BLOCKING_CHAIN":
        out: list[str] = []
        for chain in (evidence.get("chains") or [])[:3]:
            head = f"Head blocker: session {chain.get('head_session_id')}"
            if chain.get("head_state"):
                head += f", {chain['head_state']}"
            if chain.get("head_transaction_seconds") is not None:
                head += f", transaction open {_duration(int(chain['head_transaction_seconds']))}"
            out.append(head)
            if chain.get("head_query"):
                out.append(f"Its last statement: `{_one_line(chain['head_query'], 160)}`")
            blocked = ", ".join(str(s) for s in (chain.get("blocked_session_ids") or [])[:8])
            out.append(
                f"Blocked: {chain.get('blocked_count', 0)} session(s) ({blocked}), "
                f"longest wait {_duration(int(chain.get('max_blocked_seconds') or 0))}"
            )
        return out
    if kind == "SERVER_UNREACHABLE":
        return [f"Last error: {evidence.get('message') or evidence.get('error_code')}"]
    if kind == "REPLICATION_LAG":
        return [
            ", ".join(f"{k}: {v}" for k, v in replica.items())
            for replica in (evidence.get("replicas") or [])[:5]
        ]
    # Saturation, spike and monitoring-blind summaries already carry every
    # number there is; repeating them as bullets was noise.
    return []


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _since(start: dt.datetime | None, now: dt.datetime) -> str:
    if start is None:
        return "an unknown time"
    if start.tzinfo is None:
        start = start.replace(tzinfo=dt.UTC)
    return _duration(int((now - start).total_seconds()))


def _duration(seconds: int) -> str:
    seconds = max(seconds, 0)
    if seconds < 90:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes} min"
    return f"{minutes // 60}h {minutes % 60:02d}m"
