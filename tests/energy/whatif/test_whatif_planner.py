import random

import pytest

from custom_components.eos_energiezentrale.energy.whatif import planner
from custom_components.eos_energiezentrale.energy.whatif.planner import Battery, grid_cost


def brute(net, buy, sell, size, power, grid_power, trade):
    """Every whole-kWh plan without losses; whole numbers are enough because the amounts only move, they never mix."""
    best = {0: 0.}
    for need, price, tariff in zip(net, buy, sell):
        following = {}
        for stored, cost in best.items():
            for charge in range(0, min(power, size - stored) + 1):
                surplus = min(charge, max(0, -need))
                bought = charge - surplus
                if bought > grid_power:
                    continue
                for give in range(0, min(power - charge, stored) + 1):
                    own = min(give, max(0, need))
                    if give > own and not trade:
                        continue
                    grid = max(0, need) - own + bought
                    fed = max(0, -need) - surplus + give - own
                    total = cost + grid * price - fed * tariff
                    state = stored + charge - give
                    if total < following.get(state, 1e9):
                        following[state] = total
        best = following
    return min(best.values())


@pytest.mark.parametrize('seed', range(60))
def test_planner_is_exact(monkeypatch, seed):
    monkeypatch.setattr(planner, 'WEAR', 0.)
    rng = random.Random(seed)
    hours, size, power, grid_power = rng.choice((4, 6, 8)), rng.randint(1, 5), rng.randint(1, 3), rng.randint(0, 3)
    trade = rng.random() < .5
    net = [rng.randint(-3, 3) for _ in range(hours)]
    buy = [rng.randint(5, 50) / 100 for _ in range(hours)]
    sell = [min(price, rng.randint(0, 30) / 100) for price in buy]
    battery = Battery(size, power, grid_power, 1., 1.)
    result = planner._back(net, buy, sell, 0, hours, [(0., float(size), 0.)], 0., battery, grid_power, trade)[1]
    assert result == pytest.approx(brute(net, buy, sell, size, power, grid_power, trade), abs=1e-9)


def test_one_night_and_one_evening():
    # 10 kWh at night for 0.20, needed in the evening at 0.50; 86.49 % arrive, so 4.324 kWh per 5 kWh stored.
    net, buy, sell = [0.] * 6 + [5.], [.20] * 6 + [.50], [.08] * 7
    battery = Battery(3., 5., 5.)
    assert grid_cost(net, buy, sell) == pytest.approx(2.50)
    assert grid_cost(net, buy, sell, battery) == pytest.approx(5 * .5 - 3 * .93 * .5 + 3 / .93 * .20)


def test_battery_never_loses_money_and_grows_ever_less_useful():
    rng = random.Random(3)
    net = [rng.uniform(-4, 3) for _ in range(24 * 20)]
    buy = [.25 + .1 * (h % 24 > 16) + rng.uniform(-.05, .05) for h in range(len(net))]
    costs = [grid_cost(net, buy, [.08] * len(net), Battery(size, 5., 5.) if size else None) for size in range(0, 41, 5)]
    steps = [a - b for a, b in zip(costs, costs[1:])]
    assert all(step >= -1e-9 for step in steps)
    assert all(a >= b - .02 for a, b in zip(steps, steps[1:]))
