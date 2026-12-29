"""Savings against a comparison home without EOS Energiezentrale."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.accounting.ledger import savings
from custom_components.eos_energiezentrale.energy.accounting import stock_history
from custom_components.eos_energiezentrale.energy.accounting.ledger import COPY_FILE, Accounting, empty, open_shares
from custom_components.eos_energiezentrale.energy.eos.efficiency_curves import efficiency
from custom_components.eos_energiezentrale.energy.accounting.report_values import report_values

from helpers.accounting import curves, sample
from helpers.common import NOW, temporary_project_directory

EFFECTIVE = {'capacity_wh': 10000, 'charge_efficiency': .9, 'discharge_efficiency': 1.}
LIMITS = {'min_soc': 10, 'max_soc': 90, 'charge_w': 3000, 'discharge_w': 2000}
WINDOW = savings.battery_window(EFFECTIVE, LIMITS)


def test_the_virtual_battery_stores_pv_surplus_within_its_limits_and_losses():
    # 4 kW surplus for one hour: 3 kW charging limit, 90 % charge efficiency.
    result = savings.step((1., 0.), 5000, 1000, 1, WINDOW, 30, 8)
    assert (result['import_kwh'], result['export_kwh']) == pytest.approx((0, 1.))
    # The stored 3 kWh would have earned the feed-in tariff.
    assert result['battery'] == pytest.approx((1. + 2.7, 3 * .08))
    # 1 kWh exported; the stored 3 kWh count like export until they are withdrawn.
    assert result['cost_eur'] == pytest.approx(-4 * .08)
    # Full at 90 %: the rest is exported.
    result = savings.step((8.5, 0.), 5000, 1000, 1, WINDOW, 30, 8)
    assert result['battery'][0] == pytest.approx(9.) and result['export_kwh'] == pytest.approx(4 - .5 / .9)


def test_virtual_battery_energy_costs_the_feed_in_tariff_of_its_charge_and_its_losses():
    # 3 kWh PV at 8 ct stored as 2.7 kWh above the minimum of 1 kWh.
    stored = savings.step((1., 0.), 4000, 1000, 1, WINDOW, 30, 8)['battery']
    result = savings.step(stored, 0, 1350, 1, WINDOW, 30, 8)
    # Half of the content is delivered; it costs half of the PV that charged it.
    assert result['battery_kwh'] == pytest.approx(1.35) and result['battery_eur'] == pytest.approx(.12)
    assert result['cost_eur'] == pytest.approx(.12) and result['import_kwh'] == 0
    assert result['battery'] == pytest.approx((1. + 1.35, .12))
    # Per delivered kWh: the feed-in tariff divided by the charging efficiency.
    assert result['battery_eur'] / result['battery_kwh'] == pytest.approx(.08 / .9)


def test_the_discharge_price_follows_the_efficiency_at_the_power_of_the_moment():
    effective = {'capacity_wh': 10000., 'charge_efficiency': .94, 'discharge_efficiency': .96, 'curves': curves()}
    window = savings.battery_window(effective, {**LIMITS, 'discharge_w': 5000})
    for watts in (500, 3000):
        result = savings.step((5., .4), 0, watts, 1, window, 30, 8)
        rate = efficiency(effective, 'discharge', watts)
        # 4 kWh above the minimum are worth 0.40 EUR; the losses raise the price per delivered kWh.
        assert result['battery_eur'] == pytest.approx(.4 * watts / 1000 / rate / 4)
        assert result['battery_eur'] / result['battery_kwh'] == pytest.approx(.1 / rate)


def test_the_virtual_battery_covers_a_deficit_down_to_its_minimum_and_power_then_the_grid():
    result = savings.step((5., .4), 0, 3000, 1, WINDOW, 30, 8)
    # 2 kW discharging limit: the third kWh comes from the grid.
    assert (result['import_kwh'], result['battery_kwh']) == pytest.approx((1., 2.))
    assert result['cost_eur'] == pytest.approx(.3 + .2)
    result = savings.step((1.5, .05), 0, 1000, 1, WINDOW, 30, 8)
    # Down to the minimum: its whole value is used up.
    assert (result['import_kwh'], result['battery_eur']) == pytest.approx((.5, .05))
    assert result['battery'] == pytest.approx((1., 0.))


def test_without_battery_limits_the_comparison_home_has_no_battery():
    assert savings.battery_window(EFFECTIVE, None) is None
    assert savings.battery_window(EFFECTIVE, {**LIMITS, 'min_soc': 95}) is None
    result = savings.step(None, 500, 1500, 1, None, 30, 8)
    assert (result['import_kwh'], result['export_kwh'], result['battery']) == pytest.approx((1., 0, None))
    # The PV used directly costs nothing besides the export it replaces.
    assert result['cost_eur'] == pytest.approx(.3)


def test_the_virtual_battery_starts_at_its_minimum_and_never_charges_from_the_grid():
    model = savings.SavingsModel()
    night = model.interval({'solar': 0, 'grid': 4000, 'house_total': 1000, 'battery_soc': 50}, 1, 10, 8, WINDOW, {})
    # Reality charged its battery at night; the comparison buys the house load from the grid.
    assert night['full_eur'] == pytest.approx(.1) and night['actual_eur'] == 0
    assert model.content['full'] == pytest.approx(1.) and model.value['full'] == 0


def test_a_comparison_vehicle_charges_at_full_power_from_plug_in_to_its_target():
    model = savings.SavingsModel()
    context = {'connected': True, 'soc': 50, 'target_soc': 80, 'capacity_wh': 40000, 'efficiency': 1.,
               'max_power_w': 11000}
    first = model.interval({'solar': 0, 'grid': 500, 'house_total': 500}, 1, 30, 8, None, {'car': (0, context)})
    # 12 kWh are needed; 11 kWh in the first hour although reality waited.
    assert first['car_baseline_kwh'] == pytest.approx(11) and first['full_eur'] == pytest.approx(11.5 * .3)
    second = model.interval({'solar': 0, 'grid': 500, 'house_total': 500}, 1, 30, 8, None, {'car': (0, context)})
    assert second['car_baseline_kwh'] == pytest.approx(1)
    # Reality charged 12 kWh later and cheaper: the comparison vehicle got the same energy.
    cheap = model.interval({'solar': 0, 'grid': 12500, 'house_total': 12500}, 1, 10, 8, None,
                           {'car': (12000, context)})
    assert cheap['car_baseline_kwh'] == 0 and cheap['full_eur'] == pytest.approx(.05)
    total = savings.add(savings.add(first, second), cheap)
    total.update(actual_eur=1.5, costs={'car': 1.2})
    result = savings.report(total)
    assert result['car_eur'] == pytest.approx(12 * .3 - 1.2)
    assert result['saving_eur'] == pytest.approx(result['car_eur'] + result['other_eur'])
    car = result['consumers']['car']
    assert car['comparison_eur'] == pytest.approx(3.6) and car['actual_eur'] == pytest.approx(1.2)
    assert car['percent'] == pytest.approx((3.6 - 1.2) / 3.6 * 100)


def test_a_vehicle_charged_less_than_the_comparison_gets_the_excess_credited_on_unplug():
    model = savings.SavingsModel()
    context = {'connected': True, 'soc': 20, 'target_soc': 80, 'capacity_wh': 50000, 'efficiency': 1.,
               'max_power_w': 11000}
    model.interval({'solar': 0, 'grid': 0, 'house_total': 0}, 1, 30, 8, None, {'car': (0, context)})
    model.interval({'solar': 0, 'grid': 4000, 'house_total': 4000}, 1, 30, 8, None, {'car': (4000, context)})
    # Unplugged after 4 kWh; the comparison vehicle had taken 22 kWh.
    done = model.interval({'solar': 0, 'grid': 0, 'house_total': 0}, 1, 30, 8, None,
                          {'car': (0, {**context, 'connected': False})})
    assert done['car_baseline_kwh'] == pytest.approx(-18) and done['full_eur'] == pytest.approx(-18 * .3)
    assert model.sessions == {}


@pytest.mark.parametrize('context', [{'connected': True, 'max_power_w': 11000},
                                     {'connected': None, 'soc': 20, 'target_soc': 80, 'capacity_wh': 50000,
                                      'max_power_w': 11000}])
def test_without_a_known_goal_or_plug_in_the_comparison_vehicle_follows_the_real_energy(context):
    model = savings.SavingsModel()
    amount = model.interval({'solar': 0, 'grid': 2000, 'house_total': 2000}, .5, 30, 8, None,
                            {'car': (2000, context)})
    assert amount['car_baseline_kwh'] == pytest.approx(1.)


def test_incomplete_readings_book_nothing():
    model = savings.SavingsModel()
    assert model.interval({'solar': None, 'grid': 100, 'house_total': 100}, 1, 30, 8, WINDOW, {}) is None


def test_the_ledger_reports_savings_and_keeps_the_comparison_across_restarts():
    zone = ZoneInfo('Europe/Berlin')
    context = {'battery': LIMITS, 'vehicle': {'connected': True, 'soc': 50, 'target_soc': 60,
                                              'capacity_wh': 40000, 'efficiency': 1., 'max_power_w': 11000}}
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8, 'efficiency_source': 'manual',
                          'capacity_wh': 10000, 'charge_efficiency': .9, 'discharge_efficiency': 1.})
        ledger.observe(sample(battery_soc=50, car=0, house_total=2700, grid=900), (), context)
        ledger.observe(sample(NOW + timedelta(minutes=1), battery_soc=50, car=0, house_total=2700, grid=900), (), context)
        state = ledger.savings.state()
        assert state['sessions']['car']['baseline_kwh'] > 0
        result = ledger.report({'period': 'day'}, NOW)['savings']
        assert result['saving_eur'] == pytest.approx(result['car_eur'] + result['other_eur'])
        assert set(result['consumers']) == {'car', 'house', 'heat'}
        parts = sum(result['consumers'][key]['saving_eur'] for key in ('car', 'house', 'heat'))
        assert parts == pytest.approx(result['saving_eur'])
        assert 'consumers' not in result['bins'][0]
        # The comparison vehicle charged at once; reality has not charged yet.
        assert result['car_baseline_kwh'] > 0 and result['car_actual_kwh'] == 0
        assert result['bins'] and not result['estimated']
        restarted = Accounting(directory, zone)
        assert restarted.savings.state() == state


def test_a_session_ends_without_credit_when_reality_charged_as_much_or_the_vehicle_is_gone():
    model = savings.SavingsModel()
    context = {'connected': True, 'max_power_w': 11000}
    model.interval({'solar': 0, 'grid': 2000, 'house_total': 2000}, 1, 30, 8, None, {'car': (2000, context)})
    done = model.interval({'solar': 0, 'grid': 0, 'house_total': 0}, 1, 30, 8, None,
                          {'car': (0, {**context, 'connected': False})})
    assert done['car_baseline_kwh'] == 0 and done['full_eur'] == 0 and model.sessions == {}
    model.interval({'solar': 0, 'grid': 0, 'house_total': 0}, 1, 30, 8, None,
                   {'car/a': (0, {**context, 'soc': 50, 'target_soc': 60, 'capacity_wh': 40000})})
    # A vehicle removed from the configuration ends its session and gets its excess credited.
    gone = model.interval({'solar': 0, 'grid': 0, 'house_total': 0}, 1, 30, 8, None, {})
    assert gone['car_baseline_kwh'] == pytest.approx(-4) and model.sessions == {}


def test_house_and_heat_pump_share_the_other_saving_by_consumption_and_vehicles_get_their_own():
    total = {**savings.empty(), 'actual_eur': 4., 'rest_eur': 5., 'full_eur': 8., 'seconds': 3600,
             'vehicles': {'car/a': {'eur': 2., 'kwh': 8.}, 'car/b': {'eur': 1., 'kwh': 4.}},
             'costs': {'car': 1.5, 'car/a': 1., 'car/b': .5}, 'energy': {'house': 3., 'heat': 1.}}
    result = savings.report(total)
    consumers = result['consumers']
    assert result['saving_eur'] == pytest.approx(4.) and result['percent'] == pytest.approx(50)
    assert (result['comparison_eur'], result['actual_eur']) == pytest.approx((8., 4.))
    assert consumers['car']['saving_eur'] == pytest.approx(1.5)
    assert consumers['car/a']['saving_eur'] == pytest.approx(1.) and consumers['car/b']['percent'] == pytest.approx(50)
    assert consumers['house']['saving_eur'] == pytest.approx(2.5 * .75)
    assert consumers['heat']['comparison_eur'] == pytest.approx(5. * .25)
    assert consumers['house']['percent'] == consumers['heat']['percent'] == pytest.approx(50)


def test_the_percentage_is_relative_and_negative_when_control_was_more_expensive():
    total = {**savings.empty(), 'actual_eur': 10.5, 'rest_eur': 10., 'full_eur': 10.}
    result = savings.report(total)
    assert result['saving_eur'] == pytest.approx(-.5) and result['percent'] == pytest.approx(-5)


def test_no_percentage_without_a_meaningful_comparison_cost():
    total = {**savings.empty(), 'actual_eur': -2., 'rest_eur': -1., 'full_eur': -1.}
    result = savings.report(total)
    assert result['saving_eur'] == pytest.approx(1.) and result['percent'] is None


@pytest.mark.parametrize('comparison, saving, percent', [
    (2., 1.5, 75.), (2., -2., -100.),
    # PV revenue leaves a comparison cost near zero: the share says nothing about the saving.
    (.02, -.73, None), (.5, .8, None)])
def test_no_percentage_when_the_comparison_cost_is_smaller_than_the_saving(comparison, saving, percent):
    total = {**savings.empty(), 'actual_eur': comparison - saving, 'rest_eur': comparison, 'full_eur': comparison}
    result = savings.report(total)
    assert result['saving_eur'] == pytest.approx(saving)
    assert result['percent'] == (None if percent is None else pytest.approx(percent))


def test_the_cost_with_control_is_the_ledgers_net_cost_without_the_base_fee():
    zone = ZoneInfo('Europe/Berlin')
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8, 'efficiency_source': 'manual',
                          'capacity_wh': 10000, 'charge_efficiency': .9, 'discharge_efficiency': 1.,
                          'base_price_eur_month': 15})
        # Battery energy, export and grid import in one ledger period.
        values = {'battery_soc': 50, 'battery_discharge': 1500, 'grid': -300, 'solar': 2400}
        for minute in range(0, 11):
            ledger.observe(sample(NOW + timedelta(minutes=minute), **values), (), {'battery': LIMITS})
        report = ledger.report({'period': 'day'}, NOW + timedelta(minutes=10))
        balance = report_values(report)['balance']
        result = report['savings']
        assert balance['base_eur'] > 0 and balance['export_eur'] > 0 and balance['self_cost_eur'] > 0
        assert result['actual_eur'] == pytest.approx(balance['net_eur'] - balance['base_eur'])
        car = report['savings']['consumers']['car']
        assert car['actual_eur'] == pytest.approx(report['consumers']['car']['total']['cost_eur'])


def test_hours_before_the_comparison_do_not_count_as_real_costs():
    zone = ZoneInfo('Europe/Berlin')
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8, 'efficiency_source': 'manual',
                          'capacity_wh': 10000, 'charge_efficiency': .9, 'discharge_efficiency': 1.})
        ledger.observe(sample(NOW), (), {'battery': LIMITS})
        ledger.observe(sample(NOW + timedelta(minutes=1)), (), {'battery': LIMITS})
        with closing(ledger.connect()) as db, db:
            db.execute('DELETE FROM savings')
        assert ledger.report({'period': 'day'}, NOW)['savings'] is None


def test_a_comparison_stored_by_another_version_starts_again():
    zone = ZoneInfo('Europe/Berlin')
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        with closing(ledger.connect()) as db, db:
            db.execute("INSERT INTO savings VALUES (0,'2026-11-01','{}')")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('savings',?)",
                       (json.dumps({'version': 3, 'content': {'full': 3.}}),))
        restarted = Accounting(directory, zone)
        assert restarted.savings.content['full'] is None
        with closing(restarted.connect()) as db:
            assert db.execute('SELECT COUNT(*) FROM savings').fetchone()[0] == 0
        assert restarted.savings.state()['version'] == savings.VERSION


def test_the_comparison_view_books_real_and_simulated_flows_side_by_side():
    model = savings.SavingsModel()
    # Noon: 5 kW PV, 1 kW load. Reality charges 2 kW and exports 2 kW; the virtual battery takes 3 kW.
    noon = model.interval({'solar': 5000, 'grid': -2000, 'house_total': 1000, 'battery_charge': 2000,
                           'battery_discharge': 0, 'battery_soc': 40}, 1, 30, 8, WINDOW, {})
    # Evening: 2 kW load; reality discharges 2 kW, the virtual battery is limited to 2 kW as well.
    evening = model.interval({'solar': 0, 'grid': 0, 'house_total': 2000, 'battery_charge': 0,
                              'battery_discharge': 2000, 'battery_soc': 22}, 1, 30, 8, WINDOW, {})
    total = savings.add(savings.add(savings.empty(), noon), evening)
    total['actual_eur'] = .2
    view = savings.report(total)['compare']
    assert view['pv_kwh'] == pytest.approx(5)
    assert (view['real']['export_kwh'], view['real']['charge_kwh'], view['real']['discharge_kwh']) == pytest.approx((2, 2, 2))
    assert (view['sim']['export_kwh'], view['sim']['charge_kwh'], view['sim']['discharge_kwh']) == pytest.approx((1, 3, 2))
    assert view['sim']['direct_kwh'] == pytest.approx(1) and view['sim']['import_kwh'] == 0
    assert view['real']['autarky_percent'] == view['sim']['autarky_percent'] == pytest.approx(100)
    assert view['real']['self_consumption_percent'] == pytest.approx(60)
    assert view['sim']['self_consumption_percent'] == pytest.approx(80)
    # The latest SoCs: real as measured, virtual from 1 + 2.7 - 2 kWh of 10 kWh.
    assert view['real']['soc'] == 22 and view['sim']['soc'] == pytest.approx(17)
    assert (view['real']['cost_eur'], view['sim']['cost_eur']) == pytest.approx((.2, total['full_eur']))
    # The virtual battery's energy is valued at the feed-in tariff of its PV charge.
    assert view['sim']['battery_eur'] == pytest.approx(.24 * 2 / 2.7)


def test_the_ledger_report_carries_the_comparison_per_bin():
    zone = ZoneInfo('Europe/Berlin')
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8, 'efficiency_source': 'manual',
                          'capacity_wh': 10000, 'charge_efficiency': .9, 'discharge_efficiency': 1.})
        ledger.observe(sample(NOW, battery_soc=50), (), {'battery': LIMITS})
        ledger.observe(sample(NOW + timedelta(minutes=1), battery_soc=51), (), {'battery': LIMITS})
        result = ledger.report({'period': 'day'}, NOW)['savings']
        assert result['compare']['real']['soc'] == 50 and result['compare']['sim']['soc'] == pytest.approx(10)
        assert result['compare']['real']['import_kwh'] == pytest.approx(1.8 / 60)
        assert result['bins'][0]['compare']['sim']['import_kwh'] == pytest.approx(1.8 / 60)


def test_each_bin_carries_the_running_saving_of_the_period():
    zone = ZoneInfo('Europe/Berlin')
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8, 'efficiency_source': 'manual',
                          'capacity_wh': 10000, 'charge_efficiency': .9, 'discharge_efficiency': 1.})
        for minute in (0, 30, 60, 90):
            ledger.observe(sample(NOW + timedelta(minutes=minute), battery_soc=50), (), {'battery': LIMITS})
        result = ledger.report({'period': 'day'}, NOW + timedelta(minutes=90))['savings']
        bins = result['bins']
        assert len(bins) >= 2
        assert bins[-1]['cumulative_saving_eur'] == pytest.approx(result['saving_eur'])
        assert bins[0]['cumulative_saving_eur'] == pytest.approx(bins[0]['saving_eur'])


def test_a_partly_covered_ledger_hour_counts_only_the_covered_share():
    consumers = {'house': {'kwh': .6, 'cost_eur': .24, 'seconds': 3600}, 'car': {'kwh': 0., 'cost_eur': 0., 'seconds': 3600}}
    # The comparison started late in the hour and saw 0.15 of the 0.6 kWh.
    assert savings.coverage({'seconds': 900, 'real_load_kwh': .15}, consumers) == pytest.approx(.25)
    assert savings.coverage({'seconds': 3600, 'real_load_kwh': .15}, consumers) == 1
    # Without consumption the covered time decides.
    idle = {'house': {'kwh': 0., 'cost_eur': 0., 'seconds': 3600}}
    assert savings.coverage({'seconds': 1800}, idle) == pytest.approx(.5)
    amount = savings.ledger_amounts(consumers, {'cost_eur': .04}, .25)
    assert amount['actual_eur'] == pytest.approx(.05) and amount['energy']['house'] == pytest.approx(.15)


def test_the_hour_the_comparison_starts_in_does_not_count_the_whole_ledger_hour():
    zone = ZoneInfo('Europe/Berlin')
    start = NOW.replace(minute=0, second=0, microsecond=0)
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8, 'efficiency_source': 'manual',
                          'capacity_wh': 10000, 'charge_efficiency': .9, 'discharge_efficiency': 1.})
        ledger.observe(sample(start, battery_soc=50), (), {'battery': LIMITS})
        ledger.observe(sample(start + timedelta(minutes=20), battery_soc=50), (), {'battery': LIMITS})
        # The comparison begins only now, as after an update.
        with closing(ledger.connect()) as db, db:
            db.execute('DELETE FROM savings')
        ledger.observe(sample(start + timedelta(minutes=30), battery_soc=50), (), {'battery': LIMITS})
        report = ledger.report({'period': 'day'}, start + timedelta(minutes=30))
        net = report_values(report)['balance']
        result = report['savings']
        # Constant load: 10 of the 30 booked minutes are compared.
        assert result['actual_eur'] == pytest.approx((net['net_eur'] - net['base_eur']) / 3)


def fixed_tariff(price):
    return {'base_price_history': [{'valid_from': '', 'amount_eur': 0, 'period': 'month',
                                    'grid_price_source': 'fixed', 'grid_price_ct': price}]}


@pytest.mark.parametrize('earlier_release', [False, True])
@pytest.mark.parametrize('price', [10, 30, 40])
def test_a_tariff_corrected_afterwards_changes_both_homes_alike(price, earlier_release):
    start = NOW.replace(minute=0, second=0, microsecond=0)
    house = {'solar': 0, 'grid': 2000, 'house_total': 2000, 'house': 1000, 'heat': 0, 'car': 1000}
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, ZoneInfo('Europe/Berlin'))
        # A home that only buys from the grid saves nothing, whatever the electricity costs.
        for minute in range(0, 61, 10):
            ledger.observe(sample(start + timedelta(minutes=minute), **house))
        if earlier_release:
            with closing(ledger.connect()) as db, db:
                for hour, day, payload in db.execute('SELECT hour,day,payload FROM savings').fetchall():
                    old = {key: value for key, value in json.loads(payload).items() if key not in savings.IMPORTS}
                    db.execute('UPDATE savings SET payload=? WHERE hour=? AND day=?', (json.dumps(old), hour, day))
        ledger.configure(fixed_tariff(price))
        result = ledger.report({'period': 'day'}, start + timedelta(hours=1))['savings']
    assert result['actual_eur'] == pytest.approx(2 * price / 100)
    assert result['comparison_eur'] == pytest.approx(2 * price / 100)
    assert result['saving_eur'] == pytest.approx(0)
    assert result['car_eur'] == pytest.approx(0) and result['other_eur'] == pytest.approx(0)


@pytest.mark.parametrize('unpriced_minutes, comparison', [(70, 0.2), (30, 0.1)])
def test_an_old_hour_of_unpriced_import_is_not_valued_with_another_price(unpriced_minutes, comparison):
    """Booked as free it is valued with the tariff; an hour with both has no known comparison."""
    start = NOW.replace(minute=0, second=0, microsecond=0)
    house = {'solar': 0, 'grid': 1000, 'house_total': 1000, 'house': 1000, 'heat': 0, 'car': 0}
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, ZoneInfo('Europe/Berlin'))
        for minute in range(0, 121, 10):
            price = {'price': None} if minute < unpriced_minutes else {}
            ledger.observe(sample(start + timedelta(minutes=minute), **house, **price))
        with closing(ledger.connect()) as db, db:
            for hour, day, payload in db.execute('SELECT hour,day,payload FROM savings').fetchall():
                old = {key: value for key, value in json.loads(payload).items() if key not in savings.IMPORTS}
                db.execute('UPDATE savings SET payload=? WHERE hour=? AND day=?', (json.dumps(old), hour, day))
        ledger.configure(fixed_tariff(10))
        result = ledger.report({'period': 'day'}, start + timedelta(hours=2))['savings']
    assert result['comparison_eur'] == pytest.approx(comparison)
    assert result['saving_eur'] == pytest.approx(0)


@pytest.mark.parametrize('booked_ct, usable, cost', [(30, True, 1.), (None, False, 3.)])
def test_an_old_hour_without_any_known_price_has_no_comparison(booked_ct, usable, cost):
    amount = {**savings.empty(), 'sim_import_kwh': 10., 'full_eur': 3.}
    for key in savings.IMPORTS:
        del amount[key]
    assert savings.reprice(amount, 10, booked_ct) is usable
    assert amount['full_eur'] == pytest.approx(cost)


def test_a_session_correction_lowers_the_booked_import_cost_with_the_energy():
    # The house imported 1 kWh at 10 ct and the vehicle 1 kWh at 50 ct later in the hour.
    amount = {**savings.empty(), 'full_import_kwh': 2., 'full_import_eur': .6, 'full_eur': .6, 'car_baseline_kwh': 1.}
    savings.correct(amount, {'vehicle': 'car', 'kwh': -1., 'eur': -.5, 'import_kwh': -1., 'import_eur': -.5})
    assert amount['full_import_eur'] == pytest.approx(.1)
    savings.reprice(amount, 30, None)
    assert amount['full_eur'] == pytest.approx(.3)


def test_a_fixed_tariff_applies_to_the_import_of_each_vehicle():
    model, total = savings.SavingsModel(), savings.empty()
    for price, name in ((10, 'a'), (50, 'b')):
        watts = {key: 1000. if key == name else 0. for key in 'ab'}
        savings.add(total, model.interval({'solar': 0, 'house_total': 1000}, 1, price, 0, None,
                                          {key: (value, {}) for key, value in watts.items()}, 'hour|day'))
    assert {key: value['eur'] for key, value in total['vehicles'].items()} == pytest.approx({'a': .1, 'b': .5})
    savings.reprice(total, 30, None)
    assert {key: value['eur'] for key, value in total['vehicles'].items()} == pytest.approx({'a': .3, 'b': .3})
    assert total['full_eur'] == pytest.approx(.6)


def test_session_hours_are_stored_as_before_and_read_from_earlier_releases():
    state = {'version': savings.VERSION, 'content': {}, 'value': {}, 'sessions': {'car': {
        **savings.SavingsModel.new_session(20), 'slots': {'a': [4., 1.2], 'b': [2., .6, 6.], 'c': [1., .3, 7., 1., .3]}}}}
    model = savings.SavingsModel(json.loads(json.dumps(state)))
    slots = model.sessions['car']['slots']
    assert slots['a'] == savings.Slot(4., 1.2) and slots['b'] == savings.Slot(2., .6, 6.)
    assert slots['c'].imports() == {'import_kwh': 1., 'import_eur': .3} and slots['b'].imports() == {}
    # Unchanged on disk, so earlier releases still read the hours by position.
    assert json.loads(json.dumps(model.state()))['sessions']['car']['slots'] == state['sessions']['car']['slots']


def test_an_old_hour_without_own_import_is_not_valued_at_the_price_of_another_hour():
    """A changing tariff: the price of a neighbouring hour does not tell the price of this one."""
    start = NOW.replace(minute=0, second=0, microsecond=0)
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, ZoneInfo('Europe/Berlin'))
        bought = {'solar': 0, 'grid': 1000, 'house_total': 1000, 'house': 1000, 'heat': 0, 'car': 0, 'price': 60}
        stored = {**bought, 'grid': 0, 'battery_discharge': 1000, 'battery_soc': 50, 'price': 10}
        for minute in range(0, 121, 10):
            ledger.observe(sample(start + timedelta(minutes=minute), **(bought if minute < 60 else stored)))
        with closing(ledger.connect()) as db, db:
            for hour, day, payload in db.execute('SELECT hour,day,payload FROM savings').fetchall():
                old = {key: value for key, value in json.loads(payload).items() if key not in savings.IMPORTS}
                db.execute('UPDATE savings SET payload=? WHERE hour=? AND day=?', (json.dumps(old), hour, day))
            hours = db.execute('SELECT count(*) FROM savings').fetchone()[0]
        ledger.configure(fixed_tariff(30))
        result = ledger.report({'period': 'day'}, start + timedelta(hours=2))['savings']
    assert hours == 2
    # The hour on battery power: its stored comparison only bought from the grid, at 10 ct.
    assert result['bins'][1]['comparison_eur'] == pytest.approx(.30)


def test_the_import_price_of_an_old_hour_is_known_only_without_other_costs():
    amount = {**savings.empty(), 'sim_import_kwh': 2., 'full_eur': .2}
    assert savings.import_price(amount) == pytest.approx(10)
    for name in ('pv_kwh', 'sim_battery_eur'):
        assert savings.import_price({**amount, name: .5}) is None
    assert savings.import_price({**savings.empty(), 'full_eur': .2}) is None


def test_a_session_correction_lowers_the_shown_and_the_repriced_import_alike():
    # The vehicle charged 6 kWh, 4 kWh of them from the grid; 3 kWh are removed.
    amount = {**savings.empty(), 'sim_load_kwh': 6., 'sim_import_kwh': 4., 'full_import_kwh': 4.,
              'full_import_eur': 1.2, 'full_eur': 1.2, 'car_baseline_kwh': 6.}
    savings.correct(amount, {'vehicle': 'car', 'kwh': -3., 'eur': -.6, 'import_kwh': -2., 'import_eur': -.6})
    assert amount['sim_import_kwh'] == pytest.approx(amount['full_import_kwh']) == pytest.approx(2.)
    # An hour of an earlier release counts all removed energy as grid import, as before.
    old = {key: value for key, value in amount.items() if key not in savings.IMPORTS}
    savings.correct(old, {'vehicle': 'car', 'kwh': -1., 'eur': -.3})
    assert old['sim_import_kwh'] == pytest.approx(1.)


def booked_hours(directory, hours, settings=None):
    """Ledger of whole hours; a price change needs its own reading, so every minute is booked."""
    ledger = Accounting(directory, ZoneInfo('Europe/Berlin'))
    ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8, 'efficiency_source': 'manual', 'capacity_wh': 10000,
                      'charge_efficiency': 1., 'discharge_efficiency': 1., **(settings or {})})
    money = 0.
    for values, _ in hours:
        money += max(0, values['grid']) / 1000 * values['price'] / 100 - max(0, -values['grid']) / 1000 * .08
    return ledger, book(ledger, hours), money


def book(ledger, hours, first=0):
    """Book whole hours from the ``first`` one on; returns the report of the day."""
    start = NOW.replace(minute=0, second=0, microsecond=0) + timedelta(hours=first)
    for hour, (values, context) in enumerate(hours):
        for minute in range(60):
            ledger.observe(sample(start + timedelta(hours=hour, minutes=minute), **values), (), context)
    end = start + timedelta(hours=len(hours))
    ledger.observe(sample(end, **hours[-1][0]), (), hours[-1][1])
    return report_values(ledger.report({'period': 'day'}, end))


def vehicle_later(price):
    """10 kWh PV exported at 8 ct while the vehicle waits, then charged from the grid."""
    vehicle = {'connected': True, 'soc': 50, 'target_soc': 75, 'goal_active': True, 'capacity_wh': 40000,
               'efficiency': 1., 'max_power_w': 10000}
    context = {'battery': None, 'vehicle': vehicle}
    idle = {'house': 0, 'heat': 0, 'price': price}
    return [({**idle, 'solar': 10000, 'grid': -10000, 'house_total': 0, 'car': 0}, context),
            ({**idle, 'solar': 0, 'grid': 10000, 'house_total': 10000, 'car': 10000}, context)]


@pytest.mark.parametrize('price, saving', [(12, -.4), (20, -1.2)])
def test_the_saving_is_the_difference_in_money(price, saving):
    with temporary_project_directory() as directory:
        _, report, money = booked_hours(directory, vehicle_later(price))
    result = report['savings']
    # The comparison vehicle charges the PV at once: no import, no export, no cost.
    assert result['comparison_eur'] == pytest.approx(0, abs=1e-6)
    assert result['actual_eur'] == pytest.approx(money, rel=1e-3)
    assert result['saving_eur'] == pytest.approx(saving, rel=1e-3)
    assert result['saving_eur'] == pytest.approx(result['car_eur'] + result['other_eur'])
    assert report['balance']['net_eur'] == pytest.approx(money, rel=1e-3)


def test_grid_energy_charged_and_fed_in_again_costs_its_charge():
    idle = {'solar': 0, 'house': 0, 'heat': 0, 'car': 0, 'house_total': 0}
    context = {'battery': {'min_soc': 10, 'max_soc': 100, 'charge_w': 5000, 'discharge_w': 5000}}
    with temporary_project_directory() as directory:
        ledger, report, money = booked_hours(directory, [
            ({**idle, 'grid': 5000, 'battery_charge': 5000, 'price': 10}, context),
            ({**idle, 'grid': -5000, 'battery_discharge': 5000, 'price': 30}, context)])
        assert money == pytest.approx(.1)
        assert report['savings']['actual_eur'] == pytest.approx(.1, rel=1e-3)
        assert report['savings']['saving_eur'] == pytest.approx(-.1, rel=1e-3)
        assert report['balance']['net_eur'] == pytest.approx(.1, rel=1e-3)
        # The fed-in energy is no consumption, and a tariff entered later reprices its charge.
        assert report['balance']['consumption_kwh'] == 0 and 'exported_stock' not in report['views']
        ledger.configure(fixed_tariff(20))
        later = report_values(ledger.report({'period': 'day'}, NOW + timedelta(hours=2)))
    assert later['balance']['net_eur'] == pytest.approx(5 * .20 - 5 * .08, rel=1e-3)


def test_a_battery_cycle_of_pv_costs_the_missing_export_and_its_losses():
    idle = {'heat': 0, 'car': 0, 'price': 30}
    context = {'battery': {'min_soc': 0, 'max_soc': 100, 'charge_w': 5000, 'discharge_w': 5000}}
    with temporary_project_directory() as directory:
        _, report, money = booked_hours(directory, [
            ({**idle, 'solar': 5000, 'grid': 0, 'battery_charge': 4000, 'house': 1000, 'house_total': 1000}, context),
            ({**idle, 'solar': 0, 'grid': 0, 'battery_discharge': 3600, 'house': 3600, 'house_total': 3600}, context)],
            {'charge_efficiency': .9})
    # Neither home buys or sells anything.
    assert money == 0
    assert report['balance']['net_eur'] == pytest.approx(0, abs=1e-3)
    assert report['savings']['comparison_eur'] == pytest.approx(0, abs=1e-3)


def test_hours_of_the_version_that_counted_the_export_twice_are_converted_once():
    with temporary_project_directory() as directory:
        ledger, report, _ = booked_hours(directory, vehicle_later(12))
        expected = report['savings']
        with closing(ledger.connect()) as db, db:
            for hour, day, payload in db.execute('SELECT hour,day,payload FROM savings').fetchall():
                # The former values: PV kept at home was charged besides the lost credit.
                old = json.loads(payload)
                kept = (old['sim_direct_kwh'] + old['sim_charge_kwh']) * .08
                old['full_eur'] += kept
                for value in old['vehicles'].values():
                    value['eur'] += (value['kwh'] - value['import_kwh']) * .08
                db.execute('UPDATE savings SET payload=? WHERE hour=? AND day=?', (json.dumps(old), hour, day))
            db.execute("INSERT OR REPLACE INTO meta VALUES ('savings',?)",
                       (json.dumps({**ledger.savings.state(), 'version': savings.PV_TWICE_VERSION}),))
        for _ in range(2):
            restarted = Accounting(directory, ZoneInfo('Europe/Berlin'))
            result = restarted.report({'period': 'day'}, NOW + timedelta(hours=2))['savings']
            assert result['saving_eur'] == pytest.approx(expected['saving_eur'])
            assert result['car_eur'] == pytest.approx(expected['car_eur'])
            assert result['estimated'] and restarted.savings.state()['version'] == savings.VERSION


def test_an_open_session_of_that_version_is_corrected_with_converted_costs():
    model = savings.SavingsModel({'sessions': {'car': {**savings.SavingsModel.new_session(20), 'marginal_eur': 1.,
                                                       'slots': {'1|d': [4., 1., 4., 1., .3], '2|d': [2., .6]}}}})
    # The second hour does not know its import; all of it counts as imported.
    model.convert_sessions({'1|d': (.08, 0.), '2|d': (.08, 1.)})
    session = model.sessions['car']
    assert session['slots']['1|d'].eur == pytest.approx(1. - 3 * .08) and session['slots']['2|d'].eur == .6
    assert session['marginal_eur'] == pytest.approx(1. - 3 * .08)


IDLE = {'solar': 0, 'grid': 0, 'house': 0, 'heat': 0, 'car': 0, 'house_total': 0, 'price': 30}
STORAGE = {'battery': {'min_soc': 0, 'max_soc': 100, 'charge_w': 5000, 'discharge_w': 5000}}
PV_CHARGE = {**IDLE, 'solar': 5000, 'battery_charge': 5000}
GRID_CHARGE = {**IDLE, 'grid': 5000, 'battery_charge': 5000, 'price': 20}
SOLD = {**IDLE, 'grid': -4000, 'battery_discharge': 4000}
SOLD_AND_USED = {**IDLE, 'grid': -2000, 'battery_discharge': 4000, 'house': 2000, 'house_total': 2000}


def as_booked_before(ledger, change=lambda amount: None, keep_imports=True):
    """Turn a ledger into one of the version that counted the lost export twice; returns nothing."""
    with closing(ledger.connect()) as db, db:
        db.execute("DELETE FROM energy WHERE consumer='exported_stock'")
        db.execute("DELETE FROM meta WHERE key='exported_stock'")
        for hour, day, payload in db.execute("SELECT hour,day,payload FROM energy WHERE consumer='storage'").fetchall():
            amount = json.loads(payload)
            unknown = amount['sources']['unknown']
            amount['cost_eur'] -= unknown['cost_eur']
            amount['cost_unknown_kwh'] += unknown['kwh']
            unknown.update(cost_eur=0., cost_unknown_kwh=unknown['kwh'], estimated_kwh=0.)
            db.execute("UPDATE energy SET payload=? WHERE hour=? AND day=? AND consumer='storage'", (json.dumps(amount), hour, day))
        for hour, day, payload in db.execute('SELECT hour,day,payload FROM savings').fetchall():
            amount = json.loads(payload)
            kept = (amount['sim_direct_kwh'] + amount['sim_charge_kwh']) * .08
            own = 0.
            for value in amount['vehicles'].values():
                share = (value['kwh'] - value['import_kwh']) * .08
                value['eur'] += share
                own += share
                if not keep_imports:
                    del value['import_kwh'], value['import_eur']
            amount['full_eur'] += kept
            amount['rest_eur'] += kept - own
            if not keep_imports:
                for name in savings.IMPORTS:
                    del amount[name]
            change(amount)
            db.execute('UPDATE savings SET payload=? WHERE hour=? AND day=?', (json.dumps(amount), hour, day))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('savings',?)",
                   (json.dumps({**ledger.savings.state(), 'version': savings.PV_TWICE_VERSION}),))


STEP = savings.step


def twice_valued_step(battery, pv_w, load_w, hours, window, price_ct, feed_in_ct):
    """The comparison home of that version: PV used or stored cost the tariff besides the lost credit."""
    result = STEP(battery, pv_w, load_w, hours, window, price_ct, feed_in_ct)
    result['cost_eur'] += (result['direct_kwh'] + result['charge_kwh']) * (feed_in_ct or 0.) / 100
    return result


def marked_as_that_version(ledger):
    with closing(ledger.connect()) as db, db:
        db.execute("INSERT OR REPLACE INTO meta VALUES ('savings',?)",
                   (json.dumps({**ledger.savings.state(), 'version': savings.PV_TWICE_VERSION}),))


def unplugged_early(house_total, vehicle_w, battery, solar=(9000, 9000, 9000, 9000)):
    """The comparison vehicle charges at once, the real one later and less: unplugged after three hours."""
    vehicle = {'soc': 40, 'target_soc': 80, 'goal_active': True, 'capacity_wh': 60000, 'efficiency': 1., 'max_power_w': vehicle_w}
    hours = []
    for hour, pv in enumerate(solar):
        car = 2000 if hour in (1, 2) else 0
        hours.append(({**IDLE, 'solar': pv, 'house': house_total, 'car': car, 'house_total': house_total + car,
                       'grid': house_total + car - pv}, {'battery': battery, 'vehicle': {**vehicle, 'connected': hour < 3}}))
    return hours


@pytest.mark.parametrize('settings', [{'charge_efficiency': .8}, {'pv_price_ct': -3}])
@pytest.mark.parametrize('hours', [
    # PV covers the vehicle: the excess would have been fed in.
    unplugged_early(500, 8000, None),
    # Part of the excess came from the grid.
    unplugged_early(500, 11000, None),
    # The excess would have been stored instead of fed in.
    unplugged_early(500, 6000, {**STORAGE['battery'], 'charge_w': 9000}),
    # At night the excess came from the battery, which the first hour charged.
    unplugged_early(500, 3000, STORAGE['battery'], (9000, 0, 0, 0))])
def test_a_session_settled_before_the_update_is_not_corrected_twice(hours, settings):
    """The older version already took the PV of the excess charging out of its hours."""
    with temporary_project_directory() as directory:
        _, expected, _ = booked_hours(directory, hours, settings)
    with temporary_project_directory() as directory:
        with patch.object(savings, 'step', twice_valued_step):
            ledger, former, _ = booked_hours(directory, hours, settings)
        marked_as_that_version(ledger)
        _, result = reloaded(directory, len(hours))
    assert former['savings']['comparison_eur'] != pytest.approx(expected['savings']['comparison_eur'], abs=.01)
    for key in ('comparison_eur', 'saving_eur'):
        assert result['savings'][key] == pytest.approx(expected['savings'][key], abs=.005), key
    if hours[0][1]['battery'] is None:
        assert result['savings']['car_eur'] == pytest.approx(expected['savings']['car_eur'], abs=.005)
    # The split between the vehicle and the rest stays an approximation where a battery took part.
    assert result['savings']['estimated']


def test_a_session_open_during_the_update_is_settled_with_converted_costs():
    hours = unplugged_early(500, 8000, None)
    with temporary_project_directory() as directory:
        _, expected, _ = booked_hours(directory, hours)
    with temporary_project_directory() as directory:
        with patch.object(savings, 'step', twice_valued_step):
            ledger, _, _ = booked_hours(directory, hours[:2])
        marked_as_that_version(ledger)
        result = book(Accounting(directory, ZoneInfo('Europe/Berlin')), hours[2:], first=2)
    for key in ('comparison_eur', 'saving_eur', 'car_eur'):
        assert result['savings'][key] == pytest.approx(expected['savings'][key], abs=.005), key


def test_hours_booked_after_a_return_to_the_older_version_are_completed_too():
    with temporary_project_directory() as directory:
        ledger, expected, _ = booked_hours(directory, [(GRID_CHARGE, STORAGE), (SOLD, STORAGE)])
        as_booked_before(ledger)
        with closing(ledger.connect()) as db, db:
            # The older version does not know this mark of the first update and leaves it.
            db.execute("INSERT INTO meta VALUES ('exported_stock','complete')")
        _, result = reloaded(directory, 2)
    assert result['balance']['net_eur'] == pytest.approx(expected['balance']['net_eur'], abs=.004)


def files(directory):
    return sorted(path.name for path in directory.iterdir())


def stored(path, statement):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(statement).fetchall()


def test_the_ledger_is_copied_before_its_hours_are_converted():
    everything = 'SELECT * FROM savings UNION ALL SELECT hour,consumer,payload FROM energy ORDER BY 1,2,3'
    with temporary_project_directory() as directory:
        ledger, _, _ = booked_hours(directory, vehicle_later(12))
        as_booked_before(ledger)
        before = stored(ledger.path, everything)
        assert files(directory) == ['accounting.sqlite3']
        reloaded(directory, 2)
        copy = directory / COPY_FILE
        assert files(directory) == [COPY_FILE, 'accounting.sqlite3']
        assert stored(copy, everything) == before != stored(ledger.path, everything)
        # After a return to the older version its next update keeps the first copy: that version deleted the comparison.
        with closing(ledger.connect()) as db, db:
            db.execute('DELETE FROM savings')
        marked_as_that_version(ledger)
        reloaded(directory, 2)
        assert stored(copy, everything) == before


def test_a_new_or_current_ledger_is_not_copied():
    with temporary_project_directory() as directory:
        booked_hours(directory, vehicle_later(12))
        reloaded(directory, 2)
        assert files(directory) == ['accounting.sqlite3']


def test_an_interrupted_conversion_leaves_the_ledger_as_it_was():
    with temporary_project_directory() as directory:
        ledger, expected, _ = booked_hours(directory, [(PV_CHARGE, STORAGE), (SOLD, STORAGE)])
        as_booked_before(ledger)
        before = stored(ledger.path, 'SELECT payload FROM savings'), stored(ledger.path, 'SELECT payload FROM energy')
        with patch.object(savings, 'convert_hour', side_effect=sqlite3.OperationalError('disk full')), \
                pytest.raises(sqlite3.OperationalError):
            Accounting(directory, ZoneInfo('Europe/Berlin'))
        assert (stored(ledger.path, 'SELECT payload FROM savings'), stored(ledger.path, 'SELECT payload FROM energy')) == before
        _, result = reloaded(directory, 2)
    assert result['savings']['saving_eur'] == pytest.approx(expected['savings']['saving_eur'], abs=.004)


def test_a_ledger_opened_twice_at_once_is_converted_once():
    others = []
    with temporary_project_directory() as directory:
        # The vehicle is still plugged in: its open session is converted as well.
        ledger, expected, _ = booked_hours(directory, unplugged_early(500, 8000, None)[:2])
        as_booked_before(ledger)
        upgrade = Accounting.upgrade_hours

        def after_another(self):
            # The other one read the same state and finishes its conversion first.
            with patch.object(Accounting, 'upgrade_hours', upgrade):
                others.append(Accounting(directory, ZoneInfo('Europe/Berlin')))
            upgrade(self)
        with patch.object(Accounting, 'upgrade_hours', after_another):
            second, result = reloaded(directory, 2)
    assert second.savings.state() == others[0].savings.state()
    assert result['savings']['comparison_eur'] == pytest.approx(expected['savings']['comparison_eur'])


def test_nobody_else_writes_while_the_hours_are_read_for_the_conversion():
    with temporary_project_directory() as directory:
        ledger, _, _ = booked_hours(directory, vehicle_later(12))
        as_booked_before(ledger)

        def write(_):
            with closing(sqlite3.connect(ledger.path, timeout=0)) as other, \
                    pytest.raises(sqlite3.OperationalError, match='locked'):
                other.execute('BEGIN IMMEDIATE')
        with patch.object(Accounting, 'keep_copy', autospec=True, side_effect=write) as copied:
            reloaded(directory, 2)
        assert copied.called


def test_a_settled_hour_with_battery_energy_is_marked_and_never_charged_for_it():
    # 2 of 5 kWh were taken out again. They came from the battery at 2 ct, below the tariff of 8 ct.
    amount = {**savings.empty(), 'seconds': 3600., 'sim_load_kwh': 3., 'sim_direct_kwh': 2., 'sim_discharge_kwh': 3.,
              'sim_charge_kwh': 1., 'sim_battery_eur': .06, 'vehicles': {'car': {'kwh': 0., 'eur': 0., 'import_kwh': 0.}}}
    amount['full_eur'] = amount['rest_eur'] = 2 * .08 + .06 - 2 * .02
    savings.convert_hour(amount, .08)
    assert amount['full_eur'] == pytest.approx(.06 - .04 - 1 * .08)
    assert amount['estimated_seconds'] == 3600.


@pytest.mark.parametrize('table, payload', [
    ('energy', '{"kwh": 1.0, "cost_eur"'), ('energy', '{}'), ('energy', 'null'),
    ('energy', '{"kwh": 1, "cost_eur": 1, "cost_unknown_kwh": 0, "seconds": 9, "sources": {"pv": null}}'),
    ('savings', '{"seconds": 1'), ('savings', '[]'), ('savings', '{"vehicles": [1]}'),
    ('savings', '{"vehicles": {"car": {"kwh": null}}}'), ('savings', '{"sim_direct_kwh": null}')])
def test_a_damaged_hour_does_not_keep_the_ledger_from_opening(table, payload, caplog):
    with temporary_project_directory() as directory:
        ledger, expected, _ = booked_hours(directory, [(PV_CHARGE, STORAGE), (SOLD, STORAGE), (GRID_CHARGE, STORAGE)])
        as_booked_before(ledger)
        with closing(ledger.connect()) as db, db:
            db.execute(f"INSERT INTO {table} VALUES (1, '1970-01-01', {'?, ?' if table == 'energy' else '?'})",
                       ('house', payload) if table == 'energy' else (payload,))
        _, result = reloaded(directory, 3)
        assert stored(ledger.path, f'SELECT payload FROM {table} WHERE hour=1') == [(payload,)], 'left as it is'
    assert result['balance']['net_eur'] == pytest.approx(expected['balance']['net_eur'], abs=.004)
    assert result['savings']['saving_eur'] == pytest.approx(expected['savings']['saving_eur'], abs=.004)
    assert f'energy={int(table == "energy")} savings={int(table == "savings")}' in caplog.text


def reloaded(directory, hours):
    ledger = Accounting(directory, ZoneInfo('Europe/Berlin'))
    return ledger, report_values(ledger.report({'period': 'day'}, NOW.replace(minute=0) + timedelta(hours=hours)))


@pytest.mark.parametrize('hours', [
    [PV_CHARGE, SOLD],
    [GRID_CHARGE, SOLD],
    # Mixed content: PV at 8 ct and grid at 20 ct, sold alone and together with the use of the house.
    [PV_CHARGE, GRID_CHARGE, SOLD, SOLD],
    [GRID_CHARGE, PV_CHARGE, SOLD_AND_USED, SOLD],
    [PV_CHARGE, SOLD, GRID_CHARGE, SOLD_AND_USED, SOLD]])
@pytest.mark.parametrize('efficiency', [1., .9])
def test_hours_before_the_update_get_the_cost_of_the_battery_energy_they_sold(hours, efficiency):
    settings = {'charge_efficiency': efficiency, 'discharge_efficiency': efficiency}
    with temporary_project_directory() as directory:
        ledger, expected, _ = booked_hours(directory, [(values, STORAGE) for values in hours], settings)
        as_booked_before(ledger)
        for _ in range(2):
            ledger, result = reloaded(directory, len(hours))
            assert result['balance']['net_eur'] == pytest.approx(expected['balance']['net_eur'], abs=.004)
            assert result['savings']['saving_eur'] == pytest.approx(expected['savings']['saving_eur'], abs=.004)
            assert result['savings']['estimated'] and result['balance']['estimated']
        # A fixed tariff entered later reprices the grid energy that was sold, like the energy that was used.
        ledger.configure(fixed_tariff(40))
        _, later = reloaded(directory, len(hours))
    charged = sum(values is GRID_CHARGE for values in hours)
    if charged and hours.count(SOLD) == 1 and len(hours) == 2:
        sold = min(4, 5 * efficiency ** 2)
        assert later['balance']['net_eur'] == pytest.approx(sold / efficiency ** 2 * .40 - 4 * .08, abs=.01)


def test_the_hour_of_the_update_is_completed_only_by_what_is_missing():
    with temporary_project_directory() as directory:
        ledger, expected, _ = booked_hours(directory, [(PV_CHARGE, STORAGE), (SOLD, STORAGE)])
        with closing(ledger.connect()) as db, db:
            hour, payload = db.execute("SELECT hour,payload FROM energy WHERE consumer='exported_stock'").fetchone()
            amount = json.loads(payload)
            for values in (amount, amount['sources']['battery']):
                values.update({key: value / 4 for key, value in values.items() if isinstance(value, float)})
            db.execute("UPDATE energy SET payload=? WHERE hour=? AND consumer='exported_stock'", (json.dumps(amount), hour))
            db.execute("DELETE FROM meta WHERE key='exported_stock'")
        _, result = reloaded(directory, 2)
    assert result['balance']['net_eur'] == pytest.approx(expected['balance']['net_eur'], abs=.004)


@pytest.mark.parametrize('before_update', [False, True])
def test_charging_with_an_open_balance_is_credited_with_what_its_withdrawal_costs(before_update):
    hours = [({**IDLE, 'solar': 5000, 'battery_charge': 4000, 'house': 1000, 'house_total': 0}, STORAGE),
             ({**IDLE, 'battery_discharge': 4000, 'house': 4000, 'house_total': 4000}, STORAGE)]
    with temporary_project_directory() as directory:
        ledger, result, money = booked_hours(directory, hours)
        if before_update:
            as_booked_before(ledger)
            _, result = reloaded(directory, 2)
    # Nothing was bought or sold: the battery only moved energy.
    assert money == 0 and result['balance']['net_eur'] == pytest.approx(0, abs=.004)
    assert result['savings']['actual_eur'] == pytest.approx(0, abs=.004) and result['savings']['estimated']


# The meter of the house lags: the balance does not add up while the battery charges.
OPEN = {**IDLE, 'battery_charge': 4000, 'house': 1000, 'house_total': 0, 'price': 20}
USED = {**IDLE, 'battery_discharge': 4000, 'house': 4000, 'house_total': 4000, 'price': 20}


def booked_by_the_former_version():
    """That version valued charging of unknown origin like the rest of the battery, also from the grid."""
    return patch('custom_components.eos_energiezentrale.energy.accounting.ledger.open_shares', return_value=(0., 0.))


@pytest.mark.parametrize('before_update', [False, True])
@pytest.mark.parametrize('hours, cost', [
    ([{**OPEN, 'grid': 5000}, USED], .8),
    # The first hour adds up. The house used 1 kWh in both hours; the report reads its open one from the hours around it.
    ([{**OPEN, 'grid': 5000, 'battery_charge': 3000, 'house_total': 2000}, {**OPEN, 'grid': 5000}, USED], .2 + .2 + .8),
    # Half of the supply was PV, half was bought.
    ([{**OPEN, 'solar': 2500, 'grid': 2500}, USED], .4),
    ([{**OPEN, 'solar': 5000}, USED], 0.),
    # Bought energy that is sold still costs its price, which older records only show in the last hour.
    ([{**OPEN, 'grid': 5000}, {**SOLD, 'price': 20}, {**IDLE, 'grid': 1000, 'house': 1000, 'house_total': 1000, 'price': 20}],
     .8 - 4 * .08 + .2)])
def test_grid_energy_charged_with_an_open_balance_keeps_its_cost(hours, cost, before_update):
    with temporary_project_directory() as directory:
        booked = [(values, STORAGE) for values in hours]
        if before_update:
            with booked_by_the_former_version():
                ledger, _, _ = booked_hours(directory, booked)
            as_booked_before(ledger)
            for _ in range(2):
                _, result = reloaded(directory, len(hours))
        else:
            _, result, _ = booked_hours(directory, booked)
    assert result['balance']['net_eur'] == pytest.approx(cost, abs=.01)
    assert result['savings']['actual_eur'] == pytest.approx(cost, abs=.01)
    assert result['savings']['estimated'] and result['balance']['estimated']


@pytest.mark.parametrize('missing', ['solar', 'grid', 'battery_discharge'])
def test_charging_without_a_reading_of_its_source_is_not_credited(missing):
    readings = {'solar': 5000, 'grid': 0, 'battery_discharge': 0, missing: None}
    assert open_shares(*readings.values()) == (0., 0.)


def ledger_hours(*hours):
    """Ledger rows of hours given as grid charge, use at home (each kWh and EUR) and sold battery energy [kWh]."""
    rows = []
    for hour, values in enumerate(hours):
        for consumer, source, (kwh, eur) in (('house', 'battery', values.get('used', (0., 0.))),
                                             ('storage', 'grid', values.get('charged', (0., 0.))),
                                             ('export', 'battery', (values.get('sold', 0.), 0.))):
            amount = {**empty(), 'kwh': kwh, 'cost_eur': eur, 'seconds': 3600.}
            amount['sources'][source].update(kwh=kwh, cost_eur=eur)
            if kwh:
                rows.append((hour, 'd', consumer, amount))
    return rows


@pytest.mark.parametrize('hours, cost', [
    # The home took battery energy at 25 ct in the same hour: what was sold cost the same.
    (({'charged': (5., .5)}, {'used': (2., .5), 'sold': 2.}), .5),
    # The hour before shows what the content really cost.
    (({'charged': (5., .5)}, {'used': (1., .25)}, {'sold': 2.}), .5),
    # 4 of 5 kWh at 10 ct are used up before 5 kWh at 40 ct follow: 6 kWh for 2.10 EUR are left.
    (({'charged': (5., .5)}, {'used': (4., .4)}, {'charged': (5., 2.)}, {'sold': 3.}), 1.05),
    # The same when they were sold; that costs 0.40 EUR.
    (({'charged': (5., .5)}, {'sold': 4.}, {'charged': (5., 2.)}, {'sold': 3.}), .4 + 1.05),
    # More than the battery holds was charged at 10 ct (losses unknown): half of its 10 kWh cost 40 ct.
    (({'charged': (10., 1.)}, {'charged': (10., 1.)}, {'charged': (10., 4.)}, {'sold': 4.}), 1.)])
def test_sold_battery_energy_costs_what_the_battery_content_cost(hours, cost):
    effective = {'charge_efficiency': 1., 'discharge_efficiency': 1., 'capacity_wh': 10000}
    found = stock_history.completed(ledger_hours(*hours), effective, {}, lambda day: None)
    assert sum(amount['cost_eur'] for _, _, consumer, amount in found if consumer == 'exported_stock') == pytest.approx(cost)


def test_an_hour_without_recorded_flows_uses_the_known_origin_of_its_charge():
    def amount(**sources):
        return {'sources': {name: {'kwh': sources.get(name, 0.)} for name in ('pv', 'battery', 'grid', 'unknown')}}
    assert stock_history.open_shares({'storage': amount(pv=1., grid=3., unknown=2.)}, None) == pytest.approx((.25, .75))
    # Nothing tells the origin: no credit.
    assert stock_history.open_shares({'storage': amount(unknown=2.)}, None) == (0., 0.)
    # Of 4 kWh PV the house used 3; 1 kWh import and 1 kWh PV are left for 4 kWh.
    amounts = {'house': amount(pv=3.), 'storage': amount(unknown=4.)}
    assert stock_history.open_shares(amounts, {'pv_kwh': 4., 'real_import_kwh': 1.}) == pytest.approx((.25, .25))


def test_a_tariff_missing_in_the_ledger_is_read_from_the_costs_of_the_hour_or_of_the_closest_one():
    # The balance never adds up: the ledger books everything as unknown, without a PV value.
    open_balance = {**IDLE, 'solar': 5000, 'house': 4000, 'house_total': 4000}
    with temporary_project_directory() as directory:
        ledger, expected, _ = booked_hours(directory, [(open_balance, {'battery': None})] * 3)
        as_booked_before(ledger)
        _, result = reloaded(directory, 3)
        assert expected['savings']['comparison_eur'] == pytest.approx(-.24, rel=1e-3)
        assert result['savings']['comparison_eur'] == pytest.approx(expected['savings']['comparison_eur'])
        assert not result['savings']['estimated']
    with temporary_project_directory() as directory:
        ledger, _, _ = booked_hours(directory, [(open_balance, {'battery': None})] * 3)
        first = []

        def without_costs(amount):
            # An hour that no longer shows its tariff takes the one of its neighbour, visibly estimated.
            if not first:
                first.append(True)
                del amount['full_import_eur']
        as_booked_before(ledger, without_costs)
        _, result = reloaded(directory, 3)
        assert result['savings']['comparison_eur'] == pytest.approx(-.24, rel=1e-3) and result['savings']['estimated']


def test_the_split_of_hours_without_vehicle_imports_is_approximated_and_marked():
    with temporary_project_directory() as directory:
        ledger, expected, _ = booked_hours(directory, vehicle_later(12))
        as_booked_before(ledger, keep_imports=False)
        _, result = reloaded(directory, 2)
    for key in ('saving_eur', 'car_eur', 'other_eur'):
        assert result['savings'][key] == pytest.approx(expected['savings'][key], abs=1e-6)
    assert result['savings']['estimated']


def test_an_hour_without_vehicle_imports_counts_the_import_of_the_home_as_theirs_first():
    amount = {'sim_direct_kwh': 6., 'sim_charge_kwh': 0., 'sim_import_kwh': 4., 'full_eur': 2., 'rest_eur': 1., 'seconds': 3600.,
              'vehicles': {'car': {'kwh': 8., 'eur': 1.}}}
    assert savings.convert_hour(amount, .08) == (.08, .5)
    assert amount['vehicles']['car']['eur'] == pytest.approx(1 - 4 * .08)
    assert amount['full_eur'] == pytest.approx(2 - 6 * .08) and amount['estimated_seconds'] == 3600.
    assert amount['full_eur'] - amount['rest_eur'] == pytest.approx(amount['vehicles']['car']['eur'])
