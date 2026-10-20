"""The Slow Query playbook on a server with several databases and none
named, through the real Gateway pipeline (target validation against the
discovered catalog, policy, execution) and the real catalog endpoint: its
get_top_queries step runs instead of being refused "Which database on
...?" and skipped. See agent.playbooks.database_scope."""

from __future__ import annotations

import datetime as dt

import httpx

from numi.agent.context_manager import ContextManager, ConversationState, InvestigationState
from numi.agent.orchestrator import AgentOrchestrator
from numi.agent.planner.actions import Conclude, CritiqueVerdict
from numi.agent.tool_client import ToolClient
from numi.common.config import Settings
from numi.common.models.catalog import DiscoveredDatabase, DiscoveredExtension, ServerCatalog
from numi.common.models.execution import ExecutionRequest
from numi.common.service_auth import ServiceTokenIssuer
from numi.execution.api.app import create_app as create_execution_app
from numi.gateway.api.app import create_app as create_gateway_app
from tests.canned_adapter import CannedDatabaseAdapter
from tests.stack import offline_llm

_TOP = "database.get_top_queries"
_READ_TOOLS = [
    "database.get_health", "database.get_running_queries", "database.get_top_queries",
    "database.get_wait_statistics", "database.get_blocking_sessions",
]


class _ConcludingLLM:
    provider_name = "fake"
    model = "fake-model"

    async def decide_next_action(self, **kwargs):
        return Conclude(summary="Concluded from the gathered evidence.")

    async def critique_conclusion(self, **kwargs):
        return CritiqueVerdict(sound=True)


async def _orchestrator(catalog: ServerCatalog) -> tuple[AgentOrchestrator, list[ExecutionRequest]]:
    settings = Settings(
        control_db_url="sqlite+aiosqlite:///:memory:",
        service_jwt_secret="test-secret",
        service_jwt_issuer="numi-internal",
    )
    executed: list[ExecutionRequest] = []

    async def factory(request: ExecutionRequest):
        executed.append(request)
        return CannedDatabaseAdapter(request.database), None

    execution_app = create_execution_app(settings, adapter_factory=factory)
    gateway_app = create_gateway_app(
        settings, execution_transport=httpx.ASGITransport(app=execution_app)
    )
    await gateway_app.state.gateway.db.create_all()
    await gateway_app.state.gateway.catalog_store.put(catalog)
    tool_client = ToolClient(
        settings.gateway_base_url,
        ServiceTokenIssuer(settings.service_jwt_secret, settings.service_jwt_issuer),
        transport=httpx.ASGITransport(app=gateway_app),
    )
    return AgentOrchestrator(offline_llm(), tool_client, ContextManager()), executed


def _state(server_id: str) -> tuple[ConversationState, InvestigationState]:
    state = ConversationState(
        conversation_id="conv1", channel="test", channel_thread_id="t1",
        channel_account_id="dba_l2@example.com",
    )
    state.database_context.update({"instance": server_id, "environment": "development"})
    investigation = InvestigationState(
        investigation_id="inv1",
        problem=f"What are the slowest queries on {server_id}?",
        playbook_id="slow_queries",
    )
    return state, investigation


async def test_sqlserver_top_queries_run_on_the_busiest_user_databases_through_the_gateway():
    catalog = ServerCatalog(
        server_id="sqlserver-dev-01",
        discovered_at=dt.datetime.now(dt.UTC),
        databases=[
            DiscoveredDatabase(name="master", state="online", size_bytes=10**9),
            DiscoveredDatabase(name="msdb", state="online", size_bytes=10**9),
            DiscoveredDatabase(name="app_offline", state="offline", size_bytes=10**9),
            *(
                DiscoveredDatabase(name=f"app_{i}", state="online", size_bytes=i * 100)
                for i in range(1, 8)
            ),
        ],
    )
    orchestrator, executed = await _orchestrator(catalog)
    state, investigation = _state("sqlserver-dev-01")

    reply = await orchestrator._run_investigation_loop(
        state, investigation, _READ_TOOLS, "test", "dba_l2@example.com", _ConcludingLLM(), None
    )

    assert reply.status == "ok"
    busiest = ["app_7", "app_6", "app_5", "app_4", "app_3"]
    # Sent at once, so they reach the Execution Service in any order; Numi's
    # own record of them keeps the busiest-first order.
    assert sorted(r.database for r in executed if r.tool_id == _TOP) == sorted(busiest)
    assert [a["database"] for a in investigation.actions if a["tool_id"] == _TOP] == busiest
    assert all(r.arguments.get("order_by") == "duration" for r in executed if r.tool_id == _TOP)
    top = [e for e in investigation.transcript if e["tool_id"] == _TOP]
    assert len(top) == 5 and all(e["result"]["rows"] for e in top)
    assert "database" not in state.database_context


async def test_postgres_top_queries_read_once_where_pg_stat_statements_is_installed():
    catalog = ServerCatalog(
        server_id="postgres-dev-02",
        discovered_at=dt.datetime.now(dt.UTC),
        databases=[
            DiscoveredDatabase(name="app_big", state="online", size_bytes=9_000),
            DiscoveredDatabase(
                name="ops",
                state="online",
                size_bytes=7,
                extensions=[DiscoveredExtension(name="pg_stat_statements", installed_version="1.11")],
            ),
        ],
    )
    orchestrator, executed = await _orchestrator(catalog)
    state, investigation = _state("postgres-dev-02")

    await orchestrator._run_investigation_loop(
        state, investigation, _READ_TOOLS, "test", "dba_l2@example.com", _ConcludingLLM(), None
    )

    assert [r.database for r in executed if r.tool_id == _TOP] == ["ops"]
    assert any("from database ops" in e for e in investigation.evidence)
