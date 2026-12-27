import random
from math import inf

import pytest

from custom_components.eos_energiezentrale.energy.whatif import planner
from custom_components.eos_energiezentrale.energy.whatif.planner import WEAR, Battery, Market, Use

SUN, BUY, SELL, BOTH = Use(), Use(buy=True), Use(sell=True), Use(buy=True, sell=True)
# The grid on which every plan of the small comparison moves: with 80 % each way .5 kWh from the meter are .4 kWh in the
# battery, and those give .32 kWh.
IN, STEP, OUT, EFFICIENCY = .5, .4, .32, .8


def every_plan(net, buy, sell, battery, use, limits):
    """The lowest costs with the threshold of all plans on the grid, tried one by one."""
    size, up, down = (round(value) for value in (battery.size / STEP, battery.power / IN, battery.discharge_power / OUT))
    best = {0: 0.}
    for need, price, tariff, limit in zip(net, buy, sell, limits):
        after = {}
        for before, cost in best.items():
            for charge in range(max(0, before - down), min(size, before + up) + 1):
                taken, given = max(0, charge - before) * IN, max(0, before - charge) * OUT
                bought, sold = taken - min(taken, max(0., -need)), given - min(given, max(0., need))
                if bought > (battery.grid_power if use.buy else 0.) + 1e-9 or sold > 1e-9 and not use.sell:
                    continue
                meter = need + taken - given
                if sold > 1e-9 and -meter > limit + 1e-9:
                    continue
                paid = meter * price if meter > 0 else -min(-meter, limit) * tariff
                after[charge] = min(after.get(charge, inf), cost + paid + WEAR * given)
        best = after
    return min(best.values())


def small_case(seed, dearer=False):
    """Invented hours on the grid of ``every_plan``: with limits, separate powers and, with ``dearer``, prices below zero
    and hours in which a kWh fed in brings more than one from the grid costs."""
    rng = random.Random(seed)
    net = [rng.choice((-IN * rng.randint(1, 5), OUT * rng.randint(1, 5), 0.)) for _ in range(rng.choice((5, 7, 9)))]
    buy = [rng.randint(-10 if dearer else 1, 50) / 100 for _ in net]
    sell = [rng.randint(0, 30) / 100 for _ in net]
    if not dearer:
        sell = list(map(min, buy, sell))
    limits = [rng.choice((inf, inf, 0., OUT * rng.randint(0, 3) if need > 0 else -need - IN * rng.randint(0, round(-need / IN))))
              for need in net]
    power = rng.randint(1, 4)
    battery = Battery(STEP * rng.randint(1, 6), IN * power, IN * rng.randint(0, power), EFFICIENCY, EFFICIENCY,
                      OUT * rng.randint(1, 4))
    return net, buy, sell, battery, limits


def with_threshold(flows):
    return flows.cost + WEAR * flows.given


def cost(net, buy, sell, battery=None):
    return Market(net, buy, sell).plan(battery).flows().cost


@pytest.mark.parametrize('use', [SUN, BUY, SELL, BOTH], ids=['sun', 'buy', 'sell', 'both'])
def test_no_plan_is_cheaper(use):
    for seed in range(150):
        net, buy, sell, battery, limits = small_case(seed)
        flows = Market(net, buy, sell, use, limits).plan(battery).flows()
        assert with_threshold(flows) == pytest.approx(every_plan(net, buy, sell, battery, use, limits), abs=1e-9), seed


@pytest.mark.parametrize('use, close', [(SUN, 0.), (BUY, .002), (SELL, .002), (BOTH, .01)], ids=['sun', 'buy', 'sell', 'both'])
def test_where_feeding_in_brings_more_than_the_grid_costs(use, close):
    # Buying and selling at once is never counted; what the plan misses by deciding between all and nothing is small.
    missed = []
    for seed in range(150):
        net, buy, sell, battery, limits = small_case(seed, dearer=True)
        flows = Market(net, buy, sell, use, limits).plan(battery).flows()
        missed.append(with_threshold(flows) - every_plan(net, buy, sell, battery, use, limits))
    assert min(missed) > -1e-9 and sum(missed) / len(missed) <= close + 1e-9


@pytest.mark.parametrize('net, buy, sell, expected', [
    # A surplus that brings nothing costs nothing, also while the price of the grid is below zero.
    ([-1.], [-.05], [0.], 0.),
    # A roof may sell for more than the grid costs.
    ([-1.], [.10], [.15], -.15),
])
def test_a_surplus_counts_at_its_own_price(net, buy, sell, expected):
    assert cost(net, buy, sell) == pytest.approx(expected)
    assert cost(net, buy, sell, Battery(1., 1., 0., 1., 1.)) == pytest.approx(expected)


def test_a_battery_brings_only_what_it_saves():
    # It takes a kWh that brings nothing and saves one for 25 ct. The price of -5 ct at noon has no part in it.
    net, buy, sell = [-1., 1.], [-.05, .25], [0., 0.]
    assert cost(net, buy, sell) - cost(net, buy, sell, Battery(1., 1., 0., 1., 1.)) == pytest.approx(.25)


@pytest.mark.parametrize('evening, wear, expected', [
    # Half a cent is not worth a cycle, 5 ct are, and the threshold itself is never paid.
    (.205, .01, .205), (.205, 0., .20), (.25, .01, .20)])
def test_the_threshold_steers_the_plan_and_is_no_cost(monkeypatch, evening, wear, expected):
    monkeypatch.setattr(planner, 'WEAR', wear)
    assert cost([0., 1.], [.20, evening], [0., 0.], Battery(1., 1., 1., 1., 1.)) == pytest.approx(expected)


def test_one_night_and_one_evening():
    # 10 kWh at night for 0.20, needed in the evening at 0.50; 86.49 % arrive, so 4.324 kWh per 5 kWh stored.
    net, buy, sell = [0.] * 6 + [5.], [.20] * 6 + [.50], [.08] * 7
    battery = Battery(3., 5., 5.)
    assert cost(net, buy, sell) == pytest.approx(2.50)
    assert cost(net, buy, sell, battery) == pytest.approx(5 * .5 - 3 * .93 * .5 + 3 / .93 * .20)


def test_battery_never_loses_money_and_grows_ever_less_useful():
    rng = random.Random(3)
    net = [rng.uniform(-4, 3) for _ in range(24 * 20)]
    buy = [.25 + .1 * (h % 24 > 16) + rng.uniform(-.05, .05) for h in range(len(net))]
    costs = [cost(net, buy, [.08] * len(net), Battery(size, 5., 5.) if size else None) for size in range(0, 41, 5)]
    steps = [a - b for a, b in zip(costs, costs[1:])]
    assert all(step >= -1e-9 for step in steps)
    assert all(a >= b - .02 for a, b in zip(steps, steps[1:]))


@pytest.mark.parametrize('limit, tariff, unused', [(0., .08, .75), (2., .08, .25), (inf, 0., 0.)],
                         ids=['locked', 'at most 2 kW', 'free for 0 ct'])
def test_only_what_must_not_be_fed_in_is_unused(limit, tariff, unused):
    # A quarter of an hour in which the roof could give 4 kW and the house takes 1 kW.
    flows = Market([(1. - 4.) / 4], [.30], [tariff], limits=[limit], hours=.25).plan().flows()
    assert flows.unused == pytest.approx(unused) and flows.sold == pytest.approx(.75 - unused)
    assert flows.cost == pytest.approx(-tariff * (.75 - unused))


def test_a_battery_saves_what_would_be_lost():
    def flows(size, power):
        # Three hours of 4 kWh too much that must not be fed in, then an evening of 6 kWh and a day without anything.
        return Market([-4.] * 3 + [2.] * 3, [.30] * 6, [.08] * 6, SUN, [0.] * 6).plan(
            Battery(size, power, 0., 1., 1.)).flows()

    # Too small, large enough for the evening, and full of room but limited by its power: more kWh do not help there.
    assert flows(3., 4.).unused == pytest.approx(9.) and flows(3., 4.).cost == pytest.approx(.9)
    assert flows(6., 4.).unused == pytest.approx(6.) and flows(6., 4.).cost == 0.
    assert flows(6., 1.).unused == flows(60., 1.).unused == pytest.approx(9.)


def test_locked_at_noon_and_sold_in_the_evening():
    net, buy, sell, limits = [-3., 0., 1.], [.30] * 3, [0., 0., .12], [0., inf, inf]
    battery = Battery(5., 3., 0., 1., 1.)
    kept, sold = (Market(net, buy, sell, use, limits).plan(battery).flows() for use in (SUN, SELL))
    assert (kept.unused, kept.sold, kept.cost) == (pytest.approx(2.), 0., pytest.approx(0.))
    assert (sold.unused, sold.sold, sold.cost) == (0., pytest.approx(2.), pytest.approx(-.24))


def test_charging_giving_and_the_grid_have_their_own_limits():
    net, buy, sell = [0., 0., 5.], [.10, .10, .40], [0.] * 3
    flows = Market(net, buy, sell).plan(Battery(10., 4., 1.5, 1., 1., 2.)).flows()
    # Two hours would fill it with 3 kWh from the grid; the evening gets 2 of them.
    assert flows.from_grid == flows.given == pytest.approx(2.)
    # Without the permission, or without a way from the grid into the battery, nothing is bought ahead.
    assert Market(net, buy, sell, SUN).plan(Battery(10., 4., 4.)).flows().from_grid == 0.
    assert Market(net, buy, sell).plan(Battery(10., 4., 0.)).flows().from_grid == 0.


def test_every_interval_adds_up_and_the_parts_add_up_to_the_whole():
    rng = random.Random(8)
    count, battery = 24 * 40, Battery(8., 4., 2., .95, .9, 3.)
    net = [rng.uniform(-5, 3) for _ in range(count)]
    buy = [rng.uniform(-.05, .40) for _ in net]
    sell = [rng.uniform(0., .12) for _ in net]
    limits = [rng.choice((inf, inf, 0., 1.)) for _ in net]
    plan = Market(net, buy, sell, BOTH, limits).plan(battery)
    whole, stored, single = plan.flows(high=6.), 0., []
    for hour in range(count):
        flows = plan.flows(hour, hour + 1, stored, 6.)
        single.append(flows)
        change = flows.stored - stored
        taken = change / .95 if change > 0 else 0.
        # What comes in goes out: the grid, the solar surplus and the battery.
        assert net[hour] + taken - flows.given + flows.unused == pytest.approx(flows.bought - flows.sold, abs=1e-9)
        assert change == pytest.approx(taken * .95 - flows.given / .9, abs=1e-9)
        assert -1e-9 <= flows.stored <= 8 + 1e-9 and flows.sold <= limits[hour] + 1e-9
        assert taken <= 4 + 1e-9 and flows.from_grid <= 2 + 1e-9 and flows.given <= 3 + 1e-9
        assert min(flows.bought, flows.sold) < 1e-9 and min(taken, flows.given) < 1e-9
        assert flows.cost == pytest.approx(flows.bought * buy[hour] - flows.sold * sell[hour], abs=1e-9)
        stored = flows.stored
    parts, stored = [], 0.
    for first, last in ((0, 250), (250, 700), (700, count)):
        # The charge goes over into the next part.
        parts.append(plan.flows(first, last, stored, 6.))
        stored = parts[-1].stored
    for name in ('bought', 'spent', 'sold', 'earned', 'unused', 'from_grid', 'given', 'high_hours'):
        for rows in (single, parts):
            assert sum(getattr(flows, name) for flows in rows) == pytest.approx(getattr(whole, name), abs=1e-6)


def test_the_length_of_an_interval_changes_nothing_but_the_power():
    net, buy, sell = [-2., 0., 3.], [.30, .20, .40], [.08] * 3
    hours = Market(net, buy, sell).plan(Battery(4., 1.5, 1., .9, .9)).flows()
    quarters = Market([value / 4 for value in net for _ in range(4)], [value for value in buy for _ in range(4)],
                      [.08] * 12, hours=.25).plan(Battery(4., 1.5, 1., .9, .9)).flows()
    assert quarters.cost == pytest.approx(hours.cost) and quarters.given == pytest.approx(hours.given)
