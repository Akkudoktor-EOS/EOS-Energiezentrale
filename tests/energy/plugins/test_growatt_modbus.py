"""Growatt SPH inverters: register profile and control over a local Modbus TCP emulator."""
from dataclasses import replace
from datetime import timedelta
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite, DuplicateDevice
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import growatt_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryFeatures, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.growatt_modbus import (
    AUTHORITY, DEVICE_CODE, DURATION, GRID, LEVEL, OUTSIDE, PERIODS, POWER, PRIORITY, REMOTE, STATE, VERSION, VOLTAGE,
    controlled, growatt, serial, words,
)


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@pytest.mark.parametrize('solar,battery,house,ac,grid', [
    (3000, 2000, 500, 1000, -500), (0, -700, 1700, 700, 1000), (0, 4000, 1000, -4000, 5000), (0, 0, 300.5, 0, 300.5),
    (9000, -1000, 200, 10000, -9800)], ids=['surplus', 'evening', 'grid charging', 'night', 'more than one word'])
def test_every_power_has_the_common_sign(solar, battery, house, ac, grid):
    with growatt(solar, battery, house) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, max(0, battery), max(0, -battery))
        assert watts(value) == {'solar': solar, 'inverter_ac': ac, 'grid': grid, 'house_total': house}
        assert not driver._source_problems


def test_the_inverter_gets_its_pause_between_two_requests_and_few_of_them():
    with growatt() as (driver, server):
        for _ in range(3):
            driver.read({}, NOW)
        # Firmware and serial number once, then two blocks each time.
        assert server.functions == [3, 3] + 3 * [4, 4]


@pytest.mark.parametrize('state,supply', [
    (5, 'grid'), (6, 'grid'), (7, 'backup'), (8, 'backup'), *((state, None) for state in (0, 1, 2, 3, 4, 9))])
def test_only_a_state_that_says_so_tells_whether_there_is_a_grid(state, supply):
    with growatt() as (driver, server):
        server.inputs[STATE] = state
        value = driver.read({}, NOW).power_supply
        assert (value and value.mode) == supply and (value is None or value.sample == NOW)


def test_the_last_report_about_the_grid_counts_until_the_next_one():
    with growatt() as (driver, server):
        def supply(state):
            server.inputs[STATE] = state
            value = driver.read({}, NOW).power_supply
            return value and value.mode
        assert [supply(state) for state in (0, 5, 0, 8, 1, 3, 6, 4)] == [
            None, 'grid', 'grid', 'backup', 'backup', 'backup', 'grid', 'grid']
        # Also when the device has to be recognized again.
        driver.client.close()
        server.tick(modbus_device.IDENTITY_RECHECK_S)
        server.functions.clear()
        assert supply(0) == 'grid' and server.functions == [3, 3, 4, 4]


def test_a_state_that_is_no_longer_served_is_not_reported_as_grid():
    with growatt() as (driver, server):
        assert driver.read({}, NOW).power_supply.mode == 'grid'
        server.inputs[STATE] = 0xFFFF
        value = driver.read({}, NOW).power_supply
        assert (value.mode, value.sample) == ('unknown', None)
        server.inputs[STATE] = 5
        assert driver.read({}, NOW).power_supply.mode == 'grid'


def test_backup_power_keeps_the_time_of_its_last_report():
    later = NOW + timedelta(seconds=30)
    with growatt() as (driver, server):
        for state, mode, stamp in ((8, 'backup', NOW), (5, 'grid', later)):
            server.inputs[STATE] = state
            driver.read({}, NOW)
            server.inputs[STATE] = 1
            assert driver.read({}, later).power_supply == PowerSupplyReading(mode, stamp)


def test_without_the_grid_nothing_is_sent_until_it_is_reported_again():
    with controlled() as (driver, server):
        for state, writes in ((8, []), (1, []), (5, [ON, *start(0)])):
            server.inputs[STATE] = state
            assert cycle(driver, server, HOLD, 10) == writes


def test_a_serial_number_that_did_not_arrive_is_not_taken_for_none():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        server.holdings.update({**serial('XYZ7654321'), GRID: 2, REMOTE: 0, AUTHORITY: 0})
        again = restarted(driver, server)
        server.errors[23] = 6
        assert refusal(again, None) == 'rejected' and not server.writes and again.limits_held is True
        server.errors.clear()
        assert refusal(again, None) == 'device_identity' and not server.writes
        again.close()


@pytest.mark.parametrize('other', ['grid', None], ids=['with the grid', 'without a word about it'])
def test_backup_power_of_one_storage_in_a_group_pauses_the_control_at_once(other):
    with temporary_project_directory() as directory, growatt() as (driver, server):
        rows = [{'id': str(number), 'name': f'Storage {number}', 'kind': 'battery', 'plugin': 'growatt_modbus',
                 'capacity_wh': 10000, 'charge_w': 5000, 'discharge_w': 5000, 'grid_source': number == 0,
                 'parameters': {'host': host, 'port': driver.client.port}}
                for number, host in enumerate(('127.0.0.1', '192.0.2.1'))]
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = DeviceSite(None, rows)
        config.battery.batteries[1][1].read = Mock(return_value=replace(
            driver.read({}, NOW), power_supply=other and PowerSupplyReading(other, NOW)))
        server.tick(1)
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        app.tick(NOW, 1)
        before = app.backup_paused
        server.inputs[STATE] = 8
        app.tick(NOW, 2)
        assert not before and app.backup_paused
        config.battery.close()


def test_only_backup_pauses_the_control_not_standby_or_a_fault():
    with temporary_project_directory() as directory, controlled() as (driver, server):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        paused = []
        for clock, state in enumerate((0, 5, 1, 3, 8, 0, 6, 0), 1):
            server.inputs[STATE] = state
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 4 + [True, True, False, False]


@pytest.mark.parametrize('charge,discharge,known', [(2000, 2000, False), (99, 2000, True), (100, 100, False)])
def test_a_battery_that_seems_to_charge_and_discharge_has_no_known_power(charge, discharge, known):
    with growatt() as (driver, server):
        for register, power in ((1011, charge), (1009, discharge)):
            server.inputs[register], server.inputs[register + 1] = words(power)
        value = driver.read({}, NOW)
        assert (value.charge is not None) == (value.discharge is not None) == known and value.soc == 50
        assert set(driver._source_problems) == (set() if known else BATTERY - {'battery_soc'})


BATTERY = {'battery_soc', 'battery_charge', 'battery_discharge'}


@pytest.mark.parametrize('registers,soc,missing', [
    ({LEVEL: 0, VOLTAGE: 0}, None, BATTERY), ({LEVEL: 0}, 0, set()), ({LEVEL: 101}, None, {'battery_soc'}),
    ({1011: 0xFFFF, 1012: 0xFFFF}, 50, BATTERY - {'battery_soc'}), ({1: 0xFFFF, 2: 0xFFFF}, 50, {'solar'}),
    (dict(zip((1021, 1022), words(-300))), 50, {'grid', 'inverter_ac', 'house_total'})],
    ids=['no battery', 'empty battery', 'level', 'battery power', 'pv power', 'negative import'])
def test_a_value_that_cannot_be_is_missing_and_the_rest_is_still_read(registers, soc, missing):
    with growatt() as (driver, server):
        server.inputs.update(registers)
        value = driver.read({}, NOW)
        assert value.soc == soc and (value.charge is None) == ('battery_charge' in missing)
        assert {key for key, item in watts(value).items() if item is None} == missing - BATTERY
        assert set(driver._source_problems) == missing


def test_without_a_meter_grid_and_house_are_unknown_instead_of_zero():
    with growatt(meter=False) as (driver, server):
        value = driver.read({}, NOW)
        assert watts(value) == {'solar': 3000, 'inverter_ac': None, 'grid': None, 'house_total': None}
        assert (value.soc, value.charge) == (50, 2000)
        server.meter = True
        server.balance(3000, 2000, 500)
        assert watts(driver.read({}, NOW))['grid'] == -500 and not driver._source_problems


def test_the_grid_meter_can_be_left_to_another_device():
    with growatt(grid_meter_enabled=False) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 3000, 'inverter_ac': 1000}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('name,code', [('RAA0', None), ('RA1.0', None), ('YA1.0', None), ('SPH', None), ('ZZ9', 3504),
                                       ('ZZ9', 3601)])
def test_the_sph_series_is_recognized_by_firmware_or_device_code(name, code):
    with growatt(name=name, code=code) as (driver, _):
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('name,code', [('RH1.0', 3735), ('AL1.0', None), ('', 0)], ids=['SPA', 'MIN TL-XH', 'nothing'])
@pytest.mark.parametrize('error', [None, 'silent', 2])
def test_another_inverter_is_not_read(name, code, error):
    with growatt(name=name, code=code) as (driver, server):
        if error is not None:
            server.errors[DEVICE_CODE] = error
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        # Zeros only may also be a busy gateway.
        assert failure.value.reason == ('device_identity' if name else 'invalid_response')
        assert 4 not in server.functions


def test_the_same_inverter_cannot_be_added_twice():
    rows = [{'id': key, 'name': key, 'kind': 'battery', 'plugin': 'growatt_modbus', 'capacity_wh': 10000,
             'parameters': {'host': host}} for key, host in (('a', 'hybrid.local'), ('b', 'HYBRID.local'))]
    with pytest.raises(DuplicateDevice):
        DeviceSite(None, rows)


# Control

FREE = BatteryCommand('limits', 5000, 5000)
HOLD = BatteryCommand('block_discharge', 5000, 5000)
CHARGE = BatteryCommand('grid_charge', 4000)
ON, OFF = (AUTHORITY, 1), (AUTHORITY, 0)
STOP = (REMOTE, 0)


def start(percent):
    """All of a command, as it is sent first and renewed."""
    return [(DURATION, plugin.DURATION_MIN), (POWER, percent), (REMOTE, 1)]


def cycle(driver, server, command, seconds=0):
    """One cycle of control; returns what it wrote."""
    server.tick(seconds)
    server.writes.clear()
    driver.read({}, NOW)
    driver.apply(command, {})
    server.regulate()
    return list(server.writes)


def refusal(driver, command):
    """The reason why control ends: of the command, or of the release for None."""
    with pytest.raises(ModbusError) as failure:
        driver.release({}) if command is None else driver.apply(command, {})
    return failure.value.reason


def remembered(driver):
    """The remembered switches of the device, without what tells which one it is."""
    return {key: value for key, value in driver.held_settings.items() if key != plugin.DEVICE}


def released(driver, server, seconds=10):
    """Release in every cycle until it is confirmed; how long that took."""
    begin = server.clock
    while server.clock < begin + 2 * plugin.DAY_S:
        try:
            driver.release({})
            return server.clock - begin
        except ModbusError as error:
            assert error.reason == 'readback_mismatch' and driver.limits_held is True
            server.tick(seconds)
    raise AssertionError('never confirmed')


def test_without_consent_nothing_is_written():
    with growatt(version=203) as (driver, server):
        assert driver.features == BatteryFeatures(False, False, False) and driver.power_limits({}) is None
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.functions and not driver.limits_held


@pytest.mark.parametrize('values,parameter', [
    ({'max_charge_power_w': None}, 'max_charge_power_w'), ({'max_discharge_power_w': None}, 'max_discharge_power_w'),
    ({'max_charge_power_w': 5}, 'max_charge_power_w'), ({'max_discharge_power_w': 60000}, 'max_discharge_power_w')])
def test_control_needs_the_greatest_powers_from_the_user(values, parameter):
    with pytest.raises(PluginParameterError) as failure, controlled(**values):
        pass
    assert failure.value.parameter == parameter


@pytest.mark.parametrize('solar,house,command', [
    (0, 1000, FREE), (4000, 1000, HOLD), (4000, 1000, BatteryCommand('limits', 3000, 0)),
    (0, 1040, BatteryCommand('limits', 0, 1000))], ids=['full power', 'surplus', 'at the limit', 'tolerance'])
def test_a_limit_the_battery_keeps_is_left_to_the_inverter(solar, house, command):
    with controlled(solar, house) as (driver, server):
        assert driver.power_limits({}) == (5000, 5000)
        for _ in range(30):
            assert cycle(driver, server, command, 10) == []
        driver.release({})
        assert not server.writes and driver.limits_held is False


@pytest.mark.parametrize('solar,house,command,percent,power', [
    (0, 1000, HOLD, 0, 0), (0, 3000, BatteryCommand('limits', 5000, 1540), -30, -1500),
    (4000, 500, BatteryCommand('limits', 1000, 5000), 20, 1000), (4000, 500, BatteryCommand('limits', 0, 0), 0, 0),
    (0, 1000, BatteryCommand('grid_charge', 50, 5000), 0, 0)])
def test_beyond_a_limit_the_battery_gets_a_power(solar, house, command, percent, power):
    with controlled(solar, house) as (driver, server):
        assert cycle(driver, server, command) == [ON, *start(percent)] and server.battery == power
        assert cycle(driver, server, command, 10) == []


def test_the_power_follows_the_house_until_the_inverter_may_regulate_again():
    with controlled(0, 1000) as (driver, server):
        cycle(driver, server, HOLD)
        server.at(3000, 1000)
        assert cycle(driver, server, HOLD, 10) == [(POWER, 40)] and server.battery == 2000
        server.at(3070, 1000)
        assert cycle(driver, server, HOLD, 10) == []
        server.at(3500, 1000)
        assert cycle(driver, server, HOLD, 10) == [(POWER, 50)]
        # A cloud: the time within the limits starts anew.
        server.at(1100, 1000)
        assert cycle(driver, server, HOLD, 10) == [(POWER, 2)]
        server.at(3500, 1000)
        assert cycle(driver, server, HOLD, 10) == [(POWER, 50)]
        assert cycle(driver, server, HOLD, plugin.END_S - 10) == []
        assert cycle(driver, server, HOLD, 10) == [STOP] and server.battery == 2500
        server.at(0, 1000)
        # Taking over again needs no stored switch.
        assert cycle(driver, server, HOLD, 10) == start(0)
        server.at(3500, 1000)
        assert cycle(driver, server, HOLD, 10) == [(POWER, 50)]
        assert cycle(driver, server, FREE, 10) == [STOP] and server.battery == 2500


def test_a_small_change_waits_for_the_next_renewal():
    with controlled(3000, 1000) as (driver, server):
        limit = BatteryCommand('limits', 1000, 0)
        cycle(driver, server, limit)
        server.at(1900, 1000)
        assert cycle(driver, server, limit, 10) == [(POWER, 18)]
        server.at(1860, 1000)
        assert cycle(driver, server, limit, 10) == []
        assert cycle(driver, server, limit, plugin.RENEW_S) == start(17)


def test_between_rest_and_any_power_even_a_small_change_counts():
    with controlled(0, 1000) as (driver, server):
        cycle(driver, server, HOLD)
        for solar, percent in ((1060, 1), (900, 0)):
            server.at(solar, 1000)
            assert cycle(driver, server, HOLD, 10) == [(POWER, percent)]


@pytest.mark.parametrize('lag', [0, 60, 300])
def test_a_power_that_changes_all_the_time_is_kept_alive_as_well(lag):
    with controlled(5000, 500) as (driver, server):
        server.lag = lag
        for number in range(100):
            limit = 1000 + 200 * (number % 7)
            cycle(driver, server, BatteryCommand('limits', limit, 0), 10)
            assert server.remote and server.battery == limit


def test_each_direction_has_its_own_greatest_power():
    with controlled(0, 2000, max_discharge_power_w=2500) as (driver, server):
        server.rated = (5000, 2500)
        assert cycle(driver, server, BatteryCommand('limits', 9000, 1000)) == [ON, *start(-40)]
        assert server.battery == -1000
        server.at(8000, 2000)
        assert cycle(driver, server, BatteryCommand('limits', 9000, 1000), 10) == [(POWER, 100)]


def test_in_a_group_the_battery_covers_its_share_of_the_common_need():
    with controlled(0, 3000, meter=False) as (driver, server):
        share = BatteryCommand('limits', 5000, 2000, net_demand_w=1000)
        assert cycle(driver, server, share) == [ON, *start(-20)]


@pytest.mark.parametrize('minutes', [0, 30])
def test_a_command_stays_while_control_runs_and_ends_by_itself_without_it(minutes):
    with controlled(0, 1000) as (driver, server):
        cycle(driver, server, HOLD)
        for number in range(minutes // 2):
            assert cycle(driver, server, HOLD, 120) == start(0)
        # One of the slowest control cycles is missed.
        server.tick(240)
        assert server.battery == 0
        server.tick(300)
        assert server.battery == -1000 and server.holdings[REMOTE] == 1
        # Home Assistant is back.
        assert cycle(driver, server, HOLD) == start(0) and server.battery == 0


# Charging from the grid

def test_a_charge_from_the_grid_switches_it_on_once_and_a_limit_never_draws_from_it():
    with controlled(0, 500) as (driver, server):
        assert cycle(driver, server, CHARGE) == [ON, (GRID, 1), *start(80)] and server.battery == 4000
        assert cycle(driver, server, HOLD, 10) == [(POWER, 0)] and server.battery == 0
        assert cycle(driver, server, CHARGE, 10) == [(POWER, 80)] and server.battery == 4000
        # Full power in both directions ends the charge at once.
        assert cycle(driver, server, FREE, 10) == [STOP] and server.battery == -500
        server.at(3000, 500)
        # The switch comes before the power, so a cloud does not make the grid charge the battery.
        assert cycle(driver, server, BatteryCommand('limits', 1000, 5000), 10) == [(GRID, 0), *start(20)]
        server.at(0, 500)
        assert server.battery == 0


def test_a_smaller_charge_never_waits():
    with controlled(0, 500) as (driver, server):
        # The import limit may be what asks for less; more may wait.
        powers = []
        for watts in (4000, 3950, 3930, 3960, 4000, 3000, 3090, 3100):
            cycle(driver, server, BatteryCommand('grid_charge', watts), 10)
            powers.append(server.battery)
        assert powers == [4000, 3950, 3900, 3900, 4000, 3000, 3000, 3100]


def test_a_charge_ends_as_soon_as_the_need_is_within_the_limits():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        assert cycle(driver, server, BatteryCommand('limits', 5000, 2000), 10) == [STOP] and server.battery == -500


def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with controlled(grid_charge_supported=False) as (driver, server):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.functions


def stuck(driver, server):
    """Charge until the plugin gives up; how long that took."""
    begin = server.clock
    while server.clock < begin + 600:
        try:
            cycle(driver, server, CHARGE, 5)
        except GridChargeUnavailable:
            return server.clock - begin
    raise AssertionError('never given up')


def test_a_charge_without_effect_is_given_up_and_a_working_one_clears_the_count():
    with controlled(0, 500) as (driver, server):
        for attempt in range(2 * plugin.ATTEMPTS):
            server.takes = 0
            assert plugin.START_S <= stuck(driver, server) <= plugin.START_S + 40
            assert server.writes == [STOP] and not driver.grid_charge_available
            assert cycle(driver, server, HOLD) == start(0)
            server.tick(plugin.RETRY_S)
            if attempt < plugin.ATTEMPTS:
                # It works now and then.
                server.takes = 5000
                cycle(driver, server, CHARGE)
                cycle(driver, server, CHARGE, 10)
                cycle(driver, server, HOLD)
        assert not driver.grid_charge_available


@pytest.mark.parametrize('level,command', [(96, CHARGE), (50, BatteryCommand('grid_charge', 250))])
def test_a_battery_that_may_take_little_is_no_failure(level, command):
    with controlled(0, 500) as (driver, server):
        server.inputs[LEVEL], server.takes = level, 50
        for _ in range(60):
            cycle(driver, server, command, 10)


# Release, restart and the switches in permanent memory

def test_the_release_gives_back_only_what_was_changed():
    with controlled() as (driver, server):
        for command, former in ((HOLD, {'remote_mode': 0}), (CHARGE, {'remote_mode': 0, 'grid_charging': 0})):
            cycle(driver, server, command)
            assert remembered(driver) == former and driver.limits_held is True
            server.writes.clear()
            driver.release({})
            # The command first: the rest has no effect then.
            assert server.writes == [STOP, *([(GRID, 0)] if command == CHARGE else []), OFF]
            assert driver.limits_held is False
            driver.release({})
            assert server.writes[-1] == OFF and server.battery == -1000


def test_switches_the_user_has_on_stay_on():
    with controlled(0, 500) as (driver, server):
        server.holdings.update({AUTHORITY: 1, GRID: 2})
        assert cycle(driver, server, CHARGE) == start(80)
        server.writes.clear()
        driver.release({})
        assert server.writes == [STOP] and server.holdings[AUTHORITY] == 1
        server.at(3000, 500)
        assert cycle(driver, server, BatteryCommand('limits', 1000, 0)) == [(GRID, 0), *start(20)]
        server.writes.clear()
        driver.release({})
        assert server.writes == [STOP, (GRID, 2)]


def restarted(driver, server, **known):
    again = BATTERY_DRIVERS['growatt_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True,
        'max_charge_power_w': 5000, 'max_discharge_power_w': 5000})
    again.limits_held = known.get('limits_held', driver.limits_held)
    again.held_settings = known.get('held_settings', dict(driver.held_settings))
    driver.close()
    server.tick(5)
    server.writes.clear()
    return again


@pytest.mark.parametrize('lag', [0, 60, 300])
def test_after_a_restart_the_former_switches_are_given_back(lag):
    with controlled() as (driver, server):
        server.lag = lag
        cycle(driver, server, CHARGE)
        again = restarted(driver, server)
        again.enabled = False  # Control has been switched off in the options meanwhile.
        released(again, server)
        assert server.writes == [STOP, (GRID, 0), OFF]
        again.close()


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_another_inverter_at_the_address_does_not_get_the_switches_of_the_former_one(restart):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        server.holdings.update({**serial('XYZ7654321'), GRID: 2, REMOTE: 0, AUTHORITY: 0})
        driver.client.close()
        server.tick(modbus_device.IDENTITY_RECHECK_S)
        if restart:
            driver = restarted(driver, server)
        server.writes.clear()
        for _ in range(2):
            assert refusal(driver, None) == 'device_identity' and not server.writes and driver.limits_held is True
        # Taken over by the user, it is commanded like any other one, and gets back its own switches.
        assert cycle(driver, server, HOLD) == [ON, *start(0)]
        released(driver, server)
        assert (server.holdings[GRID], server.holdings[AUTHORITY]) == (2, 0) and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('command', [HOLD, FREE], ids=['held', 'without a limit'])
def test_a_command_from_just_before_does_not_count_for_another_inverter(command):
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.tick(modbus_device.IDENTITY_RECHECK_S)
        for last in (HOLD, command, command):
            cycle(driver, server, last)
        # Controlled by this plugin at its former address until a moment ago.
        server.holdings.update({**serial('XYZ7654321'), REMOTE: 1, DURATION: 6, POWER: 0, AUTHORITY: 1})
        driver.client.close()
        assert cycle(driver, server, command, 1) == (start(0) if command == HOLD else [STOP])
        released(driver, server)
        assert not server.remote and server.holdings[AUTHORITY] == 0
        driver.close()


@pytest.mark.parametrize('error', [None, 2, 3])
def test_an_inverter_without_a_serial_number_is_controlled_and_released_as_well(error):
    with controlled() as (driver, server):
        server.holdings.update(serial(''))
        server.errors[23] = error
        cycle(driver, server, HOLD)
        assert driver.read_diagnostics['failure'] is None
        again = restarted(driver, server)
        server.errors.clear()
        server.holdings.update(serial('XYZ7654321'))
        released(again, server)
        assert server.writes == [STOP, OFF]
        again.close()


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_firmware_without_remote_control_gets_nothing_from_the_release(restart):
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        for address in (VERSION, AUTHORITY, REMOTE, DURATION, POWER, GRID, PERIODS, OUTSIDE):
            del server.holdings[address]
        driver.client.close()
        server.tick(modbus_device.IDENTITY_RECHECK_S)
        if restart:
            driver = restarted(driver, server)
        server.writes.clear()
        assert refusal(driver, None) == 'remote_control_missing' and not server.writes
        assert driver.limits_held is True
        driver.close()


def test_remembered_switches_that_are_no_values_are_not_written():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        for broken in ({'remote_mode': 7, 'grid_charging': -1}, {'remote_mode': 0, 'grid_charging': 3}):
            server.holdings.update({AUTHORITY: 1, GRID: 1})
            again = restarted(driver, server, held_settings=broken)
            released(again, server)
            assert server.writes[1:] == [(GRID, 0), OFF] and again.limits_held is False
            again.close()


def test_an_inverter_with_a_fault_gets_no_command_but_is_released():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.inputs[STATE] = 3
        driver.read({}, NOW)
        server.writes.clear()
        for command in (HOLD, FREE, CHARGE):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {})
            assert failure.value.reason == 'storage_fault' and pauses_control(failure.value) and not server.writes
        released(driver, server)
        assert server.writes == [STOP, OFF] and driver.limits_held is False
        server.inputs[STATE] = 5
        assert cycle(driver, server, HOLD, 10) == [ON, *start(0)]


@pytest.mark.parametrize('command,power,writes', [
    (HOLD, 0, start(0)), (CHARGE, 4000, start(80)), (FREE, -1000, [STOP])], ids=['hold', 'charge', 'free'])
def test_after_a_restart_an_old_command_is_replaced_or_ended(command, power, writes):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        again = restarted(driver, server)
        assert cycle(again, server, command) == writes and server.battery == power
        assert remembered(again) == {'remote_mode': 0, 'grid_charging': 0}
        assert cycle(again, server, command, 10) == []
        again.close()


def test_without_a_readable_mark_nothing_is_taken_for_the_switches_of_the_user():
    with controlled() as (driver, server):
        driver.limits_held = None
        driver.release({})
        assert not server.writes and driver.limits_held is None
        cycle(driver, server, CHARGE)
        assert driver.limits_held is True and remembered(driver) == {}
        again = restarted(driver, server, limits_held=None, held_settings={})
        server.refused[REMOTE] = 'lost'
        with pytest.raises(ModbusError):
            again.release({})
        server.refused.clear()
        server.writes.clear()
        server.refused[GRID] = 6
        assert refusal(again, None) == 'rejected' and server.writes == [STOP]
        server.refused.clear()
        again.release({})
        assert server.writes == [STOP, (GRID, 0), OFF] and again.limits_held is None
        again.release({})
        assert len(server.writes) == 3
        # Control goes on: a command with this duration is from before the restart.
        cycle(again, server, HOLD)
        third = restarted(again, server, limits_held=None, held_settings={})
        assert cycle(third, server, FREE) == [STOP] and third.limits_held is True
        released(third, server)
        assert server.writes == [STOP, (GRID, 0), OFF]
        # One with another duration is not.
        server.holdings.update({AUTHORITY: 1, REMOTE: 1, DURATION: 30})
        fourth = restarted(third, server, limits_held=None, held_settings={})
        assert refusal(fourth, HOLD) == 'forcible_foreign'
        fourth.release({})
        assert not server.writes
        fourth.close()


def test_the_stored_switches_are_written_at_most_ten_times_a_day():
    with controlled(0, 500) as (driver, server):
        stored = []
        driver.write_listener = lambda name, value: name in ('remote_mode', 'grid_charging') and stored.append(
            (server.clock, name, value))
        server.at(3000, 500)
        declined = deferred = 0
        for number in range(2 * 24 * 6):
            for command in (CHARGE, BatteryCommand('limits', 1000, 5000)):
                try:
                    cycle(driver, server, command, 300)
                except GridChargeUnavailable:
                    assert not driver.grid_charge_available
                    declined += 1
                else:
                    # Once begun, a charge goes on.
                    cycle(driver, server, command, 10)
                    assert server.battery == (4000 if command == CHARGE else 1000)
            if number % 5 == 0:
                try:
                    driver.release({})
                except ModbusError as error:
                    assert error.reason == 'readback_mismatch' and driver.limits_held is True
                    deferred += 1
                assert server.holdings[REMOTE] == 0
        assert declined and deferred
        times = [clock for clock, _, _ in stored]
        busiest = max(sum(begin <= moment < begin + plugin.DAY_S for moment in times) for begin in times)
        assert busiest == plugin.STORED_PER_DAY
        # The rest of the release follows by itself.
        assert released(driver, server, 600) > 0
        assert (server.holdings[AUTHORITY], server.holdings[GRID]) == (0, 0) and driver.limits_held is False


# Gateways: late display, answers with zeros, lost answers

@pytest.mark.parametrize('lag', [0, 3, 8, 60, 300])
def test_settings_shown_late_change_no_command_and_never_become_the_former_ones(lag):
    with controlled(0, 1000) as (driver, server):
        server.lag = lag
        for _ in range(3):
            for command, power in ((HOLD, 0), (CHARGE, 4000), (HOLD, 0), (FREE, -1000), (HOLD, 0)):
                for _ in range(20):
                    cycle(driver, server, command, 10)
                assert server.battery == power
                assert driver.held_settings['remote_mode'] == 0
            # Released, but taken back at once: the switches of the user stay known.
            try:
                driver.release({})
            except ModbusError:
                assert remembered(driver) == {'remote_mode': 0, 'grid_charging': 0}
                cycle(driver, server, HOLD)
            waited = released(driver, server)
            assert (waited > 10) == (lag > plugin.CONFIRM_S)
            assert (server.holdings[AUTHORITY], server.holdings[GRID], server.holdings[REMOTE]) == (0, 0, 0)
            server.tick(plugin.DAY_S)


@pytest.mark.parametrize('lag', [0, 60, 300])
def test_an_earlier_power_shown_late_is_not_taken_for_another_control(lag):
    with controlled(0, 1000) as (driver, server):
        server.lag, server.holdings[POWER] = lag, 77
        server.tick(plugin.SETTLE_S)
        for number in range(60):
            # Another power every 30 s, a release every 5 minutes and a restart now and then.
            if number % 10 == 9:
                try:
                    driver.release({})
                except ModbusError as error:
                    assert error.reason == 'readback_mismatch'
            if number % 25 == 22:
                driver = restarted(driver, server)
            driver.grid_charge = True
            power = 1000 + 100 * (number % 40)
            cycle(driver, server, BatteryCommand('grid_charge', power), 30)
            assert server.battery == power
            driver.stored.clear()
        # Only the restarts count: whose command it was is not known then.
        assert len(driver.lost) <= 1


@pytest.mark.parametrize('address', [AUTHORITY, GRID])
def test_a_single_answer_of_zeros_is_not_the_switch_of_the_user(address):
    with controlled(0, 1000) as (driver, server):
        server.holdings.update({AUTHORITY: 1, GRID: 2})
        server.zeros[address] = 1
        cycle(driver, server, CHARGE)
        cycle(driver, server, BatteryCommand('limits', 1000, 0), 10)
        released(driver, server)
        assert (server.holdings[AUTHORITY], server.holdings[GRID]) == (1, 2)


@pytest.mark.parametrize('address', [AUTHORITY, GRID])
def test_a_switch_the_device_does_not_name_is_not_remembered(address):
    with controlled(0, 1000) as (driver, server):
        server.holdings[address] = 0xFFFF
        driver.read({}, NOW)
        assert refusal(driver, CHARGE) == 'invalid_response' and server.writes in ([], [ON])
        server.holdings[address] = 0
        assert cycle(driver, server, CHARGE, 10)[-4:] == [(GRID, 1), *start(80)]
        assert remembered(driver) == {'remote_mode': 0, 'grid_charging': 0}


def test_a_switch_shown_late_is_not_written_again():
    with controlled(0, 1000) as (driver, server):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        server.lag = 60
        for command in (HOLD, CHARGE):
            for _ in range(10):
                cycle(driver, server, command, 10)
        assert [item for item in reported if item[0] in ('remote_mode', 'grid_charging')] == [
            ('remote_mode', 1), ('grid_charging', 1)]


def test_a_display_that_already_shows_the_former_switches_does_not_replace_the_release():
    with controlled() as (driver, server):
        server.lag = 300
        cycle(driver, server, CHARGE)
        server.writes.clear()
        # What is shown may be from before the command: it proves nothing until it had time to change.
        assert released(driver, server) >= plugin.SETTLE_S - 10
        assert server.writes == [STOP, (GRID, 0), OFF]


def test_after_a_restart_a_late_display_does_not_replace_the_release_either():
    with controlled(3000, 500) as (driver, server):
        server.lag = 60
        cycle(driver, server, CHARGE)
        again = restarted(driver, server)
        cycle(again, server, BatteryCommand('limits', 1000, 5000))
        # Off is only what is shown, from before the charge.
        assert refusal(again, None) == 'readback_mismatch' and server.writes[-2:] == [(GRID, 0), OFF]
        released(again, server)
        assert (server.holdings[GRID], server.holdings[AUTHORITY]) == (0, 0)
        again.close()


@pytest.mark.parametrize('address', [AUTHORITY, GRID])
def test_right_after_a_restart_a_late_display_does_not_confirm_the_release(address):
    with controlled(0, 1000) as (driver, server):
        server.tick(plugin.SETTLE_S)
        server.lag = 300
        cycle(driver, server, CHARGE)
        server.tick(60)
        again = restarted(driver, server)
        server.ignored[address] = 1
        # Off is what it was before the command; the release was not carried out.
        assert refusal(again, None) == 'readback_mismatch'
        released(again, server)
        assert (server.holdings[AUTHORITY], server.holdings[GRID]) == (0, 0)
        again.close()


@pytest.mark.parametrize('authority,writes', [(0, [STOP, OFF]), (1, [STOP])])
def test_a_release_waits_for_a_late_display_without_writing_again(authority, writes):
    with controlled() as (driver, server):
        server.holdings[AUTHORITY] = authority
        cycle(driver, server, HOLD)
        server.tick(120)
        server.lag = 60
        server.writes.clear()
        assert released(driver, server, 10) > 0
        assert server.writes == writes and driver.limits_held is False


def test_what_the_user_switches_between_two_commands_is_kept():
    with controlled() as (driver, server):
        for own in ((0, 0), (1, 1), (0, 0), (1, 0), (0, 2)):
            server.holdings[AUTHORITY], server.holdings[GRID] = own
            cycle(driver, server, HOLD)
            cycle(driver, server, CHARGE, 10)
            assert server.battery == 4000
            driver.release({})
            assert (server.holdings[AUTHORITY], server.holdings[GRID]) == own
            server.tick(plugin.DAY_S)


def test_an_end_the_device_ignores_is_not_confirmed_by_what_was_shown_before():
    with controlled() as (driver, server):
        server.holdings[AUTHORITY], server.lag, server.ignored[REMOTE] = 1, 300, 0
        cycle(driver, server, HOLD)
        server.ignored[REMOTE] = 1
        assert refusal(driver, None) == 'readback_mismatch' and server.remote
        released(driver, server)
        assert not server.remote


def test_a_control_that_starts_after_the_release_is_noticed_with_the_next_command():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        cycle(driver, server, FREE, 10)
        cycle(driver, server, FREE, 10)
        driver.release({})
        for address, value in ((AUTHORITY, 1), (DURATION, 30), (POWER, 50), (REMOTE, 1)):
            server.write(address, value)
        driver.read({}, NOW)
        assert refusal(driver, HOLD) == 'forcible_foreign'


def test_a_late_display_does_not_delay_a_later_release():
    with controlled() as (driver, server):
        server.lag = 60
        cycle(driver, server, CHARGE)
        assert released(driver, server) > 0
        server.lag = 0
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, CHARGE)
        driver.release({})
        assert driver.limits_held is False


def test_a_release_that_writes_no_stored_switch_needs_no_room():
    with controlled() as (driver, server), patch.object(plugin, 'STORED_PER_DAY', 0):
        server.holdings[AUTHORITY] = 1
        cycle(driver, server, HOLD)
        driver.release({})
        assert server.writes == [*start(0), STOP] and driver.limits_held is False


@pytest.mark.parametrize('address', [REMOTE, GRID, AUTHORITY])
@pytest.mark.parametrize('ignored,lag', [(1, 0), (2, 0), (1, 60), (1, 300)])
@pytest.mark.parametrize('command', [CHARGE, FREE], ids=['charge', 'free'])
def test_a_release_the_device_acknowledges_without_following_is_written_again(address, command, ignored, lag):
    with controlled() as (driver, server):
        # So that a command would go on.
        server.holdings[AUTHORITY] = own = int(address == REMOTE)
        server.lag = lag
        cycle(driver, server, CHARGE)
        server.ignored[address] = ignored
        if command == FREE:
            cycle(driver, server, FREE)
        assert released(driver, server) > 0
        assert not server.remote and (server.holdings[GRID], server.holdings[AUTHORITY]) == (0, own)


@pytest.mark.parametrize('held', [True, None])
def test_a_release_that_is_complete_needs_no_device(held):
    with controlled() as (driver, server):
        # What is shown can no longer be from before a restart.
        server.tick(plugin.SETTLE_S)
        driver.limits_held = held
        for _ in range(2):
            cycle(driver, server, HOLD)
            driver.limits_held = held
            driver.release({})
            assert not server.remote
            functions = len(server.functions)
            driver.release({})
            assert len(server.functions) == functions


@pytest.mark.parametrize('held,command', [(False, HOLD), (False, FREE), (None, HOLD)])
def test_a_command_left_under_another_address_is_taken_over_and_released(held, command):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        again = restarted(driver, server, limits_held=held, held_settings={})
        cycle(again, server, command)
        assert again.limits_held is True and remembered(again) == {}
        again.release({})
        assert not server.remote and (server.holdings[GRID], server.holdings[AUTHORITY]) == (0, 0)
        again.close()


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_another_control_that_took_over_is_left_alone(restart):
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        for address, value in ((DURATION, 30), (POWER, 50), (REMOTE, 1)):
            server.write(address, value)
        server.tick(plugin.SETTLE_S)
        if restart:
            driver = restarted(driver, server)
            driver.read({}, NOW)
            assert refusal(driver, HOLD) == 'forcible_foreign'
        # Not even a power like one of its own makes it one of this plugin.
        server.write(POWER, 0)
        server.writes.clear()
        for _ in range(3):
            assert refusal(driver, None) == 'forcible_foreign' and server.remote and driver.limits_held is True
            driver.read({}, NOW)
            assert refusal(driver, HOLD) == 'forcible_foreign'
            server.tick(60)
        # Once it has ended, the switch is given back.
        server.holdings[REMOTE] = 0
        driver.release({})
        assert server.writes == [OFF] and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_another_control_with_the_same_duration_is_left_alone_until_it_has_ended(restart):
    with controlled() as (driver, server):
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, CHARGE)
        server.write(POWER, 33)
        assert refusal(driver, None) == 'forcible_foreign' and driver.limits_held is True
        # Its next power might be one of this plugin as well.
        server.write(POWER, 50)
        if restart:
            driver = restarted(driver, server)
        server.writes.clear()
        for _ in range(3):
            driver.read({}, NOW)
            assert refusal(driver, None) == refusal(driver, HOLD) == 'forcible_foreign'
            server.tick(60)
        assert not server.writes and driver.limits_held is True
        server.holdings[REMOTE] = 0
        # Its command has ended already; only the switches are given back.
        released(driver, server)
        assert server.writes == [(GRID, 0), OFF] and driver.limits_held is False
        driver.close()


def test_another_control_that_has_ended_is_forgotten_with_the_next_command():
    with controlled() as (driver, server):
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, CHARGE)
        server.write(POWER, 33)
        assert refusal(driver, None) == 'forcible_foreign'
        server.holdings[REMOTE] = 0
        cycle(driver, server, HOLD, 10)
        assert plugin.FOREIGN not in driver.held_settings
        cycle(driver, server, HOLD, plugin.RENEW_S)
        released(driver, server)
        assert not server.remote and server.holdings[AUTHORITY] == 0


def test_a_new_command_after_another_control_is_ended_by_the_release_although_it_is_shown_late():
    with controlled() as (driver, server):
        server.holdings[AUTHORITY] = 1
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, HOLD)
        server.write(POWER, 33)
        assert refusal(driver, CHARGE) == 'forcible_foreign'
        again = restarted(driver, server)
        server.write(REMOTE, 0)
        server.lag = 60
        cycle(again, server, HOLD, 60)
        assert server.remote
        released(again, server)
        assert not server.remote and server.holdings[AUTHORITY] == 1
        again.close()


def test_a_control_wrongly_taken_for_another_one_is_ended_by_the_release():
    with controlled() as (driver, server):
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, HOLD)
        server.holdings[POWER] = 33
        assert refusal(driver, None) == 'forcible_foreign'
        server.holdings[POWER] = 0
        released(driver, server)
        assert not server.remote and server.holdings[AUTHORITY] == 0


def test_with_another_control_nothing_is_left_open_where_nothing_was_switched():
    with controlled() as (driver, server):
        server.holdings[AUTHORITY] = 1
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, HOLD)
        server.write(POWER, 33)
        server.writes.clear()
        driver.release({})
        assert not server.writes and server.remote and driver.limits_held is False


@pytest.mark.parametrize('address,former', [(REMOTE, 0), (REMOTE, 1), (AUTHORITY, 0)])
def test_a_release_is_not_confirmed_by_a_gateway_that_answers_nothing(address, former):
    with controlled() as (driver, server):
        server.holdings[AUTHORITY] = former
        cycle(driver, server, HOLD)
        server.tick(plugin.SETTLE_S)
        server.ignored[address] = 1
        original = server.write

        def write(register, value):
            # From now on only zeros.
            server.zeros = dict.fromkeys((REMOTE, GRID, VERSION, AUTHORITY), 1000)
            return original(register, value)
        server.write = write
        for _ in range(3):
            assert refusal(driver, None) == 'invalid_response' and driver.limits_held is True
        server.zeros, server.write = {}, original
        released(driver, server)
        assert not server.remote and server.holdings[AUTHORITY] == former


def test_a_switch_that_shows_no_value_is_not_taken_for_one():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.tick(plugin.SETTLE_S)
        server.holdings[AUTHORITY] = 0xFFFF
        assert refusal(driver, HOLD) == 'invalid_response' and not driver.lost


def test_a_command_is_not_lost_because_a_gateway_answers_nothing():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.tick(plugin.SETTLE_S)
        server.zeros = dict.fromkeys((REMOTE, GRID, VERSION, AUTHORITY), 1000)
        for _ in range(2 * plugin.ATTEMPTS):
            driver.read({}, NOW)
            with pytest.raises(DeviceReadError):
                driver.apply(HOLD, {})
        assert not driver.lost and server.writes[-3:] == start(0)


def test_a_display_that_never_changes_causes_few_writes():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.lag = 10**6
        server.history.clear()
        server.writes.clear()
        for _ in range(30):
            assert refusal(driver, None) == 'readback_mismatch'
            server.tick(60)
        assert server.writes.count(OFF) == 1 + plugin.ATTEMPTS - 1 and driver.limits_held is True
        # Then it is only reported: the user may have changed the switch meanwhile. A command starts anew.
        server.lag = 0
        cycle(driver, server, HOLD)
        server.ignored[AUTHORITY] = 1
        released(driver, server)
        assert server.holdings[AUTHORITY] == 0


@pytest.mark.parametrize('address', [STATE, 9, VERSION, REMOTE])
def test_a_single_answer_of_zeros_changes_nothing(address):
    with controlled(0, 1000) as (driver, server):
        server.zeros[address] = 1
        for _ in range(3):
            try:
                cycle(driver, server, HOLD, 10)
            except DeviceReadError:
                assert address in (STATE, 9)
        for _ in range(3):
            server.zeros[address] = 1
            try:
                assert cycle(driver, server, HOLD, 120) == start(0)
            except DeviceReadError:
                assert address == STATE and cycle(driver, server, HOLD) == start(0)
            assert server.battery == 0


@pytest.mark.parametrize('address,missing', [
    (AUTHORITY, start(0)), (DURATION, start(0)), (POWER, start(0)), (REMOTE, start(0))])
def test_a_command_with_a_lost_answer_is_completed_by_the_next_one(address, missing):
    with controlled() as (driver, server):
        driver.read({}, NOW)
        server.refused[address] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        server.refused.clear()
        assert cycle(driver, server, HOLD) == missing and server.battery == 0
        server.refused[REMOTE] = 'lost'
        with pytest.raises(ModbusError):
            driver.release({})
        server.refused.clear()
        server.writes.clear()
        driver.release({})
        assert server.writes == [STOP, OFF]


def test_after_a_lost_answer_the_former_command_is_sent_again():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.refused[POWER] = 'lost'
        with pytest.raises(ModbusError):
            cycle(driver, server, CHARGE)
        server.refused.clear()
        assert cycle(driver, server, HOLD) == start(0) and server.battery == 0


def test_a_command_without_its_duration_is_sent_again():
    with controlled() as (driver, server):
        server.ignored[DURATION] = 1
        cycle(driver, server, HOLD)
        assert server.holdings[DURATION] == 0
        assert cycle(driver, server, HOLD, plugin.RENEW_S) == start(0)
        assert server.holdings[DURATION] == plugin.DURATION_MIN


# What the device refuses

def test_of_a_power_the_device_refuses_as_much_as_it_took_before_is_used():
    with controlled(0, 3000) as (driver, server):
        original, most = server.write, 10

        def write(address, value):
            return 3 if address == POWER and min(value, 65536 - value) > most else original(address, value)
        server.write = write
        command = BatteryCommand('limits', 5000, 1000)
        # Nothing yet, so rather no power than too much of it.
        assert cycle(driver, server, command)[-1] == (REMOTE, 1) and server.battery == 0
        assert driver.connection.diagnostics['failure'] is None
        cycle(driver, server, BatteryCommand('limits', 5000, 500), 10)
        assert cycle(driver, server, command, 10) == [] and server.battery == -500
        # A block in between is lifted at once.
        assert cycle(driver, server, HOLD, 10) == [(POWER, 0)]
        assert cycle(driver, server, command, 10) == [(POWER, -10)]
        most = 100
        assert cycle(driver, server, command, 10) == [(POWER, -20)] and server.battery == -1000
        # By now not even the former one is taken.
        most = 5
        cycle(driver, server, HOLD, 10)
        assert cycle(driver, server, command, 10) == [] and server.battery == 0
        # The power asked for in vain is not taken for that of something else.
        for _ in range(20):
            cycle(driver, server, command, 30)
        assert server.battery == 0


def test_a_power_the_device_refuses_is_asked_for_soon_and_then_less_often():
    with controlled(0, 3000) as (driver, server):
        command, original, asked, most = BatteryCommand('limits', 5000, 1000), server.write, [], 5

        def write(address, value):
            if address == POWER and value:
                asked.append(round(server.clock - begin))
                if 65536 - value > most:
                    return 3
            return original(address, value)
        server.write = write
        for _ in range(2):
            begin = server.clock
            asked.clear()
            while server.clock < begin + 400:
                cycle(driver, server, command, 10 - (server.clock - begin) % 10)
                assert server.battery == 0
            pauses = [later - earlier for earlier, later in zip(asked, asked[1:])]
            # Twice in the second round: what was taken before is refused by now as well.
            pauses = [round(pause, -1) for pause in pauses if pause > 2]
            assert pauses[:2] == [10, 10] and pauses == sorted(pauses) and {20, 30} < set(pauses)
            assert pauses[-1] in (60, 70)
            most = 100
            cycle(driver, server, command, plugin.REFUSED_MOST_S)
            assert server.battery == -1000
            cycle(driver, server, HOLD, 10)
            most = 5
        # Busy is no refusal: the same is sent again, not less.
        server.write = lambda address, value: 6 if address == POWER and value else original(address, value)
        server.tick(plugin.REFUSED_MOST_S)
        driver.read({}, NOW)
        assert refusal(driver, command) == 'rejected' and driver.taken[-1] == 1000
        server.write = original
        assert cycle(driver, server, command, 10)[-1] == (REMOTE, 1) and server.battery == -1000


def test_a_power_the_device_takes_does_not_shorten_the_pause_after_a_refusal():
    with controlled(0, 3000) as (driver, server):
        original, asked = server.write, []

        def write(address, value):
            if address == POWER and value and 65536 - value > 5:
                asked.append(server.clock)
                return 3
            return original(address, value)
        server.write = write
        for _ in range(60):
            cycle(driver, server, BatteryCommand('limits', 5000, 1000), 5)
            cycle(driver, server, BatteryCommand('limits', 5000, 200), 5)
        assert len(asked) <= 60 * 10 // plugin.REFUSED_MOST_S + 6


@pytest.mark.parametrize('minutes', [0, 30])
def test_a_command_whose_duration_the_device_did_not_take_is_still_an_own_one(minutes):
    for command in (HOLD, FREE, None):
        with controlled() as (driver, server):
            server.holdings[DURATION] = minutes
            server.ignored[DURATION] = 1
            cycle(driver, server, HOLD)
            assert server.holdings[DURATION] == minutes
            if command == HOLD:
                # Sent again with the next look at it.
                assert cycle(driver, server, HOLD, plugin.RENEW_S) == start(0)
                assert server.holdings[DURATION] == plugin.DURATION_MIN
            elif command == FREE:
                assert cycle(driver, server, FREE, 10) == [STOP]
                server.holdings[REMOTE] = 1
                assert cycle(driver, server, FREE, plugin.RENEW_S) == [STOP]
            else:
                driver.release({})
            assert server.remote == (command == HOLD)


@pytest.mark.parametrize('held', [True, False])
def test_a_shorter_duration_is_an_own_one_only_after_a_command(held):
    with controlled() as (driver, server):
        server.holdings.update({AUTHORITY: 1, REMOTE: 1, DURATION: 3, POWER: 40})
        again = restarted(driver, server, limits_held=held, held_settings={'remote_mode': 0} if held else {})
        again.read({}, NOW)
        if held:
            assert cycle(again, server, FREE) == [STOP]
        else:
            assert refusal(again, FREE) == 'forcible_foreign'
        again.close()


def test_a_device_that_does_not_even_rest_ends_control():
    with controlled() as (driver, server):
        server.refused[POWER] = 3
        driver.read({}, NOW)
        assert refusal(driver, HOLD) == 'rejected'


@pytest.mark.parametrize('address', [AUTHORITY, GRID, DURATION, POWER, REMOTE])
def test_a_grid_charge_the_device_refuses_at_any_step_does_not_end_control(address):
    with controlled() as (driver, server):
        driver.read({}, NOW)
        # Busy is no refusal: the same command is sent again.
        server.refused[address] = 6
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value)
        server.refused[address] = 3
        original = server.write
        server.write = lambda register, value: original(register, value) if value or register != REMOTE else None
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not driver.grid_charge_available and server.battery <= 0


# Whether the device can be controlled

@pytest.mark.parametrize('answer', [None, 0, 150, 'silent', 'timeout'])
def test_firmware_without_remote_control_is_only_read(answer):
    with controlled(version=answer if isinstance(answer, int) else None) as (driver, server):
        if isinstance(answer, str):
            server.errors[VERSION] = 'silent'
            if answer == 'timeout':
                driver.connection.setting = Mock(side_effect=TimeoutError)
            for _ in range(plugin.ATTEMPTS - 1):
                # It may as well be out of reach for a moment.
                with pytest.raises((ModbusError, TimeoutError)) as failure:
                    cycle(driver, server, FREE)
                assert brief_device_failure(failure.value)
        driver.read({}, NOW)
        assert refusal(driver, FREE) == 'remote_control_missing'
        driver.release({})
        assert not server.writes and driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('registers,reason', [
    ({AUTHORITY: 1, REMOTE: 1}, 'forcible_foreign'), ({REMOTE: 1}, None), ({PERIODS: 1}, 'storage_mode'),
    ({PRIORITY: 1}, 'storage_mode'), ({OUTSIDE: 2}, 'storage_mode'), ({VERSION: 202, OUTSIDE: 2}, None)])
def test_a_battery_driven_by_something_else_is_not_commanded(registers, reason):
    for command in (HOLD, CHARGE, FREE):
        with controlled() as (driver, server):
            server.holdings.update(registers)
            driver.read({}, NOW)
            if reason is None:
                driver.apply(command, {})
                continue
            assert refusal(driver, command) == reason
            driver.release({})
            assert not server.writes


@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_another_control_is_noticed_before_a_command_starts(command, lag):
    with controlled(0, 500) as (driver, server):
        server.lag = lag
        for _ in range(3):
            assert cycle(driver, server, FREE, 10) == []
        for address, value in ((AUTHORITY, 1), (DURATION, 30), (POWER, 65536 - 50), (REMOTE, 1)):
            server.write(address, value)
        server.tick(max(1, lag))
        driver.read({}, NOW)
        server.writes.clear()
        assert refusal(driver, command) == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('change', [{POWER: 50}, {DURATION: 30, POWER: 0}, {DURATION: 30, POWER: 80}],
                         ids=['power', 'its rest', 'the same power'])
def test_another_control_that_takes_over_is_noticed_before_the_next_write(change, lag):
    with controlled(0, 500) as (driver, server):
        server.lag = lag
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, HOLD)
        cycle(driver, server, CHARGE, 10)
        for address, value in {**change, REMOTE: 1}.items():
            server.write(address, value)
        server.tick(max(1, lag))
        driver.read({}, NOW)
        server.writes.clear()
        assert refusal(driver, BatteryCommand('grid_charge', 3000)) == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('address', [DURATION, POWER, REMOTE])
def test_a_command_that_is_never_carried_out_is_not_blamed_on_another_control(address):
    with controlled(0, 3000) as (driver, server):
        # What was there before the command is still shown after it.
        server.holdings.update({DURATION: 30, POWER: 65536 - 60})
        server.tick(plugin.SETTLE_S)
        server.ignored[address] = 10**6
        begin, reasons = server.clock, []
        while not reasons and server.clock < begin + plugin.LOST_S:
            try:
                cycle(driver, server, HOLD, 60)
            except ModbusError as error:
                reasons.append(error.reason)
            # The battery does what it should anyway.
            server.forced = 0
        assert reasons == ['readback_mismatch']


def test_a_late_display_of_the_last_command_is_not_ended_over_and_over():
    with controlled(0, 1000) as (driver, server):
        server.lag = 300
        for _ in range(30):
            cycle(driver, server, HOLD, 10)
        writes = [item for _ in range(30) for item in cycle(driver, server, FREE, 10)]
        assert set(writes) == {STOP} and len(writes) <= 1 + 300 // plugin.RENEW_S


def test_a_release_is_confirmed_as_soon_as_the_display_has_caught_up():
    with controlled(0, 1000) as (driver, server):
        server.holdings[AUTHORITY], server.lag = 1, 60
        cycle(driver, server, HOLD)
        server.tick(40)
        # Off is what was shown before; then the command is shown, and then its end.
        assert refusal(driver, None) == 'readback_mismatch'
        assert 50 <= released(driver, server) < 90


def test_another_control_is_noticed_while_nothing_is_limited():
    with controlled(3000, 1000) as (driver, server):
        cycle(driver, server, HOLD)
        server.holdings.update({AUTHORITY: 1, REMOTE: 1})
        cycle(driver, server, HOLD, 60)
        server.tick(60)
        assert refusal(driver, HOLD) == 'forcible_foreign'


def test_a_command_that_comes_back_after_its_end_is_ended_only_a_few_times():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        cycle(driver, server, FREE)
        ended, reasons = server.clock, set()
        for _ in range(plugin.LOST_S // plugin.RENEW_S):
            server.holdings[REMOTE] = 1
            try:
                assert cycle(driver, server, FREE, plugin.RENEW_S) == [STOP]
            except ModbusError as error:
                reasons.add(error.reason)
                break
        # At first it may only be shown late.
        assert reasons == {'readback_mismatch'} and plugin.SETTLE_S < server.clock - ended < plugin.LOST_S


def test_another_control_is_noticed_at_once_after_the_end_of_a_command():
    with controlled() as (driver, server):
        server.lag = 60
        cycle(driver, server, CHARGE)
        cycle(driver, server, CHARGE, 120)
        for _ in range(3):
            assert cycle(driver, server, FREE, 10) in ([STOP], [])
        server.lag = 0
        for address, value in ((DURATION, 30), (POWER, 50), (REMOTE, 1)):
            server.write(address, value)
        server.tick(10)
        driver.read({}, NOW)
        assert refusal(driver, FREE) == 'forcible_foreign'


@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
@pytest.mark.parametrize('address,value,reason', [
    (POWER, 77, 'readback_mismatch'), (REMOTE, 0, 'readback_mismatch'), (AUTHORITY, 0, 'readback_mismatch')])
def test_a_command_the_device_does_not_keep_is_not_repeated_forever(address, value, reason, command):
    with controlled() as (driver, server):
        # A device that restarts goes back to what it had before the command.
        server.holdings[POWER] = 77
        cycle(driver, server, command)
        power = server.battery
        def settle():
            # Until nothing can be shown late any more.
            for _ in range(plugin.SETTLE_S // plugin.RENEW_S):
                assert cycle(driver, server, command, plugin.RENEW_S) == start(server.percent)
        for _ in range(plugin.ATTEMPTS - 1):
            settle()
            server.holdings[address] = value
            assert start(server.percent if address != POWER else power // 50)[1] in cycle(driver, server, command, 120)
            assert server.battery == power
        settle()
        server.holdings[address] = value
        server.tick(120)
        driver.read({}, NOW)
        assert refusal(driver, command) == reason
        # Hours apart, the same happens now and then: a gateway that restarts at night.
        for _ in range(plugin.ATTEMPTS):
            server.tick(plugin.LOST_S)
            server.holdings[address] = value
            cycle(driver, server, command)
            assert server.battery == power


def test_remote_control_that_is_switched_off_again_and_again_ends_control_within_the_writes_of_a_day():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        for _ in range(plugin.STORED_PER_DAY - 1):
            server.tick(plugin.LOST_S)
            server.holdings[AUTHORITY] = 0
            assert cycle(driver, server, HOLD) == [ON, *start(0)]
        server.tick(plugin.LOST_S)
        server.holdings[AUTHORITY] = 0
        driver.read({}, NOW)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'readback_mismatch' and not server.writes


@pytest.mark.parametrize('minutes,reasons', [(10, []), (70, ['forcible_foreign'])])
def test_a_power_of_this_plugin_is_known_for_an_hour(minutes, reasons):
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, BatteryCommand('grid_charge', 1000))
        for _ in range(minutes):
            cycle(driver, server, CHARGE, 60)
        # A device that restarts may go back to it; later on it is that of another control.
        server.write(POWER, 20)
        server.tick(plugin.RENEW_S)
        driver.read({}, NOW)
        assert reasons == ([refusal(driver, CHARGE)] if reasons else [])
        if not reasons:
            cycle(driver, server, CHARGE)
            assert server.battery == 4000


def test_a_switch_the_user_changes_between_two_commands_is_noticed():
    with controlled(3000, 500) as (driver, server):
        limit = BatteryCommand('limits', 1000, 5000)
        assert cycle(driver, server, limit) == [ON, *start(20)]
        assert cycle(driver, server, FREE, 10) == [STOP]
        server.holdings[GRID] = 1
        # Without looking again, the grid would charge the battery when a cloud comes.
        assert cycle(driver, server, limit, 10) == [(GRID, 0), *start(20)]
        released(driver, server)
        assert (server.holdings[AUTHORITY], server.holdings[GRID]) == (0, 1)


def test_an_earlier_power_that_comes_back_is_replaced_only_a_few_times():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        cycle(driver, server, CHARGE)
        # Until it can no longer be shown late.
        for _ in range(plugin.SETTLE_S // plugin.RENEW_S):
            cycle(driver, server, CHARGE, plugin.RENEW_S)
        for _ in range(plugin.ATTEMPTS - 1):
            server.tick(plugin.RENEW_S)
            server.holdings[POWER] = 0
            assert cycle(driver, server, CHARGE) == start(80)
        server.tick(plugin.RENEW_S)
        server.holdings[POWER] = 0
        driver.read({}, NOW)
        assert refusal(driver, CHARGE) == 'readback_mismatch'


def test_grid_charging_switched_off_by_something_else_is_switched_on_again():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        server.holdings[GRID] = 0
        assert cycle(driver, server, CHARGE, 120) == [(GRID, 1), *start(80)]


@pytest.mark.parametrize('command,power', [
    (HOLD, -3000), (BatteryCommand('limits', 1000, 0), 3000), (BatteryCommand('limits', 5000, 1000), -3000)])
def test_a_command_without_effect_is_reported(command, power):
    with controlled(4000 if power > 0 else 0, 500) as (driver, server):
        if power < 0:
            server.at(0, 3000)
        cycle(driver, server, command)
        server.forced = power
        begin = server.clock
        with pytest.raises(ModbusError) as failure:
            while server.clock < begin + 900:
                cycle(driver, server, command, 10)
        assert failure.value.reason == 'readback_mismatch'
        # The device may have acknowledged something without doing it: all is sent again, but not forever.
        assert plugin.EFFECT_S <= (server.clock - begin) / plugin.ATTEMPTS <= plugin.EFFECT_S + 30
        # Taken over again, the command gets its time again.
        driver.release({})
        cycle(driver, server, command)


@pytest.mark.parametrize('level,power', [(97, -900), (97, -400), (101, 0)],
                         ids=['nearly full', 'nearly full, a little', 'level not known'])
def test_a_charge_from_the_grid_that_does_not_happen_is_noticed_at_any_level(level, power):
    with controlled(0, 1000) as (driver, server):
        server.inputs[LEVEL], server.forced = level, power
        assert stuck(driver, server) <= plugin.START_S + 40 and not driver.grid_charge_available


def test_a_battery_that_charges_instead_of_supplying_the_house_is_noticed():
    with controlled(0, 4000) as (driver, server):
        command = BatteryCommand('limits', 5000, 3000)
        cycle(driver, server, command)
        server.forced = 500
        with pytest.raises(ModbusError) as failure:
            for _ in range(100):
                cycle(driver, server, command, 10)
        assert failure.value.reason == 'readback_mismatch'


def test_a_charge_gets_its_own_time_to_take_effect():
    with controlled(0, 3000) as (driver, server):
        cycle(driver, server, HOLD)
        server.forced = -3000
        for command in (HOLD, CHARGE):
            begin = server.clock
            while server.clock < begin + plugin.EFFECT_S - 30:
                cycle(driver, server, command, 10)
        with pytest.raises(GridChargeUnavailable):
            for _ in range(6):
                cycle(driver, server, CHARGE, 10)


@pytest.mark.parametrize('lag', [0, 300])
@pytest.mark.parametrize('address', [AUTHORITY, DURATION, POWER, REMOTE])
def test_a_command_the_device_acknowledges_without_following_is_sent_again_soon(address, lag):
    with controlled(0, 3000) as (driver, server):
        server.holdings[POWER] = 50
        server.lag, server.ignored[address] = lag, 1
        begin = server.clock
        while server.clock < begin + plugin.EFFECT_S + 25 + min(lag, 60):
            cycle(driver, server, HOLD, 10)
        assert server.battery == 0 and server.until is not None


@pytest.mark.parametrize('share,ends', [(1.15, False), (1.3, True)])
def test_powers_named_a_little_too_small_are_tolerated(share, ends):
    with controlled(0, 5000) as (driver, server):
        server.rated = (5000 * share, 5000 * share)
        command, reasons = BatteryCommand('limits', 5000, 3000), []
        for _ in range(60):
            try:
                cycle(driver, server, command, 10)
            except ModbusError as error:
                reasons.append(error.reason)
        assert bool(reasons) == ends and set(reasons) <= {'readback_mismatch'}


def test_in_backup_operation_the_inverter_alone_supplies_the_house():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.inputs[STATE] = 8
        assert cycle(driver, server, HOLD, 10) == [STOP]
        assert cycle(driver, server, HOLD, 10) == []


@pytest.mark.parametrize('registers,meter,command', [
    ({}, False, HOLD), ({LEVEL: 0, VOLTAGE: 0}, True, HOLD),
    ({LEVEL: 0, VOLTAGE: 0}, False, BatteryCommand('limits', 5000, 2000, net_demand_w=1000))],
    ids=['meter', 'battery', 'battery in a group'])
def test_without_a_meter_or_a_battery_nothing_is_commanded(registers, meter, command):
    with controlled(meter=meter) as (driver, server):
        server.inputs.update(registers)
        driver.read({}, NOW)
        assert refusal(driver, command) == 'telemetry_missing' and not server.writes


def test_measurements_of_this_cycle_are_used_and_older_ones_read_again():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        cycle(driver, server, HOLD, 10)
        server.functions.clear()
        cycle(driver, server, HOLD, 10)
        assert server.functions == [4, 4]
        server.tick(10)
        driver.apply(HOLD, {})
        assert server.functions == [4, 4, 4]


def test_every_write_is_reported_with_its_name_and_only_two_are_stored():
    with controlled() as (driver, server):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        cycle(driver, server, BatteryCommand('limits', 5000, 500))
        cycle(driver, server, CHARGE)
        driver.release({})
        assert reported == [
            ('remote_mode', 1), ('rate_timeout', 6), ('power_setpoint', '-10 %'), ('power_setpoint_active', 1),
            ('grid_charging', 1), ('power_setpoint', '80 %'), ('power_setpoint_active', 0), ('grid_charging', 0),
            ('remote_mode', 0)]
        assert {name for name, _ in reported} - driver.write_durability.volatile == {'remote_mode', 'grid_charging'}


# Everything together

@pytest.mark.parametrize('seed', range(24))
def test_after_the_release_the_battery_supplies_the_house_whatever_happened_before(seed):
    chance = Random(seed)
    with controlled(0, 2000) as (driver, server):
        own = {AUTHORITY: chance.choice((0, 0, 1)), GRID: chance.choice((0, 0, 1, 2))}
        server.holdings.update(own)
        server.lag = chance.choice((0, 0, 8, 60, 300))
        for _ in range(60):
            server.at(chance.choice((0, 3000, 9000)), chance.choice((500, 2000, 8000)))
            address = chance.choice((AUTHORITY, GRID, DURATION, POWER, REMOTE))
            server.refused = {address: chance.choice((3, 6, 'lost'))} if chance.random() < .2 else {}
            server.ignored = {address: 1} if chance.random() < .1 else {}
            server.zeros = {chance.choice((STATE, 9, VERSION, REMOTE)): 1} if chance.random() < .1 else {}
            if chance.random() < .1:
                driver = restarted(driver, server)
            charge, discharge = chance.choice((0, 500, 2000, 5000)), chance.choice((0, 500, 2000, 5000))
            command = chance.choice((HOLD, CHARGE, FREE, BatteryCommand('limits', charge, discharge), None))
            server.tick(chance.choice((10, 60, 120, 600)))
            try:
                driver.read({}, NOW)
                driver.release({}) if command is None else driver.apply(command, {})
            except (OSError, ValueError):
                pass
        server.refused, server.ignored, server.zeros = {}, {}, {}
        server.at(0, 2000)
        server.tick(10)
        released(driver, server, 600)
        assert not server.remote and server.battery == -2000 and driver.limits_held is False
        assert {address: server.holdings[address] for address in own} == own
        driver.close()


def test_closing_the_driver_closes_its_connection():
    with controlled() as (driver, server):
        driver.read({}, NOW)
        assert driver.client._connection is not None
        driver.close()
        assert driver.client._connection is None
