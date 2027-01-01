"""Solar power that was there but could not be used: the storage took nothing and nothing went into the grid.

No meter counts it. It shows in the balance of the hours: the sun is up, the storage rests, nothing comes from the grid
and nothing of a system reaches it, so the system gives only what the house takes. For several hours in a row that does
not happen by chance. What was possible is estimated from the same hour of the days around: by the other systems of the
house, which had the same sun, or for all systems together by the sun of the whole country, or by the other hours of
that day. Where the days around were mostly curtailed too, the entered power and the sun of the country count.

The estimate is a careful one: a short curtailment and a day with little of it are left out.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from math import inf
from statistics import median, quantiles

from .year import NO_FEED_SHARE, USUAL_YIELD

HOUR, DAY = timedelta(hours=1), timedelta(days=1)
# A flow rests below this many kWh in an hour, or below this share of the high hours of a small system.
REST_KWH, REST_SHARE = .12, .15
# Days before and after that say what is usual at an hour, and how many of them it takes.
AROUND, SAMPLES = 21, 6
# An hour tells something from this share of the high hours on.
BRIGHT = .15
# Curtailed is what stays below this share of the expected yield by at least so many kWh, for so many hours in a row.
# Without another system to compare with, clouds look alike: then more hours count, whose flows nearly add up to nothing.
BESIDE, ALONE, LEAST_KWH = (.6, 2), (.65, 3), .15
ALONE_REST = .3
# A day counts from this many kWh on, for a small system from this share of its usual day.
DAY_KWH, DAY_SHARE = 1., .1
# The weather of a day against the days around it: its limits, and the share of the day that must have run freely.
WEATHER, FREE_SHARE = (.2, 1.5), .2
# From this share of curtailed days at an hour on, the days around it no longer say what is usual.
MOSTLY = .4
# A system beside others counts from this share of the whole yield on: a small one feeds in through its own inverter,
# which nobody curtails, and its shade looks alike.
PART = .25
# Without a sign of life for so many hours, longer than from one evening to the next, a system is off: it failed, lies
# under snow or is not there yet. A curtailed one still gives what the house takes, which is at least this share of what
# is possible in the morning or evening.
OFF_HOURS, ALIVE = 30, .3
# A meter that counts so much in the middle of the night, on so many days, also shows a storage behind the modules. That
# one charges at noon, which looks like curtailing.
NIGHT, NIGHT_KWH, NIGHT_DAYS = frozenset((23, 0, 1, 2)), .05, 5
# A counter that shows so many times a high hour after hours without a step stood still and caught up at once.
CATCH_UP = 1.5
# A heating rod or a car that takes just the surplus looks like curtailing too, nothing is left over. But then the house
# takes more than so many times what it usually does.
MUCH = 2
# Others may calculate after every so many hours looked at.
PAUSE_HOURS = 250
# Days this close to each other belong to one time; the largest ones are named.
TOGETHER_DAYS, PERIODS = 2, 5
# A storage is full from this share of the highest charge on that it usually reaches.
FULL = .9
# Why nothing took the power: these were probably meant to be.
WANTED = frozenset({'price', 'limit'})
# Curtailing is worth a word from this share of the whole yield on. In the last days, when it was not meant to be, it
# is a warning: from the yield of so many usual days on, on at least so many days.
NOTICEABLE = .01
RECENT_DAYS, RECENT_YIELD, RECENT_LEAST = 30, 3, 3
# From this many days without an amount on, nobody can say how much was curtailed.
BLIND_DAYS = 10
WHOLE_YEAR = 335


@dataclass(frozen=True)
class Curtailed:
    """``lost``: ``{hour: kWh}`` that the systems could have given besides; ``blind``: the hours that were curtailed
    without saying by how much."""
    lost: dict
    blind: frozenset = frozenset()


def unusable(flows, storage, zone):
    """Why the counters cannot tell, None when they can. ``storage``: whether the house has one."""
    if not any(flows['solar']):
        return 'no_producers'
    if not any(flows['imported']):
        return 'no_grid'
    # Whether such a house feeds nothing in or only does not count it, nobody knows.
    if not any(flows['exported']):
        return 'no_export'
    if storage and not (any(flows['charged']) and any(flows['discharged'])):
        return 'no_battery'
    counters = (counter for flow in ('solar', 'imported', 'exported', 'charged', 'discharged') for counter in flows[flow])
    if any(_whole_numbers(counter) for counter in counters):
        return 'whole_kwh'
    made = [(sum(meter.values()), _stores(meter, zone)) for meter in flows['solar']]
    return 'own_storage' if sum(kwh for kwh, stores in made if stores) >= PART * sum(kwh for kwh, _ in made) > 0 else None


def find(flows, zone, sun=None, kwp=None, pause=None):
    """``Curtailed`` from the counters ``{flow: [{hour (UTC): kWh}, ...]}``, once ``unusable`` has nothing against them.

    ``sun``: ``{hour: share}``, the part of a year's solar generation of the country in every hour; ``kwp``: the entered
    power of all systems together; ``pause`` as for ``year.table``."""
    meters = [meter for meter in flows['solar'] if _high(meter) > 0]
    if not meters:
        return Curtailed({})
    around = {flow: _sum(flows[flow]) for flow in ('imported', 'exported', 'charged', 'discharged')}
    still = set().union(*(_stood_still(meter) for meter in meters))
    meters = [{hour: kwh for hour, kwh in meter.items() if hour not in still} for meter in meters]
    around['solar'] = together = _sum(meters)
    dates = {hour: hour.astimezone(zone).date() for hour in together}
    lost, blind = _System(together, around, dates, sun=sun, kwp=kwp).curtailed(pause)
    beside = defaultdict(float)
    comparable = [meter for meter in meters if not _stores(meter, zone)]
    for meter in comparable if len(comparable) > 1 else ():
        others = _sum(other for other in comparable if other is not meter)
        if sum(meter.values()) >= PART * sum(together.values()) and _high(others) >= .1 * _high(meter):
            for hour, kwh in _System(meter, around, dates, others=others).curtailed(pause)[0].items():
                beside[hour] += kwh
    lost.update(beside)
    made, missing = _by_day(together, dates), _by_day(lost, dates)
    least = min(DAY_KWH, DAY_SHARE * median([kwh for kwh in made.values() if kwh > 0] or [0.]))
    lost = {hour: kwh for hour, kwh in sorted(lost.items()) if missing[dates[hour]] >= least}
    return Curtailed(lost, frozenset(blind - set(lost)))


def _high(hours, least=.01):
    """A high hour of a counter: the 95 % quantile of its hours with yield, 0 without."""
    some = [value for value in hours.values() if value > least]
    return quantiles(some, n=20)[-1] if len(some) > 1 else 0.


def _whole_numbers(hours):
    """Whether a meter only counts whole kWh: an hour without a step then does not mean that nothing flowed."""
    some = [kwh for kwh in hours.values() if kwh]
    return bool(some) and all(abs(kwh - round(kwh)) < .001 for kwh in some)


def _stores(meter, zone):
    """Whether a solar meter also counts at night, what a storage behind the modules gives."""
    nights = {hour.astimezone(zone).date() for hour, kwh in meter.items()
              if kwh >= NIGHT_KWH and hour.astimezone(zone).hour in NIGHT}
    return len(nights) >= NIGHT_DAYS


def _stood_still(meter):
    """The hours without a step before an hour with more than the system can give, and that hour."""
    most, still, without = CATCH_UP * _high(meter), set(), []
    for hour in sorted(meter):
        if meter[hour] < .01:
            without.append(hour)
            continue
        if without and meter[hour] > most:
            still.update(without, (hour,))
        without = []
    return still


def _sum(counters):
    total = defaultdict(float)
    for counter in counters:
        for hour, kwh in counter.items():
            total[hour] += kwh
    return dict(total)


def _by_day(hours, dates):
    days = defaultdict(float)
    for hour, kwh in hours.items():
        days[dates[hour]] += kwh
    return days


class _System:
    """One counter of solar yield against ``others`` of the same house, else all of them against the ``sun``."""

    def __init__(self, meter, flows, dates, others=None, sun=None, kwp=None):
        self.meter, self.flows, self.dates, self.beside = meter, flows, dates, others is not None
        self.reference = others or sun
        self.kwp = kwp if sun else None
        self.top = _high(meter)
        self.limit = min(REST_KWH, REST_SHARE * self.top)
        self.bright = BRIGHT * (_high(self.reference, 0.) if self.reference else 1.)
        self.below, self.least_hours = BESIDE if self.beside else ALONE
        self.resting = {hour for hour, own in meter.items() if self._rests(hour, own)}
        self.days = defaultdict(list)
        for hour in meter:
            self.days[dates[hour]].append(hour)
        self._usual, self._weather, self._alive, self._load, self._needs = {}, {}, {}, {}, None

    def _rests(self, hour, own):
        flows, limit = self.flows, self.limit
        if hour not in flows['imported'] or hour not in flows['exported']:
            return False
        # A storage without values in this hour: only another system of the house can tell curtailing from clouds.
        storage = [flow for flow in (flows['charged'], flows['discharged']) if flow]
        if not self.beside and any(hour not in flow for flow in storage):
            return False
        used = [flows['imported'][hour], *(flow.get(hour, 0.) for flow in storage)]
        exported = flows['exported'][hour]
        if self.beside:
            return max(used) < limit and min(exported, own) < limit
        # A house always takes something: without any yield the counters stood still.
        return own > 0 and sum(used) + exported < min(limit, max(.03, ALONE_REST * own))

    def alive(self, hour):
        """Whether the system gave a good part of what was possible in this hour, or just what the house took."""
        if hour not in self._alive:
            own = self.meter.get(hour, 0.)
            self._alive[hour] = own >= self.limit and (hour in self.resting or (
                expected := self.expected(hour)) is not None and own >= ALIVE * expected)
        return self._alive[hour]

    def off(self, hour):
        """Whether the system showed no sign of life for longer than a curtailed one: then nothing held it back."""
        waited = [next((step for step in range(1, OFF_HOURS) if self.alive(hour + direction * step)), OFF_HOURS)
                  for direction in (-HOUR, HOUR)]
        return sum(waited) > OFF_HOURS

    def _sun(self, hour):
        return self.reference.get(hour, 0.) if self.reference else 1.

    def usual(self, hour):
        """``(yield per sun, high yield, share of curtailed days)`` at this hour of the days around."""
        if hour not in self._usual:
            days = [other for step in range(-AROUND, AROUND + 1)
                    if step and (other := hour + DAY * step) in self.meter and self._sun(other) >= self.bright]
            free = [other for other in days if other not in self.resting]
            ratio = high = None
            if len(free) >= SAMPLES:
                ratio = median(self.meter[other] / self._sun(other) for other in free)
                high = sorted(self.meter[other] for other in free)[int(.9 * (len(free) - 1) + .5)]
            self._usual[hour] = ratio, high, 1 - len(free) / len(days) if days else 1.
        return self._usual[hour]

    def weather(self, hour):
        """The free hours of this day against the usual ones; 1 with too few of them."""
        day = self.dates[hour]
        if day not in self._weather:
            real = usual = whole = 0.
            for other in self.days[day]:
                if self._sun(other) < self.bright or self.usual(other)[0] is None:
                    continue
                kwh = self.usual(other)[0] * self._sun(other)
                whole += kwh
                if other not in self.resting and kwh > .1 * self.top:
                    real += self.meter[other]
                    usual += kwh
            self._weather[day] = min(max(real / usual, WEATHER[0]), WEATHER[1]) \
                if usual > 0 and usual >= FREE_SHARE * whole else 1.
        return self._weather[day]

    def expected(self, hour):
        """The kWh this hour could have given, 0 while the sun says nothing, None when nothing tells."""
        if self._sun(hour) < self.bright:
            return 0.
        ratio, high, curtailed_days = self.usual(hour)
        if ratio is None or not self.beside and curtailed_days >= MOSTLY:
            return self.kwp * USUAL_YIELD * self._sun(hour) if self.kwp else None
        return min(ratio * self._sun(hour) * (1. if self.beside else self.weather(hour)), 1.1 * high)

    def _missing(self, hour):
        """What an hour lacks, 0 for one that gave about what was expected, None when nothing tells."""
        expected, own = self.expected(hour), self.meter[hour]
        if expected is None:
            return None
        return expected - own if own < self.below * expected and expected - own >= LEAST_KWH else 0.

    def load(self, day):
        """What the house usually takes in an hour of the days around: known where the systems alone were not enough."""
        if self._needs is None:
            self._needs = defaultdict(list)
            for hour, made in self.flows['solar'].items():
                bought, given, sold, stored = (self.flows[flow].get(hour, 0.) for flow in
                                               ('imported', 'discharged', 'exported', 'charged'))
                if made > 0 and max(bought, given) >= self.limit:
                    self._needs[self.dates[hour]].append(made + bought + given - sold - stored)
        if day not in self._load:
            some = [kwh for step in range(-AROUND, AROUND + 1) for kwh in self._needs.get(day + DAY * step, ())]
            self._load[day] = median(some) if some else inf
        return self._load[day]

    def _surplus_taken(self, hours, full):
        """The days of ``hours`` on which something took just the surplus: the house took far more than usual then, or
        in the days around as often without lacking anything, ``full``: ``{day: hours}``."""
        days = defaultdict(list)
        for hour in hours:
            days[self.dates[hour]].append(self.meter[hour])

        def around(counts, day):
            return sum(counts.get(day + DAY * step, 0) for step in range(-AROUND, AROUND + 1))

        low = {day: len(some) for day, some in days.items()}
        return {day for day, some in days.items()
                if median(some) > MUCH * self.load(day) or around(full, day) >= around(low, day)}

    def curtailed(self, pause=None):
        lost, blind, full = {}, set(), defaultdict(int)
        for count, hour in enumerate(self.resting):
            if pause is not None and count % PAUSE_HOURS == 0:
                pause()
            missing = self._missing(hour)
            # All systems together give the house its power anyway; a single one may also be off.
            if missing and not (self.beside and self.off(hour)):
                lost[hour] = missing
            elif missing is None and self.meter[hour] > .1 * self.top:
                blind.add(hour)
            elif missing == 0. and self.meter[hour] > MUCH * self.load(self.dates[hour]):
                full[self.dates[hour]] += 1
        # It begins and ends within an hour, which is curtailed for a part of it.
        for hour in list(lost):
            for other in (hour - HOUR, hour + HOUR):
                if other in lost or other in self.resting or other not in self.meter \
                        or self.flows['imported'].get(other, 1.) > 2 * REST_KWH:
                    continue
                if missing := self._missing(other):
                    lost[other] = missing
        lost = {hour: kwh for hour, kwh in lost.items() if self._run(hour, lost) >= self.least_hours}
        # A few hours alone, in which the house just takes what the systems give, happen on any day.
        blind = {hour for hour in blind if self._run(hour, blind) >= self.least_hours}
        taken, unclear = self._surplus_taken(lost, full), self._surplus_taken(blind, full)
        return ({hour: kwh for hour, kwh in lost.items() if self.dates[hour] not in taken},
                {hour for hour in blind if self.dates[hour] not in unclear})

    @staticmethod
    def _run(hour, hours):
        """How many hours in a row belong to this one."""
        length = 1
        for step in (-HOUR, HOUR):
            other = hour + step
            while other in hours:
                length += 1
                other += step
        return length


def limited(flows):
    """Whether the house feeds nothing noteworthy into the grid."""
    return sum(sum(counter.values()) for counter in flows['exported']) \
        < NO_FEED_SHARE * sum(sum(counter.values()) for counter in flows['solar'])


def _reasons(hours, flows, prices, soc, no_feed_in):
    """``{hour: why}`` nothing took the power: 'silent' (the storage gave no values), 'blocked' (it had room and did not
    charge), 'limit' (the house never feeds in), 'price' (the exchange paid nothing), 'full', 'idle' (it did not charge,
    how full it was is unknown) and 'open' without a storage."""
    storage = [_sum(flows[flow]) for flow in ('charged', 'discharged') if flows[flow]]
    levels = sorted(soc.values())
    full = FULL * levels[int(.98 * (len(levels) - 1))] if levels else 0.

    def why(hour):
        if any(hour not in flow for flow in storage):
            return 'silent'
        if storage and hour in soc and soc[hour] < full:
            return 'blocked'
        if no_feed_in:
            return 'limit'
        if prices.get(hour, 1.) <= 0:
            return 'price'
        return 'open' if not storage else 'full' if hour in soc else 'idle'

    return {hour: why(hour) for hour in hours}


def _periods(days):
    """``[{from, to, kwh, why}]`` of ``{day: {why: kWh}}``, the days close to each other in one; ``why``: the main
    reason."""
    periods = []
    for day in sorted(days):
        if not periods or (day - periods[-1][-1]).days > TOGETHER_DAYS:
            periods.append([])
        periods[-1].append(day)
    result = []
    for period in periods:
        reasons = defaultdict(float)
        for day in period:
            for why, kwh in days[day].items():
                reasons[why] += kwh
        result.append({'from': period[0].isoformat(), 'to': period[-1].isoformat(),
                       'kwh': round(sum(reasons.values()), 1), 'why': max(reasons, key=reasons.get)})
    return result


def _weeks(days, unwanted, first, today):
    """``[[monday, kWh not meant to be, kWh meant to be]]`` of every week from ``first`` to ``today``."""
    monday = first - timedelta(days=first.weekday())
    weeks = {monday + timedelta(weeks=week): [0., 0.] for week in range((today - monday).days // 7 + 1)}
    for day, parts in days.items():
        week = weeks[day - timedelta(days=day.weekday())]
        lost = sum(unwanted.get(day, {}).values())
        week[0] += lost
        week[1] += sum(parts.values()) - lost
    return [[start.isoformat(), round(lost, 1), round(meant, 1)] for start, (lost, meant) in weeks.items()]


def describe(found, flows, now, zone, prices=None, soc=None, feed_in=0., selling=False, sun=False):
    """What the pages say about it, ready to be stored; ``state`` as in ``_state``. ``needs`` says what is missing for an
    amount: 'sun' or 'size', the right entry of the systems in EOS; None with an amount.

    ``prices``: ``{hour: EUR/kWh}`` of the exchange, ``soc``: ``{hour: charge of the storage in %}``, ``feed_in``: what a
    kWh fed in brings in EUR, the price of the exchange instead while ``selling``, ``sun``: whether ``find`` had it."""
    prices, no_feed_in = prices or {}, limited(flows)
    reasons = _reasons(found.lost, flows, prices, soc or {}, no_feed_in)
    today = now.astimezone(zone).date()
    days, unwanted, money = {}, {}, 0.
    for hour, kwh in found.lost.items():
        day, why = hour.astimezone(zone).date(), reasons[hour]
        days.setdefault(day, defaultdict(float))[why] += kwh
        if why not in WANTED:
            unwanted.setdefault(day, defaultdict(float))[why] += kwh
            money += kwh * (max(0., prices.get(hour, 0.)) if selling else feed_in)
    recent = [sum(parts.values()) for day, parts in unwanted.items() if (today - day).days <= RECENT_DAYS]
    times = _periods(unwanted)
    # A house that never feeds in is curtailed all summer: only the times that were not meant to be are named there.
    named = times if no_feed_in else _periods(days)
    solar = _sum(flows['solar'])
    made = _by_day(solar, {hour: hour.astimezone(zone).date() for hour in solar})
    first = min(made)
    result = {'no_feed_in': no_feed_in, 'storage': any(flows['charged']), 'from': first.isoformat(),
              'whole_year': (today - first).days >= WHOLE_YEAR, 'days': len(days), 'recent_days': len(recent),
              'blind_days': len({hour.astimezone(zone).date() for hour in found.blind}),
              'kwh': round(sum(found.lost.values()), 1), 'recent_kwh': round(sum(recent), 1),
              'unwanted_kwh': round(sum(sum(parts.values()) for parts in unwanted.values()), 1), 'eur': round(money, 1),
              # The first day of the latest and of the largest time that was not meant to be: a finding is known by it.
              'recent_since': times[-1]['from'] if times else None,
              'unwanted_since': max(times, key=lambda time: time['kwh'])['from'] if times else None,
              'weeks': _weeks(days, unwanted, first, today),
              'periods': sorted(named, key=lambda time: -time['kwh'])[:PERIODS]}
    state = _state(result, sum(made.values()), len(made), sun)
    if state in ('uncounted', 'unclear'):
        # A part of it is no amount, and nothing found on days that say nothing is not nothing.
        result.update(kwh=None, recent_kwh=None, unwanted_kwh=None, eur=None)
        return {'state': state, 'needs': 'size' if sun else 'sun', **result}
    return {'state': state, 'needs': None, **result}


def _state(numbers, made, days, sun):
    """'uncounted' (the house never feeds in and is curtailed without an amount), 'recent' (not meant to be, in the last
    days), 'none' (nothing worth a word), 'unclear' (nobody can say whether there was any), 'limited' (the house never
    feeds in), 'unwanted' or 'wanted'. ``made``: the kWh of all ``days`` with yield."""
    if numbers['no_feed_in'] and numbers['blind_days'] > max(BLIND_DAYS, numbers['days']):
        return 'uncounted'
    if numbers['recent_days'] >= RECENT_LEAST and numbers['recent_kwh'] >= RECENT_YIELD * made / days > 0:
        return 'recent'
    much = NOTICEABLE * made
    if not numbers['kwh'] or numbers['kwh'] < much:
        # Without the sun of the country a house that uses all of its solar power looks like one that is held back.
        silent = numbers['blind_days'] > BLIND_DAYS or numbers['no_feed_in'] and not sun
        return 'unclear' if silent else 'none'
    if numbers['no_feed_in']:
        return 'limited'
    return 'unwanted' if numbers['unwanted_kwh'] >= min(much, numbers['kwh'] / 2) else 'wanted'


def worthless(described):
    """Whether the surplus brings nothing: the house may not feed in and is curtailed for it."""
    return described['state'] not in ('unknown', 'none', 'unclear') and described['no_feed_in']
