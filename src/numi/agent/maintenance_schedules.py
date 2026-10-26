"""Maintenance DBAs schedule from chat: the Agent's half.

Numi suggests maintenance (agent.autonomy.maintenance) but never schedules
it itself. A DBA asks in chat, e.g. "schedule a statistics update on
postgres-dev-02 TestDatabase every night at 2am", and:

1. `ScheduleChat` reads the request (one structured LLM call) and sends it
   to the Gateway, which decides everything (gateway.domain.
   maintenance_schedules). A request missing something the rules need (a
   production change ticket, an end date, when) is answered with a
   question, and the DBA's reply completes it.
2. The reply carries a card. In development the owner confirms it; in
   production (or wherever the policy wants approval) the owner or any DBA
   allowed to run those operations there approves it.
3. `MaintenanceScheduleRunner` asks the Gateway every minute which runs are
   open and claims each once. A run reads what is stale or fragmented at
   that moment, runs the worst few one at a time as the schedule's owner,
   re-checks each, records the run on the Jobs page and posts the outcome
   where the schedule was made.

DBAs can list, pause, resume and cancel schedules from chat
(/maintenance schedules|pause|resume|cancel <id>, or in plain words).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from numi.agent.autonomy.maintenance import (
    MAX_REBUILD_PAGES,
    _fragmentation_detail,
    _num,
    _staleness_detail,
)
from numi.agent.context_manager import history_text
from numi.agent.reply import AgentReply, ApprovalCard
from numi.common.ids import new_id
from numi.common.maintenance import SYSTEM_DATABASES
from numi.common.models.maintenance_schedule import MaintenanceScheduleCreate
from numi.common.models.tool import ToolCallRequest, ToolCallResponse, ToolCallStatus
from numi.common.observability import get_logger

logger = get_logger(__name__)

POLL_SECONDS = 60
# Every write is the Gateway's "critical" rate tier (2 a minute per user,
# config/rate_limits.yaml): a run's writes are spaced out, and one the
# limiter turns away waits and tries again (while the run is open).
WRITE_SPACING_SECONDS = 31
RATE_LIMIT_RETRIES = 3
PENDING_ANSWER_MINUTES = 30
SCHEDULE_ID = re.compile(r"\bmsch_[0-9A-Za-z]{26}\b")
_CREATE_VERB = re.compile(
    r"\b(schedule|reschedule|set\s*up|plan|book|arrange|automate|nightly|weekly|daily|tonight|"
    r"tomorrow|weekends?|weeknights?|every\s+(day|night|morning|evening|week|weekend|weeknight|"
    r"weekday|monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b",
    re.IGNORECASE,
)
_MAINTENANCE_WORD = re.compile(
    r"\b(maintenance|statistics|stats|index(es)?|indices|re-?index\w*|rebuild\w*|defrag\w*)\b",
    re.IGNORECASE,
)
_QUESTION = re.compile(
    r"^\s*(why|what|how|when|where|who|which|did|does|do|is|are|was|were|has|have|had)\b",
    re.IGNORECASE,
)
_LIST = re.compile(
    r"\b(maintenance\s+(schedules?|jobs?)|scheduled\s+maintenance|maintenance\s+(is|are)\s+scheduled)\b",
    re.IGNORECASE,
)
_MANAGE = {
    "cancel": re.compile(r"\b(cancel|stop|delete|remove|drop)\b", re.IGNORECASE),
    "pause": re.compile(r"\b(pause|suspend|hold)\b", re.IGNORECASE),
    "resume": re.compile(r"\b(resume|unpause|re-?enable|restart)\b", re.IGNORECASE),
}
# "the nightly maintenance", "the schedule on X": an existing schedule.
_EXISTING = re.compile(r"\b(schedules?|scheduled|nightly|weekly|daily)\b", re.IGNORECASE)
_NEVER_MIND = re.compile(r"^\s*(cancel|never\s*mind|forget\s+it|no|nope|stop)\W*$", re.IGNORECASE)
# CHG-4521, INC0012345, RFC-1234 — three digits or more, so a server name
# like postgres-dev-02 never reads as one.
_TICKET_LIKE = re.compile(r"\b[A-Za-z]{2,10}-?\d{3,}\b")
# A reply that starts like a new request isn't the answer to our question.
_NEW_REQUEST = re.compile(
    r"^\s*(investigate|check|show|list|find|kill|analy[sz]e|explain|look|run|tell|give|"
    r"why|what|how|where|who|which|is|are|did|does|do)\b",
    re.IGNORECASE,
)
_ANSWER_MAX_CHARS = 60
_ASK = {
    "change_ticket": "Which change ticket covers it?",
    "ends_on": "Until when should it run (at most 30 days for production)?",
    "when": "When should it run? For example: tonight at 2am, every night at 1am, or weekends at 11pm.",
    "server": "Which server should it run on?",
    "databases": "Which database should it run on (or say all databases)?",
}
_DONE, _NOT_NEEDED, _FAILED, _REFUSED, _SKIPPED = "done", "not_needed", "failed", "refused", "skipped"


def _answers(message: str) -> bool:
    """Whether a reply reads as the answer to the question Numi just asked
    (a ticket, a date, a server...) rather than a new request."""
    ticket = bool(_TICKET_LIKE.search(message))
    if _NEW_REQUEST.match(message) and not ticket:
        return False
    return ticket or len(message) <= _ANSWER_MAX_CHARS


def looks_like_a_schedule_request(message: str, earlier: str = "") -> bool:
    """Cheap first filter before the LLM reads it; the LLM still decides.
    The maintenance itself may be named in the recent conversation
    (`earlier`): "schedule that for Sunday 2am"."""
    if _QUESTION.search(message) and not _LIST.search(message):
        return False
    return bool(
        _CREATE_VERB.search(message)
        and (_MAINTENANCE_WORD.search(message) or _MAINTENANCE_WORD.search(earlier))
    )


def card_for(view: dict[str, Any], now: dt.datetime) -> ApprovalCard:
    approve = view["status"] == "PENDING_APPROVAL"
    expires = _parse(view.get("expires_at"))
    return ApprovalCard(
        approval_id=view["schedule_id"],
        tool_id="maintenance schedule",
        target_summary=_where(view),
        reason=f"{view['what'].capitalize()}: {view['description']}",
        risk_level=view["environment"],
        blast_radius=f"Up to {view['max_items']} table(s) per run, whatever is stale or fragmented then",
        expires_in_seconds=int((expires - now).total_seconds()) if expires else 600,
        title="MAINTENANCE SCHEDULE NEEDS APPROVAL" if approve else "CONFIRM MAINTENANCE SCHEDULE",
        approve_label="Approve" if approve else "Confirm",
        reject_label="Reject" if approve else "Cancel",
    )


class ScheduleChat:
    def __init__(self, tool_client, settings):
        self._tools = tool_client
        self._settings = settings

    # -- the chat side ------------------------------------------------------

    async def handle(
        self, state, message: str, channel: str, channel_account_id: str, llm
    ) -> AgentReply | None:
        """A reply when the message is about maintenance schedules, else None."""
        stripped = message.strip()
        pending = self._pending(state)
        if pending is not None:
            if _NEVER_MIND.match(stripped):
                state.pending_schedule_request = None
                return AgentReply(text="OK — nothing was scheduled.")
            if _answers(stripped):
                text = f"{pending['text']}\n{stripped}"
                return await self._create(state, text, channel, channel_account_id, llm, answering=True)
            state.pending_schedule_request = None  # a new request: the old one is dropped
        managing = next((d for d, p in _MANAGE.items() if p.search(stripped)), None)
        schedule_id = _schedule_id(stripped)
        if schedule_id and managing:
            return await self.decide(schedule_id, managing, channel, channel_account_id)
        if managing and _MAINTENANCE_WORD.search(stripped) and _EXISTING.search(stripped):
            return await self._manage_by_server(stripped, managing, channel, channel_account_id)
        if looks_like_a_schedule_request(stripped, history_text(state)):
            return await self._create(state, stripped, channel, channel_account_id, llm, answering=False)
        if _LIST.search(stripped):
            return await self.list_reply()
        return None

    async def command(self, args: str, channel: str, channel_account_id: str) -> AgentReply:
        """/maintenance schedules | pause|resume|cancel|confirm|approve|reject <id>"""
        parts = args.split()
        if not parts or parts[0] in ("schedules", "schedule", "list"):
            return await self.list_reply()
        verb, schedule_id = parts[0].lower(), _schedule_id(" ".join(parts[1:])) if len(parts) > 1 else None
        decision = {"confirm": "approve", "approve": "approve", "reject": "reject"}.get(verb, verb)
        if decision not in ("approve", "reject", "pause", "resume", "cancel") or schedule_id is None:
            return AgentReply(
                text="Use /maintenance schedules, or /maintenance pause|resume|cancel <schedule id>.",
                status="clarification",
            )
        return await self.decide(schedule_id, decision, channel, channel_account_id)

    async def decide(
        self, schedule_id: str, decision: str, channel: str, channel_account_id: str
    ) -> AgentReply:
        """A click on a schedule's card, or a typed decision."""
        result = await self._tools.decide_maintenance_schedule(
            schedule_id, decision, channel, channel_account_id
        )
        now = dt.datetime.now(dt.UTC)
        if "error" in result:
            current = await self._tools.get_maintenance_schedule(schedule_id)
            still_pending = current.get("status") in ("PENDING_CONFIRMATION", "PENDING_APPROVAL")
            return AgentReply(
                text=f"That didn't go through: {result['error']}",
                status="error",
                approval_still_pending=still_pending,
                approval_superseded=not still_pending and "error" not in current,
            )
        status = result["status"]
        sid = result["schedule_id"]
        if status == "ACTIVE" and decision == "approve":
            who = f" Approved by {result['approver']}." if result.get("approver") else ""
            first = _when(result.get("next_run_at"), result, now)
            return AgentReply(
                text=f"✅ Scheduled `{sid}`: {result['what']} on {_where(result)}, "
                f"{_lower(result['description'])}.{who} First run {first}. "
                "I'll post the result here after each run."
            )
        if status == "ACTIVE":
            return AgentReply(
                text=f"▶️ Resumed `{sid}`. Next run {_when(result.get('next_run_at'), result, now)}."
            )
        if status == "PAUSED":
            return AgentReply(text=f"⏸️ Paused `{sid}`. Resume it with `/maintenance resume {sid}`.")
        if status == "REJECTED":
            return AgentReply(text=f"❌ Rejected `{sid}` — nothing will run.")
        return AgentReply(text=f"❌ Cancelled `{sid}` — nothing will run.")

    async def list_reply(self) -> AgentReply:
        try:
            items = await self._tools.list_maintenance_schedules(
                statuses=["PENDING_CONFIRMATION", "PENDING_APPROVAL", "ACTIVE", "PAUSED"]
            )
        except Exception as exc:  # noqa: BLE001 — a status command must never 500
            logger.warning("maintenance_schedules_list_failed", error=str(exc))
            return AgentReply(text="I couldn't read the schedules from the Gateway just now.", status="error")
        if not items:
            return AgentReply(
                text="No maintenance is scheduled. Ask me to schedule some, e.g. "
                "“schedule statistics updates on <server> every night at 2am”."
            )
        now = dt.datetime.now(dt.UTC)
        lines = ["**Maintenance schedules**"]
        for v in items:
            extra = [v["status_words"]]
            if v.get("last_run_at"):
                extra.append(f"last run {_when(v['last_run_at'], v, now)} (its outcome is on the Jobs page)")
            if v["status"] == "ACTIVE" and v.get("next_run_at"):
                extra.append(f"next run {_when(v['next_run_at'], v, now)}")
            extra.append(f"owner {v['owner']['display']}")
            if v.get("approver"):
                extra.append(f"approved by {v['approver']}")
            if v.get("change_ticket"):
                extra.append(f"ticket {v['change_ticket']}")
            lines.append(
                f"• `{v['schedule_id']}` — {v['what']} on {_where(v)} — {v['description']} — "
                + "; ".join(extra)
            )
        lines.append("Pause, resume or cancel one with `/maintenance pause|resume|cancel <id>`.")
        return AgentReply(text="\n".join(lines))

    async def handle_intent(
        self, state, kind: str, message: str, channel: str, channel_account_id: str, llm
    ) -> AgentReply | None:
        """A schedule request the intent pass recognized in words the
        patterns in `handle` don't know. Pausing, resuming or cancelling
        needs the schedule's id or server named: never a guess."""
        if kind == "list":
            return await self.list_reply()
        if kind == "schedule":
            return await self._create(state, message, channel, channel_account_id, llm, answering=False)
        schedule_id = _schedule_id(message)
        if schedule_id:
            return await self.decide(schedule_id, kind, channel, channel_account_id)
        return await self._manage_by_server(message, kind, channel, channel_account_id, guess=False)

    async def _manage_by_server(
        self, message: str, decision: str, channel: str, channel_account_id: str, *, guess: bool = True
    ) -> AgentReply:
        try:
            items = await self._tools.list_maintenance_schedules(
                statuses=["PENDING_CONFIRMATION", "PENDING_APPROVAL", "ACTIVE", "PAUSED"]
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("maintenance_schedules_list_failed", error=str(exc))
            return AgentReply(text="I couldn't read the schedules from the Gateway just now.", status="error")
        if not items:
            return AgentReply(text="No maintenance is scheduled, so there's nothing to change.")
        named = [v for v in items if v["server_id"].lower() in message.lower()]
        if not named and guess:
            named = items
        if len(named) == 1:
            return await self.decide(named[0]["schedule_id"], decision, channel, channel_account_id)
        listing = await self.list_reply()
        return AgentReply(text=f"Which one? Name its id.\n{listing.text}", status="clarification")

    async def _create(
        self, state, text: str, channel, channel_account_id, llm, *, answering: bool
    ) -> AgentReply | None:
        now = dt.datetime.now(dt.UTC)
        try:
            context = await self._context(now)
            if earlier := history_text(state):
                context += f"\n\nRecent conversation (oldest first):\n{earlier}"
            fields = await llm.extract_maintenance_schedule(message=text, context=context)
        except Exception as exc:  # noqa: BLE001 — every provider failed
            logger.warning("maintenance_schedule_read_failed", error=str(exc))
            return AgentReply(
                text="I couldn't read that request just now — please try again.", status="error"
            )
        if not fields or not fields.get("is_schedule_request"):
            if answering:
                state.pending_schedule_request = None
                return AgentReply(
                    text="I couldn't read that as a maintenance schedule, so nothing was scheduled.",
                    status="clarification",
                )
            return None
        missing = []
        if not fields.get("server"):
            missing.append("server")
        if not fields.get("kind") or not fields.get("time"):
            missing.append("when")
        if missing:
            return self._ask(state, text, missing)
        cadence = {
            "kind": fields.get("kind"),
            "time": fields.get("time"),
            "timezone": fields.get("timezone") or self._settings.maintenance_schedule_timezone,
            "date": fields.get("date"),
            "days": fields.get("days") or [],
            "starts_on": fields.get("starts_on"),
            "ends_on": fields.get("ends_on"),
        }
        operations = [
            o for o in fields.get("operations") or [] if o in ("update_statistics", "rebuild_index")
        ]
        request = MaintenanceScheduleCreate(
            channel=channel,
            channel_account_id=channel_account_id,
            conversation_id=state.conversation_id,
            server_id=str(fields["server"]),
            databases=[str(d) for d in fields.get("databases") or [] if str(d).lower() not in ("all", "*")],
            operations=operations or ["update_statistics", "rebuild_index"],  # type: ignore[arg-type]
            cadence=cadence,
            change_ticket=fields.get("change_ticket") or None,
            max_items=_max_items(fields.get("max_items")),
            request_text=text[:1000],
        )
        result = await self._tools.create_maintenance_schedule(request)
        if "error" in result:
            askable = [m for m in result.get("missing") or [] if m in _ASK]
            if askable:
                return self._ask(state, text, askable, said=result["error"])
            state.pending_schedule_request = None
            return AgentReply(text=f"I couldn't schedule that: {result['error']}", status="error")
        state.pending_schedule_request = None
        return self._created_reply(result, now)

    def _ask(self, state, text: str, missing: list[str], said: str = "") -> AgentReply:
        state.pending_schedule_request = {
            "text": text[-1000:],
            "missing": missing,
            "at": dt.datetime.now(dt.UTC).isoformat(),
        }
        question = said or " ".join(_ASK[m] for m in missing if m in _ASK)
        if said and not said.rstrip().endswith("?"):
            question += " " + " ".join(_ASK[m] for m in missing if m in _ASK)
        return AgentReply(text=question.strip(), status="clarification")

    def _pending(self, state) -> dict | None:
        pending = getattr(state, "pending_schedule_request", None)
        if not pending:
            return None
        asked = _parse(pending.get("at"))
        if asked is None or dt.datetime.now(dt.UTC) - asked > dt.timedelta(minutes=PENDING_ANSWER_MINUTES):
            state.pending_schedule_request = None
            return None
        return pending

    def _created_reply(self, view: dict[str, Any], now: dt.datetime) -> AgentReply:
        lines = [
            f"Here's the maintenance schedule `{view['schedule_id']}`:",
            f"• What: {view['what']}, up to {view['max_items']} table(s) per run — whatever is stale "
            "or fragmented when it runs",
            f"• Where: {_where(view)} ({view['environment']})",
            f"• When: {view['description']}; first run {_when(view.get('next_run_at'), view, now)}",
        ]
        if view.get("change_ticket"):
            lines.append(f"• Change ticket: {view['change_ticket']}")
        lines.append(f"• Runs as: {view['owner']['display']}")
        lines.extend(f"⚠️ {w}" for w in view.get("warnings") or [])
        if view["status"] == "PENDING_APPROVAL":
            lines.append(
                "It needs approval before it runs: you, or any DBA allowed to run these here, can "
                "approve it below."
            )
        else:
            lines.append("Confirm it below and it's set.")
        return AgentReply(
            text="\n".join(lines), status="approval_required", approval_card=card_for(view, now)
        )

    async def _context(self, now: dt.datetime) -> str:
        zone = self._settings.maintenance_schedule_timezone
        try:
            local = now.astimezone(ZoneInfo(zone))
        except Exception:  # noqa: BLE001 — a bad setting: say UTC
            zone, local = "UTC", now
        try:
            servers = await self._tools.list_servers()
        except Exception:  # noqa: BLE001 — the Gateway still checks the name
            servers = []
        known = "; ".join(
            f"{s.get('id')} ({s.get('environment')}"
            + (f", also called {', '.join(s.get('aliases') or [])}" if s.get("aliases") else "")
            + ")"
            for s in servers
            if s.get("status", "active") == "active"
        )
        return (
            f"Current date and time: {local:%A %Y-%m-%d %H:%M} in {zone} ({now:%Y-%m-%d %H:%M} UTC). "
            f"The schedule's timezone is {zone} unless the DBA names another.\n"
            f"Known servers: {known or 'unknown'}"
        )


# --- the runs -------------------------------------------------------------------------------------


@dataclass
class _Item:
    action: str
    database: str
    schema: str
    table: str
    index: str
    detail: str
    pages: int
    status: str = "pending"
    note: str = ""


@dataclass
class _Outcome:
    items: list[_Item] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class MaintenanceScheduleRunner:
    """Starts each schedule's open runs (claimed once, at the Gateway)."""

    def __init__(
        self,
        *,
        tool_client,
        publisher,
        settings,
        poll_seconds: int = POLL_SECONDS,
        write_spacing_seconds: float = WRITE_SPACING_SECONDS,
    ):
        self._tools = tool_client
        self._publisher = publisher
        self._settings = settings
        self._poll = poll_seconds
        self._spacing = write_spacing_seconds
        self._task: asyncio.Task | None = None
        self._running: dict[str, asyncio.Task] = {}

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        tasks = [t for t in (self._task, *self._running.values()) if t is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._task = None
        self._running.clear()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — try again next minute
                logger.warning(
                    "maintenance_schedule_tick_failed", error_type=type(exc).__name__, error=str(exc)
                )
            await asyncio.sleep(self._poll)

    async def tick(self) -> list[asyncio.Task]:
        started = []
        for due in await self._tools.due_maintenance_runs():
            schedule = due["schedule"]
            sid = schedule["schedule_id"]
            if sid in self._running:
                continue
            run_id = await self._tools.claim_maintenance_run(sid, due["occurrence_start"])
            if run_id is None:
                continue
            task = asyncio.create_task(self.run(schedule, run_id, _parse(due["occurrence_end"])))
            self._running[sid] = task
            task.add_done_callback(self._forget(sid))
            started.append(task)
        return started

    def _forget(self, schedule_id: str):
        def done(_task: asyncio.Task) -> None:
            self._running.pop(schedule_id, None)

        return done

    async def run(self, schedule: dict[str, Any], run_id: str, ends_at: dt.datetime | None) -> None:
        sid = schedule["schedule_id"]
        logger.info("maintenance_schedule_run_started", schedule_id=sid, server_id=schedule["server_id"])
        try:
            outcome = await self._run(schedule, ends_at)
        except Exception as exc:  # noqa: BLE001 — recorded, posted, never fatal
            logger.warning("maintenance_schedule_run_failed", schedule_id=sid, error=str(exc))
            await self._tools.finish_job_run(run_id, "failed", f"{type(exc).__name__}: {exc}"[:300])
            await self._post(schedule, f"⚠️ Scheduled maintenance `{sid}` on {_where(schedule)} failed: {exc}")
            return
        failed = [i for i in outcome.items if i.status in (_FAILED, _REFUSED)]
        await self._tools.finish_job_run(run_id, "failed" if failed else "succeeded", _detail(outcome))
        await self._post(schedule, _report(schedule, outcome))
        logger.info("maintenance_schedule_run_finished", schedule_id=sid, detail=_detail(outcome))

    async def _run(self, schedule: dict[str, Any], ends_at: dt.datetime | None) -> _Outcome:
        outcome = _Outcome()
        databases = list(schedule["databases"]) or await self._user_databases(schedule["server_id"])
        candidates: list[dict[str, Any]] = []
        for database in databases:
            response = await self._call(schedule, "database.get_maintenance_candidates", database, {}, None)
            if response.status == ToolCallStatus.EXECUTED:
                candidates.extend(
                    {**row, "database": database} for row in (response.result or {}).get("rows") or []
                )
            elif response.failure_code == "DATABASE_OFFLINE":
                outcome.notes.append(f"{database} is offline on purpose, so it was skipped.")
            else:
                outcome.notes.append(f"{database} couldn't be checked: {response.message}")
        outcome.items = plan_items(candidates, schedule["operations"], schedule["max_items"])
        wrote = False
        for item in outcome.items:
            if ends_at is not None and dt.datetime.now(dt.UTC) >= ends_at:
                item.status, item.note = _SKIPPED, "the run's time was up"
                continue
            if item.action == "rebuild_index" and item.pages > MAX_REBUILD_PAGES:
                item.status, item.note = (
                    _SKIPPED,
                    "too large for Numi to rebuild — schedule an online rebuild",
                )
                continue
            arguments = {
                "schema_name": item.schema,
                "table": item.table,
                "reason": f"Scheduled maintenance {schedule['schedule_id']} ({item.detail})"[:480],
            }
            if item.action == "rebuild_index":
                arguments["index_name"] = item.index
            if wrote:
                await asyncio.sleep(self._spacing)
            tool_id = f"database.{item.action}"
            response = await self._call(schedule, tool_id, item.database, arguments, item)
            for _ in range(RATE_LIMIT_RETRIES):
                if response.failure_code != "RATE_LIMITED":
                    break
                retry_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=self._spacing)
                if ends_at is not None and retry_at >= ends_at:
                    break
                await asyncio.sleep(self._spacing)
                response = await self._call(schedule, tool_id, item.database, arguments, item)
            wrote = True
            if response.status == ToolCallStatus.EXECUTED:
                verified = await self._verify(schedule, item)
                item.status = _DONE if verified else _FAILED
                item.note = "verified" if verified else "ran, but a fresh check still lists it"
            elif "no longer lists" in (response.message or ""):
                item.status, item.note = _NOT_NEEDED, "a fresh check no longer lists it"
            else:
                item.status = _FAILED if response.status == ToolCallStatus.FAILED else _REFUSED
                item.note = response.message or response.failure_code or "refused"
        return outcome

    async def _call(self, schedule, tool_id: str, database: str, arguments: dict, item: _Item | None):
        owner = schedule["owner"]
        target: dict[str, Any] = {
            "environment": schedule["environment"],
            "instance": schedule["server_id"],
            "database": database,
        }
        if item is not None:
            target.update({"schema": item.schema, "object": item.table})
        request = ToolCallRequest(
            tool_id=tool_id,
            arguments=arguments,
            target=target,
            reason=arguments.get("reason")
            or f"Scheduled maintenance {schedule['schedule_id']}: what needs it",
            conversation_id=f"maintenance-schedule:{schedule['schedule_id']}",
            request_id=new_id("req"),
            channel=owner["channel"],
            channel_account_id=owner["channel_account_id"],
            schedule_id=schedule["schedule_id"] if item is not None else None,
        )
        try:
            return await self._tools.submit(request)
        except Exception as exc:  # noqa: BLE001
            return ToolCallResponse(
                status=ToolCallStatus.FAILED,
                failure_code="TRANSPORT_ERROR",
                message=f"the request to the Gateway failed ({type(exc).__name__})",
            )

    async def _verify(self, schedule, item: _Item) -> bool:
        response = await self._call(schedule, "database.get_maintenance_candidates", item.database, {}, None)
        if response.status != ToolCallStatus.EXECUTED:
            return False
        wanted = "fragmented_index" if item.action == "rebuild_index" else "stale_statistics"
        return not any(
            r.get("candidate") == wanted
            and str(r.get("schema_name") or "").lower() == item.schema.lower()
            and str(r.get("table_name") or "").lower() == item.table.lower()
            and (not item.index or str(r.get("index_name") or "").lower() == item.index.lower())
            for r in (response.result or {}).get("rows") or []
        )

    async def _user_databases(self, server_id: str) -> list[str]:
        servers: list[dict[str, Any]] = await self._tools.list_servers()
        entry: dict[str, Any] = next((s for s in servers if s.get("id") == server_id), {})
        excluded = {str(d).lower() for d in entry.get("monitor_exclude_databases") or ()}
        return [
            str(d)
            for d in ((entry.get("catalog") or {}).get("databases") or [])
            if str(d).lower() not in SYSTEM_DATABASES and str(d).lower() not in excluded
        ]

    async def _post(self, schedule: dict[str, Any], text: str) -> None:
        conversation = str(schedule.get("conversation_id") or "")
        channel_id, thread = "", ""
        if conversation.startswith("slack:"):
            _, channel_id, rest = (conversation.split(":", 2) + ["", ""])[:3]
            thread = rest if re.fullmatch(r"\d+\.\d+", rest or "") else ""
        else:
            channel_id = self._settings.incident_slack_channel or ""
        if not channel_id:
            return
        try:
            await self._publisher.post(channel_id=channel_id, text=text, thread_ts=thread)
        except Exception as exc:  # noqa: BLE001 — the run is recorded either way
            logger.warning(
                "maintenance_schedule_post_failed", schedule_id=schedule["schedule_id"], error=str(exc)
            )


def plan_items(candidates: list[dict[str, Any]], operations: list[str], max_items: int) -> list[_Item]:
    """The worst few the schedule covers: fragmented indexes by
    fragmentation x size, then stale statistics by modified share."""
    fragmented = sorted(
        (c for c in candidates if c.get("candidate") == "fragmented_index" and "rebuild_index" in operations),
        key=lambda c: -(_num(c.get("fragmentation_pct")) * _num(c.get("page_count"))),
    )
    stale = sorted(
        (
            c
            for c in candidates
            if c.get("candidate") == "stale_statistics" and "update_statistics" in operations
        ),
        key=lambda c: -_num(c.get("modified_pct")),
    )
    items = []
    for c in [*fragmented, *stale][:max_items]:
        rebuild = c.get("candidate") == "fragmented_index"
        pages = int(_num(c.get("page_count")))
        items.append(
            _Item(
                action="rebuild_index" if rebuild else "update_statistics",
                database=str(c.get("database") or ""),
                schema=str(c.get("schema_name") or ""),
                table=str(c.get("table_name") or ""),
                index=str(c.get("index_name") or "") if rebuild else "",
                detail=_fragmentation_detail(c, pages) if rebuild else _staleness_detail(c),
                pages=pages,
            )
        )
    return items


def _report(schedule: dict[str, Any], outcome: _Outcome) -> str:
    head = f"🧰 **Scheduled maintenance** `{schedule['schedule_id']}` on {_where(schedule)}"
    if not outcome.items:
        lines = [f"{head}: nothing needed it this time."]
    else:
        icons = {_DONE: "✅", _NOT_NEEDED: "➖", _FAILED: "⚠️", _REFUSED: "⛔", _SKIPPED: "⏭️"}
        lines = [f"{head} — {_detail(outcome)}:"]
        for i in outcome.items:
            lines.append(f"{icons.get(i.status, '•')} {_what(i)} — {i.note or i.status}")
    lines.extend(f"ℹ️ {n}" for n in outcome.notes)
    return "\n".join(lines)


def _detail(outcome: _Outcome) -> str:
    if not outcome.items:
        return "Nothing needed maintenance"
    words = {
        _DONE: "done and verified",
        _NOT_NEEDED: "no longer needed",
        _FAILED: "failed",
        _REFUSED: "refused",
        _SKIPPED: "skipped",
    }
    counts: dict[str, int] = {}
    for i in outcome.items:
        counts[i.status] = counts.get(i.status, 0) + 1
    return ", ".join(f"{n} {words.get(s, s)}" for s, n in counts.items())


def _what(item: _Item) -> str:
    target = f"{item.database}.{item.schema}.{item.table}"
    if item.action == "rebuild_index":
        return f"rebuild index `{item.index}` on `{target}`"
    return f"update statistics on `{target}`"


def _where(view: dict[str, Any]) -> str:
    databases = view.get("databases") or []
    return (
        f"{view['server_id']} / {', '.join(databases)}"
        if databases
        else f"{view['server_id']} (all user databases)"
    )


def _when(iso: str | None, view: dict[str, Any], now: dt.datetime) -> str:
    moment = _parse(iso)
    if moment is None:
        return "not scheduled"
    zone = (view.get("cadence") or {}).get("timezone") or "UTC"
    try:
        local = moment.astimezone(ZoneInfo(zone))
    except Exception:  # noqa: BLE001
        local, zone = moment, "UTC"
    text = f"{local:%a %d %b %H:%M} {zone}"
    if zone != "UTC":
        text += f" ({moment:%H:%M} UTC)"
    return text


def _max_items(value: Any) -> int:
    try:
        return min(max(int(value or 5), 1), 20)
    except (TypeError, ValueError):
        return 5


def _lower(text: str) -> str:
    return text[:1].lower() + text[1:] if text else text


def _schedule_id(text: str) -> str | None:
    match = SCHEDULE_ID.search(text)
    if match is None:
        return None
    raw = match.group(0)
    return "msch_" + raw[5:].upper()


def _parse(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)
