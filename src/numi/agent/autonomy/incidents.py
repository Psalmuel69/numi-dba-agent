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
                                                        severity went up, or
                                                        another session is now
                                                        the head blocker
  kind evaluated and quiet for K cycles in a row     -> RECOVERED, post it

An incident in REMEDIATING or VERIFYING belongs to whatever is acting on
it; the monitor never closes it underneath that.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Protocol

from numi.agent.autonomy.capacity import capacity_lines
from numi.agent.autonomy.correlation import find_peers
from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
from numi.agent.autonomy.priority import priority_for, rank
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

# The same condition this many times in 7 days is labelled recurring.
RECURRING_THRESHOLD = 3

# A new head blocker on an open incident is its own alert in the channel, at
# most this often per incident; any sooner ones go in the incident's thread.
_NEW_BLOCKER_ALERT_INTERVAL = dt.timedelta(minutes=10)

# States whose incident is being acted on; the monitor leaves them alone.
_OWNED_STATES = frozenset({IncidentState.REMEDIATING, IncidentState.VERIFYING})

# Incidents about whether Numi can check a server at all. Only a check of
# that server clears one, so once it stops being watched it never would.
_REACHABILITY_KINDS = frozenset(
    {SignalKind.SERVER_UNREACHABLE.value, SignalKind.MONITORING_BLIND.value}
)


class IncidentNotifier(Protocol):
    async def post(
        self,
        *,
        channel_id: str,
        text: str,
        thread_ts: str = "",
        approval_card=None,
        mention: str = "",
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
        # incident_id -> when a new head blocker was last alerted.
        self._new_blocker_alerted: dict[str, dt.datetime] = {}
        # server_id -> MonitoredServer, for correlation across servers; set
        # by the runtime once it knows them.
        self.servers: dict[str, MonitoredServer] = {}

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
                await self._resight(existing, signal, server)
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
        priority = priority_for(severity=signal.severity, server=server, evidence=signal.evidence)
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
                priority=priority,
            )
        )
        logger.info(
            "incident_opened",
            incident_id=incident.incident_id,
            server_id=signal.server_id,
            kind=signal.kind.value,
            severity=signal.severity,
            priority=priority,
        )
        await self.record(
            incident.incident_id,
            "DETECTED",
            {"summary": signal.summary, "evidence": signal.evidence},
        )
        recurrence = await self._recurrence(incident)
        text = format_opened(incident, server, signal)
        if recurrence >= RECURRING_THRESHOLD:
            await self.record(incident.incident_id, "RECURRING", {"count_7d": recurrence})
            text += f"\n🔁 Recurring: the {_ordinal(recurrence)} time in 7 days."
        thread_ts = await self._post(text, mention=_mention_for(priority))
        if thread_ts:
            incident = (
                await self._tools.update_incident(
                    incident.incident_id, IncidentUpdateRequest(slack_thread_ts=thread_ts)
                )
                or incident
            )
        try:
            incident = await self._correlate(incident) or incident
        except Exception as exc:  # noqa: BLE001 — grouping is a convenience, never a blocker
            logger.warning("incident_correlation_failed", error=str(exc))
        return incident

    async def _recurrence(self, incident: IncidentView) -> int:
        """How many incidents with this fingerprint (this one included)
        were opened in the last 7 days."""
        if not incident.fingerprint:
            return 1
        try:
            history = await self._tools.list_incidents(
                fingerprint=incident.fingerprint, since_minutes=7 * 24 * 60, limit=200
            )
        except Exception:  # noqa: BLE001 — a label, never a blocker
            return 1
        return max(len(history), 1)

    async def _correlate(self, incident: IncidentView) -> IncidentView | None:
        """Group this new incident with open incidents on related servers, or
        of the same shared-cause kind, opened within the correlation window
        (see agent.autonomy.correlation)."""
        recent = await self._tools.list_incidents(open_only=True, since_minutes=30, limit=200)
        peers = find_peers(incident, recent, self.servers)
        if not peers:
            return None
        existing_group = next((p.group_id for p in peers if p.group_id), None)
        members = [*peers, incident]
        group_id = existing_group or min(
            members, key=lambda i: (i.detected_at or i.created_at or dt.datetime.max.replace(tzinfo=dt.UTC))
        ).incident_id
        updated = incident
        for member in members:
            if member.group_id == group_id:
                continue
            result = await self._tools.update_incident(
                member.incident_id, IncidentUpdateRequest(group_id=group_id)
            )
            if member.incident_id == incident.incident_id and result is not None:
                updated = result
            await self.record(member.incident_id, "CORRELATED", {"group_id": group_id})
        listing = "; ".join(
            f"`{m.incident_id}` {m.title} ({m.priority or 'P4'})"
            for m in sorted(members, key=lambda m: rank(m.priority))
        )
        logger.info("incidents_correlated", group_id=group_id, members=[m.incident_id for m in members])
        if existing_group is None:
            await self._post(
                f"🔗 **Correlated incidents** — {len(members)} happening together, probably one "
                f"cause, investigated together: {listing}"
            )
        else:
            await self.post_in_thread(
                updated,
                f"🔗 Part of a group of {len(members)} related incidents, investigated together: "
                f"{listing}",
            )
        return updated

    async def _resight(
        self, incident: IncidentView, signal: Signal, server: MonitoredServer | None = None
    ) -> None:
        severity_raised = _SEVERITY_RANK.get(signal.severity, 0) > _SEVERITY_RANK.get(
            incident.severity, 0
        )
        new_priority = None
        if server is not None:
            computed = priority_for(severity=signal.severity, server=server, evidence=signal.evidence)
            if rank(computed) < rank(incident.priority):
                new_priority = computed
        await self._tools.update_incident(
            incident.incident_id,
            IncidentUpdateRequest(
                last_seen_at=dt.datetime.now(dt.UTC),
                occurrences=(incident.occurrences or 1) + 1,
                evidence=signal.evidence,
                summary=signal.summary,
                severity=signal.severity if severity_raised else None,
                priority=new_priority,
            ),
        )
        changes: list[str] = []
        if new_priority is not None:
            await self.record(
                incident.incident_id,
                "PRIORITY_RAISED",
                {"from": incident.priority, "to": new_priority},
            )
            changes.append(f"Priority raised from {incident.priority or 'P4'} to **{new_priority}**")
        if severity_raised:
            await self.record(
                incident.incident_id,
                "SEVERITY_RAISED",
                {"from": incident.severity, "to": signal.severity, "summary": signal.summary},
            )
            changes.append(f"Severity raised from {incident.severity} to **{signal.severity}**")
        if changes:
            # One message for both, so a P1 escalation is a single ping.
            await self._post(
                f"{'; '.join(changes)}: {signal.summary}",
                thread_ts=incident.slack_thread_ts or "",
                mention=_mention_for(new_priority),
            )
        await self._alert_new_blocker(incident, signal)

    async def _alert_new_blocker(self, incident: IncidentView, signal: Signal) -> None:
        """The incident is "blocking on this server", whoever causes it. When
        a session that wasn't a head blocker at the last sighting now is, say
        so: the DBA may have ended the first one and think it's over."""
        if signal.kind != SignalKind.BLOCKING_CHAIN:
            return
        chains = {str(c.get("head_session_id")): c for c in signal.evidence.get("chains") or []}
        before = [str(c.get("head_session_id")) for c in (incident.evidence or {}).get("chains") or []]
        new = [head for head in chains if head not in before]
        if not before or not new:
            return
        gone = [head for head in before if head not in chains]
        await self.record(incident.incident_id, "NEW_BLOCKER", {"new": new, "no_longer_blocking": gone})
        logger.info(
            "incident_new_blocker", incident_id=incident.incident_id, server_id=signal.server_id, new=new
        )
        lines = [f"🚨 **New blocker on {signal.server_id}** — session {', '.join(new)}"]
        if gone:
            lines.append(f"No longer blocking: session {', '.join(gone)}.")
        shown = evidence_lines(signal.kind.value, {"chains": [chains[head] for head in new]})
        lines.extend(f"• {line}" for line in shown)
        lines.append(
            f"Part of incident `{incident.incident_id}`. To end it, ask me to "
            f"“end session {new[0]} on {signal.server_id}”; it needs your approval."
        )
        now = dt.datetime.now(dt.UTC)
        last = self._new_blocker_alerted.get(incident.incident_id)
        in_channel = last is None or now - last >= _NEW_BLOCKER_ALERT_INTERVAL
        if in_channel:
            self._new_blocker_alerted[incident.incident_id] = now
        await self._post(
            "\n".join(lines),
            thread_ts="" if in_channel else incident.slack_thread_ts or "",
            mention=_mention_for(incident.priority) if in_channel else "",
        )

    async def _recover(self, incident: IncidentView, quiet: int) -> None:
        now = dt.datetime.now(dt.UTC)
        self._quiet.pop(incident.incident_id, None)
        self._new_blocker_alerted.pop(incident.incident_id, None)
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

    async def close_unwatched(self, watched: set[str]) -> list[str]:
        """Close open can't-reach incidents (unreachable, can't check) on
        servers no longer watched: nothing would ever check them again, so
        they would stay open for good. If the server is watched again and
        the problem is still there, a new incident opens. Returns the ids
        closed."""
        closed: list[str] = []
        for incident in await self._tools.list_incidents(open_only=True, limit=500):
            if (
                incident.kind not in _REACHABILITY_KINDS
                or incident.server_id in watched
                or incident.state in _OWNED_STATES
            ):
                continue
            try:
                await self._tools.update_incident(
                    incident.incident_id,
                    IncidentUpdateRequest(
                        expected_state=incident.state,
                        state=IncidentState.RECOVERED,
                        resolved_at=dt.datetime.now(dt.UTC),
                    ),
                )
            except IncidentStateConflict:
                continue
            self._quiet.pop(incident.incident_id, None)
            await self.record(
                incident.incident_id, "CLOSED_UNWATCHED", {"server_id": incident.server_id}
            )
            await self._post(
                f"✅ **Closed** — Numi no longer watches {incident.server_id}, so this can't be "
                "checked any more. If it's watched again and the problem is still there, a new "
                "incident opens.",
                thread_ts=incident.slack_thread_ts or "",
            )
            closed.append(incident.incident_id)
        if closed:
            logger.info("incidents_closed_unwatched", incident_ids=closed)
        return closed

    async def post(self, text: str) -> str | None:
        """A new top-level message in the incident channel; returns its ts."""
        return await self._post(text)

    async def post_in_thread(self, incident: IncidentView, text: str, *, approval_card=None) -> None:
        """Reply in the incident's Slack thread (or as a top-level message
        if it never got one, e.g. Slack was down when it opened)."""
        await self._post(text, thread_ts=incident.slack_thread_ts or "", approval_card=approval_card)

    async def record(self, incident_id: str, event_type: str, payload: dict[str, Any]) -> None:
        await self._tools.append_incident_event(
            incident_id, IncidentEventCreateRequest(event_type=event_type, payload=payload)
        )

    async def _post(
        self, text: str, *, thread_ts: str = "", approval_card=None, mention: str = ""
    ) -> str | None:
        if self._notifier is None or not self._channel_id:
            return None
        extra: dict[str, Any] = {"approval_card": approval_card} if approval_card is not None else {}
        if mention:
            extra["mention"] = mention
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


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _mention_for(priority: str | None) -> str:
    """Only P1 pings the channel. Channels adds the @here itself; nothing in
    the message text can (see channels.slack.blocks.to_slack_mrkdwn)."""
    return "here" if priority == "P1" else ""


def format_opened(incident: IncidentView, server: MonitoredServer, signal: Signal) -> str:
    priority = incident.priority or "P4"
    lines = [
        f"🚨 **[{priority}] {signal.title}** — {signal.severity}, {server.environment}",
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
    if kind == "LONG_RUNNING_QUERY":
        return [
            f"Session {q.get('session_id')}"
            + (f" ({q['database']})" if q.get("database") else "")
            + f", running {_duration(int(q.get('duration_seconds') or 0))}: "
            f"`{_one_line(q.get('query_text') or '', 160)}`"
            for q in (evidence.get("queries") or [])[:3]
        ]
    if kind == "CAPACITY_RISK":
        return capacity_lines(evidence)
    if kind == "MAINTENANCE_DUE":
        from numi.agent.autonomy.maintenance import maintenance_lines

        return maintenance_lines(evidence)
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
