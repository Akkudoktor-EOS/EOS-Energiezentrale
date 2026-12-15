"""The heat pump twin in the savings comparison: normal operation against SG-Ready."""
from datetime import timedelta
import logging
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.bridge.accounting import heat_context
from custom_components.eos_energiezentrale.energy.accounting import savings
from custom_components.eos_energiezentrale.energy.accounting.ledger import Accounting
from custom_components.eos_energiezentrale.energy.eos.heat_setup import twin_config
from custom_components.eos_energiezentrale.energy.heating import twin as twin_module
from custom_components.eos_energiezentrale.energy.heating.sg_ready import BLOCK, NORMAL, RAISE

from energy.heating.test_twin import CONFIG
from helpers.accounting import sample
from helpers.common import NOW, temporary_project_directory

OPTIONS = {'sg_twin_dhw_volume_l': 0}


def heat(mode='shadow', state=NORMAL, **changes):
    return {'config': CONFIG, 'options': OPTIONS, 'sg_mode': mode, 'sg_state': state, 'outdoor_c': 0.,
            'dhw_active': False, 'dhw_c': None, **changes}


def row(solar=0., load=3000., heat_w=1000.):
    return {'solar': solar, 'grid': load - solar, 'house_total': load, 'consumers': {'house': load - heat_w, 'heat': heat_w}}


def test_in_shadow_operation_the_comparison_home_keeps_the_measured_heat_pump():
    plain = savings.SavingsModel().interval(row(), 1, 30, 8, None, {})
    model = savings.SavingsModel()
    amount = model.interval(row(), 1, 30, 8, None, {}, heat=heat())
    assert (amount['rest_eur'], amount['full_eur']) == pytest.approx((plain['rest_eur'], plain['full_eur']))
    # The home without the heat pump and both twins are booked beside it.
    assert amount['base_eur'] == pytest.approx(2. * .3)
    assert amount['twin_seconds'] == amount['base_seconds'] == 3600 and amount['heat_compared_seconds'] == 0
    assert amount['twin_normal_eur'] - amount['base_eur'] == pytest.approx(amount['twin_normal_kwh'] * .3)
    assert amount['twin_measured_kwh'] == pytest.approx(1.)
    assert amount['twin_uncalibrated_seconds'] == 3600


def test_in_control_operation_the_comparison_home_runs_the_normal_twin():
    model = savings.SavingsModel()
    amount = model.interval(row(), 1, 30, 8, None, {}, heat=heat('control', RAISE))
    assert amount['rest_eur'] == pytest.approx(amount['twin_normal_eur'])
    assert amount['heat_compared_seconds'] == 3600
    assert (amount['heat_real_kwh'], amount['heat_sim_kwh']) == pytest.approx((1., amount['twin_normal_kwh']))
    total = savings.add(savings.empty(), amount)
    savings.add(total, savings.ledger_amounts({'house': {'cost_eur': .6, 'kwh': 2.}, 'heat': {'cost_eur': .2, 'kwh': 1.}}))
    report = savings.report(total)
    heat_cost = amount['rest_eur'] - amount['base_eur']
    assert report['compare']['heat'] == pytest.approx({'real_kwh': 1., 'sim_kwh': amount['twin_normal_kwh'],
                                                       'real_cost_eur': .2, 'sim_cost_eur': heat_cost})
    assert report['consumers']['heat']['saving_eur'] == pytest.approx(heat_cost - .2)
    assert report['consumers']['house']['comparison_eur'] == pytest.approx(amount['base_eur'])
    assert (report['consumers']['heat']['saving_eur'] + report['consumers']['house']['saving_eur']
            == pytest.approx(report['other_eur']))


def test_raising_in_pv_surplus_saves_grid_energy_later():
    model = savings.SavingsModel()
    total = savings.empty()
    # Two hours of PV surplus with SG-Ready state 4, then a day without PV in normal operation: the
    # building gives the stored heat back over many hours.
    for _ in range(2):
        savings.add(total, model.interval(row(solar=8000.), 1, 30, 8, None, {}, heat=heat(state=RAISE)))
    for _ in range(22):
        savings.add(total, model.interval(row(), 1, 30, 8, None, {}, heat=heat()))
    result = savings.twin_report(total, False)
    # The optimized twin needs more energy, but stores PV that would earn only the feed-in tariff.
    assert result['optimized_kwh'] > result['normal_kwh']
    assert result['saving_eur'] > 0 and result['optimized_eur'] < result['comparison_eur']
    assert result['coverage'] == 1 and result['uncalibrated'] and result['compared_seconds'] == 0
    assert savings.report(total)['heat_twin'] == result


def test_without_sg_ready_or_heat_pump_no_twin_is_booked():
    model = savings.SavingsModel()
    assert 'twin_seconds' not in {key for key, value in model.interval(row(), 1, 30, 8, None, {}).items() if value}
    amount = model.interval({'solar': 0, 'grid': 2000, 'house_total': 2000}, 1, 30, 8, None, {}, heat=heat())
    assert amount['base_seconds'] == amount['twin_seconds'] == 0
    assert 'heat_twin' not in savings.report(savings.add(savings.empty(), amount))


def test_a_twin_error_leaves_the_heat_pump_as_measured_and_is_logged_once(monkeypatch, caplog):
    model = savings.SavingsModel()

    def broken(*_):
        raise ZeroDivisionError

    monkeypatch.setattr(model.twin, 'step', broken)
    with caplog.at_level(logging.WARNING):
        first = model.interval(row(), 1, 30, 8, None, {}, heat=heat('control'))
        model.interval(row(), 1, 30, 8, None, {}, heat=heat('control'))
    plain = savings.SavingsModel().interval(row(), 1, 30, 8, None, {})
    assert first['rest_eur'] == pytest.approx(plain['rest_eur']) and first['twin_seconds'] == 0
    assert [record.getMessage() for record in caplog.records] == [
        'Heat pump twin: status=model_error error=ZeroDivisionError']
    assert model.twin.view()['reason'] == 'model_error'


def test_the_ledger_books_the_twin_and_keeps_it_across_restarts():
    zone = ZoneInfo('Europe/Berlin')
    context = {'battery': None, 'heat': {k: v for k, v in heat().items() if k != 'config'}}
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8})
        ledger.eos_heat = CONFIG
        ledger.observe(sample(heat=900, car=0, house_total=2700), (), context)
        ledger.observe(sample(NOW + timedelta(minutes=1), heat=900, car=0, house_total=2700), (), context)
        result = ledger.report({'period': 'day'}, NOW)['savings']
        assert result['heat_twin']['normal_kwh'] > 0 and result['heat_twin']['measured_kwh'] == pytest.approx(.015)
        state = ledger.savings.state()
        assert state['twin']['reason'] == 'ready'
        assert Accounting(directory, zone).savings.state() == state


class Eos:
    def __init__(self, value=None, error=None):
        self.value, self.error, self.calls = value, error, 0

    def heat_twin_config(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.value


def test_the_ledger_reads_the_eos_heat_pump_only_while_sg_ready_runs():
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, ZoneInfo('Europe/Berlin'))
        eos = Eos(CONFIG)
        ledger.refresh_heat(eos, NOW)
        assert eos.calls == 0
        ledger.savings_context = {'heat': {'sg_mode': 'shadow'}}
        ledger.refresh_heat(eos, NOW)
        ledger.refresh_heat(eos, NOW + timedelta(minutes=30))
        assert eos.calls == 1 and ledger.eos_heat == CONFIG
        # A failed read is retried after five minutes, not after an hour.
        failing = Eos(error=OSError('down'))
        ledger.refresh_heat(failing, NOW + timedelta(hours=1))
        assert ledger.eos_heat == {'reason': 'config_unavailable'}
        ledger.refresh_heat(failing, NOW + timedelta(hours=1, minutes=6))
        assert failing.calls == 2


def eos_setup(**source_changes):
    profile = {'cop_points': CONFIG['cop_points']}
    source = {'enabled': True, 'max_electric_power_w': 4800,
              'heat_pump': {'custom_profile': profile, 'heating_curve': CONFIG['curve'],
                            'electrical': {'standby_power_w': 20, 'extras_are_outside_cop': True}}, **source_changes}
    zone = {'enabled': True, 'model_parameters': CONFIG['room_model'],
            'comfort': {'min_temperature_c': 20, 'target_temperature_c': 21, 'max_temperature_c': 23}}
    return {'devices': {'heat_sources': {'heatpump1': source}}, 'thermal': {'zones': {'zone1': zone}}}


def test_the_eos_setup_provides_the_twins_values():
    assert twin_module.checked_config(twin_config(eos_setup())) == twin_module.checked_config(CONFIG)
    assert twin_config(eos_setup(enabled=False)) == {'reason': 'heat_pump_disabled'}
    assert twin_config(eos_setup(heat_pump={'preset': 'generic'})) == {'reason': 'profile_unsupported'}
    assert twin_config(None) == {'reason': 'config_unavailable'}


def test_the_twin_follows_the_recommendation_in_shadow_and_the_contacts_in_control():
    live = {'outdoor_temperature': 3., 'dhw_temperature': 48., 'heat_dhw': False}
    options = {'sg_twin_raise_k': 2., 'sg_dhw_min_c': 40., 'heat_entity': 'sensor.private'}
    shadow = heat_context(options, live, {'mode': 'shadow', 'state': RAISE})
    assert shadow == {'sg_mode': 'shadow', 'sg_state': RAISE, 'outdoor_c': 3., 'room_c': None, 'dhw_c': 48., 'dhw_active': False,
                      'external_block': False, 'options': {'sg_twin_raise_k': 2., 'sg_dhw_min_c': 40.}}
    assert heat_context(options, {**live, 'heat_block_request': True}, {'mode': 'shadow', 'state': BLOCK})['external_block']
    # In control operation a recommended block keeps the contacts at state 2: the twin follows them.
    assert heat_context(options, live, {'mode': 'control', 'state': BLOCK, 'relay_state': NORMAL})['sg_state'] == NORMAL
    assert heat_context(options, live, {'mode': 'control', 'state': RAISE, 'relay_state': 3})['sg_state'] == RAISE
    # With EEBus flexibility the optimized twin follows the run the heat pump confirmed.
    assert heat_context(options, live, {'mode': 'control', 'state': RAISE, 'flex_state': NORMAL})['sg_state'] == NORMAL
    assert heat_context(options, live, {'mode': 'control', 'state': NORMAL, 'flex_state': RAISE})['sg_state'] == RAISE
    assert heat_context(options, live, {'mode': 'control', 'state': RAISE, 'flex_state': None})['sg_state'] == RAISE
    assert heat_context(options, live, None) is None


def test_each_hour_keeps_the_temperatures_at_its_end_and_the_ledger_runs_the_twins_saving():
    model = savings.SavingsModel()
    first = model.interval(row(), .5, 30, 8, None, {}, heat=heat(room_c=21.4, dhw_c=50.))
    second = model.interval(row(), .5, 30, 8, None, {}, heat=heat(room_c=21.6, dhw_c=None))
    total = savings.add(savings.add(savings.empty(), first), second)
    temperatures = savings.twin_report(total, False)['temperatures']
    # The latest known values: the measured cylinder of the first interval stays.
    assert temperatures['room_measured'] == 21.6 and temperatures['dhw_measured'] == 50.
    assert temperatures['room_normal'] == pytest.approx(21., abs=.01) and 'dhw_normal' not in temperatures
    zone = ZoneInfo('Europe/Berlin')
    context = {'battery': None, 'heat': {k: v for k, v in heat(state=RAISE).items() if k != 'config'}}
    with temporary_project_directory() as directory:
        ledger = Accounting(directory, zone)
        ledger.configure({'pv_price_source': 'manual', 'pv_price_ct': 8})
        ledger.eos_heat = CONFIG
        for minutes in (0, 30, 60, 90):
            ledger.observe(sample(NOW + timedelta(minutes=minutes), heat=900, car=0, house_total=2700, solar=0, grid=2700), (), context)
        bins = ledger.report({'period': 'day'}, NOW)['savings']['bins']
        twins = [item['heat_twin'] for item in bins if 'heat_twin' in item]
        assert len(twins) == 2
        assert twins[-1]['cumulative_saving_eur'] == pytest.approx(sum(item['saving_eur'] for item in twins))
