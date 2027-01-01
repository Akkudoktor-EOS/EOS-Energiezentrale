"""SOFAR HYD inverters: register profile, passive mode and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
from random import Random
from threading import Thread
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control import controller
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite, DuplicateDevice
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import sofar_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.common import NOW, instruction, temporary_project_directory
from helpers.controller import ControllerCase, operate, state
from helpers.sofar_modbus import (
    MODE, OFF_GRID, PASSIVE, SELF_CHARGING, SELF_USE, TIME_OF_USE, TIMEOUT, WINDOW, Device, sofar, text,
)

FREE, HOLD = BatteryCommand('limits', 10000, 10000), BatteryCommand('block_discharge', 10000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
GUARD, ENTER, LEAVE = (TIMEOUT, plugin.TIMEOUT_S, 1), (MODE, PASSIVE), (MODE, SELF_USE)
NO_DISCHARGE, CALM = (WINDOW, 0, 10000), (WINDOW, 0, 0)


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]

    def advance(seconds, reads=True):
        # Measurements are read at least once a minute, unless Home Assistant is gone.
        for step in [60] * (seconds // 60) + [seconds % 60] if reads else [seconds]:
            now[0] += step
            server.tick(step)
            if reads:
                driver.read({}, NOW)
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(plugin, 'sleep', side_effect=lambda seconds: advance(seconds, reads=False)), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            sofar(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        # Control reads before its first command.
        driver.read({}, NOW)
        yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def planned(driver, watts):
    """A grid charge as control sends it: while the storage declines it, the charge is held instead."""
    try:
        driver.apply(BatteryCommand('grid_charge', watts), {})
    except GridChargeUnavailable:
        driver.apply(HOLD, {})
        return False
    return True


def rounding(server):
    original = server.change
    server.change = lambda values: original({**values, TIMEOUT: 300} if values.get(TIMEOUT) == 310 else values)


def charged(driver, advance, watts):
    """Let control charge until it really does; how long that took."""
    for waited in range(0, 600, 10):
        if planned(driver, watts):
            return waited
        advance(10)
    raise AssertionError('never charged')


def unconfirmed(driver):
    with pytest.raises(ModbusError) as failure:
        driver.release({})
    return failure.value.reason


def refusal(driver, command):
    with pytest.raises(ModbusError) as failure:
        driver.apply(command, {})
    return failure.value.reason


def former(driver):
    """The remembered settings of the device, without what tells which one it is."""
    return {key: value for key, value in driver.held_settings.items() if key not in (plugin.DEVICE, plugin.SHOWN)}


# Reading

@pytest.mark.parametrize('solar,house,battery,expected', [
    (3000, 500, None, {'solar': 3000, 'inverter_ac': 500, 'grid': 0, 'house_total': 500}),
    (3000, 500, 1000, {'solar': 3000, 'inverter_ac': 2000, 'grid': -1500, 'house_total': 500}),
    (0, 1700, -700, {'solar': 0, 'inverter_ac': 700, 'grid': 1000, 'house_total': 1700}),
    (0, 1000, 4000, {'solar': 0, 'inverter_ac': -4000, 'grid': 5000, 'house_total': 1000})])
def test_every_power_has_the_common_sign(solar, house, battery, expected):
    with sofar(solar=solar, house=house) as (driver, server):
        server.forced = battery
        server.balance()
        value = driver.read({}, NOW)
        power = 2500 if battery is None else battery
        assert (value.soc, value.charge, value.discharge) == (50, max(0, power), max(0, -power))
        assert watts(value) == expected and not driver._source_problems and not server.writes


def test_the_sign_the_device_gives_the_ac_power_does_not_matter():
    with sofar(solar=0, house=1000) as (driver, server):
        for word in (100, 65536 - 100):
            server.registers[0x0485] = word
            assert watts(driver.read({}, NOW))['inverter_ac'] == 1000


@pytest.mark.parametrize('mask,solar', [(0xFFFF, 3000 + 200 + 100), (0x03FF, 3000 + 200), (0, None)])
def test_the_pv_power_is_the_sum_of_the_inputs_the_device_has(mask, solar):
    with sofar({0x0583: mask, 0x0589: 20, 0x058F: 10}) as (driver, _):
        value = driver.read({}, NOW)
        assert watts(value)['solar'] == solar and value.soc == 50
        # Without PV the direction of the AC power is not known either.
        assert set(driver._source_problems) == (set() if solar else {'solar', 'inverter_ac', 'house_total'})


def test_a_mask_that_names_every_register_says_nothing():
    everything = {0x0580 + offset: 0xFFFF for offset in range(4)}
    with sofar(everything) as (driver, _):
        assert watts(driver.read({}, NOW))['solar'] is None


def test_several_batteries_are_added_and_an_empty_input_is_left_out():
    with sofar({0x060B: 3900, 0x060D: 65536 - 50, 0x060F: 40, 0x0616: 0}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge) == (45, 2000)


@pytest.mark.parametrize('registers,missing', [
    ({0x0604: 0}, {'battery_soc', 'battery_charge', 'battery_discharge'}), ({0x0608: 101}, {'battery_soc'})])
def test_without_a_battery_or_a_valid_level_the_rest_is_still_read(registers, missing):
    with sofar(registers) as (driver, server):
        value = driver.read({}, NOW)
        assert value.soc is None and (value.charge is None) == ('battery_charge' in missing)
        assert watts(value)['solar'] == 3000 and set(driver._source_problems) == missing
        server.registers.update({0x0604: 4000, 0x0608: 50})
        assert driver.read({}, NOW).soc == 50 and not driver._source_problems


@pytest.mark.parametrize('state,supply', [
    (2, PowerSupplyReading('grid', NOW)), (OFF_GRID, PowerSupplyReading('backup', NOW)),
    (0xFFFF, PowerSupplyReading('unknown', None)), *((state, None) for state in (0, 1, 4, 5, 6, SELF_CHARGING, 8))])
def test_only_a_state_that_says_so_tells_whether_there_is_a_grid(state, supply):
    with sofar({0x0404: state}) as (driver, _):
        assert driver.read({}, NOW).power_supply == supply


@pytest.mark.parametrize('gap', [60, 600])
@pytest.mark.parametrize('state,refreshed', [
    (0, True), (SELF_CHARGING, True), *((state, False) for state in (1, 4, 5, 6, 8))])
def test_a_state_that_may_hide_a_lost_grid_does_not_prolong_the_last_report(state, refreshed, gap):
    later = NOW + timedelta(seconds=gap)
    with sofar() as (driver, server):
        driver.read({}, NOW)
        server.registers[0x0404] = state
        # A report older than two minutes is none any more, and only a state that says so brings a new one.
        expected = PowerSupplyReading('grid', later if refreshed else NOW)
        assert driver.read({}, later).power_supply == (
            expected if gap < 120 else PowerSupplyReading('unknown', None))


@pytest.mark.parametrize('waiting', [0, SELF_CHARGING])
def test_a_grid_report_that_has_expired_does_not_come_back_with_a_waiting_inverter(waiting):
    with sofar() as (driver, server):
        def supply(state, seconds):
            server.registers[0x0404] = state
            return driver.read({}, NOW + timedelta(seconds=seconds)).power_supply.mode
        assert [supply(2, 0), supply(waiting, 110), supply(1, 200), supply(1, 240), supply(waiting, 250),
                supply(waiting, 260)] == ['grid', 'grid', 'grid', 'unknown', 'unknown', 'unknown']
        assert [supply(2, 270), supply(waiting, 280)] == ['grid', 'grid']


def test_backup_pauses_the_control_although_a_measurement_fails():
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        clock = iter(range(1, 10))

        def paused(state):
            server.registers[0x0404] = state
            app.tick(NOW, next(clock))
            return app.backup_paused
        assert not paused(2)
        # The PV power is read after the state.
        server.errors[0x0584] = 4
        assert paused(OFF_GRID)
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', 0x0584)]
        del server.errors[0x0584]
        assert not paused(2)
        server.errors[0x0584] = 4
        assert not paused(2)


def test_backup_power_noticed_right_before_a_command_is_not_forgotten():
    with controlled(solar=0) as (driver, server, advance):
        driver.read({}, NOW)
        driver.apply(HOLD, {})
        server.registers[0x0404] = OFF_GRID
        assert sent(server, driver, CHARGE) == [LEAVE]
        server.registers[0x0404] = 0
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('backup', NOW)
        assert sent(server, driver, CHARGE) == []


def test_the_last_report_about_the_grid_counts_until_the_next_one():
    with controlled({0x0404: 1}) as (driver, server, advance):
        def supply(state):
            server.registers[0x0404] = state
            value = driver.read({}, NOW).power_supply
            return value and value.mode
        assert [supply(state) for state in (1, 2, 1, SELF_CHARGING, OFF_GRID, 1, 4, 2, 0)] == [
            None, 'grid', 'grid', 'grid', 'backup', 'backup', 'backup', 'grid', 'grid']
        # Also when the device has to be recognized again.
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S, reads=False)
        server.requests.clear()
        assert supply(0) == 'grid' and 0x0445 in [address for _, address, _ in server.requests]


def test_a_state_that_is_no_longer_served_is_not_reported_as_grid():
    with sofar() as (driver, server):
        assert driver.read({}, NOW).power_supply.mode == 'grid'
        server.registers[0x0404] = 0xFFFF
        value = driver.read({}, NOW).power_supply
        assert (value.mode, value.sample) == ('unknown', None)
        server.registers[0x0404] = 2
        assert driver.read({}, NOW).power_supply.mode == 'grid'


def test_backup_power_keeps_the_time_of_its_last_report():
    later = NOW + timedelta(seconds=30)
    with sofar({0x0404: OFF_GRID}) as (driver, server):
        driver.read({}, NOW)
        for state in (0, 1, SELF_CHARGING):
            server.registers[0x0404] = state
            assert driver.read({}, later).power_supply == PowerSupplyReading('backup', NOW)


@pytest.mark.parametrize('other', [2, 1], ids=['with the grid', 'without a word about it'])
def test_backup_power_of_one_storage_in_a_group_pauses_the_control_at_once(other):
    with temporary_project_directory() as directory, controlled() as (_, one, _), \
            sofar({0x0404: other}) as (_, two):
        rows = [{'id': str(number), 'name': f'Storage {number}', 'kind': 'battery', 'plugin': 'sofar_modbus',
                 'capacity_wh': 10000, 'charge_w': 5000, 'discharge_w': 5000, 'grid_source': number == 0,
                 'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True}}
                for number, server in enumerate((one, two))]
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = DeviceSite(None, rows)
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        app.tick(NOW, 1)
        before = app.backup_paused
        one.registers[0x0404] = OFF_GRID
        app.tick(NOW, 2)
        assert not before and app.backup_paused
        config.battery.close()


def test_only_backup_pauses_the_control_not_standby_or_a_fault():
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        paused = []
        for clock, state in enumerate((0, 2, 1, SELF_CHARGING, 4, OFF_GRID, 1, 2, 0), 1):
            server.registers[0x0404] = state
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 5 + [True, True, False, False]


@pytest.mark.parametrize('registers,missing', [
    ({0x0606: 0x8000}, {'battery_charge', 'battery_discharge', 'inverter_ac', 'house_total'}),
    ({0x0606: 0x7FFF}, {'battery_charge', 'battery_discharge', 'inverter_ac', 'house_total'}),
    ({0x0586: 0xFFFF}, {'solar', 'inverter_ac', 'house_total'}), ({0x0488: 0x8000}, {'grid', 'house_total'}),
    ({0x0485: 0x7FFF}, {'inverter_ac', 'house_total'}), ({0x0485: 0x7FFF, 0x0586: 0}, {'inverter_ac', 'house_total'})])
def test_a_number_that_is_no_power_is_missing(registers, missing):
    with sofar() as (driver, server):
        server.registers.update(registers)
        value = driver.read({}, NOW)
        powers = {'battery_charge': value.charge, 'battery_discharge': value.discharge, **watts(value)}
        assert {key for key, power in powers.items() if power is None} == missing == set(driver._source_problems)
        assert driver._source_problems['house_total']['reason'] == 'not_reported'


@pytest.mark.parametrize('address,count', [(0x0604, 6), (0x0584, 6), (0x0485, 4)], ids=['battery', 'solar', 'flow'])
def test_an_answer_without_any_figure_is_no_measurement(address, count):
    with sofar() as (driver, server):
        driver.read({}, NOW)
        server.filler, server.empty[address] = 0xFFFF, 2
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'invalid_response'
        assert driver.read({}, NOW).soc == 50


def test_the_grid_meter_can_be_left_to_another_device():
    with sofar(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('registers', [
    text(0x0445, '1234567890ABCD'), {0x0602: 0, 0x0603: 0x000F}, {0x0602: 0, 0x0603: 0x0010}],
    ids=['serial', 'no battery', 'no mask'])
def test_only_hybrid_inverters_of_this_maker_are_accepted(registers):
    with sofar(registers) as (driver, _):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


# Setup

@pytest.mark.parametrize('serial', ['SM2ES104N12345', 'ZP1ES010N12345', 'ZP2ES008N12345', 'ZM2ES106N12345'])
def test_the_same_devices_of_azzurro_are_read_and_controlled(serial):
    with controlled(text(0x0445, serial), solar=0) as (driver, server, _):
        assert driver.read({}, NOW).soc == 50
        assert sent(server, driver, HOLD) == [GUARD, NO_DISCHARGE, ENTER]


def test_the_same_inverter_cannot_be_added_twice():
    rows = [{'id': key, 'name': key, 'kind': 'battery', 'plugin': 'sofar_modbus', 'capacity_wh': 10000,
             'parameters': {'host': host}} for key, host in (('a', 'hybrid.local'), ('b', 'HYBRID.local'))]
    with pytest.raises(DuplicateDevice):
        DeviceSite(None, rows)


@pytest.mark.parametrize('registers,expected', [
    ({}, (20000, 10000, 10000)), ({0x1050: 0}, (None, 10000, 10000)), ({0x06ED: 0}, (20000, None, None)),
    ({0x06C1: 0}, (20000, None, None)), ({0x060B: 3900}, (None, 10000, 10000)),
    ({0x1050: 40000}, (20000, 10000, 10000)), ({0x0604: 520, 0x1050: 5120}, (2560, 10000, 10000)),
    ({0x0604: 520, 0x1050: 480}, (2400, 10000, 10000)), ({0x1050: 200}, (None, 10000, 10000)),
    ({0x0604: 0}, (None, 10000, 10000))],
    ids=['known', 'no voltage', 'no rating', 'rating not served', 'two batteries', 'in 0.01 V',
         'low voltage in 0.01 V', 'low voltage', 'implausible voltage', 'no battery'])
def test_the_setup_takes_size_and_power_from_the_device(registers, expected):
    with sofar(registers, solar=0, house=12000) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(*expected, hybrid=True, grid_meter=True)
        assert driver.power_limits({}) == (None if expected[1] is None else (10000, 10000))
        assert not server.writes
    with sofar(registers) as (driver, server):
        # Without a meter an inverter may give 0 or repeat its own output.
        own = server.registers[0x0485]
        # Nor is a power no inverter has: the measurements would leave it out.
        for output, word in (*((own, word) for word in (0, 0xFFFF, own, 65536 - own, 0x8000, 0x7FFF)), (0x8000, 100)):
            server.registers.update({0x0485: output, 0x0488: word})
            assert driver.nameplate().grid_meter is None and not driver.client.connected
            assert watts(driver.read({}, NOW))['house_total'] is None or word in (0, 0xFFFF, own, 65536 - own)


# Control

def test_without_consent_nothing_is_written():
    with sofar() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


def test_without_a_limit_the_inverter_stays_in_self_consumption():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('command,window,power', [
    (BatteryCommand('limits', 2000, 3000), (-3000, 2000), -1000), (HOLD, (0, 10000), 0),
    (BatteryCommand('limits', 20000, 500.9), (-500, 10000), -500), (CHARGE, (4000, 4000), 4000),
    (BatteryCommand('block_discharge', 5000, 3000), (0, 5000), 0),
    (BatteryCommand('grid_charge', 50), (0, 50), 0)])
def test_a_command_is_a_window_for_the_battery_power(command, window, power):
    with controlled(solar=0, house=1000) as (driver, server, _):
        assert sent(server, driver, command) == [GUARD, (WINDOW, *window), ENTER]
        assert server.battery == power and server.window()[0] == 0


def test_blocked_discharging_leaves_pv_charging_to_the_inverter():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.solar = 4000
        advance(5)
        assert server.battery == 3000 and sent(server, driver, HOLD) == []


def test_only_a_real_change_is_written_and_a_minor_one_waits():
    with controlled() as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 2000, 1500), {})
        assert sent(server, driver, BatteryCommand('limits', 2999, 1500)) == []
        assert sent(server, driver, BatteryCommand('limits', 3000, 1500)) == [(WINDOW, -1500, 3000)]
        assert sent(server, driver, BatteryCommand('limits', 2100, 1500)) == []
        advance(plugin.MINOR_S)
        assert sent(server, driver, BatteryCommand('limits', 2910, 1599)) == []
        assert sent(server, driver, BatteryCommand('limits', 2100, 1500)) == [(WINDOW, -1500, 2100)]
        # Allowing or blocking a direction is never a minor change.
        assert sent(server, driver, BatteryCommand('limits', 2100, 60)) == [(WINDOW, -60, 2100)]
        assert sent(server, driver, BatteryCommand('limits', 2100, 0)) == [(WINDOW, 0, 2100)]
        assert sent(server, driver, FREE) == [LEAVE]
        # The window of the last time is still there.
        assert sent(server, driver, BatteryCommand('limits', 2100, 0)) == [ENTER]


def test_more_discharging_waits_only_while_the_battery_does_not_need_it():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        for house, least, expected in ((1000, 1500, -1500), (1000, 1700, -1500), (1450, 1700, -1700),
                                       (3000, 1800, -1800), (3000, 1700, -1800)):
            server.house = house
            advance(10)
            driver.apply(BatteryCommand('limits', 5000, least), {})
            assert server.window()[1] == expected


def test_switching_between_a_command_and_self_consumption_is_no_lost_command():
    with controlled() as (driver, server, _):
        for _ in range(2 * plugin.ATTEMPTS):
            driver.apply(HOLD, {})
            assert sent(server, driver, FREE) == [LEAVE]


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('limits', 5000, 5000)])
def test_without_a_rated_power_a_command_is_passed_on_as_it_is(command):
    with controlled({0x06ED: 0}) as (driver, server, _):
        assert sent(server, driver, command)[1] == (WINDOW, -command.discharge_w, command.charge_w)


@pytest.mark.parametrize('option,waits', [('strict', False), ('deaf', True)])
def test_firmware_that_takes_the_window_only_in_the_passive_mode_is_switched_first(option, waits):
    with controlled(solar=0) as (driver, server, advance):
        setattr(server, option, True)
        assert [item for item in sent(server, driver, HOLD) if item[0] != WINDOW] == [GUARD, ENTER]
        assert server.writes[-1] == NO_DISCHARGE and server.window() == (0, 0, 10000)
        if waits:
            # An ignored window looks like one that is only shown late.
            assert unconfirmed(driver) == 'readback_mismatch' and server.registers[MODE] == SELF_USE
            advance(plugin.SETTLE_S)
        driver.release({})
        assert server.registers[MODE] == SELF_USE and driver.limits_held is False
        # The tolerated refusal is no failure to be shown.
        assert waits or driver.connection.diagnostics['failure'] is None


def test_a_window_refused_in_the_passive_mode_as_well_leaves_self_consumption():
    with controlled() as (driver, server, _):
        server.refused[WINDOW] = 3
        assert refusal(driver, HOLD) == 'rejected' and server.registers[MODE] == SELF_USE


def test_after_a_refusal_more_is_asked_for_only_while_the_battery_needs_it():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 2000, 3000), {})
        server.ceiling = 5000
        wider = BatteryCommand('limits', 9000, 500)
        assert sent(server, driver, wider) == [(WINDOW, -500, 2000)] and server.battery == -500
        assert driver.connection.diagnostics['failure'] is None
        requests = len(server.requests)
        for _ in range(20):
            advance(60)
            assert sent(server, driver, wider) == []
        assert not [item for item in server.requests[requests:] if item[0] == 16]
        # A charge is no wider window.
        assert sent(server, driver, CHARGE) == [(WINDOW, 4000, 4000)]
        assert sent(server, driver, BatteryCommand('limits', 2000, 500)) == [(WINDOW, -500, 2000)]
        advance(60)
        assert sent(server, driver, wider) == []
        server.solar = 6000
        advance(60)
        assert sent(server, driver, wider) == [] and server.battery == 2000
        server.ceiling = 20000
        advance(10)
        assert sent(server, driver, wider) == [(WINDOW, -500, 9000)] and server.battery == 5000
        # Not even the tighter one is taken: control must not go on.
        server.refused[WINDOW] = 3
        assert refusal(driver, HOLD) == 'rejected'


def test_a_block_is_lifted_at_once_after_a_refusal():
    with controlled(solar=0, house=6000) as (driver, server, advance):
        block, limit = BatteryCommand('block_discharge', 4000, 0), BatteryCommand('limits', 4000, 9000)
        driver.apply(BatteryCommand('limits', 4000, 3000), {})
        server.ceiling = 5000
        assert sent(server, driver, limit) == [] and server.battery == -3000
        driver.apply(block, {})
        assert sent(server, driver, limit) == [(WINDOW, -3000, 4000)] and server.battery == -3000
        # Even that is too much by now: the tighter window stays, until the device takes more.
        driver.apply(block, {})
        server.ceiling = 4000
        server.refused[WINDOW] = 3
        assert sent(server, driver, limit) == [] and server.battery == 0
        server.refused.clear()
        server.ceiling = 20000
        advance(plugin.REFUSED_MOST_S)
        assert sent(server, driver, limit) == [(WINDOW, -9000, 4000)] and server.battery == -6000


def test_a_block_the_device_refuses_to_lift_is_tried_soon_and_then_less_often():
    with controlled(solar=0, house=6000) as (driver, server, advance):
        limit = BatteryCommand('limits', 10000, 9000)
        for _ in range(2):
            driver.apply(HOLD, {})
            server.ceiling, asked = 100, []
            for second in range(0, 400, 10):
                requests = len(server.requests)
                assert sent(server, driver, limit) == [] and server.battery == 0
                asked += [second] * ((16, WINDOW, 6) in server.requests[requests:])
                advance(10)
            assert asked == [0, 10, 20, 40, 70, 110, 160, 220, 280, 340]
            server.ceiling = 20000
            advance(plugin.REFUSED_MOST_S)
            assert sent(server, driver, limit) == [(WINDOW, -9000, 10000)] and server.battery == -6000


def test_a_refusal_concerns_only_what_was_too_much():
    with controlled(solar=1000, house=0) as (driver, server, advance):
        def asks(command):
            requests = len(server.requests)
            driver.apply(command, {})
            return [item for item in server.requests[requests:] if item[:2] == (16, WINDOW)], server.window()[1:]
        # Without a refusal more is allowed at once, needed or not.
        assert asks(BatteryCommand('limits', 2000, 3000))[1] == (-3000, 2000)
        advance(10)
        assert asks(BatteryCommand('limits', 7000, 1000))[1] == (-1000, 7000)
        server.solar = 6000
        advance(plugin.MINOR_S)
        server.ceiling = 7000
        for _ in range(3):
            # Discharging was refused: what the device took before stays known, for charging as well.
            assert asks(BatteryCommand('limits', 1000, 9000))[1] == (-3000, 1000)
            assert asks(BatteryCommand('limits', 7000, 9000))[1] == (-3000, 7000)
            advance(60)
            # The battery is at its charging limit, but that is all the command allows.
            assert asks(BatteryCommand('limits', 1000, 9000)) == ([(16, WINDOW, 6)], (-3000, 1000))
            advance(60)
            assert asks(BatteryCommand('limits', 1000, 9000)) == ([], (-3000, 1000))
        server.refused[WINDOW] = 3
        requests = len(server.requests)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        # No other window makes a charge.
        assert len([item for item in server.requests[requests:] if item[0] == 16]) == 1


@pytest.mark.parametrize('address', [TIMEOUT, WINDOW, MODE])
def test_a_grid_charge_the_device_refuses_at_any_step_does_not_end_control(address):
    with controlled(solar=0) as (driver, server, _):
        # Busy is no refusal: the same command is sent again.
        server.refused[address] = 6
        assert brief_device_failure(pytest.raises(ModbusError, driver.apply, CHARGE, {}).value)
        assert ENTER not in server.writes
        server.refused[address] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not driver.grid_charge_available and server.registers[MODE] == SELF_USE and server.battery <= 0


def test_a_grid_charge_refused_while_discharging_is_blocked_leaves_it_blocked():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[WINDOW] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert sent(server, driver, HOLD) == [] and server.window() == (0, 0, 10000)


def test_a_charge_that_cannot_be_ended_ends_control():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.refused[WINDOW] = 3
        assert refusal(driver, HOLD) == 'rejected'
        driver.release({})
        assert server.registers[MODE] == SELF_USE


# Release and restart

OWN = {TIMEOUT: 60, TIMEOUT + 1: 0, WINDOW + 1: 100, WINDOW + 2: 0xFFFF, WINDOW + 3: 0xFC18, WINDOW + 5: 1000}


def test_the_release_writes_the_former_settings_back_and_only_once():
    with controlled(OWN) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        assert former(driver) == {'timeout_s': 60, 'timeout_action': 0, 'grid_power': 100,
                                              'least_power': -1000, 'greatest_power': 1000}
        server.writes.clear()
        driver.release({})
        # Self-consumption comes first: what follows no longer has an effect.
        assert server.writes == [CALM, LEAVE, (WINDOW, -1000, 1000), (TIMEOUT, 60, 0)]
        assert server.window() == (100, -1000, 1000) and driver.limits_held is False
        driver.release({})
        assert len(server.writes) == 4


def test_the_release_writes_only_what_the_device_did_not_acknowledge_last():
    with controlled({TIMEOUT: plugin.TIMEOUT_S, TIMEOUT + 1: 1, WINDOW + 5: 10000}) as (driver, server, _):
        driver.apply(HOLD, {})
        server.writes.clear()
        driver.release({})
        # The timeout is the one of this plugin, left from before: never the one of the user.
        assert server.writes == [LEAVE, (TIMEOUT, 0, 0)]


NO_WINDOW = {WINDOW + offset: 0xFFFF for offset in range(6)}


@pytest.mark.parametrize('registers,known,after', [
    ({TIMEOUT: 0xFFFF}, (0, 0, 0, 0, 0), [LEAVE, (WINDOW, 0, 0), (TIMEOUT, 0, 0)]),
    ({TIMEOUT: 0xFFFF, TIMEOUT + 1: 0xFFFF}, (0, 0, 0, 0, 0), [LEAVE, (WINDOW, 0, 0), (TIMEOUT, 0, 0)])],
    ids=['no timeout', 'nothing about it'])
def test_a_setting_without_a_figure_is_never_written_back(registers, known, after):
    with controlled(registers) as (driver, server, _):
        driver.apply(HOLD, {})
        assert tuple(former(driver).values()) == known
        server.writes.clear()
        driver.release({})
        assert server.writes == after and driver.limits_held is False


@pytest.mark.parametrize('missing', [NO_WINDOW, {WINDOW + 4: 0xFFFF, WINDOW + 5: 0xFFFF}], ids=['window', 'one power'])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_nothing_is_written_while_the_device_does_not_say_which_window_it_has(command, missing):
    with controlled(solar=0) as (driver, server, _):
        before = dict(server.registers)
        for held in (False, True):
            server.registers.update(missing)
            server.writes.clear()
            assert refusal(driver, command) == 'invalid_response' and not server.writes
            server.registers.update({key: before.get(key, 0) for key in missing})
            driver.apply(command, {})
            assert server.registers[MODE] == PASSIVE
            driver.apply(FREE, {})
        driver.release({})
        assert driver.limits_held is False


@pytest.mark.parametrize('kept,after', [(True, [LEAVE, (WINDOW, -1000, 1000), (TIMEOUT, 60, 0)]),
                                        (False, [LEAVE, (TIMEOUT, 0, 0)])], ids=['remembered', 'only the mark'])
def test_after_a_restart_the_former_settings_are_given_back(kept, after):
    with controlled(OWN) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, server, **({} if kept else {'held_settings': {}}))
        again.enabled = False  # Control has been switched off in the options meanwhile.
        again.release({})
        assert server.writes == after
        again.close()


def restarted(driver, server, **known):
    again = BATTERY_DRIVERS['sofar_modbus'](None, {'host': '127.0.0.1', 'port': driver.client.port,
                                                   'remote_control': True, 'grid_charge_supported': True})
    again.limits_held = known.get('limits_held', driver.limits_held)
    again.held_settings = known.get('held_settings', dict(driver.held_settings))
    try:
        again.read({}, NOW)
    except OSError:
        pass
    server.writes.clear()
    return again


def without_effect(driver, server, advance, command):
    """When the command is sent in full again, in seconds, until control ends."""
    times = []
    for seconds in range(0, 1000, 10):
        driver.read({}, NOW)
        try:
            if sent(server, driver, command):
                assert server.writes[0] == GUARD and ENTER in server.writes
                times.append(seconds)
        except ModbusError as error:
            assert error.reason == 'readback_mismatch' and seconds >= plugin.ATTEMPTS * plugin.EFFECT_S
            return times
        advance(10)
    raise AssertionError('never reported')


def test_after_a_restart_a_command_is_sent_in_full_and_its_effect_is_checked():
    with controlled(solar=0, house=3000) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, server)
        assert sent(server, again, HOLD) == [GUARD, NO_DISCHARGE, ENTER]
        assert dict(again.held_settings)['timeout_s'] == 0
        server.forced = -3000
        server.balance()
        assert len(without_effect(again, server, plugin.sleep, HOLD)) == plugin.ATTEMPTS - 1
        again.close()


def test_a_mode_chosen_at_the_device_meanwhile_is_kept_by_the_release():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        server.registers[MODE] = TIME_OF_USE
        assert refusal(driver, HOLD) == 'storage_mode'
        driver.release({})
        assert server.registers[MODE] == TIME_OF_USE and driver.limits_held is False


def test_without_home_assistant_the_inverter_returns_to_self_consumption():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        # The slowest control cycle, with one of them missed.
        advance(240, reads=False)
        driver.read({}, NOW)
        assert server.battery == 0 and server.registers[MODE] == PASSIVE
        advance(plugin.TIMEOUT_S, reads=False)
        assert server.battery == -1000
        # Home Assistant is back.
        assert sent(server, driver, HOLD) == [GUARD, NO_DISCHARGE, ENTER] and server.battery == 0


@pytest.mark.parametrize('lost,missing', [
    (TIMEOUT, [GUARD, NO_DISCHARGE, ENTER]), (WINDOW, [NO_DISCHARGE, ENTER]), (MODE, [ENTER])])
def test_a_command_with_a_lost_answer_is_completed_by_the_next_one(lost, missing):
    with controlled(solar=0) as (driver, server, _):
        server.refused[lost] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        server.refused.clear()
        assert sent(server, driver, HOLD) == missing
        assert (server.registers[MODE], server.registers[TIMEOUT]) == (PASSIVE, plugin.TIMEOUT_S)
        assert server.window() == (0, 0, 10000)
        driver.release({})
        assert (server.registers[MODE], server.registers[TIMEOUT], server.window()) == (SELF_USE, 0, (0, 0, 0))


def test_after_a_lost_answer_the_former_command_is_sent_again():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[WINDOW] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        assert sent(server, driver, HOLD) == [NO_DISCHARGE] and server.battery == 0


# A fault, another inverter

@pytest.mark.parametrize('state', [4, 5])
def test_an_inverter_with_a_fault_gets_no_command_but_is_released(state):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[0x0404] = state
        advance(10)
        server.writes.clear()
        for command in (HOLD, FREE, CHARGE):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {})
            assert failure.value.reason == 'storage_fault' and pauses_control(failure.value) and not server.writes
        driver.release({})
        assert server.writes[0] == LEAVE and driver.limits_held is False
        server.registers[0x0404] = 2
        advance(10)
        assert ENTER in sent(server, driver, HOLD)


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_another_inverter_at_the_address_does_not_get_the_settings_of_the_former_one(restart):
    with controlled(OWN, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        mine, theirs = dict(server.registers), {**text(0x0445, 'SP1ES010N99999'), MODE: SELF_USE, TIMEOUT: 90,
                                                WINDOW + 1: 0, WINDOW + 3: 0, WINDOW + 5: 2000}
        server.registers.update(theirs)
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S, reads=False)
        if restart:
            driver = restarted(driver, server)
        server.writes.clear()
        for _ in range(2):
            assert unconfirmed(driver) == 'device_identity' and not server.writes and driver.limits_held is True
        # Taken over by the user, it is commanded like any other one, and gets back its own settings. But not with what
        # was measured at the former one.
        if not restart:
            assert refusal(driver, CHARGE) == 'invalid_response' and not server.writes
            driver.read({}, NOW)
        driver.apply(HOLD, {})
        assert server.battery == 0 and former(driver)['timeout_s'] == 90
        released(driver, advance, 60)
        assert server.registers[TIMEOUT] == 90 and server.window() == (0, 0, 2000)
        driver.apply(HOLD, {})
        server.registers.update(mine)
        driver.close()


def test_remembered_settings_that_are_no_registers_are_not_written():
    with controlled(OWN) as (driver, server, _):
        driver.apply(HOLD, {})
        broken = {'timeout_s': -5, 'timeout_action': 0, 'grid_power': 0, 'least_power': 1 << 40, 'greatest_power': 0}
        again = restarted(driver, server, held_settings=broken)
        again.release({})
        assert server.writes == [LEAVE, (TIMEOUT, 0, 0)] and again.limits_held is False
        again.close()


# Data loggers: late display, answers with zeros, an unreadable mark

def released(driver, advance, seconds, most=3600):
    """Release in every cycle until it is confirmed; how long that took."""
    for waited in range(0, most, seconds):
        try:
            driver.release({})
            return waited
        except ModbusError as error:
            assert error.reason == 'readback_mismatch' and driver.limits_held is True
            advance(seconds)
    raise AssertionError('never confirmed')


@pytest.mark.parametrize('lag', [0, 2, 8, 60, 300])
def test_settings_shown_late_change_no_command_and_never_become_the_former_ones(lag):
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        for _ in range(3):
            for command, power in ((HOLD, 0), (FREE, -1000), (CHARGE, 4000), (HOLD, 0)):
                if command == CHARGE and not planned(driver, 4000):
                    # Not before the device shows that the charge would end on its own.
                    assert lag > plugin.CONFIRM_S and server.battery == 0
                    command, power = HOLD, 0
                else:
                    driver.apply(command, {})
                assert server.battery == power
                advance(10)
                assert sent(server, driver, command) == []
                advance(10)
            former = dict(driver.held_settings)
            assert former['least_power'] == -1000 and former['timeout_s'] == 60
            # Released, but taken back at once: the settings of the user stay known.
            try:
                driver.release({})
            except ModbusError:
                driver.apply(HOLD, {})
                assert dict(driver.held_settings) == former
            assert (released(driver, advance, 10) > 0) == (lag > plugin.CONFIRM_S)
            assert (server.registers[MODE], server.registers[TIMEOUT]) == (SELF_USE, 60)
            assert server.window() == (100, -1000, 1000) and driver.limits_held is False


def test_a_display_that_already_shows_the_former_settings_does_not_replace_the_release():
    with controlled(OWN) as (driver, server, advance):
        server.lag = 300
        driver.apply(HOLD, {})
        server.writes.clear()
        # What is shown may be from before the command: it proves nothing until it had time to change.
        assert released(driver, advance, 10) >= plugin.SETTLE_S - 10
        assert server.writes == [LEAVE, (WINDOW, -1000, 1000), (TIMEOUT, 60, 0)]


def test_a_display_that_never_changes_causes_few_writes():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(60)
        server.lag = 10**6
        server.writes.clear()
        reasons = {unconfirmed(driver) for _ in range(30) if advance(60) is None}
        # Then it is only reported: the user may have changed the mode meanwhile.
        assert reasons == {'readback_mismatch'}
        assert server.writes == [LEAVE] + [(WINDOW, 0, 0), (TIMEOUT, 0, 0)] * plugin.ATTEMPTS
        assert driver.limits_held is True
        # After another command it starts anew.
        server.lag = 0
        driver.apply(HOLD, {})
        server.ignored[MODE] = 1
        released(driver, advance, 60)
        assert server.registers[MODE] == SELF_USE


def test_a_command_that_was_shown_and_has_ended_is_released_at_once():
    with controlled(OWN) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.apply(HOLD, {})
        server.change({MODE: SELF_USE})
        driver.release({})
        assert driver.limits_held is False


def test_a_timeout_the_user_changes_after_the_release_stays():
    with controlled(OWN) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.ignored[TIMEOUT] = 1
        assert unconfirmed(driver) == 'readback_mismatch'
        server.write(TIMEOUT, (900, 1))
        server.writes.clear()
        released(driver, advance, 60)
        assert not server.writes and server.registers[TIMEOUT] == 900


def test_right_after_a_restart_a_late_display_does_not_confirm_the_release():
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        advance(plugin.SETTLE_S)
        server.lag = 300
        driver.apply(HOLD, {})
        again = restarted(driver, server)
        server.ignored[MODE] = 1
        # Self-consumption is what it was before the command; the release was not carried out.
        assert unconfirmed(again) == 'readback_mismatch' and server.registers[MODE] == PASSIVE
        for _ in range(100):
            advance(10)
            try:
                again.release({})
            except ModbusError:
                continue
            break
        assert server.registers[MODE] == SELF_USE and server.battery == -1000 and again.limits_held is False


def test_later_after_a_restart_self_consumption_needs_no_time_to_be_released():
    with controlled(OWN) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.change({MODE: SELF_USE})
        again = restarted(driver, server)
        advance(plugin.SETTLE_S)
        again.release({})
        assert again.limits_held is False


def test_an_outage_without_a_limit_causes_no_write():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(FREE, {})
        advance(plugin.TIMEOUT_S, reads=False)
        driver.read({}, NOW)
        assert sent(server, driver, FREE) == []


@pytest.mark.parametrize('ignored,lag', [(1, 0), (2, 0), (1, 60), (1, 300)])
@pytest.mark.parametrize('command', [HOLD, FREE], ids=['hold', 'free'])
def test_a_mode_the_device_acknowledges_without_following_is_written_again(command, ignored, lag):
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        driver.apply(HOLD, {})
        server.ignored[MODE] = ignored
        if command == FREE:
            driver.apply(FREE, {})
        # The timeout is the safeguard for as long as the passive mode is not over.
        assert unconfirmed(driver) == 'readback_mismatch' and server.registers[TIMEOUT] == plugin.TIMEOUT_S
        assert released(driver, advance, 10) > 0
        assert server.battery == -1000 and server.registers[TIMEOUT] == 60


@pytest.mark.parametrize('lag', [0, 60, 300])
def test_a_former_timeout_the_device_acknowledges_without_taking_it_is_written_again(lag):
    with controlled(OWN) as (driver, server, advance):
        server.lag = lag
        driver.apply(HOLD, {})
        server.ignored[TIMEOUT] = 1
        assert released(driver, advance, 10) > 0
        assert server.registers[TIMEOUT] == 60


@pytest.mark.parametrize('filler', [0, 0xFFFF])
@pytest.mark.parametrize('address', [0x0404, 0x0445, 0x0485, 0x0580, 0x0584, 0x0600, 0x0604, 0x06C0, 0x06ED, MODE,
                                     TIMEOUT, WINDOW])
def test_a_single_empty_answer_goes_unnoticed(address, filler):
    with controlled(solar=2000, house=3000) as (driver, server, advance):
        server.filler = filler
        expected = driver.read({}, NOW)
        for command in (FREE, HOLD, FREE):
            driver.connection.identified = None
            server.empty[address] = 1
            driver.apply(command, {})
            advance(plugin.SETTLE_S)
            server.empty[address] = 1
            assert sent(server, driver, command) == []
        assert driver.read({}, NOW) == expected and server.registers[MODE] == SELF_USE


@pytest.mark.parametrize('filler', [0, 0xFFFF])
@pytest.mark.parametrize('address', [0x0445, 0x0600])
def test_a_device_that_answers_without_content_for_a_while_is_asked_again(address, filler):
    with controlled() as (driver, server, _):
        driver.connection.identified = None
        server.empty[address], server.filler = 4, filler
        for action in (lambda: driver.read({}, NOW), lambda: driver.apply(HOLD, {})):
            with pytest.raises(DeviceReadError):
                action()
        assert driver.read({}, NOW).soc == 50 and sent(server, driver, FREE) == []


@pytest.mark.parametrize('filler', [0, 0xFFFF])
@pytest.mark.parametrize('addresses', [
    (0x0445,), (0x0600,), (0x0404,), (0x06C0,), (MODE,), (TIMEOUT,), (WINDOW,),
    (0x0445, 0x0404, 0x0485, 0x0580, 0x0584, 0x0600, 0x0604, 0x06C0, 0x06ED, MODE, TIMEOUT, WINDOW)],
    ids=['serial', 'inputs', 'state', 'rating', 'mode', 'timeout', 'window', 'all'])
def test_a_data_logger_without_content_never_ends_control(addresses, filler):
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        held = dict(driver.held_settings)
        # Zeros next to a serial number are what the device says.
        content = filler == 0 and addresses in ((MODE,), (WINDOW,))
        server.empty, server.filler = dict.fromkeys(addresses, 1000), filler
        for _ in range(0 if content else 3):
            driver.client.close()
            advance(modbus_device.IDENTITY_RECHECK_S + 1, reads=False)
            for action in (lambda: driver.read({}, NOW), lambda: driver.apply(HOLD, {})):
                try:
                    action()
                except DeviceReadError as error:
                    assert error.reason == 'invalid_response'
                assert {**driver.held_settings, **held} == dict(driver.held_settings)
        server.empty = {}
        driver.read({}, NOW)
        assert released(driver, advance, 10) < 30
        assert server.registers[MODE] == SELF_USE and server.registers[TIMEOUT] == 60


def test_a_mode_without_a_figure_ends_neither_control_nor_the_release():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        server.filler = 0xFFFF
        for action in (lambda: driver.apply(HOLD, {}), lambda: driver.release({})):
            server.empty[MODE] = 2
            with pytest.raises(DeviceReadError):
                action()
        driver.release({})
        assert server.registers[MODE] == SELF_USE and driver.limits_held is False


@pytest.mark.parametrize('filler', [0, 0xFFFF])
def test_a_release_is_not_confirmed_by_a_data_logger_that_answers_nothing(filler):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.ignored, server.filler = {MODE: 1}, filler
        server.empty = {address: 1000 for address in (MODE, TIMEOUT, WINDOW, 0x0445)}
        for _ in range(3):
            assert unconfirmed(driver) == 'invalid_response' and driver.limits_held is True
        server.empty = {}
        released(driver, advance, 60)
        assert server.registers[MODE] == SELF_USE and server.battery == -3000


def test_a_passive_mode_of_this_plugin_at_another_inverter_is_taken_over():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        # The new one was controlled at its former address until a moment ago.
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S, reads=False)
        server.registers.update({**text(0x0445, 'SP1ES010N99999'), MODE: PASSIVE, WINDOW + 2: 0xFFFF,
                                 WINDOW + 3: 0xF448})
        driver.read({}, NOW)
        driver.apply(HOLD, {})
        assert server.registers[MODE] == PASSIVE and server.window()[1] == 0


@pytest.mark.parametrize('filler', [0, 0xFFFF])
def test_no_timeout_is_only_confirmed_while_the_device_gives_its_serial_number(filler):
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        server.empty, server.filler = {TIMEOUT: 1000, 0x0445: 1000}, filler
        assert unconfirmed(driver) == 'invalid_response' and driver.limits_held is True
        server.empty = {}
        driver.release({})
        assert driver.limits_held is False


def test_masks_the_device_gave_no_answer_for_are_asked_again():
    with controlled() as (driver, server, _):
        driver.connection.identified = None
        server.empty.update({0x0580: 2, 0x06C0: 2})
        assert watts(driver.read({}, NOW))['solar'] is None and driver.power_limits({}) is None
        assert watts(driver.read({}, NOW))['solar'] == 3000 and driver.power_limits({}) == (10000, 10000)


def test_without_a_readable_mark_nothing_is_taken_for_the_settings_of_the_user():
    with controlled(OWN, solar=0) as (driver, server, _):
        driver.limits_held = None
        driver.release({})
        assert not server.writes and driver.limits_held is None
        driver.apply(HOLD, {})
        assert driver.limits_held is True and former(driver) == {}
        for command in (HOLD, FREE):
            again = restarted(driver, server, limits_held=None, held_settings={})
            # The passive mode with this timeout is from before the restart.
            again.apply(command, {})
            assert again.limits_held is True and former(again) == {}
            driver.apply(HOLD, {})
            driver.sent.clear()
            driver.apply(HOLD, {})
            again.close()
        again = restarted(driver, server, limits_held=None, held_settings={})
        server.refused[TIMEOUT] = 6
        assert unconfirmed(again) == 'rejected' and server.writes == [LEAVE]
        server.refused.clear()
        again.release({})
        assert server.writes == [LEAVE, (TIMEOUT, 0, 0)] and again.limits_held is None
        again.release({})
        assert len(server.writes) == 2
        server.registers.update({MODE: PASSIVE, TIMEOUT: 60})
        assert refusal(again, HOLD) == 'forcible_foreign'
        again.release({})
        assert len(server.writes) == 2
        again.close()


@pytest.mark.parametrize('command', [HOLD, FREE], ids=['hold', 'free'])
def test_a_passive_mode_left_under_another_address_is_ended_by_the_release(command):
    left = {MODE: PASSIVE, TIMEOUT: plugin.TIMEOUT_S, TIMEOUT + 1: 1}
    with controlled(left, solar=0, house=1000) as (driver, server, _):
        assert server.battery == 0
        driver.apply(command, {})
        assert driver.limits_held is True and former(driver) == {}
        driver.release({})
        assert server.battery == -1000 and server.registers[TIMEOUT] == 0 and driver.limits_held is False


def test_a_window_left_under_another_address_does_not_become_one_of_the_user():
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 0, 3000), {})
        # The device gets a new address only after its passive mode has ended on its own.
        advance(plugin.TIMEOUT_S, reads=False)
        again = restarted(driver, server, limits_held=False, held_settings={})
        again.apply(HOLD, {})
        assert former(again) == {'timeout_s': 0, 'timeout_action': 0}
        released(again, advance, 60)
        assert server.battery == -1000 and server.registers[TIMEOUT] == 0
        again.close()


@pytest.mark.parametrize('held', [True, None])
def test_a_release_that_is_complete_needs_no_device(held):
    with controlled() as (driver, server, _):
        driver.limits_held = held
        for _ in range(2):
            driver.apply(HOLD, {})
            driver.limits_held = held
            driver.release({})
            assert server.registers[MODE] == SELF_USE
            requests = len(server.requests)
            driver.release({})
            assert len(server.requests) == requests


# Other controls

@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_another_control_that_took_over_is_left_alone(restart):
    with controlled(OWN, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(TIMEOUT, (900, 1))
        server.write(WINDOW, (0, 0, 0, 2000, 0, 2000))
        advance(plugin.SETTLE_S)
        if restart:
            driver = restarted(driver, server)
            assert refusal(driver, HOLD) == 'forcible_foreign'
        server.writes.clear()
        driver.release({})
        assert not server.writes and server.battery == 2000 and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
@pytest.mark.parametrize('window', [(0, 100, 0, 0, 0, 2000), (0, 0, 0, 2000, 0, 2000)], ids=['grid', 'battery'])
def test_another_control_found_once_is_left_alone_until_it_has_ended(window, restart):
    with controlled(OWN, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.write(WINDOW, window)
        assert refusal(driver, HOLD) == 'forcible_foreign'
        # It goes on with a window that this plugin might have sent as well.
        server.write(WINDOW, (0,) * 6)
        if restart:
            driver = restarted(driver, server)
        server.writes.clear()
        for _ in range(3):
            assert unconfirmed(driver) == 'forcible_foreign' and refusal(driver, FREE) == 'forcible_foreign'
            advance(60)
        assert not server.writes and driver.limits_held is True
        server.write(MODE, (SELF_USE,))
        server.writes.clear()
        driver.release({})
        # Its mode and window stay, the timeout of this plugin does not.
        assert server.writes == [(TIMEOUT, 60, 0)] and driver.limits_held is False
        driver.close()


def test_another_control_that_has_ended_is_forgotten_with_the_next_command():
    with controlled(OWN, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(WINDOW, (0, 0, 0, 2000, 0, 2000))
        advance(plugin.SETTLE_S)
        assert refusal(driver, HOLD) == 'forcible_foreign'
        server.write(MODE, (SELF_USE,))
        driver.apply(HOLD, {})
        advance(10)
        server.write(WINDOW, (0,) * 6)
        driver.apply(HOLD, {})
        released(driver, advance, 60)
        assert server.battery == -3000 and server.window() == (100, -1000, 1000)


def test_a_control_wrongly_taken_for_another_one_is_ended_by_the_release():
    with controlled(OWN, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.write(WINDOW, (0, 0, 0, 2000, 0, 2000))
        assert refusal(driver, HOLD) == 'forcible_foreign'
        server.write(WINDOW, (0, 0, 0, 0, 0, 10000))
        # Not even an outage in between makes the last window of this plugin that of another control.
        advance(plugin.TIMEOUT_S, reads=False)
        server.write(MODE, (PASSIVE,))
        released(driver, advance, 60)
        assert server.battery == -3000 and server.window() == (100, -1000, 1000)


def test_an_empty_answer_is_not_the_window_of_another_control():
    with controlled(OWN) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.empty, server.filler = {WINDOW: 2}, 0xFFFF
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert sent(server, driver, HOLD) == [] and plugin.FOREIGN not in driver.held_settings


@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_the_release_goes_on_although_the_device_does_not_say_which_window_it_has(command, restart):
    with controlled(OWN, solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        advance(plugin.SETTLE_S)
        server.empty, server.filler = {WINDOW: 1000}, 0xFFFF
        known = driver
        if restart:
            driver = restarted(driver, server)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'invalid_response' and not server.writes
        # The passive mode ends, but it is not confirmed before the device shows its former window.
        assert unconfirmed(driver) == 'invalid_response' and driver.limits_held is True
        assert server.writes[:2] == ([CALM, LEAVE] if restart or command == CHARGE else [LEAVE, (WINDOW, -1000, 1000)])
        assert server.battery == -3000
        server.empty = {}
        released(driver, advance, 10)
        assert server.window() == (100, -1000, 1000) and server.registers[TIMEOUT] == 60
        if restart:
            known.close()


@pytest.mark.parametrize('timeout,noted', [(60, False), (plugin.TIMEOUT_S, True)], ids=['its timeout', 'noted before'])
def test_another_control_is_not_ended_while_the_device_does_not_say_which_window_it_has(timeout, noted):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.change({MODE: PASSIVE, TIMEOUT: timeout, WINDOW + 1: 500, WINDOW + 5: 3000})
        if noted:
            assert refusal(driver, HOLD) == 'forcible_foreign'
        server.empty, server.filler = {WINDOW: 1000}, 0xFFFF
        server.writes.clear()
        for _ in range(3):
            try:
                driver.release({})
            except ModbusError as error:
                assert error.reason in ('invalid_response', 'forcible_foreign')
        assert not server.writes and server.registers[MODE] == PASSIVE


def test_right_after_a_restart_a_window_no_command_of_this_plugin_has_is_that_of_another_control():
    with controlled(OWN, solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.write(WINDOW, (0, 100, 0, 0, 0, 2000))
        again = restarted(driver, server)
        assert unconfirmed(again) == 'forcible_foreign' and refusal(again, HOLD) == 'forcible_foreign'
        assert not server.writes
        again.close()


@pytest.mark.parametrize('settings', [{}, {'least_power': 0}, {'timeout_s': 1 << 20, 'timeout_action': 0}])
def test_a_passive_mode_nothing_is_known_about_is_neither_ended_nor_forgotten(settings):
    with controlled(OWN, solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(TIMEOUT, (900, 1))
        again = restarted(driver, server, held_settings=settings)
        for _ in range(2):
            assert unconfirmed(again) == 'storage_mode' and refusal(again, HOLD) == 'storage_mode'
        assert not server.writes and again.limits_held is True
        # The user ends it at the inverter.
        server.write(MODE, (SELF_USE,))
        released(again, advance, 60)
        assert again.limits_held is False and server.registers[TIMEOUT] == 900
        again.close()


@pytest.mark.parametrize('shown', [(900, 0), (0, 0)], ids=['former', 'none'])
@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
def test_a_device_that_did_not_keep_the_timeout_is_released_as_well(restart, shown):
    with controlled({**OWN, TIMEOUT: 900}, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(TIMEOUT, shown)
        advance(plugin.SETTLE_S)
        if restart:
            driver = restarted(driver, server)
        released(driver, advance, 60)
        assert server.battery == -3000 and driver.limits_held is False
        driver.close()


def test_a_device_that_rounds_the_timeout_is_not_left_in_the_passive_mode():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        original = server.change
        server.change = lambda values: original({**values, TIMEOUT: 300} if values.get(TIMEOUT) == 310 else values)
        reasons = []
        for _ in range(60):
            try:
                driver.apply(HOLD, {})
            except ModbusError as error:
                reasons.append(error.reason)
                break
            advance(60)
        assert reasons == [] and server.battery == 0
        released(driver, advance, 10)
        assert server.battery == -3000


@pytest.mark.parametrize('rounds', [False, True], ids=['none', 'rounded'])
def test_the_former_timeout_returns_even_if_the_device_kept_another_than_the_one_sent(rounds):
    with controlled(OWN) as (driver, server, advance):
        if rounds:
            rounding(server)
        driver.apply(HOLD, {})
        if not rounds:
            server.change({TIMEOUT: 0, TIMEOUT + 1: 0})
        released(driver, advance, 10)
        assert (server.registers[TIMEOUT], server.registers[TIMEOUT + 1]) == (60, 0)
        assert server.window() == (100, -1000, 1000) and driver.limits_held is False


@pytest.mark.parametrize('mode,timeout,reason', [
    (PASSIVE, 300, 'forcible_foreign'), (PASSIVE, 0, 'forcible_foreign'), (TIME_OF_USE, 300, 'storage_mode'),
    (4, 300, 'storage_mode')])
def test_a_battery_driven_by_something_else_is_not_commanded(mode, timeout, reason):
    action = plugin.PREVIOUS_MODE if timeout else 0
    with controlled({MODE: mode, TIMEOUT: timeout, TIMEOUT + 1: action}) as (driver, server, _):
        assert [refusal(driver, command) for command in (HOLD, CHARGE, FREE)] == [reason] * 3
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('change', [
    lambda server: server.write(WINDOW, (0, 0, 0, 100, 0, 200)),
    lambda server: server.write(TIMEOUT, (900, 1)) or server.write(WINDOW, (0, 0, 0, 100, 0, 200))],
    ids=['window', 'both'])
def test_another_control_that_takes_over_is_noticed_before_the_next_write(change, lag):
    for command in (HOLD, CHARGE):
        with controlled(solar=0) as (driver, server, advance):
            server.lag = lag
            advance(plugin.SETTLE_S)
            driver.apply(command, {}) if command == HOLD else charged(driver, advance, 4000)
            advance(10)
            change(server)
            for _ in range(lag // 10):
                driver.apply(command, {})
                advance(10)
            server.writes.clear()
            assert refusal(driver, BatteryCommand('grid_charge', 7000)) == 'forcible_foreign'
            assert refusal(driver, FREE) == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('timeout', [(900, 1), (300, 1), (310, 0)], ids=['longer', 'shorter', 'without an end'])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_a_command_whose_timeout_something_else_changes_gets_its_own_back(command, timeout, lag):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        driver.apply(command, {}) if command == HOLD else charged(driver, advance, 4000)
        advance(lag + 10)
        server.write(TIMEOUT, timeout)
        for _ in range(0, plugin.SETTLE_S + 2 * lag + 30, 10):
            driver.apply(HOLD, {}) if command == HOLD else planned(driver, 4000)
            advance(10)
        assert server.registers[TIMEOUT] == plugin.TIMEOUT_S and server.registers[TIMEOUT + 1] == plugin.PREVIOUS_MODE
        assert server.registers[MODE] == PASSIVE and server.battery == (4000 if command == CHARGE else 0)


@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_a_command_whose_timeout_something_else_changes_is_ended_by_the_release(command, lag):
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        driver.apply(command, {}) if command == HOLD else charged(driver, advance, 4000)
        advance(lag + 10)
        server.write(TIMEOUT, (900, 1))
        advance(lag + 1)
        released(driver, advance, 10)
        assert server.registers[MODE] == SELF_USE and server.battery == -1000
        # That timeout is not one of this plugin.
        assert server.registers[TIMEOUT] == 900 and server.window() == (100, -1000, 1000)


def test_a_window_the_device_cuts_is_an_own_one_although_it_is_first_shown_with_another_timeout():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        write = server.write
        server.write = lambda address, words: write(address, words if address != WINDOW else (*words[:5], 5000))
        server.lag = 60
        driver.apply(HOLD, {})
        server.change({TIMEOUT: 900})
        advance(61)
        driver.apply(HOLD, {})
        released(driver, advance, 10)
        assert server.registers[MODE] == SELF_USE


def test_a_known_window_with_another_timeout_is_that_of_another_control_once_the_own_command_has_ended():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(10)
        for _ in range(2):
            driver.apply(FREE, {})
            advance(60)
        server.write(WINDOW, (0, 0, 0, 0, 0, 10000))
        server.write(TIMEOUT, (900, 1))
        server.write(MODE, (PASSIVE,))
        server.writes.clear()
        assert refusal(driver, FREE) == refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_a_window_replaced_long_ago_with_another_timeout_is_that_of_another_control():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(10)
        for _ in range(0, plugin.SETTLE_S + 60, 60):
            driver.apply(CHARGE, {})
            advance(60)
        server.write(WINDOW, (0, 0, 0, 0, 0, 10000))
        server.write(TIMEOUT, (900, 1))
        server.writes.clear()
        assert refusal(driver, CHARGE) == 'forcible_foreign' and not server.writes


def test_the_window_found_before_the_first_command_is_not_one_that_was_sent():
    with controlled({WINDOW + 5: 3000}, solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(WINDOW, (0, 0, 0, 0, 0, 3000))
        server.write(TIMEOUT, (900, 1))
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_a_window_sent_before_a_release_does_not_count_afterwards():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        advance(plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        advance(10)
        released(driver, advance, 10)
        driver.apply(HOLD, {})
        advance(10)
        server.write(WINDOW, (0, 0, 0, 4000, 0, 4000))
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_a_window_shown_late_is_written_once():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 60
        assert charged(driver, advance, 4000) == 60
        advance(120)
        assert sent(server, driver, BatteryCommand('grid_charge', 7000)) == [(WINDOW, 7000, 7000)]


@pytest.mark.parametrize('lag', [0, 60, 300])
def test_an_earlier_window_shown_late_is_not_taken_for_another_control(lag):
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        advance(plugin.SETTLE_S)
        for number in range(60):
            # Another window every 30 s, a release every 5 minutes and a restart now and then.
            if number % 10 == 9:
                released(driver, advance, 10)
            if number % 25 == 24:
                driver = restarted(driver, server)
            power = 1000 + 1000 * (number % 8) + 10 * (number // 8)
            try:
                charging = planned(driver, power)
            except DeviceReadError:
                # What it shows may still be in effect, for all that is known after a restart.
                assert lag and number >= 24 and server.registers[MODE] == SELF_USE
                charging = None
            assert charging or lag
            advance(30, reads=False)
            driver.read({}, NOW)
            assert server.battery == (-1000 if charging is None else power if charging else 0)


@pytest.mark.parametrize('last', [HOLD, FREE], ids=['held', 'without a limit'])
def test_a_window_from_before_a_restart_that_the_device_keeps_is_not_blamed_on_another_control(last):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(last, {})
        again = restarted(driver, server)
        if last == FREE:
            advance(plugin.SETTLE_S)
        server.ignored = {WINDOW: 1000}
        with pytest.raises(ModbusError) as failure:
            for number in range(200):
                again.apply(BatteryCommand('block_discharge', 3000 - 1000 * (number % 2), 0), {})
                advance(11)
                again.read({}, NOW)
        assert failure.value.reason == 'readback_mismatch' and number > 50
        again.close()


def test_a_window_the_user_set_before_a_command_may_be_shown_late():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        released(driver, advance, 60)
        server.write(WINDOW, (0, 0, 0xFFFF, 0xFE0C, 0, 500))
        advance(plugin.SETTLE_S)
        server.lag = 300
        driver.apply(HOLD, {})
        for _ in range(60):
            advance(11)
            assert sent(server, driver, HOLD) == []


def test_a_window_the_device_cuts_is_kept_and_not_blamed_on_another_control():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        original = server.write
        server.write = lambda address, words: original(
            address, (*words[:4], 0, min(words[5], 6000)) if address == WINDOW else words)
        advance(plugin.SETTLE_S)
        for number in range(500):
            advance(11)
            driver.apply(BatteryCommand('block_discharge', 9000 - 1000 * (number % 2), 0), {})
            driver.apply(BatteryCommand('limits', 8000, 1000 + 1000 * (number % 3)), {})
        driver.apply(HOLD, {})
        for _ in range(500):
            advance(11)
            assert sent(server, driver, HOLD) == []


def test_a_window_the_device_cuts_does_not_hide_a_later_one_it_ignores():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        original = server.write
        server.write = lambda address, words: original(
            address, (*words[:4], 0, min(words[5], 6000)) if address == WINDOW else words)
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.ignored = {WINDOW: 1000}
        with pytest.raises(ModbusError) as failure:
            for number in range(200):
                driver.apply(BatteryCommand('block_discharge', 3000 - 1000 * (number % 2), 0), {})
                advance(11)
        assert failure.value.reason == 'readback_mismatch' and number > 50


@pytest.mark.parametrize('minutes,reasons', [(10, []), (70, ['forcible_foreign'])])
def test_a_window_of_this_plugin_is_known_for_an_hour(minutes, reasons):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', 1000), {})
        advance(10)
        for _ in range(minutes):
            driver.apply(CHARGE, {})
            advance(60)
        # A device that restarts may go back to it; later on it is that of another control.
        server.write(WINDOW, (0, 0, 0, 1000, 0, 1000))
        assert reasons == ([refusal(driver, CHARGE)] if reasons else [])
        if not reasons:
            driver.apply(CHARGE, {})
            assert server.battery == 4000


@pytest.mark.parametrize('window', [(0,) * 6, (0, 100, 0xFFFF, 0xFC18, 0, 1000)], ids=['default', 'former'])
def test_a_device_that_goes_back_to_its_own_window_is_not_blamed_on_another_control(window):
    with controlled(OWN, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for _ in range(3):
            advance(plugin.LOST_S)
            driver.apply(CHARGE, {})
        server.write(WINDOW, window)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_passive_mode_left_behind_is_taken_over_whenever_control_is_switched_on():
    left = {MODE: PASSIVE, TIMEOUT: plugin.TIMEOUT_S, TIMEOUT + 1: 1, WINDOW + 5: 7000}
    with controlled(left, solar=0) as (driver, server, advance):
        advance(2 * plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('lag', [0, 60])
def test_an_unchanged_command_stays_one_of_this_plugin(lag):
    with controlled(solar=0) as (driver, server, advance):
        server.lag = lag
        charged(driver, advance, 5000)
        server.ceiling = 5000
        advance(plugin.LOST_S - 600)
        # Refused: the former window stays in effect.
        with pytest.raises(plugin.GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        for _ in range(3):
            advance(plugin.LOST_S // 2)
            driver.apply(BatteryCommand('grid_charge', 5000), {})
        assert server.battery == 5000 and not driver.lost


@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
@pytest.mark.parametrize('change,reason', [
    (lambda server: server.write(WINDOW, (0,) * 6), 'readback_mismatch'),
    (lambda server: server.write(TIMEOUT, (0, 0)), 'readback_mismatch'),
    (lambda server: server.write(MODE, (SELF_USE,)), 'readback_mismatch')], ids=['window', 'timeout', 'mode'])
def test_a_command_the_device_does_not_keep_is_not_repeated_forever(change, reason, command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        settings = dict(server.registers)
        for _ in range(plugin.ATTEMPTS - 1):
            advance(plugin.SETTLE_S)
            change(server)
            driver.apply(command, {})
            assert all(server.registers[key] == settings[key] for key in (MODE, TIMEOUT, WINDOW + 3, WINDOW + 5))
        advance(plugin.SETTLE_S)
        change(server)
        server.writes.clear()
        assert [refusal(driver, command) for _ in range(3)] == [reason] * 3 and not server.writes
        released(driver, advance, 60)
        driver.apply(command, {})
        # Hours apart, the same happens now and then: a gateway that restarts at night.
        for _ in range(2 * plugin.ATTEMPTS):
            advance(plugin.LOST_S)
            change(server)
            driver.apply(command, {})


def test_a_passive_mode_that_comes_back_is_ended_only_a_few_times():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(FREE, {})
        reasons = []
        for _ in range(plugin.ATTEMPTS):
            advance(plugin.SETTLE_S)
            server.write(MODE, (PASSIVE,))
            try:
                driver.apply(FREE, {})
                assert server.registers[MODE] == SELF_USE
            except ModbusError as error:
                reasons.append(error.reason)
        assert reasons == ['readback_mismatch']


# One check before the passive mode

@pytest.mark.parametrize('reads', [True, False], ids=['while it is read', 'during an outage'])
def test_a_timeout_the_device_has_lost_is_set_again_before_the_next_passive_mode(reads):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(FREE, {})
        server.registers.update({TIMEOUT: 0, TIMEOUT + 1: 0})
        advance(1000, reads)
        driver.read({}, NOW)
        assert sent(server, driver, CHARGE)[0] == GUARD and server.battery == 4000
        advance(1000, reads=False)
        assert server.registers[MODE] == SELF_USE and server.battery == -1000


def test_no_passive_mode_starts_without_a_timeout_however_often_the_device_loses_it():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        for _ in range(2 * plugin.ATTEMPTS):
            driver.apply(HOLD, {})
            assert server.registers[MODE] == PASSIVE and server.registers[TIMEOUT] == plugin.TIMEOUT_S
            driver.apply(FREE, {})
            server.registers[TIMEOUT] = 0
            advance(10)


@pytest.mark.parametrize('lag', [0, 2])
def test_a_command_waits_only_as_long_as_the_timeout_is_not_shown(lag):
    with controlled(solar=0, house=1000) as (driver, server, _):
        server.lag, begin = lag, server.clock
        driver.apply(CHARGE, {})
        assert server.battery == 4000 and lag <= server.clock - begin <= 2 * lag


def test_without_a_timeout_there_is_no_charge_from_the_grid():
    with controlled(solar=0) as (driver, server, advance):
        server.ignored = {TIMEOUT: 1000}
        for command in (CHARGE, HOLD, CHARGE):
            if command == HOLD:
                driver.apply(HOLD, {})
            else:
                with pytest.raises(GridChargeUnavailable):
                    driver.apply(command, {})
            assert server.battery <= 0
        # It may only be shown late: that is no failed attempt.
        assert driver.grid_charge_available and not driver.failures
        advance(60)
        server.ignored = {}
        driver.apply(FREE, {})
        advance(plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_fault_is_noticed_although_the_device_had_to_be_recognized_again():
    with controlled(solar=0) as (driver, server, _):
        driver.read({}, NOW)
        server.registers[0x0404] = 4
        for again in (True, False):
            if again:
                driver.connection.identified = None
            assert refusal(driver, CHARGE) == 'storage_fault' and not server.writes


def test_an_inverter_exchanged_a_moment_ago_gets_nothing_of_the_former_one():
    with controlled(OWN, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(90)
        server.registers.update({**text(0x0445, 'SP1ES010N99999'), MODE: SELF_USE, TIMEOUT: 90, WINDOW + 5: 2000})
        server.writes.clear()
        assert unconfirmed(driver) == 'device_identity' and not server.writes and driver.limits_held is True
        # What was measured is about the former one: it has to be read first.
        for command in (CHARGE, HOLD, FREE):
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(command, {})
            assert brief_device_failure(failure.value) and not server.writes
        driver.read({}, NOW)
        driver.apply(HOLD, {})
        assert former(driver)['timeout_s'] == 90 and server.battery == 0


def test_an_inverter_exchanged_without_a_command_is_read_first_as_well():
    with controlled(solar=0, house=3000) as (driver, server, _):
        server.registers.update({**text(0x0445, 'SP1ES010N99999'), 0x0608: 100})
        assert refusal(driver, CHARGE) == 'invalid_response' and not server.writes
        assert driver.read({}, NOW).soc == 100
        driver.apply(HOLD, {})
        assert server.battery == 0


def test_a_command_before_the_first_reading_is_carried_out():
    with sofar(remote_control=True, solar=0, house=3000) as (driver, server):
        # Nothing was measured at another inverter, so nothing speaks against it.
        driver.apply(HOLD, {})
        assert server.battery == 0
        driver.release({})
        assert server.battery == -3000 and driver.limits_held is False


def test_a_grid_report_from_before_the_first_reading_has_no_time():
    with sofar(remote_control=True) as (driver, server):
        driver.apply(HOLD, {})
        server.registers[0x0404] = 0
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('unknown', None)
        server.registers[0x0404] = 2
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


def test_without_a_state_no_command_is_sent_but_the_release_goes_on():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.registers[0x0404] = 0xFFFF
        server.writes.clear()
        for command in (CHARGE, HOLD, FREE):
            assert refusal(driver, command) == 'invalid_response' and not server.writes
        driver.release({})
        assert server.registers[MODE] == SELF_USE and driver.limits_held is False


@pytest.mark.parametrize('action', [0, 1])
@pytest.mark.parametrize('ignored,charging', [(0, True), (1, False), (1000, False)])
def test_a_charge_goes_on_only_with_its_timeout(ignored, charging, action):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        server.registers.update({TIMEOUT: 0, TIMEOUT + 1: action})
        server.ignored[TIMEOUT] = ignored
        # The same power as before: nothing of it would have to be written.
        assert planned(driver, 4000) == charging
        assert server.battery == (4000 if charging else 0)
        if charging:
            # Home Assistant fails.
            advance(700, reads=False)
            assert server.battery == -1000


def test_a_timeout_that_is_lost_again_and_again_is_not_written_forever():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(10)
        server.writes.clear()
        for _ in range(20):
            server.registers[TIMEOUT] = 0
            planned(driver, 4000)
            advance(10)
        assert server.writes.count(GUARD) == plugin.ATTEMPTS - 1 and server.battery == 0


@pytest.mark.parametrize('option', ['strict', 'deaf'])
def test_a_charge_set_at_the_device_after_a_release_does_not_start_with_the_next_command(option):
    with controlled(solar=0, house=1000, grid_charge_supported=False) as (driver, server, advance):
        setattr(server, option, True)
        driver.apply(HOLD, {})
        released(driver, advance, 10)
        server.change(CHARGING)
        server.writes.clear()
        assert refusal(driver, HOLD) in ('rejected', 'readback_mismatch')
        assert ENTER not in server.writes and server.battery == -1000


@pytest.mark.parametrize('answers', [2, 1000])
def test_an_answer_without_a_window_does_not_let_the_passive_mode_start(answers):
    with controlled(CHARGING, solar=0, house=1000, grid_charge_supported=False) as (driver, server, _):
        server.strict, server.filler = True, 0xFFFF
        write = server.write

        def refused(address, words):
            code = write(address, words)
            if address == WINDOW and code is not None:
                server.empty[WINDOW] = answers
            return code
        server.write = refused
        assert refusal(driver, HOLD) in ('invalid_response', 'rejected')
        assert ENTER not in server.writes and server.battery == -1000


# An end counts only when the device has confirmed it

@pytest.mark.parametrize('restart', [True, False], ids=['after a restart', 'while running'])
@pytest.mark.parametrize('problem', [6, 3, 'lost'])
@pytest.mark.parametrize('command', [FREE, None], ids=['free', 'release'])
def test_an_end_that_failed_is_sent_again(command, problem, restart):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # Neither sent once nor once more over a new connection, and its window stays as well.
        server.refused = {MODE: problem, WINDOW: problem}
        server.ignored = dict.fromkeys((MODE, WINDOW), 1000 if problem == 'lost' else 0)
        with pytest.raises(ModbusError):
            driver.release({}) if command is None else driver.apply(command, {})
        assert server.battery == 4000 and driver.limits_held is True
        server.refused, server.ignored = {}, {}
        if restart:
            driver.close()
            driver = restarted(driver, server)
        if command is None:
            released(driver, advance, 10)
        else:
            advance(10)
            driver.apply(command, {})
        assert server.registers[MODE] == SELF_USE and server.battery == -1000
        driver.close()


@pytest.mark.parametrize('command', [FREE, HOLD, None], ids=['free', 'hold', 'release'])
def test_after_a_restart_a_charge_that_is_not_shown_yet_is_ended_as_well(command):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        for command_before in (HOLD, FREE):
            driver.apply(command_before, {})
        advance(120)
        server.lag = 60
        driver.apply(CHARGE, {})
        driver.close()
        again = restarted(driver, server)
        assert again.connection.setting(MODE) == [SELF_USE] and server.battery == 4000
        if command is None:
            assert unconfirmed(again)
        else:
            again.apply(command, {})
        assert server.battery <= 0
        again.close()


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE, None], ids=['free', 'hold', 'charge', 'release'])
@pytest.mark.parametrize('address', [MODE, WINDOW, TIMEOUT])
def test_a_start_refused_after_one_without_an_answer_is_ended(address, command):
    with controlled(solar=0, house=1000) as (driver, server, _):
        server.refused[MODE] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        assert server.battery == 4000
        write = server.write
        # Only the end is still taken.
        server.write = lambda register, words: (
            3 if register == address and any(words) else write(register, words))
        server.refused.clear()
        for step in (CHARGE, command):
            try:
                driver.release({}) if step is None else driver.apply(step, {})
            except GridChargeUnavailable:
                try:
                    driver.apply(HOLD, {})
                except ModbusError:
                    driver.release({})
            except ModbusError:
                driver.release({})
            assert server.battery <= 0 or address != MODE and step is CHARGE
        driver.release({})
        assert server.registers[MODE] == SELF_USE


def test_firmware_that_refuses_every_window_outside_of_the_passive_mode_is_asked_only_once_there():
    with controlled(solar=0, house=1000) as (driver, server, _):
        server.strict = True
        server.requests.clear()
        driver.apply(HOLD, {})
        assert [request for request in server.requests if request[:2] == (16, WINDOW)] == 2 * [(16, WINDOW, 6)]


def test_after_a_restart_only_the_mode_of_a_former_command_is_ended():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.TIMEOUT_S, reads=False)
        assert server.registers[MODE] == SELF_USE
        again = restarted(driver, server)
        again.apply(FREE, {})
        assert server.writes == [LEAVE]
        again.close()


@pytest.mark.parametrize('option', [None, 'strict'])
@pytest.mark.parametrize('declines,power', [
    (('charge',), -2000), (('discharge',), 0), (('charge', 'discharge'), 0)], ids=['full', 'empty', 'cold'])
def test_a_battery_that_takes_no_power_in_one_direction_does_not_end_control(declines, power, option):
    with controlled(solar=0, house=4000) as (driver, server, advance):
        if option:
            setattr(server, option, True)
        limits = BatteryCommand('limits', 3000, 2000)
        server.declines = declines
        for _ in range(30):
            driver.apply(limits, {})
            assert server.battery == power
            advance(10)
        # The other direction stays open.
        server.solar = 6000
        server.balance()
        assert server.battery == (0 if 'charge' in declines else 2000)
        server.solar = 0
        server.balance()
        driver.apply(HOLD, {})
        assert server.battery == 0
        # As soon as it does, it is used again.
        server.declines = ()
        advance(plugin.REFUSED_MOST_S)
        driver.apply(limits, {})
        advance(plugin.REFUSED_MOST_S)
        driver.apply(limits, {})
        assert server.window()[1:] == (-2000, 3000) and server.battery == -2000


def test_a_busy_device_is_offered_its_former_settings_every_time():
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        for address in (WINDOW, TIMEOUT):
            server.refused = {address: 6}
            for _ in range(2 * plugin.ATTEMPTS):
                assert unconfirmed(driver) == 'rejected' and driver.limits_held is True
                advance(10)
        server.refused.clear()
        assert released(driver, advance, 10) < 30
        assert server.window() == (100, -1000, 1000) and server.registers[TIMEOUT] == 60


def test_a_former_timeout_that_is_only_shown_late_does_not_confirm_a_refused_release():
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        # The data logger goes on showing the former one.
        server.stuck = {TIMEOUT: 60, TIMEOUT + 1: 0}
        driver.apply(HOLD, {})
        server.refused[TIMEOUT] = 3
        for _ in range(2):
            assert unconfirmed(driver) == 'rejected' and driver.limits_held is True


@pytest.mark.parametrize('exchanged', [False, True])
@pytest.mark.parametrize('strict', [False, True])
def test_a_timeout_the_device_does_not_take_back_is_offered_now_and_then(strict, exchanged):
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        server.strict = strict
        driver.apply(HOLD, {})
        offered, write = [], server.write

        def refused(address, words):
            if server.registers[MODE] == SELF_USE and address != MODE:
                offered.append(address)
            return 3 if address == TIMEOUT else write(address, words)
        server.write = refused
        for _ in range(4 * 120 + 20):
            assert unconfirmed(driver) == 'rejected' and driver.limits_held is True
            assert server.registers[MODE] == SELF_USE
            advance(30, reads=False)
        most = 5 * plugin.ATTEMPTS
        assert most - 5 < offered.count(TIMEOUT) <= most and offered.count(WINDOW) <= most
        server.write = write
        if exchanged:
            server.registers.update({**text(0x0445, 'SP1ES010N99999'), TIMEOUT: 90})
            assert refusal(driver, HOLD) == 'invalid_response'
            driver.read({}, NOW)
        else:
            # The user changes it at the device.
            server.registers[TIMEOUT] = 0
            driver.release({})
            assert driver.limits_held is False and server.registers[TIMEOUT] == 0
        # That says nothing about the next time.
        former_timeout = server.registers[TIMEOUT]
        driver.apply(HOLD, {})
        assert server.registers[TIMEOUT] == plugin.TIMEOUT_S
        driver.release({})
        assert driver.limits_held is False and server.registers[TIMEOUT] == former_timeout


def test_full_power_in_both_directions_needs_no_window():
    with controlled() as (driver, server, advance):
        for command in (HOLD, FREE):
            driver.apply(command, {})
            advance(10)
        server.empty, server.filler = {WINDOW: 1000}, 0xFFFF
        assert sent(server, driver, FREE) == []


@pytest.mark.parametrize('watts', [100, 110])
def test_the_smallest_charge_is_taken_back_before_the_passive_mode_ends(watts):
    with controlled(solar=0, house=1000) as (driver, server, _):
        assert planned(driver, watts) and server.battery == watts
        server.ignored[MODE] = 1
        assert sent(server, driver, FREE) == [CALM, LEAVE] and server.battery == 0


def test_an_end_shown_late_does_not_confirm_a_release_the_device_ignored():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        server.lag = 60
        driver.apply(HOLD, {})
        advance(70)
        driver.apply(FREE, {})
        advance(10)
        driver.apply(HOLD, {})
        # The first end becomes visible at the very moment of the release.
        advance(49)
        server.ignored[MODE] = 1
        late, moments = server.settings, []

        def settings():
            moments.append(len(server.writes))
            return late()
        server.settings = settings
        original = server.write

        def write(address, words):
            code = original(address, words)
            server.clock += 2
            return code
        server.write = write
        for _ in range(12):
            assert unconfirmed(driver) == 'readback_mismatch' and driver.limits_held is True
            assert server.registers[MODE] == PASSIVE and server.registers[TIMEOUT] == plugin.TIMEOUT_S
            advance(10)
        released(driver, advance, 10)
        assert server.battery == -1000


CHARGING = {WINDOW + 3: 4000, WINDOW + 5: 4000}


@pytest.mark.parametrize('left', [
    CHARGING, {WINDOW + 3: 300, WINDOW + 5: 10000}, {WINDOW + 1: 3000, WINDOW + 5: 10000},
    {WINDOW + offset: 0xFFFF if offset % 2 == 0 else 0xF448 for offset in range(2, 6)}],
    ids=['charge', 'least charge', 'import', 'discharge'])
@pytest.mark.parametrize('option', ['strict', 'deaf'])
def test_the_passive_mode_never_starts_with_a_power_left_in_the_device(option, left):
    with controlled(left, solar=0, grid_charge_supported=False) as (driver, server, _):
        setattr(server, option, True)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert (failure.value.reason, isinstance(failure.value, DeviceReadError)) == (
            ('rejected', False) if option == 'strict' else ('readback_mismatch', True))
        assert ENTER not in server.writes and server.registers[MODE] == SELF_USE


@pytest.mark.parametrize('option', [None, 'strict', 'deaf'])
@pytest.mark.parametrize('lag', [0, 60])
def test_a_charge_of_this_plugin_is_taken_back_before_the_passive_mode_ends(option, lag):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        if option:
            setattr(server, option, True)
        server.lag = lag
        charged(driver, advance, 4000)
        # Even if the device keeps the passive mode for now, the charge is over.
        server.ignored[MODE] = 1
        assert sent(server, driver, FREE) == [CALM, LEAVE] and server.battery == 0
        server.write(MODE, (SELF_USE,))
        driver.apply(HOLD, {})
        assert server.battery == 0 and server.registers[MODE] == PASSIVE


@pytest.mark.parametrize('option', [None, 'strict', 'deaf'])
def test_a_charge_that_is_over_blocks_no_command_while_the_logger_still_shows_it(option):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        if option:
            setattr(server, option, True)
        driver.apply(CHARGE, {})
        advance(90)
        # Some loggers show the mode at once and the window later.
        late, server.lag = server.settings, 60
        server.settings = lambda: {key: value for key, value in late().items() if key != MODE}
        driver.apply(FREE, {})
        driver.apply(HOLD, {})
        assert server.battery == 0 and server.registers[MODE] == PASSIVE


def test_a_charge_somebody_else_wrote_since_the_last_command_is_noticed_before_the_passive_mode():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        server.deaf = True
        driver.apply(CHARGE, {})
        driver.apply(FREE, {})
        advance(60)
        server.change({**CHARGING, WINDOW + 3: 3000})
        server.writes.clear()
        assert refusal(driver, HOLD) == 'readback_mismatch' and ENTER not in server.writes


def test_a_charge_that_could_not_be_taken_back_does_not_start_again():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        server.strict = True
        driver.apply(CHARGE, {})
        advance(90)
        server.lag, server.refused = 60, {WINDOW: 6}
        driver.apply(FREE, {})
        assert server.registers[MODE] == SELF_USE
        server.refused = {}
        server.writes.clear()
        # The device still shows the passive mode, but is no longer in it.
        assert refusal(driver, HOLD) == 'rejected' and ENTER not in server.writes


def test_after_a_restart_a_charge_is_taken_back_as_well():
    with controlled(solar=0, house=1000) as (driver, server, _):
        driver.apply(CHARGE, {})
        again = restarted(driver, server)
        server.writes.clear()
        again.release({})
        assert server.writes[:2] == [CALM, LEAVE]
        again.close()


def test_an_earlier_timeout_shown_late_does_not_allow_a_charge():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        server.lag = 60
        driver.apply(HOLD, {})
        while server.registers[TIMEOUT]:
            unconfirmed(driver)
            advance(10)
        server.ignored = {TIMEOUT: 1}
        for _ in range(100):
            if planned(driver, 4000):
                assert server.registers[TIMEOUT] == plugin.TIMEOUT_S
            advance(5)
        assert server.battery == 4000


@pytest.mark.parametrize('address,command', [(TIMEOUT, CHARGE), (MODE, None)], ids=['timeout', 'mode'])
def test_a_refused_change_is_not_waited_for(address, command):
    with controlled(OWN, solar=0, house=1000) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused = {address: 3}
        assert unconfirmed(driver) == 'rejected'
        server.refused = {}
        if command is None:
            driver.release({})
            assert driver.limits_held is False
        else:
            driver.apply(command, {})
            assert server.battery == 4000


@pytest.mark.parametrize('lag', [0, 60])
def test_a_charge_somebody_else_left_in_the_device_is_replaced_and_not_written_back(lag):
    with controlled({**CHARGING, TIMEOUT: 60}, solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        for waited in range(0, 600, 10):
            try:
                driver.apply(HOLD, {})
                break
            except DeviceReadError:
                assert lag and server.registers[MODE] == SELF_USE
                advance(10)
        assert waited in (0, lag, lag - 10) and server.battery == 0
        released(driver, advance, 60)
        assert server.window() == (0, 0, 10000) and server.registers[TIMEOUT] == 60


def test_an_earlier_end_shown_late_does_not_confirm_the_last_one():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        server.lag = 60
        for command in (HOLD, FREE, HOLD):
            driver.apply(command, {})
            advance(10, reads=False)
        advance(30)
        driver.apply(HOLD, {})
        advance(10)
        server.ignored[MODE] = 1
        for _ in range(12):
            assert unconfirmed(driver) == 'readback_mismatch'
            # The safeguard stays while the passive mode is on.
            assert server.registers[MODE] == PASSIVE and server.registers[TIMEOUT] == plugin.TIMEOUT_S
            advance(10)
        released(driver, advance, 10)
        assert server.battery == -1000


@pytest.mark.parametrize('command', [HOLD, CHARGE], ids=['hold', 'charge'])
def test_a_timeout_the_device_rounds_is_known_after_a_restart_as_well(command):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        rounding(server)
        driver.apply(command, {})
        again = restarted(driver, server)
        again.apply(command, {})
        last = restarted(again, server)
        last.release({})
        assert server.battery == -1000 and last.limits_held is False
        # With an exact one another control may use a round number.
        for item in (again, last):
            item.close()


def test_after_a_restart_a_round_timeout_is_that_of_another_control_where_the_device_does_not_round():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.write(TIMEOUT, (300, 1))
        driver = restarted(driver, server)
        server.writes.clear()
        for _ in range(2):
            assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes
        driver.close()


@pytest.mark.parametrize('address', [0x0485, 0x0604, 0x0584], ids=['flow', 'battery', 'solar'])
def test_zeros_without_a_serial_number_are_no_measurements(address):
    with controlled(solar=0, house=9000) as (driver, server, _):
        driver.read({}, NOW)
        server.empty = {address: 1000, 0x0445: 1000}
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        server.empty = {}
        assert watts(driver.read({}, NOW))['grid'] is not None


@pytest.mark.parametrize('lag', [0, 60, 300])
def test_a_window_the_device_cuts_may_be_shown_late(lag):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        original = server.write
        server.write = lambda address, words: original(
            address, (*words[:4], 0, min(words[5], 6000)) if address == WINDOW else words)
        advance(plugin.SETTLE_S)
        server.lag = lag
        for number in range(200):
            driver.apply(BatteryCommand('block_discharge', 9000 - 1000 * (number // 60 % 2), 0), {})
            advance(11)
        released(driver, advance, 10)
        assert server.battery == -3000 and not driver.lost


@pytest.mark.parametrize('mask,soc,power', [(0x001F, None, None), (0x005F, None, 2500), (0x011F, 50, None)],
                         ids=['voltage only', 'no level', 'no power'])
def test_a_battery_register_the_device_does_not_have_is_no_measurement(mask, soc, power):
    with sofar({0x0602: 0, 0x0603: mask}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge) == (soc, power)


@pytest.mark.parametrize('missing,soc,power', [(0, 45, 3500), (1 << 13, 45, None), (1 << 15, None, 3500)],
                         ids=['nothing', 'power', 'level'])
def test_every_battery_has_registers_of_its_own(missing, soc, power):
    second = {0x060B: 4000, 0x060D: 100, 0x060F: 40}
    with sofar({**second, 0x0602: 0, 0x0603: 0xFFFF & ~missing}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge) == (soc, power)


def test_after_half_a_command_the_timeout_is_taken_back_although_the_former_one_is_unknown():
    with controlled(OWN, solar=0, house=1000) as (driver, server, advance):
        driver.limits_held, server.lag = None, 60
        # The command ends halfway: the timeout is set, but not the passive mode.
        server.refused = {WINDOW: 6}
        assert refusal(driver, HOLD) == 'rejected' and server.registers[TIMEOUT] == plugin.TIMEOUT_S
        server.refused = {}
        released(driver, advance, 10)
        assert server.registers[TIMEOUT] == 0


def test_the_own_timeout_shown_late_does_not_hide_that_the_former_one_is_still_to_come():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(90)
        driver.apply(HOLD, {})
        server.lag = 60
        released(driver, advance, 10)
        assert server.writes.count((TIMEOUT, 0, 0)) == 1


def test_a_window_the_device_never_took_is_not_mistaken_for_one_it_cut():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        server.change({WINDOW + 3: 0, WINDOW + 5: 0})
        server.ignored = {WINDOW: 10**6}
        reasons = set()
        for _ in range(120):
            try:
                driver.apply(BatteryCommand('limits', 3000, 2000), {})
            except ModbusError as error:
                reasons.add(error.reason)
                break
            advance(30)
        assert reasons == {'readback_mismatch'}


def test_a_window_of_another_control_is_noticed_although_the_own_one_was_never_seen():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        advance(plugin.SETTLE_S)
        server.lag = 60
        driver.apply(HOLD, {})
        advance(5)
        server.change({WINDOW + 1: 0, WINDOW + 3: 4000, WINDOW + 5: 4000})
        advance(70)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('timeout', [plugin.TIMEOUT_S, 900], ids=['the same timeout', 'its timeout'])
def test_another_control_does_not_become_an_own_one_with_an_earlier_window(timeout):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        advance(plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        advance(10)
        charging = dict(server.registers)
        driver.apply(HOLD, {})
        advance(10)
        server.change({WINDOW + 3: 1500, WINDOW + 5: 1500, TIMEOUT: timeout})
        assert refusal(driver, HOLD) == 'forcible_foreign'
        server.change({WINDOW + offset: charging[WINDOW + offset] for offset in range(6)})
        assert refusal(driver, HOLD) == 'forcible_foreign'


# Effect

@pytest.mark.parametrize('command,power', [(HOLD, -3000), (BatteryCommand('limits', 1000, 10000), 3000),
                                           (CHARGE, 7000)])
def test_a_window_without_effect_is_reported(command, power):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = power
        server.balance()
        # The device may have acknowledged something without doing it: all is sent again, but not forever.
        assert without_effect(driver, server, advance, command) == [plugin.EFFECT_S + 10, 2 * plugin.EFFECT_S + 20]
        # A wider window the battery keeps to is no failure any more.
        driver.apply(BatteryCommand('limits', 9000, 9000), {})
        driver.apply(command, {})
        plugin.sleep(plugin.EFFECT_S)
        assert refusal(driver, command) == 'readback_mismatch'
        # Taken over again, the command gets its time again.
        driver.release({})
        driver.apply(command, {})


@pytest.mark.parametrize('command,power', [
    (BatteryCommand('limits', 0, 0), 5000), (BatteryCommand('limits', 1000, 1000), 5000),
    (BatteryCommand('limits', 0, 0), -5000), (BatteryCommand('limits', 1000, 1000), -5000),
    (BatteryCommand('grid_charge', 1000), 5000)])
def test_a_battery_that_comes_down_slowly_follows_the_window(command, power):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = power
        advance(10)
        driver.apply(command, {})
        server.writes.clear()
        for seconds in range(0, 5000 // 8, 10):
            server.forced = (5000 - 8 * seconds) * (1 if power > 0 else -1)
            advance(10)
            driver.apply(command, {})
        assert not server.writes and not driver.lost


@pytest.mark.parametrize('command', [BatteryCommand('limits', 1000, 1000), BatteryCommand('grid_charge', 1000)])
@pytest.mark.parametrize('step,swing', [(-2, 200), (0, 200), (0, 0), (1, 100)])
def test_a_battery_that_hardly_comes_down_ignores_the_window(command, step, swing):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(command, {})
        seconds, repeated = 0, []
        with pytest.raises(ModbusError) as failure:
            for seconds in range(0, 900, 10):
                server.forced = 5000 - step * seconds + (swing if seconds % 20 else -swing)
                advance(10)
                if sent(server, driver, command):
                    repeated.append(seconds)
        assert failure.value.reason == 'readback_mismatch'
        assert repeated[0] <= plugin.EFFECT_S + 20 and seconds <= plugin.ATTEMPTS * (plugin.EFFECT_S + 20)


@pytest.mark.parametrize('lag', [0, 300])
@pytest.mark.parametrize('address', [MODE, WINDOW])
def test_a_command_the_device_acknowledges_without_following_is_sent_again_soon(address, lag):
    wide = {WINDOW + 2: 0xFFFF, WINDOW + 3: 0xD8F0, WINDOW + 5: 10000}
    with controlled(wide, solar=0, house=3000) as (driver, server, advance):
        # The window is written once more after the mode when it is not shown.
        server.lag, server.ignored[address] = lag, 1 if address == MODE else 2
        driver.apply(HOLD, {})
        assert server.battery == -3000
        for _ in range(0, plugin.EFFECT_S + 20, 10):
            advance(10)
            driver.apply(HOLD, {})
        assert server.battery == 0


@pytest.mark.parametrize('lag', [0, 300])
@pytest.mark.parametrize('step', [10, 30])
def test_a_small_cut_the_device_does_not_carry_out_is_noticed_however_often_it_changes(step, lag):
    with controlled(solar=0) as (driver, server, advance):
        server.lag = lag
        power, reasons = 4000, []
        charged(driver, advance, power)
        advance(plugin.SETTLE_S)
        server.ignored = {WINDOW: 1000}
        for seconds in range(0, 3600, 11):
            power = max(1000, power - 10) if seconds % step == 0 else power
            try:
                driver.apply(BatteryCommand('grid_charge', power), {})
            except ModbusError as error:
                reasons.append(error.reason)
                break
            except GridChargeUnavailable:
                pass
            advance(11)
        assert reasons == ['readback_mismatch'] and seconds <= plugin.ATTEMPTS * (plugin.SETTLE_S + lag + 60)


def test_readings_without_a_battery_power_hide_no_failure():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        repeated = 0
        for number in range(3 * plugin.EFFECT_S // 10):
            server.balance()
            if number % 3 == 2:
                server.registers[0x0606] = 30000
            driver.read({}, NOW)
            repeated += bool(sent(server, driver, HOLD))
            advance(10, reads=False)
        assert repeated


@pytest.mark.parametrize('level,takes', [(97, -3000), (101, 0)], ids=['nearly full', 'level not known'])
def test_a_charge_from_the_grid_that_does_not_happen_is_noticed_at_any_level(level, takes):
    with controlled({0x0608: level}, solar=0, house=3000) as (driver, server, advance):
        server.forced = takes
        with pytest.raises(GridChargeUnavailable):
            for _ in range(0, plugin.START_S + 20, 10):
                driver.apply(CHARGE, {})
                advance(10)
        assert not driver.grid_charge_available


def test_after_an_outage_the_command_is_sent_in_full_and_no_loss_is_counted():
    with controlled() as (driver, server, advance):
        for _ in range(2 * plugin.ATTEMPTS):
            assert sent(server, driver, HOLD) == [GUARD, NO_DISCHARGE, ENTER]
            advance(plugin.TIMEOUT_S, reads=False)
            assert server.registers[MODE] == SELF_USE


def test_an_outage_does_not_count_against_a_window():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(10)
        advance(plugin.TIMEOUT_S, reads=False)
        driver.read({}, NOW)
        driver.apply(HOLD, {})
        assert server.registers[MODE] == PASSIVE


@pytest.mark.parametrize('state,powers', [(2, (-250, -250)), (2, (-3000, 0)), (SELF_CHARGING, (2000, 2000))],
                         ids=['margin', 'brief', 'self charging'])
def test_what_does_not_count_against_a_window(state, powers):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        command = BatteryCommand('limits', 0, 0)
        driver.apply(command, {})
        server.registers[0x0404] = state
        for number in range(60):
            server.forced = powers[number % 2]
            advance(10)
            assert sent(server, driver, command) == []


# Charging from the grid

def test_a_grid_charge_starts_and_ends_with_one_window_each():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for _ in range(100):
            advance(10)
            assert sent(server, driver, CHARGE) == [] and server.battery == 4000
        assert sent(server, driver, HOLD) == [(WINDOW, 0, 10000)] and server.battery == 0


def test_a_charge_without_effect_is_given_up_and_a_working_one_clears_the_count():
    with controlled(solar=0) as (driver, server, advance):
        def attempt():
            assert driver.grid_charge_available
            with pytest.raises(GridChargeUnavailable):
                for _ in range(0, plugin.START_S + 20, 10):
                    driver.apply(CHARGE, {})
                    advance(10)
            driver.apply(HOLD, {})  # What control does instead.
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert not server.writes and not driver.grid_charge_available
            advance(plugin.RETRY_S)
        for _ in range(2):
            server.takes = 0
            for _ in range(plugin.ATTEMPTS - 1):
                attempt()
            server.takes = 10000
            driver.apply(CHARGE, {})
            advance(5)
            driver.apply(HOLD, {})
        server.takes = 0
        for _ in range(plugin.ATTEMPTS):
            attempt()
        # An empty battery in standby may take nothing for hours: it is asked again now and then.
        for _ in range(2):
            assert not driver.grid_charge_available
            advance(plugin.LATE_S - plugin.RETRY_S - 60)
            assert not driver.grid_charge_available
            advance(60)
            attempt()
        advance(plugin.LATE_S)
        server.takes = 10000
        driver.apply(CHARGE, {})
        advance(5)
        assert server.battery == 4000
        # Once it has worked, the next failure is the first one again.
        driver.apply(HOLD, {})
        server.takes = 0
        attempt()
        assert driver.grid_charge_available


def test_a_smaller_charge_never_waits():
    with controlled(solar=0) as (driver, server, advance):
        def powers(*wishes):
            for watts in wishes:
                advance(10)
                driver.apply(BatteryCommand('grid_charge', watts), {})
                assert server.window() == (0, server.battery, server.battery)
                yield server.battery
        # The import limit may be what asks for less; more counts as import from now on, so it does not wait either.
        assert list(powers(4000, 3990, 3984.9, 4000, 3000, 3090, 3100, 2990)) == [
            4000, 3990, 3980, 3980, 3000, 3000, 3100, 2990]


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled({0x0608: 95}, solar=0) as (driver, server, advance):
        server.takes = 0
        for _ in range(0, 2 * plugin.START_S, 10):
            driver.apply(CHARGE, {})
            advance(10)


@pytest.mark.parametrize('watts', [100, 300])
def test_a_small_charge_that_does_not_happen_is_held_but_does_not_rule_out_a_greater_one(watts):
    with controlled(solar=0) as (driver, server, advance):
        server.takes = 0
        for _ in range(plugin.ATTEMPTS + 1):
            charging = [planned(driver, watts) for _ in range(0, plugin.START_S + 20, 10) if advance(10) is None]
            assert charging[0] and not charging[-1] and not driver.grid_charge_available
            advance(plugin.RETRY_S)
        server.takes = 10000
        assert planned(driver, 4000) and server.battery == 4000
        # Little, but it charges.
        server.takes = 80
        assert all(planned(driver, 150) for _ in range(0, 2 * plugin.START_S, 10) if advance(10) is None)


def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with sofar(remote_control=True) as (driver, server):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


def test_every_write_is_reported_with_its_name():
    with controlled(solar=0) as (driver, _, _):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        driver.apply(BatteryCommand('limits', 2000, 3000), {})
        assert reported == [('remote_timeout', plugin.TIMEOUT_S), ('battery_power_window', '-3000 … 2000 W'),
                            ('operating_mode', 3)]


# Everything together

@pytest.mark.parametrize('seed', range(24))
def test_after_the_release_the_battery_supplies_the_house_whatever_happened_before(seed):
    chance = Random(seed)
    with controlled({**OWN, TIMEOUT: chance.choice((0, 60, 0xFFFF))}, solar=0, house=2000,
                    remote_control=True) as (driver, server, advance):
        own = server.registers[TIMEOUT] % 0xFFFF
        server.strict, server.lag = chance.random() < .3, chance.choice((0, 0, 8, 60, 300))
        for _ in range(60):
            server.solar, server.house = chance.choice((0, 3000, 9000)), chance.choice((500, 2000, 8000))
            server.ceiling = chance.choice((20000, 20000, 5000))
            # Full, empty or cold; and a data logger that goes on showing the same.
            server.declines = chance.choice(((), (), (), ('charge',), ('discharge',), ('charge', 'discharge')))
            server.takes = 0 if 'charge' in server.declines else 10000
            stuck = chance.choice((MODE, TIMEOUT, WINDOW + 3, WINDOW + 5))
            server.stuck = {stuck: server.registers.get(stuck, 0)} if chance.random() < .1 else {}
            address = chance.choice((MODE, TIMEOUT, WINDOW))
            server.refused = {address: chance.choice((3, 6, 'lost'))} if chance.random() < .2 else {}
            server.ignored = {address: 1} if chance.random() < .1 else {}
            # A timeout of 0 is a valid one, so more than one empty answer would be taken for it.
            times = 1 if address == TIMEOUT else chance.randrange(1, 4)
            server.empty = {address: times} if chance.random() < .1 else {}
            server.filler = chance.choice((0, 0xFFFF))
            if chance.random() < .1:
                again = restarted(driver, server)
                driver.close()
                driver = again
            most, least = chance.choice((0, 500, 4000, 10000)), chance.choice((0, 500, 4000, 10000))
            command = chance.choice((HOLD, CHARGE, FREE, BatteryCommand('limits', most, least), None))
            try:
                driver.release({}) if command is None else driver.apply(command, {})
            except (OSError, ValueError):
                pass
            try:
                advance(chance.choice((10, 60, 120, 400)), reads=chance.random() < .8)
            except OSError:
                pass
        server.refused, server.ignored, server.empty, server.ceiling = {}, {}, {}, 20000
        server.declines, server.stuck, server.takes = (), {}, 10000
        server.solar, server.house = 0, 2000
        advance(10)
        released(driver, advance, 60)
        assert server.registers[MODE] == SELF_USE and server.battery == -2000 and driver.limits_held is False
        assert server.registers[TIMEOUT] == own
        driver.close()


def test_closing_the_driver_closes_its_connection():
    with controlled() as (driver, server, _):
        driver.read({}, NOW)
        assert driver.client._connection is not None
        driver.close()
        assert driver.client._connection is None


# Two of them as a group, under the whole control

class Member(Device):
    """One of two inverters behind the same grid connection; ``others`` is what the other one gives to the house."""
    others = 0

    def balance(self):
        house, self.house = self.house, self.house - self.others
        super().balance()
        self.house = house


class Site:
    """A house with two storages, one plan for both, one grid connection and, on request, a vehicle."""

    def __init__(self, solar, house, *, order=('SELF_CONSUMPTION', 1.), cycle=20):
        self.solar, self.house, self.order, self.cycle, self.second = solar, house, order, cycle, 0

    @contextmanager
    def running(self):
        clock = self.clock = [1000.]
        servers = self.servers = [Member({}, sun, self.house) for sun in self.solar]
        for server in servers:
            Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        case = ControllerCase()
        case.setUp()
        case.config.battery = DeviceSite(None, [{
            'id': str(number), 'name': f'Storage {number}', 'kind': 'battery', 'plugin': 'sofar_modbus',
            'capacity_wh': 10000, 'charge_w': 5000, 'discharge_w': 5000, 'grid_source': number == 0,
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True,
                           'grid_charge_supported': True}} for number, server in enumerate(servers)])
        case.config.options.update(wallbox_type='none', heat_entity='', battery_charge_w=10000,
                                   battery_discharge_w=10000, regulation_interval_s=self.cycle)
        self.app = Controller(case.ha, case.config)
        self.app.remember_control = Mock()
        case.ha.states.side_effect = lambda: self.states(case)
        case.eos.plan.side_effect = lambda *_: {'generated_at': self.time().isoformat(), 'instructions': [
            instruction(NOW - timedelta(minutes=5), *self.order)]}
        try:
            with patch.object(controller, 'datetime') as time, \
                    patch.object(plugin, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(plugin, 'sleep', side_effect=self.wait), \
                    patch.object(modbus_device, 'monotonic', side_effect=lambda: clock[0]):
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

    def wait(self, seconds):
        self.clock[0] += seconds
        for server in self.servers:
            server.tick(seconds)
        self.settle()

    def settle(self):
        """Every inverter follows what it measures, one after the other."""
        for _ in range(4):
            for server, other in zip(self.servers, self.servers[::-1]):
                server.house, server.others = self.house, other.solar - other.battery
                server.balance()
        self.battery = [server.battery for server in self.servers]
        self.grid = self.house + sum(self.battery) - sum(server.solar for server in self.servers)

    def states(self, case):
        self.settle()
        now, solar = self.time(), sum(server.solar for server in self.servers)
        return {**case.states(when=now), 'sensor.pv': state(solar, when=now),
                'sensor.grid': state(self.grid, when=now), 'sensor.house': state(self.house, when=now)}

    def run(self, seconds):
        for _ in range(seconds // self.cycle):
            operate(self.app, second=self.second)
            self.wait(self.cycle)
            self.second += self.cycle


@pytest.mark.parametrize('solar,house', [
    ((0, 0), 250), ((0, 0), 1000), ((0, 0), 5000), ((1100, 0), 300), ((3000, 0), 1000), ((0, 3000), 1000),
    ((3000, 3000), 1000), ((2000, 0), 3500)])
def test_a_group_leaves_no_more_to_the_grid_than_without_control(solar, house):
    with Site(solar, house).running() as site:
        site.run(360)
        # The resolution of the device is 10 W.
        assert site.app.armed and abs(site.grid) <= 20, (site.battery, site.app.errors)


def test_a_group_covers_a_small_rise_of_the_need_at_once():
    with Site((0, 0), 1000).running() as site:
        site.run(360)
        # Too little for a single storage to be worth a write, but all of it would come from the grid.
        site.house += 90
        site.run(40)
        assert abs(site.grid) <= 20
        writes = sum(len(server.writes) for server in site.servers)
        # Less than that waits.
        site.house += 30
        site.run(60)
        assert sum(len(server.writes) for server in site.servers) == writes


@pytest.mark.parametrize('address', [MODE, TIMEOUT, WINDOW, 0x0404, 0x0604])
def test_a_reading_the_device_fails_to_answer_pauses_control(address):
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.writes.clear()
        server.errors[address] = 4
        with pytest.raises(DeviceReadError) as failure:
            advance(20)
            driver.apply(HOLD, {})
        assert pauses_control(failure.value) and not server.writes
        server.errors.clear()
        advance(20)
        driver.apply(HOLD, {})
        assert server.battery == 0


def test_a_write_the_device_fails_to_carry_out_is_a_refusal():
    with controlled(solar=0, house=1000) as (driver, server, _):
        server.refused = dict.fromkeys((MODE, TIMEOUT, WINDOW), 4)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert not pauses_control(failure.value)


def test_only_a_share_that_is_too_small_is_followed_in_small_steps():
    with controlled(solar=0, house=590) as (driver, server, advance):
        def writes(watts, demand):
            advance(10)
            server.writes.clear()
            driver.apply(BatteryCommand('limits', 0, watts, net_demand_w=demand), {})
            return len(server.writes)
        writes(500, 500)
        # The grid gives 90 W.
        assert [writes(470, 470), writes(530, None), writes(530, 530)] == [0, 0, 1]
        # Also when the last write is long ago.
        for _ in range(4):
            advance(100)
        assert writes(500, 500) == 0


def test_without_a_grid_power_a_small_share_waits():
    with controlled(solar=0, house=590) as (driver, server, advance):
        server.stuck = {0x0488: 0x8000}
        advance(10)
        driver.apply(BatteryCommand('limits', 0, 500, net_demand_w=500), {})
        advance(10)
        server.writes.clear()
        driver.apply(BatteryCommand('limits', 0, 530, net_demand_w=530), {})
        assert not server.writes
