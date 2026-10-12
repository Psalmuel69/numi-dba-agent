"""Planned maintenance: find it, plan it, run it inside the window, verify it.

Two modes (MAINTENANCE_MODE). "propose", the default: the review's plan is
a list of suggestions on the task, and nothing runs until a DBA schedules
it from chat (agent.maintenance_schedules); the task resolves once
everything on it is done or no longer needed. "auto": what follows.

  review      per monitored server, per user database: the read-only
              `get_maintenance_candidates` tool lists tables with stale
              statistics and badly fragmented indexes. The worst few become
              a plan on one MAINTENANCE_DUE task per server (an incident
              record, P4, with its own Slack thread). Runs on the first
              cycle after start and daily at MAINTENANCE_REVIEW_HOUR_UTC.
  run_window  every monitor cycle: when the server's maintenance window is
              open, the next pending item is submitted as the autonomous
              principal — one at a time, and never while an approval card
              for an earlier item is still open.
  verify      a fresh candidates read must no longer list the item.

What each item may do is the Gateway's call, not this module's (see
config/autonomy.yaml and gateway.domain.autonomy):
  - development update_statistics: level 3, unattended inside the window
    while the Gateway's own fresh read still lists the table;
  - development rebuild_index, production update_statistics: level 2, so
    an approval card is posted (when the window is open — cards expire
    after 10 minutes, so they can't be posted ahead of it);
  - production rebuild_index: plan only. Production rebuilds need a change
    ticket, which Numi can't supply, so it is never submitted.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import re
from typing import Any

from numi.agent.autonomy.probes import MONITOR_ACCOUNT, MonitoredServer, Prober
from numi.agent.reply import AgentReply, ApprovalCard
from numi.common.ids import new_id
from numi.common.maintenance import SYSTEM_DATABASES, describe_window, is_within_maintenance_window
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import (
    IncidentCreateRequest,
    IncidentState,
    IncidentUpdateRequest,
    IncidentView,
)
from numi.common.models.tool import ToolCallRequest, ToolCallResponse, ToolCallStatus
from numi.common.observability import get_logger

logger = get_logger(__name__)

MAINTENANCE_KIND = "MAINTENANCE_DUE"
MAINTENANCE_TOOL = "database.get_maintenance_candidates"
MAX_ITEMS_PER_SERVER = 5
# Indexes bigger than this (8 KB pages: 512 MB) are never rebuilt by Numi:
# an offline rebuild locks the table for its whole duration and would not
# finish inside a write's time limit. They stay in the plan as advice.
MAX_REBUILD_PAGES = 65536
APPROVAL_TTL_SECONDS = 600
MAX_TRANSIENT_RETRIES = 2
# The Gateway's hourly action limit and circuit breaker free up by
# themselves. An item they refuse waits this long and is tried again while
# the window is open, instead of escalating the whole task.
LIMIT_RETRY_MINUTES = 15
_TEMPORARY_REFUSALS = ("in the last hour", "circuit breaker")


# Item statuses. Everything but "pending" and "awaiting_approval" is final.
PENDING, AWAITING = "pending", "awaiting_approval"
DONE, NOT_NEEDED, NEEDS_TICKET = "done", "not_needed", "needs_change_ticket"
TOO_LARGE = "too_large"
EXPIRED, REFUSED, FAILED, REJECTED = "approval_expired", "refused", "failed", "rejected"
_OK_FINAL = frozenset({DONE, NOT_NEEDED})
_RETRY_ON_REVIEW = frozenset({EXPIRED, REFUSED, FAILED})

_STATUS_WORDS = {
    DONE: "done",
    NOT_NEEDED: "no longer needed",
    NEEDS_TICKET: "needs a change ticket",
    TOO_LARGE: "too large for an automatic rebuild",
    EXPIRED: "approval expired",
    REFUSED: "refused",
    FAILED: "failed",
    REJECTED: "rejected by a DBA",
    PENDING: "pending",
    AWAITING: "awaiting approval",
}


def fingerprint_for(server_id: str) -> str:
    return f"{server_id}:{MAINTENANCE_KIND}"


def build_plan(
    server: MonitoredServer, candidates: list[dict[str, Any]], *, propose: bool = False
) -> list[dict[str, Any]]:
    """The worst few candidates as plan items: fragmented indexes by
    fragmentation x size, then stale statistics by modified share. As
    suggestions (`propose`), a production rebuild is one more thing a DBA
    can schedule (with a change ticket), not plan-only."""
    fragmented = sorted(
        (c for c in candidates if c.get("candidate") == "fragmented_index"),
        key=lambda c: -(_num(c.get("fragmentation_pct")) * _num(c.get("page_count"))),
    )
    stale = sorted(
        (c for c in candidates if c.get("candidate") == "stale_statistics"),
        key=lambda c: -_num(c.get("modified_pct")),
    )
    items: list[dict[str, Any]] = []
    for c in [*fragmented, *stale][:MAX_ITEMS_PER_SERVER]:
        rebuild = c.get("candidate") == "fragmented_index"
        pages = int(_num(c.get("page_count")))
        status = PENDING
        if rebuild and pages > MAX_REBUILD_PAGES:
            status = TOO_LARGE
        elif rebuild and server.environment == "production" and not propose:
            status = NEEDS_TICKET
        items.append(
            {
                "id": f"i{len(items) + 1}",
                "action": "rebuild_index" if rebuild else "update_statistics",
                "database": str(c.get("database") or ""),
                "schema": str(c.get("schema_name") or ""),
                "table": str(c.get("table_name") or ""),
                "index": str(c.get("index_name") or "") if rebuild else "",
                "detail": _fragmentation_detail(c, pages) if rebuild else _staleness_detail(c),
                "pages": pages,
                "status": status,
                "note": "",
            }
        )
    return items


def _fragmentation_detail(c: dict[str, Any], pages: int) -> str:
    size_mb = pages * 8 / 1024
    size = f"{size_mb / 1024:.1f} GB" if size_mb >= 1024 else f"{size_mb:.0f} MB"
    return f"{_num(c.get('fragmentation_pct')):.0f}% fragmented over {pages:,} pages ({size})"


def _staleness_detail(c: dict[str, Any]) -> str:
    pct, rows = _num(c.get("modified_pct")), int(_num(c.get("row_count")))
    if pct > 100:
        return f"{pct / 100:.0f}× as many changes as its {rows:,} rows since statistics were last updated"
    return f"{pct:.0f}% of {rows:,} rows modified since statistics were last updated"


def _waiting(item: dict[str, Any], now: dt.datetime) -> bool:
    """Deferred by the hourly limit or the breaker until `not_before`."""
    try:
        return dt.datetime.fromisoformat(item.get("not_before") or "") > now
    except ValueError:
        return False


def merge_plan(
    existing: list[dict[str, Any]],
    fresh: list[dict[str, Any]],
    unread: set[str] | frozenset[str] = frozenset(),
) -> tuple[list, int]:
    """A new review against an open task: keep what already happened, add
    what's new, and mark still-pending items that no longer show up as not
    needed. An item in an `unread` database (its read failed this time) is
    left as it was: not showing up there proves nothing. Returns (items, how
    many were added)."""
    items = copy.deepcopy(existing)
    known = {_key(i): i for i in items}
    fresh_keys = {_key(i) for i in fresh}
    for item in items:
        if item["database"] in unread:
            continue
        if item["status"] == PENDING and _key(item) not in fresh_keys:
            item["status"], item["note"] = NOT_NEEDED, "no longer listed by the latest review"
        elif item["status"] in _RETRY_ON_REVIEW and _key(item) in fresh_keys:
            # Still needed a day later: try again (a DBA's rejection is final).
            item["status"], item["note"] = PENDING, f"retrying after: {item.get('note') or item['status']}"
            item.pop("retries", None)
            item.pop("not_before", None)
    added = 0
    for item in fresh:
        if _key(item) in known:
            continue
        added += 1
        items.append({**item, "id": f"i{len(items) + 1}"})
    return items, added


class MaintenanceManager:
    def __init__(self, *, tool_client, incidents, prober: Prober | None = None, mode: str = "auto"):
        self._tools = tool_client
        self._incidents = incidents
        self._prober = prober or Prober(tool_client)
        self._locks: dict[str, asyncio.Lock] = {}
        self.approval_ttl_seconds = APPROVAL_TTL_SECONDS
        # "propose": suggest only (DBAs schedule it from chat); "auto": also
        # run it in the window. See the module docstring.
        self.mode = mode

    @property
    def proposing(self) -> bool:
        return self.mode == "propose"

    def _lock(self, server_id: str) -> asyncio.Lock:
        return self._locks.setdefault(server_id, asyncio.Lock())

    async def open_task(self, server_id: str) -> IncidentView | None:
        tasks = await self._tools.list_incidents(
            open_only=True, server_id=server_id, fingerprint=fingerprint_for(server_id), limit=1
        )
        return tasks[0] if tasks else None

    # -- review -----------------------------------------------------------

    async def review(self, server: MonitoredServer, databases: list[str]) -> IncidentView | None:
        async with self._lock(server.server_id):
            candidates: list[dict[str, Any]] = []
            unread: set[str] = set()
            for database in databases:
                if database.lower() in SYSTEM_DATABASES:
                    continue
                result = await self._prober.call(
                    server, MAINTENANCE_TOOL, reason="Numi maintenance review", database=database
                )
                if result.ok:
                    candidates.extend({**row, "database": database} for row in result.rows)
                else:
                    unread.add(database)
            plan = build_plan(server, candidates, propose=self.proposing)
            task = await self.open_task(server.server_id)
            logger.info(
                "maintenance_reviewed",
                server_id=server.server_id,
                databases=len(databases),
                unread=sorted(unread),
                candidates=len(candidates),
                planned=len(plan),
            )
            if task is None:
                return await self._create_task(server, plan) if plan else None
            items, added = merge_plan((task.evidence or {}).get("items") or [], plan, unread)
            if self.proposing:
                # Advice that no longer shows up is no longer needed either
                # (unless its database couldn't be read this time).
                fresh = {_key(i) for i in plan}
                for item in items:
                    if item["database"] in unread:
                        continue
                    if item["status"] in (TOO_LARGE, NEEDS_TICKET) and _key(item) not in fresh:
                        item["status"], item["note"] = NOT_NEEDED, "no longer listed by the latest review"
            task = await self._save(task, items) or task
            if added:
                await self._incidents.post_in_thread(
                    task,
                    f"🧰 A new review added {added} {'suggestion' if self.proposing else 'item'}(s):\n"
                    + "\n".join(_item_line(server, i, propose=self.proposing) for i in items[-added:]),
                )
            if self.proposing and all(i["status"] in _OK_FINAL for i in items):
                await self._finish_suggestions(task, server)
            return task

    async def _finish_suggestions(self, task: IncidentView, server: MonitoredServer) -> None:
        await self._tools.update_incident(
            task.incident_id,
            IncidentUpdateRequest(state=IncidentState.RESOLVED, resolved_at=dt.datetime.now(dt.UTC)),
        )
        await self._incidents.record(task.incident_id, "MAINTENANCE_FINISHED", {"suggestions": "cleared"})
        await self._incidents.post_in_thread(
            task,
            f"🧰 **Nothing left to suggest on {server.server_id}**: everything above has been done "
            "or is no longer needed.",
        )

    async def _create_task(self, server: MonitoredServer, items: list[dict]) -> IncidentView:
        task = await self._tools.create_incident(
            IncidentCreateRequest(
                incident_id=new_id("inc"),
                server_id=server.server_id,
                kind=MAINTENANCE_KIND,
                fingerprint=fingerprint_for(server.server_id),
                severity="LOW",
                priority="P4",
                title=(
                    f"Maintenance suggested on {server.server_id}"
                    if self.proposing
                    else f"Maintenance due on {server.server_id}"
                ),
                summary=_summary(items),
                evidence={"items": items, "window": describe_window(server.maintenance_window)},
                source="maintenance",
                state=IncidentState.DETECTED,
                detected_at=dt.datetime.now(dt.UTC),
            )
        )
        await self._incidents.record(task.incident_id, "MAINTENANCE_PLANNED", {"items": items})
        if self.proposing:
            text = (
                f"🧰 **[P4] Maintenance suggested on {server.server_id}** — {len(items)} item(s):\n"
                + "\n".join(_item_line(server, i, propose=True) for i in items)
                + "\n"
                + _how_to_schedule(server, items)
                + f"\nTask `{task.incident_id}`."
            )
        else:
            text = (
                f"🧰 **[P4] Maintenance due on {server.server_id}** — {len(items)} item(s), run in the "
                f"maintenance window ({describe_window(server.maintenance_window)}):\n"
                + "\n".join(_item_line(server, i) for i in items)
                + f"\nTask `{task.incident_id}`."
            )
        ts = await self._incidents.post(text)
        if ts:
            task = (
                await self._tools.update_incident(task.incident_id, IncidentUpdateRequest(slack_thread_ts=ts))
                or task
            )
        return task

    # -- run --------------------------------------------------------------

    async def run_window(self, server: MonitoredServer, now: dt.datetime | None = None) -> None:
        """One step of maintenance for this server, if its window is open."""
        now = now or dt.datetime.now(dt.UTC)
        async with self._lock(server.server_id):
            task = await self.open_task(server.server_id)
            if task is None or not is_within_maintenance_window(server.maintenance_window, now):
                return
            items = copy.deepcopy((task.evidence or {}).get("items") or [])
            expired = False
            for item in items:
                if item["status"] == AWAITING and self._approval_expired(item, now):
                    item["status"], item["note"] = EXPIRED, "nobody approved it within 10 minutes"
                    expired = True
            if expired:
                # Saved now, whatever runs next: when the expired card was
                # the last item, `_finish` alone never recorded it, so the
                # next review couldn't retry it.
                task = await self._save(task, items) or task
            if any(i["status"] == AWAITING for i in items):
                return
            pending = [i for i in items if i["status"] == PENDING]
            item = next((i for i in pending if not _waiting(i, now)), None)
            if item is None:
                # An ESCALATED task stays open (it's a DBA's turn) and was
                # already announced; it runs again only once a review
                # retries or adds items, which moves it back to REMEDIATING.
                if not pending and task.state != IncidentState.ESCALATED:
                    await self._finish(task, items)
                return  # what's left waits for the hourly limit or the breaker
            await self._run_item(task, server, items, item, now=now)

    async def _run_item(
        self, task, server, items, item, approval_id: str | None = None, now: dt.datetime | None = None
    ) -> str:
        """Submit one item; update it; returns a one-line outcome. `now` is
        the clock `run_window` checks expiry against, so a card's age is
        always measured on one clock. After a DBA's click the outcome isn't
        posted here: the reply to the click carries it."""
        announce = approval_id is None
        if item["action"] == "rebuild_index" and _pages(item) > MAX_REBUILD_PAGES:
            # Never submitted, whoever approved it: see MAX_REBUILD_PAGES.
            item["status"], item["note"] = TOO_LARGE, "too large for an automatic rebuild"
            await self._save(task, items, running=True)
            outcome = (
                f"⛔ {_what(item)} was not run: {item['detail']} is too large for Numi to rebuild. "
                "Schedule an online rebuild in a maintenance window."
            )
            if announce:
                await self._incidents.post_in_thread(task, outcome)
            return outcome
        request_id = f"{task.incident_id}:{item['id']}"
        response = await self._submit(server, task, item, request_id, approval_id)
        waited = item.pop("not_before", None)
        if response.status == ToolCallStatus.EXECUTED:
            verified = await self._verify(server, item)
            item["status"] = DONE if verified else FAILED
            item["note"] = "verified" if verified else "ran, but a fresh check still lists it"
            if approval_id is None:
                await self._tools.record_autonomy_outcome(
                    request_id=request_id,
                    server_id=server.server_id,
                    tool_id=f"database.{item['action']}",
                    outcome="VERIFIED" if verified else "UNRESOLVED",
                    incident_id=task.incident_id,
                )
            outcome = (
                f"✅ {_what(item)} — done{'' if approval_id else ' on its own'}, verified."
                if verified
                else f"⚠️ {_what(item)} ran, but a fresh check still lists it."
            )
        elif response.status == ToolCallStatus.APPROVAL_REQUIRED and response.approval_id:
            item["status"], item["approval_id"] = AWAITING, response.approval_id
            item["asked_at"] = (now or dt.datetime.now(dt.UTC)).isoformat()
            await self._save(task, items, approval_id=response.approval_id, running=True)
            risk = response.risk or {}
            await self._incidents.post_in_thread(
                task,
                f"✋ **Approval needed** — {_what(item)} ({item['detail']}). "
                "The card expires in 10 minutes; if nobody approves, it is left for a DBA.",
                approval_card=ApprovalCard(
                    approval_id=response.approval_id,
                    tool_id=f"database.{item['action']}",
                    target_summary=_target_summary(server, item),
                    reason=f"Planned maintenance: {item['detail']}",
                    risk_level=str(risk.get("risk_level", "UNKNOWN")),
                    blast_radius=str(risk.get("blast_radius", "UNKNOWN")),
                ),
            )
            return "approval requested"
        elif response.failure_code == "AUTONOMY_NOT_PERMITTED" and any(
            reason in (response.message or "") for reason in _TEMPORARY_REFUSALS
        ):
            current = now or dt.datetime.now(dt.UTC)
            already_paused = any(i is not item and _waiting(i, current) for i in items)
            retry_at = current + dt.timedelta(minutes=LIMIT_RETRY_MINUTES)
            item["not_before"], item["note"] = retry_at.isoformat(), f"waiting: {response.message}"
            await self._save(task, items, running=True)
            if waited is None and not already_paused:  # once per pause, not per item or retry
                await self._incidents.post_in_thread(
                    task,
                    f"⏳ **Maintenance paused**: {response.message} Numi carries on in about "
                    f"{LIMIT_RETRY_MINUTES} minutes while the window is open.",
                )
            return "waiting for a limit"
        elif (
            response.failure_code == "DEPENDENCY_UNAVAILABLE"
            and item.get("retries", 0) < MAX_TRANSIENT_RETRIES
        ):
            item["retries"] = item.get("retries", 0) + 1
            await self._save(task, items, running=True)
            return "will retry"
        elif "no longer lists" in (response.message or ""):
            item["status"], item["note"] = NOT_NEEDED, response.message
            outcome = f"➖ {_what(item)} — no longer needed (a fresh check no longer lists it)."
        else:
            failed = response.status == ToolCallStatus.FAILED
            item["status"] = FAILED if failed else REFUSED
            item["note"] = response.message or response.failure_code or ""
            outcome = f"⚠️ {_what(item)} — {'failed' if failed else 'not run'}: {item['note']}"
        await self._save(task, items, running=True)
        await self._incidents.record(
            task.incident_id, "MAINTENANCE_ITEM", {"item": item["id"], "status": item["status"]}
        )
        if announce:
            await self._incidents.post_in_thread(task, outcome)
        return outcome

    async def _submit(self, server, task, item, request_id, approval_id):
        tool_id = f"database.{item['action']}"
        arguments = {
            "schema_name": item["schema"],
            "table": item["table"],
            "reason": f"Planned maintenance ({item['detail']}), Numi task {task.incident_id}"[:480],
        }
        if item["action"] == "rebuild_index":
            arguments["index_name"] = item["index"]
        request = ToolCallRequest(
            tool_id=tool_id,
            arguments=arguments,
            target={
                "environment": server.environment,
                "instance": server.server_id,
                "database": item["database"],
                "schema": item["schema"],
                "object": item["table"],
            },
            reason=arguments["reason"],
            conversation_id=f"incident:{task.incident_id}",
            request_id=request_id,
            channel=AUTONOMOUS_CHANNEL,
            channel_account_id=MONITOR_ACCOUNT,
            approval_id=approval_id,
        )
        try:
            return await self._tools.submit(request)
        except Exception as exc:  # noqa: BLE001
            return ToolCallResponse(
                status=ToolCallStatus.FAILED,
                failure_code="TRANSPORT_ERROR",
                message=f"the request to the Gateway failed ({type(exc).__name__})",
            )

    async def _verify(self, server, item) -> bool:
        result = await self._prober.call(
            server, MAINTENANCE_TOOL, reason="Numi maintenance verification", database=item["database"]
        )
        if not result.ok:
            return False
        wanted = "fragmented_index" if item["action"] == "rebuild_index" else "stale_statistics"
        return not any(
            r.get("candidate") == wanted
            and str(r.get("schema_name") or "").lower() == item["schema"].lower()
            and str(r.get("table_name") or "").lower() == item["table"].lower()
            and (not item["index"] or str(r.get("index_name") or "").lower() == item["index"].lower())
            for r in result.rows
        )

    async def _finish(self, task: IncidentView, items: list[dict]) -> None:
        ok = all(i["status"] in _OK_FINAL for i in items)
        counts: dict[str, int] = {}
        for i in items:
            counts[i["status"]] = counts.get(i["status"], 0) + 1
        breakdown = ", ".join(f"{n} {_STATUS_WORDS.get(s, s)}" for s, n in counts.items())
        await self._tools.update_incident(
            task.incident_id,
            IncidentUpdateRequest(
                state=IncidentState.RESOLVED if ok else IncidentState.ESCALATED,
                resolved_at=dt.datetime.now(dt.UTC) if ok else None,
            ),
        )
        await self._incidents.record(task.incident_id, "MAINTENANCE_FINISHED", {"counts": counts})
        await self._incidents.post_in_thread(
            task,
            f"🧰 **Maintenance finished** — {breakdown}."
            + ("" if ok else " What's left needs a DBA (see above)."),
        )

    # -- a DBA's click on a maintenance card ---------------------------------

    async def handle_approval(
        self,
        task: IncidentView,
        server: MonitoredServer | None,
        *,
        approval_id: str,
        decision: str,
        channel: str,
        channel_account_id: str,
        now: dt.datetime | None = None,
    ) -> AgentReply:
        if server is None:
            return AgentReply(text="This server isn't monitored any more; nothing was run.", status="error")
        async with self._lock(server.server_id):
            task = await self._tools.get_incident(task.incident_id) or task
            items = copy.deepcopy((task.evidence or {}).get("items") or [])
            item = next((i for i in items if i.get("approval_id") == approval_id), None)
            if item is None or item["status"] != AWAITING:
                return AgentReply(
                    text="This card is out of date — nothing was run.",
                    status="error",
                    approval_superseded=True,
                )
            now = now or dt.datetime.now(dt.UTC)
            if self._approval_expired(item, now):
                item["status"], item["note"] = EXPIRED, "nobody approved it within 10 minutes"
                await self._save(task, items)
                return AgentReply(
                    text="This approval expired — nothing was run.", status="error", approval_superseded=True
                )
            if decision != "approve":
                result = await self._tools.reject(approval_id, channel, channel_account_id)
                if result.get("status") == "ERROR":
                    return AgentReply(
                        text=f"The rejection wasn't accepted: {result.get('detail')}",
                        status="error",
                        approval_still_pending=True,
                    )
                item["status"], item["note"] = REJECTED, f"rejected by {channel_account_id}"
                await self._save(task, items)
                return AgentReply(text=f"❌ Rejected — {_what(item)} won't run.")
            result = await self._tools.approve(approval_id, channel, channel_account_id)
            if result.get("status") == "ERROR":
                return AgentReply(
                    text=f"The approval wasn't accepted: {result.get('detail')}",
                    status="error",
                    approval_still_pending=True,
                )
            if result.get("status") != "APPROVED":
                return AgentReply(
                    text="Approval recorded — a second approver is still needed.", approval_still_pending=True
                )
            outcome = await self._run_item(task, server, items, item, approval_id=approval_id, now=now)
            return AgentReply(text=f"Approved. {outcome}")

    # -- helpers --------------------------------------------------------------

    def _approval_expired(self, item: dict, now: dt.datetime) -> bool:
        try:
            asked = dt.datetime.fromisoformat(item.get("asked_at") or "")
        except ValueError:
            return True
        return (now - asked).total_seconds() > self.approval_ttl_seconds

    async def _save(
        self,
        task: IncidentView,
        items: list[dict],
        approval_id: str | None = None,
        running: bool = False,
    ):
        """Persist the items. `running`: this save follows an execution
        step, so the task is being worked (REMEDIATING), or waiting on a
        DBA (AWAITING_APPROVAL) when an item is."""
        state = None
        if any(i["status"] == AWAITING for i in items):
            state = IncidentState.AWAITING_APPROVAL
        elif running:
            state = IncidentState.REMEDIATING
        return await self._tools.update_incident(
            task.incident_id,
            IncidentUpdateRequest(
                evidence={**(task.evidence or {}), "items": items},
                summary=_summary(items),
                approval_id=approval_id,
                state=state,
            ),
        )


def maintenance_lines(evidence: dict[str, Any]) -> list[str]:
    return [
        f"{i['id']}: {_what(i)} — {i['detail']} ({_STATUS_WORDS.get(i['status'], i['status'])})"
        for i in (evidence.get("items") or [])[:10]
    ]


def suggestions_text(
    server: MonitoredServer, task: IncidentView | None, reviewed_at: dt.datetime, *, propose: bool
) -> str:
    """What one server needs, for a DBA asking in chat: the items on its
    open maintenance task that are still to do, and how to get them done."""
    when = reviewed_at.astimezone(dt.UTC).strftime("%d %b %H:%M UTC")
    listed = ((task.evidence or {}).get("items") or []) if task else []
    items = [i for i in listed if i["status"] not in _OK_FINAL]
    if not items:
        return (
            f"Nothing needs maintenance on {server.server_id}: Numi's review at {when} found no stale "
            "statistics or badly fragmented indexes."
        )
    heading = "suggested" if propose else "planned"
    lines = [f"**Maintenance {heading} on {server.server_id}** (Numi's review at {when}):"]
    lines += [_item_line(server, i, propose=propose) for i in items]
    if propose:
        lines.append(_how_to_schedule(server, items))
    return "\n".join(lines)


def _item_line(server: MonitoredServer, item: dict, *, propose: bool = False) -> str:
    authority = _suggestion(server, item) if propose else _authority(server, item)
    return f"• {_what(item)} — {item['detail']} ({authority})"


def _suggestion(server: MonitoredServer, item: dict) -> str:
    """How a DBA gets it done. Display only; the Gateway decides."""
    if item["status"] == TOO_LARGE:
        return "too large for Numi to rebuild — a DBA should schedule an online rebuild"
    if server.environment == "production":
        return "schedule it in chat; production needs a change ticket and an approval"
    return "schedule it in chat"


def _how_to_schedule(server: MonitoredServer, items: list[dict]) -> str:
    stats = any(i["action"] == "update_statistics" for i in items)
    rebuilds = any(i["action"] == "rebuild_index" and i["status"] != TOO_LARGE for i in items)
    what = "statistics updates and index rebuilds" if stats and rebuilds else (
        "statistics updates" if stats else "index rebuilds"
    )
    example = f"schedule {what} on {server.server_id} tonight at 2am"
    if server.environment == "production":
        example += ", change ticket CHG-1234"
    window = server.maintenance_window or {}
    note = (
        f" Production runs have to fall inside its maintenance window "
        f"({describe_window(window)})."
        if server.environment == "production" and window.get("start")
        else ""
    )
    return f"Numi won't run these on its own. To have them done, ask me, e.g. “{example}”.{note}"


def _authority(server: MonitoredServer, item: dict) -> str:
    """Display only; the Gateway decides."""
    if item["status"] == NEEDS_TICKET:
        return "plan only: production rebuilds need a change ticket"
    if item["status"] == TOO_LARGE:
        return "plan only: too large for Numi to rebuild — schedule an online rebuild"
    if item["action"] == "update_statistics" and server.environment == "development":
        return "Numi runs it in the window"
    return "needs a DBA's approval, asked when the window opens"


def _target_summary(server: MonitoredServer, item: dict) -> str:
    summary = f"{server.server_id} / {item['database']} / {item['schema']}.{item['table']}"
    return summary + (f" / {item['index']}" if item["index"] else "")


def _what(item: dict) -> str:
    target = f"{item['database']}.{item['schema']}.{item['table']}"
    if item["action"] == "rebuild_index":
        return f"rebuild index `{item['index']}` on `{target}`"
    return f"update statistics on `{target}`"


def _summary(items: list[dict]) -> str:
    stats = sum(1 for i in items if i["action"] == "update_statistics")
    rebuilds = len(items) - stats
    done = sum(1 for i in items if i["status"] in _OK_FINAL)
    return f"{stats} statistics update(s), {rebuilds} index rebuild(s); {done}/{len(items)} settled."


def _key(item: dict) -> tuple:
    return (item["database"], item["schema"], item["table"], item.get("index", ""), item["action"])


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _pages(item: dict) -> int:
    """The index size in pages — stored on newer items, read back out of the
    detail text on items planned before it was stored."""
    if item.get("pages"):
        return int(item["pages"])
    match = re.search(r"over ([\d,]+) pages", item.get("detail") or "")
    return int(match.group(1).replace(",", "")) if match else 0
