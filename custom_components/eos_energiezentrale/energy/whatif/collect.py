"""Turns the hourly statistics of the energy dashboard into a year of hours without gaps.

Home Assistant writes no row while a sensor is unavailable; the first row after that holds everything counted in
between. Short gaps are spread, days with longer ones or with impossible values are replaced by good days around them.
"""
from bisect import bisect_left
from datetime import datetime, time, timedelta, timezone
from itertools import groupby

from .year import Year, day_kind

FLOWS = ('imported', 'exported', 'solar', 'charged', 'discharged')
DAYS = 365
HOUR = timedelta(hours=1)
# A gap up to a day is spread evenly; a longer one with at least this much energy behind it makes its days unusable.
SPREAD_HOURS, NOTICEABLE = 24, 1.
# The consumption of an hour in kWh above this is a mistake of the measurement.
HIGHEST = 60.
# Meters that report late or count whole kWh leave hours below zero. A day counts while these add up to at most this share
# of its energy, at least so many kWh; each is taken from the hours up to NEAR before and after it.
SHIFTED_SHARE, SHIFTED_KWH, NEAR = .15, 1., 6
# At least this share of the days must have been measured, and at least so many days.
MEASURED_SHARE, MIN_DAYS = .75, 90


def spread(values):
    """``(values, unusable hours)`` of one counter: ``{hour (UTC): kWh}``."""
    result, unusable, before = dict(values), set(), None
    for hour in sorted(values):
        missing = 0 if before is None else round((hour - before) / HOUR) - 1
        if missing > 0:
            gap = [before + HOUR * step for step in range(1, missing + 2)]
            if missing <= SPREAD_HOURS:
                result.update(dict.fromkeys(gap, values[hour] / (missing + 1)))
            elif abs(values[hour]) >= NOTICEABLE:
                unusable.update(gap)
        before = hour
    return result, unusable


def settle(loads, moved):
    """The hourly consumption of a day without hours below zero; None when the meters do not fit each other. ``moved``:
    the energy of the day that came from the roof, the grid and the storage."""
    if sum(-value for value in loads if value < 0) > max(SHIFTED_KWH, SHIFTED_SHARE * moved):
        return None
    loads = list(loads)
    for index, value in enumerate(loads):
        if value >= 0:
            continue
        owed, loads[index] = -value, 0.
        for step in range(1, NEAR + 1):
            for other in (index - step, index + step):
                if 0 <= other < len(loads) and loads[other] > 0:
                    taken = min(owed, loads[other])
                    loads[other] -= taken
                    owed -= taken
    return loads


def local_days(now, zone):
    """``[(date, [hours in UTC])]`` of the last full days; the days of the clock change have 23 or 25 hours."""
    today = now.astimezone(zone).date()
    starts = [datetime.combine(today - timedelta(days=back), time(), zone).astimezone(timezone.utc)
              for back in range(DAYS, -1, -1)]
    return [(today - timedelta(days=DAYS - index),
             [first + HOUR * step for step in range(round((last - first) / HOUR))])
            for index, (first, last) in enumerate(zip(starts, starts[1:]))]


def stand_ins(rows):
    """``{index of a day without values: index of the good day that takes its place}``: the first half of a run of such
    days takes the good days before it, backwards, the second half those after it, so that a long run does not repeat
    one day again and again. At an end of the year, where one side lacks good days, the last one there is repeated."""
    good = [index for index, row in enumerate(rows) if row]
    result = {}
    for missing, run in groupby(range(len(rows)), key=lambda index: not rows[index]):
        if not missing:
            continue
        run = list(run)
        before = good[:bisect_left(good, run[0])][::-1]
        after = good[bisect_left(good, run[-1]):]
        for place, index in enumerate(run):
            if before and (place < (len(run) + 1) // 2 or not after):
                result[index] = before[min(place, len(before) - 1)]
            else:
                result[index] = after[min(len(run) - 1 - place, len(after) - 1)]
    return result


def build_year(flows, now, zone, market=None, market_value=None, lost=None):
    """``(Year, facts)`` of the counters ``{flow: [{hour: kWh}, ...]}``, one dictionary per counter.

    ``facts``: ``from`` and ``to`` (dates), ``days`` and how many of them were ``measured``. ``(None, facts)`` with too
    few days, then with ``mismatch``: mostly because the meters do not fit each other. ``market``: ``{hour: EUR/kWh}``.
    ``flows['roof']``, if given, is a part of the solar counters; its hours are kept in ``Year.roof``. ``lost``:
    ``{hour: kWh}`` that the systems could have given besides, kept in ``Year.lost``."""
    names = FLOWS + (('roof',) if 'roof' in flows else ())
    unusable, sums = set(), {}
    for flow in names:
        total = {}
        for counter in flows.get(flow, ()):
            values, bad = spread(counter)
            unusable |= bad
            for hour, kwh in values.items():
                total[hour] = total.get(hour, 0.) + kwh
        sums[flow] = total
    days, unfit = [], []
    for date, hours in local_days(now, zone):
        rows = []
        for hour in hours:
            if hour in unusable or hour not in sums['imported']:
                break
            imported, exported, solar, charged, discharged, *roof = (
                max(0., sums[flow].get(hour, 0.)) for flow in names)
            load = solar + imported - exported + discharged - charged
            if load > HIGHEST:
                break
            rows.append((load, solar, imported, exported, discharged, lost.get(hour, 0.) if lost else 0., *roof))
        else:
            loads = settle([row[0] for row in rows], sum(row[1] + row[2] + row[4] for row in rows))
            if loads is None:
                unfit.append(date)
            days.append((date, hours, loads and [(load, *row[1:]) for load, row in zip(loads, rows)]))
            continue
        days.append((date, hours, None))
    # The days since the meters began to count: those that do not fit each other and those lost for other reasons.
    begun = next((index for index, (_, hours, _) in enumerate(days) if any(hour in sums['imported'] for hour in hours)),
                 len(days))
    recorded = len(days) - begun
    lost = sum(rows is None for _, _, rows in days[begun:]) - len(unfit)
    while days and days[0][2] is None:
        del days[0]
    good = [index for index, (_, _, rows) in enumerate(days) if rows]
    facts = {'from': days[0][0] if days else None, 'to': days[-1][0] if days else None, 'days': len(days),
             'measured': len(good)}
    if len(good) < MIN_DAYS or len(good) < MEASURED_SHARE * len(days):
        # Waiting does not help while mostly the meters are wrong.
        gaps = len(days) >= MIN_DAYS and len(good) < MEASURED_SHARE * len(days)
        facts['mismatch'] = len(unfit) > lost and (gaps or len(unfit) > (1 - MEASURED_SHARE) * recorded)
        return None, facts
    local, columns, stamps, kinds = [], [], [], []
    taken = stand_ins([rows for _, _, rows in days])
    for index, (date, hours, rows) in enumerate(days):
        clocks = [hour.astimezone(zone).hour for hour in hours]
        if rows is None:
            _, stand_in, values = days[taken[index]]
            by_clock = {hour.astimezone(zone).hour: value for hour, value in zip(stand_in, values)}
            # The night of the clock change lacks an hour that another day may need: then the nearest one.
            rows = [by_clock.get(clock) or by_clock[min(by_clock, key=lambda other: (abs(other - clock), other))]
                    for clock in clocks]
        local.extend(((date.year, date.month), clock) for clock in clocks)
        kinds.extend([day_kind(date)] * len(clocks))
        columns.extend(rows)
        stamps.extend(hours)
    load, solar, imported, exported, discharged, missed, *roof = (tuple(column) for column in zip(*columns))
    return Year(tuple(local), load, solar, imported, exported, discharged, *priced(stamps, market, market_value),
                tuple(kinds), *(roof or (None,)), missed), facts


def priced(stamps, market, value):
    """The market price of every hour; a missing one is that of the day before, more than 1 % missing means none."""
    if not market or value is None:
        return None, None
    known = [market.get(hour, market.get(hour - timedelta(days=1))) for hour in stamps]
    missing = sum(price is None for price in known)
    if missing > len(known) / 100:
        return None, None
    for index, price in enumerate(known):
        if price is None:
            known[index] = known[index - 1] if index else next(other for other in known if other is not None)
    return tuple(known), value
