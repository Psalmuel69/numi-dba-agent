"""A DBA asking in plain words what maintenance a server needs gets Numi's
own maintenance review of it (every user database), with how to schedule
it, instead of a freeform investigation that may never look."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from numi.agent.autonomy.runtime import AutonomyRuntime
from numi.agent.orchestrator import _is_maintenance_question
from numi.common.config import Settings
from tests.unit.test_autonomy_incidents import FakeNotifier
from tests.unit.test_autonomy_maintenance import DEV, MaintenanceClient, _frag, _stale
from tests.unit.test_live_slack_run_fixes import _investigating, _orchestrator, _say
from tests.unit.test_maintenance_propose_mode import _manager

REVIEWED = dt.datetime(2026, 10, 12, 6, 0, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    "message",
    [
        "what maintenance does sqlserver-dev-01 need?",
        "Does postgres-dev-02 need any maintenance?",
        "is maintenance due on sqlserver-dev-01",
        "any index maintenance suggested for analytics-postgres-prod?",
        "which maintenance is pending on sqlserver-dev-01",
    ],
)
def test_maintenance_questions_are_recognized(message):
    assert _is_maintenance_question(message)


@pytest.mark.parametrize(
    "message",
    [
        "schedule statistics updates on postgres-dev-02 every night at 2am",
        "what maintenance is scheduled?",
        "the maintenance job failed on sqlserver-dev-01, why?",
        "check overall health on sqlserver-dev-01",
    ],
)
def test_other_messages_are_not(message):
    assert not _is_maintenance_question(message)


def _monitor_with(task):
    """A monitor whose review of DEV (with `task` open) is on file."""

    async def current_maintenance(server):
        return task, REVIEWED

    return SimpleNamespace(
        servers=[DEV], maintenance=SimpleNamespace(proposing=True), current_maintenance=current_maintenance
    )


@pytest.mark.asyncio
async def test_asking_what_a_server_needs_lists_the_suggestions_and_how_to_schedule():
    client = MaintenanceClient({"Sales": [_stale("orders", 50), _frag("lines", "ix_lines", 70)]}, [])
    manager, _ = _manager(client)
    task = await manager.review(DEV, ["Sales"])

    orchestrator = _orchestrator(servers=[{"id": "sqlserver-dev-01", "environment": "development"}])
    orchestrator.monitor = _monitor_with(task)
    entered = _investigating(orchestrator)
    reply = await _say(orchestrator, "what maintenance does sqlserver-dev-01 need?")

    assert entered == []  # answered from the review, no investigation
    assert "**Maintenance suggested on sqlserver-dev-01** (Numi's review at 12 Oct 06:00 UTC)" in reply.text
    assert "orders" in reply.text and "ix_lines" in reply.text
    assert "schedule statistics updates and index rebuilds on sqlserver-dev-01" in reply.text


@pytest.mark.asyncio
async def test_nothing_on_file_says_so_with_the_review_time():
    orchestrator = _orchestrator(servers=[{"id": "sqlserver-dev-01", "environment": "development"}])
    orchestrator.monitor = _monitor_with(None)
    _investigating(orchestrator)
    reply = await _say(orchestrator, "does sqlserver-dev-01 need any maintenance?")
    assert reply.text.startswith(
        "Nothing needs maintenance on sqlserver-dev-01: Numi's review at 12 Oct 06:00 UTC"
    )


@pytest.mark.asyncio
async def test_an_unmonitored_server_is_said_to_be_unreviewed():
    orchestrator = _orchestrator(servers=[{"id": "mysql-dev-01", "environment": "development"}])
    orchestrator.monitor = _monitor_with(None)
    _investigating(orchestrator)
    reply = await _say(orchestrator, "what maintenance does mysql-dev-01 need?")
    assert "mysql-dev-01 isn't monitored, so Numi doesn't review its maintenance" in reply.text


class _History:
    def __init__(self, last):
        self.last = last

    async def last_job_success(self, job_id, target=None):
        return self.last

    async def list_incidents(self, **kwargs):
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hours_ago", "reviews"), [(3, 0), (30, 1), (None, 1)], ids=["fresh", "over-a-day-old", "never"]
)
async def test_a_question_reviews_first_only_when_the_last_review_is_old(hours_ago, reviews):
    now = dt.datetime.now(dt.UTC)
    last = None if hours_ago is None else now - dt.timedelta(hours=hours_ago)
    runtime = AutonomyRuntime(
        settings=Settings(_env_file=None), tool_client=_History(last), notifier=FakeNotifier()
    )
    ran: list = []

    async def review(server):
        ran.append(server.server_id)

    runtime.review_maintenance = review  # type: ignore[method-assign]
    _, reviewed_at = await runtime.current_maintenance(DEV)
    assert len(ran) == reviews
    if reviews:
        assert dt.datetime.now(dt.UTC) - reviewed_at < dt.timedelta(minutes=1)  # the review just run
    else:
        assert reviewed_at == last
