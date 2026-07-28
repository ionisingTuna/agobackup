"""The friendly schedule picker must round-trip exactly.

If `from_cron(to_cron(x)) != x` the UI silently shows somebody a different
schedule from the one their backups actually run on.
"""

from __future__ import annotations

import pytest

from agobackup.schedule import (
    CUSTOM,
    DAILY,
    HOURLY,
    MANUAL,
    MONTHLY,
    WEEKLY,
    Schedule,
    from_cron,
    next_run_preview,
)


@pytest.mark.parametrize(
    "schedule,expected",
    [
        (Schedule(frequency=DAILY, hour=2, minute=0), "0 2 * * *"),
        (Schedule(frequency=DAILY, hour=23, minute=30), "30 23 * * *"),
        (Schedule(frequency=HOURLY, minute=15), "15 * * * *"),
        (Schedule(frequency=WEEKLY, hour=3, minute=5, weekday="sun"), "5 3 * * sun"),
        (Schedule(frequency=MONTHLY, hour=4, minute=0, day_of_month=15), "0 4 15 * *"),
        (Schedule(frequency=MANUAL), None),
    ],
)
def test_to_cron(schedule: Schedule, expected: str | None):
    assert schedule.to_cron() == expected


@pytest.mark.parametrize(
    "schedule",
    [
        Schedule(frequency=DAILY, hour=2, minute=0),
        Schedule(frequency=DAILY, hour=17, minute=45),
        Schedule(frequency=HOURLY, minute=10),
        Schedule(frequency=WEEKLY, hour=6, minute=30, weekday="fri"),
        Schedule(frequency=MONTHLY, hour=1, minute=0, day_of_month=28),
        Schedule(frequency=MANUAL),
    ],
)
def test_round_trip(schedule: Schedule):
    recovered = from_cron(schedule.to_cron())
    assert recovered.frequency == schedule.frequency
    if schedule.frequency != MANUAL:
        assert recovered.minute == schedule.minute
    if schedule.frequency in (DAILY, WEEKLY, MONTHLY):
        assert recovered.hour == schedule.hour
    if schedule.frequency == WEEKLY:
        assert recovered.weekday == schedule.weekday
    if schedule.frequency == MONTHLY:
        assert recovered.day_of_month == schedule.day_of_month


def test_weekdays_are_names_not_numbers():
    """APScheduler numbers weekdays from Monday, cron from Sunday.

    Names are unambiguous; a numeric weekday would silently run backups on
    the wrong day.
    """
    assert Schedule(frequency=WEEKLY, weekday="sun").to_cron().endswith("sun")


def test_handwritten_cron_is_preserved_not_rewritten():
    expression = "0 2 * * 1-5"
    recovered = from_cron(expression)
    assert recovered.frequency == CUSTOM
    assert recovered.to_cron() == expression


def test_unparseable_input_falls_back_to_custom():
    for expression in ("nonsense", "0 2 * *", "*/5 2 * * *"):
        assert from_cron(expression).frequency == CUSTOM


def test_blank_schedule_means_manual():
    assert from_cron(None).frequency == MANUAL
    assert from_cron("   ").frequency == MANUAL


def test_out_of_range_values_are_clamped_not_crashed():
    assert Schedule(frequency=DAILY, hour=99, minute=-5).to_cron() == "0 23 * * *"
    assert Schedule(frequency=MONTHLY, day_of_month=31).to_cron().split()[2] == "28"


def test_descriptions_avoid_jargon():
    for schedule in (
        Schedule(frequency=DAILY, hour=2),
        Schedule(frequency=WEEKLY, weekday="tue"),
        Schedule(frequency=MONTHLY, day_of_month=3),
        Schedule(frequency=HOURLY),
        Schedule(frequency=MANUAL),
    ):
        text = schedule.describe()
        assert "cron" not in text.lower()
        assert "*" not in text
        assert text[0].isupper() and text.endswith(".")


def test_next_run_preview_is_readable():
    text = next_run_preview("0 2 * * *", "America/Los_Angeles")
    assert text.startswith("Next run ")
    assert "*" not in text


def test_next_run_preview_reports_invalid_input_gently():
    text = next_run_preview("not a schedule", "UTC")
    assert "isn't valid" in text


def test_manual_schedule_has_no_next_run():
    assert next_run_preview(None, "UTC") == ""
