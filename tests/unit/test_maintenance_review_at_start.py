"""The maintenance review after an Agent restart, and reviews whose reads
fail. A review can load a big server for minutes, so a restart only reviews
a server whose last review is over a day old; and a database that couldn't
be read never has its suggestions marked "no longer needed"."""

from __future__ import annotations

import datetime as dt

import pytest

from numi.agent.autonomy.maintenance import NOT_NEEDED, PENDING, TOO_LARGE, build_plan, merge_plan
from numi.agent.autonomy.runtime import AutonomyRuntime
from numi.common.config import Settings
from tests.unit.test_autonomy_incidents import FakeNotifier
from tests.unit.test_autonomy_maintenance import DEV, MaintenanceClient, _frag, _stale
from tests.unit.test_maintenance_propose_mode import _manager


class _JobHistory:
    def __init__(self, last):
        self.last = last
        self.asked: list[tuple[str, str | None]] = []

    async def last_job_success(self, job_id, target=None):
        self.asked.append((job_id, target))
        if isinstance(self.last, Exception):
            raise self.last
        return self.last


def _runtime(history) -> tuple[AutonomyRuntime, list]:
    runtime = AutonomyRuntime(
        settings=Settings(_env_file=None, maintenance_mode="propose"),
        tool_client=history,
        notifier=FakeNotifier(),
    )
    reviewed: list = []

    async def review(server):
        reviewed.append(server.server_id)

    runtime.review_maintenance = review  # type: ignore[method-assign]
    return runtime, reviewed


@pytest.mark.asyncio
async def test_a_restart_skips_the_review_when_the_last_one_is_recent():
    history = _JobHistory(dt.datetime.now(dt.UTC) - dt.timedelta(hours=3))
    runtime, reviewed = _runtime(history)
    await runtime._maintenance_step(DEV, first_cycle=True)
    assert reviewed == []
    assert history.asked == [("maintenance_review", DEV.server_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "last",
    [None, dt.datetime.now(dt.UTC) - dt.timedelta(hours=30), RuntimeError("Gateway down")],
    ids=["never", "over-a-day-old", "unknown"],
)
async def test_a_restart_reviews_when_the_last_review_is_old_or_unknown(last):
    runtime, reviewed = _runtime(_JobHistory(last))
    await runtime._maintenance_step(DEV, first_cycle=True)
    assert reviewed == [DEV.server_id]


@pytest.mark.asyncio
async def test_a_review_skipped_at_start_still_counts_for_the_daily_one():
    now = dt.datetime.now(dt.UTC)
    runtime, reviewed = _runtime(_JobHistory(now - dt.timedelta(minutes=10)))
    runtime._settings.maintenance_review_hour_utc = now.hour
    await runtime._maintenance_step(DEV, first_cycle=True)
    await runtime._maintenance_step(DEV, first_cycle=False)
    assert reviewed == []  # today's review already ran


def test_items_in_a_database_that_could_not_be_read_are_left_as_they_were():
    existing = build_plan(
        DEV, [{**_stale("a", 50), "database": "Big"}, {**_stale("b", 50), "database": "Small"}]
    )
    items, added = merge_plan(existing, [], unread={"Big"})
    assert added == 0
    assert [(i["database"], i["status"]) for i in items] == [("Big", PENDING), ("Small", NOT_NEEDED)]


class _TimingOutClient(MaintenanceClient):
    def __init__(self, candidates, failing: set[str]):
        super().__init__(candidates, [])
        self.failing = failing

    async def submit(self, request):
        if request.target.get("database") in self.failing:
            raise TimeoutError("read timed out")
        return await super().submit(request)


@pytest.mark.asyncio
async def test_a_timed_out_read_never_clears_that_databases_suggestions():
    # Too large to schedule: a suggestion that stands until the index is fixed.
    big_index = _frag("ledger", "ix_ledger", 100, pages=900_000)
    client = _TimingOutClient({"Blackstone": [big_index], "Sales": [_stale("orders", 50)]}, failing=set())
    manager, _ = _manager(client)
    task = await manager.review(DEV, ["Blackstone", "Sales"])
    assert {i["database"]: i["status"] for i in task.evidence["items"]} == {
        "Blackstone": TOO_LARGE,
        "Sales": PENDING,
    }

    client.failing = {"Blackstone"}
    task = await manager.review(DEV, ["Blackstone", "Sales"])
    assert {i["database"]: i["status"] for i in task.evidence["items"]} == {
        "Blackstone": TOO_LARGE,  # unread this time: unchanged
        "Sales": PENDING,
    }
