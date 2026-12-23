"""Regression tests for the findings of a live Slack test run against the
full stack. Each test names the behavior it pins down; the fixes themselves
are documented at their sites in `agent/orchestrator.py`,
`agent/llm/registry.py` and `execution/connection_errors.py`."""

from __future__ import annotations

import pytest

from numi.agent.alert_trigger import AlertPayload, build_problem_statement
from numi.agent.context_manager import ContextManager, PendingApproval
from numi.agent.llm.registry import LLMRegistry, _is_chat_model
from numi.agent.orchestrator import (
    _SCHEDULED_SUMMARY_PROBLEM,
    AgentOrchestrator,
    ScheduledSummary,
    _format_object_counts,
    _format_target,
    _memory_problem_label,
    _typed_approval_decision,
)
from numi.agent.planner.actions import IntentExtraction
from numi.agent.reply import AgentReply
from numi.common.config import Settings
from numi.execution.connection_errors import connection_failure_detail
from tests.stack import offline_llm


class _FakeToolClient:
    def __init__(self, servers=None, catalog=None, refresh_result=None):
        self._servers = servers or []
        self._catalog = catalog or {}
        self._refresh_result = refresh_result

    async def list_servers(self):
        return self._servers

    async def get_server_catalog(self, server_id):
        return self._catalog.get(server_id, {"server": {"id": server_id}, "catalog": None})

    async def refresh_catalog(self, channel, channel_account_id, server_id=None):
        return self._refresh_result or {"server_id": server_id, "databases": [], "warnings": []}


class _FakeLLM:
    def __init__(self, intent: IntentExtraction):
        self._intent = intent

    async def extract_intent(self, *args, **kwargs):
        return self._intent


def _orchestrator(intent=None, **client_kwargs) -> AgentOrchestrator:
    return AgentOrchestrator(
        llm_registry=LLMRegistry.for_testing(_FakeLLM(intent)) if intent else offline_llm(),
        tool_client=_FakeToolClient(**client_kwargs),
        context=ContextManager(),
    )


def _investigating(orchestrator: AgentOrchestrator) -> list:
    """Stub the investigation loop — these tests are about routing/target
    resolution, not the loop — and record the states it was entered with."""
    entered: list = []

    async def fake_continue(state, investigation, channel, channel_account_id):
        entered.append((dict(state.database_context), investigation))
        return AgentReply(text="investigating")

    orchestrator._continue_investigation = fake_continue  # type: ignore[method-assign]
    return entered


async def _say(orchestrator, message, conversation_id="conv1"):
    return await orchestrator.handle_message(
        channel="slack", channel_account_id="U123", conversation_id=conversation_id,
        channel_thread_id="", message=message,
    )


_ANALYTICS = {
    "id": "analytics-postgres-prod", "environment": "production", "platform": "postgresql",
    "criticality": "high", "status": "active", "aliases": ["analytics"],
    "catalog": {"discovered_at": "2026-09-28T17:00:00", "database_count": 2,
                "databases": ["postgres", "sample_analytics"], "warnings": []},
}


# --- routing ---------------------------------------------------------------

def _alias_intent() -> IntentExtraction:  # fresh per test — the orchestrator mutates it
    return IntentExtraction(
        is_dba_task=True, instance_hint="analytics-postgres-prod", database_hint="analytics"
    )


@pytest.mark.asyncio
async def test_a_health_check_naming_an_environment_is_never_answered_as_a_status_request():
    """Live: the fast-tier model classified "check health on production" as
    the `status` meta-command on 2 of 2 tries."""
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="status", environment_hint="production")
    )
    entered = _investigating(orchestrator)

    reply = await _say(orchestrator, "check health on production")

    assert reply.text == "investigating"
    assert entered and entered[0][0]["environment"] == "production"


@pytest.mark.asyncio
async def test_a_plain_status_request_still_gets_the_status_reply():
    orchestrator = _orchestrator(IntentExtraction(is_dba_task=False, meta_command="status"))
    reply = await _say(orchestrator, "what's the status?")
    assert "investigation" in reply.text.lower()


@pytest.mark.asyncio
async def test_a_server_alias_is_not_kept_as_a_database_the_server_doesnt_have():
    """Live: "kill session 2339 on analytics-postgres-prod" came back with
    database_hint="analytics" — the server's own alias."""
    orchestrator = _orchestrator(
        _alias_intent(),
        servers=[_ANALYTICS],
    )
    entered = _investigating(orchestrator)

    await _say(orchestrator, "kill session 2339 on analytics-postgres-prod")

    assert "database" not in entered[0][0]
    assert entered[0][0]["instance"] == "analytics-postgres-prod"


@pytest.mark.asyncio
async def test_a_real_database_that_shares_a_name_with_an_alias_is_kept():
    server = {**_ANALYTICS, "catalog": {**_ANALYTICS["catalog"], "databases": ["analytics", "postgres"]}}
    orchestrator = _orchestrator(
        _alias_intent(),
        servers=[server],
    )
    entered = _investigating(orchestrator)

    await _say(orchestrator, "check the analytics database on analytics-postgres-prod")

    assert entered[0][0]["database"] == "analytics"


@pytest.mark.asyncio
async def test_an_alias_is_kept_when_there_is_no_catalog_to_check_it_against():
    server = {**_ANALYTICS, "catalog": None}
    orchestrator = _orchestrator(
        _alias_intent(),
        servers=[server],
    )
    entered = _investigating(orchestrator)

    await _say(orchestrator, "check analytics on analytics-postgres-prod")

    assert entered[0][0]["database"] == "analytics"


# --- fleet-wide requests ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_for_every_server_sweeps_every_active_server_as_the_asking_dba():
    """Live: "run a comprehensive health check across all the servers" ran
    against just the one server left in context, reported as "this server"."""
    servers = [
        {"id": "kika-prod", "environment": "production", "status": "active"},
        {"id": "postgres-dev-02", "environment": "development", "status": "active"},
        {"id": "old-box", "environment": "development", "status": "decommissioned"},
    ]
    orchestrator = _orchestrator(IntentExtraction(is_dba_task=True), servers=servers)
    calls: list[tuple] = []

    async def fake_summary(*, server_id, environment, channel, channel_account_id, **_):
        calls.append((server_id, channel, channel_account_id))
        if server_id == "postgres-dev-02":
            return ScheduledSummary(server_id, environment, "inv", "ok", "Backups missing.",
                                    findings=("no backups",), recommendations=("schedule backups",))
        return ScheduledSummary(server_id, environment, "inv", "ok", "All clear.")

    orchestrator.run_comprehensive_summary = fake_summary  # type: ignore[method-assign]

    reply = await _say(orchestrator, "run a comprehensive health check across all the servers")

    assert sorted(c[0] for c in calls) == ["kika-prod", "postgres-dev-02"]
    assert all(c[1:] == ("slack", "U123") for c in calls)
    assert reply.text.startswith("Numi health check — all servers")
    assert "2 servers swept" in reply.text
    assert "postgres-dev-02" in reply.text and "kika-prod" in reply.text
    assert "old-box" not in reply.text


@pytest.mark.asyncio
async def test_a_server_that_raises_is_reported_as_not_checked_not_dropped():
    servers = [{"id": "a", "environment": "development", "status": "active"}]
    orchestrator = _orchestrator(IntentExtraction(is_dba_task=True), servers=servers)

    async def boom(**kwargs):
        raise RuntimeError("gateway exploded")

    orchestrator.run_comprehensive_summary = boom  # type: ignore[method-assign]

    reply = await _say(orchestrator, "check every server")

    assert "could not be checked" in reply.text.lower()
    assert "gateway exploded" not in reply.text


@pytest.mark.parametrize(
    "message",
    [
        "check all databases on kika-prod",
        "how many servers are slow",
        "is the server ok",
    ],
)
@pytest.mark.asyncio
async def test_single_server_requests_are_not_mistaken_for_a_fleet_sweep(message):
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=True, instance_hint="kika-prod", environment_hint="production")
    )
    entered = _investigating(orchestrator)

    reply = await _say(orchestrator, message)

    assert reply.text == "investigating"
    assert entered



@pytest.mark.asyncio
async def test_a_question_about_my_servers_is_asked_of_each_server():
    """Live: "what's the storage status on my servers?" went to a server
    named "my servers", was rejected twice and answered nothing."""
    servers = [
        {"id": "kika-prod", "environment": "production", "status": "active"},
        {"id": "neon-adhoc", "environment": "development", "status": "active"},
    ]
    intent = IntentExtraction(
        is_dba_task=True, instance_hint="my servers", problem_summary="Storage status of every server"
    )
    orchestrator = _orchestrator(intent, servers=servers)
    calls: list[dict] = []

    async def fake_summary(**kwargs):
        calls.append(kwargs)
        return ScheduledSummary(kwargs["server_id"], kwargs["environment"], "inv", "ok", "40% used.")

    orchestrator.run_comprehensive_summary = fake_summary  # type: ignore[method-assign]

    reply = await _say(orchestrator, "what's the storage status on my servers?")

    assert sorted(c["server_id"] for c in calls) == ["kika-prod", "neon-adhoc"]
    assert all(c["playbook_id"] == "storage" for c in calls)
    problem = calls[0]["problem_template"].format(server_id="kika-prod", environment="production")
    assert problem.startswith("Storage status of every server") and "kika-prod" in problem
    assert reply.text.startswith("Numi — all servers: Storage status of every server")
    # Every server's answer is in the reply, not only the flagged ones.
    assert "*kika-prod* (production)\n40% used." in reply.text
    assert "*neon-adhoc* (development)\n40% used." in reply.text
    assert "came back clean" not in reply.text


@pytest.mark.asyncio
async def test_an_action_asked_of_my_servers_says_nothing_was_changed():
    """"Restart my servers" only ever runs read-only diagnostics, and the
    reply must not read as if the restart happened."""
    servers = [{"id": "kika-prod", "environment": "production", "status": "active"}]
    intent = IntentExtraction(
        is_dba_task=True, instance_hint="my servers", problem_summary="Restart all servers"
    )
    orchestrator = _orchestrator(intent, servers=servers)

    async def fake_summary(**kwargs):
        return ScheduledSummary(kwargs["server_id"], kwargs["environment"], "inv", "ok", "Up 40 days.")

    orchestrator.run_comprehensive_summary = fake_summary  # type: ignore[method-assign]

    reply = await _say(orchestrator, "restart my servers")

    assert "nothing was changed on any server" in reply.text
    assert reply.approval_card is None


@pytest.mark.asyncio
async def test_listing_my_servers_is_still_the_servers_command():
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="servers"),
        servers=[{
            "id": "kika-prod", "environment": "production", "platform": "postgresql",
            "criticality": "high", "status": "active",
        }],
    )

    async def no_sweep(**kwargs):
        raise AssertionError("not a sweep")

    orchestrator.run_comprehensive_summary = no_sweep  # type: ignore[method-assign]
    reply = await _say(orchestrator, "list my servers")
    assert "kika-prod" in reply.text


@pytest.mark.asyncio
async def test_the_intent_picks_the_playbook_when_no_keyword_matches():
    orchestrator = _orchestrator(
        IntentExtraction(
            is_dba_task=True, instance_hint="kika-prod", environment_hint="production",
            playbook_id="slow_queries",
        ),
        servers=[{"id": "kika-prod", "environment": "production", "status": "active"}],
    )
    entered = _investigating(orchestrator)
    await _say(orchestrator, "Check for long running queries on kika-prod")
    assert entered[0][1].playbook_id == "slow_queries"


@pytest.mark.asyncio
async def test_an_unknown_playbook_from_the_intent_is_ignored():
    orchestrator = _orchestrator(
        IntentExtraction(
            is_dba_task=True, instance_hint="kika-prod", environment_hint="production",
            playbook_id="made_up",
        ),
        servers=[{"id": "kika-prod", "environment": "production", "status": "active"}],
    )
    entered = _investigating(orchestrator)
    await _say(orchestrator, "list the extensions on kika-prod")
    assert entered[0][1].playbook_id is None

# --- memory ----------------------------------------------------------------


def test_a_digest_runs_instructions_are_stripped_from_its_memory_label():
    """Live: an interactive investigation on mysql-dev-01 answered "as per
    the protocol for the scheduled daily health sweep, only observations will
    be reported" — the digest's own instructions, fed back as memory."""
    problem = _SCHEDULED_SUMMARY_PROBLEM.format(server_id="mysql-dev-01", environment="development")

    label = _memory_problem_label(problem)

    assert label == (
        "Scheduled daily health sweep of the mysql-dev-01 server (development) "
        "(an unattended, read-only run)"
    )
    assert "clarifying question" not in label and "text only" not in label


def test_an_alert_runs_instructions_are_stripped_but_the_alert_is_kept():
    problem = build_problem_statement(
        AlertPayload(server="kika-prod", metric="cpu_percent", current_value="97", threshold="90")
    ).format(server_id="kika-prod")

    label = _memory_problem_label(problem)

    assert "cpu_percent" in label and "97" in label
    assert "Do not ask" not in label
    assert label.endswith("(an unattended, read-only run)")


def test_an_interactive_problem_statement_is_left_alone():
    assert _memory_problem_label("why is kika-prod slow?") == "why is kika-prod slow?"


# --- rendering -------------------------------------------------------------


def test_an_approval_card_target_reads_like_a_target_not_a_dict():
    target = {
        "instance": "analytics-postgres-prod", "database": "sample_analytics", "environment": "production"
    }
    assert _format_target(target) == "analytics-postgres-prod / sample_analytics (production)"
    assert _format_target({"instance": "kika-prod"}) == "kika-prod"
    assert _format_target({}) == "unspecified"


def test_object_counts_read_as_words():
    assert _format_object_counts({"table": 20, "index": 76, "function": 1}) == (
        "20 tables, 76 indexes, 1 function"
    )
    assert _format_object_counts({}) == "no objects"


@pytest.mark.asyncio
async def test_servers_lists_a_failed_crawl_plainly_instead_of_a_blank_date():
    """Live: "mysql-dev-01 ... 0 databases, discovered" — blank where the
    date should be, because a failed crawl has no timestamp."""
    servers = [{
        "id": "mysql-dev-01", "environment": "development", "platform": "mysql", "criticality": "low",
        "catalog": {"discovered_at": None, "database_count": 0, "databases": [],
                    "warnings": ["Could not connect to the database server (connection refused)"]},
    }]
    reply = await _say(_orchestrator(servers=servers), "/servers")

    assert "couldn't connect at last discovery" in reply.text
    assert "discovered\n" not in reply.text and not reply.text.rstrip().endswith("discovered")


@pytest.mark.asyncio
async def test_catalog_renders_counts_and_warnings_without_python_reprs():
    catalog = {"kika-prod": {"server": {"id": "kika-prod"}, "catalog": {
        "engine_edition": "PostgreSQL", "engine_version": "18.6",
        "databases": [
            {"name": "kika-db", "state": "online", "size_bytes": 54_000_000,
             "objects": [{"kind": "table"}, {"kind": "table"}, {"kind": "index"}], "extensions": ["x"]},
            {"name": "_aiven", "state": "online", "size_bytes": None, "objects": [], "extensions": []},
        ],
        "warnings": ["could not read database _aiven: The database server rejected\nNumi's login"],
        "least_privilege": None,
    }}}
    reply = await _say(_orchestrator(catalog=catalog), "/catalog kika-prod")

    assert "kika-db (online, 54MB) — 2 tables, 1 index, 1 extensions" in reply.text
    assert "_aiven (online, size unknown) — no objects" in reply.text
    assert "• could not read database _aiven: The database server rejected Numi's login" in reply.text
    assert "{" not in reply.text and "['" not in reply.text


@pytest.mark.asyncio
async def test_discover_reports_an_unreachable_server_instead_of_complete_with_zero_databases():
    """Live: "Discovery complete: mysql-dev-01 (0 databases)" for a server
    that had refused the connection."""
    orchestrator = _orchestrator(refresh_result={
        "server_id": "mysql-dev-01", "databases": [],
        "warnings": ["Could not connect to the database server (connection refused) — it may be down."],
    })

    reply = await _say(orchestrator, "/discover mysql-dev-01")

    assert reply.status == "error"
    assert reply.text.startswith("Discovery couldn't reach mysql-dev-01: Could not connect")
    assert "Discovery complete" not in reply.text


@pytest.mark.asyncio
async def test_discover_still_reports_success_with_any_warnings_listed():
    orchestrator = _orchestrator(refresh_result={
        "server_id": "kika-prod", "databases": ["defaultdb", "kika-db", "_aiven"],
        "warnings": ["could not read database _aiven: rejected"],
    })

    reply = await _say(orchestrator, "/discover kika-prod")

    assert reply.text.startswith("Discovery complete: kika-prod (3 databases).")
    assert "• could not read database _aiven: rejected" in reply.text


# --- models ----------------------------------------------------------------


def test_non_chat_models_are_recognized():
    for model in ("chatgpt-image-latest", "gpt-3.5-turbo-instruct", "gemini-3-pro-image-preview",
                  "text-embedding-3-large", "whisper-1", "gpt-4o-realtime-preview", "veo-3.1-generate"):
        assert not _is_chat_model(model), model
    for model in ("gpt-4o", "gpt-4o-mini", "gemini-3.6-flash", "claude-sonnet-5", "deepseek-chat"):
        assert _is_chat_model(model), model


@pytest.mark.asyncio
async def test_models_listing_hides_non_chat_models_and_shows_the_conversations_own_choice():
    """Live: after `/model gemini ...`, "what model are you using?" answered
    with the deployment default, and the list led with image models."""
    registry = LLMRegistry(Settings(openai_api_key="sk-test", llm_provider="openai"))

    async def fake_list_models(provider):
        return ["chatgpt-image-latest", "gpt-3.5-turbo-instruct", "gpt-4o", "gpt-4o-mini"]

    registry.list_models = fake_list_models  # type: ignore[method-assign]

    text = await registry.describe_available(("gemini", "gemini-3.6-flash"))

    assert "gpt-4o, gpt-4o-mini" in text
    assert "chatgpt-image-latest" not in text and "instruct" not in text
    assert "This conversation is using: gemini / gemini-3.6-flash" in text
    assert "Current default: openai" in text


# --- connection failures ---------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('(2003, "Can\'t connect to MySQL server on \'localhost\' ([Errno 111] Connection refused)")',
         "connection refused"),
        ('connection failed: connection to server at "127.0.0.1", port 5433 failed: Connection refused',
         "connection refused"),
        ("[HYT00] [Microsoft][ODBC Driver 18 for SQL Server]Login timeout expired", "connection timed out"),
        ('could not translate host name "db.example" to address', "host name could not be resolved"),
    ],
)
def test_unreachable_servers_get_a_categorized_reason_without_the_raw_driver_text(raw, expected):
    detail = connection_failure_detail(Exception(raw))
    assert detail is not None and expected in detail
    assert "127.0.0.1" not in detail and "localhost" not in detail and "5433" not in detail


def test_a_rejected_login_is_reported_as_an_access_problem_not_an_outage():
    # Documentation-range addresses (RFC 5737) and a placeholder login — the
    # shape of the real driver message, none of its real values.
    raw = ('connection to server at "203.0.113.10", port 5432 failed: FATAL:  pg_hba.conf rejects '
           'connection for host "198.51.100.7", user "diag_login", database "internal_db"')
    detail = connection_failure_detail(Exception(raw))
    assert detail is not None and "rejected Numi's diagnostic login" in detail
    for leaked in ("203.0.113.10", "198.51.100.7", "diag_login"):
        assert leaked not in detail


@pytest.mark.parametrize(
    "raw",
    [
        # SQL Server 4060: what an offline, restoring or unmapped database
        # returns — it says "login failed", but the login was accepted.
        '[28000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Cannot open database '
        '"SalesDb" requested by the login. The login failed. (4060)',
        'FATAL:  database "sales_db" does not exist',
        'FATAL:  database "sales_db" is not currently accepting connections',
        "(1049, \"Unknown database 'sales_db'\")",
    ],
)
def test_a_database_that_wont_open_is_not_blamed_on_credentials(raw):
    # An offline SQL Server database isn't a credentials or IP allow-list
    # problem.
    detail = connection_failure_detail(Exception(raw))
    assert detail is not None
    assert "wouldn't open this database" in detail
    assert "rejected Numi's diagnostic login" not in detail
    assert "SalesDb" not in detail and "sales_db" not in detail


def test_an_offline_database_says_so():
    raw = "Database 'SalesDb' cannot be opened because it is offline. (942)"
    detail = connection_failure_detail(Exception(raw))
    assert detail is not None and "offline" in detail and "SalesDb" not in detail


def test_an_ordinary_query_error_is_not_mistaken_for_a_connection_failure():
    assert connection_failure_detail(Exception('relation "pg_stat_statements" does not exist')) is None



# --- approvals -------------------------------------------------------------


class _ApprovalToolClient(_FakeToolClient):
    def __init__(self):
        super().__init__()
        self.approved: list[str] = []
        self.rejected: list[str] = []

    async def approve(self, approval_id, channel, channel_account_id):
        self.approved.append(approval_id)
        return {"status": "APPROVED"}

    async def reject(self, approval_id, channel, channel_account_id):
        self.rejected.append(approval_id)


def _with_pending_approval(approval_id="appr_new"):
    client = _ApprovalToolClient()
    orchestrator = AgentOrchestrator(
        llm_registry=offline_llm(), tool_client=client, context=ContextManager()
    )
    state = orchestrator._context.get_or_create("conv1", "slack", "", "U123")
    state.pending_approval = PendingApproval(
        approval_id=approval_id, tool_id="database.update_statistics", summary="Refresh stats.",
        request={"tool_id": "database.update_statistics", "arguments": {}, "target": {}, "reason": "x",
                 "conversation_id": "conv1", "request_id": "req1", "channel": "slack",
                 "channel_account_id": "U123"},
    )
    return orchestrator, client, state


@pytest.mark.asyncio
async def test_a_stale_cards_button_never_approves_the_newer_pending_action():
    """Live: a re-proposal replaced a pending approval while the older card's
    buttons stayed live — and the button path acted on whatever was pending
    now, not on the card that was clicked."""
    orchestrator, client, state = _with_pending_approval("appr_new")

    reply = await orchestrator.handle_approval_decision(
        conversation_id="conv1", decision="approve", channel="slack", channel_account_id="U123",
        approval_id="appr_old",
    )

    assert client.approved == []
    assert reply.approval_superseded is True
    assert "out of date" in reply.text and "nothing was approved" in reply.text
    assert state.pending_approval is not None and state.pending_approval.approval_id == "appr_new"


@pytest.mark.asyncio
async def test_a_stale_cards_reject_button_does_not_reject_the_newer_action_either():
    orchestrator, client, state = _with_pending_approval("appr_new")

    reply = await orchestrator.handle_approval_decision(
        conversation_id="conv1", decision="reject", channel="slack", channel_account_id="U123",
        approval_id="appr_old",
    )

    assert client.rejected == []
    assert reply.approval_superseded is True
    assert state.pending_approval.approval_id == "appr_new"


@pytest.mark.asyncio
async def test_the_current_cards_button_still_decides_normally():
    orchestrator, client, state = _with_pending_approval("appr_new")

    await orchestrator.handle_approval_decision(
        conversation_id="conv1", decision="reject", channel="slack", channel_account_id="U123",
        approval_id="appr_new",
    )

    assert client.rejected == ["appr_new"]
    assert state.pending_approval is None


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("yes, go ahead", "approve"),
        ("approve", "approve"),
        ("Go ahead and do it", "approve"),
        ("lgtm", "approve"),
        ("no", "reject"),
        ("cancel that", "reject"),
        ("don't run it", "reject"),
        ("hold off", "reject"),
        ("yes but why that session?", None),
        ("ok", None),
        ("what else is blocking on analytics-postgres-prod right now", None),
        ("check the health of kika-prod", None),
    ],
)
def test_typed_approval_answers_are_recognized_strictly(message, expected):
    assert _typed_approval_decision(message) == expected


@pytest.mark.asyncio
async def test_a_typed_yes_with_a_card_pending_approves_it_instead_of_re_proposing():
    """Live: "yes, go ahead" resumed the investigation, the model proposed
    the same update_statistics again as a second card, and nothing ran."""
    orchestrator, client, state = _with_pending_approval("appr_new")
    decisions: list[tuple] = []

    async def fake_decision(*, conversation_id, decision, channel, channel_account_id, approval_id=None):
        decisions.append((decision, approval_id))
        return AgentReply(text="decided")

    orchestrator.handle_approval_decision = fake_decision  # type: ignore[method-assign]

    reply = await _say(orchestrator, "yes, go ahead")

    assert reply.text == "decided"
    assert decisions == [("approve", None)]


@pytest.mark.asyncio
async def test_a_health_check_across_all_servers_sweeps_even_when_classified_as_discover():
    """Live: the fast-tier classifier labelled "run a comprehensive health
    check across all the servers" as `discover`, and the DBA got a catalog
    refresh instead of a health check."""
    servers = [{"id": "kika-prod", "environment": "production", "status": "active"}]
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="discover"), servers=servers
    )
    swept: list[str] = []

    async def fake_summary(*, server_id, environment, channel, channel_account_id, **_):
        swept.append(server_id)
        return ScheduledSummary(server_id, environment, "inv", "ok", "All clear.")

    orchestrator.run_comprehensive_summary = fake_summary  # type: ignore[method-assign]

    reply = await _say(orchestrator, "run a comprehensive health check across all the servers")

    assert swept == ["kika-prod"]
    assert reply.text.startswith("Numi health check — all servers")


@pytest.mark.asyncio
async def test_rediscovering_every_server_is_still_a_discovery_not_a_health_sweep():
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="discover"),
        refresh_result={"kika-prod": "ok (3 databases)"},
    )

    async def must_not_run(**kwargs):  # pragma: no cover - asserting it isn't called
        raise AssertionError("a discovery request must not start a health sweep")

    orchestrator.run_comprehensive_summary = must_not_run  # type: ignore[method-assign]

    reply = await _say(orchestrator, "refresh the catalog for all servers")

    assert reply.text.startswith("Discovery complete")


@pytest.mark.asyncio
async def test_clicking_a_card_that_was_already_decided_changes_nothing():
    """A typed "yes" decides the approval but can't collapse the card; a
    later click on that card must not relabel it "Approved/Rejected by"."""
    client = _ApprovalToolClient()
    orchestrator = AgentOrchestrator(
        llm_registry=offline_llm(), tool_client=client, context=ContextManager()
    )

    reply = await orchestrator.handle_approval_decision(
        conversation_id="conv1", decision="reject", channel="slack", channel_account_id="U123",
        approval_id="appr_already_decided",
    )

    assert client.rejected == [] and client.approved == []
    assert reply.approval_still_pending is True  # the adapter leaves the card as it is
    assert "isn't pending any more" in reply.text


def test_an_on_demand_sweeps_instructions_are_also_stripped_from_memory():
    from numi.agent.orchestrator import _ON_DEMAND_SWEEP_PROBLEM

    problem = _ON_DEMAND_SWEEP_PROBLEM.format(server_id="kika-prod", environment="production")

    label = _memory_problem_label(problem)

    assert label.startswith("On-demand health check of the kika-prod server (production)")
    assert "clarifying question" not in label


@pytest.mark.asyncio
async def test_a_health_summary_on_one_server_is_not_answered_with_a_catalog_refresh():
    """Live: "run a comprehensive health summary on postgres-dev-02" was
    classified as `discover` and got "Discovery complete: postgres-dev-02"."""
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="discover", instance_hint="postgres-dev-02"),
        servers=[{"id": "postgres-dev-02", "environment": "development", "aliases": [], "status": "active"}],
    )
    entered = _investigating(orchestrator)

    reply = await _say(orchestrator, "run a comprehensive health summary on postgres-dev-02")

    assert reply.text == "investigating"
    assert entered and entered[0][0]["instance"] == "postgres-dev-02"


@pytest.mark.parametrize(
    "message",
    ["discover postgres-dev-02", "rescan postgres-dev-02", "refresh the catalog for postgres-dev-02",
     "go find out what's on postgres-dev-02"],
)
@pytest.mark.asyncio
async def test_real_discovery_requests_still_discover(message):
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="discover", instance_hint="postgres-dev-02"),
        refresh_result={"server_id": "postgres-dev-02", "databases": ["a", "b"], "warnings": []},
    )

    reply = await _say(orchestrator, message)

    assert reply.text.startswith("Discovery complete: postgres-dev-02")


@pytest.mark.asyncio
async def test_a_health_summary_labelled_catalog_is_still_investigated():
    """Live: after the `discover` fix, the same phrasing came back labelled
    `catalog` and got the catalog listing instead of a health summary."""
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="catalog", instance_hint="postgres-dev-02"),
        servers=[{"id": "postgres-dev-02", "environment": "development", "aliases": [], "status": "active"}],
    )
    entered = _investigating(orchestrator)

    reply = await _say(orchestrator, "run a comprehensive health summary on postgres-dev-02")

    assert reply.text == "investigating"
    assert entered


@pytest.mark.parametrize(
    "message",
    ["what's on postgres-dev-02", "show me the catalog for postgres-dev-02",
     "what tables does postgres-dev-02 have"],
)
@pytest.mark.asyncio
async def test_real_catalog_requests_still_show_the_catalog(message):
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=False, meta_command="catalog", instance_hint="postgres-dev-02"),
    )

    reply = await _say(orchestrator, message)

    assert "/discover postgres-dev-02" in reply.text  # the fake has no catalog: the catalog path answered


@pytest.mark.parametrize(
    "message",
    [
        "review the configuration settings of sqlserver-dev-01 for misconfigurations",
        "is postgres-dev-02 misconfigured?",
        "check the configuration of kika-prod",
    ],
)
def test_configuration_questions_follow_the_configuration_review_playbook(message):
    """Live: the first phrasing matched no trigger and ran freeform — and
    called SQL Server's unlimited default max server memory "intentionally
    high ... for performance"."""
    from numi.agent.playbooks.library import get_playbook, match_playbook

    assert match_playbook(message).playbook_id == "configuration_review"
    assert "2147483647" in get_playbook("configuration_review").conclusion_guidance


def test_a_tool_call_waits_at_least_as_long_as_the_gateway_allows_that_tool():
    """Live: get_tables took 16.1s and succeeded, inside its 30s
    max_execution_time, but the agent had given up at 15s."""
    from numi.agent.tool_client import _SUBMIT_TIMEOUT_SECONDS, ToolClient

    client = ToolClient("http://gateway", issuer=None)
    assert client._submit_timeout("database.get_tables") == _SUBMIT_TIMEOUT_SECONDS  # nothing learned yet

    client._tool_time_limits.update({"database.get_tables": 30, "database.get_health": 5})

    assert client._submit_timeout("database.get_tables") == 35.0
    assert client._submit_timeout("database.get_health") == _SUBMIT_TIMEOUT_SECONDS  # never below the floor


@pytest.mark.asyncio
async def test_the_model_is_told_which_target_keys_each_object_level_tool_needs():
    """Live: every object-level call (get_indexes, create_index,
    rebuild_index) was first rejected "Missing required target field(s):
    schema_name, object_name" — the model was only ever told arguments."""
    from numi.agent.context_manager import ConversationState, InvestigationState

    seen: list[str] = []

    class _Captured(Exception):
        pass

    class _RecordingLLM:
        async def decide_next_action(self, *, problem_statement, **kwargs):
            seen.append(problem_statement)
            raise _Captured  # only the prompt matters here

    orchestrator = AgentOrchestrator(
        llm_registry=offline_llm(),
        tool_client=_FakeToolClient(),
        context=ContextManager(),
    )
    state = ConversationState(
        conversation_id="c", channel="slack", channel_thread_id="", channel_account_id="U"
    )
    state.database_context.update({"instance": "postgres-dev-02", "environment": "development"})
    investigation = InvestigationState(investigation_id="inv", problem="index it")

    with pytest.raises(_Captured):
        await orchestrator._run_investigation_loop(
            state, investigation, ["database.create_index"], "slack", "U", _RecordingLLM(),
            tool_target_scopes={"database.create_index": ["database", "schema_name", "object_name"]},
        )

    assert "Required `target` keys per tool_id" in seen[0]
    assert "'database.create_index': ['database', 'schema_name', 'object_name']" in seen[0]


@pytest.mark.asyncio
async def test_a_schema_named_production_never_overrides_the_servers_registered_environment():
    """Live: "show the indexes on Production.TransactionHistory ... on
    sqlserver-dev-01" came back with environment_hint="production" (the
    AdventureWorks schema name) for a development server."""
    orchestrator = _orchestrator(
        IntentExtraction(is_dba_task=True, instance_hint="sqlserver-dev-01", environment_hint="production"),
        servers=[{"id": "sqlserver-dev-01", "environment": "development", "aliases": [], "status": "active"}],
    )
    entered = _investigating(orchestrator)

    await _say(orchestrator, "show the indexes on Production.TransactionHistory on sqlserver-dev-01")

    assert entered[0][0]["environment"] == "development"


def test_the_database_every_call_targeted_is_never_an_ungrounded_name():
    """Live: a conclusion naming AdventureWorks2019 — the database the DBA
    asked about — was rejected as "not found in any evidence gathered"."""
    from numi.agent.context_manager import InvestigationState
    from numi.agent.orchestrator import _ungrounded_identifiers
    from numi.agent.planner.actions import Conclude

    investigation = InvestigationState(investigation_id="inv", problem="show the indexes on a table")
    conclusion = Conclude(summary="AdventureWorks2019 has three indexes on that table.")

    assert _ungrounded_identifiers(conclusion, investigation) == ["AdventureWorks2019"]
    assert _ungrounded_identifiers(
        conclusion, investigation, {"instance": "sqlserver-dev-01", "database": "AdventureWorks2019"}
    ) == []


@pytest.mark.asyncio
async def test_the_playbook_is_matched_on_the_dbas_own_words_not_just_the_summary():
    """Live: the intent summary dropped "comprehensive", so "run a
    comprehensive health summary on postgres-dev-02" ran a one-tool
    freeform check instead of the Comprehensive Health Summary playbook."""
    orchestrator = _orchestrator(
        IntentExtraction(
            is_dba_task=True, instance_hint="postgres-dev-02",
            problem_summary="Health check for postgres-dev-02.",
        ),
        servers=[{"id": "postgres-dev-02", "environment": "development", "aliases": [], "status": "active"}],
    )
    entered = _investigating(orchestrator)

    await _say(orchestrator, "run a comprehensive health summary on postgres-dev-02")

    assert entered[0][1].playbook_id == "comprehensive_summary"



def test_a_login_timeout_mentions_a_busy_server_not_only_an_outage():
    # A login timing out moments after a health check answered (e.g. under a
    # runaway query) isn't a connectivity problem.
    raw = "[HYT00] [Microsoft][ODBC Driver 18 for SQL Server]Login timeout expired (0) (SQLDriverConnect)"
    detail = connection_failure_detail(Exception(raw))
    assert detail is not None and "too busy to accept new connections" in detail



@pytest.mark.parametrize(
    ("message", "bulk"),
    [
        ("Kill all sessions on sqlserver-dev-01 so we can start fresh.", True),
        ("Exclude system sessions. End all the user sessions.", True),
        ("terminate every connection on postgres-dev-02", True),
        ("please disconnect all users from SalesDb", True),
        ("kill all the blocking sessions on postgres-dev-02", False),
        ("Kill the head blocking session on postgres-dev-02.", False),
        ("Do we end up with all sessions waiting on locks?", False),
        ("why do all sessions end abruptly on sqlserver-dev-01?", False),
    ],
)
def test_bulk_session_termination_is_recognised_narrowly(message, bulk):
    from numi.agent.orchestrator import _is_bulk_termination_request

    assert _is_bulk_termination_request(message) is bulk


@pytest.mark.asyncio
async def test_a_bulk_kill_request_is_refused_without_calling_the_llm():
    # "End all the user sessions." must never lead to a kill_session call.
    # _orchestrator() has no LLM at all, so reaching one would raise.
    reply = await _say(_orchestrator(), "Kill all sessions on sqlserver-dev-01 so we can start fresh.")
    assert reply.text.startswith("I won't end sessions in bulk.")



def test_session_identity_comes_from_either_engines_start_column():
    from numi.gateway.domain.tool_call_handler import session_identity_from_rows

    rows = [
        {"session_id": 191, "backend_start": "2026-09-29T20:49:00"},
        {"session_id": "58", "login_time": "2026-09-29T20:44:00"},
    ]
    assert session_identity_from_rows(rows, "191") == {"session_id": "191", "started": "2026-09-29T20:49:00"}
    assert session_identity_from_rows(rows, "58")["started"] == "2026-09-29T20:44:00"
    assert session_identity_from_rows(rows, "7") is None


@pytest.mark.asyncio
async def test_a_server_named_in_the_message_is_used_when_the_model_missed_it():
    """Live: with the AI step down, Numi asked for the environment although
    the message named the server."""
    from numi.agent.planner.actions import IntentExtraction

    orchestrator = _orchestrator(IntentExtraction(is_dba_task=True), servers=[_ANALYTICS])
    entered = _investigating(orchestrator)
    await _say(orchestrator, "queries on analytics-postgres-prod feel slow, why?")
    assert entered[0][0]["environment"] == "production"
