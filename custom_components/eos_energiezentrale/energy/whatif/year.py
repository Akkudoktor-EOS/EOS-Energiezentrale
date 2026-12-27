"""What more solar, more storage or another tariff would bring, worked out with the measured hours of a house."""
from dataclasses import dataclass, field, replace
from datetime import timedelta
from statistics import mean, median

from ..sdk.nights import LEAST_BASE_W, SOUTHERN_WARM_MONTHS, WARM_MONTHS
from .planner import Battery, grid_cost

VAT = 1.19
# An hour of the day belongs to a window of the network fee from this difference to the usual surcharge on, in EUR/kWh.
WINDOW = .01
# A tariff is read from the latest recorded prices: the longest of these windows that fits, first closely, then roughly.
WINDOWS = (60, 45, 30, 21, 14, 10, 7, 5, 3)
# Share of the hours that must meet a price, and how closely the surcharge must follow the market price on average.
READINGS = ((.97, .0015), (.9, .005))
# A price is met within this, in EUR/kWh.
SAME = .002
# A window shorter than SHORT days counts only after a single change: the BEFORE days before it must fit a tariff of the
# same kind.
SHORT, BEFORE = 14, 14
MONTH_HOURS = 30 * 24
# From this many days on the measured hours stand for a year.
WHOLE_YEAR = 335
SOLAR_STEPS = (0, 2, 4, 6, 8)
STORAGE_STEPS = (0, 5, 10, 15)
SIZES = (0, 5, 10, 20, 30, 40)
# A new kWp delivers about USUAL_YIELD kWh in a year. The own roof per entered kWp counts while it is plausible: a whole
# year within YEAR_RANGE kWh (GERMAN_RANGE in Germany), less than a year within PART_RANGE times what the usual kWp
# would have delivered then. Outside that, the entry or the yield meter is wrong.
USUAL_YIELD, GERMAN_RANGE, YEAR_RANGE, PART_RANGE = 950., (600., 1300.), (600., 2000.), (.6, 1.5)
# Up to this many kWp a system hangs at a balcony or a wall: its yield says little about a new kWp on a roof.
BALCONY_KWP = 2.
# A house that feeds in less than this share of its yield throttles its roof or uses all of it.
NO_FEED_SHARE = .02


@dataclass(frozen=True)
class Tariff:
    """``kind``: 'fixed' (one price), 'hours' (a price per hour of the day), 'week' (a price per hour of weekdays,
    Saturdays and Sundays), 'dynamic' (market price plus surcharge) or 'unknown'. ``by_hour``: the price or the surcharge
    of each local hour, for 'week' of the 24 hours of each kind of day, gross in EUR/kWh."""
    kind: str
    by_hour: tuple = ()

    @property
    def usual(self):
        return median(self.by_hour)

    @property
    def windows(self):
        """``{local hour: difference to the usual surcharge}`` of the cheaper and dearer hours."""
        return {hour: value - self.usual for hour, value in enumerate(self.by_hour) if abs(value - self.usual) > WINDOW}


# A first system costs more per kWp or kWh: it also needs an inverter, a scaffold and its connection.
FIRST_SOLAR_COST, FIRST_STORAGE_COST = 1400., 500.


@dataclass(frozen=True)
class Assumptions:
    """What cannot be measured. Everything gross in EUR; the person can change it on the page."""
    fixed_price: float = .35
    # What today's roof gets for each kWh it feeds in, and what modules added now get: the rate for new roofs of 2027.
    feed_in: float = .078
    new_feed_in: float = .07
    surcharge: float = .185
    # Typical windows of the network fee under section 14a EnWG, module 3, and the yearly reduction of module 1.
    windows: dict = field(default_factory=lambda: {**{hour: -.062 for hour in range(0, 6)},
                                                   **{hour: .037 for hour in range(17, 21)}})
    reduction: float = 125.
    marketing_fee: float = 140.
    # Usual costs of more solar per kWp and of more storage per kWh; only for the years until it is paid.
    solar_cost: float = 1000.
    storage_cost: float = 300.


def day_kind(date):
    """0 for Monday to Friday, 1 for a Saturday, 2 for a Sunday."""
    return max(0, date.weekday() - 4)


def read_tariff(prices, market, local_time):
    """The tariff behind the latest recorded prices, so that a price change or one by weekday is found. ``prices`` and
    ``market``: ``{hour: EUR/kWh}``; ``local_time`` of an hour: ``(day_kind, hour of the day)``."""
    if not prices:
        return Tariff('unknown')
    newest, times = max(prices), {hour: local_time(hour) for hour in prices}

    def between(first, last):
        """The prices of the days ``first`` to ``last`` back from the newest."""
        return {hour: price for hour, price in prices.items()
                if newest - timedelta(days=first) < hour <= newest - timedelta(days=last)}

    for share, rest in READINGS:
        for days in WINDOWS:
            tariff = _fitting(between(days, 0), times, market, share, rest)
            if tariff is None:
                continue
            if days < SHORT:
                before = between(days + 1 + BEFORE, days + 1)
                earlier = len(before) >= 72 and _fitting(before, times, market, *READINGS[-1])
                # Without three days before there is nothing to compare with.
                if len(before) >= 72 and (earlier is None or earlier.kind != tariff.kind):
                    continue
            return tariff
    return Tariff('unknown')


def _fitting(prices, times, market, share, rest):
    """The simplest tariff that ``share`` of the ``prices`` meet, or a market price plus surcharge that they follow with
    ``rest`` on average; None without one."""
    by_hour, by_time = {}, {}
    for hour, price in prices.items():
        by_hour.setdefault(times[hour][1], []).append(price)
        by_time.setdefault(times[hour], []).append(price)
    if len(by_hour) < 24 or any(len(rows) < 3 for rows in by_hour.values()):
        return None

    def met(expected):
        return sum(abs(price - expected(times[hour])) < SAME for hour, price in prices.items()) >= share * len(prices)

    usual = median(prices.values())
    if met(lambda time: usual):
        return Tariff('fixed', (usual,) * 24)
    plain = [median(by_hour[hour]) for hour in range(24)]
    if met(lambda time: plain[time[1]]):
        return Tariff('hours', tuple(plain))
    if len(by_time) == 72 and all(len(rows) >= 2 for rows in by_time.values()):
        week = {time: median(rows) for time, rows in by_time.items()}
        if met(week.get):
            return Tariff('week', tuple(week[kind, hour] for kind in range(3) for hour in range(24)))
    pairs = {}
    for hour, price in prices.items():
        if market.get(hour) is not None:
            pairs.setdefault(times[hour][1], []).append(price - VAT * market[hour])
    if len(pairs) < 24 or any(len(rows) < 3 for rows in pairs.values()):
        return None
    added = [median(pairs[hour]) for hour in range(24)]
    distance = [abs(value - added[hour]) for hour in range(24) for value in pairs[hour]]
    return Tariff('dynamic', tuple(added)) if sum(distance) / len(distance) < rest else None


@dataclass(frozen=True)
class Year:
    """The hours of up to a year without gaps. ``local``: ``((year, month), local hour)`` per hour; the rest in kWh.
    ``roof``: the part of ``solar`` of the meters that counted no storage, None where all of them count only solar.
    ``lost``: what the systems could have given besides (``curtailment``), empty where nothing was looked for."""
    local: tuple
    load: tuple
    solar: tuple
    imported: tuple
    exported: tuple
    discharged: tuple
    # Market price per hour in EUR/kWh, None while it was not loaded.
    market: tuple | None = None
    # What solar power brought on average on the market over these months, in EUR/kWh.
    market_value: float | None = None
    # The ``day_kind`` of each hour, for a price by weekday.
    day_kinds: tuple = ()
    roof: tuple | None = None
    lost: tuple = ()

    def last(self, hours):
        parts = (self.local, self.load, self.solar, self.imported, self.exported, self.discharged, self.market)
        return Year(*(None if values is None else values[-hours:] for values in parts), self.market_value,
                    self.day_kinds[-hours:], None if self.roof is None else self.roof[-hours:], self.lost[-hours:])

    @property
    def available(self):
        """The solar power that was there: what the meters counted and what was curtailed."""
        return tuple(map(sum, zip(self.solar, self.lost))) if any(self.lost) else self.solar

    @property
    def months(self):
        """The first hour of each month and the end."""
        changes = [i for i in range(1, len(self.local)) if self.local[i][0] != self.local[i - 1][0]]
        return [0] + changes + [len(self.local)]


def buy_prices(year, tariff):
    if tariff.kind == 'dynamic':
        return [VAT * spot + tariff.by_hour[hour] for spot, (_, hour) in zip(year.market, year.local)]
    if tariff.kind == 'week':
        return [tariff.by_hour[24 * kind + hour] for (_, hour), kind in zip(year.local, year.day_kinds)]
    return [tariff.by_hour[hour] for _, hour in year.local]


def solar_market_value(market, generation):
    """What solar power brought on average on the market: prices ``{hour: EUR/kWh}`` weighted with the solar generation
    of the whole country ``{hour: MWh}``, the way the official yearly market value is made. None without data."""
    hours = [hour for hour in generation if hour in market]
    total = sum(generation[hour] for hour in hours)
    return sum(market[hour] * generation[hour] for hour in hours) / total if total else None


def marketing_prices(year, value):
    """Direct marketing: market price plus premium, nothing at negative prices. The premium fills up to ``value`` (the
    feed-in rate plus 0.4 ct) what solar power brought on average in the year."""
    premium = max(0., value - year.market_value)
    return [spot + premium if spot > 0 else 0. for spot in year.market]


def own_key(own, selling):
    """Which of ``tariffs`` is the one of today; 'own' when it is none of the usual ones, None when it is unknown."""
    if own.kind == 'unknown':
        return None
    if own.kind == 'dynamic' and own.windows:
        return 'marketing' if selling else 'section14a'
    return 'own' if selling or own.kind in ('hours', 'week') else own.kind


def tariffs(year, own, assumptions, selling=False, germany=True, steerable=True):
    """``{name: (buy, sell, months or None, sell of new modules)}`` of what is compared. Without market prices only
    'fixed' and a tariff of today that does not follow the market; outside Germany neither section 14a nor direct
    marketing. Without a device to dim (``steerable``) direct marketing goes with the plain dynamic price."""
    count = len(year.local)
    fixed = own.by_hour[0] if own.kind == 'fixed' else assumptions.fixed_price
    flat, new_flat = [assumptions.feed_in] * count, [assumptions.new_feed_in] * count

    def marketed(rate):
        """Direct marketing of a roof that would get ``rate`` for each kWh without it."""
        return marketing_prices(year, rate + .004) if rate > 0 else [0.] * count

    result = {'fixed': ([fixed] * count, flat, None, new_flat)}
    sells = selling and year.market is not None and year.market_value is not None
    if own_key(own, selling) == 'own' and (own.kind != 'dynamic' or year.market is not None):
        result['own'] = (buy_prices(year, own), marketed(assumptions.feed_in) if sells else flat,
                         year.months if sells else None, marketed(assumptions.new_feed_in) if sells else new_flat)
    if year.market is None:
        return result
    usual = own.usual if own.kind == 'dynamic' else assumptions.surcharge
    windows = own.windows if own.kind == 'dynamic' and own.windows else assumptions.windows
    plain = Tariff('dynamic', (usual,) * 24)
    section14a = Tariff('dynamic', tuple(usual + windows.get(hour, 0.) for hour in range(24)))
    result['dynamic'] = (buy_prices(year, plain), flat, None, new_flat)
    if germany:
        result['section14a'] = (buy_prices(year, section14a), flat, None, new_flat)
        if any(year.solar) and year.market_value is not None:
            buy = result['section14a' if steerable else 'dynamic'][0]
            result['marketing'] = (buy, marketed(assumptions.feed_in), year.months, marketed(assumptions.new_feed_in))
    return result


def enlarged(battery, size):
    """The same inverter with ``size`` kWh; a house without a battery gets one that is full in two hours."""
    if size <= 0:
        return None
    if battery is None:
        power = min(10., max(2.5, size / 2))
        return Battery(size, power, power)
    return replace(battery, size=size)


def feeds_in(year):
    """Whether the house feeds any noteworthy part of its solar yield into the grid."""
    return sum(year.exported) >= NO_FEED_SHARE * sum(year.solar)


def installed_kwp(year, kwp, share=None, germany=True):
    """The kWp of today's roof, 0 without solar: the entered ``kwp`` while that fits the yield, else as many usual kWp
    as the yield takes."""
    produced = sum(year.available)
    if produced <= 0:
        return 0.
    if kwp and _plausible(year, produced / kwp, share, germany):
        return kwp
    return produced / (USUAL_YIELD * (sum(share) if share else len(year.solar) / 8760))


def solar_per_kwp(year, kwp, share=None, germany=True, storage_kwp=0.):
    """The kWh one more kWp would have delivered in every hour, None without a basis.

    The own roof per entered kWp while that is plausible. Else a usual kWp with the sun of the whole country, spread
    over the hours like the own roof where there is one; a balcony system counts as no roof. ``share``: the part of a
    year's solar generation of the country that falls into every hour. Without it less than a year cannot be judged, the
    entry counts, and so does a balcony.

    A meter that also counted a storage would give new modules a yield at night, so only ``year.roof`` counts then, with
    what is entered besides ``storage_kwp``. Where no other meter is left and ``share`` is unknown, all have to do."""
    if year.roof is not None and (share or any(year.roof)):
        others = kwp - storage_kwp if kwp else 0.
        year, kwp = replace(year, solar=year.roof), others if others > 0 else None
    produced = sum(year.available)
    balcony = share and 0 < installed_kwp(year, kwp, share, germany) <= BALCONY_KWP
    if produced > 0 and not balcony and (share or kwp and _plausible(year, produced / kwp, share, germany)):
        own = installed_kwp(year, kwp, share, germany)
        return tuple(value / own for value in year.available)
    return tuple(USUAL_YIELD * value for value in share) if share else None


def _plausible(year, yielded, share, germany):
    """Whether one kWp can have delivered ``yielded`` kWh in the measured time. Where nothing is fed in, a roof may be
    throttled, so that a small yield says nothing about the entry."""
    if len(year.solar) >= WHOLE_YEAR * 24:
        low, high = GERMAN_RANGE if germany else YEAR_RANGE
        yielded = yielded * 8760 / len(year.solar)
    elif share:
        usual = USUAL_YIELD * sum(share)
        low, high = PART_RANGE[0] * usual, PART_RANGE[1] * usual
    else:
        return True
    return (low if feeds_in(year) else 0.) <= yielded <= high


def with_solar(year, kwp, new):
    """The available solar power with ``kwp`` more; ``new``: the kWh of one more kWp in every hour
    (``solar_per_kwp``)."""
    if not kwp:
        return list(year.available)
    return [value + kwp * one for value, one in zip(year.available, new)]


def battery_sizes(now):
    """The sizes on the page in kWh as sold: the usual ones below today's, today's, and the steps above it."""
    return sorted({size for size in SIZES if size < now - 1} | {round(now + step, 1) for step in STORAGE_STEPS})


def table(year, battery, tariff, new, usable=.94, pause=None, own=0.):
    """Grid costs for every combination of more solar (rows) and size of the battery (columns); without ``new``
    (``solar_per_kwp``) only the row without more solar. ``own``: the kWp of today's roof (``installed_kwp``); with more
    of them every kWh fed in gets the rate of its roof's share.

    ``battery.size`` is what can be used; the sizes returned are those on the label, ``usable`` is the share between.
    ``pause`` is called after every row: pure Python holds the interpreter, so the caller lets others run there and
    may stop the work by raising."""
    buy, sell, months, later = tariff
    sizes = battery_sizes(battery.size / usable if battery else 0.)
    rows = SOLAR_STEPS if new else (0,)
    costs = []
    for kwp in rows:
        net = [load - solar for load, solar in zip(year.load, with_solar(year, kwp, new))]
        paid = sell if not kwp else [(own * old + kwp * added) / (own + kwp) for old, added in zip(sell, later)]
        costs.append([grid_cost(net, buy, paid, enlarged(battery, size * usable), months) for size in sizes])
        if pause is not None:
            pause()
    return {'solar': list(rows), 'sizes': sizes, 'costs': costs}


def saved(year, buy, sell):
    """What the system saves: the consumption at the price of its hour minus the real grid costs."""
    return (sum(kwh * price for kwh, price in zip(year.load, buy))
            - sum(kwh * price for kwh, price in zip(year.imported, buy))
            + sum(kwh * price for kwh, price in zip(year.exported, sell)))


def days(year):
    """The hours of each local day as ranges; the days of the clock change have 23 or 25."""
    starts = [0] + [i for i in range(1, len(year.local)) if year.local[i][1] < year.local[i - 1][1]] + [len(year.local)]
    return [range(first, last) for first, last in zip(starts, starts[1:])]


# A solar system that no meter counts shows on sunny days: the house then seems to take less at noon than at night. A day
# is sunny when the known roofs yield at least this share of what they do on a very good day.
SUNNY_SHARE, SUNNY_DAYS, NOON_HOURS, NOON_BELOW, ODD_DAYS = .5, 20, range(10, 16), .8, .25


def solar_missing(year, south=False):
    """Whether on many sunny days the house takes less at noon than at night, as with a solar system that the meters do
    not count. The night is the median of the lowest hour before 5 o'clock of the warm days, without heating in it."""
    spans = days(year)
    made = [sum(year.solar[i] for i in day) for day in spans]
    if not any(made):
        return False
    sunny = SUNNY_SHARE * sorted(made)[int(.95 * len(made))]
    warm = SOUTHERN_WARM_MONTHS if south else WARM_MONTHS
    lowest = [min(values) for day in spans if year.local[day[0]][0][1] in warm
              if (values := [year.load[i] for i in day if year.local[i][1] < 5])]
    if not lowest or (night := median(lowest)) * 1000 < LEAST_BASE_W:
        return False
    noon = [mean(values) for day, amount in zip(spans, made) if amount >= sunny
            if (values := [year.load[i] for i in day if year.local[i][1] in NOON_HOURS])]
    return len(noon) >= SUNNY_DAYS and sum(value < NOON_BELOW * night for value in noon) > ODD_DAYS * len(noon)


def daily_work(year, solar, buy, trade, gain=.93, give=.93):
    """How much a battery of any size would have had to hold on each day, in kWh: either what the house needs beyond the
    sun in hours that are dearer than charging in the cheapest six, or the surplus from the roof, whichever is more.
    Without direct marketing (``trade``) only the surplus counts that the house needs itself on that day."""
    result = []
    for day in days(year):
        cheapest = sorted(buy[i] for i in day)[:6]
        low = sum(cheapest) / len(cheapest)
        missing = {i: max(0., year.load[i] - solar[i]) for i in day}
        dear = sum(kwh for i, kwh in missing.items() if buy[i] * gain * give > low) / give
        surplus = sum(max(0., solar[i] - year.load[i]) for i in day) * gain
        result.append(max(dear, surplus if trade else min(surplus, sum(missing.values()) / give)))
    return result
