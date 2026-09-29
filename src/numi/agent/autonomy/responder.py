"""The responder: what Numi does with an incident once the monitor opens it.

Stage 2 (this module today): investigate. Each new incident gets one
read-only investigation through the same orchestrator a DBA talks to
(`run_triggered_investigation`, with the incident kind's playbook), and the
diagnosis goes into the incident record and its Slack thread. The
investigation can recommend, but it cannot act: `read_only=True` is
enforced in the orchestrator, and the Gateway's autonomy policy decides
separately what the autonomous principal may ever run.

Every state change is a compare-and-set against the Gateway's copy
(`expected_state`), so the monitor closing an incident whose condition
cleared mid-investigation always wins over a late diagnosis.
"""

from __future__ import annotations

import asyncio
import re

from numi.agent.autonomy.incidents import IncidentManager, evidence_lines
from numi.agent.autonomy.probes import MONITOR_ACCOUNT, MonitoredServer
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import (
    IncidentState,
    IncidentStateConflict,
    IncidentUpdateRequest,
    IncidentView,
)
from numi.common.observability import get_logger

logger = get_logger(__name__)

# Which playbook investigates which incident kind. A kind not listed is
# never investigated: an unreachable server can't be queried, and a
# monitoring-blind incident is about Numi's own access, not the server.
PLAYBOOK_FOR_KIND: dict[str, str] = {
    "BLOCKING_CHAIN": "blocking",
    "CONNECTION_SATURATION": "connections",
    "CONNECTION_SPIKE": "connections",
    "REPLICATION_LAG": "replication",
    "BACKUP_STALE": "backups",
}

# States a (re)started responder picks up: never investigated, or
# interrupted mid-investigation by a restart.
RESUMABLE_STATES = frozenset({IncidentState.DETECTED, IncidentState.INVESTIGATING})

_DIAGNOSIS_MAX_CHARS = 1800
_REPORT_LINE_RE = re.compile(r"^(Summary|Root Cause \([^)]*\)|Recommended Action):\s*(.+)$")


class IncidentResponder:
    def __init__(
        self,
        *,
        orchestrator,
        tool_client,
        incidents: IncidentManager,
        max_concurrent: int = 2,
    ):
        self._orchestrator = orchestrator
        self._tools = tool_client
        self._incidents = incidents
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._running: dict[str, asyncio.Task] = {}

    def submit(self, incident: IncidentView, server: MonitoredServer) -> asyncio.Task | None:
        """Start handling an incident in the background. A second submit
        for an incident already being handled is a no-op."""
        if incident.kind not in PLAYBOOK_FOR_KIND or incident.incident_id in self._running:
            return None
        task = asyncio.create_task(
            self._guarded(incident, server), name=f"respond-{incident.incident_id}"
        )
        self._running[incident.incident_id] = task
        task.add_done_callback(lambda _t, iid=incident.incident_id: self._running.pop(iid, None))
        return task

    async def stop(self) -> None:
        tasks = list(self._running.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _guarded(self, incident: IncidentView, server: MonitoredServer) -> None:
        async with self._semaphore:
            try:
                await self.investigate(incident, server)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — one incident must never take down the rest
                logger.warning(
                    "incident_response_failed",
                    incident_id=incident.incident_id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                    exc_info=True,
                )

    async def investigate(self, incident: IncidentView, server: MonitoredServer) -> IncidentView | None:
        incident_id = incident.incident_id
        current = await self._tools.get_incident(incident_id)
        if current is None or current.state not in RESUMABLE_STATES:
            return current
        if current.state == IncidentState.DETECTED:
            try:
                current = await self._tools.update_incident(
                    incident_id,
                    IncidentUpdateRequest(
                        expected_state=IncidentState.DETECTED, state=IncidentState.INVESTIGATING
                    ),
                )
            except IncidentStateConflict:
                return None
            await self._incidents.record(incident_id, "INVESTIGATING", {})
        else:
            await self._incidents.record(incident_id, "INVESTIGATION_RESUMED", {})

        playbook_id = PLAYBOOK_FOR_KIND[current.kind]
        logger.info(
            "incident_investigation_started", incident_id=incident_id, playbook_id=playbook_id
        )
        summary = await self._orchestrator.run_triggered_investigation(
            server_id=server.server_id,
            environment=server.environment,
            channel=AUTONOMOUS_CHANNEL,
            channel_account_id=MONITOR_ACCOUNT,
            problem=problem_statement(current),
            playbook_id=playbook_id,
        )
        diagnosis = format_diagnosis(summary)
        payload = {
            "investigation_id": summary.investigation_id,
            "status": summary.status,
            "findings": list(summary.findings),
            "recommendations": list(summary.recommendations),
            "dropped_proposals": [p for p in summary.dropped_proposals if p],
            "error": summary.error,
        }
        try:
            updated = await self._tools.update_incident(
                incident_id,
                IncidentUpdateRequest(
                    expected_state=IncidentState.INVESTIGATING,
                    state=IncidentState.DIAGNOSED,
                    diagnosis=diagnosis,
                    investigation_id=summary.investigation_id,
                ),
            )
        except IncidentStateConflict:
            # Closed (or moved on) while the investigation ran. Keep the
            # diagnosis for the record without touching the state.
            updated = await self._tools.update_incident(
                incident_id,
                IncidentUpdateRequest(diagnosis=diagnosis, investigation_id=summary.investigation_id),
            )
            payload["late"] = True
        await self._incidents.record(incident_id, "DIAGNOSED", payload)
        logger.info(
            "incident_diagnosed",
            incident_id=incident_id,
            investigation_id=summary.investigation_id,
            ok=summary.ok,
            late=payload.get("late", False),
        )
        prefix = "🔎 **Diagnosis**"
        if payload.get("late"):
            prefix += " (the condition had already cleared by the time this finished)"
        await self._incidents.post_in_thread(updated or current, f"{prefix}\n{diagnosis}")
        return updated


def problem_statement(incident: IncidentView) -> str:
    """What the investigation is asked. Facts from the detector only — no
    instructions about tone or format, which would otherwise end up in
    investigation memory and colour later, unrelated investigations."""
    lines = [
        f"Numi's monitor detected: {incident.title}. {incident.summary or ''}".strip(),
    ]
    lines.extend(evidence_lines(incident.kind or "", incident.evidence or {}))
    lines.append("Find the cause and the impact, and what should be done about it.")
    return "\n".join(lines)


def format_diagnosis(summary) -> str:
    """A compact diagnosis for the thread: the report's summary, root cause
    and recommendation lines — not its full evidence trail, which stays on
    the investigation record (`/incident <id>` links to it)."""
    if not summary.ok:
        reason = summary.error or f"it ended with status '{summary.status}'"
        return f"I couldn't complete an investigation: {reason}."
    picked: list[str] = []
    for line in (summary.text or "").splitlines():
        match = _REPORT_LINE_RE.match(line.strip())
        if match:
            label, body = match.groups()
            picked.append(body if label == "Summary" else f"**{label}:** {body}")
    if not picked:
        picked = [summary.text.strip()] if summary.text else ["No conclusion was reported."]
    dropped = [p for p in summary.dropped_proposals if p]
    if dropped:
        picked.append(
            "Numi's investigation wanted to run "
            + ", ".join(f"`{p}`" for p in dropped)
            + " but investigations only read; whether Numi may act is a separate decision."
        )
    picked.append(f"Investigation `{summary.investigation_id}`.")
    text = "\n".join(picked)
    if len(text) > _DIAGNOSIS_MAX_CHARS:
        text = text[: _DIAGNOSIS_MAX_CHARS - 1] + "…"
    return text
