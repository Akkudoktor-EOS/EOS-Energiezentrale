"""SolarAssistant storage (Deye, Sunsynk, Sol-Ark): commands as settings, read back without waiting.

The inverter reports a written setting only after 3 to 55 s. The fake inverter either obeys at once or
holds the writes back (``instant`` False) until the test delivers them. Failures come first.
"""
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.shadow import AreaAdapter, ShadowState
from custom_components.eos_energiezentrale.energy.sdk import device_io
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.device_io import ScopedHardwareAdapter
from custom_components.eos_energiezentrale.energy.sdk.failures import DeviceReadError, PluginParameterError
from helpers.common import NOW
from helpers.solarassistant import CHARGE_V, IDLE_V, Rig, SolarAssistantHA, entity, parameters

GRID = BatteryCommand('grid_charge', 5000, 0)
AUTO_STATE = {'grid_charge': 'Disabled', 'max_grid_charge_current': '0', 'voltage_point_3': str(IDLE_V),
              'grid_charge_point_3': 'off'}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Nothing of the plugin may wait for the inverter."""
    monkeypatch.setattr(device_io, 'sleep', Mock(side_effect=AssertionError('waited for a confirmation')))


def notices(rig):
    return [item for item in rig.driver.telemetry_status if item['code'] == 'plugin_operation_failed']


# Failures --------------------------------------------------------------------------------------
def test_a_setting_never_reported_is_written_again_after_the_timeout_three_times_then_every_ten_minutes():
    rig = Rig(instant=False)
    rig.apply(GRID)
    first = rig.wrote()
    assert first['grid_charge'] == 'Enabled' and first['grid_charge_point_3'] is True
    for seconds in (5, 60, 119):
        rig.at(seconds=seconds)
        rig.apply(GRID)
        assert rig.wrote() == {}, 'inside the timeout nothing is sent again'
    assert notices(rig) == []
    for seconds in (120, 240, 360):
        rig.at(seconds=seconds)
        rig.apply(GRID)
        assert rig.wrote() == first
        rig.at(seconds=seconds + 60)
        rig.apply(GRID)
        assert rig.wrote() == {}
    rig.at(seconds=959)
    rig.apply(GRID)
    assert rig.wrote() == {} and set(rig.driver.failing) == set(first)
    # One notice, with a fixed cause and without any entity or value.
    (notice,) = notices(rig)
    assert notice['details']['reason'] == 'settings_unconfirmed' and notice['details']['stage'] == 'readback'
    assert 'test_inverter' not in str(notice)
    rig.at(seconds=960)
    rig.apply(GRID)
    assert rig.wrote() == first


def test_a_late_report_ends_the_wait_without_another_write_and_clears_the_notice():
    rig = Rig(instant=False)
    rig.apply(GRID)
    rig.writes()
    rig.at(seconds=40)
    rig.ha.deliver()
    rig.apply(GRID)
    assert rig.writes() == [] and rig.driver.unconfirmed == () and notices(rig) == []
    # A late report after the repeats ended the notice, too.
    rig = Rig(instant=False)
    rig.apply(GRID)
    for seconds in (120, 240, 360, 420):
        rig.at(seconds=seconds)
        rig.apply(GRID)
    assert notices(rig)
    rig.ha.deliver()
    rig.apply(GRID)
    assert notices(rig) == [] and rig.driver.failing == ()


def test_a_changed_command_overwrites_the_one_still_on_its_way():
    rig = Rig(instant=False)
    rig.apply(GRID)
    rig.writes()
    rig.at(seconds=5)
    # Nothing is reported yet: grid charging still reads "Disabled", which is what the new command wants.
    rig.apply(BatteryCommand('limits', 0, 0))
    wrote = rig.wrote()
    assert wrote['grid_charge'] == 'Disabled' and wrote['grid_charge_point_3'] is False
    assert wrote['voltage_point_3'] == IDLE_V
    rig.ha.deliver()
    assert (rig.state('grid_charge'), rig.state('grid_charge_point_3'), rig.state('voltage_point_3')) == ('Disabled', 'off', str(IDLE_V))


def test_an_unavailable_or_missing_setting_sends_nothing_and_says_which_cause():
    for broken in ({'state': 'unavailable'}, {'state': 'unknown'}, {}):
        rig = Rig()
        rig.ha.rows[entity('max_grid_charge_current')] = broken
        with pytest.raises(DeviceReadError) as error:
            rig.apply(GRID)
        assert error.value.reason == 'entity_unavailable'
        # Control retries a brief read failure, so the notice waits for the grace; the cause names the setting.
        assert error.value._plugin_failure_context['parameter'] == 'max_grid_charge_current'
        assert rig.writes() == []
        with pytest.raises(DeviceReadError):
            rig.release()
        assert rig.writes() == []


def test_an_unknown_work_mode_or_option_is_refused_before_anything_is_written():
    rig = Rig(normal_work_mode='Eco')
    with pytest.raises(ValueError):
        rig.apply(GRID)
    assert rig.writes() == []
    # The select entity of grid charging offers neither "enabled" nor "on".
    rig = Rig()
    rig.ha.rows[entity('grid_charge')]['attributes']['options'] = ['Normal', 'Smart']
    with pytest.raises(ValueError):
        rig.apply(GRID)
    assert rig.writes() == []


def test_a_target_outside_the_bounds_of_its_entity_is_refused():
    rig = Rig(charge_target=62)
    with pytest.raises(ValueError):
        rig.apply(GRID)
    assert rig.writes() == []


def test_a_release_is_confirmed_by_the_next_reads_and_written_again_when_not_reported():
    rig = Rig()
    rig.apply(GRID)
    rig.writes()
    rig.ha.instant = False
    rig.release()
    sent = rig.wrote()
    assert list(sent) == ['grid_charge', 'grid_charge_point_3', 'max_grid_charge_current', 'voltage_point_3',
                          'max_discharge_current']
    assert sent['grid_charge'] == 'Disabled' and sent['grid_charge_point_3'] is False and sent['max_grid_charge_current'] == 0
    assert rig.driver._releasing
    for seconds in (30, 119):
        rig.at(seconds=seconds)
        rig.read()
        assert rig.writes() == []
    rig.at(seconds=120)
    rig.read()
    assert rig.wrote() == sent, 'the read repeats what the inverter did not report'
    rig.ha.deliver()
    rig.at(seconds=130)
    rig.read()
    assert rig.writes() == [] and not rig.driver._releasing
    assert {key: rig.state(key) for key in AUTO_STATE} == AUTO_STATE
    assert rig.state('max_discharge_current') == '150'


def test_a_release_that_is_never_reported_becomes_one_notice_and_stops_after_the_repeats():
    rig = Rig()
    rig.apply(GRID)
    rig.writes()
    rig.ha.instant = False
    rig.release()
    sent = rig.wrote()
    for seconds in (120, 240, 360):
        rig.at(seconds=seconds)
        rig.read()
        assert rig.wrote() == sent
    rig.at(seconds=420)
    rig.read()
    assert rig.writes() == [] and notices(rig)
    rig.at(seconds=959)
    rig.read()
    assert rig.writes() == []


def test_a_new_command_ends_the_verification_of_an_earlier_release():
    rig = Rig(instant=False)
    rig.release()
    rig.writes()
    assert rig.driver._releasing
    rig.apply(GRID)
    assert not rig.driver._releasing


def test_shadow_mode_records_what_would_be_written_remembers_nothing_and_does_not_wait():
    ha = SolarAssistantHA()
    state = ShadowState({'battery'})
    scope = ScopedHardwareAdapter(AreaAdapter(ha, 'battery', state))
    driver = BATTERY_DRIVERS['solarassistant'](scope, parameters())
    scope.bind(driver.ids.values())
    driver._clock = lambda: NOW
    for offset in (0, 1, 2):
        driver.apply(GRID, ha.states())
        state.close('battery', NOW + timedelta(seconds=offset), 'grid_charge')
    assert ha.writes == []
    assert driver._sent == {} and driver.unconfirmed == ()
    last = state.last('battery')
    assert last['writes'][entity('grid_charge')] == 'Enabled' and last['writes'][entity('grid_charge_point_3')] == 'on'
    assert last['count'] == 3, 'the same command each cycle, counted once'
    driver.release(ha.states())
    driver.read(ha.states(), NOW)
    assert ha.writes == [] and not driver._releasing and notices_of(driver) == []


def notices_of(driver):
    return [item for item in driver.telemetry_status if item['code'] == 'plugin_operation_failed']


def test_window_change_during_a_grid_charge_moves_targets_and_switches_with_a_margin_at_the_border():
    rig = Rig()
    rig.at(minutes=30)                       # 12:30, window 3 (09:00 to 13:00)
    rig.apply(GRID)
    assert [rig.state(f'voltage_point_{n}') for n in range(1, 7)] == [str(IDLE_V)] * 2 + [str(CHARGE_V)] + [str(IDLE_V)] * 3
    assert [rig.state(f'grid_charge_point_{n}') for n in range(1, 7)] == ['off', 'off', 'on', 'off', 'off', 'off']
    rig.at(minutes=57)                       # five minutes before 13:00: the next window is set as well
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(3, 5)] == ['on', 'on']
    assert rig.state('voltage_point_4') == str(CHARGE_V)
    rig.at(minutes=61)                       # 13:01: window 4, the last one is still inside the margin
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(3, 5)] == ['on', 'on']
    rig.at(minutes=66)                       # 13:06: only window 4
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(3, 5)] == ['off', 'on']
    assert (rig.state('voltage_point_3'), rig.state('voltage_point_4')) == (str(IDLE_V), str(CHARGE_V))


def test_the_margin_is_a_setting_and_the_window_before_the_first_start_is_the_last_of_the_day():
    rig = Rig(window_margin_min=0)
    rig.at(minutes=57)
    rig.apply(GRID)
    assert rig.state('grid_charge_point_4') == 'off'
    rig = Rig()
    rig.at(hours=-11, minutes=-30)           # 00:30: still the window that started at 21:00
    rig.apply(GRID)
    assert rig.state('grid_charge_point_6') == 'on' and rig.state('grid_charge_point_1') == 'off'
    rig = Rig(window_times='06:00,08:00,10:00,12:00,14:00,16:00')   # not the default clock times
    rig.at(minutes=30)                       # 12:30: window 4, no border near
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(1, 7)] == ['off', 'off', 'off', 'on', 'off', 'off']


# Conversion of watt to ampere --------------------------------------------------------------------
@pytest.mark.parametrize('watts,volts,expected', [
    (0, 50, 0), (49.9, 50, 0), (50, 50, 1), (74.9, 50, 1), (100, 50, 2), (5000, 50, 100),
    (7500, 50, 150), (7500.1, 50, 150), (1000000, 50, 150), (4000, 40, 100)])
def test_watt_is_divided_by_the_battery_voltage_rounded_down_to_whole_ampere_and_kept_between_zero_and_the_maximum(watts, volts, expected):
    rig = Rig(battery_nominal_voltage=volts)
    rig.ha.rows['sensor.test_battery_voltage']['state'] = str(volts)
    rig.apply(BatteryCommand('limits', watts, watts))
    for setting in ('max_charge_current', 'max_discharge_current'):
        assert int(float(rig.state(setting))) == expected and rig.state(setting) in (str(expected), str(expected) + '.0')


def test_the_nominal_voltage_replaces_a_stale_or_implausible_measurement_and_an_own_maximum_caps_the_current():
    rig = Rig(battery_nominal_voltage=40)
    rig.ha.rows['sensor.test_battery_voltage']['last_reported'] = (NOW - timedelta(minutes=10)).isoformat()
    rig.apply(BatteryCommand('limits', 2000, 0))
    assert rig.state('max_charge_current') == '50'
    rig = Rig(battery_nominal_voltage=40)
    rig.ha.rows['sensor.test_battery_voltage']['state'] = '5'          # not plausible
    rig.apply(BatteryCommand('limits', 2000, 0))
    assert rig.state('max_charge_current') == '50'
    rig = Rig(max_current_a=60)
    rig.apply(BatteryCommand('limits', 1000000, 0))
    assert rig.state('max_charge_current') == '60'


def test_a_support_discharge_is_rounded_up_so_the_requirement_is_met_and_refused_when_out_of_reach():
    rig = Rig()
    rig.ha.rows['sensor.test_battery_voltage']['state'] = '52'
    rig.apply(BatteryCommand('limits', 0, 3000, required_discharge_w=3000))
    assert rig.state('max_discharge_current') == '58'
    with pytest.raises(ValueError):
        rig.apply(BatteryCommand('limits', 0, 9000, required_discharge_w=9000))


def test_the_grid_charge_current_is_the_charge_power_divided_by_the_efficiency_and_the_voltage():
    rig = Rig()
    rig.apply(BatteryCommand('grid_charge', 4650, 0))
    assert rig.state('max_grid_charge_current') == '100'
    assert rig.state('max_charge_current') == '150', 'the grid current caps the whole charge, the PV share included'
    assert rig.state('max_discharge_current') == '0'
    rig.apply(BatteryCommand('grid_charge', 20000, 0))
    assert rig.state('max_grid_charge_current') == '150'
    # Less than one ampere: nothing is charged from the grid, the discharge stays blocked.
    rig = Rig()
    rig.apply(BatteryCommand('grid_charge', 40, 0))
    assert (rig.state('max_grid_charge_current'), rig.state('grid_charge'), rig.state('grid_charge_point_3')) == ('0', 'Disabled', 'off')
    assert rig.state('max_discharge_current') == '0'
    assert Rig(grid_to_battery_efficiency=1).driver.values['grid_to_battery_efficiency'] == 1


# One command after the other ---------------------------------------------------------------------
def test_limits_set_both_currents_and_leave_grid_charging_off():
    rig = Rig()
    rig.apply(BatteryCommand('limits', 2500, 1000))
    assert rig.wrote() == {'max_grid_charge_current': 0, 'max_charge_current': 50, 'max_discharge_current': 20}


def test_block_discharge_sets_the_discharge_current_to_zero_and_keeps_charging():
    rig = Rig()
    rig.apply(BatteryCommand('block_discharge', 3000, 800))
    assert rig.wrote() == {'max_grid_charge_current': 0, 'max_charge_current': 60, 'max_discharge_current': 0}


def test_grid_charge_sends_target_and_current_before_it_releases_the_charge():
    rig = Rig()
    rig.apply(GRID)
    wrote = rig.wrote()
    assert list(wrote) == ['voltage_point_3', 'max_grid_charge_current', 'max_discharge_current', 'grid_charge_point_3',
                          'grid_charge']
    assert wrote == {'voltage_point_3': CHARGE_V, 'max_grid_charge_current': 107, 'max_discharge_current': 0,
                     'grid_charge_point_3': True, 'grid_charge': 'Enabled'}
    rig.apply(GRID)
    assert rig.writes() == [], 'an unchanged command writes nothing'


def test_a_capacity_controlled_battery_gets_a_percentage_target():
    rig = Rig(voltage=False, target_control='capacity')
    rig.apply(GRID)
    assert rig.wrote()['capacity_point_3'] == 100
    rig.apply(BatteryCommand('limits', 0, 0))
    assert rig.state('capacity_point_3') == '10'
    rig = Rig(voltage=False, target_control='capacity', charge_target=90, idle_target=20)
    rig.apply(GRID)
    assert rig.state('capacity_point_3') == '90'
    rig.release()
    assert rig.state('capacity_point_3') == '20'


def test_grid_discharge_needs_the_permission_and_then_sets_the_selling_mode_after_the_current():
    with pytest.raises(UnsupportedFeature):
        Rig().apply(BatteryCommand('grid_discharge', 0, 2500))
    rig = Rig(grid_discharge_supported=True)
    rig.apply(BatteryCommand('grid_discharge', 0, 2500))
    assert rig.wrote() == {'max_grid_charge_current': 0, 'max_charge_current': 0, 'max_discharge_current': 50,
                           'work_mode': 'Selling first'}
    rig.apply(BatteryCommand('limits', 2500, 2500))
    # Back to normal: the work mode first, then the currents.
    assert list(rig.wrote()) == ['work_mode', 'max_charge_current']
    assert rig.state('work_mode') == 'Zero export to CT'


def test_without_a_work_mode_entity_there_is_no_grid_discharge():
    rig = Rig(grid_discharge_supported=True)
    assert rig.driver.features.grid_discharge
    parameters_ = parameters(grid_discharge_supported=True)
    del parameters_['setting_entities']['work_mode']
    driver = BATTERY_DRIVERS['solarassistant'](rig.scope, parameters_)
    assert not driver.features.grid_discharge


def test_release_is_the_basic_state_with_no_grid_charge_rest_targets_and_the_normal_work_mode():
    rig = Rig(solar_export_when_full='enabled')
    rig.apply(GRID)
    rig.ha.rows[entity('work_mode')]['state'] = 'Selling first'
    rig.ha.rows[entity('max_charge_current')]['state'] = '20'
    rig.writes()
    rig.release()
    # The export flag was already written with the grid charge; the currents come last (block first, then loosen).
    assert list(rig.wrote()) == ['grid_charge', 'grid_charge_point_3', 'max_grid_charge_current', 'voltage_point_3',
                                 'work_mode', 'max_charge_current', 'max_discharge_current']
    assert rig.state('work_mode') == 'Zero export to CT' and rig.state('solar_export_when_battery_full') == 'Enabled'
    assert rig.state('max_charge_current') == '150' and rig.state('max_discharge_current') == '150'
    assert all(rig.state(f'grid_charge_point_{n}') == 'off' for n in range(1, 7))
    rig.release()
    assert rig.writes() == []


def test_the_power_export_of_the_pv_follows_its_setting_only_when_it_is_set():
    rig = Rig()
    rig.apply(BatteryCommand('limits', 1000, 1000))
    assert 'solar_export_when_battery_full' not in rig.wrote()
    rig = Rig(solar_export_when_full='disabled')
    rig.ha.rows[entity('solar_export_when_battery_full')]['state'] = 'Enabled'
    rig.apply(BatteryCommand('limits', 1000, 1000))
    assert rig.state('solar_export_when_battery_full') == 'Disabled'


def test_a_power_limit_is_the_largest_current_times_the_voltage():
    rig = Rig()
    assert rig.driver.power_limits(rig.ha.states()) == (7500, 7500)
    assert Rig(control_enabled=False).driver.power_limits({}) is None


# Reading -----------------------------------------------------------------------------------------
def test_reading_splits_the_signed_power_and_takes_any_chosen_sensor_as_the_state_of_charge():
    rig = Rig(soc='sensor.own_counter')
    rig.ha.rows['sensor.own_counter'] = {'state': '55', 'attributes': {'unit_of_measurement': '%'},
                                          'last_reported': NOW.isoformat()}
    rig.ha.rows['sensor.test_battery_power']['state'] = '-1500'
    reading = rig.read()
    assert (reading.soc, reading.charge, reading.discharge) == (55, 0, 1500)
    rig.ha.rows['sensor.test_battery_power']['state'] = '800'
    assert (rig.read().charge, rig.read().discharge) == (800, 0)
    reversed_ = Rig(battery_power_sign='discharging_positive')
    reversed_.ha.rows['sensor.test_battery_power']['state'] = '800'
    assert (reversed_.read().charge, reversed_.read().discharge) == (0, 800)
    rig.at(minutes=10)
    rig.ha.rows['sensor.test_battery_power']['last_reported'] = (NOW - timedelta(minutes=10)).isoformat()
    assert rig.read().charge is None, 'a stale power is no reading'


# Configuration -----------------------------------------------------------------------------------
def build(**extra):
    return BATTERY_DRIVERS['solarassistant'](SolarAssistantHA(), parameters(**extra))


def test_a_controlled_storage_needs_the_currents_and_the_targets_of_its_kind_of_control():
    for missing in ('max_charge_current', 'max_discharge_current', 'max_grid_charge_current', 'voltage_point_4'):
        mapped = parameters()['setting_entities']
        del mapped[missing]
        with pytest.raises(PluginParameterError) as error:
            build(setting_entities=mapped)
        assert error.value.parameter == 'setting_entities'
    # Capacity targets are not asked for while the control is by voltage, and the other way round.
    mapped = {key: value for key, value in parameters()['setting_entities'].items() if not key.startswith('voltage_point')}
    with pytest.raises(PluginParameterError):
        build(setting_entities=mapped)
    # Measured only: no setting is needed.
    driver = build(control_enabled=False, setting_entities={})
    assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge,
                    driver.features.grid_discharge))
    with pytest.raises(UnsupportedFeature):
        driver.apply(BatteryCommand('limits', 1, 1), {})


def test_a_setting_entity_of_the_wrong_kind_or_name_or_used_twice_is_refused():
    for change in ({'max_charge_current': 'select.test_inverter_max_charge_current'},
                   {'max_charge_current': 'number.Wrong Name'}, {'unknown_setting': 'number.x'},
                   {'max_charge_current': entity('max_discharge_current')}):
        with pytest.raises(PluginParameterError) as error:
            build(setting_entities={**parameters()['setting_entities'], **change})
        assert error.value.parameter == 'setting_entities'


def test_the_window_switches_come_all_six_or_none_and_grid_charging_needs_one_way_to_switch_it():
    mapped = parameters()['setting_entities']
    partial = {key: value for key, value in mapped.items() if key != 'grid_charge_point_2'}
    with pytest.raises(PluginParameterError):
        build(setting_entities=partial)
    without = {key: value for key, value in mapped.items() if not key.startswith('grid_charge_point')}
    assert build(setting_entities=without).features.grid_charge
    neither = {key: value for key, value in without.items() if key != 'grid_charge'}
    driver = build(setting_entities=neither)
    assert driver.features.charge_limit and not driver.features.grid_charge


@pytest.mark.parametrize('change', [
    {'window_times': '01:00,05:00'}, {'window_times': '01:00,05:00,09:00,13:00,17:00,25:00'},
    {'window_times': '01:00,05:00,09:00,13:00,17:00,17:00'}, {'window_times': '1,2,3,4,5,6'},
    {'charge_target': 47}, {'idle_target': 56}, {'charge_target': 5000}, {'target_control': 'capacity', 'charge_target': 101},
    {'window_margin_min': 31}, {'grid_to_battery_efficiency': .2}, {'grid_to_battery_efficiency': 1.1},
    {'battery_nominal_voltage': 3}, {'readback_timeout_s': 5}, {'max_current_a': 0}, {'normal_work_mode': 'Bad\nMode'}])
def test_invalid_numbers_times_and_targets_are_refused_with_their_field(change):
    with pytest.raises(PluginParameterError) as error:
        build(**change)
    assert error.value.parameter in change or error.value.parameter == 'charge_target'


def test_the_storage_exposes_every_entity_it_uses_so_that_no_other_device_can_share_it():
    driver = build()
    assert driver.ids['mode'] == entity('max_charge_current') and driver.ids['charge_power'] == ''
    assert {entity(key) for key in parameters()['setting_entities']} <= set(driver.ids.values())
    assert driver.writes_via_home_assistant is True


def test_the_scoped_adapter_passes_the_time_zone_on_and_knows_none_without_one():
    rig = Rig()
    assert rig.scope.time_zone is rig.ha.time_zone
    assert ScopedHardwareAdapter(Mock(spec=[])).time_zone is None
