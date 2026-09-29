"""The monitor's runtime wiring (agent.autonomy.runtime), the `/incidents`
commands, and the guards around the reserved autonomous channel."""

from __future__ import annotations

import pytest

from numi.agent.autonomy.commands import incident_detail_command, incidents_command
from numi.agent.autonomy.probes import MONITOR_ACCOUNT, MonitoredServer
from numi.agent.autonomy.runtime import (
    AutonomyRuntime,
    parse_interval_overrides,
    select_monitored_servers,
)
from numi.common.config import Settings
from numi.common.models.identity import AUTONOMOUS_CHANNEL
from numi.common.models.incident import IncidentEventView, IncidentState
from numi.common.models.tool import ToolCallResponse, ToolCallStatus
from tests.unit.test_autonomy_incidents import FakeIncidentClient, FakeNotifier

_REGISTERED = [
    {"id": "postgres-dev-02", "platform": "postgresql", "environment": "development", "aliases": ["pg2"]},
    {"id": "kika-prod", "platform": "postgresql", "environment": "production", "aliases": []},
    {"id": "sqlserver-dev-01", "platform": "sqlserver", "environment": "development", "aliases": []},
]


def test_interval_overrides_parse_and_skip_bad_entries():
    assert parse_interval_overrides("kika-prod:300, other:600,bad,x:abc,") == {"kika-prod": 300, "other": 600}
    assert parse_interval_overrides("fast:5") == {"fast": 15}  # floor


def test_monitored_servers_resolve_ids_and_aliases_and_skip_unknown_ones():
    servers = select_monitored_servers(
        _REGISTERED,
        "pg2, kika-prod, nope, postgres-dev-02",
        default_interval=120,
        overrides={"kika-prod": 300},
    )
    assert servers == [
        MonitoredServer("postgres-dev-02", "postgresql", "development", 120),
        MonitoredServer("kika-prod", "postgresql", "production", 300),
    ]


class FakeMonitorClient(FakeIncidentClient):
    """Tool calls answered from a per-tool script, plus the incident store."""

    def __init__(self, answers: dict[str, list[dict] | str]):
        super().__init__()
        self.answers = answers
        self.submitted = []
        self.samples = []

    async def submit(self, request):
        self.submitted.append(request)
        answer = self.answers.get(request.tool_id, [])
        if isinstance(answer, str):
            return ToolCallResponse(status=ToolCallStatus.FAILED, failure_code=answer, message="down")
        return ToolCallResponse(status=ToolCallStatus.EXECUTED, result={"rows": answer}, message="Completed.")

    async def add_metric_samples(self, samples):
        self.samples.extend(samples)

    async def metric_baseline(self, server_id, metric, *, window_hours=24):
        return None


def _runtime(client, **overrides) -> AutonomyRuntime:
    settings = Settings(
        _env_file=None, monitor_servers="postgres-dev-02", incident_slack_channel="C_INC", **overrides
    )
    return AutonomyRuntime(settings=settings, tool_client=client, notifier=FakeNotifier())


_BLOCKED = [
    {
        "blocked_session_id": 201,
        "blocking_session_id": 100,
        "blocked_seconds": 400,
        "blocking_state": "idle in transaction",
        "database_name": "TestDatabase",
    }
]
_SERVER = MonitoredServer("postgres-dev-02", "postgresql", "development", 120)


@pytest.mark.asyncio
async def test_a_cycle_probes_as_the_autonomous_principal_and_opens_an_incident():
    client = FakeMonitorClient(
        {
            "database.get_health": [{"client_connections": 4, "max_connections": 100}],
            "database.get_blocking_sessions": _BLOCKED,
        }
    )
    runtime = _runtime(client)

    detection = await runtime.run_cycle(_SERVER)

    assert [s.kind.value for s in detection.signals] == ["BLOCKING_CHAIN"]
    assert {r.channel for r in client.submitted} == {AUTONOMOUS_CHANNEL}
    assert {r.channel_account_id for r in client.submitted} == {MONITOR_ACCOUNT}
    assert all(
        r.target == {"environment": "development", "instance": "postgres-dev-02"} for r in client.submitted
    )
    # The first cycle also runs the slow checks.
    assert [r.tool_id for r in client.submitted] == [
        "database.get_health",
        "database.get_blocking_sessions",
        "database.get_replication_status",
        "database.get_backup_status",
    ]
    [incident] = client.incidents.values()
    assert incident.kind == "BLOCKING_CHAIN"
    assert {s.metric for s in client.samples} >= {"connections", "blocked_sessions"}


@pytest.mark.asyncio
async def test_slow_checks_only_run_every_few_cycles():
    client = FakeMonitorClient({})
    runtime = _runtime(client)
    for _ in range(3):
        await runtime.run_cycle(_SERVER)
    tools = [r.tool_id for r in client.submitted]
    assert tools.count("database.get_replication_status") == 1
    assert tools.count("database.get_health") == 3


@pytest.mark.asyncio
async def test_a_dead_server_gets_only_the_health_probe_and_then_an_incident():
    client = FakeMonitorClient({"database.get_health": "DATABASE_UNAVAILABLE"})
    runtime = _runtime(client)
    await runtime.run_cycle(_SERVER)
    await runtime.run_cycle(_SERVER)
    assert {r.tool_id for r in client.submitted} == {"database.get_health"}
    [incident] = client.incidents.values()
    assert incident.kind == "SERVER_UNREACHABLE"


def test_monitoring_is_off_without_a_server_list():
    runtime = AutonomyRuntime(settings=Settings(_env_file=None), tool_client=None, notifier=None)
    assert runtime.enabled is False
    runtime.start()  # must not create any task (and must not need an event loop)


def test_incidents_post_to_the_digest_channel_when_no_incident_channel_is_set():
    runtime = AutonomyRuntime(
        settings=Settings(_env_file=None, daily_report_slack_channel="C_DIGEST"),
        tool_client=None,
        notifier=None,
    )
    assert runtime.incidents._channel_id == "C_DIGEST"


# --- /incidents commands -------------------------------------------------------


@pytest.mark.asyncio
async def test_incidents_command_lists_open_and_recently_closed():
    client = FakeMonitorClient({"database.get_blocking_sessions": _BLOCKED})
    runtime = _runtime(client)
    await runtime.run_cycle(_SERVER)
    text = await incidents_command(client)
    assert "Open incidents (1)" in text
    assert "Blocking chain on postgres-dev-02" in text

    [incident] = client.incidents.values()
    client.incidents[incident.incident_id] = incident.model_copy(update={"state": IncidentState.RECOVERED})
    text = await incidents_command(client)
    assert "No open incidents" in text
    assert "Recently closed" in text


@pytest.mark.asyncio
async def test_incident_detail_shows_evidence_and_timeline():
    client = FakeMonitorClient({"database.get_blocking_sessions": _BLOCKED})
    await _runtime(client).run_cycle(_SERVER)
    [incident] = client.incidents.values()

    async def events(incident_id):
        return [IncidentEventView(event_type="DETECTED", payload={}, created_at=incident.detected_at)]

    client.incident_events = events
    text = await incident_detail_command(client, incident.incident_id)
    assert incident.incident_id in text
    assert "Head blocker: session 100" in text
    assert "Timeline" in text and "Detected" in text
    assert "No incident" in await incident_detail_command(client, "inc_missing")


# --- the reserved channel ---------------------------------------------------------


def test_the_agent_refuses_chat_on_the_reserved_autonomous_channel():
    from fastapi.testclient import TestClient

    from numi.agent.api.app import create_app
    from numi.common.service_auth import ServiceTokenIssuer

    settings = Settings(_env_file=None, service_jwt_secret="s", service_jwt_issuer="numi-internal")
    app = create_app(settings)
    token = ServiceTokenIssuer("s", "numi-internal").issue(service_name="channels", audience="numi-agent")
    with TestClient(app) as client:
        chat = client.post(
            "/v1/chat",
            headers={"X-Service-Token": token},
            json={
                "channel": "autonomous",
                "channel_account_id": "x",
                "conversation_id": "c",
                "message": "hi",
            },
        )
        event = client.post(
            "/v1/chat/events",
            headers={"X-Service-Token": token},
            json={
                "channel": "autonomous",
                "channel_account_id": "x",
                "conversation_id": "c",
                "approval_id": "a",
                "decision": "approve",
            },
        )
    assert chat.status_code == 400
    assert event.status_code == 400


@pytest.mark.asyncio
async def test_after_a_restart_open_incidents_are_resumed_but_diagnosed_ones_are_left_alone():
    from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
    from numi.common.models.incident import IncidentUpdateRequest
    from tests.unit.test_autonomy_responder import FakeOrchestrator

    client = FakeMonitorClient({})
    first = _runtime(client)
    for server_id in ("postgres-dev-02", "sqlserver-dev-01"):
        server = MonitoredServer(server_id, "postgresql", "development", 120)
        signal = Signal(
            kind=SignalKind.BLOCKING_CHAIN, server_id=server_id, severity="MEDIUM", title="t", summary="s"
        )
        await first.incidents.process(server, Detection(signals=[signal], evaluated=frozenset()))
    interrupted, diagnosed = sorted(client.incidents.values(), key=lambda i: i.server_id)
    await client.update_incident(
        interrupted.incident_id, IncidentUpdateRequest(state=IncidentState.INVESTIGATING)
    )
    await client.update_incident(diagnosed.incident_id, IncidentUpdateRequest(state=IncidentState.DIAGNOSED))

    orchestrator = FakeOrchestrator()
    restarted = AutonomyRuntime(
        settings=Settings(_env_file=None, monitor_servers="postgres-dev-02,sqlserver-dev-01"),
        tool_client=client,
        notifier=FakeNotifier(),
        orchestrator=orchestrator,
    )
    restarted.servers = select_monitored_servers(
        _REGISTERED, "postgres-dev-02,sqlserver-dev-01", default_interval=120, overrides={}
    )
    await restarted._resume_open_incidents()
    for task in list(restarted.responder._running.values()):
        await task

    assert [c["server_id"] for c in orchestrator.calls] == [interrupted.server_id]
    assert client.incidents[interrupted.incident_id].state == IncidentState.DIAGNOSED
