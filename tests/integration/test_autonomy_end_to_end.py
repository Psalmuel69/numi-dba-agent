"""The monitor end to end, with no Slack prompt: probe cycles through the
real Gateway and Execution service detect a blocking chain, open an
incident, run a real read-only investigation (deterministic mock planner),
and then act — unattended in development, with an approval card in
production — and verify the result."""

from __future__ import annotations

import tempfile
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from numi.agent.autonomy.probes import MONITOR_ACCOUNT, MonitoredServer
from numi.agent.autonomy.runtime import AutonomyRuntime
from numi.agent.context_manager import ContextManager
from numi.agent.llm.registry import LLMRegistry
from numi.agent.orchestrator import AgentOrchestrator
from numi.agent.tool_client import ToolClient
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import IncidentState
from numi.common.service_auth import ServiceTokenIssuer
from numi.execution.api.app import create_app as create_execution_app
from numi.gateway.api.app import create_app as create_gateway_app
from numi.gateway.infrastructure.db.models import AuditEventRecord
from tests.canned_adapter import _StatefulCannedDatabaseAdapter
from tests.stack import test_settings as build_test_settings
from tests.unit.test_autonomy_incidents import FakeNotifier

HEAD = "9182"


def _engine_factory(head_state: str):
    """A canned engine with one blocking chain per server whose head is
    `head_state`; ending a server's head clears that server's chain only,
    like separate real engines (one shared set would let a kill on one
    server clear another's chain, depending on which task ran first)."""
    terminated: dict[str, set[str]] = {}

    class _Engine(_StatefulCannedDatabaseAdapter):
        ended: set[str]

        async def blocking(self):
            rows = [
                {
                    "database_name": self._database or "postgres",
                    "blocked_session_id": waiter,
                    "blocking_session_id": HEAD,
                    "blocked_seconds": 180,
                    "blocking_state": head_state,
                    "blocking_query": "update accounts set balance = balance - ? where id = ?",
                }
                for waiter in ("9201", "9202")
            ]
            return [r for r in rows if r["blocking_session_id"] not in self.ended]

        async def kill_session(self, session_id, reason):
            self.ended.add(str(session_id))
            return {"terminated": True, "session_id": session_id}

    async def factory(request):
        engine = _Engine(request.database, set())
        engine.ended = terminated.setdefault(request.server_id, set())
        return engine, None

    return factory


async def _stack(head_state: str = "idle in transaction"):
    # A file-backed database, not ":memory:": for in-memory SQLite,
    # SQLAlchemy shares ONE connection across every session, so with the
    # monitor, responder and maintenance runner working concurrently one
    # session's rollback can wipe another's uncommitted write. Production
    # (Postgres, a connection per session) has no such coupling.
    db_file = Path(tempfile.mkdtemp()) / "control.db"
    settings = build_test_settings(
        monitor_servers="postgres-local,analytics-postgres-prod",
        incident_slack_channel="C_INC",
        control_db_url=f"sqlite+aiosqlite:///{db_file.as_posix()}",
    )
    execution_app = create_execution_app(settings, adapter_factory=_engine_factory(head_state))
    gateway_app = create_gateway_app(settings, execution_transport=httpx.ASGITransport(app=execution_app))
    await gateway_app.state.gateway.db.create_all()
    issuer = ServiceTokenIssuer(settings.service_jwt_secret, settings.service_jwt_issuer)
    tool_client = ToolClient("http://gateway", issuer, transport=httpx.ASGITransport(app=gateway_app))
    orchestrator = AgentOrchestrator(LLMRegistry(settings), tool_client, ContextManager())
    notifier = FakeNotifier()
    runtime = AutonomyRuntime(
        settings=settings, tool_client=tool_client, notifier=notifier, orchestrator=orchestrator
    )
    runtime.responder.verify_settle_seconds = runtime.responder.verify_interval_seconds = 0
    await tool_client.available_tools(AUTONOMOUS_CHANNEL, MONITOR_ACCOUNT)
    return gateway_app, tool_client, runtime, notifier


async def _drain(runtime):
    while runtime.responder._running:
        for task in list(runtime.responder._running.values()):
            await task


async def _audit(gateway_app, event_type):
    async with gateway_app.state.gateway.db.session() as session:
        result = await session.execute(
            select(AuditEventRecord).where(AuditEventRecord.event_type == event_type)
        )
        return list(result.scalars())


@pytest.mark.asyncio
async def test_development_idle_head_blocker_is_fixed_unattended_and_verified():
    gateway_app, tool_client, runtime, notifier = await _stack()
    server = MonitoredServer("postgres-local", "postgresql", "development", 120)

    await runtime.run_cycle(server)
    await _drain(runtime)

    [incident] = await tool_client.list_incidents()
    events = [e.event_type for e in await tool_client.incident_events(incident.incident_id)]
    assert incident.state == IncidentState.RESOLVED, events
    assert incident.diagnosis and incident.investigation_id
    assert events == [
        "DETECTED",
        "INVESTIGATING",
        "DIAGNOSED",
        "REMEDIATION_PROPOSED",
        "ACTION_EXECUTED",
        "VERIFIED",
    ]
    [decision] = await _audit(gateway_app, "AUTONOMOUS_EXECUTION")
    assert decision.correlation_ids["request_id"] == f"{incident.incident_id}:kill-{HEAD}"
    [outcome] = await _audit(gateway_app, "AUTONOMOUS_ACTION_OUTCOME")
    assert outcome.execution_result == "VERIFIED"

    texts = [t for _, t in notifier.posts]
    assert "Blocking chain on postgres-local" in texts[0]
    assert texts[1].startswith("🔎 **Diagnosis**")
    assert "Numi acted on its own" in texts[2] and f"End session {HEAD}" in texts[2]
    assert texts[3].startswith("✅ **Resolved**")

    # The chain is gone: the next cycle is quiet and opens nothing new.
    detection = await runtime.run_cycle(server)
    assert detection.signals == []
    assert len(await tool_client.list_incidents()) == 1


@pytest.mark.asyncio
async def test_production_asks_first_and_a_dba_approval_runs_and_verifies_it():
    gateway_app, tool_client, runtime, notifier = await _stack()
    server = MonitoredServer("analytics-postgres-prod", "postgresql", "production", 120)
    runtime.responder.servers = {server.server_id: server}

    await runtime.run_cycle(server)
    await _drain(runtime)

    [incident] = await tool_client.list_incidents()
    assert incident.state == IncidentState.AWAITING_APPROVAL
    [card] = notifier.cards
    assert card.approval_id == incident.approval_id
    assert await _audit(gateway_app, "AUTONOMOUS_EXECUTION") == []

    found = await runtime.incident_for_approval(card.approval_id)
    assert found.incident_id == incident.incident_id
    reply = await runtime.responder.handle_approval(
        found,
        approval_id=card.approval_id,
        decision="approve",
        channel="slack",
        channel_account_id="U_MOCK_L2",
    )
    await _drain(runtime)

    assert "Approved" in reply.text, reply.text
    resolved = await tool_client.get_incident(incident.incident_id)
    assert resolved.state == IncidentState.RESOLVED
    events = [e.event_type for e in await tool_client.incident_events(incident.incident_id)]
    assert events[-4:] == ["APPROVAL_REQUESTED", "APPROVED", "ACTION_EXECUTED", "VERIFIED"]
    # Approved by a person, so it is not an unattended action.
    assert await _audit(gateway_app, "AUTONOMOUS_EXECUTION") == []
    approvals = await _audit(gateway_app, "APPROVAL_APPROVED")
    assert approvals and approvals[0].actor_subject_id != "numi-autonomous"


@pytest.mark.asyncio
async def test_an_active_head_blocker_is_escalated_not_touched():
    gateway_app, tool_client, runtime, notifier = await _stack(head_state="active")
    server = MonitoredServer("postgres-local", "postgresql", "development", 120)

    await runtime.run_cycle(server)
    await _drain(runtime)

    [incident] = await tool_client.list_incidents(open_only=True)
    assert incident.state == IncidentState.ESCALATED
    assert await _audit(gateway_app, "AUTONOMOUS_EXECUTION") == []
    assert "not an idle transaction" in notifier.posts[-1][1]
    status = await tool_client.autonomy_status()
    assert status["metrics"]["escalations"] == 1
    assert status["metrics"]["escalated_now"] == 1
    # Still there on the next cycle: same incident, nothing new posted.
    posts = len(notifier.posts)
    await runtime.run_cycle(server)
    assert len(await tool_client.list_incidents()) == 1
    assert len(notifier.posts) == posts
