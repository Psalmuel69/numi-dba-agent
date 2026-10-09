"""When a chat-scheduled maintenance run happens (numi.common.schedules):
pure date arithmetic shared by the Gateway and the Agent."""

from __future__ import annotations

import datetime as dt

from numi.common.schedules import (
    Cadence,
    current_occurrence,
    describe,
    finished,
    first_occurrences,
    next_occurrence,
    problems,
)

UTC = dt.UTC


def _at(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


def test_a_nightly_run_in_a_timezone_lands_at_the_right_utc_time():
    nightly = Cadence(kind="daily", time="02:00", timezone="Africa/Lagos")
    assert next_occurrence(nightly, _at("2026-10-08T20:00")) == _at("2026-10-09T01:00")
    runs = first_occurrences(nightly, _at("2026-10-08T20:00"), 3)
    assert runs == [_at("2026-10-09T01:00"), _at("2026-10-10T01:00"), _at("2026-10-11T01:00")]


def test_weekend_nights_run_on_saturday_and_sunday_only():
    weekends = Cadence(kind="weekly", time="23:00", timezone="UTC", days=("sat", "sun"))
    runs = first_occurrences(weekends, _at("2026-10-08T12:00"), 4)  # a Thursday
    assert [r.strftime("%a %d") for r in runs] == ["Sat 10", "Sun 11", "Sat 17", "Sun 18"]


def test_a_one_off_runs_once_and_then_is_finished():
    once = Cadence(kind="once", time="02:00", timezone="UTC", date="2026-10-09")
    assert next_occurrence(once, _at("2026-10-08T22:00")) == _at("2026-10-09T02:00")
    assert current_occurrence(once, _at("2026-10-09T02:30"), 60) == _at("2026-10-09T02:00")
    assert current_occurrence(once, _at("2026-10-09T03:00"), 60) is None
    assert not finished(once, _at("2026-10-09T02:30"), 60)
    assert finished(once, _at("2026-10-09T03:01"), 60)


def test_the_end_date_is_the_last_day_it_runs():
    two_weeks = Cadence(kind="daily", time="01:00", timezone="UTC", ends_on="2026-10-10")
    runs = first_occurrences(two_weeks, _at("2026-10-08T12:00"), 10)
    assert runs == [_at("2026-10-09T01:00"), _at("2026-10-10T01:00")]
    assert next_occurrence(two_weeks, _at("2026-10-10T02:00")) is None


def test_a_start_date_holds_runs_back_until_then():
    later = Cadence(kind="daily", time="01:00", timezone="UTC", starts_on="2026-10-12")
    assert next_occurrence(later, _at("2026-10-08T12:00")) == _at("2026-10-12T01:00")


def test_the_clock_change_keeps_the_local_time():
    """Europe/London leaves summer time on 25 Oct 2026: a 02:00 London run
    is 01:00 UTC before it and 02:00 UTC after it."""
    london = Cadence(kind="daily", time="02:00", timezone="Europe/London")
    assert next_occurrence(london, _at("2026-10-23T12:00")) == _at("2026-10-24T01:00")
    assert next_occurrence(london, _at("2026-10-25T12:00")) == _at("2026-10-26T02:00")


def test_what_is_wrong_is_said_in_words_a_dba_can_act_on():
    assert problems(Cadence(kind="daily", time="02:00")) == []
    assert any("time of day" in p for p in problems(Cadence(kind="daily", time="2am")))
    assert any("timezone" in p for p in problems(Cadence(kind="daily", time="02:00", timezone="Mars/Base")))
    assert any("which days" in p for p in problems(Cadence(kind="weekly", time="02:00")))
    assert any("date of the run" in p for p in problems(Cadence(kind="once", time="02:00")))
    reversed_dates = Cadence(kind="daily", time="02:00", starts_on="2026-10-10", ends_on="2026-10-01")
    assert any("before the start" in p for p in problems(reversed_dates))
    assert any("once, every day" in p for p in problems(Cadence(kind="hourly", time="02:00")))


def test_the_description_reads_like_a_sentence():
    assert describe(Cadence(kind="daily", time="02:00", timezone="Africa/Lagos", ends_on="2026-11-07")) == (
        "Every day at 02:00 Africa/Lagos, until Sat 7 Nov 2026"
    )
    assert describe(Cadence(kind="weekly", time="23:00", days=("sat", "sun"))) == (
        "Every Saturday and Sunday at 23:00 UTC"
    )
    weekdays = Cadence(kind="weekly", time="01:00", days=("mon", "tue", "wed", "thu", "fri"))
    assert describe(weekdays) == "Every weekday (Monday to Friday) at 01:00 UTC"
    assert describe(Cadence(kind="weekly", time="01:00", days=("mon", "wed", "fri"))) == (
        "Every Monday, Wednesday and Friday at 01:00 UTC"
    )
    assert (
        describe(Cadence(kind="once", time="02:00", date="2026-10-09"))
        == "Once, on Fri 9 Oct 2026 at 02:00 UTC"
    )


def test_a_cadence_round_trips_and_normalises_day_names():
    raw = {"kind": "WEEKLY", "time": "23:00", "days": ["Sunday", "saturday"], "timezone": "UTC"}
    cadence = Cadence.from_dict(raw)
    assert cadence.kind == "weekly" and cadence.days == ("sat", "sun")
    assert Cadence.from_dict(cadence.to_dict()) == cadence
