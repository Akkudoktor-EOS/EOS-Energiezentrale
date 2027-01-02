"""SolaX X1- and X3-Hybrid G4: measurements and remote control over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
import errno
from itertools import count
import socket
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import solax_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device, modbus_late, modbus_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, command_failure_reason,
    pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.solax_modbus import IDLE, NORMAL, PASSWORD, REMOTE, X1, X3, signed, solax

FREE, HOLD = BatteryCommand('limits', 9000, 9000), BatteryCommand('block_discharge', 9000, 0)
REST, CHARGE = BatteryCommand('limits'), BatteryCommand('grid_charge', 4000)
LITTLE_CHARGE, LITTLE_DISCHARGE = BatteryCommand('limits', 1000, 9000), BatteryCommand('limits', 9000, 1500)
LOCKED = {0x54: 0}


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, function, address):
    return sum(1 for request in server.requests if request[:2] == (function, address))


def modes(server):
    """The writes as (mode, battery power with charging positive)."""
    return [(words[0], -signed(words[13] | words[14] << 16, 32))
            for function, _, words in server.writes if function == 16]


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with solax(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds, reads=True):
            now[0] += seconds
            server.tick(seconds)
            if reads:
                return driver.read({}, NOW)
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_late, 'monotonic', side_effect=lambda: now[0]):
            yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return modes(server)


def refusal(driver, command):
    with pytest.raises(ModbusError) as failure:
        driver.apply(command, {})
    return failure.value.reason


def run(driver, advance, command, seconds, step=5):
    for _ in range(0, seconds, step):
        driver.apply(command, {})
        advance(step)


def given_back(driver, advance):
    """The mark is gone once what the device shows can no longer be from before the last command."""
    for _ in range(0, modbus_late.LATE_S + modbus_late.REPEAT_S + 5, 5):
        advance(5)
    return driver.limits_held is False


def restarted(driver):
    """The plugin after a restart of Home Assistant that has not released the device."""
    driver.client.close()
    new = BATTERY_DRIVERS['solax_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True})
    new.client.pause, new.limits_held, new.held_settings = 0, driver.limits_held, driver.held_settings
    return new


# Reading

@pytest.mark.parametrize('model', [X1, X3])
@pytest.mark.parametrize('solar,house,charge,discharge,grid', [
    (3000, 500, 2500, 0, 0), (0, 1700, 0, 1700, 0), (12000, 500, 9000, 0, -2500), (0, 9700, 0, 9000, 700)])
def test_both_models_report_battery_pv_grid_ac_and_house(model, solar, house, charge, discharge, grid):
    with solax(holdings={0x15: model}, solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, charge, discharge)
        assert watts(value) == {'solar': solar, 'inverter_ac': house - grid, 'grid': grid, 'house_total': house}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


def test_one_cycle_takes_one_request():
    with controlled() as (driver, server, advance):
        driver.read({}, NOW)
        server.requests.clear()
        for _ in range(5):
            advance(5)
        assert [request[:2] for request in server.requests] == [(4, 0)] * 5
        advance(plugin.METER_CHECK_S)
        assert asked(server, 4, 0xB8) == 1


@pytest.mark.parametrize('word,missing', [(101, {'battery_soc'}), (0xFFFF, {'battery_soc'}), (0, set())])
def test_only_a_state_of_charge_up_to_100_percent_counts(word, missing):
    with solax({0x1C: word}) as (driver, _):
        value = driver.read({}, NOW)
        assert value.soc == (None if missing else word) and set(driver._source_problems) == missing
        assert value.charge == 2500


def test_without_a_connected_battery_the_rest_is_still_read():
    with solax({0x17: 0}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge, value.soc_sample) == (None, None, None, None)
        assert watts(value)['solar'] == 3000
        assert set(driver._source_problems) == {'battery_soc', 'battery_charge', 'battery_discharge'}


@pytest.mark.parametrize('kind,grid,problems', [
    ([0], None, {'grid', 'house_total'}), ([1], -9500, set()), ([], -9500, set())])
def test_a_lost_meter_is_no_reading_but_a_current_transformer_has_no_such_state(kind, grid, problems):
    with controlled({0x17: 1}, solar=19000) as (driver, server, advance):
        server.holdings.update({0x115: kind[0]} if kind else {})
        if not kind:
            del server.holdings[0x115]
        server.inputs[0xB8] = 0
        value = driver.read({}, NOW)
        assert watts(value)['grid'] == grid and set(driver._source_problems) == problems
        assert (value.measurements['grid'].sample is None) == (grid is None)
        server.inputs[0xB8] = 1
        assert watts(advance(plugin.METER_CHECK_S))['grid'] == -9500


@pytest.mark.parametrize('states,supply', [
    ([(NORMAL, 0)], 'grid'), ([(REMOTE, 0)], 'grid'), ([(IDLE, 0)], 'grid'), ([(0, 0)], None), ([(3, 0)], None),
    ([(7, 1)], 'backup'), ([(7, 0)], 'backup'), ([(NORMAL, 1)], 'backup'), ([(6, 0)], 'unknown'),
    ([(7, 1), (0, 0)], 'backup'), ([(7, 1), (0, 0), (NORMAL, 0)], 'grid'), ([(NORMAL, 0), (3, 0)], 'grid')])
def test_the_supply_told_last_counts_even_if_the_device_is_identified_again(states, supply):
    with solax() as (driver, server):
        for run_mode, off_grid in states:
            server.inputs.update({0x09: run_mode, 0x1A: off_grid})
            value = driver.read({}, NOW)
            driver.connection.identified = None
        assert value.power_supply == (supply and PowerSupplyReading(supply, NOW))


@pytest.mark.parametrize('told', [NORMAL, 7])
@pytest.mark.parametrize('silent', [0, 1, 3, 4])
def test_a_supply_that_nothing_confirms_any_more_becomes_unknown(told, silent):
    with solax() as (driver, server):
        server.inputs[0x09] = told
        assert driver.read({}, NOW).power_supply.sample == NOW
        server.inputs[0x09] = silent
        for seconds, mode in ((60, 'grid' if told == NORMAL else 'backup'), (180, 'unknown')):
            assert driver.read({}, NOW + timedelta(seconds=seconds)).power_supply.mode == mode
        # A gap of any length does not matter once the device tells it again, also asleep.
        server.inputs[0x09] = IDLE
        assert driver.read({}, NOW + timedelta(hours=9)).power_supply.mode == 'grid'


def test_a_supply_told_between_two_readings_counts_as_well():
    with controlled() as (driver, server, advance):
        assert driver.read({}, NOW).power_supply.mode == 'grid'
        server.inputs[0x1A] = 1
        advance(plugin.SAMPLE_MAX_AGE_S + 1, reads=False)
        driver.power_limits({})
        server.inputs.update({0x09: 0, 0x1A: 0})
        assert driver.read({}, NOW).power_supply.mode == 'backup'


@contextmanager
def regulated():
    """The control with this driver, not armed: a cycle in the given run mode, and whether control is paused."""
    with temporary_project_directory() as directory, controlled() as (_, server, advance):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # As in Home Assistant: the group checks the status before the control gets it.
        config.battery = DeviceSite(None, [
            {'id': 'storage', 'name': 'SolaX', 'kind': 'battery', 'plugin': 'solax_modbus', 'grid_source': True,
             'parameters': {'host': '127.0.0.1', 'port': server.server_address[1]}}])
        ((_, driver),) = config.battery.batteries
        driver.client.pause = 0
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        clock = count(1)

        def paused(run_mode, off_grid=0):
            server.inputs.update({0x09: run_mode, 0x1A: off_grid})
            # Long enough for the meter to be asked again.
            advance(plugin.METER_CHECK_S, reads=False)
            server.inputs.update({0x09: run_mode, 0x1A: off_grid})
            app.tick(NOW, next(clock))
            return app.backup_paused
        yield paused, driver, server


def test_only_backup_and_the_change_to_it_pause_the_control():
    with regulated() as (paused, _, _):
        states = ((NORMAL,), (IDLE,), (3,), (REMOTE,), (7, 1), (0,), (NORMAL,), (6,), (0,), (NORMAL,))
        assert [paused(*state) for state in states] == [False] * 4 + [True, True, False, True, True, False]


def test_backup_pauses_the_control_although_the_meter_does_not_answer():
    with regulated() as (paused, driver, server):
        assert not paused(NORMAL)
        server.errors[4, 0xB8] = 4
        # On the grid a reading that fails is bridged as before.
        assert not paused(NORMAL)
        assert paused(7, 1)
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', 0xB8)]
        server.errors.clear()
        assert not paused(NORMAL)


def test_the_grid_meter_can_be_left_to_another_device():
    with solax(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)
        assert not asked(server, 4, 0xB8)


@pytest.mark.parametrize('kind', [0, 0x20, 0x19, 0x18, 0xFFFF])
def test_another_inverter_is_refused_before_its_registers_are_read(kind):
    with solax(holdings={0x15: kind}) as (driver, server):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and not asked(server, 4, 0)


# Setup

@pytest.mark.parametrize('inputs,expected', [
    ({}, (12000, 9000, 9000)),
    # A cold battery takes less, but not equally less in both directions.
    ({0x24: 20, 0x25: 250}, (12000, 7500, 7500)), ({0x24: 50, 0x25: 60}, (12000, None, None)),
    # A full battery reports 0 A for charging.
    ({0x24: 0}, (12000, 9000, 9000)),
    ({0x24: 0, 0x25: 0, 0x26: 0}, (None, 10000, 10000)),
    ({0x24: 500, 0x26: 0x4C08, 0x27: 1}, (85000, 10000, 10000))])
def test_the_setup_takes_size_and_powers_from_the_device(inputs, expected):
    with solax(inputs, solar=0, house=0) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(*expected, hybrid=True, grid_meter=None)
        assert not server.writes and not driver.client.connected
    with solax(inputs, solar=0, house=20000) as (driver, _):
        assert driver.nameplate().grid_meter is True


@pytest.mark.parametrize('password', ['12345', '-1', 'abcd', '²'])
def test_a_password_that_cannot_be_one_is_refused_without_naming_it(password):
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['solax_modbus'](None, {'host': '192.0.2.10', 'unlock_password': password})
    assert failure.value.parameter == 'unlock_password' and password not in str(failure.value)


# Control

def test_without_consent_nothing_is_written():
    with solax() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('model', [X1, X3])
@pytest.mark.parametrize('command,solar,house,mode,power', [
    # Blocked discharging is a mode of the device, blocked in both directions a battery power of 0 W.
    (HOLD, 0, 2000, 7, 0), (HOLD, 5000, 2000, 7, 3000), (REST, 5000, 2000, 4, 0), (REST, 0, 2000, 4, 0),
    # Limited powers follow the house: up to the limit, and not beyond the demand or the surplus.
    (LITTLE_DISCHARGE, 0, 2000, 4, -1500), (LITTLE_DISCHARGE, 0, 800, 4, -800),
    (LITTLE_CHARGE, 5000, 2000, 4, 1000), (LITTLE_CHARGE, 2600, 2000, 4, 600),
    (BatteryCommand('limits', 0, 9000), 5000, 2000, 4, 0), (BatteryCommand('limits', 0, 9000), 0, 2000, 4, -2000),
    (BatteryCommand('block_discharge', 1000, 9000), 5000, 2000, 4, 1000),
    (BatteryCommand('block_discharge', 1000, 9000), 0, 2000, 4, 0),
    (CHARGE, 0, 2000, 4, 4000), (CHARGE, 5000, 2000, 4, 4000)])
def test_every_command_has_its_mode_and_effect(model, command, solar, house, mode, power):
    with controlled(holdings={0x15: model}, solar=solar, house=house) as (driver, server, advance):
        driver.read({}, NOW)
        written = sent(server, driver, command)
        assert [item[0] for item in written] == [mode] and server.battery == power
        assert advance(5) is not None and watts(driver.read({}, NOW))['house_total'] == house
        driver.release({})
        assert modes(server)[-1] == (0, 0) and server.mode == 0


def test_the_whole_block_is_written_at_once():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        driver.release({})
        assert server.writes == [(16, 0x7C, [4, 1, 0, 0, 0, 0, plugin.DURATION_S, 0, 0, 0, 0, 0, 0, 0xF060, 0xFFFF]),
                                 (16, 0x7C, [0, 1, *[0] * 13])]


def test_the_battery_power_is_reported_with_charging_positive():
    with controlled(solar=0, house=2000) as (driver, _, advance):
        reported = []
        driver.write_listener = lambda setting, value: reported.append((setting, value))
        for command in (CHARGE, LITTLE_DISCHARGE, HOLD, FREE):
            driver.apply(command, {})
            advance(5)
        assert reported == [('remote_power', 4000), ('remote_power', -1500), ('remote_mode', 7), ('remote_mode', 0)]


def test_limits_the_battery_has_anyway_leave_the_device_alone():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        # What the battery can take has risen a little since the setup.
        server.inputs[0x24] = 340
        driver.connection.sample = None
        assert sent(server, driver, FREE) == []
        server.inputs[0x24] = 400
        driver.connection.sample = None
        server.holdings[0xBA] = 12000
        assert sent(server, driver, BatteryCommand('limits', 8000, 9000)) == [(4, 2500)]


def test_a_full_battery_needs_no_limit_for_charging():
    with controlled({0x1C: 100}) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('limits', 0, 9000)) == []
        assert sent(server, driver, REST) == [(7, 0)]


def test_a_limited_power_follows_the_house_in_steps_and_is_renewed():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        command = BatteryCommand('limits', 9000, 3000)
        assert sent(server, driver, command) == [(4, -1000)]
        for house, written in ((1090, []), (1100, [(4, -1100)]), (5000, [(4, -3000)]), (400, [(4, -400)])):
            server.house = house
            advance(5)
            assert sent(server, driver, command) == written
        server.house, server.solar = 0, 2000
        advance(5)
        assert sent(server, driver, command) == [(4, 2000)]
        advance(plugin.RENEW_S - 5)
        assert sent(server, driver, command) == []
        advance(5)
        assert sent(server, driver, command) == [(4, 2000)] and server.left == plugin.DURATION_S


@pytest.mark.parametrize('exported', [0x7FFFFFFF, 0x80000000, 1000001])
def test_a_grid_power_no_house_can_have_drives_no_command(exported):
    with controlled(solar=0, house=1000) as (driver, server, _):
        server.set(0x46, exported)
        value = driver.read({}, NOW)
        assert watts(value)['grid'] is None and watts(value)['house_total'] is None
        assert value.measurements['grid'].sample is None and value.soc == 50
        assert set(driver._source_problems) == {'grid', 'house_total'}
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(LITTLE_CHARGE, {})
        assert pauses_control(failure.value) and not server.writes


def test_the_own_meter_counts_before_the_demand_the_control_has_measured_earlier():
    with controlled(solar=0, house=1000) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('limits', 9000, 3000, net_demand_w=-2000)) == [(4, -1000)]


def test_without_a_meter_of_its_own_the_demand_of_the_control_counts():
    with controlled(solar=0, house=1000, grid_meter_enabled=False) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('limits', 9000, 3000, net_demand_w=1700.5)) == [(4, -1700)]
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(BatteryCommand('limits', 9000, 3000), {})
        assert brief_device_failure(failure.value)
        # A battery that is to rest or only to charge from PV needs no demand.
        assert sent(server, driver, HOLD) == [(7, 0)] and sent(server, driver, REST) == [(4, 0)]


@pytest.mark.parametrize('interval', [5, 60, 120])
def test_the_remote_control_never_runs_out_between_two_commands(interval):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        for _ in range(8):
            driver.apply(HOLD, {})
            assert server.left > interval
            advance(interval)
            assert server.mode == 7 and server.battery == 0


@pytest.mark.parametrize('expired', [0, 6])
def test_without_commands_the_device_ends_it_itself_and_a_new_command_starts_it_again(expired):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        server.expired = expired
        driver.apply(HOLD, {})
        advance(plugin.DURATION_S)
        assert server.battery == -3000 and server.mode == expired
        assert sent(server, driver, HOLD) == [(7, 0)] and server.battery == 0
        server.tick(plugin.DURATION_S)
        driver.release({})
        assert server.mode == 0 and given_back(driver, advance)


def test_measurements_of_the_same_cycle_are_used_and_older_ones_read_again():
    with controlled() as (driver, server, advance):
        driver.read({}, NOW)
        driver.apply(REST, {})
        assert asked(server, 4, 0) == 1
        advance(plugin.SAMPLE_MAX_AGE_S + 1, reads=False)
        driver.apply(REST, {})
        assert asked(server, 4, 0) == 2


@pytest.mark.parametrize('answer', ['lost', 6])
def test_a_lost_or_refused_command_is_sent_again_as_a_whole(answer):
    with controlled(solar=0) as (driver, server, _):
        server.errors[16, 0x7C] = answer
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        server.errors.clear()
        assert sent(server, driver, HOLD) == [(7, 0)] and server.mode == 7
        # The command may have arrived although its answer is missing: the former one is sent again, too.
        server.errors[16, 0x7C] = answer
        with pytest.raises(OSError):
            driver.apply(CHARGE, {})
        server.errors.clear()
        assert sent(server, driver, HOLD) == [(7, 0)] and server.mode == 7


@pytest.mark.parametrize('before', [False, True])
def test_a_mode_the_device_does_not_take_is_repeated_and_then_reported(before):
    with controlled(solar=0, house=0) as (driver, server, advance):
        if before:
            driver.apply(HOLD, {})
        server.obeys = False
        run(driver, advance, REST, modbus_late.LATE_S)
        assert modes(server)[before:] == [(4, 0)] * (modbus_late.LATE_S // modbus_late.REPEAT_S)
        advance(5)
        server.writes.clear()
        assert refusal(driver, REST) == 'readback_mismatch' and driver.limits_held is True and not server.writes
        driver.release({})
        assert server.mode == 0 and given_back(driver, advance)


def test_a_battery_that_is_not_connected_is_not_commanded():
    with controlled({0x17: 0}) as (driver, server, _):
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        # It may be connected again soon.
        assert pauses_control(failure.value) and not server.writes


@pytest.mark.parametrize('block', [(4, 0x100), (3, 0x7B)])
def test_values_the_device_fails_to_read_only_pause_the_control(block):
    with controlled() as (driver, server, _):
        server.errors[block] = 4
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert pauses_control(failure.value) and not server.writes
        # What it does not know at all does not, and neither does a command that it refuses.
        server.errors[block] = 3
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert not pauses_control(failure.value) and not server.writes
        server.errors = {(16, 0x7C): 4}
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert not pauses_control(failure.value)


@pytest.mark.parametrize('command,mode', [(FREE, 0), (HOLD, 7), (LITTLE_DISCHARGE, 4)])
def test_a_battery_that_names_no_limits_for_a_while_is_controlled_up_to_the_rated_power(command, mode):
    with controlled({0x24: 0, 0x25: 0}, solar=0, house=2000) as (driver, server, _):
        assert driver.power_limits({}) == (10000, 10000)
        driver.apply(BatteryCommand(command.mode, 10000, command.discharge_w and command.discharge_w + 1000), {})
        assert server.mode == mode


@pytest.mark.parametrize('inputs,limits', [
    ({0x25: 500}, (9000, 10000)),
    # A full, an empty, a sleeping battery, and one that names nothing for a while.
    ({0x24: 0}, (0, 9000)), ({0x25: 0}, (9000, 0)), ({0x09: IDLE}, (9000, 0)), ({0x24: 0, 0x25: 0}, (10000, 10000))])
def test_the_power_limits_are_those_of_battery_and_inverter(inputs, limits):
    with solax(inputs) as (driver, _):
        assert driver.power_limits({}) == limits


# Which devices are controlled

@pytest.mark.parametrize('holdings,accepted', [
    ({}, True), ({0x7B: 0, 0x7C: 0}, True), ({0x7B: 140}, False), ({0x7C: 139}, False),
    ({0x7B: 0, 0x7D: 40}, False), ({0x7C: 0, 0x83: 39}, False), ({0x7B: 141, 0x7C: 140}, True),
    ({0x15: X1, 0x7B: 144, 0x7C: 141}, True), ({0x15: X1, 0x7B: 143}, False), ({0x15: X1, 0x7C: 140}, False),
    ({0x130: 1}, False), ({0x130: 2}, False)])
def test_an_older_firmware_and_a_parallel_system_are_only_read(holdings, accepted):
    with controlled(holdings=holdings) as (driver, server, advance):
        if accepted:
            assert sent(server, driver, HOLD) == [(7, 0)]
            return
        for _ in range(2):
            assert refusal(driver, HOLD) == 'remote_control_unsupported'
        assert not server.writes and advance(5).soc == 50 and driver.limits_held is False


@pytest.mark.parametrize('command', [None, HOLD, CHARGE, REST])
@pytest.mark.parametrize('change', [{0x130: 1}, {0x7B: 140}])
@pytest.mark.parametrize('locked', [True, False])
def test_a_device_identified_anew_is_checked_before_anything_is_written(change, command, locked):
    with controlled(solar=0, unlock_password=str(PASSWORD)) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.holdings.update(change)
        if locked:
            server.restart()
        driver.connection.identified = None
        server.writes.clear()
        advance(5)
        with pytest.raises(ModbusError) as failure:
            driver.release({}) if command is None else driver.apply(command, {})
        assert failure.value.reason == 'remote_control_unsupported' and not server.writes
        # What still runs ends by itself: until then the mark stays, without another write.
        assert driver.limits_held is True
        advance(plugin.DURATION_S)
        for _ in range(3):
            advance(modbus_late.REPEAT_S)
        assert not server.writes and server.mode == 0 and driver.limits_held is False


def test_a_device_that_does_not_show_its_mode_is_only_read():
    with controlled() as (driver, server, _):
        del server.inputs[0x100]
        with patch.object(server, 'balance'):
            assert refusal(driver, HOLD) == 'remote_control_unsupported' and not server.writes


def test_a_check_without_an_answer_does_not_give_up_the_command_that_runs():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.connection.identified = None
        server.zeros[3, plugin.VERSIONS] = 2
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        assert sent(server, driver, HOLD) == [] and server.mode == 7


def test_the_mode_after_a_command_that_ran_out_is_no_end_of_the_remote_control():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.expired, server.lag = 6, 300
        driver.apply(HOLD, {})
        for _ in range(60):
            advance(15)
        driver.release({})
        for _ in range(4):
            advance(modbus_late.REPEAT_S)
        assert driver.limits_held is True
        assert sent(server, driver, HOLD) == [(7, 0)]
        driver.release({})
        assert given_back(driver, advance)


def test_a_device_that_stays_in_the_mode_after_a_command_that_ran_out_is_reported():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.expired = 6
        driver.apply(HOLD, {})
        advance(plugin.DURATION_S)
        server.obeys = False
        driver.release({})
        for _ in range(0, plugin.DURATION_S + modbus_late.LATE_S, 15):
            advance(15)
        assert [row['details']['reason'] for row in driver.telemetry_status] == ['settings_unconfirmed']
        assert driver.limits_held is True and server.mode == 6


def test_a_battery_needs_not_follow_a_command_that_ran_out_in_a_gap():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = 300
        run(driver, advance, HOLD, 330)
        # The command has ended, but is still shown.
        for _ in range(20):
            advance(15)
        driver.apply(HOLD, {})
        assert server.mode == 7


def test_after_a_long_gap_a_sleeping_device_is_left_alone():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(3600)
        server.inputs[0x09] = IDLE
        advance(5)
        assert sent(server, driver, HOLD) == [] and not server.writes


@pytest.mark.parametrize('command', [HOLD, FREE])
def test_what_still_runs_long_after_an_end_that_was_never_shown_is_another_control(command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.freeze()
        driver.release({})
        for _ in range(0, plugin.DURATION_S + modbus_late.LATE_S + 60, 5):
            advance(5)
        server.writes.clear()
        assert refusal(driver, command) == 'forcible_foreign' and not server.writes
        assert [row['details']['reason'] for row in driver.telemetry_status] == ['forcible_foreign']


def test_a_parallel_system_stays_one_after_answers_of_nothing_but_zeros():
    with controlled(holdings={0x130: 1}) as (driver, server, _):
        for _ in range(2):
            assert refusal(driver, HOLD) == 'remote_control_unsupported' and not server.writes
            server.zeros[3, 0x130] = 2


def test_a_refused_device_does_not_hide_a_remote_control_from_before_a_restart():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {'mode_7': 7}
        server.drive(7)
        server.holdings[0x130] = 1
        assert refusal(driver, HOLD) == 'remote_control_unsupported'
        with pytest.raises(ModbusError):
            driver.release({})
        assert driver.limits_held is True
        server.drive(0)
        assert given_back(driver, advance) and not server.writes


@pytest.mark.parametrize('grid', [True, False])
@pytest.mark.parametrize('inputs,required,enough', [
    ({}, 1500, True), ({}, 1501, False), ({0x25: 5}, 150, True), ({0x25: 5}, 150.5, False), ({0x25: 5}, 880, False),
    # Only charging is allowed, or nothing is said about either.
    ({0x25: 0}, 100, False), ({0x24: 0, 0x25: 0}, 1500, True), ({0x09: IDLE}, 100, False), ({0x25: 5}, 0, True)])
def test_a_vehicle_only_starts_if_the_battery_can_support_it(grid, inputs, required, enough):
    with controlled(inputs, solar=0, house=0, grid_meter_enabled=grid) as (driver, server, _):
        assert driver.uses_dispatch_context
        command = BatteryCommand('limits', 0, 1500, net_demand_w=0, required_discharge_w=required)
        if enough:
            # Before the vehicle draws power, nothing is discharged for it.
            assert sent(server, driver, command) == [(4, 0)]
            return
        with pytest.raises(ValueError):
            driver.apply(command, {})
        assert not server.writes


def test_a_blocked_battery_supports_no_vehicle():
    with controlled() as (driver, server, _):
        with pytest.raises(ValueError):
            driver.apply(BatteryCommand('block_discharge', 9000, 9000, required_discharge_w=500), {})
        assert not server.writes


# Unlocking

def test_the_password_unlocks_the_device_once_for_the_first_command():
    with controlled(LOCKED, unlock_password=str(PASSWORD)) as (driver, server, advance):
        assert advance(5).soc == 50 and sent(server, driver, FREE) == []
        driver.apply(HOLD, {})
        assert [write[:2] for write in server.writes] == [(6, 0), (16, 0x7C)] and server.mode == 7
        advance(5)
        # Restarted: locked again, and the remote control is gone.
        server.restart()
        advance(5)
        server.writes.clear()
        driver.apply(HOLD, {})
        assert [write[:2] for write in server.writes] == [(6, 0), (16, 0x7C)] and server.mode == 7


@pytest.mark.parametrize('solar', [0, 3000])
def test_a_refused_password_is_reported_and_not_tried_again(solar):
    with controlled(LOCKED, unlock_password='4321', solar=solar) as (driver, server, advance):
        # The device may show late that it is unlocked.
        run(driver, advance, HOLD, modbus_late.LATE_S)
        for _ in range(3):
            assert refusal(driver, HOLD) == 'remote_control_locked'
        assert [write for write in server.writes if write[0] == 6] == [(6, 0, [4321])] and server.mode == 0


def test_a_lock_shown_late_after_the_last_password_does_not_end_the_control():
    with controlled(unlock_password=str(PASSWORD), solar=0, house=2000) as (driver, server, advance):
        server.lag = 300
        server.swallowed = 2
        run(driver, advance, HOLD, 60)
        assert asked(server, 6, 0) == 3
        shown = server.shown
        with patch.object(server, 'shown', lambda address: 0 if address == 0x54 else shown(address)):
            run(driver, advance, HOLD, 200)
        assert asked(server, 6, 0) == 3 and server.mode == 7


def test_a_lock_shown_late_is_no_restart_of_the_device():
    with controlled(LOCKED, unlock_password=str(PASSWORD), solar=0, house=2000) as (driver, server, advance):
        shown = server.shown
        with patch.object(server, 'shown', lambda address: 0 if address == 0x54 else shown(address)):
            run(driver, advance, HOLD, 300)
        assert [write for write in server.writes if write[0] == 6] == [(6, 0, [PASSWORD])] and server.mode == 7


@pytest.mark.parametrize('behind', [0, 300])
def test_a_restarted_device_is_unlocked_again_even_if_it_shows_that_late(behind):
    with controlled(LOCKED, unlock_password=str(PASSWORD), solar=0, house=2000) as (driver, server, advance):
        server.lag = 300
        run(driver, advance, HOLD, 400)
        server.restart()
        shown = server.shown
        # The state of the lock may also be up to date.
        with patch.object(server, 'shown', lambda address: (
                server.inputs[0x54] if address == 0x54 and not behind else shown(address))):
            advance(5)
            run(driver, advance, HOLD, 5 if not behind else modbus_late.REPEAT_S + 5)
            assert server.mode == 7
            run(driver, advance, HOLD, 600)
        assert server.mode == 7


def test_a_locked_device_without_a_password_is_not_commanded():
    with controlled(LOCKED) as (driver, server, _):
        assert refusal(driver, HOLD) == 'remote_control_locked' and not server.writes


def test_an_unlocked_device_does_not_get_the_password_again_when_the_command_fails():
    with controlled(LOCKED, unlock_password=str(PASSWORD)) as (driver, server, _):
        server.errors[16, 0x7C] = 6
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.errors.clear()
        driver.apply(HOLD, {})
        assert [write[:2] for write in server.writes] == [(6, 0), (16, 0x7C)] and server.mode == 7


def test_a_command_in_effect_needs_one_request_per_cycle():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        before = len(server.requests)
        run(driver, advance, HOLD, 20)
        assert len(server.requests) - before == 4


def test_a_renewal_does_not_send_the_password():
    with controlled(unlock_password=str(PASSWORD)) as (driver, server, advance):
        run(driver, advance, HOLD, 3 * plugin.RENEW_S)
        assert len(modes(server)) == len(server.writes) == 3


def test_a_restart_that_is_shown_late_does_not_leave_the_device_locked_until_then():
    with controlled(unlock_password=str(PASSWORD)) as (driver, server, advance):
        server.lag = 100
        run(driver, advance, CHARGE, 150)
        driver.release({})
        server.restart()
        run(driver, advance, CHARGE, plugin.RENEW_S + 5)
        assert server.mode == 4


def test_a_lost_command_is_repeated_even_if_the_password_is_refused():
    with controlled(unlock_password=str(PASSWORD)) as (driver, server, advance):
        server.swallowed, server.errors[6, 0] = 1, 4
        run(driver, advance, HOLD, modbus_late.REPEAT_S + 5)
        assert server.mode == 7


def test_after_a_lost_answer_the_password_may_be_sent_again():
    with controlled(LOCKED, unlock_password='0042') as (driver, server, advance):
        server.password = 42
        server.errors[6, 0] = 6
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.errors.clear()
        advance(plugin.RENEW_S)
        driver.apply(HOLD, {})
        assert server.mode == 7


# A connection that breaks is opened again once for the same request.
@pytest.mark.parametrize('answer,times', [(3, 1), (4, 1), (6, 1), ('dropped', 2)])
def test_a_password_that_is_not_accepted_is_tried_three_times_and_then_only_much_later(answer, times):
    with controlled(LOCKED, unlock_password='4321') as (driver, server, advance):
        server.errors[6, 0] = answer
        for second in range(0, plugin.RETRY_S, 5):
            with pytest.raises((ModbusError, ConnectionError)) as failure:
                driver.apply(HOLD, {})
            # Soon once more, as the device may only be starting.
            assert asked(server, 6, 0) == times * sum(second >= sent for sent in (0, 15, 75))
            assert (getattr(failure.value, 'reason', None) == 'remote_control_locked') == (second > 75)
            advance(5)
        with pytest.raises((ModbusError, ConnectionError)):
            driver.apply(HOLD, {})
        assert asked(server, 6, 0) == 4 * times and not server.writes


def test_the_password_is_not_repeated_with_every_command_the_device_does_not_take():
    with controlled(unlock_password=str(PASSWORD)) as (driver, server, advance):
        server.obeys = False
        run(driver, advance, HOLD, modbus_late.LATE_S)
        assert asked(server, 6, 0) == 3 and len(modes(server)) == modbus_late.LATE_S // modbus_late.REPEAT_S


def test_the_password_shows_up_nowhere(caplog):
    caplog.set_level('DEBUG')
    for password in (str(PASSWORD), '4321'):
        with controlled(LOCKED, unlock_password=password) as (driver, server, _):
            reported, server.errors[4, 0x100] = [], None
            driver.write_listener = lambda setting, value: reported.append((setting, value))
            server.password = PASSWORD
            seen = [driver.info, driver.features]
            try:
                driver.apply(HOLD, {})
            except ModbusError as error:
                seen += [str(error), command_failure_reason({'reason': error.reason})]
            assert reported[0] == ('remote_unlock', '***') and server.writes[0] == (6, 0, [int(password)])
            shown = repr((reported, seen, driver.read_diagnostics, driver._source_problems, driver._operation_context))
            assert password not in shown and password not in caplog.text


def test_only_the_two_writes_of_the_remote_control_exist():
    with controlled(LOCKED, unlock_password=str(PASSWORD)) as (driver, server, _):
        for write in (driver.connection.send, driver.connection.write):
            for address in (0x0000, 0x001F, 0x007C):
                with pytest.raises(ValueError):
                    write(address, 1, 'test')
        for command in (HOLD, REST, CHARGE, FREE):
            driver.apply(command, {})
        driver.release({})
        assert {(function, address, len(words)) for function, address, words in server.writes} == {
            (6, 0x0000, 1), (16, 0x007C, 15)}


# Other controls, restart and release

@pytest.mark.parametrize('mode', [1, 3, 6])
def test_a_battery_another_control_drives_is_not_commanded(mode):
    with controlled() as (driver, server, _):
        server.drive(mode)
        for command in (HOLD, CHARGE):
            assert refusal(driver, command) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.mode == mode


def test_another_control_that_starts_after_the_release_is_not_commanded():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        assert given_back(driver, advance)
        server.requests.clear()
        advance(modbus_late.REPEAT_S)
        # Nothing of the plugin is in effect: the mode is not asked any more.
        assert not asked(server, 4, 0x100)
        server.drive(4)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_another_control_that_starts_soon_after_the_release_with_the_same_mode_is_not_ended():
    with controlled() as (driver, server, advance):
        run(driver, advance, HOLD, 60)
        driver.release({})
        for _ in range(4):
            advance(modbus_late.REPEAT_S)
        server.drive(7)
        server.left = 0
        server.writes.clear()
        for _ in range(60):
            advance(10)
        assert not server.writes and server.mode == 7 and driver.limits_held is False


def test_another_control_is_noticed_with_the_next_renewal_and_not_ended():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.drive(3)
        advance(plugin.RENEW_S)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.mode == 3


@pytest.mark.parametrize('before', [HOLD, LITTLE_DISCHARGE, CHARGE])
def test_another_control_is_noticed_before_the_command_changes(before):
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, before, 15)
        server.drive(1)
        server.writes.clear()
        assert refusal(driver, BatteryCommand('grid_charge', 3000)) == 'forcible_foreign'
        assert server.mode == 1 and not server.writes


def test_what_was_found_to_be_another_control_remains_that():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, HOLD, 15)
        server.drive(4)
        server.writes.clear()
        for _ in range(3):
            assert refusal(driver, REST) == 'forcible_foreign' and not server.writes


# After a restart of Home Assistant

def order(driver, command):
    """A command or a release; whether control has to wait as a former remote control may still run."""
    if command is None:
        return driver.release({})
    try:
        driver.apply(command, {})
    except ModbusError as error:
        assert error.reason == 'former_command' and pauses_control(error)
        return True


@pytest.mark.parametrize('late', [False, True])
@pytest.mark.parametrize('sent', [HOLD, CHARGE])
@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_the_own_remote_control_from_before_a_restart_is_ended_at_once(command, sent, late):
    with controlled(solar=0, house=2000) as (first, server, _):
        first.apply(sent, {})
        server.writes.clear()
        if late:
            server.freeze()
        driver = restarted(first)
        for _ in range(3):
            assert order(driver, command) == (late and command and True or None)
            assert modes(server)[0] == (0, 0) and server.mode == (7 if command is HOLD and not late else 0)
        # What is still shown then may be another one: that is not ended.
        assert not late or len(server.writes) == 1
        driver.client.close()


@pytest.mark.parametrize('shown', [0, 6, 7])
@pytest.mark.parametrize('answer', ['lost', 'dropped', 4])
def test_an_end_without_an_acknowledgement_after_a_restart_is_repeated(shown, answer):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.client.timeout = .05
        driver.limits_held, driver.held_settings = True, {'mode_7': 7}
        server.drive(shown)
        server.errors[16, 0x7C] = answer
        for _ in range(4):
            with pytest.raises(ModbusError):
                driver.release({})
            advance(modbus_late.REPEAT_S)
        server.errors.clear()
        server.writes.clear()
        driver.release({})
        assert server.writes and {mode for mode, _ in modes(server)} == {0} and server.mode == 0


@pytest.mark.parametrize('answer', ['dropped', 4])
def test_a_charge_shown_late_after_a_restart_is_ended_even_after_a_failed_end_and_a_long_gap(answer):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.client.timeout = .05
        driver.limits_held, driver.held_settings = True, {'mode_4': 4}
        server.write(16, 0x7C, [4, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xFFFF & -4000, 0xFFFF])
        shown, server.inputs[0x100] = server.inputs[0x100], 0
        server.errors[16, 0x7C] = answer
        with patch.object(server, 'balance'), pytest.raises(ModbusError):
            driver.release({})
        server.inputs[0x100] = shown
        advance(plugin.DURATION_S + modbus_late.LATE_S, reads=False)
        server.errors.clear()
        assert server.battery == 4000
        driver.release({})
        assert server.battery == -2000


def test_a_mode_left_behind_is_ended_however_often_that_fails_before():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {'mode_7': 7}
        server.drive(6)
        server.errors[16, 0x7C] = 4
        with pytest.raises(ModbusError):
            driver.release({})
        for _ in range(2 * modbus_late.TRIES):
            advance(modbus_late.REPEAT_S)
        server.errors.clear()
        assert given_back(driver, advance) and server.mode == 0


@pytest.mark.parametrize('held', [True, None])
@pytest.mark.parametrize('mode', [4, 7])
@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_without_the_modes_sent_a_remote_control_from_before_a_restart_is_left_to_run_out(held, mode, command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.limits_held = held
        server.drive(mode)
        server.left = 100
        for _ in range(0, 100, 5):
            assert order(driver, command) == (command and True)
            assert not server.writes and server.mode == mode
            advance(5)
        assert not order(driver, command)
        assert server.mode == (7 if command is HOLD else 0)
        assert driver.limits_held if command is HOLD else given_back(driver, advance)


@pytest.mark.parametrize('left', [0, 6])
@pytest.mark.parametrize('mode', [4, 7])
def test_under_a_new_address_the_own_remote_control_is_left_to_run_out(mode, left):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        assert driver.limits_held is False
        server.drive(mode)
        server.left = 100
        for _ in range(0, 100, 5):
            assert order(driver, HOLD) and not server.writes and server.mode == mode
            advance(5)
        # Some devices fall into another mode then.
        if left:
            server.drive(left)
        assert not order(driver, HOLD) and server.mode == 7


@pytest.mark.parametrize('held', [True, False])
@pytest.mark.parametrize('command', [None, HOLD])
def test_a_remote_control_that_goes_on_after_a_restart_is_another_one_and_never_ended(command, held):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.limits_held = held
        server.drive(7)
        for _ in range(0, plugin.DURATION_S + modbus_late.LATE_S, 5):
            order(driver, command)
            assert driver.limits_held is (held or command is HOLD)
            advance(5)
        if command is HOLD:
            assert refusal(driver, HOLD) == 'forcible_foreign'
        advance(5)
        driver.release({})
        assert not server.writes and server.mode == 7 and driver.limits_held is False


def test_a_mode_never_sent_is_another_control_at_once_also_while_the_end_of_the_own_one_is_awaited():
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, {'mode_7': 7}
        server.drive(7)
        server.swallowed = 1
        assert order(driver, HOLD)
        server.drive(4)
        assert refusal(driver, HOLD) == 'forcible_foreign' and len(server.writes) == 1


def test_a_mode_never_sent_is_another_control_at_once_also_after_a_restart():
    with controlled(solar=0) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, {'mode_7': 7}
        server.drive(4)
        assert refusal(driver, HOLD) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and driver.limits_held is False


def test_a_group_waits_for_a_charge_from_before_a_restart_instead_of_discharging_into_it():
    command = BatteryCommand('limits', 9000, 9000, min_soc=10, max_soc=100, net_demand_w=3000)
    with controlled(solar=0, house=0) as (_, charging, advance), solax(solar=0, house=3000) as (_, idle):
        site = DeviceSite(None, [
            {'id': f'solax{number}', 'name': f'SolaX {number}', 'kind': 'battery', 'plugin': 'solax_modbus',
             'capacity_wh': 12000, 'charge_w': 9000, 'discharge_w': 9000,
             'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True}}
            for number, server in enumerate((charging, idle))])
        for _, driver in site.batteries:
            driver.client.pause = 0
        site.batteries[0][1].limits_held = True
        charging.write(16, 0x7C, [4, 1, 0, 0, 0, 0, 30, 0, 0, 0, 0, 0, 0, 0xFFFF & -4000, 0xFFFF])
        assert charging.battery == 4000
        for _ in range(2):
            assert refusal(site, command) == 'former_command' and charging.battery == 4000
            assert idle.battery == -3000 and all(mode != 4 or not power for mode, power in modes(idle))
            advance(15, reads=False)
        site.apply(command, {})
        assert (charging.battery, idle.battery) == (-1500, -1500)
        site.close()


@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_the_mode_a_device_falls_into_after_the_time_is_ended_after_a_restart(command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {'mode_7': 7}
        server.drive(6)
        order(driver, command)
        assert server.mode == (7 if command is HOLD else 0)


@pytest.mark.parametrize('answers', [0, 1])
def test_a_former_remote_control_that_can_not_be_checked_is_reported_after_its_time(answers):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {'mode_7': 7}
        server.drive(7)
        if not answers:
            server.errors[4, 0x100] = 4
            with pytest.raises(ModbusError):
                driver.release({})
        else:
            driver.release({})
            server.errors[4, 0x100] = 4
        for _ in range(0, plugin.DURATION_S + modbus_late.LATE_S - 5, 5):
            advance(5)
            assert not driver.telemetry_status
        advance(5)
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and driver.limits_held is True
        server.errors.clear()
        server.drive(0)
        for _ in range(3):
            advance(modbus_late.REPEAT_S)
        assert not driver.telemetry_status and driver.limits_held is False


@pytest.mark.parametrize('other', [False, True])
@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_after_a_long_gap_only_a_mode_of_its_own_is_ended(command, other):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # Something else has kept it going.
        server.left = 0
        advance(plugin.DURATION_S + modbus_late.LATE_S, reads=False)
        assert server.battery == 4000
        server.writes.clear()
        if other:
            server.drive(5)
            with pytest.raises(ModbusError) as failure:
                order(driver, command) if command is None else driver.apply(command, {})
            assert failure.value.reason == 'forcible_foreign' and not server.writes and server.mode == 5
        else:
            order(driver, command)
            assert server.battery == (0 if command is HOLD else -2000)
            assert command is HOLD or given_back(driver, advance)


@pytest.mark.parametrize('command', [None, HOLD])
def test_what_goes_on_long_after_a_gap_and_its_end_is_another_control(command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        advance(plugin.DURATION_S + modbus_late.LATE_S, reads=False)
        server.writes.clear()
        server.drive(7)
        server.freeze()
        for _ in range(0, plugin.DURATION_S + modbus_late.LATE_S, 5):
            order(driver, command)
            assert driver.limits_held is True
            advance(5)
        assert refusal(driver, HOLD) == 'forcible_foreign' and modes(server) == [(0, 0)]


@pytest.mark.parametrize('command', [None, HOLD])
def test_after_a_long_gap_the_control_goes_on(command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        # The battery does as the inverter wants meanwhile: that is no failure to follow.
        for _ in range(2):
            advance(1800)
        order(driver, command)
        assert server.mode == (7 if command else 0)
        assert command or given_back(driver, advance)


def test_the_mode_a_device_falls_into_while_the_plugin_waits_is_ended_as_well():
    with controlled(remote_control=False, solar=0, house=2000) as (driver, server, advance):
        driver.limits_held = True
        # Without control and release nothing is written, not even with the mark.
        for _ in range(3):
            advance(5)
        assert not asked(server, 4, 0x100)
        server.drive(7)
        server.left, server.expired = 60, 6
        driver.release({})
        for _ in range(10):
            advance(10)
        assert set(modes(server)) == {(0, 0)} and server.mode == 0


def test_the_modes_sent_are_kept_with_the_mark():
    with controlled(solar=0) as (driver, _, advance):
        for command in (HOLD, CHARGE, HOLD):
            run(driver, advance, command, 10)
        assert dict(driver.held_settings) == {'mode_7': 7, 'mode_4': 4}
        driver.release({})
        assert given_back(driver, advance) and not driver.held_settings


def test_the_release_works_with_the_control_switched_off_and_only_the_first_needs_the_device():
    with controlled(remote_control=False) as (driver, server, advance):
        driver.limits_held = True
        driver.release({})
        server.requests.clear()
        driver.release({})
        assert not server.requests and given_back(driver, advance)
        # The mode is not asked with every reading, and twice each time, as 0 may also be an empty answer.
        assert asked(server, 4, 0x100) <= 2 * (2 + modbus_late.LATE_S // modbus_late.REPEAT_S)
        server.requests.clear()
        driver.release({})
        # Repeated as long as the device may still show a mode from before the restart.
        assert len(server.writes) <= 1 + modbus_late.TRIES and server.mode == 0 and not server.requests


# Effect

@pytest.mark.parametrize('command,forced', [
    (HOLD, -2000), (REST, 2000), (REST, -2000), (LITTLE_DISCHARGE, 1500), (LITTLE_DISCHARGE, -2500), (CHARGE, -4000),
    (CHARGE, 9000)])
@pytest.mark.parametrize('lag', [0, 60])
def test_a_battery_that_does_not_follow_ends_the_control(command, forced, lag):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = lag
        driver.apply(command, {})
        server.forced = forced
        advance(5)
        # Limited powers follow the grid power, which is the same whatever the battery does.
        run(driver, advance, command, plugin.PATIENCE_S['excess'])
        # For the start, repeated once, and renewed twice.
        assert len(server.writes) <= 4 + (lag // modbus_late.REPEAT_S)
        server.writes.clear()
        assert refusal(driver, command) == 'battery_not_following'
        assert modes(server) == [(0, 0)] and server.mode == 0 and given_back(driver, advance)


@pytest.mark.parametrize('command,power', [
    (REST, 5000), (REST, -5000), (HOLD, -5000), (BatteryCommand('limits', 1000, 1000), 5000),
    (BatteryCommand('limits', 1000, 1000), -5000), (BatteryCommand('grid_charge', 1000), 5000)])
@pytest.mark.parametrize('step', [5, 30])
def test_a_battery_that_comes_down_slowly_follows_the_command(command, power, step):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = power
        advance(5)
        for seconds in range(step, 5000 // 8 + 2 * step, step):
            left = max(0, 5000 - 8 * seconds)
            server.forced = left if power > 0 else -left
            run(driver, advance, command, step, step)
        assert driver.order is not None and not driver.failures


def test_a_battery_that_comes_down_after_a_delay_follows_the_command():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 5000
        advance(5)
        for seconds in range(30, 690, 30):
            server.forced = max(0, 5000 - 8 * max(0, seconds - 30))
            run(driver, advance, REST, 30, 30)
        assert driver.order is not None


@pytest.mark.parametrize('command', [REST, BatteryCommand('grid_charge', 1000)])
@pytest.mark.parametrize('step', [5, 30])
def test_a_battery_that_does_not_come_down_ends_the_control_after_150_s(command, step):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 4000
        advance(5)
        driver.apply(command, {})
        advance(step)
        run(driver, advance, command, 150, step)
        assert refusal(driver, command) == 'battery_not_following'


@pytest.mark.parametrize('command', [REST, BatteryCommand('grid_charge', 1000)])
@pytest.mark.parametrize('drop,swing', [(-2, 200), (0, 200), (0, 0), (1, 100)])
def test_a_battery_that_hardly_comes_down_ends_the_control(command, drop, swing):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        with pytest.raises(ModbusError) as failure:
            for seconds in range(0, 900, 5):
                server.forced = 5000 - drop * seconds + (swing if seconds % 20 < 10 else -swing)
                run(driver, advance, command, 5)
        assert failure.value.reason == 'battery_not_following' and server.mode == 0
        assert seconds <= plugin.PATIENCE_S['excess'] + 10


@pytest.mark.parametrize('command,forced', [
    # Less than allowed, a little more, and everything PV gives.
    (LITTLE_DISCHARGE, 0), (LITTLE_DISCHARGE, -1700), (HOLD, 9000), (HOLD, -250),
    (CHARGE, 1000), (BatteryCommand('grid_charge', 9000), 9850)])
def test_a_battery_that_does_less_or_is_not_exact_goes_on(command, forced):
    with controlled({0x24: 400}, solar=0, house=2000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        run(driver, advance, command, 600)
        assert server.mode != 0


def test_a_device_that_ended_the_control_itself_is_commanded_again():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, CHARGE, 120)
        server.drive(0)
        # Discharging instead of charging is noticed before the next renewal, and the command repeated.
        run(driver, advance, CHARGE, modbus_late.REPEAT_S + 5)
        driver.apply(CHARGE, {})
        assert server.mode == 4 and server.battery == 4000


@pytest.mark.parametrize('offset', [0, 15, 30, 45])
def test_a_device_that_takes_no_command_for_a_minute_is_commanded_again_afterwards(offset):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = 60
        run(driver, advance, HOLD, 120 + offset)
        server.drive(0)
        server.obeys = False
        run(driver, advance, HOLD, 100)
        server.obeys = True
        run(driver, advance, HOLD, 30)
        assert server.mode == 7


def test_something_that_ends_the_control_again_and_again_is_another_control():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        for _ in range(plugin.ENDED_OFTEN - 1):
            run(driver, advance, HOLD, 120)
            server.drive(0)
        run(driver, advance, HOLD, 60)
        assert server.mode == 7
        run(driver, advance, HOLD, 60)
        server.drive(0)
        advance(plugin.RENEW_S)
        assert refusal(driver, HOLD) == 'forcible_foreign' and server.mode == 0


def test_a_restart_of_the_device_counts_as_a_single_end():
    with controlled(solar=0, unlock_password=str(PASSWORD)) as (driver, server, advance):
        for _ in range(plugin.ENDED_OFTEN - 1):
            run(driver, advance, HOLD, 60)
            server.restart()
            advance(5)
        run(driver, advance, HOLD, 60)
        assert server.mode == 7


def test_a_control_that_ends_only_now_and_then_goes_on():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        for _ in range(2 * plugin.ENDED_OFTEN):
            run(driver, advance, HOLD, plugin.ENDED_S // (plugin.ENDED_OFTEN - 1) + plugin.RENEW_S)
            assert server.mode == 7
            server.drive(0)


def test_a_lost_change_of_the_power_is_repeated_before_the_battery_is_blamed():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.swallowed = 1
        run(driver, advance, REST, modbus_late.REPEAT_S + 5)
        assert server.battery == 4000
        driver.apply(REST, {})
        assert server.battery == 0
        run(driver, advance, REST, 60)
        # A second one as well.
        server.swallowed = 1
        run(driver, advance, CHARGE, modbus_late.REPEAT_S + 5)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_change_of_the_power_without_an_answer_is_sent_again_at_once():
    with controlled(solar=0, house=1000) as (driver, server, _):
        driver.client.timeout = .1
        driver.apply(CHARGE, {})
        server.errors[16, 0x7C] = 'dropped'
        with pytest.raises(OSError):
            driver.apply(REST, {})
        server.errors.clear()
        driver.apply(REST, {})
        assert server.battery == 0


def test_a_battery_that_is_late_now_and_then_goes_on():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        for second in range(0, 600, 5):
            server.forced = None if second % 60 == 0 else -2000
            driver.apply(HOLD, {})
            advance(5)
        assert server.mode == 7


# Charging from the grid

def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.requests


def test_a_charge_never_asks_for_more_than_battery_and_inverter_take():
    with controlled({0x24: 100}, solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', 9000)) == [(4, 3000)]


def test_less_power_to_charge_with_counts_at_once_and_more_only_in_steps():
    with controlled(solar=0) as (driver, server, advance):
        for power, writes in ((3000, 1), (2990, 1), (2985, 0), (3080, 0), (3090, 1)):
            assert sent(server, driver, BatteryCommand('grid_charge', power)) == [(4, power)] * writes
            advance(5)


def test_a_new_command_ends_an_idle_charge_without_a_failure():
    with controlled(solar=0) as (driver, server, advance):
        server.forced = 0
        run(driver, advance, CHARGE, plugin.PATIENCE_S['idle'])
        advance(5)
        driver.apply(HOLD, {})
        assert server.mode == 7


@pytest.mark.parametrize('code', [1, 3, 4])
def test_a_refused_charge_is_declined_and_tried_again_soon_and_then_less_often(code):
    with controlled(solar=0) as (driver, server, advance):
        for pause in (10, 20, 30, 40, 50, 60, 60):
            server.errors[16, 0x7C] = code
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            server.errors.clear()
            driver.apply(HOLD, {})
            advance(pause - 5)
            assert server.mode == 7 and not driver.grid_charge_available
            advance(5)
            assert driver.grid_charge_available
        driver.apply(CHARGE, {})
        assert server.battery == 4000
        server.errors[16, 0x7C] = code
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 3000), {})
        advance(10)
        assert driver.grid_charge_available


@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_a_charge_that_was_not_answered_is_ended_when_the_next_one_is_refused(command):
    with controlled(solar=0) as (driver, server, _):
        driver.client.timeout = .05
        for answer, failure in (('lost', ModbusError), (4, GridChargeUnavailable)):
            server.errors[16, 0x7C] = answer
            with pytest.raises(failure):
                driver.apply(CHARGE, {})
            assert server.battery == 4000
        server.errors.clear()
        driver.release({}) if command is None else driver.apply(command, {})
        assert server.battery <= 0


@pytest.mark.parametrize('soc,starts', [(50, False), (94, False), (95, True)])
def test_a_battery_that_takes_nothing_at_the_moment_is_charged_as_soon_as_it_does(soc, starts):
    with controlled({0x1C: soc, 0x24: 0}, solar=0) as (driver, server, advance):
        # A nearly full battery is no failure.
        if starts:
            return driver.apply(CHARGE, {})
        for _ in range(100):
            advance(5)
            assert not driver.grid_charge_available
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            driver.apply(HOLD, {})
        assert {watts for _, watts, *_ in modes(server)} == {0}
        server.inputs[0x24] = 300
        advance(5)
        driver.apply(CHARGE, {})
        assert server.battery == 4000
        # Too cold during the charge.
        server.inputs[0x24] = 0
        advance(5)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert driver.retry_at is None


def test_a_battery_that_names_no_limits_is_charged():
    with controlled({0x24: 0, 0x25: 0}, solar=0) as (driver, server, _):
        driver.read({}, NOW)
        assert driver.grid_charge_available and sent(server, driver, CHARGE) == [(4, 4000)]


def test_a_battery_that_takes_nothing_is_noticed_without_a_measurement_before():
    with controlled({0x24: 0}, solar=0) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


@pytest.mark.parametrize('locked', [True, False])
def test_a_charge_the_device_never_takes_is_declined_before_it_is_sent_once_more(locked):
    with controlled(solar=0, house=0, unlock_password=str(PASSWORD)) as (driver, server, advance):
        server.obeys = False
        run(driver, advance, CHARGE, modbus_late.LATE_S)
        if locked:
            server.inputs[0x54] = 0
        advance(5)
        # From now on it would take the charge, which control holds for refused.
        server.obeys = True
        server.writes.clear()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and server.battery == 0 and driver.limits_held is True
        advance(modbus_late.REFUSED_MOST_S)
        assert not driver.grid_charge_available
        # The password may be sent again by then.
        advance(plugin.RETRY_S)
        driver.apply(HOLD, {})
        assert server.mode == 7


@pytest.mark.parametrize('before', [None, HOLD])
def test_a_refused_mode_is_none_of_the_own_ones(before):
    with controlled(solar=0) as (driver, server, advance):
        if before:
            driver.apply(before, {})
        server.errors[16, 0x7C] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        server.errors.clear()
        # The command before is still in effect and not sent again.
        assert sent(server, driver, HOLD) == ([] if before else [(7, 0)])
        advance(5)
        server.drive(4)
        assert refusal(driver, REST) == 'forcible_foreign' and server.mode == 4


@pytest.mark.parametrize('power,follows,ends', [(60, 60, False), (60, 0, True), (250, 60, True)])
def test_a_small_charge_is_only_without_effect_if_the_battery_stands_still(power, follows, ends):
    with controlled(solar=0) as (driver, server, advance):
        command = BatteryCommand('grid_charge', power)
        server.forced = follows
        run(driver, advance, command, plugin.PATIENCE_S['idle'] + 5)
        if ends:
            with pytest.raises(GridChargeUnavailable):
                driver.apply(command, {})
        else:
            driver.apply(command, {})
        assert (server.mode == 0) == ends


def test_a_charge_without_effect_is_declined_for_a_while():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 0
        advance(5)
        run(driver, advance, CHARGE, plugin.PATIENCE_S['idle'])
        for _ in range(2):
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert server.mode == 0
        assert not server.writes and not driver.grid_charge_available
        # Control holds the charge meanwhile.
        driver.apply(HOLD, {})
        server.forced = None
        advance(plugin.RETRY_S)
        assert driver.grid_charge_available
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_battery_that_never_takes_the_charge_is_tried_less_and_less_often_but_not_given_up():
    with controlled(solar=0) as (driver, server, advance):
        server.forced, failed = 0, []

        def tried(seconds):
            for _ in range(0, seconds, 30):
                advance(30)
                try:
                    driver.apply(CHARGE, {})
                except GridChargeUnavailable:
                    if server.writes:
                        failed.append(server.now)
                    driver.apply(HOLD, {})
                    server.writes.clear()
        tried(3 * plugin.SELDOM_S)
        gaps = [later - earlier for earlier, later in zip(failed, failed[1:])]
        assert len(failed) == plugin.ATTEMPTS + 2
        assert max(gaps[:plugin.ATTEMPTS - 1]) < 2 * plugin.RETRY_S and min(gaps[2:]) >= plugin.SELDOM_S
        # E.g. woken up by the sun. From then on it counts anew.
        server.forced = None
        tried(plugin.SELDOM_S)
        assert server.battery == 4000
        server.forced = 0
        failed.clear()
        tried(plugin.RETRY_S + 2 * plugin.PATIENCE_S['idle'] + 60)
        assert len(failed) == 2


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled({0x1C: 95}, solar=0) as (driver, server, advance):
        server.forced = 0
        run(driver, advance, CHARGE, 600)
        assert server.mode == 4


# A sleeping device

def test_a_sleeping_device_is_left_alone_until_it_wakes_up():
    with controlled({0x09: IDLE}, solar=0) as (driver, server, advance):
        for command in (HOLD, REST, FREE):
            assert sent(server, driver, command) == []
        server.inputs[0x09] = 2
        advance(5)
        assert sent(server, driver, HOLD) == [(7, 0)]
        # Asleep again: the control stays as it is and goes on in the morning.
        server.inputs[0x09] = IDLE
        advance(plugin.DURATION_S)
        assert sent(server, driver, HOLD) == [] and server.inputs[0x09] == IDLE
        server.inputs[0x09], server.house = 2, 3000
        advance(5)
        assert sent(server, driver, HOLD) == [(7, 0)] and server.battery == 0


def test_a_sleeping_device_is_not_left_with_a_charge():
    with controlled({0x09: IDLE}, solar=0) as (driver, server, advance):
        # It may wake up for the charge. The next command ends that, although no mode is shown.
        assert sent(server, driver, CHARGE) == [(4, 4000)]
        advance(5)
        assert sent(server, driver, HOLD) == [(0, 0)]
        assert sent(server, driver, HOLD) == [] and given_back(driver, advance)


def test_a_device_that_falls_asleep_during_a_charge_ends_it_when_it_wakes_up():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.inputs[0x09] = IDLE
        advance(5)
        # It does not take the end, but it may still have the command when it wakes up.
        assert sent(server, driver, HOLD) == [(0, 0)] and server.mode == 4
        advance(30)
        assert driver.limits_held is True
        server.inputs[0x09] = 2
        advance(modbus_late.REPEAT_S)
        assert server.mode == 0 and given_back(driver, advance)


def test_a_sleeping_device_that_another_control_charges_is_left_alone():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.inputs[0x09] = IDLE
        server.drive(3)
        advance(5)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_the_run_mode_of_the_remote_control_is_no_other_control():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(FREE, {})
        server.inputs[0x09] = REMOTE
        assert sent(server, driver, HOLD) == [(7, 0)]


# A radio module that shows changes late, answers with zeros or loses an answer

@pytest.mark.parametrize('lag', [8, 60, 300])
@pytest.mark.parametrize('command', [HOLD, REST, CHARGE, LITTLE_DISCHARGE, LITTLE_CHARGE])
def test_a_mode_shown_late_neither_ends_the_control_nor_counts_as_another_control(lag, command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = lag
        for _ in range(3):
            for next_command in (HOLD, command, CHARGE):
                run(driver, advance, next_command, 40)
            driver.release({})
            assert server.mode == 0
        run(driver, advance, command, 300)
        assert server.mode
        driver.release({})
        assert server.mode == 0 and given_back(driver, advance) and server.mode == 0


def test_a_command_is_renewed_while_the_device_may_still_show_an_earlier_one():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.swallowed = 1
        driver.apply(CHARGE, {})
        for _ in range(100):
            driver.apply(HOLD, {})
            assert server.left > 100 and server.mode == 7
            advance(5)


@pytest.mark.parametrize('readable', [True, False])
def test_the_device_is_released_although_it_does_not_show_the_mode_yet(readable):
    with controlled(solar=0, house=2000) as (first, server, advance):
        advance(5)
        server.lag = 60
        first.apply(HOLD, {})
        server.tick(30)
        driver = restarted(first)
        driver.release({})
        assert modes(server)[-1] == (0, 0) and server.mode == 0
        # Whoever starts next still knows that a mode shown late is an own one.
        last = restarted(driver)
        if not readable:
            last.limits_held, last.held_settings = None, {}
        for _ in range(0, 120, 5):
            last.apply(REST, {})
            assert server.mode == 4
            advance(5, reads=False)
            last.read({}, NOW)
        last.client.close()


def test_a_lost_end_is_noticed_and_repeated_even_if_it_seems_confirmed():
    with controlled(solar=0, house=2000) as (driver, server, _):
        def advance(seconds):
            server.tick(seconds)
            clock[0] += seconds
            driver.read({}, NOW)
        clock = [2000.]
        with patch.object(plugin, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(modbus_late, 'monotonic', side_effect=lambda: clock[0]):
            advance(5)
            server.lag = 60
            driver.apply(HOLD, {})
            advance(5)
            server.swallowed = 1
            # The device still shows that it is off, as before the command.
            driver.release({})
            assert server.mode == 7
            advance(5)
            assert server.mode == 7 and driver.limits_held is True
            for _ in range(20):
                advance(5)
            assert server.mode == 0 and driver.limits_held is False


def test_a_mode_that_is_never_shown_ends_the_control_and_the_device_is_free():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        advance(5)
        server.freeze()
        run(driver, advance, HOLD, modbus_late.LATE_S)
        advance(5)
        assert refusal(driver, HOLD) == 'readback_mismatch'
        driver.release({})
        assert server.mode == 0 and given_back(driver, advance)


BLOCKS = [(3, 0x15), (3, 0xBA), (4, 0), (4, 0xB8), (3, 0x115), (3, 0x7B), (3, 0x130), (4, 0x100)]


@pytest.mark.parametrize('block', BLOCKS[:3] + [(3, 0x7B)])
def test_a_known_device_that_answers_with_zeros_only_pauses_the_control(block):
    with controlled({}, solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        # Asked again, e.g. after the connection was lost.
        driver.connection.identified = None
        server.zeros[block] = 99
        advance(plugin.RENEW_S, reads=False)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert pauses_control(failure.value)


@pytest.mark.parametrize('block', BLOCKS)
def test_a_single_answer_of_zeros_changes_nothing(block):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.zeros[block] = 1
        assert watts(driver.read({}, NOW))['grid'] == 0
        run(driver, advance, HOLD, 120)
        # Also while everything is asked again on a new connection.
        server.zeros = dict.fromkeys(BLOCKS, 1)
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S, reads=False)
        run(driver, advance, HOLD, 120)
        # The kind of the meter is not needed again.
        assert [block for block, left in server.zeros.items() if left] == [(3, 0x115)]
        for _ in range(2 * plugin.ENDED_OFTEN):
            server.zeros[4, 0x100] = 1
            run(driver, advance, HOLD, plugin.RENEW_S)
        assert server.mode == 7 and server.battery == 0 and not driver._source_problems


@pytest.mark.parametrize('block', BLOCKS[:3] + [(3, 0x7B)])
def test_zeros_for_longer_are_a_brief_failure_and_never_kept(block):
    with controlled(solar=0, house=2000) as (driver, server, _):
        server.zeros[block] = 2
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not server.writes
        driver.apply(HOLD, {})
        assert server.mode == 7


@pytest.mark.parametrize('target,answer', [((16, 0x7C), 'lost')] + [
    (target, answer) for target in ((16, 0x7C), (4, 0), (4, 0x100), (3, 0x7B))
    for answer in (1, 3, 4, 5, 6, 'dropped')])
def test_a_single_refusal_or_lost_answer_is_tried_again(target, answer):
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.client.timeout = .1
        server.errors[target] = answer
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        server.errors.clear()
        driver.apply(HOLD, {})
        assert server.mode == 7


@pytest.mark.parametrize('failure', [socket.gaierror(8, 'name not known'), OSError(errno.EADDRNOTAVAIL, 'no address')])
def test_a_failure_to_connect_of_any_kind_is_a_lost_connection(failure):
    with controlled(solar=0, house=2000) as (driver, server, _):
        with patch.object(modbus_tcp.socket, 'create_connection', side_effect=failure), \
                pytest.raises(OSError) as raised:
            driver.apply(HOLD, {})
        assert brief_device_failure(raised.value) and pauses_control(raised.value)
        driver.apply(HOLD, {})
        assert server.mode == 7


@pytest.mark.parametrize('answer', [5, 6, 10, 11, 'dropped'])
def test_a_charge_that_fails_only_for_a_moment_is_sent_again(answer):
    with controlled(solar=0) as (driver, server, _):
        driver.client.timeout = .1
        server.errors[16, 0x7C] = answer
        with pytest.raises(OSError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value) and not isinstance(failure.value, GridChargeUnavailable)
        server.errors.clear()
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_after_an_end_without_an_answer_the_next_command_starts_anew():
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.client.timeout = .1
        driver.apply(HOLD, {})
        server.errors[16, 0x7C] = 'lost'
        with pytest.raises(OSError):
            driver.release({})
        server.errors.clear()
        assert server.mode == 0
        driver.apply(HOLD, {})
        assert server.mode == 7


def test_the_measurements_go_on_while_the_end_cannot_be_checked():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = 60
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[4, 0x100] = 4
        assert advance(5).discharge == 2000 and not driver.read_diagnostics['failure']
        server.errors.clear()
        assert given_back(driver, advance)


def test_an_end_that_can_never_be_checked_is_reported():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[4, 0x100] = 4
        for _ in range(0, plugin.DURATION_S + modbus_late.LATE_S - 5, 5):
            assert advance(5).discharge == 2000 and not driver.telemetry_status
        advance(5)
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and driver.limits_held is True
        server.errors.clear()
        for _ in range(2):
            advance(modbus_late.REPEAT_S)
        assert not driver.telemetry_status and driver.limits_held is False


def test_an_end_that_is_never_shown_is_repeated_three_times_and_then_only_reported():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.freeze()
        server.writes.clear()
        for repeats in range(4):
            driver.release({})
            assert modes(server) == [(0, 0)] * (1 + repeats)
            for _ in range(3):
                advance(5)
        # The time counts from the last command, which was sent 30 s before the release.
        for _ in range(90, plugin.DURATION_S + modbus_late.LATE_S - 5, 5):
            advance(5)
            assert not driver.telemetry_status
        for _ in range(4):
            advance(5)
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and driver.limits_held is True
        server.requests.clear()
        for _ in range(60):
            advance(5)
        assert len(server.writes) == 4 and asked(server, 4, 0x100) <= 300 // modbus_late.REPEAT_S
        server.frozen = {}
        for _ in range(2):
            advance(modbus_late.REPEAT_S)
        assert not driver.telemetry_status and driver.limits_held is False


def test_another_control_ends_the_notice_of_an_end_that_was_not_shown():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.freeze()
        driver.release({})
        for _ in range(110):
            advance(5)
        assert driver.telemetry_status
        server.frozen = {}
        server.drive(4)
        advance(modbus_late.REPEAT_S)
        assert not driver.telemetry_status and driver.limits_held is False and server.mode == 4


def test_a_new_command_ends_the_notice_of_an_end_that_was_not_shown():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.freeze()
        driver.release({})
        for _ in range(110):
            advance(5)
        assert driver.telemetry_status
        server.frozen = {}
        driver.apply(HOLD, {})
        assert server.mode == 7 and not driver.telemetry_status


def test_another_command_gets_its_own_time_after_one_the_device_did_not_take():
    with controlled(solar=0, house=0) as (driver, server, advance):
        server.swallowed = 100
        run(driver, advance, HOLD, modbus_late.LATE_S)
        server.swallowed = 0
        advance(5)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_restart_between_two_readings_does_not_look_like_a_refused_password():
    with controlled(LOCKED, solar=0, house=2000, unlock_password=str(PASSWORD)) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(60, reads=False)
        server.restart()
        for _ in range(3):
            driver.read({}, NOW)
            driver.apply(HOLD, {})
            assert server.mode == 7
            advance(60, reads=False)


def test_a_restart_shown_late_is_no_failure_of_the_battery():
    with controlled(solar=0, house=2000, unlock_password=str(PASSWORD)) as (driver, server, advance):
        server.lag = 60
        run(driver, advance, CHARGE, 120)
        server.restart()
        run(driver, advance, CHARGE, 120)
        assert server.mode == 4 and server.battery == 4000


@pytest.mark.parametrize('lag', [0, 60, 300])
@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_another_control_is_noticed_during_the_own_one_and_not_ended(lag, command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = lag
        run(driver, advance, command, 200)
        server.drive(3)
        server.writes.clear()
        for _ in range(0, lag + plugin.RENEW_S, 5):
            advance(5)
        server.drive(3)
        assert refusal(driver, command) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.mode == 3 and driver.limits_held is False


def test_a_release_does_not_end_another_control_that_has_just_taken_over():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 120)
        server.drive(3)
        with pytest.raises(ModbusError):
            driver.release({})
        driver.release({})
        assert server.mode == 3 and modes(server)[-1] != (0, 0)


@pytest.mark.parametrize('answer', [4, 'dropped'])
def test_the_end_is_sent_even_if_the_mode_cannot_be_read(answer):
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.client.timeout = .1
        driver.apply(HOLD, {})
        server.errors[4, 0x100] = answer
        with pytest.raises(OSError):
            driver.release({})
        assert server.mode == 0


def test_after_a_restart_of_home_assistant_the_effect_is_checked_as_well():
    with controlled(solar=0, house=2000) as (first, server, advance):
        first.apply(CHARGE, {})
        first.release({})
        driver = restarted(first)
        server.forced = -2000
        for _ in range(0, plugin.PATIENCE_S['excess'] + 5, 5):
            driver.apply(CHARGE, {})
            advance(5, reads=False)
            driver.read({}, NOW)
        assert refusal(driver, CHARGE) == 'battery_not_following' and server.mode == 0
        driver.client.close()


def test_a_changing_battery_voltage_does_not_switch_the_control_on_and_off():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        limit = BatteryCommand('limits', 9000, 7800)
        for cycle in range(720):
            # What the battery allows swings around the limit: 8.4 to 9.3 kW.
            server.inputs[0x14] = 2800 + cycle % 30 * 10
            driver.apply(limit, {})
            advance(5)
        # Once for the start, then for every renewal.
        assert len(server.writes) <= 1 + 3600 // plugin.RENEW_S


def test_another_control_is_noticed_at_once_while_the_own_command_is_not_surely_shown():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 20
        for command, seconds in ((HOLD, 30), (REST, 5), (HOLD, 5)):
            run(driver, advance, command, seconds)
        server.lag = 0
        server.drive(3)
        assert refusal(driver, HOLD) == 'forcible_foreign' and server.mode == 3


def test_the_measurements_go_on_while_a_remote_control_from_before_a_restart_cannot_be_checked():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        new = restarted(driver)
        new.held_settings = {}
        assert order(new, HOLD)
        server.errors[4, 0x100] = 4
        assert new.read({}, NOW).discharge == 0 and new.limits_held is True
        assert [row['details']['reason'] for row in new.telemetry_status] == ['former_command']
        new.client.close()


def test_a_power_a_little_below_that_of_the_battery_is_none_right_after_a_block():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 60)
        driver.apply(BatteryCommand('limits', 8000, 8000), {})
        assert server.mode == 0 and server.battery == -2000


def test_a_limit_of_one_direction_says_nothing_about_the_other():
    with controlled({0x25: 310}, solar=0, house=2000) as (driver, server, _):
        # 7800 W is none of 9000 W for charging, but one of 9300 W for discharging.
        driver.apply(BatteryCommand('limits', 7800, 7800), {})
        assert server.mode == 4
        driver.apply(BatteryCommand('limits', 7800, 9300), {})
        assert server.mode == 0


def test_a_block_of_discharging_does_not_depend_on_its_power():
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.apply(BatteryCommand('block_discharge', 9000, 9000), {})
        assert server.mode == 7
