"""The monitor end to end, with no Slack prompt: a probe cycle through the
real Gateway and Execution service (canned adapter) detects a blocking
chain, opens an incident, and the responder runs a real read-only
investigation (deterministic mock planner) that diagnoses it."""

from __future__ import annotations

import httpx
import pytest

from numi.agent.autonomy.detectors import SignalKind, Thresholds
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
from tests.canned_adapter import canned_adapter_factory
from tests.stack import test_settings as build_test_settings
from tests.unit.test_autonomy_incidents import FakeNotifier


@pytest.mark.asyncio
async def test_detect_open_and_diagnose_a_blocking_chain_with_no_human_involved():
    settings = build_test_settings(monitor_servers="postgres-local", incident_slack_channel="C_INC")
    execution_app = create_execution_app(settings, adapter_factory=canned_adapter_factory)
    gateway_app = create_gateway_app(settings, execution_transport=httpx.ASGITransport(app=execution_app))
    await gateway_app.state.gateway.db.create_all()
    issuer = ServiceTokenIssuer(settings.service_jwt_secret, settings.service_jwt_issuer)
    tool_client = ToolClient("http://gateway", issuer, transport=httpx.ASGITransport(app=gateway_app))
    orchestrator = AgentOrchestrator(LLMRegistry(settings), tool_client, ContextManager())
    notifier = FakeNotifier()
    runtime = AutonomyRuntime(
        settings=settings,
        tool_client=tool_client,
        notifier=notifier,
        orchestrator=orchestrator,
        # The canned adapter's waits are 14-35s; lower the bar to fire.
        thresholds=Thresholds(blocking_min_seconds=10),
    )
    await tool_client.available_tools(AUTONOMOUS_CHANNEL, MONITOR_ACCOUNT)
    server = MonitoredServer("postgres-local", "postgresql", "development", 120)

    detection = await runtime.run_cycle(server)
    assert SignalKind.BLOCKING_CHAIN in [s.kind for s in detection.signals]
    [task] = list(runtime.responder._running.values())
    await task

    [incident] = await tool_client.list_incidents(open_only=True)
    assert incident.kind == "BLOCKING_CHAIN"
    assert incident.state == IncidentState.DIAGNOSED
    assert incident.investigation_id and incident.diagnosis
    assert incident.slack_thread_ts == "ts-1"
    [(opened_thread, opened), (diag_thread, diagnosis)] = notifier.posts
    assert opened_thread == "" and "Blocking chain on postgres-local" in opened
    assert diag_thread == "ts-1" and diagnosis.startswith("🔎 **Diagnosis**")

    # Everything it did was a read, done as the autonomous principal.
    events = await tool_client.incident_events(incident.incident_id)
    assert [e.event_type for e in events] == ["DETECTED", "INVESTIGATING", "DIAGNOSED"]

    # A second cycle sees the same chain: no new incident, no new post.
    await runtime.run_cycle(server)
    assert len(await tool_client.list_incidents(open_only=True)) == 1
    assert len(notifier.posts) == 2
