"""The cheapest use of a battery over many hours, exact and without further packages.

The value of stored energy is a falling staircase of steps (value per kWh, length in kWh). Going back in time, every
hour adds at most four steps: buy from the grid, store surplus, cover the own consumption, sell. What does not fit into
the battery falls off at both ends. This solves the problem exactly, about 15 ms per year of hours.

Energy in kWh, prices in EUR/kWh. ``net`` is consumption minus solar yield of an hour, negative for a surplus.
"""
from bisect import insort
from dataclasses import dataclass

# Wear per kWh discharged. It only steers the plan, so that the battery does not cycle for a fraction of a cent; the
# costs returned are those of the grid.
WEAR = .01


@dataclass(frozen=True)
class Battery:
    size: float
    power: float
    # The most that may be charged from the grid, in kW.
    grid_power: float
    charge_efficiency: float = .93
    discharge_efficiency: float = .93


def _back(net, buy, sell, first, last, steps, cost, battery, grid_power, trade):
    """The hours ``last - 1`` down to ``first``. ``steps``: ``[(-value, length, money per kWh)]`` in ascending order,
    their lengths add up to the size of the battery; ``cost``: the costs from there on with an empty battery."""
    power, gain, give = battery.power, battery.charge_efficiency, battery.discharge_efficiency
    for hour in range(last - 1, first - 1, -1):
        need, price, tariff = net[hour], buy[hour], sell[hour]
        if tariff > price:
            tariff = price
        into = out = own = 0.
        if need < 0:
            cost += need * tariff
            kwh = min(-need, power)
            into = kwh * gain
            cost += kwh * tariff
            insort(steps, (-tariff / gain, into, tariff / gain))
            free = power - kwh
        else:
            cost += need * price
            own, free = min(need, power), power
            if own > 0:
                out = own / give
                insort(steps, (max(-(price - WEAR) * give, -price / gain), out, price * give))
        kwh = min(grid_power, free)
        if kwh > 0:
            into += kwh * gain
            cost += kwh * price
            insort(steps, (-price / gain, kwh * gain, price / gain))
        kwh = power - own
        if trade and tariff > WEAR and kwh > 0:
            out += kwh / give
            insort(steps, (-(tariff - WEAR) * give, kwh / give, tariff * give))
        while into > 1e-12:
            value, length, money = steps[0]
            if length <= into:
                del steps[0]
                into -= length
                cost -= length * money
            else:
                steps[0] = (value, length - into, money)
                cost -= into * money
                into = 0.
        while out > 1e-12:
            value, length, money = steps[-1]
            if length <= out:
                steps.pop()
                out -= length
            else:
                steps[-1] = (value, length - out, money)
                out = 0.
    return steps, cost


def _cost_with(steps, cost, stored):
    """The costs with ``stored`` kWh in the battery."""
    for _, length, money in steps:
        if stored <= 0:
            break
        kwh = min(length, stored)
        cost -= kwh * money
        stored -= kwh
    return cost


def grid_cost(net, buy, sell, battery=None, months=None):
    """The lowest grid costs in EUR over all hours.

    Without ``months`` the battery never sells to the grid. ``months`` (the first hour of each month and the end) stands
    for direct marketing: in each month the battery either charges from the grid or sells to it, whichever is better.
    """
    if battery is None or battery.size <= 0:
        return sum(need * (price if need > 0 else min(tariff, price)) for need, price, tariff in zip(net, buy, sell))
    steps, cost = [(0., battery.size, 0.)], 0.
    if months is None:
        return _back(net, buy, sell, 0, len(net), steps, cost, battery, battery.grid_power, False)[1]
    for first, last in reversed(list(zip(months, months[1:]))):
        charge = _back(net, buy, sell, first, last, steps[:], cost, battery, battery.grid_power, False)
        trade = _back(net, buy, sell, first, last, steps, cost, battery, 0., True)
        steps, cost = min(charge, trade, key=lambda result: _cost_with(*result, battery.size / 4))
    return cost
