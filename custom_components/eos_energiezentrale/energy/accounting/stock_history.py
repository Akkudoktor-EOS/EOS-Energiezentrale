"""Complete the hours of releases that did not book the cost of battery energy fed into the grid.

The net cost credits PV when it is stored and charges it when it is withdrawn (``savings.net_cost``). Older
hours lack two amounts for that: the cost of exported battery energy and the credit of charging with an unknown
source, as far as it can be PV. Both follow from the hourly records: the battery cost of the same hour where it also supplied the home,
else the content of the battery followed from hour to hour with the booked origin and cost of its charge.
Efficiencies of the time and the order within an hour are no longer known, so the amounts are estimates.
"""
from bisect import bisect_left
from itertools import groupby

from . import grid_inventory
from .savings import import_price

# Energy below this [kWh] is rounding, or too little to derive a price from.
MIN_KWH, MIN_PRICED_KWH = 1e-6, 1e-3
STOCK = ('kwh', 'cost', 'pv_kwh', 'pv_cost', 'grid_kwh', 'grid_cost')
ORIGINS = ('pv', 'grid')


def tariffs(rows):
    """Feed-in tariff [EUR/kWh] per ``(hour, day)`` as the ledger booked it: ``(all, priced)``.

    Export of any source and PV used or stored are booked with it. Energy without a known tariff was booked
    with 0; such hours are only in ``all``.
    """
    sums = {}
    for hour, day, consumer, amount in rows:
        source = amount if consumer == 'export' else amount['sources']['pv']
        if '/' in consumer or source['kwh'] <= MIN_KWH:
            continue
        total = sums.setdefault((hour, day), [0., 0., 0.])
        for index, key in enumerate(('kwh', 'cost_eur', 'cost_unknown_kwh')):
            total[index] += source.get(key, 0.)
    return ({key: eur / kwh for key, (kwh, eur, _) in sums.items()},
            {key: eur / (kwh - unknown) for key, (kwh, eur, unknown) in sums.items() if kwh - unknown > MIN_PRICED_KWH})


class Nearest:
    """The known value of the closest hour."""

    def __init__(self, values):
        self.values = {hour: value for (hour, _), value in sorted(values.items())}
        self.hours = list(self.values)

    def at(self, hour):
        if not self.hours:
            return None
        index = bisect_left(self.hours, hour)
        return self.values[min(self.hours[max(0, index - 1):index + 1], key=lambda other: abs(other - hour))]


def _scale(stock, factor):
    for key in STOCK:
        stock[key] *= factor


def grid_prices(rows, flows):
    """Grid price [EUR/kWh] per ``(hour, day)`` as the ledger booked it, else as the comparison home paid it."""
    prices, sums = {}, {}
    for key, amount in flows.items():
        kwh, price = amount.get('sim_import_kwh', 0.), import_price(amount)
        if kwh > MIN_PRICED_KWH and 'full_import_eur' in amount:
            prices[key] = amount['full_import_eur'] / kwh
        elif price is not None:
            prices[key] = price / 100
    for hour, day, consumer, amount in rows:
        if '/' not in consumer:
            source, total = amount['sources']['grid'], sums.setdefault((hour, day), [0., 0.])
            total[0] += source['kwh'] - source.get('cost_unknown_kwh', 0.)
            total[1] += source['cost_eur']
    prices.update({key: eur / kwh for key, (kwh, eur) in sums.items() if kwh > MIN_PRICED_KWH})
    return prices


def open_shares(amounts, flow):
    """Shares (PV, grid) of the energy of unknown origin in an hour; what neither explains is in none of them.

    The comparison recorded the PV and the grid import of the hour (``flow``); what the known sources did not
    use of them supplied the rest. Without that record the known origin of the charge in the same hour counts.
    """
    from .ledger import EXPORT, EXPORTED_STOCK, STORAGE
    booked = {name: sum(amount['sources'][name]['kwh'] for consumer, amount in amounts.items()
                        if '/' not in consumer and consumer != EXPORTED_STOCK and (name == 'pv' or consumer != EXPORT))
              for name in (*ORIGINS, 'unknown')}
    if flow is not None and 'pv_kwh' in flow and 'real_import_kwh' in flow:
        left = [max(0., flow['pv_kwh'] - booked['pv']), max(0., flow['real_import_kwh'] - booked['grid'])]
        total = max(sum(left), booked['unknown'])
    else:
        left = [amounts[STORAGE]['sources'][kind]['kwh'] for kind in ORIGINS]
        total = sum(left)
    return tuple(kwh / total for kwh in left) if total > MIN_KWH else (0., 0.)


def _charge(stock, storage, efficiency, rate, shares, grid_price):
    """Add the charge of an hour to ``stock``; returns whether ``storage`` got the credit of its unknown source.

    The older version put energy of unknown origin into the battery at ``rate`` and booked withdrawals with it.
    Its part from PV (``shares``) is credited with that value. For the part from the grid the credit is only the
    difference to the price paid, usually negative, so that charge and withdrawal together cost that price.
    """
    pv_share, grid_share = shares
    changed = False
    for kind in (*ORIGINS, 'unknown'):
        source = storage['sources'][kind]
        cost, unpriced = source['cost_eur'], source.get('cost_unknown_kwh', 0.)
        if unpriced > MIN_KWH and rate is not None:
            value = unpriced * efficiency * rate
            entered = cost + value
            if kind == 'unknown':
                paid = unpriced * grid_share * grid_price if grid_price is not None else value * grid_share
                value = value * (pv_share + grid_share) - paid
                cost += value
                source.update(cost_eur=cost, cost_unknown_kwh=0., estimated_kwh=source['kwh'])
                storage['cost_eur'] += value
                storage['cost_unknown_kwh'] = max(0., storage['cost_unknown_kwh'] - unpriced)
                storage['estimated_kwh'] = min(storage['kwh'], storage.get('estimated_kwh', 0.) + unpriced)
                changed = True
            cost = entered
        if kind == 'unknown' and grid_price is not None:
            # The credit booked by this version leaves out the grid energy, which is in the battery all the same.
            cost += max(0., source['kwh'] - unpriced) * grid_share * grid_price
        stock['kwh'] += source['kwh'] * efficiency
        stock['cost'] += cost
        if kind in ORIGINS:
            stock[kind + '_kwh'] += source['kwh'] * efficiency
            stock[kind + '_cost'] += cost
    return changed


def _from_stock(stock, kwh, efficiency, rate):
    """Battery source of ``kwh`` delivered from ``stock``; what it does not hold is valued with ``rate``."""
    needed = kwh / efficiency
    fraction = min(1., needed / stock['kwh']) if stock['kwh'] > 0 else 0.
    missing = needed - stock['kwh'] * fraction
    source = {'kwh': kwh, 'cost_eur': stock['cost'] * fraction + missing * (rate or 0.),
              'cost_unknown_kwh': missing * efficiency if rate is None else 0.}
    for kind in ORIGINS:
        source[kind + '_kwh'] = stock[kind + '_kwh'] * fraction * efficiency
        source[kind + '_cost_eur'] = stock[kind + '_cost'] * fraction
    return source


def _like_home(used, kwh):
    """Battery source of ``kwh`` at the cost and origin of what the home took from the battery in that hour."""
    factor = kwh / used['kwh']
    source = {key: value * factor for key, value in used.items() if isinstance(value, float)}
    if used.get('grid_charges'):
        source['grid_charges'] = {}
        grid_inventory.merge(source['grid_charges'], used['grid_charges'], factor)
    return source


def completed(rows, effective, flows, fixed_price):
    """Yield ``(hour, day, consumer, amount)`` for each row to write; ``rows`` are ordered by hour and day.

    ``flows`` are the stored comparison hours by ``(hour, day)``; ``fixed_price`` returns the configured
    grid price [ct/kWh] of a day, or None.
    """
    from .ledger import EXPORT, EXPORTED_STOCK, FLOW_ROWS, STORAGE, add, empty
    charging, discharging = effective['charge_efficiency'], effective['discharge_efficiency']
    capacity = effective['capacity_wh'] / 1000
    feed_in, grid = Nearest(tariffs(rows)[1]), Nearest(grid_prices(rows, flows))
    paid = [(source['cost_eur'], source['kwh'] - source.get('cost_unknown_kwh', 0.)) for _, _, consumer, amount in rows
            if consumer not in FLOW_ROWS and '/' not in consumer for source in (amount['sources']['battery'],)]
    paid_kwh = sum(kwh for _, kwh in paid)
    # Without any feed-in tariff in the records: what battery energy cost on average, per stored kWh.
    average = sum(eur for eur, _ in paid) / paid_kwh * discharging if paid_kwh > MIN_PRICED_KWH else None
    stock, last = dict.fromkeys(STOCK, 0.), None
    for (hour, day), group in groupby(rows, key=lambda row: (row[0], row[1])):
        amounts = {consumer: amount for _, _, consumer, amount in group}
        tariff = feed_in.at(hour)
        # Like the ledger: energy beyond the known content costs what the content cost last.
        fallback = last if last is not None else tariff / charging if tariff is not None else average
        storage, export = amounts.get(STORAGE), amounts.get(EXPORT)
        charged = storage is not None and storage['kwh'] > MIN_KWH
        if charged:
            rate = stock['cost'] / stock['kwh'] if stock['kwh'] > MIN_PRICED_KWH else fallback
            fixed = fixed_price(day)
            if _charge(stock, storage, charging, rate, open_shares(amounts, flows.get((hour, day))),
                       fixed / 100 if fixed is not None else grid.at(hour)):
                yield hour, day, STORAGE, storage
            if stock['kwh'] > capacity:
                _scale(stock, capacity / stock['kwh'])
        if stock['kwh'] > MIN_PRICED_KWH:
            last = fallback = stock['cost'] / stock['kwh']
        home = empty()
        for consumer, amount in amounts.items():
            if consumer not in FLOW_ROWS and '/' not in consumer:
                add(home, amount)
        used = home['sources']['battery']
        priced = used['kwh'] - used['cost_unknown_kwh'] > MIN_PRICED_KWH
        exported = export['sources']['battery']['kwh'] if export is not None else 0.
        booked = amounts.get(EXPORTED_STOCK)
        missing = exported - (booked['kwh'] if booked is not None else 0.)
        if missing > MIN_KWH:
            source = _like_home(used, missing) if priced else _from_stock(stock, missing, discharging, fallback)
            source['estimated_kwh'] = missing
            amount = empty()
            amount['sources']['battery'].update(source)
            amount.update({key: source[key] for key in ('kwh', 'cost_eur', 'cost_unknown_kwh', 'estimated_kwh')},
                          seconds=export['seconds'], estimated_seconds=export['seconds'])
            if booked is not None:
                add(amount, booked)
                amount['seconds'] = amount['estimated_seconds'] = export['seconds']
            yield hour, day, EXPORTED_STOCK, amount
        if stock['kwh'] > 0:
            if priced and not charged:
                # The booked cost of this hour corrects what the followed content cannot know.
                last = used['cost_eur'] / (used['kwh'] - used['cost_unknown_kwh']) * discharging
                known = last * stock['kwh']
                factor = known / stock['cost'] if stock['cost'] > 0 else 0.
                stock.update(cost=known, pv_cost=stock['pv_cost'] * factor, grid_cost=stock['grid_cost'] * factor)
            _scale(stock, max(0., 1 - (used['kwh'] + exported) / discharging / stock['kwh']))
