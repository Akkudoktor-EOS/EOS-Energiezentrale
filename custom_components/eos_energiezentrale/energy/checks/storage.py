"""A storage or another device on the same meter as a solar system (M2).

A meter without direction counts everything that passes it: a storage that charges from the house adds its charging to
the yield of the day and gives it back after sunset, so that the yield is counted twice. A storage behind the modules
also gives energy in the dark, but its charging never passes the meter, and the days add up. The two are told apart by
what the meter shows: only a storage that charges from the house can push an hour above the entry.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta

from .items import INFO, finding
from .producers import day_values, entries, held, tolerance

# A day with a storage: at least this many dark hours with this much each, and this much together.
DARK_HOURS = 2
DARK_HOUR_KWH = .05
DARK_DAY_KWH = .2
# Single days do not count: at least this many of them within this many days.
CLUSTER_DAYS = 3
CLUSTER_SPAN = 14
# The charging counts as yield when there are this many days with a storage, and on them this many hours on this many
# days above the entry.
CHARGING_DAYS = 5
CHARGING_HOURS = 3
CHARGING_HOUR_DAYS = 2
# The storage charges on for a while after its last day in the dark; this many days after it may still count.
TAIL_DAYS = 7
# It is still there when its last day is at most this long ago.
RUNNING_DAYS = 14
# Days of the picture before and after the end of the storage, and as long as it is still there.
CHART_DAYS = 14
HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Storage:
    """What the meter of one system shows of a storage."""
    # Local days with yield in the dark, single ones left out.
    days: frozenset = frozenset()
    # Last day whose yields include the charging of the storage; None when the yields are right.
    until: date | None = None
    running: bool = False


def _evening_start(moment, night_hours):
    """Whether this is the first dark hour after sunset: it may hold the last light, booked late."""
    return moment - HOUR not in night_hours


def dark_days(hours, zone, night_hours):
    """The local days on which the meter gave energy in the dark."""
    dark = defaultdict(list)
    for start, value in hours.items():
        if value >= DARK_HOUR_KWH and start in night_hours and not _evening_start(start, night_hours):
            dark[start.astimezone(zone).date()].append(value)
    return {day for day, values in dark.items() if len(values) >= DARK_HOURS and sum(values) >= DARK_DAY_KWH}


def clustered(days):
    """The days that stand in a group, single ones are left out."""
    ordered, kept = sorted(days), set()
    for index in range(len(ordered) - CLUSTER_DAYS + 1):
        if (ordered[index + CLUSTER_DAYS - 1] - ordered[index]).days < CLUSTER_SPAN:
            kept.update(ordered[index:index + CLUSTER_DAYS])
    return frozenset(kept)


def find_storage(producers, planes, today, zone, night_hours):
    """``(items, {key: Storage})`` of all systems; ``planes`` is None when the entry could not be read."""
    entered_by = entries(producers, planes)[0] if planes else {}
    items, storages = [], {}
    for producer in producers:
        dark = clustered(day for day in dark_days(producer.hours, zone, night_hours) if day < today)
        storages[producer.key] = Storage(dark)
        entry = entered_by.get(producer.key)
        if len(dark) < CHARGING_DAYS or entry is None or entry.rated <= 0:
            continue
        limit = entry.limit + tolerance(producer.hours)
        over, highest = defaultdict(int), 0.
        for start, value in producer.hours.items():
            day = start.astimezone(zone).date()
            if day < today and value > limit and held(producer.hours, start, value):
                over[day] += 1
                if day in dark:
                    highest = max(highest, value)
        charging = [count for day, count in over.items() if day in dark]
        if len(charging) < CHARGING_HOUR_DAYS or sum(charging) < CHARGING_HOURS:
            continue
        last = max(dark)
        until = max([last, *(day for day in over if timedelta(0) < day - last <= timedelta(days=TAIL_DAYS))])
        running = (today - until).days <= RUNNING_DAYS
        if running:
            until = today - timedelta(days=1)
        storages[producer.key] = Storage(dark, until, running)
        first = today - timedelta(days=2 * CHART_DAYS) if running else until - timedelta(days=CHART_DAYS - 1)
        shown = [first + timedelta(days=index) for index in range(2 * CHART_DAYS)]
        chart = {'type': 'days', 'split': None if running else (until + timedelta(days=1)).isoformat(),
                 'values': day_values(producer.hours, zone, night_hours, [day for day in shown if day < today])}
        # ``entered_kw``: the entry of this meter alone; ``rated_kw`` may include entries nobody was matched with.
        numbers = {'days': len(dark), 'peak_kw': round(highest, 2), 'rated_kw': round(entry.rated, 2),
                   'entered_kw': round(entry.entered, 2)}
        if not running:
            numbers['until'] = until.isoformat()
        items.append(finding('M2', 'storage_on_meter' if running else 'storage_in_yield', f'storage:{producer.key}',
                             severity=INFO, subject=producer.name, chart=chart, numbers=numbers,
                             system=producer.key))
    return items, storages
