"""Maintenance DBAs schedule from chat, on the Agent's side
(agent.maintenance_schedules): reading the request, asking for what's
missing, the card, decisions, and the runs."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from numi.agent.maintenance_schedules import (
    MaintenanceScheduleRunner,
    ScheduleChat,
    card_for,
    looks_like_a_schedule_request,
)
from numi.common.models.tool import ToolCallResponse, ToolCallStatus

SID = "msch_01M4EA6V0CMTG29D0A9SEX5BVW"
CONVERSATION = "slack:C123:1790000000.000100"
SETTINGS = SimpleNamespace(maintenance_schedule_timezone="Africa/Lagos", incident_slack_channel="C_INC")


def _view(**overrides):
    view = {
        "schedule_id": SID,
        "status": "PENDING_CONFIRMATION",
        "status_words": "waiting for its owner to confirm it",
        "owner": {"subject_id": "s", "display": "DBA Two", "channel": "slack", "channel_account_id": "U2"},
        "conversation_id": CONVERSATION,
        "server_id": "postgres-dev-02",
        "environment": "development",
        "databases": ["TestDatabase"],
        "operations": ["update_statistics"],
        "what": "statistics updates",
        "cadence": {"kind": "daily", "time": "02:00", "timezone": "Africa/Lagos"},
        "description": "Every day at 02:00 Africa/Lagos",
        "change_ticket": None,
        "max_items": 5,
        "run_minutes": 60,
        "needs_approval": False,
        "approver": None,
        "expires_at": (dt.datetime.now(dt.UTC) + dt.timedelta(hours=3)).isoformat(),
        "warnings": [],
        "next_run_at": "2026-10-09T01:00:00+00:00",
    }
    view.update(overrides)
    return view


class _Tools:
    def __init__(self, *, created=(), decided=None, schedules=(), current=None, servers=None):
        self.created_requests = []
        self.decisions = []
        self._created = list(created)
        self._decided = decided
        self._schedules = list(schedules)
        self._current = current or {"status": "ACTIVE"}
        self._servers = servers or [
            {"id": "postgres-dev-02", "environment": "development", "aliases": ["pg2"], "status": "active"}
        ]

    async def list_servers(self):
        return self._servers

    async def create_maintenance_schedule(self, request):
        self.created_requests.append(request)
        return self._created.pop(0)

    async def decide_maintenance_schedule(self, schedule_id, decision, channel, account):
        self.decisions.append((schedule_id, decision, account))
        return self._decided or _view(status="ACTIVE")

    async def get_maintenance_schedule(self, schedule_id):
        return self._current

    async def list_maintenance_schedules(self, *, statuses=None, server_id=None):
        return self._schedules


class _LLM:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    async def extract_maintenance_schedule(self, *, message, context):
        self.calls.append((message, context))
        return self.answers.pop(0)


def _state():
    return SimpleNamespace(conversation_id=CONVERSATION, pending_schedule_request=None)


NIGHTLY = {
    "is_schedule_request": True,
    "server": "postgres-dev-02",
    "databases": ["TestDatabase"],
    "operations": ["update_statistics"],
    "kind": "daily",
    "time": "02:00",
}


def test_scheduling_requests_are_recognised_and_other_messages_left_alone():
    for message in (
        "schedule a statistics update on postgres-dev-02 every night at 2am",
        "set up weekly index rebuilds on sqlserver-dev-01 on Sundays",
        "can you update stats on analytics-postgres-prod tonight at 1am",
        "rebuild the fragmented indexes every weekend on postgres-dev-02",
    ):
        assert looks_like_a_schedule_request(message), message
    for message in (
        "why did last night's index rebuild fail?",
        "Investigate slow queries on postgres-dev-02",
        "check blocking on postgres-dev-02",
        "update statistics on public.orders now",
    ):
        assert not looks_like_a_schedule_request(message), message


@pytest.mark.asyncio
async def test_a_development_request_becomes_a_card_its_owner_confirms():
    tools = _Tools(created=[_view()])
    llm = _LLM(dict(NIGHTLY))
    state = _state()

    reply = await ScheduleChat(tools, SETTINGS).handle(
        state, "schedule stats updates on postgres-dev-02 TestDatabase every night at 2am", "slack", "U2", llm
    )

    [request] = tools.created_requests
    assert request.server_id == "postgres-dev-02" and request.databases == ["TestDatabase"]
    assert request.cadence["timezone"] == "Africa/Lagos"  # the setting, as the DBA named none
    assert request.conversation_id == CONVERSATION and request.channel_account_id == "U2"
    assert "Known servers: postgres-dev-02 (development, also called pg2)" in llm.calls[0][1]
    assert reply.status == "approval_required"
    assert reply.approval_card.approval_id == SID
    assert (reply.approval_card.approve_label, reply.approval_card.reject_label) == ("Confirm", "Cancel")
    assert reply.approval_card.title == "CONFIRM MAINTENANCE SCHEDULE"
    assert "Confirm it below" in reply.text and "Every day at 02:00 Africa/Lagos" in reply.text
    assert state.pending_schedule_request is None


@pytest.mark.asyncio
async def test_production_asks_for_the_change_ticket_and_the_answer_completes_it():
    prod = {**NIGHTLY, "server": "analytics-postgres-prod", "ends_on": "2026-10-15"}
    refused = {
        "error": "Production maintenance needs a change ticket. Which change ticket covers it?",
        "missing": ["change_ticket"],
    }
    approved_view = _view(status="PENDING_APPROVAL", environment="production", change_ticket="CHG-4521")
    tools = _Tools(created=[refused, approved_view])
    llm = _LLM(dict(prod), {**prod, "change_ticket": "CHG-4521"})
    chat, state = ScheduleChat(tools, SETTINGS), _state()

    ask = await chat.handle(
        state, "update stats on analytics-postgres-prod nightly at 2am until the 15th", "slack", "U2", llm
    )
    assert ask.status == "clarification" and ask.text.endswith("Which change ticket covers it?")
    assert state.pending_schedule_request["missing"] == ["change_ticket"]

    reply = await chat.handle(state, "CHG-4521", "slack", "U2", llm)
    combined = llm.calls[1][0]
    assert "nightly at 2am" in combined and combined.endswith("CHG-4521")
    assert tools.created_requests[1].change_ticket == "CHG-4521"
    assert reply.approval_card.title == "MAINTENANCE SCHEDULE NEEDS APPROVAL"
    assert (reply.approval_card.approve_label, reply.approval_card.reject_label) == ("Approve", "Reject")
    assert "Change ticket: CHG-4521" in reply.text and "approve it below" in reply.text
    assert state.pending_schedule_request is None


@pytest.mark.asyncio
async def test_never_mind_drops_a_pending_request_and_a_long_new_message_moves_on():
    tools = _Tools(created=[{"error": "Which change ticket covers it?", "missing": ["change_ticket"]}])
    chat, state = ScheduleChat(tools, SETTINGS), _state()
    await chat.handle(
        state, "schedule stats on analytics-postgres-prod every night at 2am", "slack", "U2", _LLM(NIGHTLY)
    )
    assert (await chat.handle(state, "never mind", "slack", "U2", _LLM())).text.startswith("OK")
    assert state.pending_schedule_request is None

    # A new request instead of an answer: the pending one is dropped.
    for unrelated in (
        "Investigate slow queries on postgres-dev-02",
        "the reporting job on postgres-dev-02 has been crawling since this morning and users noticed",
    ):
        state.pending_schedule_request = {
            "text": "x",
            "missing": ["change_ticket"],
            "at": dt.datetime.now(dt.UTC).isoformat(),
        }
        assert await chat.handle(state, unrelated, "slack", "U2", _LLM()) is None
        assert state.pending_schedule_request is None


@pytest.mark.asyncio
async def test_what_is_missing_is_asked_before_the_gateway_is_called():
    tools = _Tools()
    chat, state = ScheduleChat(tools, SETTINGS), _state()
    reply = await chat.handle(
        state,
        "schedule maintenance on postgres-dev-02 every night",
        "slack",
        "U2",
        _LLM({**NIGHTLY, "time": None}),
    )
    assert reply.status == "clarification" and "When should it run?" in reply.text
    assert tools.created_requests == []


@pytest.mark.asyncio
async def test_a_message_the_llm_says_isnt_a_schedule_is_left_for_the_investigation():
    reply = await ScheduleChat(_Tools(), SETTINGS).handle(
        _state(),
        "plan a review of every index on postgres-dev-02",
        "slack",
        "U2",
        _LLM({"is_schedule_request": False}),
    )
    assert reply is None


@pytest.mark.asyncio
async def test_pause_resume_and_cancel_by_id_by_command_and_by_server():
    tools = _Tools(decided=_view(status="PAUSED"), schedules=[_view(status="ACTIVE")])
    chat = ScheduleChat(tools, SETTINGS)
    paused = await chat.handle(_state(), f"pause {SID.lower()}", "slack", "U2", _LLM())
    assert tools.decisions[-1] == (SID, "pause", "U2") and "Paused" in paused.text
    await chat.command(f"cancel {SID}", "slack", "U2")
    assert tools.decisions[-1][1] == "cancel"
    await chat.handle(_state(), "cancel the nightly maintenance on postgres-dev-02", "slack", "U2", _LLM())
    assert tools.decisions[-1] == (SID, "cancel", "U2")
    listing = await chat.command("schedules", "slack", "U2")
    assert SID in listing.text and "owner DBA Two" in listing.text


@pytest.mark.asyncio
async def test_a_click_says_what_happened_and_a_refusal_keeps_the_card_open():
    tools = _Tools(decided=_view(status="ACTIVE", approver="DBA Three"))
    done = await ScheduleChat(tools, SETTINGS).decide(SID, "approve", "slack", "U3")
    assert done.text.startswith(f"✅ Scheduled `{SID}`") and "Approved by DBA Three" in done.text
    assert "First run Fri 09 Oct 02:00 Africa/Lagos (01:00 UTC)" in done.text

    refusing = _Tools(
        decided={"error": "Your role (DBA_L1) may not run statistics updates in production"},
        current={"status": "PENDING_APPROVAL"},
    )
    refused = await ScheduleChat(refusing, SETTINGS).decide(SID, "approve", "slack", "U1")
    assert refused.status == "error" and refused.approval_still_pending is True


def test_the_card_says_how_long_it_waits():
    now = dt.datetime.now(dt.UTC)
    card = card_for(_view(expires_at=(now + dt.timedelta(hours=5)).isoformat()), now)
    assert 4 * 3600 < card.expires_in_seconds <= 5 * 3600
    assert card.target_summary == "postgres-dev-02 / TestDatabase"


# --- the runs ----------------------------------------------------------------------------------


class _RunTools:
    def __init__(self, rows, write_responses, *, claim="run_1", servers=None):
        self.rows = {db: list(r) for db, r in rows.items()}
        self.write_responses = list(write_responses)
        self.claim = claim
        self.claims = []
        self.submitted = []
        self.finished = []
        self.servers = servers or []

    async def due_maintenance_runs(self):
        now = dt.datetime.now(dt.UTC)
        return [
            {
                "schedule": _view(status="ACTIVE"),
                "occurrence_start": now.isoformat(),
                "occurrence_end": (now + dt.timedelta(hours=1)).isoformat(),
            }
        ]

    async def claim_maintenance_run(self, schedule_id, start):
        self.claims.append(schedule_id)
        claimed, self.claim = self.claim, None
        return claimed

    async def submit(self, request):
        self.submitted.append(request)
        db = request.target["database"]
        if request.tool_id == "database.get_maintenance_candidates":
            return ToolCallResponse(
                status=ToolCallStatus.EXECUTED, result={"rows": list(self.rows.get(db, []))}, message="ok"
            )
        response = self.write_responses.pop(0)
        if response.status == ToolCallStatus.EXECUTED:
            self.rows[db] = [
                r for r in self.rows.get(db, []) if r["table_name"] != request.arguments["table"]
            ]
        return response

    async def finish_job_run(self, run_id, status, detail=""):
        self.finished.append((run_id, status, detail))

    async def list_servers(self):
        return self.servers


class _Publisher:
    def __init__(self):
        self.posts = []

    async def post(self, *, channel_id, text, thread_ts=""):
        self.posts.append((channel_id, thread_ts, text))


def _stale(table, pct):
    return {
        "candidate": "stale_statistics",
        "schema_name": "public",
        "table_name": table,
        "modified_pct": pct,
        "row_count": 5000,
    }


def _runner(tools, publisher):
    return MaintenanceScheduleRunner(
        tool_client=tools, publisher=publisher, settings=SETTINGS, write_spacing_seconds=0
    )


@pytest.mark.asyncio
async def test_a_due_run_is_claimed_once_runs_the_worst_first_as_its_owner_and_posts_the_outcome():
    rows = {
        "TestDatabase": [
            _stale("orders", 30),
            _stale("lines", 80),
            {
                "candidate": "fragmented_index",
                "schema_name": "public",
                "table_name": "x",
                "index_name": "ix",
                "fragmentation_pct": 90,
                "page_count": 5000,
            },
        ]
    }
    not_needed = ToolCallResponse(
        status=ToolCallStatus.DENIED,
        failure_code="SCHEDULE_NOT_PERMITTED",
        message="Numi won't run this maintenance on public.orders: "
        "a fresh check no longer lists it as needing maintenance.",
    )
    tools = _RunTools(
        rows, [ToolCallResponse(status=ToolCallStatus.EXECUTED, message="Completed."), not_needed]
    )
    publisher = _Publisher()
    runner = _runner(tools, publisher)

    [task] = await runner.tick()
    await task
    assert await runner.tick() == []  # already claimed: not run again

    writes = [r for r in tools.submitted if r.tool_id == "database.update_statistics"]
    assert [w.arguments["table"] for w in writes] == [
        "lines",
        "orders",
    ]  # worst first; no rebuild (not scheduled)
    assert all(w.schedule_id == SID and w.channel == "slack" and w.channel_account_id == "U2" for w in writes)
    reads = [r for r in tools.submitted if r.tool_id == "database.get_maintenance_candidates"]
    assert all(r.schedule_id is None for r in reads)
    assert tools.finished == [("run_1", "succeeded", "1 done and verified, 1 no longer needed")]
    [(channel, thread, text)] = publisher.posts
    assert (channel, thread) == ("C123", "1790000000.000100")
    assert "✅ update statistics on `TestDatabase.public.lines` — verified" in text


@pytest.mark.asyncio
async def test_a_rate_limited_write_waits_and_tries_again():
    limited = ToolCallResponse(status=ToolCallStatus.DENIED, failure_code="RATE_LIMITED", message="slow down")
    ok = ToolCallResponse(status=ToolCallStatus.EXECUTED, message="Completed.")
    tools = _RunTools({"TestDatabase": [_stale("lines", 80)]}, [limited, ok])
    runner = _runner(tools, _Publisher())
    [task] = await runner.tick()
    await task
    assert tools.finished[0][1:] == ("succeeded", "1 done and verified")


@pytest.mark.asyncio
async def test_every_user_database_means_no_system_or_excluded_ones():
    tools = _RunTools(
        {},
        [],
        servers=[
            {
                "id": "postgres-dev-02",
                "catalog": {"databases": ["TestDatabase", "postgres", "template1", "Archive"]},
                "monitor_exclude_databases": ["archive"],
            }
        ],
    )
    runner = _runner(tools, _Publisher())
    assert await runner._user_databases("postgres-dev-02") == ["TestDatabase", "postgres"]


@pytest.mark.asyncio
async def test_a_run_outside_slack_reports_to_the_incident_channel_and_says_when_nothing_was_needed():
    tools = _RunTools({"TestDatabase": []}, [])
    publisher = _Publisher()
    runner = _runner(tools, publisher)
    await runner.run(_view(status="ACTIVE", conversation_id="dev-conversation"), "run_9", None)
    assert tools.finished == [("run_9", "succeeded", "Nothing needed maintenance")]
    assert publisher.posts[0][0] == "C_INC" and "nothing needed it this time" in publisher.posts[0][2]


@pytest.mark.asyncio
async def test_schedule_that_refers_to_the_maintenance_just_discussed():
    earlier = [
        {"role": "dba", "text": "what maintenance does postgres-dev-02 need?"},
        {"role": "numi", "text": "Rebuild the fragmented indexes on TestDatabase."},
    ]
    message = "schedule that for Sunday at 2am"
    assert not looks_like_a_schedule_request(message)
    tools = _Tools(created=[_view()])
    llm = _LLM(dict(NIGHTLY))
    state = SimpleNamespace(conversation_id=CONVERSATION, pending_schedule_request=None, history=earlier)

    reply = await ScheduleChat(tools, SETTINGS).handle(state, message, "slack", "U2", llm)

    [(sent, context)] = llm.calls
    assert sent == message and "Rebuild the fragmented indexes on TestDatabase" in context
    assert reply is not None and tools.created_requests


@pytest.mark.asyncio
async def test_a_freeform_pause_never_guesses_which_schedule():
    # Recognized by the intent pass ("hold off on the nightly job"), but no
    # server or id named: Numi asks rather than pausing the only schedule.
    tools = _Tools(schedules=[_view(status="ACTIVE", status_words="active")])
    chat = ScheduleChat(tools, SETTINGS)
    reply = await chat.handle_intent(_state(), "pause", "hold off on the nightly job", "slack", "U2", _LLM())
    assert reply.status == "clarification" and "Which one?" in reply.text
    assert tools.decisions == []
