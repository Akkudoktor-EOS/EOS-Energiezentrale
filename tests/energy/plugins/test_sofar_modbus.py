"""SOFAR HYD inverters: register profile, passive mode and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite, DuplicateDevice
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import sofar_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device, modbus_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import GridChargeUnavailable, brief_device_failure

from helpers.common import NOW
from helpers.sofar_modbus import (
    MODE, OFF_GRID, PASSIVE, SELF_CHARGING, SELF_USE, TIME_OF_USE, TIMEOUT, WINDOW, sofar, text,
)

FREE, HOLD = BatteryCommand('limits', 10000, 10000), BatteryCommand('block_discharge', 10000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
GUARD, ENTER, LEAVE = (TIMEOUT, plugin.TIMEOUT_S, 1), (MODE, PASSIVE), (MODE, SELF_USE)


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with sofar(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds, reads=True):
            # Measurements are read at least once a minute, unless Home Assistant is gone.
            for step in [60] * (seconds // 60) + [seconds % 60] if reads else [seconds]:
                now[0] += step
                server.tick(step)
                if reads:
                    driver.read({}, NOW)
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_tcp, 'CONFIRM_TIMEOUT', 0):
            yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def refusal(driver, command):
    with pytest.raises(ModbusError) as failure:
        driver.apply(command, {})
    return failure.value.reason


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


@pytest.mark.parametrize('state,supply', [(2, 'grid'), (OFF_GRID, 'backup')])
def test_backup_operation_is_reported(state, supply):
    with sofar({0x0404: state}) as (driver, _):
        assert driver.read({}, NOW).power_supply.mode == supply


def test_the_grid_meter_can_be_left_to_another_device():
    with sofar(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('registers', [
    text(0x0445, '1234567890ABCD'), {0x0602: 0, 0x0603: 0x000F}, {0x0602: 0, 0x0603: 0x0010},
    {0x0600 + offset: 0xFFFF for offset in range(4)}], ids=['serial', 'no battery', 'no mask', 'empty mask'])
def test_only_hybrid_inverters_of_this_maker_are_accepted(registers):
    with sofar(registers) as (driver, _):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


# Setup

def test_the_same_inverter_cannot_be_added_twice():
    rows = [{'id': key, 'name': key, 'kind': 'battery', 'plugin': 'sofar_modbus', 'capacity_wh': 10000,
             'parameters': {'host': host}} for key, host in (('a', 'hybrid.local'), ('b', 'HYBRID.local'))]
    with pytest.raises(DuplicateDevice):
        DeviceSite(None, rows)


@pytest.mark.parametrize('registers,expected', [
    ({}, (20000, 10000, 10000)), ({0x1050: 0}, (None, 10000, 10000)), ({0x06ED: 0}, (20000, None, None)),
    ({0x06C1: 0}, (20000, None, None)), ({0x060B: 3900}, (None, 10000, 10000))],
    ids=['known', 'no voltage', 'no rating', 'rating not served', 'two batteries'])
def test_the_setup_takes_size_and_power_from_the_device(registers, expected):
    with sofar(registers, solar=0, house=12000) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(*expected, hybrid=True, grid_meter=True)
        assert driver.power_limits({}) == (None if expected[1] is None else (10000, 10000))
        assert not server.writes
    with sofar(registers) as (driver, _):
        assert driver.nameplate().grid_meter is None and not driver.client.connected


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


def test_only_a_real_change_is_written():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 2000, 1500), {})
        assert sent(server, driver, BatteryCommand('limits', 2099, 1410)) == []
        assert sent(server, driver, BatteryCommand('limits', 2100, 1500)) == [(WINDOW, -1500, 2100)]
        # Blocking is never a small change.
        assert sent(server, driver, BatteryCommand('limits', 2100, 60)) == [(WINDOW, -60, 2100)]
        assert sent(server, driver, BatteryCommand('limits', 2100, 0)) == [(WINDOW, 0, 2100)]
        assert sent(server, driver, FREE) == [LEAVE]
        # The window of the last time is still there.
        assert sent(server, driver, BatteryCommand('limits', 2100, 0)) == [ENTER]


def test_switching_between_a_command_and_self_consumption_is_no_lost_command():
    with controlled() as (driver, server, _):
        for _ in range(2 * plugin.ATTEMPTS):
            driver.apply(HOLD, {})
            assert sent(server, driver, FREE) == [LEAVE]


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('limits', 5000, 5000)])
def test_without_a_rated_power_a_command_is_passed_on_as_it_is(command):
    with controlled({0x06ED: 0}) as (driver, server, _):
        assert sent(server, driver, command)[1] == (WINDOW, -command.discharge_w, command.charge_w)


@pytest.mark.parametrize('option', ['strict', 'deaf'])
def test_firmware_that_takes_the_window_only_in_the_passive_mode_is_switched_first(option):
    with controlled(solar=0) as (driver, server, _):
        setattr(server, option, True)
        assert [item for item in sent(server, driver, HOLD) if item[0] != WINDOW] == [GUARD, ENTER]
        assert server.writes[-1] == (WINDOW, 0, 10000) and server.window() == (0, 0, 10000)
        driver.release({})
        assert server.registers[MODE] == SELF_USE and driver.limits_held is False
        assert driver.connection.diagnostics['failure'] is None


def test_a_window_refused_in_the_passive_mode_as_well_leaves_self_consumption():
    with controlled() as (driver, server, _):
        server.refused[WINDOW] = 3
        assert refusal(driver, HOLD) == 'rejected' and server.registers[MODE] == SELF_USE


def test_a_later_window_that_is_refused_leaves_the_former_one():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[WINDOW] = 3
        server.writes.clear()
        assert refusal(driver, CHARGE) == 'rejected'
        assert not server.writes and server.window() == (0, 0, 10000)


# Release and restart

OWN = {TIMEOUT: 60, TIMEOUT + 1: 0, WINDOW + 1: 100, WINDOW + 2: 0xFFFF, WINDOW + 3: 0xFC18, WINDOW + 5: 1000}


def test_the_release_writes_the_former_settings_back_and_only_once():
    with controlled(OWN) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        assert dict(driver.held_settings) == {'operating_mode': 0, 'timeout_s': 60, 'timeout_action': 0,
                                              'grid_power': 100, 'least_power': -1000, 'greatest_power': 1000}
        server.writes.clear()
        driver.release({})
        # Self-consumption comes first: what follows no longer has an effect.
        assert server.writes == [LEAVE, (WINDOW, -1000, 1000), (TIMEOUT, 60, 0)]
        assert server.window() == (100, -1000, 1000) and driver.limits_held is False
        driver.release({})
        assert len(server.writes) == 3


def test_the_release_writes_only_what_differs():
    with controlled({TIMEOUT: plugin.TIMEOUT_S, TIMEOUT + 1: 1, WINDOW + 5: 10000}) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.release({})
        assert server.writes == [ENTER, LEAVE]


@pytest.mark.parametrize('kept,after', [(True, [LEAVE, (WINDOW, -1000, 1000), (TIMEOUT, 60, 0)]),
                                        (False, [LEAVE, (TIMEOUT, 0, 0)])], ids=['remembered', 'only the mark'])
def test_after_a_restart_the_former_settings_are_given_back(kept, after):
    with controlled(OWN) as (driver, server, _):
        driver.apply(HOLD, {})
        again = BATTERY_DRIVERS['sofar_modbus'](None, {'host': '127.0.0.1', 'port': driver.client.port})
        again.limits_held, again.held_settings = True, dict(driver.held_settings) if kept else {}
        server.writes.clear()
        again.release({})  # Control has been switched off in the options meanwhile.
        assert server.writes == after
        again.close()


def test_after_a_restart_an_own_command_goes_on():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.sent = None  # A new driver knows only what is remembered.
        assert sent(server, driver, HOLD) == [] and dict(driver.held_settings)['timeout_s'] == 0
        server.registers[TIMEOUT], driver.sent = 0, None
        assert sent(server, driver, HOLD) == [GUARD]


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
        assert sent(server, driver, HOLD) == [ENTER] and server.battery == 0


@pytest.mark.parametrize('lost,missing', [(TIMEOUT, [(WINDOW, 0, 10000), ENTER]), (WINDOW, [ENTER]), (MODE, [])])
def test_a_command_with_a_lost_answer_is_completed_by_the_next_one(lost, missing):
    with controlled(solar=0) as (driver, server, _):
        server.refused[lost] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        server.refused.clear()
        assert sent(server, driver, HOLD) == missing
        assert (server.registers[MODE], server.registers[TIMEOUT]) == (PASSIVE, plugin.TIMEOUT_S)
        assert server.window() == (0, 0, 10000)
        driver.release({})
        assert (server.registers[MODE], server.registers[TIMEOUT], server.window()) == (SELF_USE, 0, (0, 0, 0))


# Other controls

@pytest.mark.parametrize('mode,reason', [(PASSIVE, 'forcible_foreign'), (TIME_OF_USE, 'storage_mode'),
                                         (4, 'storage_mode')])
def test_a_battery_driven_by_something_else_is_not_commanded(mode, reason):
    with controlled({MODE: mode}) as (driver, server, _):
        assert [refusal(driver, command) for command in (HOLD, CHARGE, FREE)] == [reason] * 3
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('change,reason', [
    (lambda server: server.write(WINDOW, (0, 0, 0, 100, 0, 200)), 'forcible_foreign'),
    (lambda server: server.write(MODE, (SELF_USE,)), 'readback_mismatch')], ids=['window', 'mode'])
def test_a_command_the_device_does_not_keep_is_not_repeated_forever(change, reason):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        for _ in range(plugin.ATTEMPTS - 1):
            change(server)
            driver.apply(HOLD, {})
            assert server.window() == (0, 0, 10000) and server.registers[MODE] == PASSIVE
            advance(10)
        change(server)
        server.writes.clear()
        assert [refusal(driver, HOLD) for _ in range(3)] == [reason] * 3 and not server.writes
        # Hours apart, the same happens now and then: a gateway that restarts at night.
        for _ in range(2 * plugin.ATTEMPTS):
            advance(plugin.LOST_S)
            change(server)
            driver.apply(HOLD, {})


def test_another_control_is_noticed_while_nothing_is_limited():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.apply(FREE, {})
        reasons = []
        for _ in range(plugin.ATTEMPTS):
            server.write(MODE, (PASSIVE,))
            try:
                driver.apply(FREE, {})
                assert server.registers[MODE] == SELF_USE
            except ModbusError as error:
                reasons.append(error.reason)
        assert reasons == ['forcible_foreign']


# Effect

@pytest.mark.parametrize('command,power', [(HOLD, -3000), (BatteryCommand('limits', 1000, 10000), 3000),
                                           (CHARGE, 7000)])
def test_a_window_without_effect_is_reported(command, power):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = power
        advance(1)
        for _ in range(0, plugin.EFFECT_S - 10, 10):
            advance(10)
            assert sent(server, driver, command) == []
        advance(10)
        assert refusal(driver, command) == 'readback_mismatch'
        # A wider window the battery keeps to is no failure any more.
        driver.apply(BatteryCommand('limits', 9000, 9000), {})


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
        assert not driver.grid_charge_available


@pytest.mark.parametrize('level,command', [(95, CHARGE), (50, BatteryCommand('grid_charge', 300))])
def test_a_battery_that_may_take_little_is_no_failure(level, command):
    with controlled({0x0608: level}, solar=0) as (driver, server, advance):
        server.takes = 0
        for _ in range(0, 2 * plugin.START_S, 10):
            driver.apply(command, {})
            advance(10)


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
        assert reported == [('remote_timeout', 300), ('battery_power_window', '-3000 … 2000 W'),
                            ('operating_mode', 3)]
