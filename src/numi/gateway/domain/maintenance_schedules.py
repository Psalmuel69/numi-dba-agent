"""Maintenance DBAs schedule from chat: the Gateway's half.

Numi suggests maintenance (stale statistics, fragmented indexes); a DBA
asks for it in chat ("update statistics on postgres-dev-02 every night at
2am") and the Agent sends the request here. Everything that decides whether
it may happen is in this module:

  create   The requester's own role must be allowed to run each operation on
           that server (`authorize`, and the policy's decision for their
           role is never DENY). Production needs a change ticket; a
           recurring production schedule needs an end date at most 30 days
           out, a one-off one a date within 30 days; and every production
           run must start inside the server's maintenance window.
  decide   A schedule the policy lets the requester run without approval is
           confirmed by the requester alone. One that needs approval
           (production always: the policy requires it there; and anything
           the policy marks REQUIRES_APPROVAL for the requester's role) is
           approved by the requester or by any DBA whose own role may run
           those operations on that server. Pause, resume and cancel: the
           same people. A schedule waiting for either lapses after 24 hours
           or once its first run would have closed.
  due      The Agent asks every minute which runs are open, and claims each
  claim    one once (an atomic compare-and-set), which also starts its run
           on the dashboard's Jobs page.
  gate     A tool call carrying a schedule id runs only as the schedule's
           owner, on its server and databases, for its operations, during
           the run the Agent claimed, and (production) inside the window.
           The approval the policy asks for is the schedule's, and the
           change ticket the policy asks for is the schedule's. Whether the
           table still needs it is the Gateway's own fresh read (see
           gateway.domain.tool_call_handler).

Every request and decision is audited."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from sqlalchemy import or_, select, update

from numi.common.maintenance import SYSTEM_DATABASES, describe_window, is_within_maintenance_window
from numi.common.models.failures import FailureCode, NumiError
from numi.common.models.identity import VerifiedIdentity
from numi.common.models.maintenance_schedule import MaintenanceScheduleCreate
from numi.common.models.target import DatabaseTarget, Environment
from numi.common.models.tool import ToolDefinition
from numi.common.schedules import (
    Cadence,
    current_occurrence,
    describe,
    finished,
    first_occurrences,
    next_occurrence,
    previous_occurrence,
    problems,
)
from numi.gateway.domain.audit import AuditLog
from numi.gateway.domain.authorization import authorize
from numi.gateway.domain.dashboard import _aware, _iso
from numi.gateway.domain.policy_engine import PolicyDecision
from numi.gateway.domain.servers import AmbiguousServerError
from numi.gateway.infrastructure.db.models import JobRunRecord, MaintenanceScheduleRecord

PENDING_CONFIRMATION = "PENDING_CONFIRMATION"
PENDING_APPROVAL = "PENDING_APPROVAL"
ACTIVE = "ACTIVE"
PAUSED = "PAUSED"
CANCELLED = "CANCELLED"
REJECTED = "REJECTED"
EXPIRED = "EXPIRED"
COMPLETED = "COMPLETED"
ENDED = "ENDED"
PENDING = frozenset({PENDING_CONFIRMATION, PENDING_APPROVAL})
OPEN = frozenset({PENDING_CONFIRMATION, PENDING_APPROVAL, ACTIVE, PAUSED})
STATUS_WORDS = {
    PENDING_CONFIRMATION: "waiting for its owner to confirm it",
    PENDING_APPROVAL: "waiting for approval",
    ACTIVE: "active",
    PAUSED: "paused",
    CANCELLED: "cancelled",
    REJECTED: "rejected",
    EXPIRED: "expired before anyone confirmed or approved it",
    COMPLETED: "completed (it was a one-off)",
    ENDED: "ended (past its end date)",
}

PENDING_TTL = dt.timedelta(hours=24)
PRODUCTION_MAX_DAYS = 30
# Checked against the window: enough to cover a weekly schedule twice.
_WINDOW_CHECK_RUNS = 14
_TICKET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/#-]{2,39}$")
_OPERATION_WORDS = {"update_statistics": "statistics updates", "rebuild_index": "index rebuilds"}


def utcnow() -> dt.datetime:
    """The clock every schedule decision here uses (one seam for tests)."""
    return dt.datetime.now(dt.UTC)


class ScheduleRefused(Exception):
    """A request or decision the rules don't allow. `missing` names what
    the DBA can supply to make the same request acceptable (change_ticket,
    ends_on, server, ...), so the Agent can ask for exactly that."""

    def __init__(self, code: FailureCode, detail: str, *, missing: list[str] | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.missing = list(missing or [])


# --- create -----------------------------------------------------------------------------------


async def create(
    state, session, identity: VerifiedIdentity, body: MaintenanceScheduleCreate, *, now: dt.datetime
) -> MaintenanceScheduleRecord:
    if not identity.is_dba():
        raise ScheduleRefused(FailureCode.UNAUTHORIZED, "Only DBA team members can schedule maintenance.")
    cadence = Cadence.from_dict(body.cadence)
    issues = problems(cadence)
    if issues:
        raise ScheduleRefused(
            FailureCode.INVALID_ARGUMENTS,
            "To schedule this, " + "; ".join(issues) + ".",
            missing=["when"],
        )
    server = _server(state, body.server_id)
    env = server.environment.value
    databases = _dedupe(body.databases)
    operations = sorted(set(body.operations))
    ticket = (body.change_ticket or "").strip() or None
    if ticket and not _TICKET.match(ticket):
        raise ScheduleRefused(
            FailureCode.INVALID_ARGUMENTS,
            f"'{ticket}' doesn't look like a change ticket number.",
            missing=["change_ticket"],
        )

    upcoming = first_occurrences(cadence, now, _WINDOW_CHECK_RUNS)
    if not upcoming:
        raise ScheduleRefused(
            FailureCode.INVALID_ARGUMENTS,
            "That schedule has no run left to start: the time has passed or the end date is before it.",
            missing=["when"],
        )
    if env == "production":
        _production_rules(cadence, ticket, now)

    warnings: list[str] = []
    window = server.maintenance_window or {}
    outside = [o for o in upcoming if not is_within_maintenance_window(window, o)]
    if outside:
        where = f"{server.id}'s maintenance window ({describe_window(window)})"
        if env == "production":
            raise ScheduleRefused(
                FailureCode.POLICY_DENIED,
                f"Production maintenance has to run inside {where}; that time is outside it.",
                missing=["when"],
            )
        warnings.append(f"It runs outside {where}; it will still run, because you scheduled it.")

    contexts = [await _context(state, server, db) for db in databases] or [
        await _context(state, server, None)
    ]
    needs_approval = env == "production"
    for operation in operations:
        tool = state.tool_registry.get(f"database.{operation}")
        for ctx in contexts:
            decision = _may_run(state, identity, tool, ctx, ticket, upcoming[0], requester=True)
            needs_approval = needs_approval or decision == PolicyDecision.REQUIRES_APPROVAL

    duplicate = await _duplicate(session, server.id, databases, operations, cadence)
    if duplicate is not None:
        raise ScheduleRefused(
            FailureCode.INVALID_ARGUMENTS,
            f"That is already scheduled: `{duplicate.schedule_id}` "
            f"({STATUS_WORDS.get(duplicate.status, duplicate.status)}).",
        )

    record = MaintenanceScheduleRecord(
        status=PENDING_APPROVAL if needs_approval else PENDING_CONFIRMATION,
        owner_subject_id=identity.subject_id,
        owner_display=identity.display_name or identity.email or identity.subject_id,
        owner_channel=body.channel,
        owner_channel_account_id=body.channel_account_id,
        conversation_id=body.conversation_id,
        server_id=server.id,
        environment=env,
        databases=databases,
        operations=operations,
        cadence=cadence.to_dict(),
        change_ticket=ticket,
        max_items=body.max_items,
        run_minutes=body.run_minutes,
        needs_approval=needs_approval,
        request_text=body.request_text[:1000],
        warnings=warnings,
        created_at=now,
        updated_at=now,
        expires_at=min(now + PENDING_TTL, upcoming[0] + dt.timedelta(minutes=body.run_minutes)),
    )
    session.add(record)
    await session.flush()
    await _audit(session, record, "MAINTENANCE_SCHEDULE_REQUESTED", identity)
    return record


def _production_rules(cadence: Cadence, ticket: str | None, now: dt.datetime) -> None:
    if not ticket:
        raise ScheduleRefused(
            FailureCode.CHANGE_TICKET_REQUIRED,
            "Production maintenance needs a change ticket. Which change ticket covers it?",
            missing=["change_ticket"],
        )
    today = now.astimezone(cadence.tz).date()
    latest = today + dt.timedelta(days=PRODUCTION_MAX_DAYS)
    if cadence.kind != "once" and not cadence.ends_on:
        raise ScheduleRefused(
            FailureCode.INVALID_ARGUMENTS,
            "A recurring production schedule needs an end date, at most "
            f"{PRODUCTION_MAX_DAYS} days away (by {latest.isoformat()}). Until when should it run?",
            missing=["ends_on"],
        )
    last = dt.date.fromisoformat(cadence.date if cadence.kind == "once" else cadence.ends_on)  # type: ignore[arg-type]
    if last > latest:
        raise ScheduleRefused(
            FailureCode.INVALID_ARGUMENTS,
            f"Production schedules can reach at most {PRODUCTION_MAX_DAYS} days ahead "
            f"(until {latest.isoformat()}); a new change ticket means a new schedule.",
            missing=["ends_on" if cadence.kind != "once" else "when"],
        )


def _may_run(
    state,
    identity: VerifiedIdentity,
    tool: ToolDefinition,
    ctx,
    ticket: str | None,
    at: dt.datetime,
    *,
    requester: bool,
) -> PolicyDecision:
    """The policy's decision for this person's role, refusing DENY. The same
    bar as asking for the action (`authorize`, then policy)."""
    try:
        authorize(identity, tool, ctx)
    except NumiError as exc:
        raise ScheduleRefused(exc.code, exc.detail) from exc
    role = identity.highest_role()
    evaluation = state.policy_engine.evaluate(
        environment=ctx.environment, tool=tool, role=role, ctx=ctx, change_id=ticket, now_utc=at
    )
    operation = tool.tool_id.removeprefix("database.")
    if evaluation.decision == PolicyDecision.DENY:
        what = _OPERATION_WORDS.get(operation, operation)
        verb = "schedule" if requester else "approve or change"
        raise ScheduleRefused(
            FailureCode.POLICY_DENIED,
            f"Your role ({role.value}) may not run {what} in {ctx.environment.value}, "
            f"so you can't {verb} them.",
        )
    if evaluation.requires_dual_approval:
        raise ScheduleRefused(
            FailureCode.POLICY_DENIED, f"{operation} needs two approvers, so it can't be scheduled."
        )
    return evaluation.decision


# --- decide -----------------------------------------------------------------------------------


async def decide(
    state,
    session,
    record: MaintenanceScheduleRecord,
    identity: VerifiedIdentity,
    decision: str,
    *,
    now: dt.datetime,
) -> MaintenanceScheduleRecord:
    refresh_status(record, now)
    if not identity.is_dba():
        raise ScheduleRefused(FailureCode.UNAUTHORIZED, "Only DBA team members can decide this.")
    owner = identity.subject_id == record.owner_subject_id
    status = record.status
    if decision == "approve":
        if status == PENDING_CONFIRMATION:
            if not owner:
                raise ScheduleRefused(
                    FailureCode.UNAUTHORIZED, f"Only {record.owner_display} can confirm this schedule."
                )
            record.status = ACTIVE
        elif status == PENDING_APPROVAL:
            await _may_decide(state, record, identity, now)
            record.status = ACTIVE
            record.approver_subject_id = identity.subject_id
            record.approver_display = identity.display_name or identity.email or identity.subject_id
        else:
            raise _not_now(record)
        record.decided_at = now
        event = (
            "MAINTENANCE_SCHEDULE_APPROVED"
            if record.approver_subject_id
            else "MAINTENANCE_SCHEDULE_CONFIRMED"
        )
    elif decision == "reject":
        if status not in PENDING:
            raise _not_now(record)
        await _may_decide(state, record, identity, now)
        record.status = CANCELLED if owner else REJECTED
        record.decided_at = now
        event = "MAINTENANCE_SCHEDULE_CANCELLED" if owner else "MAINTENANCE_SCHEDULE_REJECTED"
    elif decision == "pause":
        if status != ACTIVE:
            raise _not_now(record)
        await _may_decide(state, record, identity, now)
        record.status, event = PAUSED, "MAINTENANCE_SCHEDULE_PAUSED"
    elif decision == "resume":
        if status != PAUSED:
            raise _not_now(record)
        await _may_decide(state, record, identity, now)
        record.status, event = ACTIVE, "MAINTENANCE_SCHEDULE_RESUMED"
    elif decision == "cancel":
        if status not in OPEN:
            raise _not_now(record)
        await _may_decide(state, record, identity, now)
        record.status, event = CANCELLED, "MAINTENANCE_SCHEDULE_CANCELLED"
    else:
        raise ScheduleRefused(FailureCode.INVALID_ARGUMENTS, f"Unknown decision '{decision}'.")
    record.updated_at = now
    await session.flush()
    await _audit(session, record, event, identity)
    return record


async def _may_decide(state, record: MaintenanceScheduleRecord, identity: VerifiedIdentity, now) -> None:
    """The owner, or a DBA whose own role may run every operation of the
    schedule on its server and databases (the same bar as asking for it)."""
    if identity.subject_id == record.owner_subject_id:
        return
    server = _server(state, record.server_id)
    cadence = Cadence.from_dict(record.cadence or {})
    at = next_occurrence(cadence, now) or now
    contexts = [await _context(state, server, db) for db in record.databases or []] or [
        await _context(state, server, None)
    ]
    for operation in record.operations or []:
        tool = state.tool_registry.get(f"database.{operation}")
        for ctx in contexts:
            _may_run(state, identity, tool, ctx, record.change_ticket, at, requester=False)


def _not_now(record: MaintenanceScheduleRecord) -> ScheduleRefused:
    return ScheduleRefused(
        FailureCode.INVALID_ARGUMENTS,
        f"Schedule `{record.schedule_id}` is {STATUS_WORDS.get(record.status, record.status)}.",
    )


def effective_status(record: MaintenanceScheduleRecord, now: dt.datetime) -> str:
    """The status as of `now`: a schedule nobody confirmed or approved in
    time has expired, and one with no run left has completed or ended."""
    if record.status in PENDING and record.expires_at is not None and _aware(record.expires_at) <= now:
        return EXPIRED
    if record.status in (ACTIVE, PAUSED):
        cadence = Cadence.from_dict(record.cadence or {})
        if finished(cadence, now, record.run_minutes):
            return COMPLETED if cadence.kind == "once" else ENDED
    return record.status


def refresh_status(record: MaintenanceScheduleRecord, now: dt.datetime) -> None:
    """Store `effective_status` (writes only when it changed)."""
    status = effective_status(record, now)
    if status != record.status:
        record.status, record.updated_at = status, now


# --- runs -------------------------------------------------------------------------------------


async def due(session, *, now: dt.datetime) -> list[tuple[MaintenanceScheduleRecord, dt.datetime]]:
    """Active schedules with a run open now that Numi hasn't claimed yet."""
    records = list(
        (
            await session.execute(
                select(MaintenanceScheduleRecord).where(MaintenanceScheduleRecord.status.in_(OPEN))
            )
        ).scalars()
    )
    found = []
    for record in records:
        refresh_status(record, now)
        if record.status != ACTIVE:
            continue
        start = current_occurrence(Cadence.from_dict(record.cadence or {}), now, record.run_minutes)
        if start is None:
            continue
        if record.last_occurrence_at is not None and _aware(record.last_occurrence_at) >= start:
            continue
        found.append((record, start))
    await session.flush()
    return found


async def claim(
    session, record: MaintenanceScheduleRecord, occurrence_start: dt.datetime, *, now: dt.datetime
) -> str:
    """Claim one run, once: returns its job run id. Atomic, so two Agents
    (or a retried request) can never both start the same run."""
    refresh_status(record, now)
    open_start = current_occurrence(Cadence.from_dict(record.cadence or {}), now, record.run_minutes)
    if record.status != ACTIVE or open_start is None or open_start != occurrence_start:
        raise ScheduleRefused(FailureCode.INVALID_ARGUMENTS, "That run isn't open.")
    claimed = await session.execute(
        update(MaintenanceScheduleRecord)
        .where(
            MaintenanceScheduleRecord.schedule_id == record.schedule_id,
            or_(
                MaintenanceScheduleRecord.last_occurrence_at.is_(None),
                MaintenanceScheduleRecord.last_occurrence_at < occurrence_start,
            ),
        )
        .values(last_occurrence_at=occurrence_start, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        raise ScheduleRefused(FailureCode.INVALID_ARGUMENTS, "That run was already started.")
    run = JobRunRecord(job_id=record.schedule_id, target=record.server_id, started_at=now, status="running")
    session.add(run)
    await session.flush()
    await session.execute(
        update(MaintenanceScheduleRecord)
        .where(MaintenanceScheduleRecord.schedule_id == record.schedule_id)
        .values(last_run_id=run.run_id)
        .execution_options(synchronize_session=False)
    )
    return run.run_id


async def check_call(
    session,
    schedule_id: str,
    identity: VerifiedIdentity,
    tool: ToolDefinition,
    ctx,
    *,
    now: dt.datetime | None = None,
) -> MaintenanceScheduleRecord:
    """Raises unless this write is within the schedule, right now."""
    now = now or utcnow()
    record = await session.get(MaintenanceScheduleRecord, schedule_id)

    def refuse(why: str) -> NumiError:
        return NumiError(
            FailureCode.SCHEDULE_NOT_PERMITTED,
            f"Numi won't run this under maintenance schedule {schedule_id}: {why}.",
        )

    if record is None:
        raise refuse("there is no such schedule")
    refresh_status(record, now)
    if record.status != ACTIVE:
        raise refuse(f"it is {STATUS_WORDS.get(record.status, record.status)}")
    if identity.subject_id != record.owner_subject_id:
        raise refuse(f"it runs as {record.owner_display} only")
    operation = tool.tool_id.removeprefix("database.")
    if operation not in (record.operations or []):
        raise refuse(f"it covers {', '.join(record.operations or [])} only")
    if ctx.server.id != record.server_id:
        raise refuse(f"it is for {record.server_id} only")
    database = (ctx.database or "").lower()
    if record.databases:
        if database not in {d.lower() for d in record.databases}:
            raise refuse(f"it covers {', '.join(record.databases)} only")
    elif database in SYSTEM_DATABASES:
        raise refuse("system databases are never maintained by a schedule")
    start = current_occurrence(Cadence.from_dict(record.cadence or {}), now, record.run_minutes)
    if start is None:
        raise refuse("none of its runs is open now")
    if record.last_occurrence_at is None or _aware(record.last_occurrence_at) != start:
        raise refuse("this run wasn't started by Numi's scheduler")
    if record.environment == "production" and not is_within_maintenance_window(ctx.maintenance_window, now):
        raise refuse("it is outside the server's maintenance window")
    return record


# --- reads ------------------------------------------------------------------------------------


async def list_records(
    session, *, now: dt.datetime, statuses: list[str] | None = None, server_id: str | None = None
) -> list[MaintenanceScheduleRecord]:
    stmt = select(MaintenanceScheduleRecord).order_by(MaintenanceScheduleRecord.created_at.desc())
    if server_id:
        stmt = stmt.where(MaintenanceScheduleRecord.server_id == server_id)
    records = list((await session.execute(stmt.limit(500))).scalars())
    for record in records:
        refresh_status(record, now)
    await session.flush()
    if statuses:
        records = [r for r in records if r.status in statuses]
    return records


def view(record: MaintenanceScheduleRecord, *, now: dt.datetime) -> dict[str, Any]:
    cadence = Cadence.from_dict(record.cadence or {})
    upcoming = next_occurrence(cadence, now) if record.status in OPEN else None
    return {
        "schedule_id": record.schedule_id,
        "status": record.status,
        "status_words": STATUS_WORDS.get(record.status, record.status),
        "owner": {
            "subject_id": record.owner_subject_id,
            "display": record.owner_display,
            "channel": record.owner_channel,
            "channel_account_id": record.owner_channel_account_id,
        },
        "conversation_id": record.conversation_id,
        "server_id": record.server_id,
        "environment": record.environment,
        "databases": list(record.databases or []),
        "operations": list(record.operations or []),
        "what": _what(record.operations or []),
        "cadence": cadence.to_dict(),
        "description": describe(cadence),
        "change_ticket": record.change_ticket,
        "max_items": record.max_items,
        "run_minutes": record.run_minutes,
        "needs_approval": record.needs_approval,
        "approver": record.approver_display,
        "decided_at": _iso(record.decided_at),
        "created_at": _iso(record.created_at),
        "expires_at": _iso(record.expires_at) if record.status in PENDING else None,
        "warnings": list(record.warnings or []),
        "next_run_at": _iso(upcoming),
        "last_run_at": _iso(record.last_occurrence_at),
        "last_run_id": record.last_run_id,
        "request_text": record.request_text,
    }


def job_rows(
    records: list[MaintenanceScheduleRecord], last_runs: dict[str, JobRunRecord], *, now: dt.datetime
) -> list[dict]:
    """The Jobs page's rows: one per schedule that is open, or closed within
    the last 7 days."""
    rows = []
    recent = now - dt.timedelta(days=7)
    for r in records:
        current = effective_status(r, now)
        if current not in OPEN and _aware(r.updated_at or r.created_at) < recent:
            continue
        cadence = Cadence.from_dict(r.cadence or {})
        last = last_runs.get(r.schedule_id)
        last_item = (
            {
                "run_id": last.run_id,
                "started_at": _iso(last.started_at),
                "finished_at": _iso(last.finished_at),
                "status": last.status,
                "detail": last.detail,
                "duration_ms": last.duration_ms,
            }
            if last is not None
            else None
        )
        if current == ACTIVE:
            missed = _missed(r, cadence, now)
            status = "missed" if missed else (last_item["status"] if last_item else "never_run")
        elif current == PAUSED:
            status = "paused"
        elif current in PENDING:
            status = "awaiting_approval" if current == PENDING_APPROVAL else "awaiting_confirmation"
        else:
            status = current.lower()
        where = f"{r.server_id}" + (
            f" / {', '.join(r.databases)}" if r.databases else " (all user databases)"
        )
        rows.append(
            {
                "job_id": r.schedule_id,
                "name": f"Maintenance: {_what(r.operations or [])} on {where}",
                "category": "Maintenance",
                "schedule": describe(cadence),
                "trigger": {"schedule": cadence.to_dict()},
                "enabled": current == ACTIVE,
                "how_to_enable": "Scheduled from chat; resume or cancel it there "
                f"(/maintenance resume {r.schedule_id}).",
                "details": {
                    "schedule_id": r.schedule_id,
                    "status": STATUS_WORDS.get(current, current),
                    "server": r.server_id,
                    "environment": r.environment,
                    "databases": list(r.databases or []) or "all user databases",
                    "operations": list(r.operations or []),
                    "owner": r.owner_display,
                    "approved_by": r.approver_display,
                    "change_ticket": r.change_ticket,
                    "max_items_per_run": r.max_items,
                    "run_minutes": r.run_minutes,
                },
                "source": "scheduled",
                "status": status,
                "last_run": last_item,
                "next_run_at": _iso(next_occurrence(cadence, now)) if current == ACTIVE else None,
                "runs_24h": None,
                "failures_24h": 0,
            }
        )
    return rows


def _missed(record: MaintenanceScheduleRecord, cadence: Cadence, now: dt.datetime) -> bool:
    """Its latest run closed without Numi starting it (the Agent was down,
    or the PC asleep). Runs from before it was confirmed don't count."""
    closed = now - dt.timedelta(minutes=record.run_minutes)
    latest = previous_occurrence(cadence, closed)
    since = _aware(record.decided_at or record.created_at)
    if latest is None or latest < since:
        return False
    return record.last_occurrence_at is None or _aware(record.last_occurrence_at) < latest


# --- helpers ----------------------------------------------------------------------------------


def _server(state, server_id: str):
    """The registered, active server the DBA named (id, alias or host, as
    for a tool call), in whichever environment it is. Ambiguous: ask."""
    found = {}
    for environment in Environment:
        try:
            server = state.server_registry.resolve(
                DatabaseTarget(environment=environment, instance=server_id)
            )
            found[server.id] = server
        except AmbiguousServerError as exc:
            found.update({c.id: c for c in exc.candidates})
        except LookupError:
            continue
    if len(found) == 1:
        return next(iter(found.values()))
    if found:
        raise ScheduleRefused(
            FailureCode.INVALID_TARGET,
            f"'{server_id}' matches more than one server: {', '.join(sorted(found))}. Which one?",
            missing=["server"],
        )
    raise ScheduleRefused(
        FailureCode.INVALID_TARGET, f"I don't know a server called '{server_id}'.", missing=["server"]
    )


async def _context(state, server, database: str | None):
    try:
        return await state.target_validator.validate(
            DatabaseTarget(environment=server.environment, instance=server.id, database=database), []
        )
    except NumiError as exc:
        raise ScheduleRefused(exc.code, exc.detail, missing=["databases"]) from exc


def _what(operations: list[str]) -> str:
    return " and ".join(_OPERATION_WORDS.get(o, o) for o in operations)


def _dedupe(names: list[str]) -> list[str]:
    seen: dict[str, str] = {}
    for name in names:
        name = str(name).strip()
        if name and name.lower() not in seen:
            seen[name.lower()] = name
    return list(seen.values())


async def _duplicate(session, server_id, databases, operations, cadence: Cadence):
    stmt = select(MaintenanceScheduleRecord).where(
        MaintenanceScheduleRecord.server_id == server_id, MaintenanceScheduleRecord.status.in_(OPEN)
    )
    for r in (await session.execute(stmt)).scalars():
        if (
            sorted(d.lower() for d in r.databases or []) == sorted(d.lower() for d in databases)
            and sorted(r.operations or []) == operations
            and Cadence.from_dict(r.cadence or {}) == cadence
        ):
            return r
    return None


async def _audit(
    session, record: MaintenanceScheduleRecord, event_type: str, identity: VerifiedIdentity
) -> None:
    await AuditLog(session).record(
        event_type=event_type,
        correlation_ids={"schedule_id": record.schedule_id, "conversation_id": record.conversation_id},
        actor_subject_id=identity.subject_id,
        channel=record.owner_channel,
        target={
            "environment": record.environment,
            "instance": record.server_id,
            "databases": list(record.databases or []),
        },
        arguments={
            "operations": list(record.operations or []),
            "schedule": describe(Cadence.from_dict(record.cadence or {})),
            "change_ticket": record.change_ticket,
            "max_items": record.max_items,
        },
        policy_decision=record.status,
    )
