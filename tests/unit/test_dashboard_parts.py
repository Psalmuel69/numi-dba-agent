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
