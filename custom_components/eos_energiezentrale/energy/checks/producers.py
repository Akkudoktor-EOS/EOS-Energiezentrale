"""Each system of the plant against the others (S5) and against what is entered for it (M9).

The values are the energy of every hour in kWh, which is the mean power of that hour in kW. S5 compares the two weeks
after a day with the two months before: the change of one system against the median change of the others, so that the
weather cancels out. With only two systems the yield itself must have fallen too, otherwise the other one may simply
have grown. A change is only reported while it still holds today, and each one that does on its own. Days whose yield
includes the charging of a storage (storage.py) are left out of both checks.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from math import log, pi, sin
import re
from statistics import median

from . import sun
from .items import INFO, SAME_CHANGE_DAYS, WARNING, fine, finding, unknown

# S5: the days before and after a split day; a part of the later window is enough to see a recent change.
BEFORE_DAYS = 60
AFTER_DAYS = 14
MIN_DAYS = 7
HISTORY_DAYS = 200
# A system dropped when its share against the others falls below this ...
DROP = .5
# ... and it is only reported while it still stands below this today, compared with before the drop, ...
STILL = .6
# ... and never stood at least this high again for two weeks since. A repair, melted snow or leaves that fell pass these
# tests, a broken part does not.
BACK = .65
# With only two systems the yield itself must have fallen too, otherwise the other one may simply have grown.
ABSOLUTE_DROP = .8
# A window needs this much energy, a ratio of two nearly empty sums says nothing.
MIN_KWH = 1.
# A change is only looked for while the sun stands this high at noon (degrees). In winter snow, shade and the low sun
# change the shares between the systems within days; in Germany that is about November to mid February.
MIN_NOON_ELEVATION = 25.
# The day of a change is searched this far around the split day with the largest difference; a day on which the others
# gave less than this says nothing about it.
STEP_SEARCH_DAYS = 10
MIN_DAY_KWH = .2
# A system throttled by a full battery feeds nothing in, and not every system takes part in that. Below this share of the
# yield, fed into the grid in the compared days, the drop is only a note.
FEED_IN_SHARE = .02
GRID_HOURS_PER_DAY = 20

# M9: more than the entry on this many days and hours of the recent days.
PEAK_HIGH = 1.2
# Where the entries left over went to another system, they raise the limit of this one only up to here: twice the own
# entry is too much, even if the name has missed a small string.
PEAK_SURE = 2.
PEAK_DAYS = 2
PEAK_HOURS = 3
PEAK_RECENT_DAYS = 90
# A single high hour between empty ones is no power: a portal that books a day at once or a counter in whole kWh does
# that. The hours before and after need at least this share of it.
PEAK_NEIGHBOUR = .25
# A counter in whole kilowatt-hours may show up to one more in an hour than there was.
WHOLE_KWH = 1.
# "since": the first day of the latest series of days above the entry without a longer pause than this.
PEAK_PAUSE_DAYS = 30
# Never reaching this share of the entry on the sunniest days of the summer half year is worth a note.
PEAK_LOW = .4
SUNNY_DAYS = 30
# The summer half of the northern hemisphere; south of the equator it is the other one.
SUMMER = range(4, 10)
# An inverter limit this close to the modules says nothing about a smaller one.
INVERTER_LIMITS = .95
# The weeks of the picture of a finding.
CHART_WEEKS = 26
# A drop is a limit, not shade, when many hours crowd just below the highest one: at least this many of them, and this
# share of all hours from this part of it upwards. The highest one is the third highest hour since the change.
LIMIT_CLOSE = .03
LIMIT_BAND = .6
LIMIT_HOURS = 10
LIMIT_SHARE = .4
# This many days with yield in the dark before a drop, and none since, point at a storage that is gone.
GONE_DAYS = 3

# Words that do not tell two systems apart when an entry is matched to a sensor by its name.
GENERIC_WORDS = frozenset({
    'pv', 'solar', 'anlage', 'solaranlage', 'photovoltaik', 'photovoltaic', 'strom', 'power', 'leistung', 'ertrag',
    'energie', 'energy', 'erzeugung', 'produktion', 'production', 'yield', 'total', 'gesamt', 'heute', 'today',
    'plant', 'system', 'panel', 'panels', 'module', 'kwh', 'wh', 'kw', 'w', 'dc', 'ac',
    # Spanish; not 'tejado' (roof), which tells a roof from a garage as 'Dach' does.
    'instalacion', 'instalación', 'planta', 'fotovoltaica', 'fotovoltaico', 'produccion', 'producción', 'generacion',
    'generación', 'energia', 'energía', 'potencia', 'rendimiento', 'inversor', 'paneles', 'modulos', 'módulos', 'hoy',
    'de', 'del', 'la', 'el'})


@dataclass(frozen=True)
class Producer:
    """One system with its own sensor; ``hours`` is ``{hour start (UTC): kWh}``."""
    key: str
    name: str
    hours: dict


@dataclass(frozen=True)
class Plane:
    """One entered part of the plant with its nominal power and, if entered, the power its inverter gives at most."""
    name: str
    peak_kw: float
    inverter_kw: float | None = None
    # Degrees, 0 is flat and north; None when EOS does not say or the surface follows the sun.
    tilt: float | None = None
    azimuth: float | None = None

    @property
    def reachable_kw(self):
        return min(self.peak_kw, self.inverter_kw) if self.inverter_kw else self.peak_kw


def split_days(hours, zone, night_hours):
    """``{local day: [kWh in the light, kWh in the dark]}``."""
    days = defaultdict(lambda: [0., 0.])
    for start, value in hours.items():
        if value >= 0:
            days[start.astimezone(zone).date()][start in night_hours] += value
    return days


def day_values(hours, zone, night_hours, days):
    """The values of a picture of days: ``[day, light, dark]``."""
    split = split_days(hours, zone, night_hours)
    return [[day.isoformat(), round(split[day][0], 2), round(split[day][1], 2)] for day in days if day in split]


def kept_hours(hours, zone, storage):
    """The hours without the days whose yield includes the charging of a storage."""
    until = storage.until if storage else None
    if until is None:
        return hours
    return {start: value for start, value in hours.items() if start.astimezone(zone).date() > until}


def daily(hours, zone):
    """``{local day: kWh}``; negative values are left out."""
    days = defaultdict(float)
    for start, value in hours.items():
        if value >= 0:
            days[start.astimezone(zone).date()] += value
    return dict(days)


def _days(first, last):
    return [first + timedelta(days=index) for index in range((last - first).days)]


def noon_elevation(day, latitude):
    """The height of the sun at noon in degrees."""
    declination = 23.44 * sin(2 * pi * (284 + day.timetuple().tm_yday) / 365)
    return 90 - abs(latitude - declination)


def _low_sun(day, latitude):
    return latitude is not None and noon_elevation(day, latitude) < MIN_NOON_ELEVATION


def _compare(series, split, today, latitude):
    """The windows around ``split``: ``{key: share}`` of the systems that dropped, None when fewer than two systems can
    be compared or there was too little sun to compare them."""
    if any(_low_sun(split + timedelta(days=offset), latitude) for offset in (-AFTER_DAYS, AFTER_DAYS)):
        return None
    before = _days(split - timedelta(days=BEFORE_DAYS), split)
    after = _days(split, min(split + timedelta(days=AFTER_DAYS), today))
    keys = [key for key, days in series.items()
            if sum(day in days for day in before) >= MIN_DAYS and sum(day in days for day in after) >= MIN_DAYS]
    first = [day for day in before if all(day in series[key] for key in keys)]
    last = [day for day in after if all(day in series[key] for key in keys)]
    if len(keys) < 2 or len(first) < MIN_DAYS or len(last) < MIN_DAYS:
        return None
    sums = {key: (sum(series[key][day] for day in first), sum(series[key][day] for day in last)) for key in keys}
    owns = {key: (late / len(last)) / (early / len(first)) for key, (early, late) in sums.items() if early >= MIN_KWH}
    if len(owns) < 2 or sum(sums[key][1] for key in owns) < MIN_KWH:
        return None
    dropped, active = {}, sorted(owns)
    # The most deviating system first, then the rest without it.
    while len(active) >= 2:
        shares = {}
        for key in active:
            others = median(owns[other] for other in active if other != key)
            if others > 0:
                shares[key] = owns[key] / others
        if not shares:
            break
        worst = max(shares, key=lambda key: (abs(log(max(shares[key], .01))), -shares[key]))
        if DROP <= shares[worst] <= 1 / DROP:
            break
        if len(active) == 2 and (shares[worst] >= DROP or owns[worst] >= ABSOLUTE_DROP):
            break
        if shares[worst] < DROP:
            dropped[worst] = shares[worst]
        active.remove(worst)
    return dropped


def _relation(series, key, partners, days):
    """The yield of one system against the median yield of the others over the days all of them have."""
    shared = [day for day in days if day in series[key] and all(day in series[other] for other in partners)]
    if len(shared) < MIN_DAYS:
        return None
    reference = median(sum(series[other][day] for day in shared) for other in partners)
    return sum(series[key][day] for day in shared) / reference if reference > 0 else None


def _spread(values):
    mean = sum(values) / len(values)
    return sum((value - mean) ** 2 for value in values)


def _change_day(series, key, partners, step, today):
    """The day near ``step`` from which the daily share against the others is most clearly lower than before."""
    points = []
    for day in _days(step - timedelta(days=AFTER_DAYS + STEP_SEARCH_DAYS),
                     min(step + timedelta(days=AFTER_DAYS + STEP_SEARCH_DAYS), today)):
        if day in series[key] and all(day in series[other] for other in partners):
            reference = median(series[other][day] for other in partners)
            if reference >= MIN_DAY_KWH:
                points.append((day, log((series[key][day] + .05) / reference)))
    best = None
    for index in range(3, len(points) - 2):
        if abs((points[index][0] - step).days) <= STEP_SEARCH_DAYS:
            error = _spread([value for _, value in points[:index]]) + _spread([value for _, value in points[index:]])
            if best is None or error < best[0]:
                best = error, points[index][0]
    return best[1] if best else step


def _episodes(days):
    episodes = []
    for day in days:
        if episodes and (day - episodes[-1][-1]).days <= 3:
            episodes[-1].append(day)
        else:
            episodes.append([day])
    return episodes


def _steady(partners, results, day):
    """The partners that did not drop themselves around ``day``."""
    dropped = {other for index in range(-7, 8) for other in results.get(day + timedelta(days=index)) or ()}
    return [other for other in partners if other not in dropped]


def _came_back(series, key, partners, results, change, today, since=None):
    """Whether the system stood at almost its old share again for two weeks some time after the drop."""
    first = change - timedelta(days=BEFORE_DAYS)
    before = _days(max(first, since) if since else first, change)
    start = change + timedelta(days=AFTER_DAYS)
    while start + timedelta(days=AFTER_DAYS) <= today:
        steady = _steady(partners, results, start)
        if steady:
            usual = _relation(series, key, steady, before)
            share = _relation(series, key, steady, _days(start, start + timedelta(days=AFTER_DAYS)))
            if share is not None and usual and share >= BACK * usual:
                return True
        start += timedelta(days=7)
    return False


def _enough(days, split):
    """Whether a system has values enough on both sides of a split day to compare others with it."""
    return (sum(day in days for day in _days(split - timedelta(days=BEFORE_DAYS), split)) >= MIN_DAYS
            and sum(day in days for day in _days(split, split + timedelta(days=AFTER_DAYS))) >= MIN_DAYS)


def surfaces(producers, planes, latitude):
    """``{key: [surfaces it may be]}``: the entered direction and tilt of its planes, one entry each ``[(kW, tilt,
    azimuth)]``; a system without an entry of its own may be any of the entries left over."""
    if latitude is None or not planes or any(plane.tilt is None or plane.azimuth is None for plane in planes):
        return {}
    assigned, spare, rest = assign_planes(producers, planes)
    left = [[(plane.peak_kw, plane.tilt, plane.azimuth)] for plane in spare or planes]
    return {key: [[(plane.peak_kw, plane.tilt, plane.azimuth) for plane in own]] if own and key != rest else left
            for key, own in assigned.items()}


class Season:
    """What the season alone makes of the share of a system against others: 1 or less."""

    def __init__(self, surfaces, latitude):
        self.surfaces, self.latitude = surfaces, latitude

    def _mean(self, surface, days, weather):
        return sum(kw * sun.day_yield(tilt, azimuth, day.timetuple().tm_yday, self.latitude, weather)
                   for day in days for kw, tilt, azimuth in surface) / len(days)

    def _changes(self, key, before, after, weather):
        means = [(self._mean(surface, before, weather), self._mean(surface, after, weather)) for surface in self.surfaces[key]]
        # A surface the sun does not reach at all, as in a polar winter, says nothing about the season.
        return [late / early if early else 1. for early, late in means]

    def share(self, key, partners, before, after):
        """The lower one of usual and of sunny weather: the season is no reason for a warning in either."""
        known = [other for other in partners if other in self.surfaces]
        if key not in self.surfaces or not known or not before or not after:
            return 1.
        ratios = []
        for weather in (sun.USUAL, sun.SUNNY):
            others = median(max(self._changes(other, before, after, weather)) for other in known)
            ratios.append(min(self._changes(key, before, after, weather)) / others if others else 1.)
        return min(1., *ratios)


def _holding(series, key, results, episode, today, cut, since=None, season=None):
    """``(day, share today, partners)`` of the drop of one episode that still holds today, None otherwise. It is compared
    with the days before it, after an earlier drop (``since``) only with those from then on."""
    step = min(episode, key=lambda split: results[split][key])
    if (today - step).days > HISTORY_DAYS:
        return None
    others = [other for other in series if other != key and (other not in cut or _enough(series[other], step))]
    if not others:
        return None
    partners = [other for other in others if other not in results[step]] or others
    if season and results[step][key] >= DROP * season.share(key, partners, _days(step - timedelta(days=BEFORE_DAYS), step),
                                                            _days(step, min(step + timedelta(days=AFTER_DAYS), today))):
        return None
    change = _change_day(series, key, partners, step, today)
    latest = max(change, today - timedelta(days=AFTER_DAYS))
    current = _steady(partners, results, latest) or partners
    start = change - timedelta(days=BEFORE_DAYS)
    before = _relation(series, key, current, _days(max(start, since) if since else start, change))
    now = _relation(series, key, current, _days(latest, today))
    usual = season.share(key, current, _days(max(start, since) if since else start, change), _days(latest, today)) \
        if season else 1.
    if (before and now is not None and now / before < STILL * usual
            and not _came_back(series, key, partners, results, change, today, since)):
        return change, now / before, partners
    return None


def _lasting_drops(series, key, results, today, cut=(), season=None):
    """Every drop of a system that still holds today, the oldest first: ``[(day, share today, partners)]``. One found
    again within three weeks is the same. ``cut`` are the systems of which days are left out; they only count where
    enough is left."""
    drops = []
    for episode in _episodes([split for split, dropped in results.items() if key in dropped]):
        drop = _holding(series, key, results, episode, today, cut, drops[-1][0] if drops else None, season)
        if drop and not (drops and (drop[0] - drops[-1][0]).days <= SAME_CHANGE_DAYS):
            drops.append(drop)
    return drops


def _per_day(values, days):
    found = [values[day] for day in days if day in values]
    return sum(found) / len(found) if found else 0.


def grid_by_day(grid, zone):
    """``{local day: [hourly mean of the grid power in W]}``."""
    days = defaultdict(list)
    for start, value in grid.items():
        days[start.astimezone(zone).date()].append(value)
    return days


def fed_nothing(by_day, series, days, minimum=MIN_DAYS):
    """Whether over these days practically nothing was fed into the grid, measured by the yield of all systems; False
    with the values of the grid for fewer than ``minimum`` of them."""
    covered = [day for day in days if len(by_day.get(day, ())) >= GRID_HOURS_PER_DAY]
    if len(covered) < minimum:
        return False
    fed = sum(max(0., -value) for day in covered for value in by_day[day]) / 1000
    produced = sum(values.get(day, 0.) for values in series.values() for day in covered)
    return produced >= MIN_KWH and fed < FEED_IN_SHARE * produced


def _step(hours):
    """How coarse a counter shows the energy of an hour, in kWh: 1, 0.1 or 0 for finer."""
    values = [value for value in hours.values() if value > 0]
    for step in (1., .1):
        if values and all(abs(value / step - round(value / step)) < 1e-6 for value in values):
            return step
    return 0.


def _limit(hours, since, until, zone):
    """The power in kW a system is held at from ``since`` on up to ``until``, None when its hours do not crowd at one
    value."""
    values = sorted((value for start, value in hours.items() if since <= start.astimezone(zone).date() < until),
                    reverse=True)
    if len(values) < 3:
        return None
    top = values[2]
    # A counter in coarse steps shows the same value again and again without any limit.
    if top <= 0 or _step(hours) > LIMIT_CLOSE * top:
        return None
    band = [value for value in values if value >= LIMIT_BAND * top]
    close = sum(abs(value - top) <= LIMIT_CLOSE * top for value in band)
    return top if close >= LIMIT_HOURS and close >= LIMIT_SHARE * len(band) else None


def _storage_gone(storage, since):
    """Whether the meter gave energy in the dark before that day and none since: a storage may have been taken off."""
    days = storage.days if storage else frozenset()
    return (sum(since - timedelta(days=BEFORE_DAYS) <= day < since for day in days) >= GONE_DAYS
            and not any(day >= since for day in days))


def check_jumps(producers, today, zone, latitude=None, grid=None, storages=None, night_hours=frozenset(),
                judged=None, stopped=frozenset(), planes=None):
    """S5 for the systems; ``today`` is the local day that is still running, ``grid`` the hourly grid power in W
    (positive while drawing). ``storages`` is ``{key: storage.Storage}``; the keys of the compared systems are added to
    ``judged``. The systems in ``stopped`` yield nothing any more (outage.py): they are neither judged nor compared."""
    if not producers:
        return [unknown('S5', 'no_producers')]
    if len(producers) < 2:
        return [unknown('S5', 'one_producer')]
    if stopped:
        producers = [producer for producer in producers if producer.key not in stopped]
        if len(producers) < 2:
            return [unknown('S5', 'no_partner')]
    oldest = today - timedelta(days=HISTORY_DAYS + BEFORE_DAYS)
    storages = storages or {}
    hours = {producer.key: kept_hours(producer.hours, zone, storages.get(producer.key)) for producer in producers}
    cut = {producer.key for producer in producers if hours[producer.key] is not producer.hours}
    series = {key: {day: value for day, value in daily(values, zone).items() if oldest <= day < today}
              for key, values in hours.items()}
    # Systems of which too little is left without the storage to compare them.
    short = [producer for producer in producers
             if producer.key in cut and len(series[producer.key]) < 2 * MIN_DAYS]
    days = [day for values in series.values() for day in values]
    splits = _days(min(days) + timedelta(days=MIN_DAYS), today - timedelta(days=MIN_DAYS - 1)) if days else []
    results = {split: result for split in splits for result in [_compare(series, split, today, latitude)]
               if result is not None}
    left_out = [unknown('S5', 'storage_days', producer.name) for producer in short]
    if not results:
        if short and len(producers) - len(short) < 2:
            return left_out
        return [unknown('S5', 'winter' if _low_sun(today, latitude) else 'too_few_days'), *left_out]
    compared = [producer for producer in producers if producer not in short]
    if judged is not None:
        judged.update(producer.key for producer in compared)
    names = {producer.key: producer.name for producer in producers}
    by_day = grid_by_day(grid or {}, zone)
    season = Season(surfaces(producers, planes, latitude), latitude) if planes else None
    items = []
    found = [(producer, drops, index) for producer in producers
             for drops in [_lasting_drops(series, producer.key, results, today, cut, season)] for index in range(len(drops))]
    for producer, drops, index in found:
        step, share, partners = drops[index]
        values = series[producer.key]
        before = _days(step - timedelta(days=AFTER_DAYS), step)
        after = _days(step, min(step + timedelta(days=AFTER_DAYS), today))
        partner = max(partners, key=lambda other: _per_day(series[other], after))
        chart = {'type': 'days', 'split': step.isoformat(),
                 'values': day_values(hours[producer.key], zone, night_hours, before + after)}
        curtailed = fed_nothing(by_day, series, after)
        numbers = {'share': round(share, 2), 'since': step.isoformat(), 'before_kwh': round(_per_day(values, before), 1),
                   'after_kwh': round(_per_day(values, after), 1), 'partner': names[partner]}
        until = drops[index + 1][0] if index + 1 < len(drops) else today
        limit = _limit(hours[producer.key], step, until, zone)
        # What the text names as the likely reason: a limit of the power, or else shade, dirt, snow or a defect.
        if limit is None:
            numbers['causes'] = True
        else:
            numbers['limited'], numbers['limit_kw'] = True, round(limit, 1)
        if _storage_gone(storages.get(producer.key), step):
            numbers['storage_gone'] = True
        if curtailed:
            numbers['curtailed'] = True
        # The day names the drop; it may move by some days as more data arrives (items.same_finding).
        items.append(finding('S5', 'yield_drop', f'jump:{producer.key}:{step.isoformat()}',
                             severity=INFO if curtailed else WARNING, subject=producer.name, chart=chart,
                             numbers=numbers, system=producer.key))
    if not items:
        items = [unknown('S5', 'winter') if _low_sun(today, latitude)
                 else fine('S5', 'no_drop', producers=len(compared))]
    return items + left_out


def _words(name):
    return [word for word in re.findall(r'[^\W_]+', name.casefold()) if word not in GENERIC_WORDS]


def assign_planes(producers, planes):
    """Which entered planes belong to which system: ``({key: [Plane]}, [planes matched with none by name], key)``.

    A single system gets all planes. When exactly one of several systems has none, the planes matched with none are its
    own, such as the two strings of one inverter; ``key`` names that system and is None otherwise."""
    if len(producers) == 1:
        return {producers[0].key: list(planes)}, [], None
    matches = []
    for producer in producers:
        name = ''.join(_words(producer.name))
        for index, plane in enumerate(planes):
            other = ''.join(_words(plane.name))
            if name and name == other:
                matches.append((1000, producer.key, index))
            elif min(len(name), len(other)) >= 3 and (name in other or other in name):
                matches.append((min(len(name), len(other)), producer.key, index))
    exact = {key for score, key, _ in matches if score == 1000}
    assigned, used = {producer.key: [] for producer in producers}, set()
    for score, key, index in sorted(matches, key=lambda match: (-match[0], match[1], match[2])):
        if index not in used and (score == 1000 or key not in exact):
            assigned[key].append(planes[index])
            used.add(index)
    spare = [plane for index, plane in enumerate(planes) if index not in used]
    without = [key for key, own in assigned.items() if not own]
    if len(without) != 1 or not spare:
        return assigned, spare, None
    assigned[without[0]] = list(spare)
    return assigned, spare, without[0]


@dataclass(frozen=True)
class Entry:
    """What is entered for one system."""
    entered: float
    reachable: float
    # What a measured hour is compared with, and the energy of an hour above which it is more than entered.
    rated: float
    limit: float
    surfaces: tuple = ()


def entries(producers, planes):
    """``({key: Entry}, key of the system that got the entries left over)``; systems without an entry are left out."""
    assigned, spare, rest = assign_planes(producers, planes)
    result = {}
    for producer in producers:
        own = assigned[producer.key]
        if not own:
            continue
        entered = sum(plane.peak_kw for plane in own)
        # A small inverter on large modules keeps a system below what the modules could give.
        reachable = sum(plane.reachable_kw for plane in own)
        # Entries no system could be matched with may belong to any of them: only the upper bound can be exceeded. That
        # also holds for the system that got all of them for lack of another one.
        rated = entered + (0 if producer.key == rest else sum(plane.peak_kw for plane in spare))
        limit = PEAK_HIGH * rated
        if rest is not None and producer.key != rest:
            # The finding then names the own entries only.
            limit, rated = min(limit, PEAK_SURE * entered), entered
        result[producer.key] = Entry(entered, reachable, rated, limit,
                                     tuple((plane.peak_kw, plane.tilt, plane.azimuth) for plane in own))
    return result, rest


def _series_start(days):
    """The first day of the latest series without a longer pause."""
    ordered = sorted(days)
    start = ordered[-1]
    for day in reversed(ordered[:-1]):
        if (start - day).days > PEAK_PAUSE_DAYS:
            break
        start = day
    return start


def held(hours, start, value):
    """Whether the hours before and after ``start`` have yield too."""
    return all(hours.get(start + timedelta(hours=offset), 0.) >= PEAK_NEIGHBOUR * value for offset in (-1, 1))


def tolerance(hours):
    """What an hour may be too high because the counter only shows whole kilowatt-hours."""
    return WHOLE_KWH if _step(hours) == 1. else 0.


def _summer(day, latitude):
    """Whether a day lies in the summer half of the year at the place of the plant."""
    return (day.month in SUMMER) != (latitude is not None and latitude < 0)


def _weeks(values, today):
    """``[monday, highest kW or None]`` of the last weeks, the running one last."""
    first = today - timedelta(days=today.weekday() + 7 * (CHART_WEEKS - 1))
    result = []
    for index in range(CHART_WEEKS):
        monday = first + timedelta(weeks=index)
        found = [values[day] for day in _days(monday, monday + timedelta(days=7)) if day in values]
        result.append([monday.isoformat(), round(max(found), 2) if found else None])
    return result


def _light(entry, days, latitude):
    """The highest power the entered surfaces can give together on these days, against their nominal one: 1 or less."""
    if latitude is None or not entry.surfaces or any(tilt is None or azimuth is None for _, tilt, azimuth in entry.surfaces):
        return 1.
    highest = max(sun.clear_peak(entry.surfaces, day.timetuple().tm_yday, latitude) for day in days)
    return min(1., highest / sum(kw for kw, _, _ in entry.surfaces))


def check_peaks(producers, planes, today, zone, latitude=None, storages=None, judged=None, stopped=frozenset(),
                grid=None):
    """M9; ``planes`` is None when the entry of the plant could not be read. The keys of the systems looked at are added
    to ``judged``. A system in ``stopped`` yields nothing any more: that it stays below its entry says nothing more.
    ``grid``: ``{hour: W}``, feed-in negative."""
    if not producers:
        return [unknown('M9', 'no_producers')]
    if planes is None:
        return [unknown('M9', 'planes_unreadable')]
    if not planes:
        return [unknown('M9', 'no_planes')]
    entered_by, rest = entries(producers, planes)
    storages = storages or {}
    kept = {producer.key: kept_hours(producer.hours, zone, storages.get(producer.key)) for producer in producers}
    totals = defaultdict(float)
    for hours in kept.values():
        for day, value in daily(hours, zone).items():
            totals[day] += value
    recent = today - timedelta(days=PEAK_RECENT_DAYS)
    sunny = sorted((day for day in totals if recent <= day < today and _summer(day, latitude)),
                   key=lambda day: -totals[day])[:SUNNY_DAYS]
    by_day = grid_by_day(grid or {}, zone)
    items, looked_at, fine_ones = [], [], 0
    for producer in producers:
        entry = entered_by.get(producer.key)
        if entry is None:
            items.append(unknown('M9', 'entry_unknown', producer.name))
            continue
        hours = kept[producer.key]
        left_out = hours is not producer.hours
        limit = entry.limit + tolerance(hours)
        best, held_best, over = {}, {}, defaultdict(int)
        for start, value in hours.items():
            day = start.astimezone(zone).date()
            if today - timedelta(days=HISTORY_DAYS) <= day < today:
                best[day] = max(best.get(day, 0.), value)
                if held(hours, start, value):
                    held_best[day] = max(held_best.get(day, 0.), value)
                    if value > limit:
                        over[day] += 1
        latest = {day: count for day, count in over.items() if day >= recent}
        if entry.rated <= 0:
            continue
        if not best:
            if left_out:
                items.append(unknown('M9', 'storage_days', producer.name))
            continue
        # A yield without a single hour next to others is energy that arrives late or in steps: no power to read from
        # it, so nothing is in order either. A system without any yield is judged as before.
        lately = [day for day in best if day >= recent]
        if any(best[day] for day in lately) and not any(held_best.get(day) for day in lately):
            items.append(unknown('M9', 'coarse_yield', producer.name))
            continue
        if len(latest) >= PEAK_DAYS and sum(latest.values()) >= PEAK_HOURS:
            peaks = sorted((value for day, value in held_best.items() if day >= recent), reverse=True)
            measured = peaks[1] if len(peaks) > 1 else peaks[0]
            looked_at.append(producer.key)
            items.append(finding('M9', 'peak_high', f'peak:{producer.key}:high:{entry.rated:.2f}', severity=WARNING,
                                 subject=producer.name, system=producer.key,
                                 chart={'type': 'weeks', 'entered': round(entry.rated, 2),
                                        'values': _weeks(held_best, today)},
                                 numbers={'rated_kw': round(entry.rated, 2), 'peak_kw': round(measured, 2),
                                          'since': _series_start(over).isoformat()}))
            continue
        seen = [day for day in sunny if day in best]
        # A system counts as judged only once it could be looked at from below too: that takes enough sunny summer days
        # and entries that are known to be its own.
        if producer.key == rest or producer.key in stopped or len(seen) < SUNNY_DAYS:
            if left_out and len(seen) < SUNNY_DAYS and producer.key not in stopped:
                items.append(unknown('M9', 'storage_days', producer.name))
            continue
        measured = max(best[day] for day in seen)
        low = measured < PEAK_LOW * entry.reachable * _light(entry, seen, latitude)
        # Where nothing is fed in, a system is held back to what the house and its storage take.
        if low and fed_nothing(by_day, {'': totals}, seen):
            items.append(unknown('M9', 'held_back', producer.name))
            continue
        looked_at.append(producer.key)
        fine_ones += 1
        if low:
            numbers = {'rated_kw': round(entry.entered, 2), 'peak_kw': round(measured, 2)}
            if entry.reachable >= INVERTER_LIMITS * entry.entered:
                numbers['inverter_hint'] = True
            items.append(finding('M9', 'peak_low', f'peak:{producer.key}:low:{entry.reachable:.2f}',
                                 subject=producer.name, system=producer.key,
                                 chart={'type': 'weeks', 'entered': round(entry.entered, 2),
                                        'values': _weeks(best, today)},
                                 numbers=numbers))
    if judged is not None:
        judged.update(looked_at)
    if not looked_at and not items:
        # In winter and spring the recent days hold too few summer days: then the season is the reason, not the history.
        summer = sum(_summer(today - timedelta(days=index), latitude) for index in range(1, PEAK_RECENT_DAYS + 1))
        return [unknown('M9', 'winter' if summer < SUNNY_DAYS else 'too_few_days')]
    if fine_ones and not any(item.state == 'finding' for item in items):
        items.append(fine('M9', 'peak_ok', producers=fine_ones))
    return items
