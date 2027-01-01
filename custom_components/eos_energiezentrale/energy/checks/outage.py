"""A system that yields nothing any more (S1): a fuse, the inverter or a plug.

This needs no other system. A day gave nothing when the system yielded at most 2 % of its daily mean of the 60 days
before; a day without any value counts too when Home Assistant recorded something else that day. A day on which it
recorded nothing at all says nothing either way. In the months with snow it takes ten days of nothing, otherwise
three.
"""
from datetime import timedelta

from .items import WARNING, fine, finding, unknown
from .producers import daily, fed_nothing, grid_by_day, split_days

SILENT_DAYS = 3
SNOW_DAYS = 10
SNOW_MONTHS = (11, 12, 1, 2, 3)
SOUTHERN_SNOW_MONTHS = (5, 6, 7, 8, 9)
NOTHING = .02
BASE_DAYS = 60
MIN_BASE_DAYS = 14
# A system that hardly ever yields anything has nothing to fall from.
MIN_USUAL_KWH = .1
# The picture shows this many days before and after it stopped.
CHART_DAYS = 14
ONE_DAY = timedelta(days=1)


def _days(first, last):
    return [first + timedelta(days=index) for index in range((last - first).days)]


def stopped_since(values, recorded, today, snow_months):
    """``(first day, daily mean before)`` when a system gave nothing up to yesterday, None when it did or not for long
    enough yet, ``()`` when it has given nothing for so long that its usual yield is not known any more.

    How many days it takes depends on the month in which it began: ten when snow may lie on it, otherwise three."""
    most = max(values.values(), default=0.)
    found, known, compared, enough = None, 0, False, False
    since, oldest = today, min(values, default=today)
    while since > oldest:
        since -= ONE_DAY
        if since not in values and since not in recorded:
            continue
        # No day without yield can give more than this: the days further back cannot belong to it.
        if values.get(since, 0.) > NOTHING * most:
            break
        known += 1
        if known < (SNOW_DAYS if since.month in snow_months else SILENT_DAYS):
            continue
        enough = True
        before = [values[day] for day in _days(since - timedelta(days=BASE_DAYS), since) if day in values]
        # Only days with yield tell what is usual: the later days of the silence itself must not move its beginning.
        compared = sum(value > NOTHING * most for value in before) >= MIN_BASE_DAYS
        if not compared:
            continue
        usual = sum(before) / len(before)
        # A system that gives again today is back already.
        if usual >= MIN_USUAL_KWH and all(values.get(day, 0.) <= NOTHING * usual for day in _days(since, today + ONE_DAY)):
            found = since, usual
    return () if found is None and enough and not compared else found


def _chart(producer, since, today, zone, night_hours):
    split = split_days(producer.hours, zone, night_hours)
    days = _days(since - timedelta(days=CHART_DAYS), min(since + timedelta(days=CHART_DAYS), today))
    return {'type': 'days', 'split': since.isoformat(),
            'values': [[day.isoformat(), *(round(value, 2) for value in split.get(day, (0., 0.)))] for day in days]}


def check_outages(producers, today, zone, latitude=None, grid=None, recorded=frozenset(), night_hours=frozenset(),
                  judged=None):
    """S1 for every system; ``grid`` is the hourly grid power in W (positive while drawing), ``recorded`` the local days
    Home Assistant recorded anything of the plant. The keys of the systems looked at are added to ``judged``."""
    if not producers:
        return [unknown('S1', 'no_producers')]
    snow_months = SOUTHERN_SNOW_MONTHS if latitude is not None and latitude < 0 else SNOW_MONTHS
    series = {producer.key: {day: value for day, value in daily(producer.hours, zone).items() if day <= today}
              for producer in producers}
    by_day = grid_by_day(grid or {}, zone)
    items, looked_at, left_out = [], [], []
    for producer in producers:
        values = series[producer.key]
        lately = _days(today - timedelta(days=SILENT_DAYS), today)
        if (sum(day < lately[0] for day in values) < MIN_BASE_DAYS
                or not any(day in values or day in recorded for day in lately)):
            continue
        found = stopped_since(values, recorded, today, snow_months)
        if found == ():
            left_out.append(unknown('S1', 'long_silent', producer.name, system=producer.key))
            continue
        looked_at.append(producer.key)
        if found is None:
            continue
        since, usual = found
        run = _days(since, today)
        snow = since.month in snow_months and today.month in snow_months
        # In winter there is no surplus to throttle; a system that yields nothing is worth a look in any case.
        curtailed = today.month not in snow_months and fed_nothing(by_day, series, run, min(len(run), 7))
        numbers = {'since': since.isoformat(), 'before_kwh': round(usual, 1)}
        numbers.update({flag: True for flag, applies in (('silent', not any(day in values for day in run)),
                                                         ('snow', snow), ('curtailed', curtailed)) if applies})
        items.append(finding('S1', 'no_yield', f'stopped:{producer.key}:{since.isoformat()}',
                             severity=WARNING, subject=producer.name,
                             chart=_chart(producer, since, today, zone, night_hours), numbers=numbers,
                             system=producer.key))
    if judged is not None:
        judged.update(looked_at)
    if items or left_out:
        return items + left_out
    if not looked_at:
        return [unknown('S1', 'too_few_days')]
    return [fine('S1', 'yielding', producers=len(looked_at))]
