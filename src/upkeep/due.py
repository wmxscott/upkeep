"""When a tool is due under `up --auto`.

Day intervals are anchored to the first `schedule.at` time: a daily tool runs
once per day at or after that time, however late the machine wakes. Hour
intervals count from the last attempt, and a tick a little early still counts,
so a "12h" tool keeps up with ticks at 08:00 and 20:00 even when a run started
a few seconds after its tick. Every attempt counts, whatever its result, so a
broken tool is retried at its next slot rather than at every tick.

All datetimes here are naive local time.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from upkeep.config import Interval

EARLY_MAX = timedelta(minutes=30)


def _slot(day: date, at: time) -> datetime:
    return datetime.combine(day, at)


def _slot_day(moment: datetime, at: time) -> date:
    """The day whose slot `moment` falls in: before `at`, that is the previous day."""
    return (moment - timedelta(hours=at.hour, minutes=at.minute)).date()


def next_due(interval: Interval, last: datetime | None, now: datetime, at: time) -> datetime:
    """When the tool is next due; a time at or before `now` means it is due."""
    if interval.unit == "h":
        return now if last is None else last + timedelta(hours=interval.count)
    if last is None:
        return _slot(now.date(), at)
    return _slot(_slot_day(last, at) + timedelta(days=interval.count), at)


def early(interval: Interval) -> timedelta:
    """How long before an hour interval is up a tick may run the tool anyway."""
    if interval.unit != "h":
        return timedelta(0)
    return min(timedelta(hours=interval.count) / 4, EARLY_MAX)


def is_due(interval: Interval, last: datetime | None, now: datetime, at: time) -> bool:
    return next_due(interval, last, now, at) - early(interval) <= now
