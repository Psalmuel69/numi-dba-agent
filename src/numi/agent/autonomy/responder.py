"""The responder: what Numi does with an incident once the monitor opens it.

  investigate  one read-only investigation per incident, through the same
               orchestrator a DBA talks to (`run_triggered_investigation`,
               with the incident kind's playbook); the diagnosis goes into
               the incident and its Slack thread
  act          the remediation catalog (`remediations.propose`) picks the
               action, deterministically — never the LLM — and it is
               submitted as the autonomous principal. The Gateway decides
               what happens: it runs unattended (level 3, preconditions
               re-checked by the Gateway itself), waits for a DBA's
               approval (level 2: a card is posted in the thread), or is
               refused (level 0-1, or a failed precondition, limit or
               breaker), in which case Numi escalates with a recommendation
  verify       a fresh read after the action; RESOLVED if the condition is
               gone, ESCALATED if not. Unattended outcomes are reported to
               the Gateway, where failures count towards the breaker

Every state change is a compare-and-set against the Gateway's copy
(`expected_state`), so the monitor and the responder never overwrite each
other's transitions. A write is submitted at most once: an incident found
REMEDIATING after a restart is only ever re-verified, never re-run.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import heapq
import itertools
import re
import time
from collections import deque

from numi.agent.autonomy.incidents import IncidentManager, evidence_lines
from numi.agent.autonomy.priority import rank
from numi.agent.autonomy.probes import BLOCKING_TOOL, MONITOR_ACCOUNT, MonitoredServer, Prober
from numi.agent.autonomy.remediations import (
    KILL_SESSION,
    Remediation,
    propose,
    why_no_remediation,
)
from numi.agent.reply import AgentReply, ApprovalCard
from numi.common.blocking import analyze_blocking, chain_headed_by
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import (
    IncidentState,
    IncidentStateConflict,
    IncidentUpdateRequest,
    IncidentView,
)
from numi.common.models.tool import ToolCallRequest, ToolCallResponse, ToolCallStatus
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
    "CAPACITY_RISK": "storage",
    "LONG_RUNNING_QUERY": "slow_queries",
    "CPU_PRESSURE": "high_cpu",
    "MEMORY_PRESSURE": "high_memory",
}

# Numi fixed this same condition this many times in the last day and it
# came back each time: the cause is upstream, so escalate instead of
# fixing it again (no kill-it-every-ten-minutes loops).
REPEAT_FIX_LIMIT = 2
_REPEAT_WINDOW_MINUTES = 24 * 60

# States a (re)started responder picks up. AWAITING_APPROVAL waits for a
# DBA's click (routed here by approval id); ESCALATED belongs to the DBAs.
RESUMABLE_STATES = frozenset(
    {
        IncidentState.DETECTED,
        IncidentState.INVESTIGATING,
        IncidentState.DIAGNOSED,
        IncidentState.REMEDIATING,
        IncidentState.VERIFYING,
    }
)

# A submission refused only because the Gateway couldn't read fresh
# evidence (DEPENDENCY_UNAVAILABLE) ran nothing, so it may be retried —
# once, after this delay. Found live: one SQL Server blocking re-check
# took 44s (the same query otherwise takes under 3s) and the Gateway,
# correctly, refused rather than act on no evidence.
_TRANSIENT_REFUSAL = "DEPENDENCY_UNAVAILABLE"
_TRANSIENT_RETRY_DELAY_SECONDS = 20.0

# Verification: how long to let the engine settle after an action, and how
# many fresh reads to allow for the condition to clear.
_VERIFY_SETTLE_SECONDS = 2.0
_VERIFY_ATTEMPTS = 3
_VERIFY_INTERVAL_SECONDS = 3.0

_DIAGNOSIS_MAX_CHARS = 1800
_REPORT_LINE_RE = re.compile(r"^(Summary|Root Cause \([^)]*\)|Recommended Action):\s*(.+)$")


class PrioritySlots:
    """A semaphore whose waiters are served most-urgent first (then oldest
    first), so with a queue of incidents P1 is investigated before P4
    regardless of arrival order."""

    def __init__(self, slots: int):
        self._free = max(slots, 1)
        self._waiters: list[tuple[int, int, asyncio.Future]] = []
        self._seq = itertools.count()

    async def acquire(self, urgency: int) -> None:
        if self._free > 0 and not self._waiters:
            self._free -= 1
            return
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (urgency, next(self._seq), future))
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self.release()  # granted just as we were cancelled: pass it on
            raise

    def release(self) -> None:
        while self._waiters:
            _, _, future = heapq.heappop(self._waiters)
            if not future.done():
                future.set_result(None)
                return
        self._free += 1


class IncidentResponder:
    def __init__(
        self,
        *,
        orchestrator,
        tool_client,
        incidents: IncidentManager,
        max_concurrent: int = 2,
        investigations_per_hour: int = 30,
    ):
        self._orchestrator = orchestrator
        self._tools = tool_client
        self._incidents = incidents
        self._prober = Prober(tool_client)
        # Resource limits: at most `max_concurrent` incidents handled at once,
        # most urgent first; at most `investigations_per_hour` LLM
        # investigations (beyond that an incident is still acted on — the
        # catalog doesn't need a diagnosis — just without one); and one
        # action at a time per server.
        self._slots = PrioritySlots(max_concurrent)
        self._investigations_per_hour = investigations_per_hour
        self._investigation_starts: deque[float] = deque()
        self._server_locks: dict[str, asyncio.Lock] = {}
        self._running: dict[str, asyncio.Task] = {}
        # server_id -> MonitoredServer, set by the runtime once it knows them;
        # needed to act on an approval click, which carries only an id.
        self.servers: dict[str, MonitoredServer] = {}
        self.verify_settle_seconds = _VERIFY_SETTLE_SECONDS
        self.verify_interval_seconds = _VERIFY_INTERVAL_SECONDS
        self.transient_retry_delay_seconds = _TRANSIENT_RETRY_DELAY_SECONDS

    def submit(self, incident: IncidentView, server: MonitoredServer) -> asyncio.Task | None:
        """Start handling an incident in the background. A second submit
        for an incident already being handled is a no-op."""
        if incident.kind not in PLAYBOOK_FOR_KIND or incident.incident_id in self._running:
            return None
        task = asyncio.create_task(
            self._guarded(incident, server), name=f"respond-{incident.incident_id}"
        )
        self._running[incident.incident_id] = task
        incident_id = incident.incident_id

        def _forget(_task: asyncio.Task) -> None:
            self._running.pop(incident_id, None)

        task.add_done_callback(_forget)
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
        await self._slots.acquire(rank(incident.priority))
        try:
            await self.respond(incident, server)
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
        finally:
            self._slots.release()

    def _server_lock(self, server_id: str) -> asyncio.Lock:
        return self._server_locks.setdefault(server_id, asyncio.Lock())

    def _investigation_budget_allows(self) -> bool:
        now = time.monotonic()
        while self._investigation_starts and now - self._investigation_starts[0] > 3600:
            self._investigation_starts.popleft()
        if len(self._investigation_starts) >= self._investigations_per_hour:
            return False
        self._investigation_starts.append(now)
        return True

    async def respond(self, incident: IncidentView, server: MonitoredServer) -> None:
        """Take one incident as far as Numi can: investigate, then act and
        verify. Picks up from whatever state the incident is in."""
        current = await self._tools.get_incident(incident.incident_id)
        if current is None or not current.is_open:
            return
        if current.state in (IncidentState.DETECTED, IncidentState.INVESTIGATING):
            await self.investigate(current, server)
            current = await self._tools.get_incident(incident.incident_id)
            if current is None or not current.is_open:
                return
        if current.state == IncidentState.DIAGNOSED:
            await self.act(current, server)
        elif current.state in (IncidentState.REMEDIATING, IncidentState.VERIFYING):
            await self._resume_after_restart(current, server)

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

        if not self._investigation_budget_allows():
            return await self._defer_investigation(current)
        peers = []
        if current.group_id:
            peers = [
                p
                for p in await self._tools.list_incidents(group_id=current.group_id, limit=20)
                if p.incident_id != incident_id
            ]
        playbook_id = PLAYBOOK_FOR_KIND[current.kind]
        logger.info(
            "incident_investigation_started", incident_id=incident_id, playbook_id=playbook_id
        )
        summary = await self._orchestrator.run_triggered_investigation(
            server_id=server.server_id,
            environment=server.environment,
            channel=AUTONOMOUS_CHANNEL,
            channel_account_id=MONITOR_ACCOUNT,
            problem=problem_statement(current, peers),
            playbook_id=playbook_id,
            database=incident_database(current),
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

    async def _defer_investigation(self, incident: IncidentView) -> IncidentView | None:
        """Over the hourly LLM budget: no AI diagnosis for this one, but it
        still moves on to the act step (the catalog doesn't need one)."""
        diagnosis = (
            f"No AI diagnosis: Numi has reached its investigation budget "
            f"({self._investigations_per_hour} per hour), so this incident is handled from the "
            "monitor's evidence alone."
        )
        try:
            updated = await self._tools.update_incident(
                incident.incident_id,
                IncidentUpdateRequest(
                    expected_state=IncidentState.INVESTIGATING,
                    state=IncidentState.DIAGNOSED,
                    diagnosis=diagnosis,
                ),
            )
        except IncidentStateConflict:
            return None
        await self._incidents.record(
            incident.incident_id,
            "INVESTIGATION_DEFERRED",
            {"budget_per_hour": self._investigations_per_hour},
        )
        logger.info("incident_investigation_deferred", incident_id=incident.incident_id)
        await self._incidents.post_in_thread(updated or incident, f"⏳ {diagnosis}")
        return updated


    # -- act ------------------------------------------------------------

    async def act(self, incident: IncidentView, server: MonitoredServer) -> None:
        # One action at a time per server: two incidents on the same server
        # never have writes in flight together.
        async with self._server_lock(server.server_id):
            await self._act(incident, server)

    async def _act(self, incident: IncidentView, server: MonitoredServer) -> None:
        remediation = propose(incident, server)
        if remediation is not None and incident.fingerprint:
            earlier_fixes = [
                i
                for i in await self._tools.list_incidents(
                    fingerprint=incident.fingerprint, since_minutes=_REPEAT_WINDOW_MINUTES, limit=100
                )
                if i.incident_id != incident.incident_id
                and i.state == IncidentState.RESOLVED
                and i.action_request_ids
            ]
            if len(earlier_fixes) >= REPEAT_FIX_LIMIT:
                # Recorded so `reconsider` knows this escalation was a
                # decision not to act, not a lack of options: without it,
                # every new sighting reconsidered and re-escalated (found
                # live: two posts per monitor cycle).
                await self._tools.update_incident(
                    incident.incident_id,
                    IncidentUpdateRequest(candidate_action=remediation.to_dict()),
                )
                await self._escalate(
                    incident,
                    expected=IncidentState.DIAGNOSED,
                    event="REPEATING_AFTER_FIX",
                    payload={"earlier_fixes": [i.incident_id for i in earlier_fixes]},
                    text=(
                        f"🔁 **Escalated to the DBA team** — Numi has already fixed this "
                        f"{len(earlier_fixes)} times in the last 24 hours and it keeps coming back, "
                        "so the cause is upstream (for example, code that leaves a transaction "
                        f"open). Recommended: {remediation.description} — and find what keeps "
                        "causing it."
                    ),
                )
                return
        if remediation is None:
            await self._escalate(
                incident,
                expected=IncidentState.DIAGNOSED,
                event="NO_AUTOMATIC_REMEDIATION",
                text=(
                    "⚠️ **Escalated to the DBA team** — Numi won't act on this on its own: "
                    f"{why_no_remediation(incident)}. See the diagnosis above for what to do."
                ),
            )
            return
        request_id = f"{incident.incident_id}:{remediation.step}"
        try:
            current = await self._tools.update_incident(
                incident.incident_id,
                IncidentUpdateRequest(
                    expected_state=IncidentState.DIAGNOSED,
                    state=IncidentState.REMEDIATING,
                    candidate_action=remediation.to_dict(),
                    action_request_ids=[request_id],
                ),
            )
        except IncidentStateConflict:
            return
        await self._incidents.record(
            incident.incident_id,
            "REMEDIATION_PROPOSED",
            {"request_id": request_id, "action": remediation.to_dict()},
        )
        response = await self._submit(current or incident, remediation, request_id)
        if (
            response.status == ToolCallStatus.DENIED
            and response.failure_code == _TRANSIENT_REFUSAL
        ):
            await self._incidents.record(
                incident.incident_id,
                "ACTION_RETRY",
                {"request_id": request_id, "message": response.message},
            )
            await asyncio.sleep(self.transient_retry_delay_seconds)
            response = await self._submit(current or incident, remediation, request_id)
        await self._after_submission(current or incident, server, remediation, request_id, response)

    async def _submit(
        self,
        incident: IncidentView,
        remediation: Remediation,
        request_id: str,
        approval_id: str | None = None,
    ) -> ToolCallResponse:
        request = ToolCallRequest(
            tool_id=remediation.tool_id,
            arguments=remediation.arguments,
            target=remediation.target,
            reason=remediation.description,
            conversation_id=f"incident:{incident.incident_id}",
            investigation_id=incident.investigation_id,
            request_id=request_id,
            channel=AUTONOMOUS_CHANNEL,
            channel_account_id=MONITOR_ACCOUNT,
            approval_id=approval_id,
        )
        try:
            return await self._tools.submit(request)
        except Exception as exc:  # noqa: BLE001 — unknown outcome; verification will tell
            logger.warning(
                "incident_action_submit_failed",
                incident_id=incident.incident_id,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return ToolCallResponse(
                status=ToolCallStatus.FAILED,
                failure_code="TRANSPORT_ERROR",
                message=f"the request to the Gateway failed ({type(exc).__name__})",
            )

    async def _after_submission(
        self,
        incident: IncidentView,
        server: MonitoredServer,
        remediation: Remediation,
        request_id: str,
        response: ToolCallResponse,
    ) -> None:
        incident_id = incident.incident_id
        if response.status == ToolCallStatus.EXECUTED:
            await self._incidents.record(
                incident_id, "ACTION_EXECUTED", {"request_id": request_id, "unattended": True}
            )
            await self._incidents.post_in_thread(
                incident,
                f"🛠 **Numi acted on its own**: {remediation.description}\n"
                f"The autonomy policy allows this unattended in {server.environment}, and the "
                "Gateway re-checked the preconditions itself just before running it. Verifying now.",
            )
            await self.verify(incident, server, remediation, request_id, unattended=True)
            return
        if response.status == ToolCallStatus.APPROVAL_REQUIRED and response.approval_id:
            try:
                current = await self._tools.update_incident(
                    incident_id,
                    IncidentUpdateRequest(
                        expected_state=IncidentState.REMEDIATING,
                        state=IncidentState.AWAITING_APPROVAL,
                        approval_id=response.approval_id,
                    ),
                )
            except IncidentStateConflict:
                return
            await self._incidents.record(
                incident_id,
                "APPROVAL_REQUESTED",
                {"request_id": request_id, "approval_id": response.approval_id},
            )
            risk = response.risk or {}
            await self._incidents.post_in_thread(
                current or incident,
                f"✋ **Approval needed** — {remediation.description}\n"
                f"In {server.environment}, Numi may only do this with a DBA's approval.",
                approval_card=ApprovalCard(
                    approval_id=response.approval_id,
                    tool_id=remediation.tool_id,
                    target_summary=_target_summary(remediation.target),
                    reason=remediation.description,
                    risk_level=str(risk.get("risk_level", "UNKNOWN")),
                    blast_radius=str(risk.get("blast_radius", "UNKNOWN")),
                ),
            )
            return
        # DENIED (autonomy level, precondition, limit, breaker, policy) or
        # FAILED: a DBA takes it from here, with the reason and the action.
        denied = response.status == ToolCallStatus.DENIED
        verb = "did not act" if denied else "tried, but the action failed"
        await self._escalate(
            incident,
            expected=IncidentState.REMEDIATING,
            event="ACTION_REFUSED" if denied else "ACTION_FAILED",
            payload={
                "request_id": request_id,
                "failure_code": response.failure_code,
                "message": response.message,
            },
            text=(
                f"⚠️ **Escalated to the DBA team** — Numi {verb}: {response.message}\n"
                f"Recommended: {remediation.description}"
            ),
        )

    async def reconsider(self, incident: IncidentView, server: MonitoredServer) -> bool:
        """An escalated incident where Numi never attempted anything gets one
        more look when a safe action has since become possible — the head
        blocker went idle, or the policy changed. Never for an incident where
        an action was tried (refused, failed, unresolved, or rejected by a
        DBA): `action_request_ids` is only ever set when one was. The
        Gateway still decides, exactly as for a first attempt."""
        if (
            incident.state != IncidentState.ESCALATED
            or incident.action_request_ids
            or incident.candidate_action  # an action was proposed and deliberately not run
            or incident.incident_id in self._running
            or propose(incident, server) is None
        ):
            return False
        try:
            current = await self._tools.update_incident(
                incident.incident_id,
                IncidentUpdateRequest(
                    expected_state=IncidentState.ESCALATED, state=IncidentState.DIAGNOSED
                ),
            )
        except IncidentStateConflict:
            return False
        await self._incidents.record(
            incident.incident_id, "RECONSIDERED", {"reason": "a safe action is now possible"}
        )
        logger.info("incident_reconsidered", incident_id=incident.incident_id)
        await self._incidents.post_in_thread(
            current or incident,
            "🔁 **Reconsidered** — a safe automatic action is possible now, so Numi is taking "
            "this back from the escalation.",
        )
        self._spawn(incident.incident_id, self.act(current or incident, server))
        return True

    # -- verify ---------------------------------------------------------

    async def verify(
        self,
        incident: IncidentView,
        server: MonitoredServer,
        remediation: Remediation,
        request_id: str,
        *,
        unattended: bool,
        expected: IncidentState = IncidentState.REMEDIATING,
    ) -> None:
        incident_id = incident.incident_id
        if expected != IncidentState.VERIFYING:
            try:
                await self._tools.update_incident(
                    incident_id,
                    IncidentUpdateRequest(expected_state=expected, state=IncidentState.VERIFYING),
                )
            except IncidentStateConflict:
                return
        cleared, detail = await self._recheck(server, remediation)
        if cleared:
            try:
                current = await self._tools.update_incident(
                    incident_id,
                    IncidentUpdateRequest(
                        expected_state=IncidentState.VERIFYING,
                        state=IncidentState.RESOLVED,
                        resolved_at=dt.datetime.now(dt.UTC),
                    ),
                )
            except IncidentStateConflict:
                current = None
            await self._incidents.record(incident_id, "VERIFIED", {"detail": detail})
            await self._incidents.post_in_thread(
                current or incident, f"✅ **Resolved** — verified with a fresh check: {detail}."
            )
        else:
            await self._escalate(
                incident,
                expected=IncidentState.VERIFYING,
                event="UNRESOLVED",
                payload={"detail": detail},
                text=f"⚠️ **Still not fixed** after the action — {detail}. Escalated to the DBA team.",
            )
        if unattended:
            await self._tools.record_autonomy_outcome(
                request_id=request_id,
                server_id=server.server_id,
                tool_id=remediation.tool_id,
                outcome="VERIFIED" if cleared else "UNRESOLVED",
                incident_id=incident_id,
            )
        logger.info(
            "incident_verified", incident_id=incident_id, cleared=cleared, unattended=unattended
        )

    async def _recheck(self, server: MonitoredServer, remediation: Remediation) -> tuple[bool, str]:
        """A fresh read after the action. For ending a head blocker: is that
        session still heading a chain?"""
        if remediation.tool_id != KILL_SESSION:
            return False, "Numi has no way to verify this action automatically"
        await asyncio.sleep(self.verify_settle_seconds)
        detail = "Numi couldn't read blocking on the server to confirm"
        for attempt in range(_VERIFY_ATTEMPTS):
            if attempt:
                await asyncio.sleep(self.verify_interval_seconds)
            result = await self._prober.call(server, BLOCKING_TOOL, reason="Numi verification")
            if not result.ok:
                detail = f"Numi couldn't read blocking on the server to confirm ({result.error_code})"
                continue
            chains = analyze_blocking(result.rows)
            still = chain_headed_by(chains, remediation.session_id)
            waiting = sum(len(c.blocked_session_ids) for c in chains)
            if still is None:
                return True, (
                    f"session {remediation.session_id} is no longer blocking anyone; "
                    f"{waiting} session(s) are blocked on {server.server_id} now"
                )
            detail = (
                f"session {remediation.session_id} is still blocking "
                f"{len(still.blocked_session_ids)} session(s)"
            )
        return False, detail

    async def _resume_after_restart(self, incident: IncidentView, server: MonitoredServer) -> None:
        """REMEDIATING or VERIFYING when Numi restarted: the action may or
        may not have run. Never re-run it — verify what the server shows."""
        if not incident.candidate_action or not incident.action_request_ids:
            await self._escalate(
                incident,
                expected=incident.state,
                event="RESUME_WITHOUT_ACTION_RECORD",
                text="⚠️ **Escalated** — Numi restarted mid-action and has no record of what it ran.",
            )
            return
        await self._incidents.record(
            incident.incident_id, "RESUMED_AFTER_RESTART", {"state": incident.state}
        )
        await self.verify(
            incident,
            server,
            Remediation.from_dict(incident.candidate_action),
            incident.action_request_ids[0],
            unattended=incident.approval_id is None,
            expected=incident.state,
        )

    # -- a DBA's decision on an incident's approval card ------------------

    async def handle_approval(
        self,
        incident: IncidentView,
        *,
        approval_id: str,
        decision: str,
        channel: str,
        channel_account_id: str,
    ) -> AgentReply:
        """The reply goes back to Channels, which posts it in the incident
        thread and collapses the card."""
        current = await self._tools.get_incident(incident.incident_id)
        if (
            current is None
            or current.state != IncidentState.AWAITING_APPROVAL
            or current.approval_id != approval_id
        ):
            state = (
                current.state.value.replace("_", " ").lower()
                if current is not None and current.state
                else "closed"
            )
            return AgentReply(
                text=f"This card is out of date — the incident is now {state}. Nothing was run.",
                status="error",
                approval_superseded=True,
            )
        incident_id = current.incident_id
        if decision != "approve":
            result = await self._tools.reject(approval_id, channel, channel_account_id)
            if result.get("status") == "ERROR":
                return AgentReply(
                    text=f"The rejection wasn't accepted: {result.get('detail')}",
                    status="error",
                    approval_still_pending=True,
                )
            await self._escalate(
                current,
                expected=IncidentState.AWAITING_APPROVAL,
                event="APPROVAL_REJECTED",
                payload={"by": channel_account_id},
                text=None,
            )
            return AgentReply(
                text="❌ Rejected — Numi won't run it. The incident stays open for the DBA team."
            )

        result = await self._tools.approve(approval_id, channel, channel_account_id)
        status = result.get("status")
        if status == "ERROR":
            return AgentReply(
                text=f"The approval wasn't accepted: {result.get('detail')}",
                status="error",
                approval_still_pending=True,
            )
        if status != "APPROVED":
            return AgentReply(
                text="Approval recorded — a second approver is still needed before Numi runs it.",
                approval_still_pending=True,
            )
        await self._incidents.record(incident_id, "APPROVED", {"by": channel_account_id})
        try:
            await self._tools.update_incident(
                incident_id,
                IncidentUpdateRequest(
                    expected_state=IncidentState.AWAITING_APPROVAL, state=IncidentState.REMEDIATING
                ),
            )
        except IncidentStateConflict:
            return AgentReply(
                text="Approved, but the incident moved on meanwhile — nothing was run.",
                status="error",
            )
        remediation = Remediation.from_dict(current.candidate_action or {})
        request_id = (current.action_request_ids or [f"{incident_id}:{remediation.step}"])[0]
        response = await self._submit(current, remediation, request_id, approval_id=approval_id)
        if response.status != ToolCallStatus.EXECUTED:
            await self._escalate(
                current,
                expected=IncidentState.REMEDIATING,
                event="ACTION_FAILED",
                payload={"failure_code": response.failure_code, "message": response.message},
                text=None,
            )
            return AgentReply(
                text=(
                    f"Approved, but the action didn't run: {response.message} "
                    "Escalated to the DBA team."
                ),
                status="error",
            )
        await self._incidents.record(
            incident_id, "ACTION_EXECUTED", {"request_id": request_id, "unattended": False}
        )
        server = self.servers.get(current.server_id or "")
        if server is not None:
            self._spawn(
                incident_id,
                self.verify(current, server, remediation, request_id, unattended=False),
            )
        return AgentReply(
            text=(
                f"✅ Approved — Numi ran it: {remediation.description} Verifying now; the "
                "result will follow in this thread."
            )
        )

    # -- helpers --------------------------------------------------------

    async def _escalate(
        self,
        incident: IncidentView,
        *,
        expected: IncidentState | None,
        event: str,
        text: str | None,
        payload: dict | None = None,
    ) -> None:
        try:
            await self._tools.update_incident(
                incident.incident_id,
                IncidentUpdateRequest(expected_state=expected, state=IncidentState.ESCALATED),
            )
        except IncidentStateConflict:
            return
        await self._incidents.record(incident.incident_id, event, payload or {})
        await self._incidents.record(incident.incident_id, "ESCALATED", {"reason": event})
        logger.info("incident_escalated", incident_id=incident.incident_id, reason=event)
        if text:
            await self._incidents.post_in_thread(incident, text)

    def _spawn(self, incident_id: str, coro) -> None:
        async def guarded():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "incident_response_failed",
                    incident_id=incident_id,
                    error_type=type(exc).__name__,
                    error=str(exc),
                    exc_info=True,
                )

        task = asyncio.create_task(guarded(), name=f"verify-{incident_id}")
        self._running[incident_id] = task
        task.add_done_callback(lambda _t: self._running.pop(incident_id, None))


def _target_summary(target: dict) -> str:
    parts = [str(target[k]) for k in ("instance", "database") if target.get(k)]
    if target.get("session_id"):
        parts.append(f"session {target['session_id']}")
    return " / ".join(parts)


def incident_database(incident: IncidentView) -> str | None:
    """The one database the incident's evidence names (a blocking chain's,
    or the long-running queries'), or None when it names none or several."""
    evidence = incident.evidence or {}
    names = {str(c.get("database_name") or "") for c in evidence.get("chains") or []}
    names |= {str(q.get("database") or "") for q in evidence.get("queries") or []}
    names.discard("")
    return names.pop() if len(names) == 1 else None


def problem_statement(incident: IncidentView, peers=()) -> str:
    """What the investigation is asked. Facts from the detector only — no
    instructions about tone or format, which would otherwise end up in
    investigation memory and colour later, unrelated investigations.
    `peers` are the other incidents correlated with this one."""
    lines = [
        f"Numi's monitor detected: {incident.title}. {incident.summary or ''}".strip(),
    ]
    lines.extend(evidence_lines(incident.kind or "", incident.evidence or {}))
    if peers:
        lines.append("At the same time, on related servers (possibly the same cause):")
        lines.extend(f"- {p.title}: {p.summary or ''}".rstrip(": ") for p in peers[:5])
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
