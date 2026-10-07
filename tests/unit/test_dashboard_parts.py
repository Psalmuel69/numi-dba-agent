"""§10 operational dashboard: the read model's small pieces. Timeline lines
read as sentences, not raw JSON (found on first look at the live page), and
trend lines are bounded however many samples a server has."""

from __future__ import annotations

import datetime as dt

from numi.gateway.domain.dashboard import SERIES_POINTS, SERIES_WINDOW, _downsample, event_detail


def test_timeline_events_read_as_sentences():
    assert event_detail("RECOVERED", {"quiet_probes": 2}, 200) == "Quiet for 2 probes in a row"
    assert event_detail("MAINTENANCE_ITEM", {"item": "i2", "status": "done"}, 200) == "Item i2: done"
    assert (
        event_detail("MAINTENANCE_FINISHED", {"counts": {"failed": 1, "done": 1}}, 200) == "1 done, 1 failed"
    )
    assert (
        event_detail("ESCALATED", {"reason": "NO_AUTOMATIC_REMEDIATION"}, 200) == "No automatic remediation"
    )
    assert event_detail("ACTION_EXECUTED", {"unattended": True}, 200) == "Run by Numi with no approval needed"
    assert event_detail("ACTION_EXECUTED", {}, 200) == "Run after approval"
    diagnosed = {
        "status": "ok",
        "findings": ["Session 428 is idle in transaction."],
        "investigation_id": "inv_1",
    }
    assert event_detail("DIAGNOSED", diagnosed, 200) == "Finding: Session 428 is idle in transaction."
    planned = {
        "items": [
            {"action": "rebuild_index", "table": "churn_scratch"},
            {"action": "update_statistics", "table": "a"},
        ]
    }
    assert (
        event_detail("MAINTENANCE_PLANNED", planned, 200)
        == "rebuild index churn_scratch; update statistics a"
    )
    # Anything else keeps its summary/detail, or compact JSON as a last resort.
    assert event_detail("DETECTED", {"summary": "2 sessions blocked"}, 200) == "2 sessions blocked"
    assert event_detail("CUSTOM", {"a": 1}, 200) == '{"a": 1}'
    assert len(event_detail("DIAGNOSED", {"findings": ["x" * 500]}, 50)) == 50


def test_trend_lines_are_bounded_and_averaged():
    now = dt.datetime(2026, 10, 3, 12, 0, tzinfo=dt.UTC)
    start = now - SERIES_WINDOW
    values = [(start + dt.timedelta(seconds=30 * i), float(i % 4)) for i in range(720)]  # every 30 s
    points = _downsample(values, now)
    assert len(points) == SERIES_POINTS
    assert all(0 <= v <= 3 for _, v in points)
    assert points[0][0] < points[-1][0]
    assert _downsample([], now) == []


def test_breaker_trips_replay_the_gates_rule():
    from numi.gateway.domain.dashboard_report import breaker_trips

    t0 = dt.datetime(2026, 10, 1, 12, 0, tzinfo=dt.UTC)
    at = lambda minutes: t0 + dt.timedelta(minutes=minutes)  # noqa: E731

    # Two failures within the hour open it, until the first ages out.
    assert breaker_trips([at(0), at(30)], threshold=2, open_minutes=60) == [
        {"at": at(30).isoformat(), "until": at(60).isoformat()}
    ]
    # A failure while it is open extends that trip; it isn't a second one.
    assert breaker_trips([at(0), at(30), at(50)], threshold=2, open_minutes=60) == [
        {"at": at(30).isoformat(), "until": at(90).isoformat()}
    ]
    # Exactly an hour apart still counts, as in the gate (created_at >= now - window).
    assert len(breaker_trips([at(0), at(60)], threshold=2, open_minutes=60)) == 1
    # Too far apart never trips; after it closes, a new pair is a new trip.
    assert breaker_trips([at(0), at(61)], threshold=2, open_minutes=60) == []
    assert len(breaker_trips([at(0), at(30), at(200), at(210)], threshold=2, open_minutes=60)) == 2
    assert breaker_trips([at(0)], threshold=2, open_minutes=60) == []


def test_refusal_reasons_read_as_what_held_numi_back():
    from numi.gateway.domain.dashboard_report import reason_category

    code = "AUTONOMY_NOT_PERMITTED"
    assert reason_category(code, "Numi's circuit breaker for x is open: 2 of ...") == "Circuit breaker open"
    assert reason_category(code, "Numi has already acted on its own 3 times on x") == "Hourly limit reached"
    assert (
        reason_category(code, "Numi may only recommend 'database.kill_session' in development")
        == "Only allowed to recommend"
    )
    assert (
        reason_category(code, "Numi won't end session 79 on its own: its own re-check of blocking failed")
        == "Couldn't re-check the problem first"
    )
    assert (
        reason_category(code, "Numi won't end session 5 on its own: it is 'active', not idle")
        == "A safety check didn't pass"
    )
    assert reason_category(code, "") == "A safety check didn't pass"
    assert reason_category("CHANGE_TICKET_REQUIRED", "") == "Needs a change ticket"
    assert reason_category("SOMETHING_NEW", "") == "Something new"


def test_a_server_excluded_from_monitoring_is_listed_as_not_monitored_once_its_probes_stop():
    from types import SimpleNamespace

    from numi.gateway.domain.dashboard import _servers

    now = dt.datetime(2026, 10, 7, 2, 0, tzinfo=dt.UTC)

    def entry(server_id, monitor=None):
        return SimpleNamespace(
            id=server_id, environment="development", platform="mysql", criticality="low", monitor=monitor
        )

    state = SimpleNamespace(
        server_registry=SimpleNamespace(
            all=lambda: [entry("parked", False), entry("just-excluded", False), entry("watched")]
        )
    )
    task = SimpleNamespace(server_id="parked", kind="MAINTENANCE_DUE", priority="P4")
    latest = {
        "just-excluded": {"at": now - dt.timedelta(minutes=2), "values": {}},
        "watched": {"at": now - dt.timedelta(minutes=1), "values": {}},
    }
    servers, unmonitored = _servers(state, [task], latest, {}, now)
    assert [s["server_id"] for s in servers] == ["just-excluded", "watched"]  # still fresh, still shown
    assert [s["server_id"] for s in unmonitored] == ["parked"]  # not "Unknown"
