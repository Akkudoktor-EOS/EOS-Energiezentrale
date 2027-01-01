import json
from dataclasses import replace
from datetime import date

import pytest

from custom_components.eos_energiezentrale.energy.whatif import year as y
from custom_components.eos_energiezentrale.energy.whatif.planner import Battery
from custom_components.eos_energiezentrale.energy.whatif.report import Plant, best_step, enough, proof, what_if

from helpers.whatif import house


# What can be used of the invented storage, in percent.
WINDOW = (6., 100.)


def sun_of_the_country(year):
    """An invented share of the generation of the country per hour, a year of it being 1."""
    return tuple(max(0., 4 - abs(hour - 12)) / (16 * 365) for _, hour in year.local)


def answer(own=y.Tariff('fixed', (.35,) * 24), battery=Battery(9.4, 5., 5.), solar=True, market=True, days=130,
           year=None, assumptions=None, sun=True, **plant):
    year = year or house(days, solar)
    if not market:
        year = y.Year(year.local, year.load, year.solar, year.imported, year.exported, year.discharged)
    facts = {'from': date(2026, 1, 1), 'to': date(2026, 5, 10), 'days': days, 'measured': days - 2}
    home = Plant(battery, WINDOW, plant.get('kwp'), plant.get('selling', False), plant.get('germany', True),
                 plant.get('steerable', True), modes=plant.get('modes', ('both', 'sell')),
                 reduced=plant.get('reduced', False))
    return what_if(year, facts, home, own, assumptions or y.Assumptions(), [300., 400., 1500., 300.],
                   sun_of_the_country(year) if sun else None)


def test_without_a_device_to_dim_direct_marketing_goes_without_section_14a():
    with_one, without = answer(), answer(steerable=False)
    assert with_one['steerable'] and not without['steerable']
    for name in ('dynamic', 'section14a'):
        assert without['tables'][name] == with_one['tables'][name]
    assert without['tables']['marketing'] != with_one['tables']['marketing']
    year = house(130)
    offers = y.tariffs(year, y.Tariff('unknown'), y.Assumptions(), steerable=False)
    assert offers['marketing'][0] == offers['dynamic'][0]


@pytest.mark.parametrize('own', (y.Tariff('fixed', (.35,) * 24), y.Tariff('hours', (.28,) * 6 + (.36,) * 18)))
def test_who_has_the_flat_reduction_of_section_14a_keeps_it_at_every_tariff(own):
    open_, there = answer(own), answer(own, reduced=True)
    assert {row['key'] for row in open_['tariffs']} == {'fixed', 'dynamic', 'section14a', 'marketing', open_['own']}
    costs = [{row['key']: (row['year'], row['month']) for row in result['tariffs']} for result in (open_, there)]
    # 125 € a year are 44.52 € in 130 days and 10.27 € in a month, only with section 14a while nobody has it.
    for key, (year, month) in costs[0].items():
        less = (0, 0) if key in ('section14a', 'marketing') else (45, 10)
        assert (year - costs[1][key][0], month - costs[1][key][1]) == pytest.approx(less, abs=1)
    # What the system saves does not depend on it.
    assert there['saved'] == open_['saved'] and there['tables']['fixed']['year'] == open_['tables']['fixed']['year']


def test_today_is_the_zero_of_every_table():
    result = answer()
    assert result['own'] == 'fixed' and not result['period']['whole_year']
    assert set(result['tables']) == {'fixed', 'dynamic', 'section14a', 'marketing'}
    for table in result['tables'].values():
        assert table['sizes'][table['now']] == 10. and table['year'][0][table['now']] == 0.
        assert all(value >= -.11 for row in table['year'] for value in row[table['now']:])
    assert len(result['work']) == 5 and len(result['work'][0]) == 130


@pytest.mark.parametrize('kind, by_hour, selling, key', [
    ('hours', tuple(.24 if hour < 6 else .34 for hour in range(24)), False, 'own'), ('unknown', (), False, None),
    ('dynamic', (.185,) * 24, False, 'dynamic'), ('dynamic', (.185,) * 24, True, 'own'),
    ('dynamic', (.12,) * 6 + (.185,) * 18, False, 'section14a'),
    ('dynamic', (.12,) * 6 + (.185,) * 18, True, 'marketing')])
def test_the_tariff_of_today_is_marked(kind, by_hour, selling, key):
    result = answer(y.Tariff(kind, by_hour), selling=selling)
    assert result['own'] == key
    assert key is None or key in result['tables']
    assert (result['proof'] is None) == (key is None)


@pytest.mark.parametrize('calculated, real, moved, close', (
    (7., -7., 200., True), (7., -7., 30., False), (100., 60., 200., True), (100., 40., 200., False),
    (30., 19., 20., False), (30., 21., 20., True)))
def test_the_calculation_is_close_when_little_is_off_the_money_that_went_over_the_meter(calculated, real, moved, close):
    assert proof(calculated, real, moved) == {'calculated': round(calculated), 'metered': round(real), 'close': close}


def test_a_storage_up_to_one_kwh_is_still_compared_with_none():
    # 0.96 kWh as sold: not even 0 is a whole kWh below it, and the column without storage has to stay.
    for table in answer(battery=Battery(.96 * .94, 1., 1.))['tables'].values():
        assert table['sizes'] == [0, 1., 6., 11., 16.] and table['now'] == 1
        # The first column costs the house more than today's storage: what that one brings is above 0 EUR.
        assert table['year'][0][0] < -1


def test_without_battery_solar_or_market_prices():
    bare = answer(battery=None, solar=False, market=False)
    assert list(bare['tables']) == ['fixed'] and bare['tables']['fixed']['sizes'] == [0, 5, 10, 15]
    assert bare['tables']['fixed']['year'][1][0] > 0  # a first solar system, spread like the whole country
    assert bare['saved'] == {'year': 0, 'month': 0}
    assert set(answer(germany=False)['tables']) == {'fixed', 'dynamic'}


@pytest.mark.parametrize('solar, sun, unknown', ((False, False, True), (False, True, False), (True, False, False)))
def test_without_solar_and_without_the_sun_of_the_country_nothing_is_known_about_solar(solar, sun, unknown):
    # An entered roof with yield is enough to scale from; only the house without solar is left without a basis.
    result = answer(solar=solar, sun=sun, kwp=6.)
    assert result['sun_unknown'] == unknown
    assert (len(result['tables']['fixed']['solar']) == 1) == unknown


def test_the_tip_is_only_what_pays_for_itself():
    table = {'solar': [0, 2, 4], 'sizes': [0, 10., 20.],
             'saved': [[-300., 0., 19.], [250., 300., 310.], [500., 560., 570.]]}
    assert best_step(table, 1, y.Assumptions()) == {'solar': 4, 'storage': 0, 'year': 560, 'paid': 7.1}
    table['saved'] = [[-300., 0., 19.], [0., 15., 30.], [0., 20., 40.]]
    assert best_step(table, 1, y.Assumptions()) is None
    table['saved'][0][2] = 500.
    assert best_step(table, 1, y.Assumptions())['storage'] == 10.
    # What costs money is never a tip.
    table['saved'] = [[-300., 0., -19.], [-250., -40., -10.], [-50., -30., -20.]]
    assert best_step(table, 1, y.Assumptions()) is None


def test_constant_feed_in_and_balcony():
    result = answer()['feed']
    assert result['constant'][0] == 1. and result['constant'][2] == 1.
    assert result['constant'][-1] == pytest.approx((300 + 400 + 1200 + 300) / 4800, abs=.001)
    assert result['balcony'] == sorted(result['balcony'], reverse=True)
    assert [len(day) for day in result['balcony_day']] == [24] * 4
    assert max(result['balcony_day'][-1]) <= 800 and result['balcony_day'][0][12] > result['balcony_day'][0][0] == 0


def test_a_battery_is_enough_when_the_next_kwh_brings_little():
    sizes = [0, 5, 10., 15., 20.]
    assert enough([-500., -200., 0., 40., 60.], sizes, 2)
    assert not enough([-500., -200., 0., 60., 90.], sizes, 2)
    assert not enough([0., 100., 150., 170.], [0, 5, 10, 15], 0)


def test_a_dynamic_tariff_without_market_prices_is_not_calculated():
    result = answer(y.Tariff('dynamic', (.12,) * 6 + (.185,) * 18), market=False, selling=True)
    assert result['own'] is None and list(result['tables']) == ['fixed'] and result['proof'] is None
    abroad = answer(y.Tariff('dynamic', (.12,) * 6 + (.185,) * 18), germany=False)
    assert abroad['own'] is None and set(abroad['tables']) == {'fixed', 'dynamic'}


def test_the_answer_is_plain_json():
    assert json.loads(json.dumps(answer()))['period']['from'] == '2026-01-01'


def test_a_whole_year_with_every_tariff_stays_small():
    result = answer(y.Tariff('dynamic', (.12,) * 6 + (.185,) * 18), days=365, selling=True)
    assert result['period']['whole_year'] and len(result['tables']) == 4
    assert len(json.dumps(result)) < 30_000


def test_the_last_month_is_a_part_of_the_year():
    # No sun at all in the last 30 days: more modules bring nothing then, and the month still has every tariff.
    year = house(130)
    dark = len(year.load) - 30 * 24
    sun = year.solar[:dark] + (0.,) * (30 * 24)
    imported = tuple(max(0., load - yielded) for load, yielded in zip(year.load, sun))
    exported = tuple(max(0., yielded - load) for load, yielded in zip(year.load, sun))
    covered = sun_of_the_country(year)[:dark] + (0.,) * (30 * 24)
    result = what_if(y.Year(year.local, year.load, sun, imported, exported, year.discharged, year.market, .06),
                     {'from': date(2026, 1, 1), 'to': date(2026, 5, 10), 'days': 130, 'measured': 130},
                     Plant(Battery(9.4, 5., 5.), WINDOW, 5., True), y.Tariff('unknown'), y.Assumptions(), share=covered)
    assert set(result['tables']) == {'fixed', 'dynamic', 'section14a', 'marketing'}
    for table in result['tables'].values():
        assert [row[table['now']] for row in table['month']] == [0.] * 5
        assert table['year'][1][table['now']] > 0


def test_the_fee_belongs_to_an_own_tariff_that_sells():
    own = y.Tariff('dynamic', (.185,) * 24)
    free = answer(own, selling=True, assumptions=y.Assumptions(marketing_fee=0.))
    paid = answer(own, selling=True, assumptions=y.Assumptions(marketing_fee=876.))
    for span, fee in (('year', 876 * 130 / 365), ('month', 876 * 30 / 365)):
        difference = paid['tables']['own']['cost_' + span] - free['tables']['own']['cost_' + span]
        assert difference == pytest.approx(fee, abs=1)
        assert paid['tables']['dynamic']['cost_' + span] == free['tables']['dynamic']['cost_' + span]
        assert free['saved'][span] - paid['saved'][span] == pytest.approx(fee, abs=1)


def test_the_saving_is_less_by_the_fee_of_selling_at_the_exchange_but_not_by_the_reduction():
    own = y.Tariff('dynamic', (.12,) * 6 + (.185,) * 18)
    free = answer(own, selling=True, assumptions=y.Assumptions(marketing_fee=0., reduction=0.))
    paid = answer(own, selling=True, assumptions=y.Assumptions(marketing_fee=876., reduction=150.))
    assert paid['own'] == 'marketing'
    for span, fee in (('year', 876 * 130 / 365), ('month', 876 * 30 / 365)):
        assert free['saved'][span] - paid['saved'][span] == pytest.approx(fee, abs=1)
    # Without selling there is no fee.
    kept = answer(own, assumptions=y.Assumptions(marketing_fee=876.))
    assert kept['own'] == 'section14a' and kept['saved'] == answer(own, assumptions=y.Assumptions(marketing_fee=0.))['saved']


def autumn(kwp):
    """A house from October to December with ``kwp`` on its roof, less sun every month."""
    days = [month for month, length in ((10, 31), (11, 30), (12, 31)) for _ in range(length)]
    daily = {10: 2., 11: 1.13, 12: .77}  # kWh of one kWp
    local = tuple(((2025, month), hour) for month in days for hour in range(24))
    sun = tuple(kwp * daily[month] * max(0., 4 - abs(hour - 12)) / 16 for month in days for hour in range(24))
    load = (.4,) * len(local)
    imported = tuple(max(0., a - b) for a, b in zip(load, sun))
    exported = tuple(max(0., b - a) for a, b in zip(load, sun))
    return y.Year(local, load, sun, imported, exported, (0.,) * len(local), (.09,) * len(local), .06)


AUTUMN = {'from': date(2025, 10, 1), 'to': date(2025, 12, 31), 'days': 92, 'measured': 92}
# These three months bring 11 % of the sun of a year, though they are a quarter of its time.
AUTUMN_SHARE = tuple(.11 * sun / sum(autumn(1.).solar) for sun in autumn(1.).solar)


@pytest.mark.parametrize('kwp', (5., None))
def test_more_solar_in_autumn_brings_what_the_own_roof_does(kwp):
    year = autumn(5.)
    new = y.solar_per_kwp(year, kwp, AUTUMN_SHARE)
    extra = sum(y.with_solar(year, 4, new)) - sum(year.solar)
    assert extra == pytest.approx(sum(year.solar) * 4 / 5, rel=.2)
    result = what_if(year, AUTUMN, Plant(Battery(9.4, 5., 5.), WINDOW, kwp, False), y.Tariff('fixed', (.35,) * 24),
                     y.Assumptions(), share=AUTUMN_SHARE)
    assert not result['period']['whole_year'] and result['tables']['fixed']['solar'] == [0, 2, 4, 6, 8]


def test_a_house_without_solar_gets_the_season_of_the_country():
    bare = autumn(0.)
    new = y.solar_per_kwp(bare, None, AUTUMN_SHARE)
    assert sum(new) == pytest.approx(950. * .11)
    october, december = (sum(sun for sun, (key, _) in zip(new, bare.local) if key == (2025, month))
                         for month in (10, 12))
    assert october > 2 * december
    result = what_if(bare, AUTUMN, Plant(None, WINDOW, None, False), y.Tariff('unknown'), y.Assumptions(),
                     share=AUTUMN_SHARE)
    assert result['tables']['fixed']['solar'] == [0, 2, 4, 6, 8]
    assert result['feed']['balcony'] is not None


def test_without_a_basis_there_is_no_more_solar():
    result = answer(battery=None, solar=False, days=20)
    assert result['feed']['balcony'] is not None
    year = house(20, solar=False)
    nothing = what_if(year, {'from': date(2026, 1, 1), 'to': date(2026, 1, 20), 'days': 20, 'measured': 20},
                      Plant(None, WINDOW, None, False), y.Tariff('unknown'), y.Assumptions())
    assert nothing['feed']['balcony'] is None
    assert all(table['solar'] == [0] and len(table['year']) == 1 for table in nothing['tables'].values())


def never_feeding_in():
    """A house whose surplus was curtailed instead of fed in, and the same hours with what was lost."""
    year = house(130)
    solar = tuple(sun - surplus for sun, surplus in zip(year.solar, year.exported))
    metered = replace(year, solar=solar, exported=(0.,) * len(year.load))
    return metered, replace(metered, lost=year.exported)


def test_more_storage_brings_more_with_the_curtailed_power():
    metered, lost = never_feeding_in()
    nothing = y.Assumptions(feed_in=0., new_feed_in=0.)
    gains = []
    for year in (metered, lost):
        table = answer(year=year, assumptions=nothing)['tables']['fixed']
        gains.append(table['year'][0][-1])
    assert gains[1] > gains[0]


@pytest.mark.parametrize('rate, paid', ((0., False), (.078, True)))
def test_the_table_says_whether_the_surplus_of_new_modules_earns_anything(rate, paid):
    result = answer(days=40, assumptions=y.Assumptions(new_feed_in=rate))
    assert {table['surplus_paid'] for table in result['tables'].values()} == {paid}


def test_the_proof_against_the_meter_leaves_the_curtailed_power_out():
    metered, lost = never_feeding_in()
    assert answer(year=lost)['proof'] == answer(year=metered)['proof']


@pytest.mark.parametrize('own, selling', ((y.Tariff('fixed', (.35,) * 24), False),
                                          (y.Tariff('dynamic', (.12,) * 6 + (.185,) * 18), True)))
def test_twice_the_power_is_never_worse_and_says_nothing_without_a_storage(own, selling):
    faster = [table['faster'] for table in answer(own, Battery(9.4, 1., 1.), selling=selling)['tables'].values()]
    assert all(value >= 0 for table in faster for value in table.values())
    assert any(table['year'] > 0 for table in faster)
    assert all(table['faster'] is None for table in answer(own, None, selling=selling)['tables'].values())


# The surcharge of the dynamic tariff that the invented house has besides its windows, and the one with them.
PLAIN, WINDOWS = y.Tariff('dynamic', (.185,) * 24), y.Tariff('dynamic', (.12,) * 6 + (.185,) * 18)


def cost(result):
    return result['tables']['marketing']['cost_year']


def today(result, key, span):
    """What today's house pays and earns at the meter with this tariff."""
    _, spent, _, earned, *_ = result['tables'][key]['use_' + span][0][0]
    return {'spent': spent, 'earned': earned}


@pytest.mark.parametrize('rate, mode', ((.05, 'both'), (.078, 'sell')))
def test_the_use_of_the_storage_that_costs_the_house_least_counts_for_the_whole_table(rate, mode):
    # The sun brought 6 ct on average: at 5 ct there is no premium that charging from the grid and selling would give away.
    rates = y.Assumptions(feed_in=rate, new_feed_in=rate)
    result = answer(assumptions=rates)
    single = {one: answer(assumptions=rates, modes=(one,)) for one in ('both', 'sell')}
    assert min(single, key=lambda one: cost(single[one])) == mode
    assert result['tables']['marketing'] == single[mode]['tables']['marketing']
    assert result['tables']['marketing']['mode'] == mode
    # Where nothing is sold the storage may still charge from the grid.
    assert {result['tables'][key]['mode'] for key in ('fixed', 'dynamic', 'section14a')} == {'grid'}


def test_without_a_storage_the_smallest_new_one_decides_what_it_does():
    rates = y.Assumptions(feed_in=.12, new_feed_in=.12)
    result = answer(battery=None, assumptions=rates)
    single = {one: answer(battery=None, assumptions=rates, modes=(one,))['tables']['marketing'] for one in ('both', 'sell')}
    first = {one: table['year'][0][1] for one, table in single.items()}
    assert first['both'] != first['sell']
    assert result['tables']['marketing'] == single[max(first, key=first.get)]
    # Whatever a storage would do, the house of today gets its premium.
    assert single['both']['cost_year'] == single['sell']['cost_year']


def test_what_the_person_chose_counts_even_if_it_costs_more():
    chosen = answer(modes=('both',))
    assert chosen['tables']['marketing']['mode'] == 'both' and cost(chosen) > cost(answer())


@pytest.mark.parametrize('own, selling, key, instead', (
    # Sold at the prices of today's tariff, or else as the direct marketing of the comparison.
    (y.Tariff('fixed', (.35,) * 24), False, 'marketing', 'section14a'), (WINDOWS, True, 'marketing', 'section14a'),
    (PLAIN, True, 'own', 'dynamic')))
def test_selling_at_the_exchange_is_compared_with_the_rate_at_the_same_prices_of_the_grid(own, selling, key, instead):
    result = answer(own, selling=selling)
    exchange = result['exchange']
    assert exchange['key'] == key and exchange['fee'] == {'year': round(140 * 130 / 365), 'month': round(140 * 30 / 365)}
    for span in ('year', 'month'):
        assert exchange['instead'][span] == today(result, instead, span)


def test_without_a_sale_at_the_exchange_there_is_nothing_to_compare():
    assert answer(market=False, selling=True)['exchange'] is None and answer(germany=False)['exchange'] is None
    assert answer(solar=False)['exchange'] is None
    # Without a device to dim the plain dynamic price is the one of both.
    steady = answer(steerable=False)
    assert steady['exchange']['instead']['year'] == today(steady, 'dynamic', 'year')


def test_a_storage_of_an_odd_size_gains_nothing_by_the_rounding_of_its_table():
    # 10.234 kWh stand in the table as 10.2. Its power is never short, so that twice as much brings nothing at all.
    for table in answer(battery=Battery(9.62, 50., 50.))['tables'].values():
        assert table['sizes'][table['now']] == 10.2 and table['faster'] == {'year': 0., 'month': 0.}
