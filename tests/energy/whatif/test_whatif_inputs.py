from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.whatif import inputs
from custom_components.eos_energiezentrale.energy.whatif import year as y
from custom_components.eos_energiezentrale.energy.whatif.planner import Battery

from helpers.whatif import house

ZONE = ZoneInfo('Europe/Berlin')
NOW = datetime(2026, 5, 20, 12, 30, tzinfo=timezone.utc)
HOURS = [datetime(2026, 4, 1, tzinfo=timezone.utc) + timedelta(hours=index) for index in range(24 * 30)]


def test_the_meters_of_the_energy_dashboard_in_both_forms():
    sources = [
        {'type': 'grid', 'stat_energy_from': 'sensor.in', 'stat_energy_to': 'sensor.out'},
        {'type': 'grid', 'flow_from': [{'stat_energy_from': 'sensor.in_2'}], 'flow_to': [{'stat_energy_to': None}]},
        {'type': 'solar', 'stat_energy_from': 'sensor.roof'}, {'type': 'solar', 'stat_energy_from': 'sensor.roof'},
        {'type': 'battery', 'stat_energy_from': 'sensor.discharged', 'stat_energy_to': 'sensor.charged'},
        {'type': 'battery', 'stat_energy_from_grid': 'sensor.from_grid', 'stat_energy_from_solar': 'sensor.from_sun',
         'stat_energy_to_home': 'sensor.to_home', 'stat_energy_to_grid': 'sensor.to_grid'},
        {'type': 'water', 'stat_energy_from': 'sensor.water'}, 'nonsense']
    assert inputs.flow_statistics(sources) == {
        'imported': ['sensor.in', 'sensor.in_2'], 'exported': ['sensor.out'], 'solar': ['sensor.roof'],
        'charged': ['sensor.charged', 'sensor.from_grid', 'sensor.from_sun'],
        'discharged': ['sensor.discharged', 'sensor.to_home', 'sensor.to_grid']}


def test_at_most_ten_meters_of_a_kind():
    sources = [{'type': 'solar', 'stat_energy_from': f'sensor.pv_{index}'} for index in range(14)]
    assert len(inputs.flow_statistics(sources)['solar']) == 10


@pytest.mark.parametrize('capacity, low, high, size, window', [
    (10000, 10, 100, 9., (10., 100.)), (10000, 10, 90, 8., (10., 90.)), (20000, 0, 100, 20., (0., 100.))])
def test_the_charge_window_of_the_settings_says_what_can_be_used(capacity, low, high, size, window):
    battery, used, assumed = inputs.battery(capacity, low, high, 5000, 3000, 2000)
    assert (battery.size, used, assumed) == (pytest.approx(size), window, [])


@pytest.mark.parametrize('low, high', [(None, 90), (10, None), (80, 80), (90, 10), (-5, 90), (10, 120)])
def test_a_missing_or_contradicting_window_counts_the_whole_storage_and_says_so(low, high):
    battery, window, assumed = inputs.battery(10000, low, high, 5000, 3000, 2000)
    assert (battery.size, window, assumed) == (10., (0., 100.), ['window'])


@pytest.mark.parametrize('charge, give, grid, powers, assumed', [
    (5000, 3000, 2000, (5., 3., 2.), []),
    # 0 W is a setting: such a storage does not charge, give or take anything from the grid.
    (0, 3000, 2000, (0., 3., 0.), []), (5000, 0, 2000, (5., 0., 2.), []), (5000, 3000, 0, (5., 3., 0.), []),
    # The grid never charges faster than the storage can.
    (2000, 3000, 9000, (2., 3., 2.), []),
    # What is missing or impossible is something usual: full in two hours, and from the grid as fast as from the sun.
    (None, 3000, 2000, (4.5, 3., 2.), ['power']), (5000, None, 2000, (5., 4.5, 2.), ['power']),
    (-1, 'much', 2000, (4.5, 4.5, 2.), ['power']), (5000, 3000, None, (5., 3., 5.), ['grid']),
    (None, None, None, (4.5, 4.5, 4.5), ['power', 'grid'])])
def test_charging_giving_and_the_grid_come_from_the_settings(charge, give, grid, powers, assumed):
    battery, _, named = inputs.battery(10000, 10, 100, charge, give, grid)
    assert (battery.power, battery.discharge_power, battery.grid_power) == pytest.approx(powers)
    assert named == assumed


@pytest.mark.parametrize('grid, sells, modes', [
    (None, True, ('both', 'sell')), (None, False, ('grid',)), (5., True, ('both', 'sell')), (5., False, ('grid',)),
    (0., True, ('sell',)), (0., False, ('solar',))])
def test_what_the_storage_probably_may_do(grid, sells, modes):
    battery = None if grid is None else Battery(10., 5., grid)
    assert inputs.usual_modes(battery, sells) == modes


@pytest.mark.parametrize('discharged, sold_beyond_sun, sold', [(100., 6., True), (100., 4., False), (0., 0., False)])
def test_a_storage_that_evidently_fed_into_the_grid(discharged, sold_beyond_sun, sold):
    year = house(1)
    year = replace(year, exported=(year.solar[0] + sold_beyond_sun, *year.solar[1:]),
                   discharged=(discharged, *year.discharged[1:]))
    assert inputs.sold_from_storage(year) == sold


@pytest.mark.parametrize('capacity', (None, 'unknown', 0, 400))
def test_no_storage_without_a_size(capacity):
    assert inputs.battery(capacity, 10, 5000, 5000) is None


def test_the_entered_power_counts_only_while_the_check_does_not_doubt_it():
    planes = [('Dach', 6., None), ('Carport', 1.5, .8)]
    assert inputs.entered_power(planes, ()) == 7.5
    assert inputs.entered_power(planes, [{'check': 'M9', 'state': 'ok'}]) == 7.5
    assert inputs.entered_power(planes, [{'check': 'M9', 'state': 'finding'}]) is None
    assert inputs.entered_power(None, ()) is None and inputs.entered_power([], ()) is None


def test_a_fixed_price_set_in_the_integration_is_known():
    tariff, state = inputs.own_tariff(32., {}, {}, ZONE, NOW)
    assert (tariff.kind, tariff.by_hour[0], state) == ('fixed', .32, 'recognised')


def test_a_fixed_price_of_the_sensor_is_recognised_in_ct():
    tariff, state = inputs.own_tariff(None, {hour: 31. for hour in HOURS}, {}, ZONE, NOW)
    assert (tariff.kind, tariff.by_hour[5], state) == ('fixed', pytest.approx(.31), 'recognised')


def test_a_price_that_changes_daily_needs_the_exchange_prices():
    spot = {hour: .05 + .01 * (hour.day * 7 + hour.hour) % 11 / 10 for hour in HOURS}
    prices = {hour: (1.19 * value + .2) * 100 for hour, value in spot.items()}
    assert inputs.own_tariff(None, prices, {}, ZONE, NOW)[1] == 'needs_market'
    tariff, state = inputs.own_tariff(None, prices, spot, ZONE, NOW)
    assert (tariff.kind, tariff.usual, state) == ('dynamic', pytest.approx(.2), 'recognised')


@pytest.mark.parametrize('prices', [{}, {hour: 30. for hour in HOURS[:48]}])
def test_too_few_prices_stay_unknown(prices):
    assert inputs.own_tariff(None, prices, {}, ZONE, NOW)[1] == 'unknown'


def test_the_old_prices_of_a_silent_sensor_say_nothing_about_today():
    prices = {hour: 31. for hour in HOURS}
    assert inputs.own_tariff(None, prices, {}, ZONE, HOURS[-1] + timedelta(days=50))[1] == 'recognised'
    assert inputs.own_tariff(None, prices, {}, ZONE, HOURS[-1] + timedelta(days=61))[1] == 'unknown'


def test_the_newer_price_counts_after_a_change():
    prices = {hour: 30. if hour < HOURS[400] else 33. for hour in HOURS}
    tariff, state = inputs.own_tariff(None, prices, {}, ZONE, NOW)
    assert (state, tariff.by_hour[0]) == ('recognised', pytest.approx(.33))


def test_price_changes_of_the_past_do_not_make_a_tariff_follow_the_exchange():
    newest, prices = datetime(2026, 12, 20, tzinfo=timezone.utc), {}
    for index in range(24 * 365):
        day = index // 24
        # Two new prices in the last five days, before that one every six weeks.
        prices[newest - timedelta(hours=index)] = 40. if day < 2 else 38. if day < 5 else 35. - day // 40
    assert inputs.own_tariff(None, prices, {}, ZONE, newest + timedelta(minutes=30))[1] == 'unknown'
    assert inputs.mean_price(prices) == pytest.approx(sum(prices.values()) / len(prices), abs=.01)


@pytest.mark.parametrize('accounting, rate', (
    ({'constant_ct': 8.11}, 8.11),
    ({'series': [{'price_ct': 8.}, {'price_ct': 8.04}]}, 8.02),
    ({'series': [{'price_ct': 6.}, {'price_ct': 9.}]}, None),
    ({'series': []}, None),
    ({'constant_ct': 80.}, None),
    (None, None),
))
def test_one_steady_feed_in_rate_is_recognised(accounting, rate):
    assert inputs.steady_feed_in(accounting) == rate


def test_the_meters_that_count_a_storage_too_are_those_the_plant_check_named():
    items = [
        {'check': 'M2', 'state': 'finding', 'code': 'storage_on_meter', 'signature': 'storage:sensor.hybrid',
         'numbers': {'entered_kw': 3.}},
        {'check': 'M2', 'state': 'finding', 'code': 'storage_in_yield', 'signature': 'storage:meter:yield',
         'numbers': {}},
        {'check': 'M2', 'state': 'finding', 'code': 'pv_at_night', 'signature': 'measurement:pv_at_night:solar'},
        {'check': 'M2', 'state': 'ok', 'code': 'night_ok'}]
    assert inputs.storage_meters(items) == {'sensor.hybrid': 3., 'meter:yield': 0.}
    assert inputs.storage_meters(None) == {}


def test_section_14a_needs_a_device_to_dim():
    plain, windows = y.Tariff('fixed', (.3,) * 24), y.Tariff('dynamic', (.12,) * 6 + (.19,) * 18)
    assert inputs.steerable(plain, 5000, False) and inputs.steerable(plain, None, True)
    assert inputs.steerable(windows, None, False)
    assert not inputs.steerable(plain, 4200, False) and not inputs.steerable(plain, None, None)


def test_the_flat_reduction_of_section_14a_goes_with_the_device_and_not_with_the_price():
    plain, hours = y.Tariff('dynamic', (.19,) * 24), y.Tariff('hours', (.28,) * 6 + (.36,) * 18)
    windows = y.Tariff('dynamic', (.12,) * 6 + (.19,) * 18)
    # The windows of the network fee come only together with it, whatever was said.
    assert inputs.flat_reduction(windows, None, {'reduced': False}) == 'sure'
    for tariff in (plain, hours, y.Tariff('unknown')):
        assert inputs.flat_reduction(tariff, None, {}) == 'open'
        assert [inputs.flat_reduction(tariff, f'modul{number}', {}) for number in (1, 2, 3)] == ['known', None, 'known']
        # What the person says on the page counts more than what the setup was told.
        assert inputs.flat_reduction(tariff, 'modul1', {'reduced': False}) == 'open'
        assert inputs.flat_reduction(tariff, None, {'reduced': True}) == 'known'
    assert inputs.checked_assumptions({'reduced': True}) == {'reduced': True}
    assert inputs.assumptions({'reduced': True}) == inputs.assumptions({})


def test_the_mean_of_the_own_prices_needs_three_days_of_them():
    prices = {hour: 20. + 10 * (index % 2) for index, hour in enumerate(HOURS[:72])}
    assert inputs.mean_price(prices) == 25.
    assert inputs.mean_price(dict(list(prices.items())[1:])) is None and inputs.mean_price(None) is None
    assert inputs.mean_price(dict.fromkeys(prices, 2.)) is None
    assert inputs.assumptions({}, price_ct=25.).fixed_price == pytest.approx(.25)


def test_a_roof_that_feeds_everything_into_the_grid():
    year = house(40)
    full = replace(year, imported=year.load, exported=year.solar)
    assert inputs.full_feed_in(full)
    # The meter of the grid counts an hour later than that of the roof.
    assert inputs.full_feed_in(replace(full, exported=(0.,) + year.solar[:-1]))
    assert not inputs.full_feed_in(year)
    little = tuple(value / 2 for value in year.solar)
    assert not inputs.full_feed_in(replace(full, solar=little, exported=little))


def test_a_house_that_never_feeds_in_gets_nothing_for_new_modules_either():
    year = house()
    assert y.feeds_in(year) and not y.feeds_in(replace(year, exported=(0.,) * len(year.load)))
    assert y.feeds_in(house(solar=False))
    usual = inputs.assumptions({}, feed_in_ct=8.2)
    assert (usual.feed_in, usual.new_feed_in) == (pytest.approx(.082), .07)
    assert inputs.assumptions({}, feed_in_ct=0.).new_feed_in == .07
    never = inputs.assumptions({}, feed_in_ct=0., never_feeds_in=True)
    assert (never.feed_in, never.new_feed_in) == (0., 0.)
    assert inputs.assumptions({'new_feed_in_ct': 5.}, feed_in_ct=0., never_feeds_in=True).new_feed_in == pytest.approx(.05)
    view = inputs.assumption_view(y.Tariff('unknown'), {}, feed_in_ct=8.2)
    assert view['feed_in_ct'] == {'value': 8.2, 'usual': 8.2, 'recognised': True}
    assert view['new_feed_in_ct'] == {'value': 7., 'usual': 7., 'recognised': False}


@pytest.mark.parametrize('mode', ['solar', 'grid', 'sell', 'both'])
def test_what_the_storage_may_do_can_be_chosen(mode):
    assert inputs.checked_assumptions({'storage_mode': mode}) == {'storage_mode': mode}
    assert inputs.assumptions({'storage_mode': mode}) == inputs.assumptions({})


def test_assumptions_are_checked_and_only_the_set_ones_change():
    assert inputs.checked_assumptions({'fixed_price_ct': 40, 'storage_cost_eur': '300'}) == {
        'fixed_price_ct': 40., 'storage_cost_eur': 300.}
    changed = inputs.assumptions({'fixed_price_ct': 40., 'feed_in_ct': 8., 'storage_cost_eur': 300.})
    assert (changed.fixed_price, changed.feed_in, changed.storage_cost, changed.surcharge) == (
        pytest.approx(.4), pytest.approx(.08), 300., .185)


@pytest.mark.parametrize('values', [{'windows': 1}, {'fixed_price_ct': 1.}, {'feed_in_ct': True},
                                    {'reduction_eur': 'much'}, {'solar_cost_eur': float('nan')}, ['fixed_price_ct'],
                                    {'storage_mode': 'monthly'}, {'storage_mode': None}, {'storage_mode': 1},
                                    {'storage_mode': ['grid']}, {'storage_mode': {}}, {'reduced': 1},
                                    {'reduced': 'yes'}, {'reduced': None}])
def test_wrong_assumptions_are_refused(values):
    with pytest.raises(ValueError):
        inputs.checked_assumptions(values)


def test_the_fields_show_what_was_recognised_until_the_person_sets_it():
    dynamic = y.Tariff('dynamic', (.19,) * 24)
    view = inputs.assumption_view(dynamic, {})
    assert view['surcharge_ct'] == {'value': 19., 'usual': 19., 'recognised': True}
    assert view['fixed_price_ct'] == {'value': 35., 'usual': 35., 'recognised': False}
    view = inputs.assumption_view(dynamic, {'surcharge_ct': 21.})
    assert view['surcharge_ct'] == {'value': 21., 'usual': 19., 'recognised': False}


def test_the_persons_price_replaces_the_recognised_one():
    fixed = y.Tariff('fixed', (.31,) * 24)
    assert inputs.chosen_tariff(fixed, {}) is fixed
    assert inputs.chosen_tariff(fixed, {'fixed_price_ct': 40.}).by_hour[0] == pytest.approx(.4)
    windows = y.Tariff('dynamic', (.12,) * 6 + (.19,) * 18)
    chosen = inputs.chosen_tariff(windows, {'surcharge_ct': 21.})
    assert chosen.usual == pytest.approx(.21) and chosen.by_hour[0] == pytest.approx(.14)


def facts(days, measured, first=date(2026, 1, 1)):
    return {'from': first, 'to': date(2026, 5, 19), 'days': days, 'measured': measured}


FLOWS = {'imported': ['a'], 'exported': ['b'], 'solar': ['c'], 'charged': ['d'], 'discharged': ['e']}


@pytest.mark.parametrize('flows, solar, storage, known, state, code', [
    ({**FLOWS, 'imported': []}, False, False, False, None, 'no_grid'),
    ({**FLOWS, 'solar': []}, True, False, False, None, 'solar_meter'),
    ({**FLOWS, 'charged': []}, False, True, True, None, 'battery_meter'),
    (FLOWS, True, True, False, None, 'capacity'),
    (FLOWS, True, True, True, facts(200, 140), 'gaps'),
    (FLOWS, True, True, True, facts(100, 80), 'too_few_days'),
    (FLOWS, True, True, True, facts(100, 95), None),
    ({**FLOWS, 'solar': [], 'charged': [], 'discharged': []}, False, False, False, facts(365, 365), None)])
def test_what_is_missing(flows, solar, storage, known, state, code):
    result = inputs.missing(flows, solar, storage, known, state, NOW, ZONE)
    assert (result and result['code']) == code


def test_the_day_from_which_there_are_enough_measurements():
    assert inputs.missing(FLOWS, False, False, False, facts(60, 60), NOW, ZONE) == {
        'code': 'too_few_days', 'date': '2026-06-19'}
    nothing = {'from': None, 'to': None, 'days': 0, 'measured': 0}
    assert inputs.missing(FLOWS, False, False, False, nothing, NOW, ZONE)['date'] == '2026-08-18'


def test_the_hours_of_the_year():
    first = date(2026, 3, 28)
    hours = inputs.year_hours({'from': first, 'to': date(2026, 3, 30), 'days': 3, 'measured': 3}, NOW, ZONE)
    assert len(hours) == 71 and hours[0] == datetime(2026, 3, 27, 23, tzinfo=timezone.utc)
    assert inputs.year_hours({'from': None, 'to': None, 'days': 0, 'measured': 0}, NOW, ZONE) == []


def test_the_share_of_a_years_sun_of_the_country():
    year = [NOW - timedelta(hours=index) for index in range(1, 365 * 24 + 1)]
    generation = {hour: 1000. if hour.hour == 12 else 0. for hour in year}
    hours = sorted(year)[-48:]
    share = inputs.country_share(hours, inputs.sun_by_hour(generation, NOW))
    assert len(share) == 48 and sum(share) == pytest.approx(2 / 365)
    assert inputs.country_share(hours, None) is None
    some = dict.fromkeys(hours[:20], .001)
    assert inputs.country_share(hours, some) is None


def test_the_sun_of_the_country_needs_nearly_a_whole_year():
    generation = {NOW - timedelta(hours=index): 1000. if index % 24 < 6 else 0. for index in range(1, 365 * 24 + 1)}
    sun = inputs.sun_by_hour(generation, NOW)
    assert set(sun) == set(generation) and sum(sun.values()) == pytest.approx(1.)
    # An older hour is told too, as a part of the last year.
    older = NOW - timedelta(days=400)
    assert inputs.sun_by_hour({**generation, older: 1000.}, NOW)[older] == pytest.approx(max(sun.values()))
    half = {hour: value for hour, value in generation.items() if hour > NOW - timedelta(days=182)}
    for useless in (None, {}, half, dict.fromkeys(generation, 0.)):
        assert inputs.sun_by_hour(useless, NOW) is None


@pytest.mark.parametrize('chosen, rate, new_rate', (({}, 0., 0.), ({'feed_in_ct': 6., 'new_feed_in_ct': 5.}, .06, .05)))
def test_the_surplus_of_a_curtailed_house_that_may_not_feed_in_is_worth_nothing(chosen, rate, new_rate):
    assumed = inputs.assumptions(chosen, feed_in_ct=8.2, curtailed=True)
    assert (assumed.feed_in, assumed.new_feed_in) == (pytest.approx(rate), pytest.approx(new_rate))


def test_the_market_value_of_solar_power_is_that_of_the_last_year():
    hours = [NOW - timedelta(hours=index) for index in range(1, 25)]
    generation = {hour: 1000. if hour.hour == 12 else 3000. if hour.hour == 13 else 0. for hour in hours}
    prices = {hour: .1 if hour.hour == 12 else .02 for hour in hours}
    assert inputs.market_value_of(prices, generation, NOW) == pytest.approx(.04)
    assert inputs.market_value_of({}, generation, NOW) is None
    old = {hour - timedelta(days=400): value for hour, value in generation.items()}
    assert inputs.market_value_of(prices, old, NOW) is None
