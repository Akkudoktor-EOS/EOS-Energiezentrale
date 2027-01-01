"""The cheapest use of a battery over many hours, without further packages.

What a battery can do in an hour is a row of steps: cover the consumption, sell, store what would be lost, store what
would be sold, buy from the grid. First the plan goes back in time through all of them. What stored energy is worth then
falls with every further kWh: it is a list of parts, each with a value per kWh and its kWh. A step that gives energy
takes the place of the parts worth less than it, one that takes energy that of the parts worth more than it costs, and
the charge down to which or up to which that pays off is kept. Then the plan goes forward with these charges, and what
really flows over the meter is paid at the prices of its hour. So the plan never changes a price, and no result holds a
cost that nobody pays.

The plan is the cheapest one wherever a kWh fed in brings at most what one from the grid costs. In the rare hours in
which it brings more while the battery may charge from the grid or sell, buying and selling at once would pay. A meter
does not count that way, so the plan then decides between all and nothing.

Energy in kWh, power in kW, prices in EUR/kWh. ``net`` is consumption minus solar yield of an interval, negative for a
surplus.
"""
from bisect import bisect_left
from dataclasses import dataclass, replace
from itertools import accumulate
from math import inf
from typing import NamedTuple

# A kWh given must bring at least this much, in EUR, so that the battery does not cycle for a fraction of a cent. It only
# steers the plan: nobody pays it, and no result holds it.
WEAR = .01
# Sums that differ by less than this many kWh are the same.
TINY = 1e-12


@dataclass(frozen=True)
class Battery:
    """``size``: the kWh that can be used; ``power``: the most it charges with, ``grid_power``: the most of it from the
    grid, ``discharge_power``: the most it gives, None for as much as it charges with."""
    size: float
    power: float
    grid_power: float
    charge_efficiency: float = .93
    discharge_efficiency: float = .93
    discharge_power: float | None = None


@dataclass(frozen=True)
class Use:
    """What a battery may do besides storing the surplus and covering the consumption of the house."""
    buy: bool = False
    sell: bool = False


@dataclass(frozen=True)
class Flows:
    """What went over the meter and through the battery, in kWh and EUR.

    ``unused``: the surplus that nothing took, as it must not be fed in; ``from_grid``: what the battery took from the
    grid; ``given``: what it gave to the house and the grid; ``high_hours``: how long it held more than asked for;
    ``stored``: what is left in it."""
    bought: float
    spent: float
    sold: float
    earned: float
    unused: float
    from_grid: float = 0.
    given: float = 0.
    high_hours: float = 0.
    stored: float = 0.

    @property
    def cost(self):
        return self.spent - self.earned


# What a battery does in an interval, the least valuable first; the first two lower the charge, the others raise it.
SELL, COVER, SAVE, STORE, BUY = range(5)


class _Steps(NamedTuple):
    """All that a battery may do, from the last interval back to the first, a list for each of: the value of a kWh of
    charge with a minus (``keys``), the kWh of charge at most (``lengths``), what it is, the EUR that a kWh of charge
    moves, and 1 for the step that ends an interval. ``places``: how many steps the intervals from each one on have."""
    keys: list
    lengths: list
    what: list
    money: list
    ends: list
    places: list


def _rising(keys, lengths):
    """The ``keys`` of an interval with rising values: neighbours whose values fall count together, each with their mean,
    so that all of them pay off or none."""
    groups = []
    for key, length in zip(keys, lengths):
        groups.append((key * length, length, 1))
        while len(groups) > 1 and groups[-2][0] * groups[-1][1] < groups[-1][0] * groups[-2][1]:
            last = groups.pop()
            groups[-1] = tuple(map(sum, zip(groups[-1], last)))
    # Rounding must not leave the smallest fall: charging and discharging would then overlap.
    return list(accumulate((total / length for total, length, count in groups for _ in range(count)), min))


def _steps(market, battery):
    """The ``_Steps`` of the battery at this market."""
    gain, give, wear = battery.charge_efficiency, battery.discharge_efficiency, WEAR
    most = battery.power * market.hours
    least = most if battery.discharge_power is None else battery.discharge_power * market.hours
    grid = min(battery.grid_power, battery.power) * market.hours if market.use.buy else 0.
    sells, result = market.use.sell, _Steps([], [], [], [], [], [0])
    keys, lengths, whats, moneys, ends, places = result

    def step(value, length, what, money):
        keys.append(-value)
        lengths.append(length)
        whats.append(what)
        moneys.append(money)
        ends.append(0)

    for need, price, tariff, room in zip(*map(reversed, (market.net, market.buy, market.sell, market.room))):
        first, taken, cover = len(keys), 0., 0.
        if need > 0:
            cover = need if need < least else least
        if sells and (sold := min(least - cover, room + min(need, 0.))) > 0:
            step((tariff - wear) * give, sold / give, SELL, tariff * give)
        if cover > 0:
            step((price - wear) * give, cover / give, COVER, price * give)
        elif need < 0:
            taken = -need if -need < most else most
            # The first kWh taken are the ones that must not be fed in.
            lost = min(taken, -need - room) if room < -need else 0.
            if lost > 0:
                step(0., lost * gain, SAVE, 0.)
            if taken > lost:
                step(tariff / gain, (taken - lost) * gain, STORE, tariff / gain)
        if grid and taken < most:
            step(price / gain, min(grid, most - taken) * gain, BUY, price / gain)
        found = keys[first:]
        if not found:
            step(0., 0., SAVE, 0.)
        elif found != sorted(found, reverse=True):
            keys[first:] = _rising(found, lengths[first:])
        # Going forward the first of them comes last.
        ends[first] = 1
        places.append(len(keys))
    places.reverse()
    return result


def _levels(steps, size):
    """The charge of a battery with ``size`` kWh at which each of the ``steps`` stops to pay off."""
    # What stored energy is worth at the time of a step: its values per kWh with a minus, rising, and the kWh of each,
    # together the size. After the last interval it is worth nothing.
    keys, lengths, levels, place_of = [0.], [float(size)], [], bisect_left
    for key, length, what in zip(steps.keys, steps.lengths, steps.what):
        place = place_of(keys, key)
        if what < SAVE:
            # What is left for later and worth less than now, the least valuable at the end.
            level = sum(lengths[place:])
            levels.append(size - level)
            if level <= length + TINY:
                if level > 0:
                    keys[place:], lengths[place:] = [key], [level]
                continue
            left = length
            while lengths[-1] <= left:
                left -= lengths.pop()
                del keys[-1]
            lengths[-1] -= left
        else:
            # What is worth more later than it costs now, the most valuable first.
            level = sum(lengths[:place])
            levels.append(level)
            if level <= length + TINY:
                if level > 0:
                    keys[:place], lengths[:place] = [key], [level]
                continue
            left = length
            while lengths[0] <= left:
                left -= lengths[0]
                del keys[0], lengths[0]
                place -= 1
            lengths[0] -= left
        if place < len(keys) and keys[place] == key:
            lengths[place] += length
        else:
            keys.insert(place, key)
            lengths.insert(place, length)
    return levels


class Market:
    """The intervals of a house, their prices and what a battery may do in them (``use``).

    ``limits``: the most kW that may be fed in, per interval, None without a limit; ``hours``: the length of an
    interval."""

    def __init__(self, net, buy, sell, use=Use(buy=True), limits=None, hours=1.):
        self.net, self.buy, self.sell, self.use, self.hours = net, buy, sell, use, hours
        self.room = [limit * hours for limit in limits] if limits else [inf] * len(net)
        # What flows over the meter without a battery, added up from the first interval on.
        bought = [need if need > 0 else 0. for need in net]
        sold = [0. if need > 0 else min(-need, room) for need, room in zip(net, self.room)]
        self.without = [list(accumulate(values, initial=0.)) for values in (
            bought, [kwh * price for kwh, price in zip(bought, buy)], sold,
            [kwh * tariff for kwh, tariff in zip(sold, sell)],
            [0. if need > 0 else -need - kwh for need, kwh in zip(net, sold)])]
        self._steps = {}

    def plan(self, battery=None):
        """The ``Plan`` for the battery, None for a house without one."""
        if battery is None or battery.size <= 0:
            return Plan(self)
        # All sizes with the same power do the same things.
        kind = replace(battery, size=0.)
        if kind not in self._steps:
            self._steps[kind] = _steps(self, battery)
        return Plan(self, battery, self._steps[kind], _levels(self._steps[kind], battery.size))


class Plan:
    """What a battery does in every interval of a ``Market``, whatever charge it has then. ``levels``: the charge at
    which each of the ``steps`` stops."""

    def __init__(self, market, battery=None, steps=None, levels=None):
        self.market, self.battery, self.steps, self.levels = market, battery, steps, levels

    def flows(self, first=0, last=None, stored=0., high=inf):
        """The ``Flows`` of the intervals from ``first`` to before ``last``, beginning with ``stored`` kWh; ``high``: the
        charge above which the hours are counted."""
        last = len(self.market.net) if last is None else last
        bought, spent, sold, earned, unused = (values[last] - values[first] for values in self.market.without)
        if self.battery is None:
            return Flows(bought, spent, sold, earned, unused)
        kwh, eur, above, steps = [0.] * 5, [0.] * 5, 0, self.steps
        part = slice(steps.places[last], steps.places[first])
        for length, what, money, ends, level in zip(*map(reversed, (
                steps.lengths[part], steps.what[part], steps.money[part], steps.ends[part], self.levels[part]))):
            if what < SAVE:
                if stored > level:
                    amount = min(length, stored - level)
                    stored -= amount
                    kwh[what] += amount
                    eur[what] += amount * money
            elif stored < level:
                amount = min(length, level - stored)
                stored += amount
                kwh[what] += amount
                eur[what] += amount * money
            if ends and stored > high:
                above += 1
        gain, give = self.battery.charge_efficiency, self.battery.discharge_efficiency
        return Flows(bought - kwh[COVER] * give + kwh[BUY] / gain, spent - eur[COVER] + eur[BUY],
                     sold + kwh[SELL] * give - kwh[STORE] / gain, earned + eur[SELL] - eur[STORE],
                     unused - kwh[SAVE] / gain, kwh[BUY] / gain, (kwh[SELL] + kwh[COVER]) * give,
                     above * self.market.hours, stored)
