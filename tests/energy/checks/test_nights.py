from datetime import date, datetime, timedelta

import pytest

from custom_components.eos_energiezentrale.energy.checks.nights import (check_baseload, check_battery_import,
                                                                         grid_share, standby_potential)

from helpers.plant_data import ZONE, series, span

NOW = datetime(2026, 6, 20, 9, tzinfo=ZONE)
TODAY = NOW.date()
FIRST = TODAY - timedelta(days=45)
AFTER = TODAY + timedelta(days=1)


def house(night=lambda day: 300.):
    return series(FIRST, AFTER, lambda day, at: night(day) if at < 5 else 800.)


def test_less_consumption_around_the_clock_is_shown_as_a_range_of_money_for_the_grid_part():
    items, [tip] = check_baseload(house(), {}, NOW, ZONE, .30, .5)
    assert [(item.check, item.code) for item in items] == [('G1', 'baseload_ok')]
    assert tip.to_dict() == {'code': 'standby', 'numbers': {'watts': 50, 'base_w': 300., 'kwh': 438, 'nights': 14, 'share': .5,
                                                            'price_ct': 30., 'eur_low': 46, 'eur_high': 85}}


@pytest.mark.parametrize('price, share', ((None, .5), (.30, None)))
def test_without_a_price_or_the_grid_part_the_tip_shows_energy_only(price, share):
    _, [tip] = check_baseload(house(), {}, NOW, ZONE, price, share)
    assert tip.numbers == {'watts': 50, 'base_w': 300., 'kwh': 438, 'nights': 14}


def test_what_always_runs_comes_from_the_quietest_nights_not_from_the_latest():
    # Two months of electric heating that is not measured on its own, after weeks without it.
    heated = series(TODAY - timedelta(days=85), AFTER,
                    lambda day, at: (1000. if day > TODAY - timedelta(days=65) else 300.) if at < 5 else 800.)
    _, [tip] = check_baseload(heated, {}, NOW, ZONE, None, None)
    assert (tip.numbers['base_w'], tip.numbers['nights']) == (300., 14)


def test_nights_from_more_than_three_months_ago_say_nothing_about_today():
    older = series(TODAY - timedelta(days=150), AFTER,
                   lambda day, at: (150. if day < TODAY - timedelta(days=100) else 300.) if at < 5 else 800.)
    _, [tip] = check_baseload(older, {}, NOW, ZONE, None, None)
    assert tip.numbers['base_w'] == 300.


@pytest.mark.parametrize('count, nights', ((9, []), (10, [10])))
def test_the_tip_needs_ten_nights(count, nights):
    few = series(AFTER - timedelta(days=count), AFTER, lambda day, at: 300. if at < 5 else 800.)
    _, tips = check_baseload(few, {}, NOW, ZONE, None, None)
    assert [tip.numbers['nights'] for tip in tips] == nights


def test_a_tip_below_twenty_euros_a_year_is_not_shown():
    _, tips = check_baseload(house(), {}, NOW, ZONE, .30, .1)
    assert tips == []


def test_the_grid_part_counts_only_what_the_house_takes_and_needs_a_month():
    total = series(FIRST, AFTER, lambda day, at: 400.)
    grid = series(FIRST, AFTER, lambda day, at: 600. if at < 12 else -200.)
    assert grid_share(grid, total) == pytest.approx(.5)
    assert grid_share(grid, series(TODAY - timedelta(days=10), AFTER, lambda day, at: 400.)) is None


def test_a_higher_consumption_in_the_last_week_of_nights_is_reported():
    higher = house(lambda day: 400. if day > TODAY - timedelta(days=7) else 300.)
    [item], _ = check_baseload(higher, {}, NOW, ZONE, .30, None)
    assert (item.state, item.code, item.severity) == ('finding', 'baseload_up', 'info')
    assert item.numbers == {'now_w': 400., 'before_w': 300., 'delta_w': 100., 'heating': False}
    assert item.signature == 'baseload:1'


def test_coming_back_from_some_weeks_away_is_no_rise():
    def away(day):
        return 180. if TODAY - timedelta(days=28) <= day < TODAY - timedelta(days=7) else 310.

    long = series(TODAY - timedelta(days=80), AFTER, lambda day, at: away(day) if at < 5 else 800.)
    [item], _ = check_baseload(long, {}, NOW, ZONE, .30, None)
    assert (item.state, item.code) == ('ok', 'baseload_ok')
    # Without enough nights before the last four weeks there is nothing to compare the return with.
    short = series(FIRST, AFTER, lambda day, at: away(day) if at < 5 else 800.)
    [item], _ = check_baseload(short, {}, NOW, ZONE, .30, None)
    assert item.code == 'baseload_up'


def test_a_rise_above_both_periods_before_is_reported():
    long = series(TODAY - timedelta(days=80), AFTER,
                  lambda day, at: (400. if day > TODAY - timedelta(days=7) else 300.) if at < 5 else 800.)
    [item], _ = check_baseload(long, {}, NOW, ZONE, .30, None)
    assert (item.code, item.numbers['before_w']) == ('baseload_up', 300.)


@pytest.mark.parametrize('month, heating', ((9, False), (10, True), (11, True), (12, False)))
def test_the_heating_season_is_named_only_in_october_and_november(month, heating):
    now = datetime(2026, month, 20, 9, tzinfo=ZONE)
    day_of = now.date()
    long = series(day_of - timedelta(days=45), day_of + timedelta(days=1),
                  lambda day, at: (400. if day > day_of - timedelta(days=7) else 300.) if at < 5 else 800.)
    [item], _ = check_baseload(long, {}, now, ZONE, .30, None)
    assert (item.code, item.numbers['heating']) == ('baseload_up', heating)


def test_a_few_busy_nights_are_no_change():
    some = house(lambda day: 600. if day > TODAY - timedelta(days=3) else 300.)
    [item], _ = check_baseload(some, {}, NOW, ZONE, .30, None)
    assert item.code == 'baseload_ok'


def test_nights_in_which_the_battery_charges_are_left_out():
    charging = series(FIRST, AFTER, lambda day, at: 500. if at < 5 and day.day % 3 else 0.)
    [item], _ = check_baseload(house(), charging, NOW, ZONE, .30, None)
    assert (item.state, item.code) == ('unknown', 'charging_at_night')


def test_without_a_house_sensor_the_nights_are_not_checkable():
    [item], tips = check_baseload({}, {}, NOW, ZONE, .30, .5)
    assert (item.state, item.code, tips) == ('unknown', 'no_house', [])


def import_check(draw=80., discharge=400., soc=60., days=40, price=.30):
    first = TODAY - timedelta(days=days)
    return check_battery_import(series(first, AFTER, lambda day, at: draw),
                                series(first, AFTER, lambda day, at: -discharge),
                                series(first, AFTER, lambda day, at: soc), NOW, ZONE, 10., 5000., price)


def test_grid_draw_despite_a_charged_battery_is_reported_with_its_yearly_cost():
    [item], [tip] = import_check()
    assert (item.check, item.code, item.severity) == ('A13', 'standby_import', 'warning')
    assert item.numbers == {'watts': 80., 'nights': 7, 'hours': 56} and item.signature == 'standby:1'
    assert tip.to_dict() == {'code': 'battery_import', 'numbers': {'watts': 80., 'kwh': 234, 'days': 30, 'eur_low': 49,
                                                                    'eur_high': 91, 'price_ct': 30.}}


def test_the_picture_shows_the_grid_draw_of_each_of_the_last_nights():
    [item], _ = import_check(days=10)
    values = item.chart['values']
    assert item.chart['type'] == 'nights' and len(values) == 14
    assert [watts for _, watts in values[-7:]] == [80] * 7 and values[0][1] is None
    assert [date.fromisoformat(day) for day, _ in values] == span(date.fromisoformat(values[0][0]),
                                                              date.fromisoformat(values[-1][0]) + timedelta(days=1))


def test_the_yearly_cost_needs_a_month_of_values():
    [item], tips = import_check(days=20)
    assert item.code == 'standby_import' and tips == []


@pytest.mark.parametrize('draw, state, code', ((0., 'ok', 'no_standby_import'),
                                               (600., 'unknown', 'discharge_limited')))
def test_no_draw_is_in_order_and_a_large_draw_is_a_discharge_limit(draw, state, code):
    [item], tips = import_check(draw=draw)
    assert (item.state, item.code, tips) == (state, code, [])


@pytest.mark.parametrize('discharge, soc', ((0., 60.), (4900., 60.), (400., 12.)))
def test_an_idle_full_or_empty_battery_says_nothing(discharge, soc):
    [item], _ = import_check(discharge=discharge, soc=soc)
    assert (item.state, item.code) == ('unknown', 'too_few_nights')


@pytest.mark.parametrize('missing, reason', ((0, 'no_battery'), (1, 'no_soc'), (2, 'no_grid')))
def test_missing_values_make_the_draw_not_checkable(missing, reason):
    values = [series(FIRST, AFTER, lambda day, at: 1.) for _ in range(3)]
    values[missing] = {}
    battery, soc, grid = values
    [item], _ = check_battery_import(grid, battery, soc, NOW, ZONE, 10., None, .30)
    assert (item.state, item.code) == ('unknown', reason)


def jumping(day, at):
    """Electric heating in the consumption of the house: the nights jump from 200 to 800 W."""
    return 200. + 150. * (day.toordinal() % 5) if at < 5 else 900.


def test_nights_that_jump_around_say_nothing_about_a_change_or_a_saving():
    heated = series(TODAY - timedelta(days=80), AFTER, jumping)
    items, tips = check_baseload(heated, {}, NOW, ZONE, .30, .5)
    assert [(item.state, item.check, item.code) for item in items] == [('unknown', 'G1', 'fluctuating')]
    assert tips == []


def test_only_the_latest_week_jumping_is_enough_to_say_nothing():
    mixed = series(TODAY - timedelta(days=80), AFTER,
                   lambda day, at: jumping(day, at) if day > TODAY - timedelta(days=7) else 300. if at < 5 else 800.)
    [item], _ = check_baseload(mixed, {}, NOW, ZONE, .30, None)
    assert item.code == 'fluctuating'


@pytest.mark.parametrize('base, noise', ((300., 35.), (600., 55.)))
def test_small_differences_between_the_nights_are_no_heating(base, noise):
    steady = series(TODAY - timedelta(days=80), AFTER,
                    lambda day, at: base + noise * (day.toordinal() % 3 - 1) if at < 5 else 900.)
    items, [_] = check_baseload(steady, {}, NOW, ZONE, .30, .5)
    assert [(item.check, item.code) for item in items] == [('G1', 'baseload_ok')]


@pytest.mark.parametrize('month, south, heating', ((10, False, True), (4, False, False), (10, True, False),
                                                   (4, True, True)))
def test_the_start_of_the_heating_season_depends_on_the_side_of_the_equator(month, south, heating):
    now = datetime(2026, month, 20, 9, tzinfo=ZONE)
    higher = series(now.date() - timedelta(days=60), now.date() + timedelta(days=1),
                    lambda day, at: (450. if day > now.date() - timedelta(days=7) else 300.) if at < 5 else 800.)
    [item], _ = check_baseload(higher, {}, now, ZONE, .30, None, south)
    assert (item.code, item.numbers['heating']) == ('baseload_up', heating)


def test_the_potential_shows_a_usual_day_of_the_quietest_nights():
    potential = standby_potential(house(), {}, NOW, ZONE, .30, .5)
    assert potential == {'state': 'tip', 'base_w': 300., 'nights': 14, 'from': (TODAY - timedelta(days=13)).isoformat(),
                         'to': TODAY.isoformat(), 'day': [300] * 5 + [800] * 19, 'watts': 50, 'max_w': 200,
                         'share': .5, 'price': .30, 'spread': .3, 'now_w': None, 'may_include_heating': False}


@pytest.mark.parametrize('night, price, share, max_w', ((150., .30, .5, 150), (300., None, None, 200)))
def test_the_potential_stops_at_what_runs_and_needs_no_price(night, price, share, max_w):
    potential = standby_potential(house(lambda day: night), {}, NOW, ZONE, price, share)
    assert (potential['state'], potential['max_w'], potential['price']) == ('tip', max_w, price)


@pytest.mark.parametrize('night, price, share, why', ((80., .30, .5, 'base'), (300., .30, .1, 'money')))
def test_hardly_anything_to_get_is_said_as_such(night, price, share, why):
    potential = standby_potential(house(lambda day: night), {}, NOW, ZONE, price, share)
    assert (potential['state'], potential['why'], potential['base_w'], len(potential['day'])) == ('little', why, night, 24)
    assert 'watts' not in potential


@pytest.mark.parametrize('values, battery, reason', (
    ({}, {}, 'no_house'),
    (series(AFTER - timedelta(days=9), AFTER, lambda day, at: 300.), {}, 'too_few_nights'),
    (series(FIRST, AFTER, lambda day, at: 300.), series(FIRST, AFTER, lambda day, at: 500.), 'charging_at_night'),
    (series(FIRST, AFTER, jumping), {}, 'fluctuating'),
))
def test_a_potential_that_cannot_be_measured_names_the_reason(values, battery, reason):
    assert standby_potential(values, battery, NOW, ZONE, .30, .5) == {'state': 'unknown', 'reason': reason}


def heat_pump(now, days, warm=200., south=False):
    """A house whose nights take ``warm`` W in the warm months and 900 W in the others, up to ``now``."""
    months = (11, 12, 1, 2, 3) if south else (5, 6, 7, 8, 9)
    return series(now.date() - timedelta(days=days), now.date() + timedelta(days=1),
                  lambda day, at: (warm if day.month in months else 900.) if at < 5 else 1200.)


WINTER = datetime(2027, 1, 20, 9, tzinfo=ZONE)


def test_in_the_season_of_heating_the_warm_months_show_what_always_runs():
    potential = standby_potential(heat_pump(WINTER, 365), {}, WINTER, ZONE, .30, .5)
    assert (potential['base_w'], potential['now_w'], potential['may_include_heating']) == (200., 900., False)
    assert potential['from'] < '2026-10-01'
    _, [tip] = check_baseload(heat_pump(WINTER, 365), {}, WINTER, ZONE, None, None)
    assert tip.numbers['base_w'] == 200.


def test_without_warm_months_the_heating_may_be_in_what_always_runs():
    potential = standby_potential(heat_pump(WINTER, 80), {}, WINTER, ZONE, .30, .5)
    assert (potential['base_w'], potential['now_w'], potential['may_include_heating']) == (900., None, True)
    metered = standby_potential(heat_pump(WINTER, 80), {}, WINTER, ZONE, .30, .5, heat_metered=True)
    assert (metered['base_w'], metered['may_include_heating']) == (900., False)


def test_the_heating_now_comes_from_the_last_two_weeks_not_from_the_start_of_autumn():
    # Heating from October on, more and more of it: the quietest nights of the last months are those of October.
    december = datetime(2026, 12, 26, 9, tzinfo=ZONE)
    house_ = series(december.date() - timedelta(days=200), december.date() + timedelta(days=1),
                    lambda day, at: (200. if day < date(2026, 10, 1) else 400. if day < date(2026, 11, 15) else 1200.)
                    if at < 5 else 1500.)
    potential = standby_potential(house_, {}, december, ZONE, .30, .5)
    assert (potential['base_w'], potential['now_w']) == (200., 1200.)


def test_no_heating_is_named_in_the_warm_season_or_where_it_has_a_sensor():
    summer = datetime(2026, 8, 20, 9, tzinfo=ZONE)
    higher = series(summer.date() - timedelta(days=300), summer.date() + timedelta(days=1),
                    lambda day, at: (500. if day > summer.date() - timedelta(days=30) else 200.) if at < 5 else 800.)
    assert standby_potential(higher, {}, summer, ZONE, .30, .5)['now_w'] is None
    assert standby_potential(heat_pump(WINTER, 365), {}, WINTER, ZONE, .30, .5, heat_metered=True)['now_w'] is None


def test_the_warm_months_are_the_other_ones_south_of_the_equator():
    july = datetime(2027, 7, 20, 9, tzinfo=ZONE)
    potential = standby_potential(heat_pump(july, 365, south=True), {}, july, ZONE, .30, .5, heating_south=True)
    assert (potential['base_w'], potential['now_w']) == (200., 900.)
