"""Everything the areas "Was wäre, wenn?" and "Mein Tarif" show, worked out in one go; the page only looks it up."""
from dataclasses import dataclass, replace

from . import year as y

SPANS = ('year', 'month')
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
# A storage counts as nearly full above this charge in percent. It is a figure to compare with, no limit of damage.
NEARLY_FULL = 95.


@dataclass(frozen=True)
class Plant:
    """``battery`` with what can be used of it, or None; ``window``: the lowest and the highest charge in percent;
    ``kwp``: the entered solar power or None; ``selling``: whether feed-in is paid by the market; ``steerable``: whether
    the house has a device that section 14a may dim; ``south``: south of the equator; ``storage_kwp``: what of ``kwp`` is
    entered for meters that also counted a storage; ``modes``: what the storage may do (``year.MODES``), of several the
    cheapest counts (``offered``); ``locked``: the house may not feed in; ``reduced``: it gets the flat reduction of
    section 14a already."""
    battery: object
    window: tuple
    kwp: float | None
    selling: bool
    germany: bool = True
    steerable: bool = True
    south: bool = False
    storage_kwp: float = 0.
    modes: tuple = ('both', 'sell')
    locked: bool = False
    reduced: bool = False

    @property
    def usable(self):
        """The share of the size on the label that can be used."""
        return (self.window[1] - self.window[0]) / 100

    @property
    def high(self):
        """``NEARLY_FULL`` as a share of what can be used; over 1 where the storage is never charged that far."""
        return (NEARLY_FULL - self.window[0]) / (self.window[1] - self.window[0])


def offered(year, plant, own, assumptions):
    """``{name: Offer}`` as ``year.tariffs`` makes them. For each one that sells at the exchange the one of
    ``plant.modes`` counts with which the house of today costs least in the whole time, and it counts for every size of
    the storage; for a house without one the smallest new one decides."""
    choices = [y.tariffs(year, own, assumptions, plant.selling, plant.germany, plant.steerable, mode)
               for mode in plant.modes]
    battery = plant.battery or y.enlarged(None, y.STORAGE_STEPS[1] * plant.usable)

    def cost(offer):
        return y.market(year, offer, locked=plant.locked).plan(battery).flows().cost

    return {name: min((choice[name] for choice in choices), key=cost) if offer.exchange and choices[1:] else offer
            for name, offer in choices[0].items()}


def metered(year, offer):
    """``(cost, money moved)`` of the electricity really used at this tariff: what was bought less what was sold, and
    both added up."""
    bought = sum(a * b for a, b in zip(year.imported, offer.buy))
    sold = sum(a * b for a, b in zip(year.exported, offer.sell))
    return bought - sold, abs(bought) + abs(sold)


def proof(calculated, real, moved):
    """The calculation of the last month against the meter."""
    return {'calculated': round(calculated), 'metered': round(real),
            'close': abs(real - calculated) <= CLOSE * max(moved, LEAST_MOVED)}


def as_measured(year, planned, plant, offer):
    """What today's system costs in the calculation with the solar power that the meters counted: the proof against the
    meter needs it without what was curtailed. ``planned``: the cost with it."""
    if not any(year.lost):
        return planned
    return y.market(replace(year, lost=()), offer, locked=plant.locked).plan(plant.battery).flows().cost


def doubled(battery):
    """A storage of the same size that charges and gives twice as fast."""
    return replace(battery, power=2 * battery.power, grid_power=2 * battery.grid_power,
                   discharge_power=battery.discharge_power and 2 * battery.discharge_power)


def use(flows):
    """What the page says of a plan, ready to be stored: ``[kWh bought, EUR paid, kWh fed in, EUR earned, kWh of the sun
    that nothing took, kWh the storage gave, hours it was nearly full]``."""
    return [round(value, 1) for value in (flows.bought, flows.spent, flows.sold, flows.earned, flows.unused, flows.given,
                                          flows.high_hours)]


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

    Tariffs, the yield of new modules and the plans are made once for the whole year; the last month is a part of it."""
    new = y.solar_per_kwp(year, plant.kwp, share, plant.germany, plant.storage_kwp)
    roof = y.installed_kwp(year, plant.kwp, share, plant.germany)
    offers = offered(year, plant, own, assumptions)
    # Without market prices the tariff of today may be known and still not be calculable.
    today = y.own_key(own, plant.selling)
    today = today if today in offers else None
    month, first = year.last(y.MONTH_HOURS), max(0, len(year.load) - y.MONTH_HOURS)
    # Selling at the exchange costs a fee, also with a tariff of today that is none of the usual ones.
    parts = {span: len(part.load) / 8760 for span, part in (('year', year), ('month', month))}
    fees = {span: assumptions.marketing_fee * part for span, part in parts.items()}
    # Today's storage as the tables take it, to a tenth of a kWh.
    sizes = y.battery_sizes(plant.battery.size / plant.usable if plant.battery else 0.)
    now = len(sizes) - len(y.STORAGE_STEPS)
    battery = y.enlarged(plant.battery, sizes[now] * plant.usable)
    period = {'from': facts['from'].isoformat(), 'to': facts['to'].isoformat(), 'days': facts['days'],
              'measured': facts['measured'], 'whole_year': facts['days'] >= y.WHOLE_YEAR}
    # A house without solar says nothing about the sun; without that of the country no system can be judged.
    result = {'period': period, 'own': today, 'load': round(sum(year.load)), 'solar': round(sum(year.solar)),
              'sun_unknown': new is None and not any(year.solar), 'solar_missing': y.solar_missing(year, plant.south),
              'steerable': plant.steerable, 'saved': {}, 'proof': None, 'exchange': None}
    # Who has the flat reduction keeps it at every tariff; else it comes with those of section 14a.
    flat = dict.fromkeys(offers, -assumptions.reduction) if plant.reduced else \
        {'section14a': -assumptions.reduction, 'marketing': -assumptions.reduction if plant.steerable else 0.}
    tables = {}
    for key, offer in offers.items():
        made = y.table(year, plant.battery, offer, new, plant.usable, plant.high, pause, roof, plant.locked)
        table = tables[key] = {'solar': made['solar'], 'sizes': made['sizes'], 'now': now, 'mode': offer.mode,
                               'exchange': offer.exchange, 'surplus_paid': any(rate > 0 for rate in offer.later),
                               'faster': None}
        # The same storage with twice the power: a question of the inverter, not of more kWh.
        if battery:
            plan = y.market(year, offer, locked=plant.locked).plan(doubled(battery))
            table['faster'] = {span: round(made[span][0][now].cost - plan.flows(start).cost, 1)
                               for span, start in (('year', 0), ('month', first))}
        paid = offer.of(battery)
        for span, part, prices in (('year', year, paid), ('month', month, paid.last(y.MONTH_HOURS))):
            costs = [[flows.cost for flows in row] for row in made[span]]
            table[span] = savings(costs, now)
            table['enough_' + span] = [enough(row, table['sizes'], now) for row in table[span]]
            table['use_' + span] = [[use(flows) for flows in row[now:]] for row in made[span]]
            fee = fees[span] if offer.exchange else 0.
            table['cost_' + span] = round(costs[0][now] + flat.get(key, 0.) * parts[span] + fee)
            if key == (today or 'fixed'):
                # Without the system there would be nothing to sell and so no fee. The reduction of section 14a stays
                # out: a wallbox or a heat pump brings it too.
                result['saved'][span] = round(y.saved(part, prices.buy, prices.sell) - fee)
                if span == 'month' and today:
                    result['proof'] = proof(as_measured(part, costs[0][now], plant, prices), *metered(part, prices))
    sold = today if today and offers[today].exchange else 'marketing'
    if sold in offers:
        # The same house with its feed-in rate and the same prices of the grid.
        plan = y.market(year, offers['fixed']._replace(buy=offers[sold].buy), locked=plant.locked).plan(battery)
        paid = zip(offers[sold].of(battery).sell, year.market)
        result['exchange'] = {'key': sold, 'fee': {span: round(fee) for span, fee in fees.items()},
                              'premium': any(price > max(0., spot) for price, spot in paid),
                              'instead': {span: {'spent': round(flows.spent, 1), 'earned': round(flows.earned, 1)}
                                          for span, flows in (('year', plan.flows()), ('month', plan.flows(first)))}}
    chosen, offer = tables[today or 'fixed'], offers[today or 'fixed']
    result['work'] = [[round(kwh / plant.usable, 1) for kwh in y.daily_work(year, y.with_solar(year, kwp, new), offer)]
                      for kwp in chosen['solar']]
    result['tables'] = tables
    result['tariffs'] = [{'key': key, 'year': table['cost_year'], 'month': table['cost_month']}
                         for key, table in tables.items()]
    result['best'] = best_step({**chosen, 'saved': chosen['year']}, chosen['now'], assumptions)
    result['feed'] = feed(year, short_load, new)
    return result
