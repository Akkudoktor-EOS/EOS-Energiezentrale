"""The nights: the consumption that runs all the time (G1, with D1 in money) and grid draw despite a charged battery
(A13, with D23 in money). Power values are hourly means in W; the battery is positive while charging.

What runs all the time is even. Nights that jump around, as with electric heating in the consumption of the house, say
nothing about it, so neither a change nor a saving is read from them."""
from datetime import timedelta
from statistics import mean, median

from ..sdk.nights import LEAST_BASE_W, SOUTHERN_WARM_MONTHS, WARM_MONTHS
from .items import MONEY_SPREAD, Tip, WARNING, fine, finding, money, unknown

# G1: the lowest hour between midnight and five o'clock; the last week against the four weeks before and, if they have
# enough nights, also against the four weeks before those: a house that was empty for some weeks only comes back.
NIGHT_HOURS = range(0, 5)
RECENT_NIGHTS = 7
EARLIER_NIGHTS = 28
MIN_RECENT = 4
MIN_EARLIER = 14
RISE_W = 50.
RISE_RATIO = 1.2
# All but this many of the recent nights must be high as well, one busy week of a few nights is not a change.
QUIET_NIGHTS = 2
# Hours in which the battery charges are left out: the conversion losses blur a computed house consumption.
CHARGE_W = 100.
# The months in which a higher consumption may well be the start of the heating season, north and south of the equator.
HEATING_MONTHS = (10, 11)
SOUTHERN_HEATING_MONTHS = (4, 5)
# Nights are even when at least half of them lie this close to their median: 40 W, or 10 percent up to 60 W.
EVEN_W = 40.
EVEN_SHARE = .1
EVEN_LIMIT_W = 60.
# D1: what this much less consumption around the clock saves in a year. What runs all the time is read from the
# quietest nights in a row of the last three months, so that weeks of electric heating do not count as it.
SAVING_W = 50.
BASE_NIGHTS = 14
MIN_BASE_NIGHTS = 10
BASE_PERIOD = 90
MIN_BASE_W = 100.
# In the season of heating even the quietest nights contain a heat pump. Then the quietest nights of the last warm months
# count, while they are clearly lower; next to nothing in them is a broken sensor.
YEAR_NIGHTS = 365
# The page lets the person choose a saving from 10 W up to this many watts.
SLIDER_MAX_W = 200.
# Only the part of a saving that would have come from the grid is money; it needs a month of hours.
SHARE_HOURS = 30 * 24

# A13: hours of the night in which the battery clearly discharges, is above its reserve and below its limit.
# A faulty zero export draws a small power all the time; much more is a discharge limit set by a plan or the inverter.
EVENING_HOUR = 22
MORNING_HOUR = 6
DISCHARGE_W = 100.
LIMIT_SHARE = .9
SOC_MARGIN = 5.
NIGHTS = 7
MIN_NIGHTS = 4
NIGHT_MIN_HOURS = 2
TOTAL_MIN_HOURS = 10
IMPORT_W = 50.
IMPORT_LIMIT_W = 300.
# A quarter of the hours may be free of import, not more: the draw must be permanent.
ALWAYS_W = 30.
# The picture of the finding shows this many nights.
CHART_NIGHTS = 14
# D23 needs this many days of history; the yearly value comes from the nights of this period.
TIP_DAYS = 30


def grid_share(grid, total):
    """The share of the consumption ``total`` that came from the grid, None with less than a month of hours."""
    hours = [hour for hour, value in total.items() if value > 0 and hour in grid]
    if len(hours) < SHARE_HOURS:
        return None
    return sum(min(max(grid[hour], 0.), total[hour]) for hour in hours) / sum(total[hour] for hour in hours)


def night_minima(house, battery, zone, last):
    """``{day: lowest hourly mean between 0 and 5 o'clock without charging}`` for the nights up to ``last``, and
    the days whose night hours all had the battery charging."""
    nights, charging = {}, set()
    for start, value in house.items():
        local = start.astimezone(zone)
        if local.hour in NIGHT_HOURS and local.date() <= last and value >= 0:
            if battery.get(start, 0.) > CHARGE_W:
                charging.add(local.date())
            else:
                nights[local.date()] = min(value, nights.get(local.date(), value))
    return nights, charging - set(nights)


def _values(nights, last, offset, count):
    return [nights[day] for day in (last - timedelta(days=offset + i) for i in range(count)) if day in nights]


def _even(values):
    """Whether at least half of the nights lie close to their median."""
    middle = median(values)
    close = max(EVEN_W, min(EVEN_SHARE * middle, EVEN_LIMIT_W))
    return 2 * sum(abs(value - middle) <= close for value in values) >= len(values)


def _quietest(nights, last, period):
    """``[(day, lowest W)]`` of the quietest ``BASE_NIGHTS`` nights in a row of the last ``period`` days, newest first; all of
    them when there are fewer."""
    found = [(day, nights[day]) for day in (last - timedelta(days=i) for i in range(period)) if day in nights]
    windows = (found[start:start + BASE_NIGHTS] for start in range(len(found) - BASE_NIGHTS + 1))
    return min(windows, key=lambda window: median(value for _, value in window), default=found)


def _usable(base):
    return len(base) >= MIN_BASE_NIGHTS and _even([value for _, value in base])


def always_running(nights, last, south=False):
    """``(nights, unmeasured)``: the nights that show what runs all the time. ``unmeasured``: they are from the season of
    heating and there are no warm months to tell the heating apart."""
    recent = _quietest(nights, last, BASE_PERIOD)
    months = SOUTHERN_WARM_MONTHS if south else WARM_MONTHS
    if not recent or sorted(day for day, _ in recent)[len(recent) // 2].month in months:
        return recent, False
    warm = _quietest({day: value for day, value in nights.items() if day.month in months}, last, YEAR_NIGHTS)
    if not _usable(warm) or (low := median(value for _, value in warm)) < LEAST_BASE_W:
        return recent, True
    higher = not _usable(recent) or _above(median(value for _, value in recent), low)
    return (warm, False) if higher else (recent, False)


def heating_now(nights, last, base_w, south=False):
    """What runs at night in the last two weeks, in W, when it is the season of heating and clearly more than ``base_w``;
    else None. The quietest nights of the last months would be far behind in autumn."""
    values = _values(nights, last, 0, BASE_NIGHTS)
    if last.month in (SOUTHERN_WARM_MONTHS if south else WARM_MONTHS) or len(values) < MIN_RECENT:
        return None
    return median(values) if _above(median(values), base_w) else None


def _last_night(now, zone):
    """The day of the last night that is over."""
    local = now.astimezone(zone)
    return local.date() if local.hour >= NIGHT_HOURS.stop else local.date() - timedelta(days=1)


def _above(value, usual):
    return value - usual >= RISE_W and value >= usual * RISE_RATIO


def _risen(recent, usual):
    """Whether the recent nights stand clearly above ``usual``: their median and all but a few of them."""
    high = sum(value >= min(usual + RISE_W, usual * RISE_RATIO) for value in recent)
    return _above(median(recent), usual) and high >= len(recent) - QUIET_NIGHTS


def _blocked_by_charging(charging, last, days):
    return sum(last - timedelta(days=i) in charging for i in range(days)) > days // 3


def check_baseload(house, battery, now, zone, price, share, heating_south=False):
    """G1 and D1: ``(items, tips)``; ``share`` is the part of the consumption that comes from the grid."""
    if not house:
        return [unknown('G1', 'no_house')], []
    local = now.astimezone(zone)
    last = _last_night(now, zone)
    nights, charging = night_minima(house, battery, zone, last)
    tips = []
    base = [value for _, value in always_running(nights, last, heating_south)[0]]
    if len(base) >= MIN_BASE_NIGHTS and median(base) >= MIN_BASE_W and _even(base):
        saved = SAVING_W * 8.76
        numbers = {'watts': round(SAVING_W), 'base_w': round(median(base), -1), 'kwh': round(saved),
                   'nights': len(base)}
        if price is None or share is None:
            tips.append(Tip('standby', numbers))
        elif eur := money(saved * share, price):
            tips.append(Tip('standby', {**numbers, **eur, 'share': round(share, 2),
                                        'price_ct': round(price * 100, 1)}))
    recent = _values(nights, last, 0, RECENT_NIGHTS)
    earlier = _values(nights, last, RECENT_NIGHTS, EARLIER_NIGHTS)
    if len(recent) < MIN_RECENT or len(earlier) < MIN_EARLIER:
        blocked = _blocked_by_charging(charging, last, RECENT_NIGHTS + EARLIER_NIGHTS)
        return [unknown('G1', 'charging_at_night' if blocked else 'too_few_nights')], tips
    if not (_even(recent) and _even(earlier)):
        return [unknown('G1', 'fluctuating')], tips
    now_w, before_w = median(recent), median(earlier)
    older = _values(nights, last, RECENT_NIGHTS + EARLIER_NIGHTS, EARLIER_NIGHTS)
    usual = [before_w, median(older)] if len(older) >= MIN_EARLIER else [before_w]
    if all(_risen(recent, value) for value in usual):
        return [finding('G1', 'baseload_up', f'baseload:{round((now_w - before_w) / 100)}',
                        chart={'type': 'compare', 'unit': 'W', 'entered': round(before_w), 'measured': round(now_w)},
                        numbers={'now_w': round(now_w, -1), 'before_w': round(before_w, -1),
                                 'delta_w': round(now_w - before_w, -1),
                                 'heating': local.month in (SOUTHERN_HEATING_MONTHS if heating_south
                                                            else HEATING_MONTHS)})], tips
    return [fine('G1', 'baseload_ok', watts=round(now_w, -1))], tips


def _day_profile(house, zone, days):
    """A usual day of these days: the median of each local hour in W, None for an hour without values."""
    hours = {}
    for start, value in house.items():
        local = start.astimezone(zone)
        if local.date() in days and value >= 0:
            hours.setdefault(local.hour, []).append(value)
    return [round(median(hours[hour])) if hour in hours else None for hour in range(24)]


def standby_potential(house, battery, now, zone, price, share, heating_south=False, heat_metered=False):
    """What could be saved around the clock, as the page shows it: always a state, not only a tip.

    ``heat_metered``: the heating has its own sensor, so ``house`` is without it. ``tip`` with everything the page
    needs to work out other savings, ``little`` when there is hardly anything to get because little runs at all
    (``why`` ``base``) or little of it comes from the grid (``money``), or ``unknown`` with the reason."""
    if not house:
        return {'state': 'unknown', 'reason': 'no_house'}
    last = _last_night(now, zone)
    nights, charging = night_minima(house, battery, zone, last)
    base, unmeasured = always_running(nights, last, heating_south)
    if len(base) < MIN_BASE_NIGHTS:
        blocked = _blocked_by_charging(charging, last, RECENT_NIGHTS + EARLIER_NIGHTS)
        return {'state': 'unknown', 'reason': 'charging_at_night' if blocked else 'too_few_nights'}
    values = [value for _, value in base]
    if not _even(values):
        return {'state': 'unknown', 'reason': 'fluctuating'}
    middle = median(values)
    days = {day for day, _ in base}
    now_w = None if heat_metered else heating_now(nights, last, middle, heating_south)
    result = {'state': 'little', 'base_w': round(middle, -1), 'nights': len(base), 'from': min(days).isoformat(),
              'to': max(days).isoformat(), 'day': _day_profile(house, zone, days),
              'now_w': None if now_w is None else round(now_w, -1),
              'may_include_heating': unmeasured and not heat_metered}
    if middle < MIN_BASE_W:
        return {**result, 'why': 'base'}
    if price is not None and share is not None and not money(SAVING_W * 8.76 * share, price):
        return {**result, 'why': 'money'}
    return {**result, 'state': 'tip', 'watts': round(SAVING_W), 'max_w': int(min(SLIDER_MAX_W, middle) // 10 * 10),
            'share': share, 'price': price, 'spread': MONEY_SPREAD}


def _import_hours(grid, battery, soc, zone, min_soc, max_discharge):
    """``{night (day of its evening): [grid import W per qualifying hour]}``."""
    nights = {}
    for start, power in battery.items():
        local = start.astimezone(zone)
        if MORNING_HOUR <= local.hour < EVENING_HOUR or start not in grid or start not in soc:
            continue
        discharge = -power
        if (discharge < DISCHARGE_W or max_discharge and discharge > LIMIT_SHARE * max_discharge
                or soc[start] < (min_soc or 0.) + SOC_MARGIN):
            continue
        nights.setdefault((local - timedelta(hours=12)).date(), []).append(max(0., grid[start]))
    return nights


def check_battery_import(grid, battery, soc, now, zone, min_soc, max_discharge, price):
    """A13 and D23: ``(items, tips)``."""
    for values, reason in ((battery, 'no_battery'), (soc, 'no_soc'), (grid, 'no_grid')):
        if not values:
            return [unknown('A13', reason)], []
    nights = _import_hours(grid, battery, soc, zone, min_soc, max_discharge)
    local = now.astimezone(zone)
    # The night that ended this morning is the one of yesterday evening.
    last = (local - timedelta(hours=12)).date()
    if local.hour < MORNING_HOUR:
        last -= timedelta(days=1)
    recent = [nights[day] for day in (last - timedelta(days=i) for i in range(NIGHTS))
              if len(nights.get(day, ())) >= NIGHT_MIN_HOURS]
    hours = sorted(value for values in recent for value in values)
    if len(recent) < MIN_NIGHTS or len(hours) < TOTAL_MIN_HOURS:
        return [unknown('A13', 'too_few_nights')], []
    typical = median(hours)
    if typical <= IMPORT_W or hours[len(hours) // 4] <= ALWAYS_W:
        return [fine('A13', 'no_standby_import', watts=round(typical, -1))], []
    if typical > IMPORT_LIMIT_W:
        return [unknown('A13', 'discharge_limited')], []
    tips = []
    history = [start for start in grid if start in battery]
    if history and now - min(history) >= timedelta(days=TIP_DAYS):
        counted = [len(nights.get(last - timedelta(days=i), ())) for i in range(TIP_DAYS)]
        kwh = typical * sum(counted) / TIP_DAYS * 365 / 1000
        eur = money(kwh, price)
        numbers = {'watts': round(typical, -1), 'kwh': round(kwh), 'days': TIP_DAYS}
        if price is None:
            tips.append(Tip('battery_import', numbers))
        elif eur:
            tips.append(Tip('battery_import', {**numbers, **eur, 'price_ct': round(price * 100, 1)}))
    shown = [last - timedelta(days=i) for i in reversed(range(CHART_NIGHTS))]
    chart = {'type': 'nights', 'values': [
        [day.isoformat(), round(mean(nights[day])) if len(nights.get(day, ())) >= NIGHT_MIN_HOURS else None]
        for day in shown]}
    item = finding('A13', 'standby_import', f'standby:{round(typical / 100)}', severity=WARNING, chart=chart,
                   numbers={'watts': round(typical, -1), 'nights': len(recent), 'hours': len(hours)})
    return [item], tips
