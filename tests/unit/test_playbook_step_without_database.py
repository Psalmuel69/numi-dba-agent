"""A database-scoped playbook step with no database named, on a server with
several (see agent.playbooks.database_scope), e.g. the Slow Query playbook's
get_top_queries for "What are the slowest queries on postgres-dev-02?",
runs on the server's databases instead of being refused and skipped.
Everything else stays as it was: a named database, a freeform call, and the
clarifying question when nothing has run yet."""

from __future__ import annotations

import pytest

from numi.agent.context_manager import ConversationState, InvestigationState
from numi.agent.llm.registry import LLMRegistry
from numi.agent.orchestrator import AgentOrchestrator, _informative_evidence
from numi.agent.planner.actions import Conclude, CritiqueVerdict, ProposeToolCall
from numi.common.models.tool import OperationType, ToolCallResponse, ToolCallStatus

_TOP = "database.get_top_queries"
_READ_TOOLS = [
    "database.get_health", "database.get_running_queries", "database.get_top_queries",
    "database.get_wait_statistics", "database.get_blocking_sessions",
]


def _db(name, size=0, state="online", extensions=()):
    return {
        "name": name,
        "state": state,
        "size_bytes": size,
        "extensions": [{"name": e, "installed_version": "1.10"} for e in extensions],
    }


_SQLSERVER_CATALOG = {
    "server": {"id": "sqlserver-dev-01", "platform": "sqlserver"},
    "catalog": {
        "databases": [
            _db("master", 10**9), _db("msdb", 10**9), _db("app_offline", 10**9, state="offline"),
            _db("app_a", 600), _db("app_b", 500), _db("app_c", 400),
            _db("app_d", 300), _db("app_e", 200), _db("app_f", 100),
        ]
    },
}

_POSTGRES_CATALOG = {
    "server": {"id": "postgres-dev-02", "platform": "postgresql"},
    "catalog": {
        "databases": [
            _db("app_big", 9_000), _db("app_mid", 400),
            _db("ops", 7, extensions=("pg_stat_statements",)),
        ]
    },
}


class _Gateway:
    """Refuses a database-scoped tool with no database the way the real
    TargetValidator does, and executes everything else."""

    def __init__(self, server_id, catalog, *, fail=None, raise_for=None, catalog_error=None):
        self._server_id = server_id
        self._catalog = catalog
        self._fail = set(fail or ())
        self._raise_for = set(raise_for or ())
        self._catalog_error = catalog_error
        self.requests = []
        self.catalog_reads = []
        self.events = []

    async def submit(self, request):
        self.requests.append(request)
        database = request.target.get("database")
        if request.tool_id == _TOP and not database:
            return ToolCallResponse(
                status=ToolCallStatus.DENIED,
                failure_code="INVALID_TARGET",
                message=f"Which database on {self._server_id}? Discovered: app_a, app_b",
            )
        if database in self._raise_for:
            raise TimeoutError()
        if database in self._fail:
            return ToolCallResponse(
                status=ToolCallStatus.FAILED,
                failure_code="EXECUTION_FAILED",
                message="Query Store is not enabled.",
            )
        rows = [{"query_id": f"{database}-q1", "avg_duration": 900}] if request.tool_id == _TOP else []
        return ToolCallResponse(
            status=ToolCallStatus.EXECUTED, message="Completed.", result={"rows": rows}
        )

    async def list_servers(self):
        return [{"id": self._server_id, "aliases": []}]

    async def get_server_catalog(self, server_id):
        self.catalog_reads.append(server_id)
        if self._catalog_error:
            raise self._catalog_error
        return self._catalog

    async def log_decision_event(self, request):
        pass

    async def append_investigation_event(self, investigation_id, request):
        self.events.append((request.event_type, request.payload))


class _LLM:
    provider_name = "fake"
    model = "fake-model"

    def __init__(self):
        self.calls = []

    async def decide_next_action(self, **kwargs):
        self.calls.append(kwargs)
        return Conclude(summary="Concluded from the gathered evidence.")

    async def critique_conclusion(self, **kwargs):
        return CritiqueVerdict(sound=True)


def _orchestrator(gateway) -> AgentOrchestrator:
    return AgentOrchestrator(llm_registry=LLMRegistry.for_testing(None), tool_client=gateway, context=None)


def _state(server_id, *, playbook_id="slow_queries", read_only=False):
    state = ConversationState(
        conversation_id="conv1", channel="dev", channel_thread_id="", channel_account_id="dba@x"
    )
    state.database_context.update({"instance": server_id, "environment": "development"})
    investigation = InvestigationState(
        investigation_id="inv1",
        problem=f"What are the slowest queries on {server_id}?",
        playbook_id=playbook_id,
        read_only=read_only,
    )
    return state, investigation


def _top_query_databases(gateway):
    return [r.target.get("database") for r in gateway.requests if r.tool_id == _TOP]


@pytest.mark.asyncio
async def test_sqlserver_slow_query_playbook_runs_top_queries_on_the_busiest_user_databases():
    gateway = _Gateway("sqlserver-dev-01", _SQLSERVER_CATALOG)
    state, investigation = _state("sqlserver-dev-01")
    llm = _LLM()

    reply = await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _READ_TOOLS, "dev", "dba@x", llm, None
    )

    assert reply.status == "ok"
    # The refused call, then the 5 largest online user databases.
    assert _top_query_databases(gateway) == [None, "app_a", "app_b", "app_c", "app_d", "app_e"]
    # The rest of the playbook still ran, and the LLM was asked once, to conclude.
    assert [r.tool_id for r in gateway.requests][-2:] == [
        "database.get_wait_statistics", "database.get_blocking_sessions",
    ]
    assert len(llm.calls) == 1
    results = [e for e in investigation.transcript if e["tool_id"] == _TOP]
    assert [e["result"]["rows"][0]["query_id"] for e in results] == [
        "app_a-q1", "app_b-q1", "app_c-q1", "app_d-q1", "app_e-q1",
    ]
    assert all("No database was named" in e["reason"] for e in results)
    # The audited reason the Gateway records stays short: the playbook's
    # own reason plus the database.
    assert [r.reason for r in gateway.requests if r.tool_id == _TOP][1] == (
        "[Slow Query Investigation playbook] Ranking queries by duration. (database app_a)"
    )
    assert any("5 busiest user databases on sqlserver-dev-01" in e for e in investigation.evidence)
    # Numi picked these databases; the DBA didn't, so none sticks to the conversation.
    assert "database" not in state.database_context
    # And the playbook didn't conclude "nothing to see" for want of a database.
    assert not any("was rejected (INVALID_TARGET)" in e for e in investigation.evidence)


@pytest.mark.asyncio
async def test_postgres_reads_pg_stat_statements_once_from_the_database_that_has_it():
    gateway = _Gateway("postgres-dev-02", _POSTGRES_CATALOG)
    state, investigation = _state("postgres-dev-02")

    await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _READ_TOOLS, "dev", "dba@x", _LLM(), None
    )

    assert _top_query_databases(gateway) == [None, "ops"]
    assert any(
        "covers every database on postgres-dev-02" in e and "from database ops" in e
        for e in investigation.evidence
    )
    rows = [{"query_id": "ops-q1", "avg_duration": 900}]
    assert [a for a in investigation.actions if a["tool_id"] == _TOP] == [
        {"tool_id": _TOP, "database": "ops", "result": {"rows": rows}}
    ]


@pytest.mark.asyncio
async def test_a_database_that_fails_or_times_out_does_not_lose_the_others():
    gateway = _Gateway(
        "sqlserver-dev-01", _SQLSERVER_CATALOG, fail={"app_b"}, raise_for={"app_c"}
    )
    state, investigation = _state("sqlserver-dev-01")
    investigation.actions.append({"tool_id": "database.get_health", "result": {"rows": []}})

    reply = await _orchestrator(gateway)._submit_and_relay(
        state, investigation,
        ProposeToolCall(tool_id=_TOP, arguments={"order_by": "duration"}, target={}, reason="Top."),
        "dev", "dba@x", playbook_step=True,
    )

    assert reply is None
    assert _top_query_databases(gateway) == [None, "app_a", "app_b", "app_c", "app_d", "app_e"]
    assert any("app_b could not be read (EXECUTION_FAILED)" in e for e in investigation.evidence)
    assert any("app_c did not respond in time: TimeoutError" in e for e in investigation.evidence)
    assert [a.get("database") for a in investigation.actions if a["tool_id"] == _TOP] == [
        "app_a", "app_d", "app_e",
    ]
    # Each per-database call carries the playbook's own arguments.
    assert all(r.arguments == {"order_by": "duration"} for r in gateway.requests)


@pytest.mark.asyncio
async def test_without_a_catalog_the_step_is_skipped_as_before():
    gateway = _Gateway("sqlserver-dev-01", {}, catalog_error=RuntimeError("gateway down"))
    state, investigation = _state("sqlserver-dev-01")
    investigation.actions.append({"tool_id": "database.get_health", "result": {"rows": []}})

    reply = await _orchestrator(gateway)._submit_and_relay(
        state, investigation, ProposeToolCall(tool_id=_TOP, arguments={}, target={}, reason="Top."),
        "dev", "dba@x", playbook_step=True,
    )

    assert reply is None
    assert _top_query_databases(gateway) == [None]
    assert any("was rejected (INVALID_TARGET)" in e for e in investigation.evidence)


@pytest.mark.asyncio
async def test_a_catalog_with_only_system_databases_skips_the_step_as_before():
    catalog = {"server": {"platform": "sqlserver"}, "catalog": {"databases": [_db("master"), _db("msdb")]}}
    gateway = _Gateway("sqlserver-dev-01", catalog)
    state, investigation = _state("sqlserver-dev-01")
    investigation.actions.append({"tool_id": "database.get_health", "result": {"rows": []}})

    await _orchestrator(gateway)._submit_and_relay(
        state, investigation, ProposeToolCall(tool_id=_TOP, arguments={}, target={}, reason="Top."),
        "dev", "dba@x", playbook_step=True,
    )

    assert _top_query_databases(gateway) == [None]
    assert any("was rejected (INVALID_TARGET)" in e for e in investigation.evidence)


@pytest.mark.asyncio
async def test_a_freeform_call_is_unchanged():
    """Only a playbook's own fixed step is run per database; the model's own
    call keeps the existing behavior (feedback, and it may name one)."""
    gateway = _Gateway("sqlserver-dev-01", _SQLSERVER_CATALOG)
    state, investigation = _state("sqlserver-dev-01", playbook_id=None)
    investigation.actions.append({"tool_id": "database.get_health", "result": {"rows": []}})

    reply = await _orchestrator(gateway)._submit_and_relay(
        state, investigation, ProposeToolCall(tool_id=_TOP, arguments={}, target={}, reason="Top."),
        "dev", "dba@x",
    )

    assert reply is None
    assert gateway.catalog_reads == []
    assert _top_query_databases(gateway) == [None]


@pytest.mark.asyncio
async def test_the_dba_is_still_asked_when_nothing_has_run_yet():
    gateway = _Gateway("sqlserver-dev-01", _SQLSERVER_CATALOG)
    state, investigation = _state("sqlserver-dev-01")

    reply = await _orchestrator(gateway)._submit_and_relay(
        state, investigation, ProposeToolCall(tool_id=_TOP, arguments={}, target={}, reason="Top."),
        "dev", "dba@x", playbook_step=True,
    )

    assert reply is not None and reply.status == "clarification"
    assert gateway.catalog_reads == []


@pytest.mark.asyncio
async def test_an_unattended_run_runs_it_per_database_too():
    gateway = _Gateway("sqlserver-dev-01", _SQLSERVER_CATALOG)
    state, investigation = _state("sqlserver-dev-01", read_only=True)

    reply = await _orchestrator(gateway)._submit_and_relay(
        state, investigation, ProposeToolCall(tool_id=_TOP, arguments={}, target={}, reason="Top."),
        "dev", "dba@x", tool_operation_types={_TOP: OperationType.READ}, playbook_step=True,
    )

    assert reply is None
    assert _top_query_databases(gateway) == [None, "app_a", "app_b", "app_c", "app_d", "app_e"]


@pytest.mark.asyncio
async def test_a_named_database_runs_once_as_before():
    gateway = _Gateway("sqlserver-dev-01", _SQLSERVER_CATALOG)
    state, investigation = _state("sqlserver-dev-01")
    state.database_context["database"] = "app_f"

    await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _READ_TOOLS, "dev", "dba@x", _LLM(), None
    )

    assert _top_query_databases(gateway) == ["app_f"]
    assert gateway.catalog_reads == []
    assert state.database_context["database"] == "app_f"


@pytest.mark.asyncio
async def test_each_per_database_call_is_on_the_investigation_timeline():
    """The dashboard's Investigations page shows every call Numi made."""
    gateway = _Gateway("sqlserver-dev-01", _SQLSERVER_CATALOG, fail={"app_b"})
    state, investigation = _state("sqlserver-dev-01")

    await _orchestrator(gateway)._run_investigation_loop(
        state, investigation, _READ_TOOLS, "dev", "dba@x", _LLM(), None
    )

    calls = [(p["database"], p["status"]) for kind, p in gateway.events
             if kind == "TOOL_CALLED" and p["tool_id"] == _TOP]
    assert calls == [
        (None, "DENIED"), ("app_a", "EXECUTED"), ("app_b", "FAILED"),
        ("app_c", "EXECUTED"), ("app_d", "EXECUTED"), ("app_e", "EXECUTED"),
    ]


@pytest.mark.asyncio
async def test_chat_shows_what_went_wrong_but_not_the_working():
    """Clean chat output: the database selection note and "Completed."
    lines stay off chat; a database that couldn't be read is said first,
    then what the others returned."""
    gateway = _Gateway("sqlserver-dev-01", _SQLSERVER_CATALOG, fail={"app_b"})
    state, investigation = _state("sqlserver-dev-01")
    investigation.actions.append({"tool_id": "database.get_health", "result": {"rows": []}})

    await _orchestrator(gateway)._submit_and_relay(
        state, investigation, ProposeToolCall(tool_id=_TOP, arguments={}, target={}, reason="Top."),
        "dev", "dba@x", playbook_step=True,
    )

    notes = _informative_evidence(investigation.evidence)
    assert notes[0] == "app_b could not be read (EXECUTION_FAILED): Query Store is not enabled."
    assert all(n.startswith("get_top_queries: app_") for n in notes[1:])
    assert not any("Completed." in n or n.startswith("(") for n in notes)
