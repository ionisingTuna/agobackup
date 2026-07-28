"""Friendly schedules.

Nobody outside IT should have to know what ``0 2 * * *`` means. The UI asks
for a frequency and a time; this module converts that to and from the cron
expression APScheduler wants, so cron stays an implementation detail.

Weekdays are emitted as names (``sun``, ``mon``, …) on purpose. APScheduler
numbers weekdays from Monday, while standard cron numbers them from Sunday —
using names sidesteps a genuinely dangerous off-by-one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HOURLY = "hourly"
DAILY = "daily"
WEEKLY = "weekly"
MONTHLY = "monthly"
CUSTOM = "custom"
MANUAL = "manual"

FREQUENCIES = [
    (DAILY, "Every day"),
    (WEEKLY, "Every week"),
    (MONTHLY, "Every month"),
    (HOURLY, "Every hour"),
    (MANUAL, "Only when I click Run now"),
    (CUSTOM, "Custom schedule"),
]

WEEKDAYS = [
    ("mon", "Monday"),
    ("tue", "Tuesday"),
    ("wed", "Wednesday"),
    ("thu", "Thursday"),
    ("fri", "Friday"),
    ("sat", "Saturday"),
    ("sun", "Sunday"),
]
WEEKDAY_NAMES = dict(WEEKDAYS)

#: Offered first in the timezone picker; the full list follows.
COMMON_TIMEZONES = [
    "America/Los_Angeles",
    "America/Denver",
    "America/Phoenix",
    "America/Chicago",
    "America/New_York",
    "America/Anchorage",
    "Pacific/Honolulu",
    "UTC",
    "Europe/London",
    "Europe/Berlin",
    "Australia/Sydney",
]


@dataclass(frozen=True, slots=True)
class Schedule:
    """A schedule as a person would describe it."""

    frequency: str = DAILY
    hour: int = 2
    minute: int = 0
    weekday: str = "mon"
    day_of_month: int = 1
    #: Only meaningful when frequency == CUSTOM.
    expression: str = ""

    def to_cron(self) -> str | None:
        """Cron expression for APScheduler, or None for manual-only plans."""
        minute = _clamp(self.minute, 0, 59)
        hour = _clamp(self.hour, 0, 23)

        if self.frequency == MANUAL:
            return None
        if self.frequency == HOURLY:
            return f"{minute} * * * *"
        if self.frequency == DAILY:
            return f"{minute} {hour} * * *"
        if self.frequency == WEEKLY:
            weekday = self.weekday if self.weekday in WEEKDAY_NAMES else "mon"
            return f"{minute} {hour} * * {weekday}"
        if self.frequency == MONTHLY:
            day = _clamp(self.day_of_month, 1, 28)
            return f"{minute} {hour} {day} * *"
        return self.expression.strip() or None

    def describe(self) -> str:
        """Plain English, shown under the picker."""
        if self.frequency == MANUAL:
            return "No automatic schedule — this plan only runs when you click Run now."
        clock = f"{_clamp(self.hour, 0, 23):02d}:{_clamp(self.minute, 0, 59):02d}"
        if self.frequency == HOURLY:
            return f"Every hour, at {_clamp(self.minute, 0, 59)} minutes past the hour."
        if self.frequency == DAILY:
            return f"Every day at {clock}."
        if self.frequency == WEEKLY:
            return f"Every {WEEKDAY_NAMES.get(self.weekday, 'Monday')} at {clock}."
        if self.frequency == MONTHLY:
            return f"On day {_clamp(self.day_of_month, 1, 28)} of every month at {clock}."
        return f"Custom schedule: {self.expression}"


def _clamp(value: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return low


def from_cron(expression: str | None) -> Schedule:
    """Recover the friendly schedule a cron expression came from.

    Anything this can't recognise round-trips as a custom schedule, so an
    expression typed by hand is never silently rewritten.
    """
    if not expression or not expression.strip():
        return Schedule(frequency=MANUAL)

    parts = expression.split()
    if len(parts) != 5:
        return Schedule(frequency=CUSTOM, expression=expression)

    minute, hour, dom, month, dow = parts
    if month != "*":
        return Schedule(frequency=CUSTOM, expression=expression)

    if not minute.isdigit():
        return Schedule(frequency=CUSTOM, expression=expression)

    # Every hour: a fixed minute, wildcard everything else.
    if hour == "*" and dom == "*" and dow == "*":
        return Schedule(frequency=HOURLY, minute=int(minute))

    if not hour.isdigit():
        return Schedule(frequency=CUSTOM, expression=expression)

    if dom == "*" and dow == "*":
        return Schedule(frequency=DAILY, hour=int(hour), minute=int(minute))

    if dom == "*" and dow.lower() in WEEKDAY_NAMES:
        return Schedule(
            frequency=WEEKLY, hour=int(hour), minute=int(minute), weekday=dow.lower()
        )

    if dom.isdigit() and dow == "*":
        return Schedule(
            frequency=MONTHLY, hour=int(hour), minute=int(minute), day_of_month=int(dom)
        )

    return Schedule(frequency=CUSTOM, expression=expression)


def timezone_choices(preferred: str | None = None) -> tuple[list[str], list[str]]:
    """(common, everything else) for a grouped timezone picker."""
    from zoneinfo import available_timezones

    common = list(COMMON_TIMEZONES)
    if preferred and preferred not in common:
        common.insert(0, preferred)
    rest = sorted(zone for zone in available_timezones() if zone not in set(common))
    return common, rest


def resolve_timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def next_run_preview(cron: str | None, timezone_name: str) -> str:
    """"Next run Tue 28 Jul at 02:00" — reassurance that the picker worked."""
    if not cron:
        return ""
    from apscheduler.triggers.cron import CronTrigger

    tz = resolve_timezone(timezone_name)
    try:
        trigger = CronTrigger.from_crontab(cron, timezone=tz)
    except ValueError as exc:
        return f"That schedule isn't valid: {exc}"
    upcoming = trigger.get_next_fire_time(None, datetime.now(tz))
    if upcoming is None:
        return "That schedule will never run."
    return f"Next run {upcoming:%A %d %B} at {upcoming:%H:%M}"
