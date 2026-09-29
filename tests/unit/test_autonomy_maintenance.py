"""Stage 5 / M5.3: the maintenance workflow — review, plan, in-window
execution under the Gateway's authority, verification, approvals."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.autonomy.maintenance import (
    AWAITING,
    DONE,
    EXPIRED,
    MAINTENANCE_TOOL,
    NEEDS_TICKET,
    NOT_NEEDED,
    PENDING,
    MaintenanceManager,
    build_plan,
    merge_plan,
)
from numi.agent.autonomy.probes import MonitoredServer
from numi.common.maintenance import is_within_maintenance_window
from numi.common.models.incident import IncidentState
from numi.common.models.tool import ToolCallResponse, ToolCallStatus
from numi.gateway.domain.autonomy import AutonomyConfig, AutonomyGate
from tests.unit.test_autonomy_incidents import FakeNotifier
from tests.unit.test_autonomy_remediation import ActingClient

ALWAYS = {"timezone": "UTC", "start": "00:00", "end": "23:59"}
DEV = MonitoredServer("sqlserver-dev-01", "sqlserver", "development", 120, maintenance_window=ALWAYS)
PROD = MonitoredServer("analytics-postgres-prod", "postgresql", "production", 120, maintenance_window=ALWAYS)
IN_WINDOW = dt.datetime(2026, 9, 29, 12, 0, tzinfo=dt.UTC)


def _stale(table, pct, rows=5000):
    return {
        "candidate": "stale_statistics",
        "schema_name": "dbo",
        "table_name": table,
        "index_name": None,
        "row_count": rows,
        "modified_pct": pct,
    }


def _frag(table, index, pct, pages=2000):
    return {
        "candidate": "fragmented_index",
        "schema_name": "dbo",
        "table_name": table,
        "index_name": index,
        "fragmentation_pct": pct,
        "page_count": pages,
    }


# --- plan ---------------------------------------------------------------------------


def test_the_plan_puts_the_worst_first_and_caps_at_five():
    candidates = [
        {**_stale("a", 25), "database": "Db"},
        {**_stale("b", 90), "database": "Db"},
        {**_frag("c", "ix_c", 40, 1000), "database": "Db"},
        {**_frag("d", "ix_d", 80, 5000), "database": "Db"},
        *({**_stale(f"t{n}", 30), "database": "Db"} for n in range(5)),
    ]
    plan = build_plan(DEV, candidates)
    assert len(plan) == 5
    assert [(i["action"], i["table"]) for i in plan[:3]] == [
        ("rebuild_index", "d"),
        ("rebuild_index", "c"),
        ("update_statistics", "b"),
    ]
    assert plan[0]["detail"] == "80% fragmented over 5,000 pages (39 MB)"
    assert plan[2]["detail"] == "90% of 5,000 rows modified since statistics were last updated"
    assert all(i["status"] == PENDING for i in plan)


def test_a_production_rebuild_is_plan_only():
    plan = build_plan(
        PROD, [{**_frag("c", "ix", 50), "database": "Db"}, {**_stale("s", 50), "database": "Db"}]
    )
    assert [i["status"] for i in plan] == [NEEDS_TICKET, PENDING]


def test_merging_a_new_review_keeps_history_adds_new_and_drops_what_cleared():
    existing = build_plan(DEV, [{**_stale("a", 50), "database": "Db"}, {**_stale("b", 40), "database": "Db"}])
    existing[0]["status"] = DONE
    fresh = build_plan(DEV, [{**_stale("c", 60), "database": "Db"}])
    items, added = merge_plan(existing, fresh)
    assert added == 1
    assert [(i["table"], i["status"]) for i in items] == [("a", DONE), ("b", NOT_NEEDED), ("c", PENDING)]
    assert items[-1]["id"] == "i3"


# --- the runner ------------------------------------------------------------------------


class MaintenanceClient(ActingClient):
    """Incident store + a Gateway whose maintenance candidates react to the
    actions run against them, like a real database would."""

    def __init__(self, candidates: dict[str, list[dict]], actions):
        super().__init__(actions)
        self.candidates = candidates
        self.reads = 0

    async def submit(self, request):
        if request.tool_id == MAINTENANCE_TOOL:
            self.reads += 1
            rows = self.candidates.get(request.target.get("database"), [])
            return ToolCallResponse(status=ToolCallStatus.EXECUTED, result={"rows": list(rows)}, message="ok")
        self.writes.append(request)
        response = self.actions.pop(0)
        if response.status == ToolCallStatus.EXECUTED:
            db = request.target["database"]
            self.candidates[db] = [
                r for r in self.candidates.get(db, []) if r["table_name"] != request.arguments["table"]
            ]
        return response


def _executed():
    return ToolCallResponse(status=ToolCallStatus.EXECUTED, result={"rows": []}, message="Completed.")


def _approval(approval_id="appr_m1"):
    return ToolCallResponse(
        status=ToolCallStatus.APPROVAL_REQUIRED,
        approval_id=approval_id,
        risk={"risk_level": "MEDIUM"},
        message="needs approval",
    )


def _manager(client):
    notifier = FakeNotifier()
    incidents = IncidentManager(tool_client=client, notifier=notifier, channel_id="C")
    return MaintenanceManager(tool_client=client, incidents=incidents), notifier


@pytest.mark.asyncio
async def test_review_opens_one_task_per_server_and_does_not_duplicate_items():
    client = MaintenanceClient({"Sales": [_stale("orders", 50)]}, [])
    manager, notifier = _manager(client)
    task = await manager.review(DEV, ["master", "Sales"])
    assert task.kind == "MAINTENANCE_DUE" and task.priority == "P4"
    assert client.reads == 1  # system databases are skipped
    assert "Maintenance due on sqlserver-dev-01" in notifier.posts[0][1]
    assert "Numi runs it in the window" in notifier.posts[0][1]

    again = await manager.review(DEV, ["Sales"])
    assert again.incident_id == task.incident_id
    assert len(again.evidence["items"]) == 1
    assert len(notifier.posts) == 1


@pytest.mark.asyncio
async def test_unattended_stats_update_then_an_approval_card_then_finish():
    client = MaintenanceClient(
        {"Sales": [_stale("orders", 50), _frag("lines", "ix_lines", 70)]},
        # 1st write (rebuild) asks for approval; after approval it executes;
        # then the stats update executes unattended.
        [_approval(), _executed(), _executed()],
    )
    manager, notifier = _manager(client)
    task = await manager.review(DEV, ["Sales"])

    await manager.run_window(DEV, IN_WINDOW)
    stored = await client.get_incident(task.incident_id)
    rebuild = next(i for i in stored.evidence["items"] if i["action"] == "rebuild_index")
    assert rebuild["status"] == AWAITING and rebuild["approval_id"] == "appr_m1"
    assert stored.state == IncidentState.AWAITING_APPROVAL
    assert stored.approval_id == "appr_m1"  # how the click is routed back
    assert notifier.cards and notifier.cards[-1].tool_id == "database.rebuild_index"

    # While a card is open, nothing else runs.
    await manager.run_window(DEV, IN_WINDOW)
    assert len(client.writes) == 1

    reply = await manager.handle_approval(
        stored,
        DEV,
        approval_id="appr_m1",
        decision="approve",
        channel="slack",
        channel_account_id="U1",
        now=IN_WINDOW + dt.timedelta(minutes=1),
    )
    assert "Approved" in reply.text and "done" in reply.text
    assert client.writes[-1].approval_id == "appr_m1"
    # The reply carries the outcome; the thread doesn't get it twice.
    assert not any("rebuild index" in text and "done" in text for _, text in notifier.posts)

    await manager.run_window(DEV, IN_WINDOW)  # the stats update, unattended
    stats_write = client.writes[-1]
    assert stats_write.tool_id == "database.update_statistics" and stats_write.approval_id is None
    assert [o["outcome"] for o in client.outcomes] == ["VERIFIED"]  # only the unattended one

    await manager.run_window(DEV, IN_WINDOW)  # nothing left: finish
    final = await client.get_incident(task.incident_id)
    assert final.state == IncidentState.RESOLVED
    assert all(i["status"] == DONE for i in final.evidence["items"])
    assert "Maintenance finished" in notifier.posts[-1][1]


@pytest.mark.asyncio
async def test_nothing_runs_outside_the_window():
    closed = MonitoredServer(
        "sqlserver-dev-01",
        "sqlserver",
        "development",
        120,
        maintenance_window={"timezone": "UTC", "start": "01:00", "end": "04:00"},
    )
    client = MaintenanceClient({"Sales": [_stale("orders", 50)]}, [_executed()])
    manager, _ = _manager(client)
    await manager.review(closed, ["Sales"])
    await manager.run_window(closed, IN_WINDOW)  # 12:00 UTC
    assert client.writes == []


@pytest.mark.asyncio
async def test_an_unanswered_card_expires_and_the_task_moves_on():
    client = MaintenanceClient(
        {"Sales": [_frag("lines", "ix", 70), _stale("orders", 50)]}, [_approval(), _executed()]
    )
    manager, _ = _manager(client)
    task = await manager.review(DEV, ["Sales"])
    await manager.run_window(DEV, IN_WINDOW)
    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=11))
    items = (await client.get_incident(task.incident_id)).evidence["items"]
    assert [i["status"] for i in items] == [EXPIRED, DONE]
    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=12))
    assert (await client.get_incident(task.incident_id)).state == IncidentState.ESCALATED


@pytest.mark.asyncio
async def test_an_escalated_task_is_announced_once_and_resumes_after_a_new_review():
    # Found live: an ESCALATED task stays open, so every monitor cycle found
    # nothing left to run and posted "Maintenance finished" again (15 times
    # in 30 minutes).
    client = MaintenanceClient({"Sales": [_frag("lines", "ix", 70)]}, [_approval(), _approval("appr_m2")])
    manager, notifier = _manager(client)
    task = await manager.review(DEV, ["Sales"])
    await manager.run_window(DEV, IN_WINDOW)
    for minutes in (11, 12, 14, 16):
        await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=minutes))
    assert (await client.get_incident(task.incident_id)).state == IncidentState.ESCALATED
    assert sum("Maintenance finished" in text for _, text in notifier.posts) == 1

    # The next review retries the expired item: the task runs again.
    await manager.review(DEV, ["Sales"])
    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=20))
    stored = await client.get_incident(task.incident_id)
    assert stored.state == IncidentState.AWAITING_APPROVAL
    assert stored.evidence["items"][0]["approval_id"] == "appr_m2"


@pytest.mark.asyncio
async def test_a_production_rebuild_is_never_submitted_and_leaves_the_task_escalated():
    client = MaintenanceClient({"app": [_frag("orders", "ix_o", 70)]}, [])
    manager, notifier = _manager(client)
    task = await manager.review(PROD, ["app"])
    assert "production rebuilds need a change ticket" in notifier.posts[0][1]
    await manager.run_window(PROD, IN_WINDOW)
    assert client.writes == []
    assert (await client.get_incident(task.incident_id)).state == IncidentState.ESCALATED


@pytest.mark.asyncio
async def test_an_item_the_gateway_no_longer_sees_is_marked_not_needed():
    gone = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="AUTONOMY_NOT_PERMITTED",
        message="Numi won't run this maintenance on dbo.orders on its own: a fresh check no longer "
        "lists it as needing maintenance.",
    )
    client = MaintenanceClient({"Sales": [_stale("orders", 50)]}, [gone])
    manager, _ = _manager(client)
    task = await manager.review(DEV, ["Sales"])
    await manager.run_window(DEV, IN_WINDOW)
    [item] = (await client.get_incident(task.incident_id)).evidence["items"]
    assert item["status"] == NOT_NEEDED


def _limit_refusal():
    return ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="AUTONOMY_NOT_PERMITTED",
        message="Numi has already acted on its own 3 times on sqlserver-dev-01 in the last hour "
        "(the limit is 3).",
    )


@pytest.mark.asyncio
async def test_the_hourly_limit_defers_an_item_instead_of_escalating_the_task():
    # Found live: the 4th unattended update of the hour was refused and the
    # task escalated although the window was open all day.
    client = MaintenanceClient(
        {"Sales": [_stale("orders", 50)]}, [_limit_refusal(), _limit_refusal(), _executed()]
    )
    manager, notifier = _manager(client)
    task = await manager.review(DEV, ["Sales"])

    await manager.run_window(DEV, IN_WINDOW)
    [item] = (await client.get_incident(task.incident_id)).evidence["items"]
    assert item["status"] == PENDING and item["not_before"]
    assert "Maintenance paused" in notifier.posts[-1][1] and "in the last hour" in notifier.posts[-1][1]

    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=5))  # still waiting
    assert len(client.writes) == 1
    assert (await client.get_incident(task.incident_id)).state != IncidentState.ESCALATED

    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=16))  # refused again, quietly
    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=32))  # runs
    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=33))  # finishes
    final = await client.get_incident(task.incident_id)
    assert len(client.writes) == 3
    assert final.state == IncidentState.RESOLVED
    assert final.evidence["items"][0]["status"] == DONE and "not_before" not in final.evidence["items"][0]
    assert sum("Maintenance paused" in text for _, text in notifier.posts) == 1


@pytest.mark.asyncio
async def test_a_pause_is_announced_once_for_the_task_not_once_per_item():
    client = MaintenanceClient(
        {"Sales": [_stale("orders", 50), _stale("lines", 40)]}, [_limit_refusal(), _limit_refusal()]
    )
    manager, notifier = _manager(client)
    task = await manager.review(DEV, ["Sales"])
    await manager.run_window(DEV, IN_WINDOW)  # orders: paused
    await manager.run_window(DEV, IN_WINDOW + dt.timedelta(minutes=1))  # lines: paused too, quietly
    items = (await client.get_incident(task.incident_id)).evidence["items"]
    assert all(i["status"] == PENDING and i["not_before"] for i in items)
    assert sum("Maintenance paused" in text for _, text in notifier.posts) == 1


@pytest.mark.asyncio
async def test_a_refusal_that_will_not_clear_by_itself_is_still_final():
    from numi.agent.autonomy.maintenance import REFUSED

    not_permitted = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="AUTONOMY_NOT_PERMITTED",
        message="Numi may not run database.update_statistics on its own in production.",
    )
    client = MaintenanceClient({"Sales": [_stale("orders", 50)]}, [not_permitted])
    manager, _ = _manager(client)
    task = await manager.review(DEV, ["Sales"])
    await manager.run_window(DEV, IN_WINDOW)
    [item] = (await client.get_incident(task.incident_id)).evidence["items"]
    assert item["status"] == REFUSED


# --- the Gateway's maintenance preconditions ----------------------------------------


def _window_around(now, open_):
    start, end = (
        (now - dt.timedelta(hours=1), now + dt.timedelta(hours=1))
        if open_
        else (now + dt.timedelta(hours=2), now + dt.timedelta(hours=3))
    )
    return {"timezone": "UTC", "start": start.strftime("%H:%M"), "end": end.strftime("%H:%M")}


async def _preconditions(rows, *, open_=True, index=None):
    now = dt.datetime.now(dt.UTC)

    async def read_tool(ctx, tool_id):
        assert tool_id == "database.get_maintenance_candidates"
        return rows

    gate = AutonomyGate(AutonomyConfig(), session=None, read_tool=read_tool)
    ctx = SimpleNamespace(maintenance_window=_window_around(now, open_))
    target = SimpleNamespace(schema_name="dbo", object_name="orders")
    args = {"schema_name": "dbo", "table": "orders", **({"index_name": index} if index else {})}
    return await gate._maintenance_preconditions(ctx, target, args)


@pytest.mark.asyncio
async def test_unattended_maintenance_needs_the_window_and_a_fresh_listing():
    from numi.common.models.failures import NumiError

    evidence = await _preconditions([_stale("orders", 40)])
    assert evidence["in_window"] is True and evidence["candidate"]["table_name"] == "orders"

    with pytest.raises(NumiError, match="outside the server's maintenance window"):
        await _preconditions([_stale("orders", 40)], open_=False)
    with pytest.raises(NumiError, match="no longer lists it"):
        await _preconditions([_stale("other", 40)])
    with pytest.raises(NumiError, match="no longer lists it"):
        await _preconditions([_stale("orders", 40)], index="ix_o")  # the index isn't listed
    assert (await _preconditions([_frag("orders", "ix_o", 50)], index="ix_o"))["candidate"][
        "index_name"
    ] == "ix_o"


def test_the_shared_window_check_wraps_midnight():
    window = {"timezone": "UTC", "start": "22:00", "end": "02:00"}
    assert is_within_maintenance_window(window, dt.datetime(2026, 9, 29, 23, 30, tzinfo=dt.UTC))
    assert is_within_maintenance_window(window, dt.datetime(2026, 9, 30, 1, 0, tzinfo=dt.UTC))
    assert not is_within_maintenance_window(window, dt.datetime(2026, 9, 30, 12, 0, tzinfo=dt.UTC))
    assert is_within_maintenance_window({}, IN_WINDOW)  # none configured: unrestricted


def test_the_shipped_policy_lets_dev_statistics_run_unattended_only():
    from pathlib import Path

    config = AutonomyConfig.load(Path(__file__).resolve().parents[2] / "config" / "autonomy.yaml")
    assert config.levels["development"]["database.update_statistics"] == 3
    assert config.levels["development"]["database.rebuild_index"] == 2
    assert config.levels["production"]["database.update_statistics"] == 2


def test_huge_indexes_are_plan_only_and_the_wording_reads_well():
    from numi.agent.autonomy.maintenance import TOO_LARGE

    plan = build_plan(
        DEV,
        [
            {**_frag("big", "pk_big", 99, 1_000_157), "database": "Db"},
            {**_stale("hot", 13720, rows=4032), "database": "Db"},
        ],
    )
    assert plan[0]["status"] == TOO_LARGE
    assert plan[0]["detail"] == "99% fragmented over 1,000,157 pages (7.6 GB)"
    assert plan[1]["detail"] == "137× as many changes as its 4,032 rows since statistics were last updated"


@pytest.mark.asyncio
async def test_an_oversized_rebuild_is_never_submitted_even_if_planned_earlier_or_approved():
    from numi.agent.autonomy.maintenance import TOO_LARGE

    client = MaintenanceClient({"Db": [_frag("big", "pk_big", 99, 2000)]}, [_approval()])
    manager, notifier = _manager(client)
    task = await manager.review(DEV, ["Db"])
    # An item planned before sizes were stored: only the detail text has it.
    stored = await client.get_incident(task.incident_id)
    old = {**stored.evidence["items"][0], "detail": "99% fragmented over 1,000,157 pages"}
    old.pop("pages")
    await manager._save(stored, [old])

    await manager.run_window(DEV, IN_WINDOW)

    assert client.writes == []
    [item] = (await client.get_incident(task.incident_id)).evidence["items"]
    assert item["status"] == TOO_LARGE
    assert "too large for Numi to rebuild" in notifier.posts[-1][1]


def test_a_new_review_retries_what_failed_but_not_what_a_dba_rejected():
    from numi.agent.autonomy.maintenance import FAILED, REFUSED, REJECTED

    existing = build_plan(
        DEV,
        [{**_stale(t, 50), "database": "Db"} for t in ("a", "b", "c")],
    )
    existing[0]["status"], existing[1]["status"], existing[2]["status"] = REFUSED, FAILED, REJECTED
    fresh = build_plan(DEV, [{**_stale(t, 50), "database": "Db"} for t in ("a", "b", "c")])
    items, added = merge_plan(existing, fresh)
    assert added == 0
    assert [i["status"] for i in items] == [PENDING, PENDING, REJECTED]
