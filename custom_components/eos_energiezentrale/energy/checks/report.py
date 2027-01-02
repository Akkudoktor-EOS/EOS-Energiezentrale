"""All checks of the plant over one set of data, and what the page shows of it besides: the yield of each system by
month and what could be saved around the clock."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo

from .curtailed import check_curtailed
from .gaps import check_gaps
from .items import FINDING, UNKNOWN, WARNING, fine, finding, unknown
from .meters import CHECK as METERS, check_meters
from .nights import check_baseload, check_battery_import, grid_share, standby_potential
from .outage import check_outages
from .producers import check_jumps, check_peaks, daily
from .storage import find_storage

# The checks in the order the page shows them.
CHECKS = ('M1', 'M2', 'M5', 'W2', 'S1', 'S5', 'M9', 'D13', 'G1', 'A13', METERS)
# The months of yield the card of a system shows, the running one last.
MONTHS = 12
# Findings of the measurement check that make the night checks meaningless until they are fixed.
BROKEN_MEASUREMENTS = frozenset({'grid_sign', 'battery_sign', 'unit_scale', 'swapped', 'house_negative'})
MEASUREMENT_PEAKS = frozenset({'pv_peak_high', 'pv_peak_low'})


@dataclass(frozen=True)
class Data:
    """Everything the checks look at. Missing parts stay empty or None; the check then says why it cannot run."""
    now: datetime
    zone: tzinfo
    # 5-minute slots of the configured sensors (``gaps.Sensor``) up to ``slot_end``, and the dark hours.
    sensors: tuple = ()
    slot_end: datetime | None = None
    night_hours: frozenset = frozenset()
    # The systems with their own energy sensor (``producers.Producer``) and the entered planes (None: unreadable).
    producers: tuple = ()
    planes: tuple | None = None
    # ``{producer key: {first day of a month: kWh}}`` for the cards; a system without them shows the hours it has.
    months: dict = field(default_factory=dict)
    # Degrees north, for the season of the comparison of the systems; None leaves the season out.
    latitude: float | None = None
    # Hourly means in W, keyed by the UTC start of the hour; ``total`` is the whole consumption of the house with car
    # and heating, ``house`` without them.
    house: dict = field(default_factory=dict)
    total: dict = field(default_factory=dict)
    grid: dict = field(default_factory=dict)
    battery: dict = field(default_factory=dict)
    soc: dict = field(default_factory=dict)
    min_soc: float | None = None
    max_discharge_w: float | None = None
    # The result of the measurement check as a plain dict, None before its first run.
    measurement: dict | None = None
    # Price of a kWh from the grid in EUR, None without one.
    price: float | None = None
    # The heating has its own sensor, so ``house`` is without it.
    heat_metered: bool = False
    # What the yearly calculation found out about curtailing, None before the first one.
    curtailed: dict | None = None
    # The energy meters of EOS (``meters.check_meters``), None before they were looked at.
    meters: dict | None = None


@dataclass(frozen=True)
class PlantReport:
    items: list
    tips: list
    # What could be saved around the clock (``nights.standby_potential``).
    potential: dict
    # One card per system: ``{'name', 'months': [[first day, kWh or None]], 'findings': [signature], 'judged'}``.
    systems: list


def measurement_items(report, skip=frozenset()):
    """M1 and M2 from the measurement check; it is shown, not repeated. ``skip`` are codes another check says better."""
    items = _measurement_items(report, skip)
    # What a system gives in the dark is said by its own finding; the general line would say the opposite.
    return [item for item in items if item.check != 'M2'] if 'pv_at_night' in skip else items


def _measurement_items(report, skip):
    if report is None:
        return [unknown('M1', 'not_checked_yet'), unknown('M2', 'not_checked_yet')]
    if report.get('status') == 'no_data':
        return [unknown('M1', 'no_data'), unknown('M2', 'no_data')]
    items = []
    for found in report.get('findings') or ():
        if found['code'] in skip:
            continue
        check = 'M2' if found['code'] == 'pv_at_night' else 'M1'
        items.append(finding(check, found['code'], f"measurement:{found['code']}:{','.join(found.get('fields') or ())}",
                             severity=found.get('severity', WARNING),
                             numbers={**(found.get('numbers') or {}), 'fields': list(found.get('fields') or ())}))
    checks = set(report.get('checks') or ())
    if not any(item.check == 'M1' for item in items):
        items.append(fine('M1', 'measurements_ok', hours=report.get('hours')) if checks & {'balance', 'consumption'}
                     else unknown('M1', 'too_few_hours'))
    if not any(item.check == 'M2' for item in items):
        items.append(fine('M2', 'night_ok') if 'night' in checks else unknown('M2', 'too_few_hours'))
    return items


def evaluate(data):
    """``(items, tips)`` of all checks."""
    result = report(data)
    return result.items, result.tips


def _recorded_days(data):
    """The local days on which Home Assistant recorded anything of the plant."""
    days = set()
    for series in (data.house, data.total, data.grid, data.battery, data.soc,
                   *(producer.hours for producer in data.producers)):
        days.update(start.astimezone(data.zone).date() for start in series)
    return days


def report(data):
    """``PlantReport`` of all checks."""
    today = data.now.astimezone(data.zone).date()
    storage_items, storages = find_storage(data.producers, data.planes, today, data.zone, data.night_hours)
    judged = set()
    # A grid sensor that counts the wrong way or in another unit says nothing about what was fed in.
    broken = any(found['code'] in BROKEN_MEASUREMENTS for found in (data.measurement or {}).get('findings') or ())
    grid = {} if broken else data.grid
    outages = check_outages(data.producers, today, data.zone, data.latitude, grid, _recorded_days(data),
                            data.night_hours, judged)
    # A system without yield, however long already, says nothing about shade or its size and is no yardstick.
    stopped = {item.system for item in outages if item.state == FINDING or item.code == 'long_silent'}
    peaks = check_peaks(data.producers, data.planes, today, data.zone, data.latitude, storages, judged, stopped,
                        grid)
    # A deviation of one system says more than the one of the total.
    covered = MEASUREMENT_PEAKS if any(item.state == FINDING for item in peaks) else frozenset()
    if storage_items:
        covered |= {'pv_at_night'}
    items = measurement_items(data.measurement, covered) + storage_items
    items += check_gaps(data.sensors, data.slot_end or data.now, data.zone, data.night_hours)
    items += outages
    items += check_jumps(data.producers, today, data.zone, data.latitude, grid, storages, data.night_hours, judged,
                         stopped, data.planes)
    items += peaks
    items.append(check_curtailed(data.curtailed))
    tips = []
    share = grid_share(data.grid, data.total or data.house)
    if broken:
        items += [unknown('G1', 'measurements'), unknown('A13', 'measurements')]
        potential = {'state': 'unknown', 'reason': 'measurements'}
    else:
        night_items, night_tips = check_baseload(data.house, data.battery, data.now, data.zone, data.price, share,
                                                 data.latitude is not None and data.latitude < 0)
        battery_items, battery_tips = check_battery_import(data.grid, data.battery, data.soc, data.now, data.zone,
                                                           data.min_soc, data.max_discharge_w, data.price)
        items += night_items + battery_items
        tips += night_tips + battery_tips
        potential = standby_potential(data.house, data.battery, data.now, data.zone, data.price, share,
                                      data.latitude is not None and data.latitude < 0, data.heat_metered)
    items = with_meters(items, data.meters)
    return PlantReport(items, tips, potential, _systems(data, items, judged, today))


def with_meters(items, meters):
    """The items with the meters of EOS as they are now: those change with a click, not only from day to day."""
    return _ordered([item for item in items if item.check != METERS] + check_meters(meters))


def _last_months(today):
    """The first days of the last months, the running one last."""
    index = today.year * 12 + today.month - 1
    return [date((index - back) // 12, (index - back) % 12 + 1, 1) for back in range(MONTHS - 1, -1, -1)]


def _months_of_hours(hours, zone):
    """``{first day of a month: kWh}`` of hourly values; the first month is left out when it is not whole."""
    days = daily(hours, zone)
    months = defaultdict(float)
    for day, value in days.items():
        months[day.replace(day=1)] += value
    if days and min(days).day > 1:
        months.pop(min(days).replace(day=1))
    return dict(months)


def _systems(data, items, judged, today):
    cards = []
    for producer in data.producers:
        values = data.months.get(producer.key) or _months_of_hours(producer.hours, data.zone)
        cards.append({'name': producer.name,
                      'months': [[month.isoformat(), round(values[month]) if month in values else None]
                                 for month in _last_months(today)],
                      'findings': [item.signature for item in items
                                   if item.state == FINDING and item.system == producer.key],
                      'judged': producer.key in judged})
    return cards


def _ordered(items):
    # Findings first, warnings before notes, and among the warnings a system that stopped before the rest.
    rank = {FINDING: 0, UNKNOWN: 2}
    return sorted(items, key=lambda item: (rank.get(item.state, 1), item.severity != WARNING,
                                           not (item.state == FINDING and item.check == 'S1')))
