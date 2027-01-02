"""Growatt SPH inverters: register profile and control over a local Modbus TCP emulator."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from random import Random
from threading import Thread
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control import controller
from custom_components.eos_energiezentrale.energy.control.controller import GRID_CHARGE, Controller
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

from helpers.common import NOW, instruction, temporary_project_directory
from helpers.controller import ControllerCase, operate, state
from helpers.growatt_modbus import (
    AUTHORITY, DEVICE_CODE, DURATION, GRID, LEVEL, OUTSIDE, PERIODS, POWER, PRIORITY, REMOTE, STATE, VERSION, VOLTAGE,
    Device, Request, controlled, growatt, serial, words,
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
    (5, 'grid'), (6, 'grid'), (7, 'backup'), (8, 'backup'), (0xFFFF, 'unknown'),
    *((state, None) for state in (0, 1, 2, 3, 4, 9))])
def test_only_a_state_that_says_so_tells_whether_there_is_a_grid(state, supply):
    with growatt() as (driver, server):
        server.inputs[STATE] = state
        assert driver.read({}, NOW).power_supply == (
            supply and PowerSupplyReading(supply, None if supply == 'unknown' else NOW))


@pytest.mark.parametrize('gap', [60, 600])
@pytest.mark.parametrize('state,refreshed', [(0, True), *((state, False) for state in (1, 2, 3, 4, 9))])
def test_a_state_that_may_hide_a_lost_grid_does_not_prolong_the_last_report(state, refreshed, gap):
    later = NOW + timedelta(seconds=gap)
    with growatt() as (driver, server):
        driver.read({}, NOW)
        server.inputs[STATE] = state
        # A report older than two minutes is none any more, and only a state that says so brings a new one.
        expected = PowerSupplyReading('grid', later if refreshed else NOW)
        assert driver.read({}, later).power_supply == (
            expected if gap < 120 else PowerSupplyReading('unknown', None))


def test_a_grid_report_that_has_expired_does_not_come_back_with_a_waiting_inverter():
    with growatt() as (driver, server):
        def supply(state, seconds):
            server.inputs[STATE] = state
            return driver.read({}, NOW + timedelta(seconds=seconds)).power_supply.mode
        assert [supply(5, 0), supply(0, 110), supply(1, 200), supply(1, 240), supply(0, 250), supply(0, 260)] == [
            'grid', 'grid', 'grid', 'unknown', 'unknown', 'unknown']
        assert [supply(5, 270), supply(0, 280)] == ['grid', 'grid']


def test_a_grid_report_from_before_the_first_reading_has_no_time():
    with controlled() as (driver, server):
        driver.apply(HOLD, {})
        server.inputs[STATE] = 0
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('unknown', None)
        server.inputs[STATE] = 5
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


def test_without_a_working_mode_no_command_is_sent_but_the_release_goes_on():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.inputs[STATE] = 0xFFFF
        server.writes.clear()
        for command in (CHARGE, HOLD, FREE):
            server.tick(plugin.FRESH_S + 1)
            assert refusal(driver, command) == 'invalid_response' and not server.writes
        released(driver, server)
        assert not server.remote and driver.limits_held is False


@pytest.mark.parametrize('plant,options,claimed', [
    ((3000, 2000, 500), {}, True), ((0, -700, 1700), {}, True), ((9000, 0, 200), {}, True),
    # Nothing flows through the meter, or there is none.
    ((3000, 2500, 500), {}, None), ((0, -500, 500), {'meter': False}, None),
    ((3000, 2000, 500), {'grid_meter_enabled': False}, None)])
def test_the_setup_learns_whether_the_inverter_measures_the_grid(plant, options, claimed):
    with growatt(*plant, **options) as (driver, server):
        plate = driver.nameplate()
        assert (plate.hybrid, plate.grid_meter) == (True, claimed) and driver.client._connection is None
        assert plate.capacity_wh is plate.charge_w is plate.discharge_w is None and not server.writes


@pytest.mark.parametrize('error,claimed', [(-900, None), (-250, True), (250, True), (900, None)])
def test_a_meter_that_does_not_fit_the_house_is_not_claimed(error, claimed):
    with growatt(1000, 0, 500) as (driver, server):
        server.inputs[1037], server.inputs[1038] = words(1000 + error)
        server.inputs[1029], server.inputs[1030] = words(0)
        server.inputs[1021], server.inputs[1022] = words(10)
        assert driver.nameplate().grid_meter is claimed


def test_a_setup_without_an_answer_leaves_no_connection_open():
    with growatt() as (driver, server):
        server.errors[STATE] = 4
        with pytest.raises(ModbusError):
            driver.nameplate()
        assert driver.client._connection is None


def test_backup_pauses_the_control_although_a_measurement_fails():
    with temporary_project_directory() as directory, controlled() as (driver, server):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        clock = iter(range(1, 10))

        def paused(state):
            server.inputs[STATE] = state
            app.tick(NOW, next(clock))
            return app.backup_paused
        assert not paused(5)
        # The PV power is read after the state.
        server.errors[1] = 4
        assert paused(8)
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', 1)]
        del server.errors[1]
        assert not paused(5)
        server.errors[1] = 4
        assert not paused(5)


def test_backup_power_noticed_right_before_a_command_is_not_forgotten():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.inputs[STATE] = 8
        server.tick(plugin.FRESH_S + 1)
        server.writes.clear()
        driver.apply(CHARGE, {})
        assert server.writes == [STOP]
        for state in (0, 1):
            server.inputs[STATE] = state
            assert cycle(driver, server, CHARGE) == []
            assert driver.connection.supply == PowerSupplyReading('backup', NOW)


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
        server.inputs[STATE] = 8
        driver.read({}, NOW)
        for state in (0, 1):
            server.inputs[STATE] = state
            assert driver.read({}, later).power_supply == PowerSupplyReading('backup', NOW)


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


class AnyStart:
    """The duration of a start: the one of the two that the device has not shown before."""

    def __eq__(self, minutes):
        return minutes in plugin.START_MIN


def start(percent):
    """All of a command as it is sent first: the battery rests until remote control runs."""
    return [(POWER, 0), (DURATION, AnyStart()), (REMOTE, 1), *([(POWER, percent)] if percent else [])]


RENEWAL = [(DURATION, plugin.DURATION_MIN), (REMOTE, 1)]


def cycle(driver, server, command, seconds=0):
    """One cycle of control; returns what it wrote."""
    server.tick(seconds)
    server.writes.clear()
    driver.read({}, NOW)
    driver.apply(command, {})
    server.regulate()
    return list(server.writes)


def tried(driver, server, command, seconds=10):
    """One cycle of control; False while the gateway is behind and the device therefore gets no command."""
    try:
        cycle(driver, server, command, seconds)
    except DeviceReadError as error:
        assert error.reason == 'readback_mismatch' and brief_device_failure(error)
    return driver.minutes is None


def started(driver, server, command, seconds=10):
    """Let control try until the command runs; how long that took."""
    begin = server.clock
    while not tried(driver, server, command, seconds):
        # The power and the duration are waited for one after the other.
        assert server.clock - begin < 2 * plugin.SETTLE_S
    return server.clock - begin


def tried_or_failed(driver, server, command, seconds=10):
    """One cycle of control, whatever comes of it."""
    try:
        cycle(driver, server, command, seconds)
    except ModbusError as error:
        assert brief_device_failure(error)
        server.regulate()


def battery_after_each_write(server):
    """The battery power that follows from every single write, in a list that grows."""
    powers, write = [], server.write

    def noted(address, value):
        code = write(address, value)
        server.regulate()
        powers.append(server.battery)
        return code
    server.write = noted
    return powers


def quiet(handle):
    """The connection closes without an answer, as that of a gateway that restarts."""
    def closing(self):
        try:
            handle(self)
        except ConnectionError:
            pass
    return closing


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
    ({'battery_max_charge_w': None}, 'battery_max_charge_w'),
    ({'battery_max_discharge_w': None}, 'battery_max_discharge_w'),
    ({'battery_max_charge_w': 5}, 'battery_max_charge_w'),
    ({'battery_max_discharge_w': 60000}, 'battery_max_discharge_w')])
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
        assert cycle(driver, server, limit, plugin.RENEW_S) == [*RENEWAL, (POWER, 17)]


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
            if tried(driver, server, BatteryCommand('limits', limit, 0)):
                assert server.remote and server.battery == limit
            else:
                # Only the first command waits until the device shows when it ends.
                assert not server.remote and number * 10 <= lag


def test_each_direction_has_its_own_greatest_power():
    with controlled(0, 2000, battery_max_discharge_w=2500) as (driver, server):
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
            assert cycle(driver, server, HOLD, 120) == RENEWAL
        # One of the slowest control cycles is missed.
        server.tick(240)
        assert server.battery == 0
        server.tick(420)
        assert server.battery == -1000 and server.holdings[REMOTE] == 1
        # Home Assistant is back.
        assert cycle(driver, server, HOLD) == start(0) and server.battery == 0


# Charging from the grid

def test_a_charge_from_the_grid_switches_it_on_once_and_a_limit_never_draws_from_it():
    with controlled(0, 500) as (driver, server):
        assert cycle(driver, server, CHARGE) == [ON, *start(0), (GRID, 1), (POWER, 80)] and server.battery == 4000
        assert cycle(driver, server, HOLD, 10) == [(POWER, 0)] and server.battery == 0
        assert cycle(driver, server, CHARGE, 10) == [(POWER, 80)] and server.battery == 4000
        # Full power in both directions ends the charge at once.
        assert cycle(driver, server, FREE, 10) == [STOP] and server.battery == -500
        server.at(3000, 500)
        # The switch comes before the power, so a cloud does not make the grid charge the battery.
        assert cycle(driver, server, BatteryCommand('limits', 1000, 5000), 10) == [*start(0), (GRID, 0), (POWER, 20)]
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
            # At rest already, before control asks for just that.
            assert server.writes == [(POWER, 0)] and not driver.grid_charge_available and server.battery == 0
            assert cycle(driver, server, HOLD) == []
            server.tick(plugin.RETRY_S)
            if attempt < plugin.ATTEMPTS:
                # It works now and then.
                server.takes = 5000
                cycle(driver, server, CHARGE)
                cycle(driver, server, CHARGE, 10)
                cycle(driver, server, HOLD)
        # An empty battery in standby may take nothing for hours: it is asked again now and then.
        for _ in range(2):
            server.tick(plugin.LATE_S - plugin.RETRY_S - 60)
            assert not driver.grid_charge_available
            server.tick(60)
            assert driver.grid_charge_available and stuck(driver, server)
            server.tick(plugin.RETRY_S)
            assert not driver.grid_charge_available
        server.tick(plugin.LATE_S)
        server.takes = 5000
        cycle(driver, server, CHARGE)
        cycle(driver, server, CHARGE, 10)
        assert server.battery == 4000
        # Once it has worked, the next failure is the first one again.
        server.takes = 0
        assert stuck(driver, server)
        server.tick(plugin.RETRY_S)
        assert driver.grid_charge_available


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled(0, 500) as (driver, server):
        server.inputs[LEVEL], server.takes = 96, 50
        for _ in range(60):
            cycle(driver, server, CHARGE, 10)


@pytest.mark.parametrize('watts', [100, 250, 300])
def test_a_small_charge_that_does_not_happen_is_held_but_does_not_rule_out_a_greater_one(watts):
    with controlled(0, 500) as (driver, server):
        small, failed = BatteryCommand('grid_charge', watts), 0
        # Half of it may be the inaccuracy of the inverter.
        server.takes = watts // 2
        for _ in range(60):
            cycle(driver, server, small, 10)
        server.takes = 0
        for _ in range(3 * plugin.RETRY_S // 10):
            try:
                cycle(driver, server, small, 10)
            except GridChargeUnavailable:
                failed += 1
                cycle(driver, server, HOLD)
                assert server.battery == 0
        assert failed > plugin.ATTEMPTS
        server.takes = 5000
        server.tick(plugin.RETRY_S)
        cycle(driver, server, CHARGE)
        assert server.battery == 4000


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
        assert cycle(driver, server, BatteryCommand('limits', 1000, 0)) == [*start(0), (GRID, 0), (POWER, 20)]
        server.writes.clear()
        driver.release({})
        assert server.writes == [STOP, (GRID, 2)]


def restarted(driver, server, **known):
    again = BATTERY_DRIVERS['growatt_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True,
        'battery_max_charge_w': 5000, 'battery_max_discharge_w': 5000})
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
        started(driver, server, CHARGE)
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
        driver.connection.identified_at -= modbus_device.IDENTITY_RECHECK_S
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


def test_a_device_without_a_serial_number_may_be_without_remote_control_as_well():
    with controlled(version=0) as (driver, server):
        server.holdings.update(serial(''))
        driver.read({}, NOW)
        assert refusal(driver, HOLD) == 'remote_control_missing' and not server.writes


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
                started(driver, server, command)
                for _ in range(20):
                    cycle(driver, server, command, 10)
                assert server.battery == power
                assert driver.held_settings['remote_mode'] == 0
            # Released, but taken back at once: the switches of the user stay known.
            try:
                driver.release({})
            except ModbusError:
                assert remembered(driver) == {'remote_mode': 0, 'grid_charging': 0}
                started(driver, server, HOLD)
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
            if tried(driver, server, BatteryCommand('grid_charge', power), 30):
                assert server.battery == power
            else:
                assert lag and server.battery in (-1000, 0)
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
        assert cycle(driver, server, CHARGE, 10)[-5:] == [*start(0), (GRID, 1), (POWER, 80)]
        assert remembered(driver) == {'remote_mode': 0, 'grid_charging': 0}


def test_a_switch_shown_late_is_not_written_again():
    with controlled(0, 1000) as (driver, server):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        server.lag = 60
        for command in (HOLD, CHARGE):
            for _ in range(10):
                tried(driver, server, command)
        assert server.battery == 4000
        assert [item for item in reported if item[0] in ('remote_mode', 'grid_charging')] == [
            ('remote_mode', 1), ('grid_charging', 1)]


def test_a_display_that_already_shows_the_former_switches_does_not_replace_the_release():
    with controlled() as (driver, server):
        server.lag = 300
        started(driver, server, CHARGE)
        server.writes.clear()
        # What is shown may be from before the command: it proves nothing until it had time to change.
        assert released(driver, server) >= plugin.SETTLE_S - 10
        assert server.writes == [STOP, (GRID, 0), OFF]


def test_after_a_restart_a_late_display_does_not_replace_the_release_either():
    with controlled(3000, 500) as (driver, server):
        server.lag = 60
        started(driver, server, CHARGE)
        again = restarted(driver, server)
        started(again, server, BatteryCommand('limits', 1000, 5000))
        # Off is only what is shown, from before the charge.
        assert refusal(again, None) == 'readback_mismatch' and server.writes[-1] == STOP
        released(again, server)
        assert (server.holdings[GRID], server.holdings[AUTHORITY]) == (0, 0)
        again.close()


@pytest.mark.parametrize('address', [AUTHORITY, GRID])
def test_right_after_a_restart_a_late_display_does_not_confirm_the_release(address):
    with controlled(0, 1000) as (driver, server):
        # So that nothing has to be waited for.
        cycle(driver, server, HOLD)
        driver.release({})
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
        started(driver, server, HOLD)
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
        started(driver, server, CHARGE)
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
        started(driver, server, CHARGE)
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
        else:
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
        started(again, server, HOLD, 60)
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
        assert not driver.lost and server.writes == [ON, *start(0)]


def test_a_display_that_never_changes_causes_few_writes():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.lag = 10**6
        server.history.clear()
        server.writes.clear()
        for _ in range(30):
            assert refusal(driver, None) == 'readback_mismatch'
            server.tick(60)
        assert server.writes == plugin.ATTEMPTS * [STOP] and driver.limits_held is True
        # Then it is only reported: something else may keep it on. A command starts anew.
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
                assert cycle(driver, server, HOLD, 120) == RENEWAL
            except DeviceReadError:
                assert address == STATE and cycle(driver, server, HOLD) == RENEWAL
            assert server.battery == 0


@pytest.mark.parametrize('filler', [0, 0xFFFF])
@pytest.mark.parametrize('addresses', [(9,), (23,), (PRIORITY,), (OUTSIDE,), (VERSION,), (REMOTE,), (STATE,),
                                       (1, 9, 23, STATE, PRIORITY, DEVICE_CODE, VERSION, REMOTE, OUTSIDE)],
                         ids=['firmware', 'serial', 'priority', 'outside', 'version', 'command', 'state', 'all'])
def test_a_gateway_without_content_never_ends_control(addresses, filler):
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, HOLD)
        held = dict(driver.held_settings)
        server.zeros, server.filler = dict.fromkeys(addresses, 1000), filler
        for _ in range(3):
            # The gateway has restarted as well.
            driver.client.close()
            server.tick(modbus_device.IDENTITY_RECHECK_S + 1)
            for action in (lambda: driver.read({}, NOW), lambda: driver.apply(HOLD, {})):
                try:
                    action()
                except DeviceReadError as error:
                    assert error.reason == 'invalid_response'
                assert dict(driver.held_settings) == held
        # The release goes on where it needs nothing of that, and otherwise waits.
        try:
            driver.release({})
        except DeviceReadError as error:
            assert error.reason == 'invalid_response' and dict(driver.held_settings) == held
        server.zeros = {}
        server.tick(10)
        released(driver, server)
        assert not server.remote and server.holdings[AUTHORITY] == 0


def test_answers_of_zeros_do_not_let_a_pv_charge_draw_from_the_grid():
    with controlled(3000, 500) as (driver, server):
        server.holdings[GRID] = 2
        cycle(driver, server, BatteryCommand('limits', 0, 0))
        server.zeros[REMOTE] = 5
        for _ in range(6):
            server.at(3000, 500)
            try:
                cycle(driver, server, BatteryCommand('limits', 1000, 5000), 10)
            except DeviceReadError:
                pass
            server.at(0, 500)
            assert server.battery == 0
        server.at(3000, 500)
        cycle(driver, server, BatteryCommand('limits', 1000, 5000), 10)
        assert server.battery == 1000 and not driver.lost


def test_a_device_that_restarted_gets_the_command_anew():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        server.holdings.update({REMOTE: 0, DURATION: 0, POWER: 0})
        with pytest.raises(DeviceReadError):
            cycle(driver, server, CHARGE, plugin.RENEW_S)
        cycle(driver, server, CHARGE, 10)
        assert server.battery == 4000


@pytest.mark.parametrize('address,missing', [
    # Nothing is known to be sent yet, as after a restart: the end comes first.
    (AUTHORITY, [STOP, *start(0)]), (POWER, start(0)), (DURATION, start(0)[1:]), (REMOTE, start(0)[1:])])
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
        cycle(driver, server, CHARGE)
        server.refused[POWER] = 'lost'
        with pytest.raises(ModbusError):
            cycle(driver, server, BatteryCommand('grid_charge', 1000))
        server.refused.clear()
        assert cycle(driver, server, CHARGE) == [(POWER, 80)] and server.battery == 4000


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
        # The power asked for in vain is not taken for that of something else, however long it is.
        for _ in range(80):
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
        assert cycle(driver, server, command, 10) == [(POWER, -20)] and server.battery == -1000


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


def test_a_power_that_only_waited_for_the_switch_is_not_taken_for_one_the_device_took():
    with controlled(3000, 100) as (driver, server):
        original, limit = server.write, BatteryCommand('limits', 1000, 5000)
        server.write = lambda address, value: (
            3 if address == POWER and 10 < value < 32768 else original(address, value))
        cycle(driver, server, BatteryCommand('limits', 500, 5000))
        cycle(driver, server, limit, 10)
        assert server.battery == 500
        cycle(driver, server, BatteryCommand('grid_charge', 400), 10)
        assert server.holdings[GRID] == 1 and server.battery == 400
        server.tick(60)
        server.lag = 60
        cycle(driver, server, limit, 10)
        assert server.battery == 0
        for _ in range(12):
            cycle(driver, server, limit, 10)
        assert server.battery == 500


@pytest.mark.parametrize('minutes', [0, 30])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_no_command_starts_without_an_end(minutes, command):
    with controlled() as (driver, server):
        server.holdings.update({DURATION: minutes, POWER: 90})
        server.ignored[DURATION] = 2
        for _ in range(2):
            assert not tried(driver, server, command)
            assert (REMOTE, 1) not in server.writes and server.battery == -1000
        assert cycle(driver, server, command, 10)[:2] == start(0)[1:]
        # Home Assistant fails right after it.
        server.tick(plugin.START_MIN[-1] * 80)
        assert server.battery == -1000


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


# One order for every command: check, write, read back, switch on, watch, end

@pytest.mark.parametrize('error', [None, 6], ids=['carried out', 'busy'])
@pytest.mark.parametrize('ignored', [0, 1])
def test_a_command_left_in_the_device_does_not_start_with_the_other_switch(error, ignored):
    with controlled(grid_charge_supported=False) as (driver, server):
        server.holdings.update({REMOTE: 1, POWER: 90, DURATION: 30, GRID: 1})
        server.ignored[REMOTE], server.refused = ignored, {DURATION: error} if error else {}
        reached, original = [], server.write

        def write(address, value):
            code = original(address, value)
            reached.append(server.battery)
            return code
        server.write = write
        for _ in range(3):
            driver.read({}, NOW)
            try:
                driver.apply(HOLD, {})
            except (ModbusError, DeviceReadError) as failure:
                assert brief_device_failure(failure)
            server.tick(10)
        assert max(reached) <= 0 and server.remote == (error is None)


def test_a_charge_from_pv_waits_until_charging_from_the_grid_is_shown_as_off():
    with controlled(3000, 500, grid_charge_supported=False) as (driver, server):
        server.holdings[GRID], server.ignored[GRID] = 1, 1
        limit, powers = BatteryCommand('limits', 1000, 5000), set()
        while server.clock < 1000 + 2 * plugin.SETTLE_S:
            server.at(3000, 500)
            cycle(driver, server, limit, 10)
            powers.add(server.battery)
            # A cloud: nothing may come from the grid.
            server.at(0, 500)
            assert server.battery == 0
        # The switch is written once more after it had time to be shown.
        assert powers == {0, 1000} and server.holdings[GRID] == 0


def test_a_command_waits_a_moment_for_a_gateway_that_is_a_little_late():
    with controlled(0, 500) as (driver, server):
        server.holdings[DURATION] = 30
        server.lag = 1.5
        cycle(driver, server, HOLD)
        assert server.battery == 0


def test_after_a_restart_an_earlier_end_shown_late_does_not_confirm_the_release():
    with controlled(0, 500) as (driver, server):
        # The user has both switches on: only the command has to end.
        server.holdings.update({AUTHORITY: 1, GRID: 1})
        cycle(driver, server, CHARGE)
        server.tick(100)
        cycle(driver, server, FREE, 1)
        cycle(driver, server, CHARGE, 1)
        server.lag = 60
        again = restarted(driver, server)
        server.ignored[REMOTE] = 1
        released(again, server, 5)
        assert server.battery == -500 and again.limits_held is False
        again.close()


def test_a_charge_from_the_grid_rests_before_it_becomes_one_from_pv():
    with controlled(3000, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        server.refused[GRID] = 6
        driver.read({}, NOW)
        assert refusal(driver, BatteryCommand('limits', 1000, 5000)) == 'rejected' and server.battery == 0


def test_the_first_command_checks_the_device_only_once():
    with controlled(0, 500) as (driver, server):
        driver.read({}, NOW)
        begin = server.clock
        driver.apply(HOLD, {})
        assert server.clock - begin < 13


def test_after_half_a_renewal_the_command_starts_with_a_battery_at_rest_again():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        server.refused[DURATION] = 6
        with pytest.raises(ModbusError):
            cycle(driver, server, CHARGE, plugin.RENEW_S)
        server.refused.clear()
        assert cycle(driver, server, CHARGE, 10) == start(80)


def test_a_start_whose_answer_is_lost_is_ended_by_the_release_at_once():
    with controlled(0, 500) as (driver, server):
        # The user has the switch on: only the command has to end.
        server.holdings[AUTHORITY] = 1
        cycle(driver, server, HOLD)
        cycle(driver, server, FREE, 10)
        server.refused[REMOTE] = 'lost'
        with pytest.raises(ModbusError):
            cycle(driver, server, HOLD, 10)
        assert server.remote
        server.refused.clear()
        driver.release({})
        assert not server.remote and driver.limits_held is False


def test_a_start_whose_answer_is_lost_is_not_taken_for_a_command_the_device_does_not_end():
    with controlled(0, 500) as (driver, server):
        for _ in range(plugin.ATTEMPTS + 1):
            server.refused[REMOTE] = 'lost'
            with pytest.raises(ModbusError):
                cycle(driver, server, HOLD, 10)
            server.refused.clear()
            cycle(driver, server, FREE, 10)
            assert not server.remote and not driver.lost


@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_an_inverter_exchanged_between_two_renewals_is_noticed_with_the_next_one(command):
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, command)
        server.holdings.update({**serial('XYZ7654321'), GRID: 2, REMOTE: 0, AUTHORITY: 0, DURATION: 0, POWER: 0})
        # What was measured is about the former one: it has to be read first.
        server.tick(plugin.RENEW_S)
        server.writes.clear()
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not server.writes
        assert cycle(driver, server, HOLD, 10) == [ON, *start(0)]
        released(driver, server)
        assert (server.holdings[GRID], server.holdings[AUTHORITY]) == (2, 0)


def test_the_command_of_another_control_at_another_inverter_is_not_taken_for_an_own_one():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        cycle(driver, server, HOLD, 10)
        server.tick(plugin.SETTLE_S)
        server.holdings.update({**serial('XYZ7654321'), REMOTE: 1, DURATION: 30, POWER: 80})
        server.writes.clear()
        driver.read({}, NOW)
        assert refusal(driver, HOLD) == 'invalid_response'
        driver.read({}, NOW)
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_what_was_sent_before_a_release_does_not_count_afterwards():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        released(driver, server)
        # The user allows it now.
        server.holdings[GRID] = 1
        cycle(driver, server, HOLD, 10)
        cycle(driver, server, HOLD, plugin.RENEW_S)
        assert not driver.lost
        released(driver, server)
        assert server.holdings[GRID] == 1


def test_a_switch_that_was_changed_at_the_device_counts_as_lost_only_once():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        cycle(driver, server, HOLD, 10)
        # It is not needed any more.
        server.holdings[GRID] = 0
        for _ in range(10):
            cycle(driver, server, HOLD, plugin.RENEW_S)
        assert server.battery == 0 and len(driver.lost) == 1


def test_a_switch_without_effect_is_left_alone():
    with controlled(0, 500) as (driver, server):
        server.holdings[REMOTE] = 1
        assert cycle(driver, server, FREE) == [] and driver.limits_held is False


def test_a_command_found_after_a_complete_release_is_released_as_well():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, HOLD)
        released(driver, server)
        server.tick(plugin.SETTLE_S)
        server.holdings.update({AUTHORITY: 1, REMOTE: 1, DURATION: plugin.DURATION_MIN, POWER: 0})
        server.ignored[REMOTE] = 1
        for _ in range(2):
            assert cycle(driver, server, FREE, 10) == [STOP] and driver.limits_held is True
        released(driver, server)
        assert driver.limits_held is False


def test_after_a_charge_that_had_to_end_the_battery_is_measured_anew():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        server.tick(plugin.RENEW_S)
        driver.read({}, NOW)
        server.refused[DURATION] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        server.refused.clear()
        # Control holds the charge at once, with what it measured while the battery was still charging.
        driver.apply(HOLD, {})
        assert server.battery == 0


def test_the_release_does_not_wait_for_a_change_the_device_refused():
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        server.refused[REMOTE] = 6
        assert refusal(driver, FREE) == 'rejected'
        server.refused.clear()
        cycle(driver, server, CHARGE)
        assert released(driver, server) < 60


def test_a_charge_from_pv_never_uses_a_late_display():
    with controlled(3000, 500) as (driver, server):
        limit = BatteryCommand('limits', 1000, 5000)
        cycle(driver, server, limit)
        server.tick(60)
        server.lag = 60
        started(driver, server, CHARGE)
        assert server.holdings[GRID] == 1
        server.ignored[GRID] = 1
        for _ in range(60):
            server.at(3000, 500)
            try:
                cycle(driver, server, limit, 10)
            except DeviceReadError:
                pass
            server.at(0, 500)
            # Off is only what was shown before the charge.
            assert server.battery <= 0
        server.at(3000, 500)
        assert server.battery == 1000 and server.holdings[GRID] == 0


def test_right_after_a_restart_a_late_display_does_not_confirm_the_end_of_a_command():
    with controlled() as (driver, server):
        # The user has both switches on: only the command has to end.
        server.holdings.update({AUTHORITY: 1, GRID: 1})
        cycle(driver, server, HOLD)
        driver.release({})
        server.tick(plugin.SETTLE_S)
        server.lag = 300
        started(driver, server, CHARGE)
        server.tick(60)
        again = restarted(driver, server)
        server.ignored[REMOTE] = 1
        assert refusal(again, None) == 'readback_mismatch' and server.battery == 4000
        released(again, server)
        assert not server.remote
        again.close()


@pytest.mark.parametrize('foreign', [False, True])
def test_after_a_lost_answer_it_is_checked_again_whose_command_it_is(foreign):
    with controlled() as (driver, server):
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, HOLD)
        server.refused[POWER] = 'lost'
        with pytest.raises(ModbusError):
            cycle(driver, server, CHARGE, 10)
        server.refused.clear()
        if foreign:
            for address, value in ((DURATION, 30), (POWER, 65536 - 50), (REMOTE, 1)):
                server.write(address, value)
        server.tick(10)
        driver.read({}, NOW)
        server.writes.clear()
        if foreign:
            assert refusal(driver, CHARGE) == 'forcible_foreign' and not server.writes
        else:
            driver.apply(CHARGE, {})
            assert server.battery == 4000


def test_after_a_release_that_failed_a_command_starts_anew():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        again = restarted(driver, server)
        server.refused[REMOTE] = 6
        assert refusal(again, None) == 'rejected'
        server.refused.clear()
        for command, power in ((HOLD, 0), (CHARGE, 4000)):
            cycle(again, server, command)
            assert server.battery == power
        again.close()


def test_an_inverter_that_does_not_name_its_serial_number_right_now_gets_nothing_back():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        server.holdings.update({**serial(''), GRID: 2, REMOTE: 0, AUTHORITY: 0})
        for restart in (False, True):
            again = restarted(driver, server) if restart else driver
            server.writes.clear()
            for _ in range(2):
                assert refusal(again, None) == 'invalid_response' and again.limits_held is True
                again.read({}, NOW)
                assert refusal(again, HOLD) == 'invalid_response' and not server.writes
        server.holdings.update({**serial('ABC1234567'), GRID: 1, REMOTE: 1, AUTHORITY: 1})
        released(again, server)
        assert (server.holdings[GRID], server.holdings[AUTHORITY]) == (0, 0)
        again.close()


def test_an_inverter_exchanged_a_moment_ago_gets_nothing_of_the_former_one():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        server.tick(5)
        server.holdings.update({**serial('XYZ7654321'), GRID: 2, REMOTE: 0, AUTHORITY: 1})
        server.writes.clear()
        assert refusal(driver, None) == 'device_identity' and not server.writes and driver.limits_held is True
        cycle(driver, server, HOLD, plugin.RENEW_S)
        assert remembered(driver) == {'remote_mode': 1} and server.battery == 0


def foreign(server, percent=-50):
    """Another control takes the battery over for half an hour."""
    for address, value in ((DURATION, 30), (POWER, percent & 0xFFFF), (REMOTE, 1)):
        server.write(address, value)
    server.tick(5)
    server.writes.clear()


@pytest.mark.parametrize('command', [FREE, BatteryCommand('limits', 5000, 2000)],
                         ids=['full power', 'within the limits'])
def test_the_command_of_another_control_is_not_ended(command):
    with controlled(0, 500) as (driver, server):
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, CHARGE)
        foreign(server)
        driver.read({}, NOW)
        assert refusal(driver, command) == 'forcible_foreign'
        assert not server.writes and server.battery == -2500


@pytest.mark.parametrize('registers', [{PERIODS: 1}, {PRIORITY: 1}, {OUTSIDE: 2}],
                         ids=['periods', 'priority', 'outside'])
@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_an_own_command_does_not_go_on_where_none_may_start(registers, restart):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        server.holdings.update(registers)
        if restart:
            driver = restarted(driver, server)
        server.tick(plugin.RENEW_S)
        driver.read({}, NOW)
        server.writes.clear()
        assert refusal(driver, CHARGE) == 'storage_mode' and not server.writes
        # Ending it is always allowed.
        released(driver, server)
        assert not server.remote and driver.limits_held is False
        driver.close()


def test_a_charge_from_the_grid_whose_switch_failed_is_not_taken_for_done():
    with controlled(3000, 500) as (driver, server):
        cycle(driver, server, BatteryCommand('limits', 1000, 5000))
        server.at(0, 500)
        server.refused[GRID] = 6
        for _ in range(2):
            driver.read({}, NOW)
            assert refusal(driver, BatteryCommand('grid_charge', 1000)) == 'rejected'
            server.tick(10)
        server.refused.clear()
        cycle(driver, server, BatteryCommand('grid_charge', 1000), 10)
        assert server.battery == 1000


@pytest.mark.parametrize('refused', [False, True])
def test_a_charge_given_up_does_not_leave_the_battery_supplying_the_house(refused):
    with controlled(0, 1000) as (driver, server):
        if refused:
            original = server.write
            server.write = lambda address, value: 3 if address == POWER and value == 80 else original(address, value)
        else:
            server.takes = 0
        for _ in range(40):
            try:
                cycle(driver, server, CHARGE, 10)
            except GridChargeUnavailable:
                # What control does then, with the measurements of this cycle.
                driver.apply(HOLD, {})
                break
        else:
            raise AssertionError('never given up')
        server.regulate()
        assert server.battery == 0


@pytest.mark.parametrize('address', [AUTHORITY, GRID])
def test_a_stored_switch_is_never_sent_twice_by_the_connection(address):
    with controlled() as (driver, server):
        original = server.write

        def write(register, value):
            code = original(register, value)
            if register == address:
                raise ConnectionError
            return code
        server.write = write
        driver.read({}, NOW)
        with patch.object(Request, 'handle', quiet(Request.handle)), pytest.raises((OSError, ValueError)) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value)
        assert [item for item in server.writes if item[0] == address] == [(address, 1)]
        server.write = original
        cycle(driver, server, CHARGE)
        # What it did is seen, and not written once more.
        assert [item for item in server.writes if item[0] == address] == []
        assert server.battery == 4000


@pytest.mark.parametrize('code', [5, 6])
def test_a_busy_device_is_not_taken_for_one_that_cannot_be_controlled(code):
    with controlled(name='ZZ9', code=3504) as (driver, server):
        for address in (DEVICE_CODE, VERSION):
            server.errors[address] = code
            for _ in range(2 * plugin.ATTEMPTS):
                with pytest.raises(ModbusError) as failure:
                    cycle(driver, server, HOLD, 10)
                assert failure.value.reason == 'rejected' and brief_device_failure(failure.value)
            server.errors.clear()
        cycle(driver, server, HOLD)
        assert server.battery == 0


# One order for every start: the battery at rest, a new duration, remote control, and only then the power

@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
@pytest.mark.parametrize('minutes', plugin.OWN_MIN)
def test_a_duration_shown_before_does_not_prove_that_a_command_ends(minutes, command):
    with controlled() as (driver, server):
        server.holdings[DURATION] = minutes
        server.ignored[DURATION] = 1
        assert not tried(driver, server, command) and (REMOTE, 1) not in server.writes and not server.remote
        assert tried(driver, server, command) and server.remote
        # Home Assistant fails.
        server.tick(900)
        assert server.battery == -1000


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_a_command_that_has_ended_starts_with_a_battery_at_rest(restart):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        # Connection and Home Assistant were away for longer than the command lasts. It is still there.
        server.tick(700)
        assert not server.remote and server.percent == 80
        if restart:
            driver = restarted(driver, server)
        server.refused[POWER] = 6
        for _ in range(2):
            driver.read({}, NOW)
            assert refusal(driver, HOLD) == 'rejected' and server.battery == -1000
        server.refused.clear()
        assert cycle(driver, server, HOLD) == start(0) and server.battery == 0
        driver.close()


def test_a_command_is_renewed_only_as_long_as_it_surely_runs():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        assert cycle(driver, server, CHARGE, 2 * plugin.RENEW_S) == RENEWAL
        assert plugin.LEASE_S < plugin.DURATION_MIN * 60
        assert cycle(driver, server, CHARGE, plugin.LEASE_S) == start(80) and not driver.lost


@pytest.mark.parametrize('error', ['lost', 6], ids=['no answer', 'busy'])
@pytest.mark.parametrize('ignored', [0, 1])
def test_a_charge_from_pv_never_goes_on_from_the_grid(error, ignored):
    with controlled(6000, 500) as (driver, server):
        cycle(driver, server, BatteryCommand('limits', 4000, 5000))
        assert server.battery == 4000
        # The sun goes down.
        server.at(0, 500)
        server.refused[GRID], server.ignored[POWER] = error, ignored
        powers = battery_after_each_write(server)
        for _ in range(3):
            tried_or_failed(driver, server, BatteryCommand('grid_charge', 500))
        server.refused.clear()
        started(driver, server, BatteryCommand('grid_charge', 500))
        assert max(powers) == 500 == server.battery


def test_a_switch_lost_while_charging_from_pv_comes_back_only_for_a_battery_at_rest():
    with controlled(6000, 500) as (driver, server):
        cycle(driver, server, BatteryCommand('grid_charge', 500))
        # Something else switches it off, so that the power for PV needs no switch.
        server.holdings[GRID] = 0
        cycle(driver, server, BatteryCommand('limits', 4000, 5000), plugin.SETTLE_S // 3)
        cycle(driver, server, BatteryCommand('limits', 4000, 5000), 10)
        server.at(0, 500)
        written = cycle(driver, server, BatteryCommand('grid_charge', 500), 10)
        assert written == [*start(0), (GRID, 1), (POWER, 10)]


@pytest.mark.parametrize('ignored', [1, 2])
@pytest.mark.parametrize('switch', [1, 2])
def test_the_switch_of_the_user_comes_back_only_after_the_end_of_the_command(switch, ignored):
    with controlled(6000, 500, grid_charge_supported=False) as (driver, server):
        server.holdings[GRID] = switch
        limit = BatteryCommand('limits', 2000, 5000)
        cycle(driver, server, limit)
        cycle(driver, server, limit, 10)
        assert server.battery == 2000
        server.at(0, 500)
        server.ignored[REMOTE] = ignored
        powers = battery_after_each_write(server)
        assert refusal(driver, None) == 'readback_mismatch' and server.holdings[GRID] == 0
        released(driver, server)
        assert max(powers) <= 0 and server.holdings[GRID] == switch and not server.remote


@pytest.mark.parametrize('address', [REMOTE, AUTHORITY, GRID])
def test_a_command_given_up_is_not_started_again_when_control_tries_once_more(address):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)

        def lose():
            for _ in range(plugin.SETTLE_S // plugin.RENEW_S):
                cycle(driver, server, CHARGE, plugin.RENEW_S)
            server.holdings[address] = 0
            server.tick(plugin.RENEW_S)
        for _ in range(plugin.ATTEMPTS - 1):
            lose()
            cycle(driver, server, CHARGE)
            assert server.battery == 4000
        lose()
        server.writes.clear()
        for _ in range(5):
            driver.read({}, NOW)
            assert refusal(driver, CHARGE) == 'readback_mismatch' and not server.writes
            server.tick(10)
        released(driver, server)
        # Switched on again by the user it starts once more, but does not get two further attempts.
        cycle(driver, server, CHARGE)
        lose()
        driver.read({}, NOW)
        assert refusal(driver, CHARGE) == 'readback_mismatch'


@pytest.mark.parametrize('minutes', [0, 30])
@pytest.mark.parametrize('lag', [0, 60])
def test_after_a_release_another_control_is_noticed_although_its_power_is_known(lag, minutes):
    with controlled() as (driver, server):
        server.lag = lag
        started(driver, server, HOLD)
        released(driver, server)
        for address, value in ((AUTHORITY, 1), (DURATION, minutes), (POWER, 0), (REMOTE, 1)):
            server.write(address, value)
        server.tick(lag)
        server.writes.clear()
        driver.read({}, NOW)
        assert refusal(driver, FREE) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.remote


def test_a_device_that_goes_back_to_what_it_had_before_a_later_command_is_no_other_control():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        released(driver, server)
        # Something else has used the inverter and has ended.
        server.holdings[POWER] = 30
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, HOLD)
        for _ in range(4):
            cycle(driver, server, HOLD, plugin.RENEW_S)
        server.holdings[POWER] = 30
        cycle(driver, server, HOLD, plugin.RENEW_S)
        assert server.battery == 0 and server.remote


def test_a_command_after_a_release_that_failed_right_after_a_restart_is_kept_alive():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        again = restarted(driver, server)
        server.refused[REMOTE] = 6
        assert refusal(again, None) == 'rejected'
        server.refused.clear()
        cycle(again, server, HOLD)
        for _ in range(5):
            assert cycle(again, server, HOLD, plugin.RENEW_S) == RENEWAL
        assert server.battery == 0
        again.close()


@pytest.mark.parametrize('lag,ends', [(0, None), (60, None), (120, None), (300, 'readback_mismatch')])
@pytest.mark.parametrize('seconds', [5, 60])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_control_waits_two_minutes_for_a_slow_gateway(command, seconds, lag, ends):
    with temporary_project_directory() as directory, controlled() as (driver, server):
        # From an earlier command: the power has to be shown as 0 first, and then the duration.
        server.holdings.update({POWER: 50, DURATION: plugin.START_MIN[0]})
        server.tick(1)
        server.lag = lag
        app = Controller(Mock(), Configuration({**DEFAULTS, 'wallbox_type': 'none'}, Mock(), directory))
        app.armed, begin, reason = True, server.clock, None
        while reason is None and server.clock < begin + 900:
            driver.read({}, NOW)
            try:
                app.battery_call(app.apply_battery, driver, command, {})
            except OSError as error:
                if not app.retry_command(error, server.clock):
                    reason = error.reason
            assert GRID_CHARGE not in app.errors
            if not server.remote:
                # Nothing is on before all of it is shown.
                assert server.battery == -1000
            server.tick(seconds)
        assert reason == ends
        if reason is None:
            assert server.battery == max(0, command.charge_w if command is CHARGE else 0)
        else:
            assert plugin.SHOWN_S < server.clock - begin < 300


def test_a_start_that_was_interrupted_for_long_begins_anew():
    with controlled() as (driver, server):
        server.lag = 60
        assert not tried(driver, server, HOLD)
        # Paused, e.g. because of a fault; meanwhile something else has used the inverter.
        server.tick(1000)
        server.holdings.update({POWER: 30, DURATION: 20})
        server.tick(60)
        assert cycle(driver, server, HOLD) == [(POWER, 0)]
        assert started(driver, server, HOLD) < 2 * plugin.SHOWN_S and server.battery == 0


def test_an_older_power_that_is_only_shown_later_keeps_a_start_waiting():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        cycle(driver, server, FREE, 10)
        # The device keeps the power of the charge, and the gateway shows that together with the new duration.
        server.ignored[POWER], server.stuck = 1, {POWER: 0}
        write = server.write

        def shown_at_last(address, value):
            if address == DURATION:
                server.stuck = {}
            return write(address, value)
        server.write = shown_at_last
        powers = battery_after_each_write(server)
        started(driver, server, HOLD, 5)
        assert server.remote and max(powers) <= 0


def test_every_start_has_two_minutes_of_its_own():
    with controlled() as (driver, server):
        server.lag = 30
        for _ in range(3):
            while not server.remote:
                cycle(driver, server, HOLD, 10)
            assert server.battery == 0
            # The connection was away for longer than the command lasts.
            server.tick(1000)


@pytest.mark.parametrize('end', ['outage', 'release'])
def test_a_duration_from_an_interrupted_start_does_not_prove_that_a_command_ends(end):
    with controlled() as (driver, server):
        server.lag = 60
        assert not tried(driver, server, CHARGE)
        if end == 'outage':
            server.tick(1000)
        else:
            server.tick(60)
            released(driver, server)
        # Meanwhile a command of something else has used it up: it is still shown, but a start without a
        # new one has no end.
        for address, value in ((AUTHORITY, 1), (REMOTE, 1), (REMOTE, 0), (AUTHORITY, int(end == 'outage'))):
            server.write(address, value)
        server.until = None
        server.tick(60)
        assert server.holdings[DURATION] in plugin.START_MIN
        server.ignored[DURATION] = 1
        started(driver, server, CHARGE)
        assert server.battery == 4000
        # Home Assistant fails.
        server.tick(900)
        assert not server.remote and server.battery == -1000


# An end counts only when the device has confirmed it

@pytest.mark.parametrize('command', [FREE, BatteryCommand('limits', 5000, 2000), HOLD, None],
                         ids=['free', 'within its limits', 'hold', 'release'])
def test_after_a_restart_a_charge_that_is_not_shown_yet_is_ended_as_well(command):
    with controlled() as (driver, server):
        server.tick(60)
        server.lag = 60
        started(driver, server, CHARGE)
        again = restarted(driver, server)
        assert again.connection.command().remote == 0 and server.battery == 4000
        if command is None:
            with pytest.raises(ModbusError):
                again.release({})
        else:
            tried_or_failed(again, server, command, 0)
        assert server.battery <= 0
        again.close()


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
@pytest.mark.parametrize('problem', [6, 3, 'lost'])
@pytest.mark.parametrize('command', [FREE, None], ids=['free', 'release'])
def test_an_end_that_failed_is_sent_again(command, problem, restart):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        server.refused[REMOTE] = problem
        # Neither sent once nor once more over a new connection.
        server.ignored[REMOTE] = 1000 if problem == 'lost' else 0
        assert refusal(driver, command) in ('rejected', 'connection_closed') and driver.limits_held is True
        assert server.battery == 4000
        server.refused.clear()
        server.ignored.clear()
        if restart:
            driver = restarted(driver, server)
        if command is None:
            released(driver, server)
        else:
            cycle(driver, server, command, 10)
        assert not server.remote and server.battery == -1000
        driver.close()


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE, None], ids=['free', 'hold', 'charge', 'release'])
@pytest.mark.parametrize('address', [REMOTE, DURATION, POWER])
def test_a_start_refused_after_one_without_an_answer_is_ended(address, command):
    with controlled() as (driver, server):
        server.refused[REMOTE] = 'lost'
        with pytest.raises(ModbusError):
            driver.read({}, NOW)
            driver.apply(CHARGE, {})
        assert server.remote
        write = server.write
        # Only the end is still taken.
        server.write = lambda register, value: 3 if register == address and value else write(register, value)
        server.refused.clear()
        for step in (CHARGE, command):
            server.tick(10)
            driver.read({}, NOW)
            try:
                driver.release({}) if step is None else driver.apply(step, {})
            except (ModbusError, GridChargeUnavailable):
                pass
            server.regulate()
            assert server.battery <= 0
        driver.release({})
        assert not server.remote


@pytest.mark.parametrize('declines,solar,power', [
    (('charge',), 9000, 0), (('discharge',), 0, 0), (('charge', 'discharge'), 9000, 0)], ids=['full', 'empty', 'cold'])
def test_a_battery_that_takes_no_power_in_one_direction_does_not_end_control(declines, solar, power):
    with controlled(solar, 4000) as (driver, server):
        limits = BatteryCommand('limits', 3000, 2000)
        server.declines = declines
        for _ in range(60):
            cycle(driver, server, limits, 10)
            assert server.battery == power
        # As soon as it does, it is used again.
        server.declines = ()
        for _ in range(8):
            cycle(driver, server, limits, 10)
        assert server.battery == (3000 if solar else -2000)
        assert released(driver, server) < 30


def test_a_busy_device_is_offered_its_former_switches_every_time():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        server.refused = {AUTHORITY: 6, GRID: 6}
        for _ in range(2 * plugin.ATTEMPTS):
            assert refusal(driver, None) == 'rejected' and driver.limits_held is True
            server.tick(10)
        server.refused.clear()
        assert released(driver, server) < 30 and not server.holdings[GRID]


@pytest.mark.parametrize('code,counts', [(5, True), (6, False)], ids=['still storing', 'busy'])
def test_a_switch_counts_among_the_writes_of_a_day_unless_the_device_says_that_it_did_not_store_it(code, counts):
    with controlled() as (driver, server):
        server.refused = {AUTHORITY: code}
        reasons = []
        for _ in range(plugin.STORED_PER_DAY + 2):
            server.tick(10)
            reasons.append(refusal(driver, HOLD))
        assert reasons == plugin.STORED_PER_DAY * ['rejected'] + 2 * ['readback_mismatch' if counts else 'rejected']


@pytest.mark.parametrize('exchanged', [False, True])
@pytest.mark.parametrize('address', [AUTHORITY, GRID])
def test_a_switch_the_device_does_not_take_back_is_offered_now_and_then(address, exchanged):
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        offered, write = [], server.write

        def refused(register, value):
            if register == address:
                offered.append(server.clock)
                return 3
            return write(register, value)
        server.write = refused
        begin = server.clock
        while server.clock < begin + 5 * 3600:
            with pytest.raises(ModbusError):
                driver.release({})
            assert driver.limits_held is True and not server.remote
            server.tick(30)
        assert 5 * (plugin.ATTEMPTS - 1) < len(offered) <= 5 * plugin.ATTEMPTS
        server.write = write
        if exchanged:
            server.holdings.update({**serial('XYZ7654321'), REMOTE: 0, AUTHORITY: 0, GRID: 0})
            assert refusal(driver, HOLD) == 'invalid_response'
        else:
            # The user changes it at the device.
            server.holdings[address] = 0
            driver.release({})
            assert driver.limits_held is False
        # That says nothing about the next time.
        cycle(driver, server, CHARGE, 10)
        assert server.holdings[address] == 1
        assert released(driver, server) < 30 and server.holdings[address] == 0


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
@pytest.mark.parametrize('change', [{POWER: 50}, {DURATION: 30, POWER: 0}, {DURATION: 30, POWER: 50}],
                         ids=['power', 'its rest', 'both'])
def test_another_control_that_takes_over_is_noticed_before_the_next_write(change, lag):
    with controlled(0, 500) as (driver, server):
        server.lag = lag
        server.tick(plugin.SETTLE_S)
        started(driver, server, HOLD)
        for _ in range(0, plugin.SETTLE_S + 60, 60):
            cycle(driver, server, CHARGE, 60)
        for address, value in {**change, REMOTE: 1}.items():
            server.write(address, value)
        server.tick(max(1, lag))
        driver.read({}, NOW)
        server.writes.clear()
        assert refusal(driver, BatteryCommand('grid_charge', 3000)) == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('minutes', [0, 30])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_a_command_something_else_prolongs_gets_its_end_back(command, minutes, lag):
    with controlled(0, 500) as (driver, server):
        server.lag = lag
        started(driver, server, command)
        for address, value in ((DURATION, minutes), (REMOTE, 1)):
            server.write(address, value)
        for _ in range(0, 2 * plugin.RENEW_S + 2 * lag, 10):
            tried_or_failed(driver, server, command)
        assert server.remote and server.battery == (4000 if command == CHARGE else 0)
        # Home Assistant fails.
        server.tick(900)
        assert not server.remote


def test_a_renewal_does_not_rely_on_a_duration_something_else_has_changed():
    with controlled(0, 500) as (driver, server):
        started(driver, server, CHARGE)
        for address, value in ((DURATION, 120), (REMOTE, 1)):
            server.write(address, value)
        # The device does not take the next one.
        server.ignored[DURATION] = 1
        cycle(driver, server, CHARGE, plugin.RENEW_S)
        cycle(driver, server, CHARGE, 10)
        assert server.battery == 4000
        # Home Assistant fails.
        server.tick(900)
        assert not server.remote


@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('minutes', [0, 30])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_a_command_something_else_prolongs_is_ended_by_the_release(command, minutes, lag):
    with controlled(0, 500) as (driver, server):
        server.lag = lag
        started(driver, server, command)
        for address, value in ((DURATION, minutes), (REMOTE, 1)):
            server.write(address, value)
        server.tick(max(1, lag))
        if not minutes:
            # No duration may also be an answer without content: the release asks again.
            with pytest.raises(DeviceReadError):
                driver.release({})
        released(driver, server)
        assert not server.remote and server.battery == -500 and server.holdings[AUTHORITY] == 0


def test_after_a_release_that_left_another_control_alone_no_power_of_it_is_an_own_one():
    with controlled(0, 500) as (driver, server):
        server.holdings[AUTHORITY] = 1
        started(driver, server, HOLD)
        for address, value in ((DURATION, 30), (POWER, 50), (REMOTE, 1)):
            server.write(address, value)
        server.tick(10)
        driver.release({})
        assert driver.limits_held is False and server.remote
        server.write(POWER, 0)
        server.tick(10)
        server.writes.clear()
        driver.read({}, NOW)
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_a_known_power_with_another_duration_is_that_of_another_control_once_the_own_command_has_ended():
    with controlled(0, 500) as (driver, server):
        server.tick(plugin.SETTLE_S)
        cycle(driver, server, HOLD)
        cycle(driver, server, FREE, 10)
        cycle(driver, server, FREE, plugin.RENEW_S)
        for address, value in ((DURATION, 30), (REMOTE, 1)):
            server.write(address, value)
        server.tick(plugin.RENEW_S)
        server.writes.clear()
        driver.read({}, NOW)
        assert refusal(driver, FREE) == 'forcible_foreign' and not server.writes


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
            server.forced = 0 if driver.active else None
        assert reasons == ['readback_mismatch']


def test_a_late_display_of_the_last_command_is_not_ended_over_and_over():
    with controlled(0, 1000) as (driver, server):
        server.lag = 300
        for _ in range(60):
            tried(driver, server, HOLD)
        assert server.remote
        writes = [item for _ in range(30) for item in cycle(driver, server, FREE, 10)]
        assert set(writes) == {STOP} and len(writes) <= 2 + 300 // plugin.RENEW_S


def test_right_after_a_restart_a_display_that_follows_at_once_may_be_about_an_earlier_change():
    with controlled() as (driver, server):
        driver.limits_held = True
        again = restarted(driver, server)
        server.tick(60)
        server.lag = 60
        again._look()
        for value in (1, 0, 1):
            again._set(REMOTE, value)
            server.tick(10)
        server.tick(32)
        assert again._look().remote == 1
        server.tick(6)
        server.ignored[REMOTE] = 1
        again._set(REMOTE, 0)
        server.tick(3)
        assert again._look().remote == 0 and not again._is_off(REMOTE) and server.holdings[REMOTE] == 1
        again.close()


def test_a_release_is_confirmed_as_soon_as_the_display_has_caught_up():
    with controlled(0, 1000) as (driver, server):
        server.holdings[AUTHORITY], server.lag = 1, 60
        started(driver, server, HOLD)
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


def test_another_control_is_noticed_soon_after_the_end_of_a_command():
    with controlled() as (driver, server):
        server.lag = 60
        started(driver, server, CHARGE)
        cycle(driver, server, CHARGE, 120)
        for _ in range(3):
            assert cycle(driver, server, FREE, 10) in ([STOP], [])
        server.lag = 0
        for address, value in ((DURATION, 30), (POWER, 50), (REMOTE, 1)):
            server.write(address, value)
        server.tick(plugin.RENEW_S)
        driver.read({}, NOW)
        server.writes.clear()
        assert refusal(driver, FREE) == 'forcible_foreign' and not server.writes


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
                assert cycle(driver, server, command, plugin.RENEW_S) == RENEWAL
        for _ in range(plugin.ATTEMPTS - 1):
            settle()
            server.holdings[address] = value
            assert (POWER, 0) in cycle(driver, server, command, 120)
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
            # The command is still there, and would start with the switch.
            assert cycle(driver, server, HOLD) == [STOP, ON, *start(0)]
        server.tick(plugin.LOST_S)
        server.holdings[AUTHORITY] = 0
        driver.read({}, NOW)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'readback_mismatch' and server.writes == [STOP]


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
        assert cycle(driver, server, limit, 10) == [*start(0), (GRID, 0), (POWER, 20)]
        released(driver, server)
        assert (server.holdings[AUTHORITY], server.holdings[GRID]) == (0, 1)


def test_an_earlier_power_that_comes_back_is_replaced_only_a_few_times():
    with controlled() as (driver, server):
        cycle(driver, server, HOLD)
        cycle(driver, server, CHARGE)
        def settle():
            # Until it can no longer be shown late.
            for _ in range(plugin.SETTLE_S // plugin.RENEW_S):
                cycle(driver, server, CHARGE, plugin.RENEW_S)
            server.tick(plugin.RENEW_S)
            server.holdings[POWER] = 0
        for _ in range(plugin.ATTEMPTS - 1):
            settle()
            assert cycle(driver, server, CHARGE) == start(80)
        settle()
        driver.read({}, NOW)
        assert refusal(driver, CHARGE) == 'readback_mismatch'


def test_grid_charging_switched_off_by_something_else_is_switched_on_again():
    with controlled() as (driver, server):
        cycle(driver, server, CHARGE)
        cycle(driver, server, CHARGE, 120)
        server.holdings[GRID] = 0
        assert cycle(driver, server, CHARGE, 120) == [*start(0), (GRID, 1), (POWER, 80)]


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
        assert plugin.EFFECT_S <= (server.clock - begin) / plugin.ATTEMPTS <= plugin.EFFECT_S + 40
        # Taken over again, the command gets its time again.
        driver.release({})
        cycle(driver, server, command)


@pytest.mark.parametrize('command', [
    HOLD, BatteryCommand('limits', 1000, 0), BatteryCommand('grid_charge', 1000)])
@pytest.mark.parametrize('power', [5000, -5000])
def test_a_battery_that_comes_down_slowly_follows_the_command(command, power):
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        server.forced, begin = power, server.clock
        while server.forced:
            cycle(driver, server, command, 10)
            left = max(0, 5000 - 8 * (server.clock - begin))
            server.forced = left if power > 0 else -left
        assert not driver.failures and not driver.lost


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('grid_charge', 1000)])
@pytest.mark.parametrize('step,swing', [(-2, 200), (0, 200), (0, 0), (1, 100)])
def test_a_battery_that_hardly_comes_down_ignores_the_command(command, step, swing):
    with controlled(0, 500) as (driver, server):
        cycle(driver, server, CHARGE)
        begin, charge = server.clock, command.mode == 'grid_charge'
        with pytest.raises(GridChargeUnavailable if charge else ModbusError) as failure:
            while server.clock < begin + 900:
                change = swing if (server.clock - begin) % 20 < 10 else -swing
                server.forced = 5000 - step * (server.clock - begin) + change
                cycle(driver, server, command, 10)
        assert charge or failure.value.reason == 'readback_mismatch'
        assert server.clock - begin <= (1 if charge else plugin.ATTEMPTS) * (plugin.EFFECT_S + 40)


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
        started(driver, server, HOLD)
        begin = server.clock
        while server.clock < begin + plugin.EFFECT_S + 60 + min(lag, 60):
            tried(driver, server, HOLD)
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
            ('remote_mode', 1), ('power_setpoint', '0 %'), ('rate_timeout', 7), ('power_setpoint_active', 1),
            ('power_setpoint', '-10 %'), ('power_setpoint', '0 %'), ('rate_timeout', 8), ('power_setpoint_active', 1),
            ('grid_charging', 1), ('power_setpoint', '80 %'),
            ('power_setpoint_active', 0), ('grid_charging', 0), ('remote_mode', 0)]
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
            # Full, empty or cold; and a gateway that goes on showing the same.
            server.declines = chance.choice(((), (), (), ('charge',), ('discharge',), ('charge', 'discharge')))
            server.takes = 0 if 'charge' in server.declines else 100000
            stuck = chance.choice((AUTHORITY, GRID, DURATION, POWER, REMOTE))
            server.stuck = {stuck: server.holdings[stuck]} if chance.random() < .1 else {}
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
        server.refused, server.ignored, server.zeros, server.stuck, server.declines = {}, {}, {}, {}, ()
        server.takes = 100000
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


@pytest.mark.parametrize('remote,switches', [(1, [0, 0]), (0, [1, 1])], ids=['still on', 'switched off'])
def test_a_command_left_under_another_address_ends_and_never_becomes_a_wish_of_the_user(remote, switches):
    with controlled(0, 1000) as (driver, server):
        for _ in range(4):
            cycle(driver, server, BatteryCommand('grid_charge', 1000), 10)
        assert server.battery == 1000 and [server.holdings[key] for key in (AUTHORITY, GRID)] == [1, 1]
        server.tick(900)
        server.regulate()
        assert server.battery == -1000
        # Once the device no longer shows the command, the switches could as well be those of the user.
        server.holdings[REMOTE] = remote
        again = restarted(driver, server, limits_held=False, held_settings={})
        cycle(again, server, HOLD)
        assert server.battery == 0
        released(again, server)
        server.regulate()
        assert server.battery == -1000 and [server.holdings[key] for key in (AUTHORITY, GRID)] == switches
        again.close()


# Two of them as a group, under the whole control

class Member(Device):
    """One of two inverters behind the same grid connection; ``others`` is what the other one gives to the house.

    ``time`` is the server whose clock the client follows as well."""
    others, time = 0, None

    @property
    def clock(self):
        return self.time.clock

    @clock.setter
    def clock(self, value):
        self.time.clock = max(value, self.time.clock)

    def regulate(self):
        if self.plant is None:
            return
        solar, house = self.plant
        power = min(solar, solar - house + self.others) if self.meter else 0
        if self.remote:
            power = self.percent * 50
            if power > 0 and not self.holdings[GRID]:
                power = min(power, solar)
        self.balance(solar, max(-5000, min(5000, power)), house - self.others)


class Site:
    """A house with two storages, one plan for both and one grid connection."""

    def __init__(self, solar, house, *, both_metered=True, order=('SELF_CONSUMPTION', 1.), cycle=20):
        self.solar, self.house, self.order, self.cycle, self.second = solar, house, order, cycle, 0
        self.both_metered = both_metered

    @contextmanager
    def running(self):
        with growatt() as (_, clock), patch.object(Member, 'time', clock):
            servers = self.servers = [Member(sun, None, self.house, 'RA1.0', None, metered, 203)
                                      for sun, metered in zip(self.solar, (True, self.both_metered))]
            self.clock = clock
            for server in servers:
                Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
            case = ControllerCase()
            case.setUp()
            case.config.battery = DeviceSite(None, [{
                'id': str(number), 'name': f'Storage {number}', 'kind': 'battery', 'plugin': 'growatt_modbus',
                'capacity_wh': 10000, 'charge_w': 5000, 'discharge_w': 5000, 'grid_source': number == 0,
                'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True,
                               'battery_max_charge_w': 5000, 'battery_max_discharge_w': 5000,
                               'grid_charge_supported': True}} for number, server in enumerate(servers)])
            case.config.options.update(wallbox_type='none', heat_entity='', battery_charge_w=10000,
                                       battery_discharge_w=10000, regulation_interval_s=self.cycle)
            self.app = Controller(case.ha, case.config)
            self.app.remember_control = Mock()
            case.ha.states.side_effect = lambda: self.states(case)
            case.eos.plan.side_effect = lambda *_: {'generated_at': self.time().isoformat(), 'instructions': [
                instruction(NOW - timedelta(minutes=5), *self.order)]}
            try:
                with patch.object(controller, 'datetime') as time:
                    time.now.side_effect = self.time
                    self.app.set_armed(True, persist=False)
                    yield self
            finally:
                case.config.battery.close()
                case.doCleanups()
                for server in servers:
                    server.shutdown()
                    server.server_close()

    def time(self, *_):
        return NOW + timedelta(seconds=self.second)

    def settle(self):
        """Every inverter follows what it measures, one after the other."""
        for _ in range(4):
            for server, other in zip(self.servers, self.servers[::-1]):
                server.others = other.plant[0] - other.battery
                server.regulate()
        self.battery = [server.battery for server in self.servers]
        self.grid = self.house + sum(self.battery) - sum(self.solar)

    def states(self, case):
        self.settle()
        now = self.time()
        return {**case.states(when=now), 'sensor.pv': state(sum(self.solar), when=now),
                'sensor.grid': state(self.grid, when=now), 'sensor.house': state(self.house, when=now)}

    def run(self, minutes):
        for _ in range(minutes * 60 // self.cycle):
            begin = self.clock.clock
            operate(self.app, second=self.second)
            self.clock.clock = max(self.clock.clock, begin + self.cycle)
            self.second += self.cycle
            self.settle()


@pytest.mark.parametrize('both_metered', [True, False], ids=['both with a meter', 'one with a meter'])
@pytest.mark.parametrize('solar,house', [
    ((0, 0), 250), ((0, 0), 1000), ((0, 0), 5000), ((1100, 0), 300), ((3000, 0), 1000), ((0, 3000), 1000),
    ((3000, 3000), 1000), ((2000, 0), 3500)])
def test_a_group_leaves_no_more_to_the_grid_than_without_control(solar, house, both_metered):
    with Site(solar, house, both_metered=both_metered).running() as site:
        site.run(6)
        # One percent of the power is 50 W: each of them may be half of it away from its share.
        assert site.app.armed and abs(site.grid) <= 50, (site.battery, site.app.errors)


def test_in_a_group_every_storage_charges_from_the_grid_although_only_one_has_pv():
    with Site((3000, 0), 1000).running() as site:
        site.run(6)
        assert site.battery == [2000, 0]
        site.order = 'FORCED_CHARGE', 1.
        site.run(3)
        assert site.battery == [5000, 5000]


def test_a_limit_of_the_plan_is_never_exceeded_by_a_share():
    with controlled(0, 3000) as (driver, server):
        # 1240 W are 24.8 %. The group needs more than it may give.
        assert cycle(driver, server, BatteryCommand('limits', 0, 1240, net_demand_w=1500)) == [ON, *start(-24)]


def test_in_a_group_a_small_change_of_the_share_does_not_wait():
    share = BatteryCommand('limits', 0, 500, net_demand_w=500)
    with controlled(0, 3000) as (driver, server):
        cycle(driver, server, share)
        # What every storage leaves out adds up.
        assert cycle(driver, server, replace(share, discharge_w=560, net_demand_w=560), 10) == [(POWER, -11)]
        assert cycle(driver, server, replace(share, discharge_w=564, net_demand_w=564), 10) == []


def test_a_share_that_is_missing_only_for_a_moment_is_left_to_the_inverter():
    share = BatteryCommand('limits', 0, 2000, net_demand_w=2000)
    with controlled(0, 500) as (driver, server):
        for _ in range(4):
            assert cycle(driver, server, share, 40) == []
            server.at(0, 2000)
            assert cycle(driver, server, share, 40) == []
            server.at(0, 500)


def test_a_share_of_a_surplus_without_a_pv_power_is_not_limited_by_it():
    with controlled(3000, 1000) as (driver, server):
        cycle(driver, server, BatteryCommand('limits', 2000, 0, net_demand_w=-2000))
        assert driver.power_limits({}) == (3000, 5000)
        shown = server.shown
        with patch.object(server, 'shown', lambda: (shown()[0], {**shown()[1], 1: 0xFFFF, 2: 0xFFFF})):
            server.tick(60)
            driver.read({}, NOW)
            assert driver.power_limits({}) == (5000, 5000)


def test_after_a_time_without_sun_a_group_charges_from_the_grid_at_once():
    with controlled(0, 1000) as (driver, server):
        cycle(driver, server, BatteryCommand('limits', 0, 500, net_demand_w=500))
        # Asked before the first command to charge.
        assert driver.power_limits({}) == (5000, 5000)


def test_a_limit_of_a_single_storage_is_never_exceeded_by_rounding():
    with controlled(5000, 1000) as (driver, server):
        # 1240 W are 24.8 %.
        cycle(driver, server, BatteryCommand('limits', 1240, 5000))
        assert server.percent == 24


def test_a_single_storage_that_gives_less_than_it_may_is_left_to_the_inverter():
    with controlled(0, 3000) as (driver, server):
        shown = server.shown
        # A battery at its own limit, while the meter shows the rest.
        weak = {1009: 0, 1010: 5000, 1021: 0, 1022: 25000}
        with patch.object(server, 'shown', lambda: (shown()[0], {**shown()[1], **weak})):
            for _ in range(5):
                assert cycle(driver, server, BatteryCommand('limits', 0, 4000), 40) == []


def test_a_missing_share_from_before_the_release_does_not_count():
    share = BatteryCommand('limits', 0, 2000, net_demand_w=2000)
    with controlled(0, 500) as (driver, server):
        assert cycle(driver, server, share, 40) == [] == cycle(driver, server, share, 40)
        driver.release({})
        assert cycle(driver, server, share, 40) == []


def test_a_missing_share_from_before_the_last_command_does_not_count():
    share = BatteryCommand('limits', 0, 2000, net_demand_w=2000)
    with controlled(0, 500) as (driver, server):
        while not server.remote:
            cycle(driver, server, share, 40)
        while server.remote:
            cycle(driver, server, BatteryCommand('limits', 5000, 5000, net_demand_w=2000), 10)
        assert cycle(driver, server, share, 10) == []


# A part fails for a while

@pytest.mark.parametrize('registers', [
    {VOLTAGE: 0, LEVEL: 0, 1009: 0, 1010: 0}, {1009: 0xFFFF, 1010: 0xFFFF}, {1021: 0xFFFF, 1022: 0xFFFF},
    {1021: 0, 1022: 0, 1029: 0, 1030: 0, 1037: 0, 1038: 0}], ids=['battery', 'battery power', 'grid power', 'meter'])
def test_measurements_missing_for_a_while_pause_control(registers):
    with controlled(0, 1000) as (driver, server):
        cycle(driver, server, HOLD)
        shown = server.shown
        server.writes.clear()
        with patch.object(server, 'shown', lambda: (shown()[0], {**shown()[1], **registers})):
            server.tick(plugin.FRESH_S + 1)
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(HOLD, {})
            assert pauses_control(failure.value) and not server.writes
        assert cycle(driver, server, HOLD) is not None and server.battery == 0


@pytest.mark.parametrize('address', [REMOTE, VERSION, plugin.PRIORITY, 1000])
def test_a_reading_the_device_fails_to_answer_pauses_control(address):
    with controlled(0, 1000) as (driver, server):
        cycle(driver, server, HOLD)
        server.writes.clear()
        server.errors[address] = 4
        server.tick(plugin.RENEW_S + 1)
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert pauses_control(failure.value) and not server.writes
        server.errors.clear()
        cycle(driver, server, HOLD, 10)
        assert server.battery == 0


def test_a_write_the_device_fails_to_carry_out_is_a_refusal():
    with controlled(0, 1000) as (driver, server):
        server.refused = dict.fromkeys((AUTHORITY, REMOTE, DURATION, POWER), 4)
        driver.read({}, NOW)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert not pauses_control(failure.value)


def test_a_device_that_has_named_its_version_does_not_lose_the_remote_control():
    with controlled(0, 1000) as (driver, server):
        cycle(driver, server, HOLD)
        # The connection starts anew.
        driver.connection.protocol = None
        server.errors[VERSION] = 4
        server.tick(plugin.RENEW_S + 1)
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert pauses_control(failure.value)


def test_firmware_that_fails_for_want_of_a_remote_control_is_named():
    with controlled() as (driver, server):
        server.errors[VERSION] = 4
        driver.read({}, NOW)
        assert refusal(driver, HOLD) == 'remote_control_missing' and not server.writes
