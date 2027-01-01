"""Missing 5-minute values of the last days: a sensor that is gone at the same time every day (M5) or drops out
again and again during the day (W2).

A time at which every sensor is missing is taken as a restart of Home Assistant, not as a dropout. Many inverters sleep
at night, so a gap of the solar sensor that reaches into the dark counts for neither.
"""
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

from .items import fine, finding, unknown

SLOT = timedelta(minutes=5)
SLOT_MINUTES = 5
DAY_MINUTES = 24 * 60
WINDOW_DAYS = 7
# A sensor with fewer days of values than this is not judged.
MIN_DAYS = 5
# M5: the same time of day is missing on this many days, for at least this many slots in a row.
DAILY_DAYS = 5
DAILY_SLOTS = 2
# W2: more dropouts than this within the window.
MAX_DROPS = 3
# The solar sensor sleeps from dusk to dawn: a gap that touches a dark hour or this many hours next to one does not count.
SLEEPING_KEY = 'solar'
TWILIGHT_HOURS = 2


@dataclass(frozen=True)
class Sensor:
    """The start times of the 5-minute slots in which a sensor had a value; ``key`` is its role."""
    key: str
    name: str
    slots: frozenset


def _runs(times):
    """Runs of consecutive slots of a sorted list, as lists."""
    runs = []
    for moment in times:
        if runs and moment - runs[-1][-1] == SLOT:
            runs[-1].append(moment)
        else:
            runs.append([moment])
    return runs


def _hour(moment):
    return moment.replace(minute=0, second=0, microsecond=0)


def _awake_gaps(missing, night_hours):
    """The missing slots without the gaps that reach into the dark or the hours next to it."""
    dusk = {hour + timedelta(hours=offset) for hour in night_hours
            for offset in range(-TWILIGHT_HOURS, TWILIGHT_HOURS + 1)}
    return [slot for run in _runs(missing) if not any(_hour(slot) in dusk for slot in run) for slot in run]


def _time_of_day(moment, zone):
    local = moment.astimezone(zone)
    return local.hour * 60 + local.minute


def _clock(minute):
    minute %= DAY_MINUTES
    return f'{minute // 60:02d}:{minute % 60:02d}'


def _daily_range(recurring):
    """``(start minute, slots)`` of the longest run of recurring times of day, which may wrap around midnight."""
    if len(recurring) * SLOT_MINUTES >= DAY_MINUTES:
        return 0, len(recurring)
    best = None
    for start in sorted(recurring):
        if (start - SLOT_MINUTES) % DAY_MINUTES in recurring:
            continue
        length = 1
        while (start + length * SLOT_MINUTES) % DAY_MINUTES in recurring:
            length += 1
        if best is None or length > best[1]:
            best = start, length
    return best


def _parts(start, minutes):
    """The gap within a day as ``[from, to]`` in minutes after midnight, two parts when it runs over midnight."""
    end = start + min(minutes, DAY_MINUTES)
    return [[start, end]] if end <= DAY_MINUTES else [[0, end - DAY_MINUTES], [start, DAY_MINUTES]]


def check_gaps(sensors, end, zone, night_hours=frozenset()):
    """M5 and W2. ``end`` is the end of the last complete slot, ``night_hours`` the full hours (UTC starts) in which
    the sun is down."""
    if not sensors:
        return [unknown('M5', 'no_sensors'), unknown('W2', 'no_sensors')]
    window = [end - SLOT * index for index in range(int(timedelta(days=WINDOW_DAYS) / SLOT), 0, -1)]
    first = {sensor.key: min((slot for slot in sensor.slots if window[0] <= slot < end), default=None)
             for sensor in sensors}
    judged = [sensor for sensor in sensors
              if first[sensor.key] is not None and end - first[sensor.key] >= timedelta(days=MIN_DAYS)]
    if not judged:
        reason = 'too_few_days' if any(sensor.slots for sensor in sensors) else 'no_statistics'
        return [unknown('M5', reason), unknown('W2', reason)]
    restarts = frozenset()
    if len(judged) > 1:
        restarts = frozenset(slot for slot in window
                             if all(slot not in sensor.slots for sensor in judged if first[sensor.key] <= slot))
    daily, drops = [], []
    for sensor in judged:
        expected = [slot for slot in window if slot >= first[sensor.key] and slot not in restarts]
        missing = [slot for slot in expected if slot not in sensor.slots]
        if sensor.key == SLEEPING_KEY:
            missing = _awake_gaps(missing, night_hours)
        seen = Counter(_time_of_day(slot, zone) for slot in expected)
        gone = Counter(_time_of_day(slot, zone) for slot in missing)
        recurring = {minute for minute, count in gone.items() if count >= DAILY_DAYS and seen[minute] >= DAILY_DAYS}
        longest = _daily_range(recurring) if recurring else None
        if longest and longest[1] >= DAILY_SLOTS:
            start, length = longest
            counts = sorted(gone[(start + index * SLOT_MINUTES) % DAY_MINUTES] for index in range(length))
            daily.append(finding('M5', 'gap_daily', f'gap:{sensor.key}:{_clock(start)[:2]}', subject=sensor.name,
                                 chart={'type': 'gap', 'parts': _parts(start, length * SLOT_MINUTES)},
                                 numbers={'sensor': sensor.key, 'start': _clock(start),
                                          'end': _clock(start + length * SLOT_MINUTES),
                                          'minutes': length * SLOT_MINUTES, 'days': counts[len(counts) // 2]}))
        daytime = [slot for slot in missing if _time_of_day(slot, zone) not in recurring
                   and _hour(slot) not in night_hours]
        runs = _runs(daytime)
        if len(runs) > MAX_DROPS:
            drops.append(finding('W2', 'drops', f'drops:{sensor.key}', subject=sensor.name,
                                 numbers={'sensor': sensor.key, 'count': len(runs),
                                          'minutes': len(daytime) * SLOT_MINUTES,
                                          'longest': max(len(run) for run in runs) * SLOT_MINUTES}))
    items = daily or [fine('M5', 'no_daily_gap', sensors=len(judged))]
    if drops:
        return items + drops
    return items + [fine('W2', 'no_drops', sensors=len(judged)) if len(judged) > 1 else unknown('W2', 'single_sensor')]
