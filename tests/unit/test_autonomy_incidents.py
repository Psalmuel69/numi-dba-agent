"""IncidentManager (agent.autonomy.incidents): open once, dedupe re-sightings,
recover only after evaluated quiet cycles, and one Slack thread per incident."""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from numi.agent.autonomy.detectors import Detection, Signal, SignalKind
from numi.agent.autonomy.incidents import IncidentManager
from numi.agent.autonomy.probes import MonitoredServer
from numi.common.models.incident import (
    IncidentCreateRequest,
    IncidentEventCreateRequest,
    IncidentState,
    IncidentStateConflict,
    IncidentUpdateRequest,
    IncidentView,
)

_SERVER = MonitoredServer(
    server_id="postgres-dev-02", platform="postgresql", environment="development", interval_seconds=120
)


class FakeIncidentClient:
    """The Gateway's incident store, in memory, behind ToolClient's API."""

    def __init__(self):
        self.incidents: dict[str, IncidentView] = {}
        self.events: list[tuple[str, str]] = []

    async def list_incidents(
        self,
        *,
        open_only=False,
        server_id=None,
        fingerprint=None,
        approval_id=None,
        slack_thread_ts=None,
        group_id=None,
        since_minutes=None,
        limit=50,
    ):
        out = list(self.incidents.values())
        if open_only:
            out = [i for i in out if i.is_open]
        if server_id:
            out = [i for i in out if i.server_id == server_id]
        if fingerprint:
            out = [i for i in out if i.fingerprint == fingerprint]
        if approval_id:
            out = [i for i in out if i.approval_id == approval_id]
        if slack_thread_ts:
            out = [i for i in out if i.slack_thread_ts == slack_thread_ts]
        if group_id:
            out = [i for i in out if i.group_id == group_id]
        return out[:limit]

    async def get_incident(self, incident_id):
        return self.incidents.get(incident_id)

    async def create_incident(self, request: IncidentCreateRequest):
        view = IncidentView(
            **request.model_dump(), status="OPEN", occurrences=1, last_seen_at=request.detected_at
        )
        self.incidents[view.incident_id] = view
        return view

    async def update_incident(self, incident_id, request: IncidentUpdateRequest):
        current = self.incidents.get(incident_id)
        if current is None:
            return None
        if request.expected_state is not None and current.state != request.expected_state:
            raise IncidentStateConflict(f"{incident_id} is {current.state}")
        updated = current.model_copy(update=request.model_dump(exclude_none=True, exclude={"expected_state"}))
        self.incidents[incident_id] = updated
        return updated

    async def append_incident_event(self, incident_id, request: IncidentEventCreateRequest):
        self.events.append((incident_id, request.event_type))


class FakeNotifier:
    def __init__(self, *, fail: bool = False):
        self.posts: list[tuple[str, str]] = []
        self.cards: list = []
        self.mentions: list[str] = []
        self._fail = fail

    async def post(self, *, channel_id, text, thread_ts="", approval_card=None, mention=""):
        if self._fail:
            raise RuntimeError("slack down")
        self.posts.append((thread_ts, text))
        self.mentions.append(mention)
        if approval_card is not None:
            self.cards.append(approval_card)
        return f"ts-{len(self.posts)}"


def _blocking(severity: str = "MEDIUM") -> Signal:
    return Signal(
        kind=SignalKind.BLOCKING_CHAIN,
        server_id=_SERVER.server_id,
        severity=severity,
        title="Blocking chain on postgres-dev-02",
        summary="2 session(s) blocked for up to 2 min; head blocker is session 100 (idle in transaction).",
        evidence={
            "chains": [
                {
                    "head_session_id": "100",
                    "head_state": "idle in transaction",
                    "blocked_session_ids": ["201", "202"],
                    "blocked_count": 2,
                    "max_blocked_seconds": 120,
                }
            ]
        },
    )


def _fired(*signals: Signal) -> Detection:
    return Detection(signals=list(signals), evaluated=frozenset(s.kind for s in signals))


def _quiet(*kinds: SignalKind) -> Detection:
    return Detection(signals=[], evaluated=frozenset(kinds))


def _manager(client, notifier=None) -> IncidentManager:
    return IncidentManager(tool_client=client, notifier=notifier, channel_id="C_INCIDENTS")


@pytest.mark.asyncio
async def test_a_new_signal_opens_one_incident_and_posts_one_thread():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier)

    [opened] = await manager.process(_SERVER, _fired(_blocking()))

    stored = client.incidents[opened.incident_id]
    assert stored.state == IncidentState.DETECTED
    assert stored.fingerprint == "postgres-dev-02:BLOCKING_CHAIN"
    assert stored.slack_thread_ts == "ts-1"
    [(thread, text)] = notifier.posts
    assert thread == ""  # top-level: this message becomes the thread
    assert "Blocking chain on postgres-dev-02" in text
    assert "Head blocker: session 100" in text
    assert opened.incident_id in text
    assert (opened.incident_id, "DETECTED") in client.events


@pytest.mark.asyncio
async def test_the_same_condition_on_later_cycles_is_deduplicated_silently():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier)
    await manager.process(_SERVER, _fired(_blocking()))

    for _ in range(3):
        assert await manager.process(_SERVER, _fired(_blocking())) == []

    [incident] = client.incidents.values()
    assert incident.occurrences == 4
    assert len(notifier.posts) == 1


@pytest.mark.asyncio
async def test_a_severity_increase_is_posted_in_the_incident_thread():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier)
    await manager.process(_SERVER, _fired(_blocking("MEDIUM")))
    await manager.process(_SERVER, _fired(_blocking("HIGH")))

    [incident] = client.incidents.values()
    assert incident.severity == "HIGH"
    thread, text = notifier.posts[-1]
    assert thread == "ts-1"
    assert "HIGH" in text


@pytest.mark.asyncio
async def test_recovery_needs_consecutive_evaluated_quiet_cycles():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier)
    [opened] = await manager.process(_SERVER, _fired(_blocking()))

    await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))
    # A cycle where blocking wasn't evaluated (e.g. the probe failed) must
    # neither count as quiet nor reset the count.
    await manager.process(_SERVER, _quiet())
    assert client.incidents[opened.incident_id].is_open
    await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))

    closed = client.incidents[opened.incident_id]
    assert closed.state == IncidentState.RECOVERED
    assert closed.resolved_at is not None
    thread, text = notifier.posts[-1]
    assert thread == "ts-1"
    assert "Recovered" in text and "took no action" in text


@pytest.mark.asyncio
async def test_a_re_sighting_resets_the_quiet_count():
    client = FakeIncidentClient()
    manager = _manager(client)
    [opened] = await manager.process(_SERVER, _fired(_blocking()))
    await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))
    await manager.process(_SERVER, _fired(_blocking()))
    await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))
    assert client.incidents[opened.incident_id].is_open


@pytest.mark.asyncio
async def test_an_incident_being_acted_on_is_never_closed_by_the_monitor():
    client = FakeIncidentClient()
    manager = _manager(client)
    [opened] = await manager.process(_SERVER, _fired(_blocking()))
    await client.update_incident(opened.incident_id, IncidentUpdateRequest(state=IncidentState.REMEDIATING))

    for _ in range(4):
        await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))
    assert client.incidents[opened.incident_id].state == IncidentState.REMEDIATING


@pytest.mark.asyncio
async def test_a_recovered_condition_that_returns_opens_a_new_incident():
    client = FakeIncidentClient()
    manager = _manager(client)
    [first] = await manager.process(_SERVER, _fired(_blocking()))
    await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))
    await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))
    [second] = await manager.process(_SERVER, _fired(_blocking()))
    assert second.incident_id != first.incident_id


@pytest.mark.asyncio
async def test_open_incidents_are_read_from_the_store_so_a_restart_does_not_repost():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    await _manager(client, notifier).process(_SERVER, _fired(_blocking()))
    restarted = _manager(client, notifier)  # fresh process, same Gateway store
    assert await restarted.process(_SERVER, _fired(_blocking())) == []
    assert len(notifier.posts) == 1


@pytest.mark.asyncio
async def test_slack_being_down_does_not_stop_the_incident_being_recorded():
    client = FakeIncidentClient()
    manager = _manager(client, FakeNotifier(fail=True))
    [opened] = await manager.process(_SERVER, _fired(_blocking()))
    assert client.incidents[opened.incident_id].slack_thread_ts is None


@pytest.mark.asyncio
async def test_incidents_on_other_servers_are_untouched():
    client = FakeIncidentClient()
    manager = _manager(client)
    other = MonitoredServer(
        server_id="sqlserver-dev-01", platform="sqlserver", environment="development", interval_seconds=120
    )
    signal = Signal(
        kind=SignalKind.BLOCKING_CHAIN, server_id=other.server_id, severity="MEDIUM", title="t", summary="s"
    )
    [opened] = await manager.process(other, _fired(signal))
    for _ in range(3):
        await manager.process(_SERVER, _quiet(SignalKind.BLOCKING_CHAIN))
    assert client.incidents[opened.incident_id].is_open


def test_detected_at_is_timezone_aware():
    """`detected_at` is compared with aware datetimes when rendering how long
    an incident was open."""
    request = IncidentCreateRequest(
        incident_id="inc_x",
        server_id="s",
        kind="K",
        fingerprint="s:K",
        severity="LOW",
        title="t",
        detected_at=dt.datetime.now(dt.UTC),
    )
    assert request.detected_at.tzinfo is not None


def test_a_long_running_query_post_shows_each_session_its_duration_and_query():
    from numi.agent.autonomy.incidents import evidence_lines

    lines = evidence_lines(
        "LONG_RUNNING_QUERY",
        {
            "queries": [
                {
                    "session_id": "61",
                    "database": "AdventureWorks2019",
                    "duration_seconds": 1500,
                    "query_text": "SELECT *  FROM a\n CROSS JOIN b",
                },
                {"session_id": "4242", "database": None, "duration_seconds": 700, "query_text": "select 1"},
            ],
            "count": 2,
        },
    )
    assert len(lines) == 2
    assert lines[0].startswith("Session 61 (AdventureWorks2019), running ")
    assert "CROSS JOIN b`" in lines[0]
    assert "\n" not in lines[0]
    assert lines[1].startswith("Session 4242, running ")


# --- a different session becomes the blocker while the incident is open ------


def _blocked_by(*heads: str) -> Detection:
    chains = [
        {"head_session_id": h, "head_state": "idle in transaction", "blocked_session_ids": ["201"],
         "blocked_count": 1, "max_blocked_seconds": 70}
        for h in heads
    ]
    return _fired(dataclasses.replace(_blocking(), evidence={"chains": chains}))


@pytest.mark.asyncio
async def test_a_new_head_blocker_is_its_own_alert_once():
    """The DBA ended session 59; a minute later 89 was blocking and nothing
    was posted, because the incident was still open."""
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier)
    [incident] = await manager.process(_SERVER, _blocked_by("59"))
    await manager.process(_SERVER, _blocked_by("59"))
    assert len(notifier.posts) == 1

    await manager.process(_SERVER, _blocked_by("89"))
    thread_ts, text = notifier.posts[1]
    assert thread_ts == ""  # in the channel, not buried in the old thread
    assert "New blocker on postgres-dev-02** — session 89" in text
    assert "No longer blocking: session 59." in text
    assert "end session 89 on postgres-dev-02" in text and incident.incident_id in text
    assert (incident.incident_id, "NEW_BLOCKER") in client.events

    # Same blocker again, also from a restarted monitor: nothing more.
    await manager.process(_SERVER, _blocked_by("89"))
    await _manager(client, notifier).process(_SERVER, _blocked_by("89"))
    assert len(notifier.posts) == 2 and len(client.incidents) == 1


@pytest.mark.asyncio
async def test_a_second_blocker_alongside_the_first_is_announced_without_saying_the_first_ended():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier)
    await manager.process(_SERVER, _blocked_by("59"))
    await manager.process(_SERVER, _blocked_by("59", "89"))
    text = notifier.posts[1][1]
    assert "session 89" in text and "No longer blocking" not in text and "session 59" not in text


@pytest.mark.asyncio
async def test_blockers_that_keep_changing_dont_flood_the_channel():
    client, notifier = FakeIncidentClient(), FakeNotifier()
    manager = _manager(client, notifier)
    for head in ("59", "89", "90", "91"):
        await manager.process(_SERVER, _blocked_by(head))
    assert [bool(thread) for thread, _ in notifier.posts] == [False, False, True, True]
