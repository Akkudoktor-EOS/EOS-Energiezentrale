"""Everything the areas "Was wäre, wenn?" and "Mein Tarif" show, worked out in one go; the page only looks it up."""
from dataclasses import dataclass, replace

from . import year as y

MONTH_DAYS = 30
# Kilowatt hours are only worth a tip when they save at least this much in a year and are paid back within this time.
WORTHWHILE, PAID_WITHIN = 20., 20.
# More storage is not worth it when the next kWh brings less than this share of what the first ones bring.
ENOUGH = .15
# The calculation must meet the meter of the last month this closely, measured against all the money that went over the
# meter, both ways, but against at least LEAST_MOVED EUR; else the page says that it is only a rough guide.
CLOSE, LEAST_MOVED = .25, 40.
FEED_STEPS = (100, 200, 300, 400, 600, 800, 1000, 1200)
BALCONY_STEPS = (400, 800, 1200, 2000)
# A balcony system may feed in at most this much, in W.
BALCONY_LIMIT = 800.


@dataclass(frozen=True)
class Plant:
    """``battery`` with what can be used of it, or None; ``usable``: its share of the size on the label; ``kwp``: the
    entered solar power or None; ``selling``: whether feed-in is paid by the market; ``steerable``: whether the house has
    a device that section 14a may dim; ``south``: south of the equator; ``storage_kwp``: what of ``kwp`` is entered for
    meters that also counted a storage."""
    battery: object
    usable: float
    kwp: float | None
    selling: bool
    germany: bool = True
    steerable: bool = True
    south: bool = False
    storage_kwp: float = 0.


def tail(year, days=MONTH_DAYS):
    return year.last(days * 24)


def net(year, solar=None):
    return [load - sun for load, sun in zip(year.load, solar or year.solar)]


def metered(year, tariff):
    """``(cost, money moved)`` of the electricity really used at this tariff: what was bought less what was sold, and
    both added up."""
    buy, sell = tariff[:2]
    bought = sum(a * b for a, b in zip(year.imported, buy))
    sold = sum(a * b for a, b in zip(year.exported, sell))
    return bought - sold, abs(bought) + abs(sold)


def proof(calculated, real, moved):
    """The calculation of the last month against the meter."""
    return {'calculated': round(calculated), 'metered': round(real),
            'close': abs(real - calculated) <= CLOSE * max(moved, LEAST_MOVED)}


def as_measured(year, table, now, plant, tariff):
    """What today's system costs in the calculation with the solar power that the meters counted: the proof against the
    meter needs it without what was curtailed."""
    if not any(year.lost):
        return table['costs'][0][now]
    return y.table(replace(year, lost=()), plant.battery, tariff, None, plant.usable)['costs'][0][now]


def savings(costs, now):
    """The costs of today minus those of every combination; the row without more solar and the column of today are 0."""
    today = costs[0][now]
    return [[round(today - cost, 1) for cost in row] for row in costs]


def enough(row, sizes, now):
    """Whether today's battery is big enough: what the next step brings per kWh against the first step from nothing."""
    first = (row[1] - row[0]) / (sizes[1] - sizes[0])
    following = (row[now + 1] - row[now]) / (sizes[now + 1] - sizes[now])
    return now > 0 and following < ENOUGH * first


def best_step(table, now, assumptions):
    """The one step that pays for itself soonest, ``{solar, storage, year, paid}``; None when nothing is worthwhile."""
    options = [(row[now], kwp, 0., kwp * assumptions.solar_cost)
               for kwp, row in zip(table['solar'], table['saved']) if kwp]
    options += [(value, 0, size - table['sizes'][now], (size - table['sizes'][now]) * assumptions.storage_cost)
                for size, value in zip(table['sizes'][now + 1:], table['saved'][0][now + 1:])]
    options = [(cost / value, value, kwp, storage) for value, kwp, storage, cost in options if value >= WORTHWHILE]
    if not options:
        return None
    paid, value, kwp, storage = min(options)
    if paid > PAID_WITHIN:
        return None
    # Of the solar steps with nearly the same time take the middle one, not the smallest: 4 kWp are a usual size.
    if kwp and 4 in table['solar']:
        row = table['saved'][table['solar'].index(4)][now]
        if 4 * assumptions.solar_cost / row <= paid * 1.25:
            paid, value, kwp = 4 * assumptions.solar_cost / row, row, 4
    return {'solar': kwp, 'storage': round(storage, 1), 'year': round(value), 'paid': round(paid, 1)}


def stays(load, feed):
    """The share of the power fed in that the house uses itself; both in the same unit per interval."""
    total = sum(feed)
    return round(sum(min(a, b) for a, b in zip(load, feed)) / total, 3) if total else None


def day_profile(year, values):
    """The mean of ``values`` of the hours per local hour of the day."""
    sums, counts = [0.] * 24, [0] * 24
    for (_, hour), value in zip(year.local, values):
        sums[hour] += value
        counts[hour] += 1
    return [round(total / count) if count else 0 for total, count in zip(sums, counts)]


def feed(year, short_load, new):
    """Constant feed-in from the short intervals of the last days (``short_load`` in W), a balcony system from the
    hours of the year and what a new kWp delivers in them (``year.solar_per_kwp``)."""
    result = {'steps': FEED_STEPS, 'constant': None, 'balcony_steps': BALCONY_STEPS, 'balcony': None,
              'balcony_day': None}
    if short_load:
        result['constant'] = [stays(short_load, [watts] * len(short_load)) for watts in FEED_STEPS]
    if new:
        load = [value * 1000 for value in year.load]
        # kWh per kWp times Wp is Wh of the hour, so the mean power in W.
        powers = [[min(BALCONY_LIMIT, one * watts) for one in new] for watts in BALCONY_STEPS]
        result['balcony'] = [stays(load, power) for power in powers]
        result['balcony_day'] = [day_profile(year, power) for power in powers]
    return result


def what_if(year, facts, plant, own, assumptions, short_load=(), share=None, pause=None):
    """The whole answer. ``own``: the tariff read from the prices; ``share``: the part of a year's solar generation of
    the whole country in every hour, see ``year.solar_per_kwp``; ``pause``: see ``year.table``.

    The tariffs and the yield of new modules are made once for the whole year; the last month is a part of it."""
    new = y.solar_per_kwp(year, plant.kwp, share, plant.germany, plant.storage_kwp)
    roof = y.installed_kwp(year, plant.kwp, share, plant.germany)
    offers = y.tariffs(year, own, assumptions, plant.selling, plant.germany, plant.steerable)
    # Without market prices the tariff of today may be known and still not be calculable.
    today = y.own_key(own, plant.selling)
    today = today if today in offers else None
    month = tail(year)
    hours = len(month.load)
    spans = (('year', year, new, offers),
             ('month', month, new and new[-hours:],
              {key: (buy[-hours:], sell[-hours:], months and month.months, later[-hours:])
               for key, (buy, sell, months, later) in offers.items()}))
    period = {'from': facts['from'].isoformat(), 'to': facts['to'].isoformat(), 'days': facts['days'],
              'measured': facts['measured'], 'whole_year': facts['days'] >= y.WHOLE_YEAR}
    # A house without solar says nothing about the sun; without that of the country no system can be judged.
    result = {'period': period, 'own': today, 'load': round(sum(year.load)), 'solar': round(sum(year.solar)),
              'sun_unknown': new is None and not any(year.solar), 'solar_missing': y.solar_missing(year, plant.south),
              'steerable': plant.steerable, 'tariffs': [], 'saved': None, 'proof': None}
    flat = {'section14a': -assumptions.reduction, 'marketing': -assumptions.reduction if plant.steerable else 0.}
    # Selling at the exchange costs a fee, also with a tariff of today that is none of the usual ones.
    fees = {'marketing': assumptions.marketing_fee}
    if 'own' in offers and offers['own'][2] is not None:
        fees['own'] = assumptions.marketing_fee
    tables = {}
    for span, part, part_new, part_offers in spans:
        for key, tariff in part_offers.items():
            table = y.table(part, plant.battery, tariff, part_new, plant.usable, pause, roof)
            today_size = plant.battery.size / plant.usable if plant.battery else 0.
            now = table['sizes'].index(y.battery_sizes(today_size)[-len(y.STORAGE_STEPS)])
            entry = tables.setdefault(key, {'solar': table['solar'], 'sizes': table['sizes'], 'now': now,
                                            'surplus_paid': any(rate > 0 for rate in tariff[3])})
            entry[span] = savings(table['costs'], now)
            entry['enough_' + span] = [enough(row, table['sizes'], now) for row in entry[span]]
            share_of_year = len(part.load) / 8760
            fee = fees.get(key, 0.) * share_of_year
            entry['cost_' + span] = round(table['costs'][0][now] + flat.get(key, 0.) * share_of_year + fee)
            if key == (today or 'fixed'):
                # Without the system there would be nothing to sell and so no fee. The reduction of section 14a stays
                # out: a wallbox or a heat pump brings it too.
                result['saved'] = {**(result['saved'] or {}), span: round(y.saved(part, tariff[0], tariff[1]) - fee)}
                if span == 'month' and today:
                    result['proof'] = proof(as_measured(part, table, now, plant, tariff), *metered(part, tariff))
                if span == 'year':
                    result['work'] = [
                        [round(kwh / plant.usable, 1) for kwh in
                         y.daily_work(part, y.with_solar(part, kwp, part_new), tariff[0], bool(tariff[2]))]
                        for kwp in table['solar']]
    result['tables'] = tables
    result['tariffs'] = [{'key': key, 'year': table['cost_year'], 'month': table['cost_month']}
                         for key, table in tables.items()]
    chosen = tables[today or 'fixed']
    result['best'] = best_step({**chosen, 'saved': chosen['year']}, chosen['now'], assumptions)
    result['feed'] = feed(year, short_load, new)
    return result
