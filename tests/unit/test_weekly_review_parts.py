"""Stage 5 / M5.4: the weekly review's parts — backup lines, the Gateway's
rollup rules, commands and scheduling."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from numi.agent.autonomy.probes import MonitoredServer, ProbeResult
from numi.agent.autonomy.review import backup_line, schedule_weekly_review
from numi.gateway.domain.review import latest_feedback, open_incidents, rates, recurring

NOW = dt.datetime(2026, 9, 29, 12, 0, tzinfo=dt.UTC)
SQL_PROD = MonitoredServer("sql-prod", "sqlserver", "production", 120)
SQL_DEV = MonitoredServer("sql-dev", "sqlserver", "development", 120)
PG = MonitoredServer("pg", "postgresql", "development", 120)


def _read(rows, ok=True):
    return (NOW, ProbeResult("database.get_backup_status", ok, rows, message="" if ok else "timed out"))


def test_backup_lines_per_engine():
    fresh = {"database_name": "Sales", "type": "D", "backup_finish_date": "2026-09-29T02:00:00"}
    old = {"database_name": "Sales", "type": "D", "backup_finish_date": "2026-09-25T02:00:00"}
    log = {"database_name": "Sales", "type": "L", "backup_finish_date": "2026-09-29T11:00:00"}
    assert backup_line(SQL_PROD, _read([fresh, log]), NOW) == "last full backup 10.0 h ago (Sales)"
    assert backup_line(SQL_PROD, _read([old]), NOW).startswith("⚠️ last full backup 4.4 days ago")
    assert backup_line(SQL_DEV, _read([old]), NOW).startswith("last full backup")  # dev: no flag
    assert backup_line(SQL_PROD, _read([log]), NOW) == "⚠️ no full backup in the recent backup history"
    assert "no WAL archiving" in backup_line(PG, _read([{"archived_count": 0, "failed_count": 0}]), NOW)
    failing = {
        "archived_count": 10,
        "failed_count": 3,
        "last_archived_time": "2026-09-29T09:00:00+00:00",
        "last_failed_time": "2026-09-29T11:00:00+00:00",
    }
    assert backup_line(PG, _read([failing]), NOW).startswith(
        "⚠️ WAL archiving is failing; last WAL archived 3.0 h"
    )
    assert backup_line(PG, None, NOW) == "not read yet"
    assert backup_line(PG, _read([], ok=False), NOW) == "couldn't read it (timed out)"


def _incident(n, *, fingerprint="s:BLOCKING_CHAIN", state="RESOLVED", priority="P4", hours_ago=1, **kw):
    return SimpleNamespace(
        incident_id=f"inc_{n}",
        server_id="s",
        kind="BLOCKING_CHAIN",
        fingerprint=fingerprint,
        state=state,
        priority=priority,
        title=f"incident {n}",
        detected_at=NOW - dt.timedelta(hours=hours_ago),
        occurrences=1,
        approval_id=kw.get("approval_id"),
        false_positive=False,
    )


def test_recurring_needs_three_and_open_work_is_most_urgent_first():
    incidents = [_incident(n) for n in range(3)] + [_incident(9, fingerprint="s:OTHER")]
    [r] = recurring(incidents)
    assert r["count"] == 3 and r["resolved_by_numi"] == 3

    open_now = [
        _incident(1, priority="P4", hours_ago=10),
        _incident(2, priority="P1", hours_ago=1),
        _incident(3, priority="P4", hours_ago=20),
    ]
    items = open_incidents(open_now, NOW)["items"]
    assert [i["incident_id"] for i in items] == ["inc_2", "inc_3", "inc_1"]


def test_rates_and_the_latest_feedback_wins():
    events = [
        SimpleNamespace(incident_id="inc_0", event_type="DIAGNOSIS_FEEDBACK", payload={"verdict": "wrong"}),
        SimpleNamespace(incident_id="inc_0", event_type="DIAGNOSIS_FEEDBACK", payload={"verdict": "right"}),
        SimpleNamespace(incident_id="inc_1", event_type="DIAGNOSIS_FEEDBACK", payload={"verdict": "wrong"}),
    ]
    feedback = latest_feedback(events)
    assert feedback == {"inc_0": "right", "inc_1": "wrong"}
    incidents = [_incident(0), _incident(1, approval_id="appr_1"), _incident(2, fingerprint="s:X")]
    denials = [
        SimpleNamespace(error_code="POLICY_DENIED"),
        SimpleNamespace(error_code="AUTONOMY_NOT_PERMITTED"),
    ]
    r = rates(incidents, {"inc_0"}, feedback, executions=2, denials=denials)
    assert r["root_cause_accuracy"] == 0.5 and r["diagnoses_judged"] == 2
    assert r["escalation_rate"] == round(1 / 3, 3)
    assert r["human_intervention_rate"] == round(2 / 3, 3)  # escalated + approval card
    assert r["repeat_incident_rate"] == round(1 / 3, 3)  # 3 incidents, 2 fingerprints
    assert r["policy_violations"] == 1 and r["policy_violation_rate"] == 0.25  # 1 of 4 attempts


@pytest.mark.asyncio
async def test_the_weekly_job_is_only_scheduled_when_the_monitor_can_post():
    # A real AutonomyRuntime, not a stand-in: found live, the stand-in hid
    # an attribute the real class doesn't have and the Agent failed to boot.
    from numi.agent.autonomy.runtime import AutonomyRuntime
    from numi.common.config import Settings

    def runtime(**kw):
        # Never the developer's .env (found: a local MONITOR_ENABLED=true
        # turned the monitor on here).
        settings = Settings(_env_file=None, weekly_review_day="wed", weekly_review_hour_utc=9, **kw)
        return AutonomyRuntime(settings=settings, tool_client=None, notifier=None), settings

    assert schedule_weekly_review(*runtime(monitor_servers="", incident_slack_channel="C1")) is None
    no_channel = runtime(monitor_servers="s1", incident_slack_channel="", daily_report_slack_channel="")
    assert schedule_weekly_review(*no_channel) is None
    scheduler = schedule_weekly_review(*runtime(monitor_servers="s1", incident_slack_channel="C1"))
    assert scheduler is not None
    scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_the_weekly_job_runs_wednesdays_at_nine_utc():
    from numi.agent.autonomy.review import WEEKLY_REVIEW_JOB_ID
    from numi.common.config import Settings

    async def post():
        return None

    monitor = SimpleNamespace(enabled=True, post_weekly_review=post)
    settings = Settings(weekly_review_day="wed", weekly_review_hour_utc=9, incident_slack_channel="C1")
    scheduler = schedule_weekly_review(monitor, settings)
    try:
        job = scheduler.get_job(WEEKLY_REVIEW_JOB_ID)
        fire = job.trigger.get_next_fire_time(None, NOW)  # NOW is a Tuesday
        assert (fire.weekday(), fire.hour, fire.minute) == (2, 9, 0)
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_commands_route_to_the_review_and_to_feedback():
    from numi.agent.context_manager import ContextManager
    from numi.agent.llm.registry import LLMRegistry
    from numi.agent.orchestrator import AgentOrchestrator
    from numi.common.models.incident import IncidentView

    class _Client:
        def __init__(self):
            self.review_days = None
            self.events = []

        async def autonomy_review(self, *, days):
            self.review_days = days
            return {"window_days": days, "metrics": {}, "rates": {}}

        async def get_incident(self, incident_id):
            return IncidentView(
                incident_id=incident_id,
                server_id="s",
                kind="BLOCKING_CHAIN",
                title="Blocking chain on s",
                state="RESOLVED",
                diagnosis="An idle transaction held a lock.",
            )

        async def append_incident_event(self, incident_id, request):
            self.events.append((incident_id, request))

    client = _Client()
    orchestrator = AgentOrchestrator(LLMRegistry.for_testing(None), client, ContextManager())

    async def say(text):
        return await orchestrator.handle_message(
            channel="slack", channel_account_id="U1", conversation_id="c", channel_thread_id="", message=text
        )

    assert "Weekly review" in (await say("/review 30")).text
    assert client.review_days == 30
    await say("/review")
    assert client.review_days == 7

    reply = await say("/incident inc_1 diagnosis-wrong it was a missing index")
    assert "was wrong" in reply.text
    [(incident_id, request)] = client.events
    assert incident_id == "inc_1" and request.event_type == "DIAGNOSIS_FEEDBACK"
    assert request.payload == {"verdict": "wrong", "by": "U1", "note": "it was a missing index"}


@pytest.mark.asyncio
async def test_a_structured_provider_asks_its_text_model_for_proposals():
    from numi.agent.llm.base import StructuredLLMProvider

    seen = {}

    class _Provider(StructuredLLMProvider):
        async def _call_tool(self, **kwargs):  # pragma: no cover - not used here
            raise AssertionError

        async def _call_text(self, *, system, user):
            seen.update(system=system, user=user)
            return "• Something."

    provider = _Provider.__new__(_Provider)
    assert await provider.propose_playbook_improvements(review_data='{"playbooks": []}') == "• Something."
    assert "Policy question:" in seen["system"] and seen["user"] == '{"playbooks": []}'
