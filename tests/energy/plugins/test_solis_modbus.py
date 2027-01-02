"""Solis hybrid inverters: measurements and remote dispatch over a local Modbus TCP emulator."""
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
from custom_components.eos_energiezentrale.energy.plugins import solis_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device, modbus_late, modbus_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.solis_modbus import S5, S6, S6_LARGE, solis, signed

FREE, HOLD = BatteryCommand('limits', 9000, 9000), BatteryCommand('block_discharge', 9000, 0)
REST, CHARGE = BatteryCommand('limits'), BatteryCommand('grid_charge', 4000)
LITTLE_CHARGE, LITTLE_DISCHARGE = BatteryCommand('limits', 1000, 9000), BatteryCommand('limits', 9000, 1500)
V1 = {34503: 1}
GENERAL, REALTIME = (16, 44100), (16, 44105)


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, function, address):
    return sum(1 for request in server.requests if request[:2] == (function, address))


def orders(server):
    """The orders written as (mode, battery power with charging positive, switches)."""
    return [(words[0], signed(words[1] << 16 | words[2], 32) * 10, words[3])
            for function, address, words in server.writes if (function, address) == REALTIME]


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with solis(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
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
    return orders(server)


def refusal(driver, command):
    with pytest.raises(ModbusError) as failure:
        driver.apply(command, {})
    return failure.value.reason


def run(driver, advance, command, seconds, step=5):
    for _ in range(0, seconds, step):
        driver.apply(command, {})
        advance(step)


def given_back(driver, advance):
    """The mark is gone once what the inverter shows can no longer be from before the last command."""
    for _ in range(0, modbus_late.LATE_S + modbus_late.REPEAT_S + 5, 5):
        advance(5)
    return driver.limits_held is False


def restarted(driver):
    """The plugin after a restart of Home Assistant that has not released the inverter."""
    driver.client.close()
    new = BATTERY_DRIVERS['solis_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True})
    new.limits_held, new.held_settings = driver.limits_held, driver.held_settings
    return new


# Reading

@pytest.mark.parametrize('kind', [S5, S6, S6_LARGE, 0x2181, 0x2183])
@pytest.mark.parametrize('solar,house,backup,charge,discharge,grid', [
    (3000, 500, 0, 2500, 0, 0), (0, 1500, 200, 0, 1700, 0), (70000, 500, 0, 9000, 0, -60500),
    (0, 9500, 200, 0, 9000, 700), (0, 500, -300, 0, 200, 0)])
def test_every_type_reports_battery_pv_grid_ac_and_house(kind, solar, house, backup, charge, discharge, grid):
    with solis({35000: kind}, solar=solar, house=house) as (driver, server):
        server.backup = backup
        server.balance()
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, charge, discharge)
        total = house + backup
        assert watts(value) == {'solar': solar, 'inverter_ac': total - grid, 'grid': grid, 'house_total': total}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


def test_only_a_large_inverter_has_a_second_word_for_the_house():
    for kind, read in ((S6, 70000 & 0xFFFF), (S6_LARGE, 70000)):
        with solis({35000: kind}, solar=0, house=70000) as (driver, server):
            assert watts(driver.read({}, NOW))['house_total'] == read
            assert asked(server, 4, 34343) == (kind == S6_LARGE)


def test_the_house_never_uses_less_than_nothing():
    with solis(solar=0, house=100) as (driver, server):
        server.backup = -300
        server.balance()
        assert watts(driver.read({}, NOW))['house_total'] == 0


def test_an_inverter_without_the_register_of_a_parallel_system_can_be_controlled():
    with controlled(solar=0, house=2000) as (driver, server, _):
        server.errors[3, 43391] = 2
        driver.apply(HOLD, {})
        assert server.battery == 0


def test_one_cycle_takes_three_requests_and_none_asks_for_many_registers():
    with controlled() as (driver, server, advance):
        driver.read({}, NOW)
        server.requests.clear()
        advance(5)
        assert server.requests == [(4, 33057, 39), (4, 33133, 18), (4, 33251, 14)]


def test_the_direction_of_the_battery_has_a_register_of_its_own():
    with solis(solar=0, house=1700) as (driver, server):
        # The sign of the power itself does not count.
        server.set(33149, -1700)
        assert driver.read({}, NOW).discharge == 1700
        server.inputs[33135] = 0
        assert driver.read({}, NOW).charge == 1700
        server.inputs[33135] = 2
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, None, None)
        assert set(driver._source_problems) == {'battery_charge', 'battery_discharge'}


def test_nothing_is_commanded_while_the_direction_of_the_battery_is_unclear():
    with controlled() as (driver, server, _):
        server.inputs[33135] = 2
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert pauses_control(failure.value) and not server.writes


@pytest.mark.parametrize('word,soc,charge', [(0, None, None), (101, None, 2500), (0xFFFF, None, 2500), (1, 1, 2500)])
def test_no_battery_and_an_invalid_state_of_charge_are_no_reading(word, soc, charge):
    with solis({33139: word}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge) == (soc, charge) and watts(value)['solar'] == 3000
        assert ('battery_soc' in driver._source_problems) == (soc is None)
        assert ('battery_charge' in driver._source_problems) == (charge is None)


@pytest.mark.parametrize('second,reported', [
    ({34278: 60, 34289: 3000}, False), ({34278: 60}, True), ({34289: 3000}, True), ({34278: 255, 34289: 3000}, True)])
def test_the_values_of_one_of_two_batteries_are_not_taken_for_the_whole(second, reported):
    with controlled(second) as (driver, server, _):
        value = driver.read({}, NOW)
        assert (value.soc is not None) == reported and (value.charge is not None) == reported
        assert watts(value)['grid'] == 0
        if not reported:
            assert refusal(driver, HOLD) == 'telemetry_missing' and not server.writes


@pytest.mark.parametrize('exported', [0x7FFFFFFF, 0x80000000, 1000001, 0xFFFFFFFF & -1000001])
def test_a_grid_power_no_house_can_have_drives_no_command(exported):
    with controlled(solar=0, house=1000) as (driver, server, _):
        server.set(33263, exported)
        value = driver.read({}, NOW)
        assert watts(value)['grid'] is None and watts(value)['house_total'] is None
        assert value.measurements['grid'].sample is None and value.soc == 50
        assert set(driver._source_problems) == {'grid', 'house_total'}
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(LITTLE_CHARGE, {})
        assert pauses_control(failure.value) and not server.writes


@pytest.mark.parametrize('direction', [0, 1])
def test_a_battery_power_no_battery_can_have_drives_no_command(direction):
    with controlled(solar=0, house=1000) as (driver, server, _):
        server.set(33149, 1000001)
        server.inputs[33135] = direction
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, None, None)
        assert set(driver._source_problems) == {'battery_charge', 'battery_discharge'}
        assert refusal(driver, LITTLE_CHARGE) == 'invalid_response' and not server.writes


def test_without_a_meter_grid_and_house_are_missing():
    with solis({33251: 0}, solar=0, house=9500) as (driver, server):
        # Power alone proves a meter, too: not every one reports its voltage.
        assert watts(driver.read({}, NOW))['grid'] == 500
        server.set(33263, 0)
        value = driver.read({}, NOW)
        assert (watts(value)['grid'], watts(value)['house_total']) == (None, None)
        assert value.measurements['grid'].sample is None and value.soc == 50
        assert set(driver._source_problems) == {'grid', 'house_total'}
        # A meter that answers again.
        server.inputs[33251] = 2300
        assert watts(driver.read({}, NOW))['grid'] == 0 and not driver._source_problems


@pytest.mark.parametrize('states,supply', [
    ([3], 'grid'), ([0], None), ([2], None), ([0xF010], None), ([4], 'backup'), ([4, 0], 'backup'), ([4, 0, 3], 'grid'),
    ([3, 0], 'grid'), ([0x1015], 'unknown'), ([3, 0x1015], 'unknown'), ([4, 0x1015], 'unknown')])
def test_the_supply_told_last_counts_even_if_the_inverter_is_identified_again(states, supply):
    with solis() as (driver, server):
        for state in states:
            server.inputs[33095] = state
            value = driver.read({}, NOW)
            driver.connection.identified = None
        assert value.power_supply == (supply and PowerSupplyReading(supply, NOW))


@pytest.mark.parametrize('told', [3, 4])
@pytest.mark.parametrize('silent', [0, 2, 0x1010, 0xF010])
def test_a_supply_that_nothing_confirms_any_more_becomes_unknown(told, silent):
    with solis() as (driver, server):
        server.inputs[33095] = told
        assert driver.read({}, NOW).power_supply.sample == NOW
        server.inputs[33095] = silent
        for seconds, mode in ((60, 'grid' if told == 3 else 'backup'), (180, 'unknown')):
            assert driver.read({}, NOW + timedelta(seconds=seconds)).power_supply.mode == mode
        # A gap of any length does not matter once the inverter tells it again.
        server.inputs[33095] = 3
        assert driver.read({}, NOW + timedelta(hours=9)).power_supply.mode == 'grid'


def test_a_supply_told_between_two_readings_counts_as_well():
    with controlled() as (driver, server, advance):
        assert driver.read({}, NOW).power_supply.mode == 'grid'
        server.inputs[33095] = 4
        advance(plugin.SAMPLE_MAX_AGE_S + 1, reads=False)
        driver.power_limits({})
        server.inputs[33095] = 0
        assert driver.read({}, NOW).power_supply.mode == 'backup'


@contextmanager
def regulated():
    """The control with this driver, not armed: a cycle with the given state, and whether control is paused."""
    with temporary_project_directory() as directory, controlled() as (_, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # As in Home Assistant: the group checks the status before the control gets it.
        config.battery = DeviceSite(None, [
            {'id': 'storage', 'name': 'Solis', 'kind': 'battery', 'plugin': 'solis_modbus', 'grid_source': True,
             'parameters': {'host': '127.0.0.1', 'port': server.server_address[1]}}])
        ((_, driver),) = config.battery.batteries
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        clock = count(1)

        def paused(state):
            server.inputs[33095] = state
            app.tick(NOW, next(clock))
            return app.backup_paused
        yield paused, driver, server


def test_only_backup_and_a_missing_grid_pause_the_control():
    with regulated() as (paused, _, _):
        states = (3, 0, 0xF010, 3, 4, 0, 3, 0x1015, 0, 3)
        assert [paused(state) for state in states] == [False] * 4 + [True, True, False, True, True, False]


@pytest.mark.parametrize('block', [33133, 33251])
def test_backup_pauses_the_control_although_the_other_measurements_fail(block):
    with regulated() as (paused, driver, server):
        assert not paused(3)
        server.errors[4, block] = 4
        # On the grid a reading that fails is bridged as before.
        assert not paused(3)
        assert paused(4)
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', block)]
        server.errors.clear()
        assert not paused(3)


def test_the_grid_meter_can_be_left_to_another_device():
    with solis(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)
        assert not asked(server, 4, 33251)


@pytest.mark.parametrize('kind', [0, 0x3010, 0x3020, 0x3120, 0x1010, 0xFFFF])
def test_another_inverter_is_refused_before_its_registers_are_read(kind):
    with solis({35000: kind}) as (driver, server):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and not asked(server, 4, 33057)


def test_the_pauses_the_maker_asks_for_are_kept():
    pauses = []
    with patch.object(modbus_tcp, 'sleep', side_effect=lambda seconds: pauses.append(round(seconds, 1))):
        with solis(pauses=(3, 7), remote_control=True) as (driver, server):
            driver.apply(HOLD, {})
    functions = [request[0] for request in server.requests]
    assert functions.count(16) == 2
    assert pauses == [7 if function == 16 else 3 for function in functions[1:]]
    assert plugin.PAUSE_S > .3 and plugin.COMMAND_PAUSE_S > .7


# Setup

@pytest.mark.parametrize('inputs,expected', [
    ({}, 9000),
    # A cold battery takes less, but not equally less in both directions. A full one reports 0 A for charging.
    ({33143: 20, 33144: 250}, 7500), ({33143: 50, 33144: 60}, None),
    ({33143: 0}, 9000), ({33143: 0, 33144: 0}, 10000), ({33143: 500}, 10000)])
def test_the_setup_takes_the_power_from_the_device_but_no_size(inputs, expected):
    with solis(inputs, solar=0, house=0) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(None, expected, expected, hybrid=True, grid_meter=True)
        assert not server.writes and not driver.client.connected
    with solis({**inputs, 33251: 0}, solar=0, house=0) as (driver, _):
        assert driver.nameplate().grid_meter is None


@pytest.mark.parametrize('kind,proposed', [
    (0x0105, True), (0x0308, True), (0x0205, None),
    # Its place is not told.
    (0x0001, True), (0, True)])
def test_only_a_meter_at_the_grid_connection_is_proposed_for_the_grid(kind, proposed):
    with solis(holdings={43140: kind}) as (driver, _):
        assert driver.nameplate().grid_meter is proposed


def test_a_meter_is_proposed_although_the_inverter_does_not_know_the_register_of_its_place():
    with solis() as (driver, server):
        server.errors[3, 43140] = 2
        assert driver.nameplate().grid_meter is True


# Control

def test_without_consent_nothing_is_written():
    with solis() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('version', [1, 2, 3])
@pytest.mark.parametrize('command,solar,house,mode,power', [
    # Blocked in both directions the battery rests.
    (REST, 5000, 2000, 1, 0), (REST, 0, 2000, 1, 0),
    # Limited powers follow the house: up to the limit, and not beyond the demand or the surplus.
    (LITTLE_DISCHARGE, 0, 2000, 2, -1500), (LITTLE_DISCHARGE, 0, 800, 2, -800),
    (LITTLE_DISCHARGE, 5000, 2000, 2, 3000), (LITTLE_CHARGE, 0, 2000, 2, -2000),
    (LITTLE_CHARGE, 5000, 2000, 2, 1000), (LITTLE_CHARGE, 2600, 2000, 2, 600),
    (BatteryCommand('limits', 0, 9000), 5000, 2000, 2, 0), (BatteryCommand('limits', 0, 9000), 0, 2000, 2, -2000),
    (BatteryCommand('block_discharge', 1000, 9000), 5000, 2000, 2, 1000),
    (BatteryCommand('block_discharge', 1000, 9000), 0, 2000, 2, 0),
    (CHARGE, 0, 2000, 2, 4000), (CHARGE, 5000, 2000, 2, 4000)])
def test_every_command_has_its_mode_and_effect_on_every_version(version, command, solar, house, mode, power):
    with controlled({34503: version}, solar=solar, house=house) as (driver, server, advance):
        driver.read({}, NOW)
        switches = (0x0011 if command is CHARGE else 0x0021) | (0x0400 if version > 1 else 0)
        assert sent(server, driver, command) == [(mode, power if mode == 2 else 0, switches)]
        assert server.battery == power and watts(advance(5))['solar'] == solar
        driver.release({})
        assert server.dispatch == (0, 0) and server.battery == max(-9000, min(9000, solar - house))


@pytest.mark.parametrize('version,order', [(1, (2, 0, 0x0021)), (2, (5, 0, 0x0821)), (3, (5, 0, 0x0821))])
def test_blocked_discharging_is_a_mode_from_version_2_on(version, order):
    with controlled({34503: version}, solar=0, house=2000) as (driver, server, advance):
        assert sent(server, driver, HOLD) == [order] and server.battery == 0
        server.solar = 5000
        advance(5)
        # A mode of the inverter charges from PV at once; a battery power follows with the next command.
        assert server.battery == (0 if version == 1 else 3000)
        assert sent(server, driver, HOLD) == ([(2, 3000, 0x0021)] if version == 1 else [])
        assert server.battery == 3000


def test_the_blocks_are_written_as_the_maker_asks():
    with controlled({34503: 3}, {44111: 25, 44112: 8000, 44115: 7}, solar=0, house=2000) as (driver, server, _):
        driver.apply(LITTLE_DISCHARGE, {})
        # Registers this plugin does not use go back as they were.
        assert server.writes == [(16, 44100, [1, plugin.FAILSAFE_MIN, 0, 0xFFFF, 0xFFFF]),
                                 (16, 44105, [2, 0xFFFF, 0xFF6A, 0x0421, 0, 100, 25, 8000, 0, 0, 7])]
        server.writes.clear()
        driver.release({})
        # No power is left for the next one that switches the remote dispatch on.
        assert server.writes == [(16, 44105, [1, 0, 0, 0x0401, 0, 100, 25, 8000, 0, 0, 7]), (16, 44100, [0])]


def test_only_the_orders_that_may_still_be_shown_are_kept():
    with controlled(solar=0, house=500) as (driver, server, advance):
        for house in range(500, 3500, 20):
            server.house = house if house // 20 % 2 else 4000 - house
            run(driver, advance, BatteryCommand('limits', 500, 9000), 5)
        assert len(driver.orders) <= plugin.OVER_S / 5 + 1


def test_before_version_3_the_registers_not_used_may_be_zero():
    with controlled({34503: 2}, {44111: 0, 44112: 0}, solar=0, house=2000) as (driver, server, _):
        driver.apply(HOLD, {})
        assert server.battery == 0


def test_the_writes_are_reported_with_charging_positive():
    with controlled(solar=0, house=2000) as (driver, _, advance):
        reported = []
        driver.write_listener = lambda setting, value: reported.append((setting, value))
        for command in (CHARGE, LITTLE_DISCHARGE, HOLD, FREE):
            driver.apply(command, {})
            advance(5)
        assert reported == [('remote_timeout', plugin.FAILSAFE_MIN), ('remote_power', 4000), ('remote_power', -1500),
                            ('remote_mode', 5), ('remote_mode', 1), ('remote_mode', 0)]


def test_limits_the_battery_has_anyway_leave_the_device_alone():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        # What the battery can take has risen a little since the setup.
        server.inputs[33143] = 340
        driver.connection.sample = None
        assert sent(server, driver, FREE) == []
        server.inputs.update({33143: 400, 33067: 1200})
        driver.connection.sample = None
        assert sent(server, driver, BatteryCommand('limits', 8000, 9000)) == [(2, 2500, 0x0421)]


def test_a_full_battery_needs_no_limit_for_charging():
    with controlled({33139: 100}) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('limits', 0, 9000)) == []
        assert sent(server, driver, REST) == [(5, 0, 0x0821)]


def test_a_limited_power_follows_the_house_in_steps_and_is_renewed():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        command = BatteryCommand('limits', 9000, 3000)
        assert sent(server, driver, command) == [(2, -1000, 0x0421)]
        for house, written in ((1090, []), (1100, [-1100]), (5000, [-3000]), (400, [-400])):
            server.house = house
            advance(5)
            assert [order[1] for order in sent(server, driver, command)] == written
        advance(plugin.RENEW_S - 5)
        assert sent(server, driver, command) == []
        advance(5)
        assert sent(server, driver, command) == [(2, -400, 0x0421)] and len(server.writes) == 1
        assert server.left == plugin.FAILSAFE_MIN * 60


def test_without_a_meter_of_its_own_the_demand_of_the_control_counts():
    with controlled(solar=0, house=1000, grid_meter_enabled=False) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('limits', 9000, 3000, net_demand_w=1705.5)) == [(2, -1700, 0x0421)]
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(BatteryCommand('limits', 9000, 3000), {})
        assert brief_device_failure(failure.value)
        # A battery that is to rest or only to charge from PV needs no demand.
        assert len(sent(server, driver, HOLD)) == len(sent(server, driver, REST)) == 1


def test_the_own_meter_counts_before_the_demand_the_control_has_measured_earlier():
    with controlled(solar=0, house=1000) as (driver, server, _):
        command = BatteryCommand('limits', 9000, 3000, net_demand_w=-2000)
        assert sent(server, driver, command) == [(2, -1000, 0x0421)]


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('interval', [5, 60, 120])
def test_the_remote_dispatch_never_runs_out_between_two_commands(version, interval):
    with controlled({34503: version}, solar=0, house=3000) as (driver, server, advance):
        for _ in range(8):
            driver.apply(HOLD, {})
            assert server.left > interval
            advance(interval)
            assert server.dispatch[0] == 2 and server.battery == 0


@pytest.mark.parametrize('version', [1, 2])
def test_without_commands_the_device_ends_it_itself_and_a_new_command_starts_it_again(version):
    with controlled({34503: version}, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.FAILSAFE_MIN * 60)
        assert server.battery == -3000 and server.dispatch == (0, 0)
        assert len(sent(server, driver, HOLD)) == 1 and server.battery == 0
        # Also after a restart of the inverter, which forgets all values.
        server.restart()
        advance(plugin.RENEW_S)
        assert len(sent(server, driver, HOLD)) == 1 and server.battery == 0
        server.tick(plugin.FAILSAFE_MIN * 60)
        driver.release({})
        assert server.dispatch == (0, 0) and given_back(driver, advance)


def test_measurements_of_the_same_cycle_are_used_and_older_ones_read_again():
    with controlled() as (driver, server, advance):
        driver.read({}, NOW)
        driver.apply(REST, {})
        assert asked(server, 4, 33133) == 1
        advance(plugin.SAMPLE_MAX_AGE_S + 1, reads=False)
        driver.apply(REST, {})
        assert asked(server, 4, 33133) == 2
        server.errors[4, 33057] = 6
        with pytest.raises(ModbusError):
            advance(1)
        server.errors.clear()
        # The last ones are not used any more after a failure.
        driver.apply(REST, {})
        assert asked(server, 4, 33133) == 3


@pytest.mark.parametrize('answer', ['lost', 6])
@pytest.mark.parametrize('block', [GENERAL, REALTIME])
def test_a_lost_or_refused_command_is_sent_again_as_a_whole(answer, block):
    with controlled(solar=0) as (driver, server, _):
        server.errors[block] = answer
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        server.errors.clear()
        assert len(sent(server, driver, HOLD)) == 1 and len(server.writes) == 2 and server.dispatch == (2, 5)
        # The command may have arrived although its answer is missing: the former one is sent again, too.
        server.errors[REALTIME] = answer
        with pytest.raises(OSError):
            driver.apply(CHARGE, {})
        server.errors.clear()
        assert sent(server, driver, HOLD) == [(5, 0, 0x0821)] and server.dispatch == (2, 5)


@pytest.mark.parametrize('before', [False, True])
def test_an_acknowledged_command_without_effect_is_repeated_and_then_reported(before):
    with controlled(solar=0, house=0) as (driver, server, advance):
        if before:
            driver.apply(HOLD, {})
        server.obeys = False
        server.writes.clear()
        run(driver, advance, REST, modbus_late.LATE_S)
        assert len(orders(server)) == modbus_late.LATE_S // modbus_late.REPEAT_S
        advance(5)
        server.writes.clear()
        assert refusal(driver, REST) == 'readback_mismatch' and driver.limits_held is True and not server.writes
        driver.release({})
        assert server.dispatch == (0, 0) and given_back(driver, advance)


@pytest.mark.parametrize('register,word', [(44106, 1), (44107, 1), (44108, 0x0411), (44108, 0x0821), (44108, 0x0422)])
def test_every_value_of_a_command_is_read_back(register, word):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        write, server.forced = server.write, -1500

        def another(function, address, words):
            write(function, address, words)
            server.holdings[register] = word
        with patch.object(server, 'write', another):
            run(driver, advance, LITTLE_DISCHARGE, modbus_late.LATE_S)
            advance(5)
            assert refusal(driver, LITTLE_DISCHARGE) == 'readback_mismatch'


@pytest.mark.parametrize('command', [HOLD, REST, CHARGE, LITTLE_DISCHARGE])
@pytest.mark.parametrize('lag', [0, 60])
def test_an_inverter_that_keeps_another_time_limit_is_not_left_with_an_order(command, lag):
    # After a crash of Home Assistant an order would last for a day.
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.minutes, server.lag = 1440, lag
        failure = pytest.raises(GridChargeUnavailable if command is CHARGE else ModbusError)
        with failure as refused:
            run(driver, advance, command, lag + plugin.RENEW_S + 5)
        assert command is CHARGE or refused.value.reason == 'readback_mismatch'
        # A charge is not tried again at once.
        advance(modbus_late.REFUSED_MOST_S)
        assert driver.grid_charge_available == (command is not CHARGE)
        assert server.dispatch == (0, 0) and server.target == 0
        # Shown at once, the battery has not got any power before.
        assert lag or {mode for mode, _, _ in orders(server)} == {1}
        assert given_back(driver, advance)


@pytest.mark.parametrize('answer', [2, 4])
def test_a_data_logger_that_does_not_pass_the_time_limit_on_changes_nothing(answer):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.errors[3, 44100] = answer
        run(driver, advance, HOLD, 300)
        assert server.dispatch == (2, 5) and len(orders(server)) == 300 // plugin.RENEW_S
        # Asked with every start and renewal, and only once if it is not there at all.
        assert asked(server, 3, 44100) == (1 if answer == 2 else 300 // plugin.RENEW_S)


def test_the_time_limit_is_read_once_per_start():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 300)
        assert asked(server, 3, 44100) == 1


def test_a_switch_that_is_not_used_may_have_any_value():
    with controlled(holdings={44108: 0x5148}, solar=0) as (driver, server, _):
        assert len(sent(server, driver, HOLD)) == 1 and server.holdings[44108] == 0x5969


@pytest.mark.parametrize('command,version,state,reason', [
    (REST, 1, 2, None), (REST, 1, 1, None), (REST, 2, 0x0102, None), (REST, 2, 0x0101, None),
    (REST, 2, 0, 'readback_mismatch'), (CHARGE, 1, 1, None), (HOLD, 1, 1, 'readback_mismatch'),
    (HOLD, 2, 0x0101, 'readback_mismatch'), (REST, 2, 3, 'forcible_foreign')])
def test_only_a_resting_battery_may_show_as_waiting(command, version, state, reason):
    with controlled({34503: version}, solar=0, house=0) as (driver, server, advance):
        balance = server.balance

        def another():
            balance()
            if server.ordered:
                server.inputs[34504] = state
        with patch.object(server, 'balance', another):
            try:
                run(driver, advance, command, modbus_late.LATE_S + 30)
            except GridChargeUnavailable:
                assert command is CHARGE
            except ModbusError as error:
                assert error.reason == reason
            else:
                assert reason is None and command is REST


def test_a_battery_that_reports_no_state_is_not_commanded():
    with controlled({33139: 0}) as (driver, server, _):
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        # It may be there again soon.
        assert pauses_control(failure.value) and not server.writes


@pytest.mark.parametrize('block', [(4, 34502), (4, 34504)])
def test_values_the_inverter_fails_to_read_only_pause_the_control(block):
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
        server.errors = {(16, 44105): 4}
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert not pauses_control(failure.value)


@pytest.mark.parametrize('command,mode', [(FREE, 0), (HOLD, 5), (LITTLE_DISCHARGE, 2)])
def test_a_battery_that_names_no_limits_for_a_while_is_controlled_up_to_the_rated_power(command, mode):
    with controlled({33143: 0, 33144: 0}, solar=0, house=2000) as (driver, server, _):
        assert driver.power_limits({}) == (10000, 10000)
        driver.apply(BatteryCommand(command.mode, 10000, command.discharge_w and command.discharge_w + 1000), {})
        assert server.dispatch[1] == mode
        server.inputs.update({33067: 0, 33080: 1})
        driver.connection.sample = None
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(command, {})
        assert pauses_control(failure.value)
        # Control asks for this without expecting an error.
        assert driver.grid_charge_available


@pytest.mark.parametrize('inputs,limits', [
    ({33144: 500}, (9000, 10000)),
    # A full and an empty battery, and one that names nothing for a while.
    ({33143: 0}, (0, 9000)), ({33144: 0}, (9000, 0)), ({33143: 0, 33144: 0}, (10000, 10000))])
def test_the_power_limits_are_those_of_battery_and_inverter(inputs, limits):
    with solis(inputs) as (driver, _):
        assert driver.power_limits({}) == limits


@pytest.mark.parametrize('inputs,holdings', [
    ({34502: 0}, {}), ({34502: 0, 34503: 0}, {}), ({34502: 0xAA54}, {}), ({34503: 0}, {}), ({}, {43391: 1})])
def test_without_remote_dispatch_and_in_a_parallel_system_a_device_is_only_read(inputs, holdings):
    with controlled(inputs, holdings) as (driver, server, advance):
        assert sent(server, driver, FREE) == []
        for _ in range(2):
            assert refusal(driver, HOLD) == 'remote_control_unsupported'
        assert not server.writes and advance(5).soc == 50 and driver.limits_held is False


@pytest.mark.parametrize('kind', sorted(plugin.SUPPORTED))
def test_every_type_with_the_remote_dispatch_is_controlled(kind):
    with controlled({35000: kind}, solar=0, house=2000) as (driver, server, _):
        driver.apply(HOLD, {})
        assert server.battery == 0


def test_a_device_that_refuses_the_registers_of_the_remote_dispatch_is_only_read():
    with controlled() as (driver, server, _):
        server.errors[4, 34502] = 2
        assert refusal(driver, HOLD) == 'remote_control_unsupported' and not server.writes


def test_the_remote_dispatch_is_looked_for_once_per_device():
    with controlled(solar=0) as (driver, server, advance):
        for command in (HOLD, REST, CHARGE):
            driver.apply(command, {})
        assert asked(server, 4, 34502) == 1 and asked(server, 3, 43391) == 2
        # Another firmware may answer after a while.
        driver.client.close()
        server.inputs[34502] = 0
        advance(modbus_device.IDENTITY_RECHECK_S)
        assert refusal(driver, HOLD) == 'remote_control_unsupported'


@pytest.mark.parametrize('command', [None, FREE, HOLD, CHARGE, REST])
@pytest.mark.parametrize('inputs,holdings', [({}, {43391: 1}), ({34503: 0}, {}), ({34502: 1}, {})])
def test_an_inverter_identified_anew_is_checked_before_anything_is_written(inputs, holdings, command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.inputs.update(inputs)
        server.holdings.update(holdings)
        driver.connection.identified = None
        server.writes.clear()
        advance(5)
        with pytest.raises(ModbusError) as failure:
            driver.release({}) if command is None else driver.apply(command, {})
        assert failure.value.reason == 'remote_control_unsupported' and not server.writes
        # What still runs ends by itself: until then the mark stays, without another write.
        assert driver.limits_held is True
        advance(plugin.FAILSAFE_MIN * 60)
        for _ in range(8):
            advance(modbus_late.REPEAT_S)
        assert not server.writes and server.dispatch == (0, 0) and driver.limits_held is False


@pytest.mark.parametrize('answer', [0, 6])
def test_a_check_without_an_answer_does_not_give_up_the_order_that_runs(answer):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.connection.identified = None
        if answer:
            server.errors[4, 34502] = answer
        else:
            server.zeros[4, 34502] = 2
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        server.errors.clear()
        assert sent(server, driver, HOLD) == [] and server.dispatch == (2, 5)
        driver.release({})
        assert server.dispatch == (0, 0)


def test_a_battery_needs_not_follow_a_command_that_ran_out_in_a_gap():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = 300
        run(driver, advance, HOLD, 330)
        # The command has ended, but is still shown.
        for _ in range(20):
            advance(15)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


@pytest.mark.parametrize('command', [HOLD, FREE])
def test_what_still_runs_long_after_an_end_that_was_never_shown_is_another_control(command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.freeze()
        driver.release({})
        for _ in range(0, plugin.OVER_S + 60, 5):
            advance(5)
        server.writes.clear()
        assert refusal(driver, command) == 'forcible_foreign' and not server.writes
        assert [row['details']['reason'] for row in driver.telemetry_status] == ['forcible_foreign']


def test_a_parallel_system_stays_one_after_answers_of_nothing_but_zeros():
    with controlled(holdings={43391: 1}) as (driver, server, _):
        for _ in range(2):
            assert refusal(driver, HOLD) == 'remote_control_unsupported' and not server.writes
            server.zeros[3, 43391] = 2


def test_a_second_battery_stays_known_after_answers_of_nothing_but_zeros():
    with solis({34278: 60, 34289: 3000}) as (driver, server):
        for _ in range(2):
            assert driver.read({}, NOW).soc is None
            driver.connection.identified = None
            server.zeros[4, 34278] = 2


def test_a_refused_inverter_does_not_hide_a_remote_dispatch_from_before_a_restart():
    with after_restart(2, HOLD) as (driver, server, advance):
        server.holdings[43391] = 1
        assert refusal(driver, HOLD) == 'remote_control_unsupported'
        with pytest.raises(ModbusError):
            driver.release({})
        assert driver.limits_held is True
        server.restart()
        assert given_back(driver, advance) and not server.writes


@pytest.mark.parametrize('grid', [True, False])
@pytest.mark.parametrize('inputs,required,enough', [
    ({}, 1500, True), ({}, 1501, False), ({33144: 5}, 150, True), ({33144: 5}, 150.5, False), ({33144: 5}, 880, False),
    # Only charging is allowed, or nothing is said about either.
    ({33144: 0}, 100, False), ({33143: 0, 33144: 0}, 1500, True), ({33144: 5}, 0, True)])
def test_a_vehicle_only_starts_if_the_battery_can_support_it(grid, inputs, required, enough):
    with controlled(inputs, solar=0, house=0, grid_meter_enabled=grid) as (driver, server, _):
        assert driver.uses_dispatch_context
        command = BatteryCommand('limits', 0, 1500, net_demand_w=0, required_discharge_w=required)
        if enough:
            # Before the vehicle draws power, nothing is discharged for it.
            assert sent(server, driver, command) == [(2, 0, 0x0421)]
            return
        with pytest.raises(ValueError):
            driver.apply(command, {})
        assert not server.writes


def test_a_blocked_battery_supports_no_vehicle():
    with controlled() as (driver, server, _):
        with pytest.raises(ValueError):
            driver.apply(BatteryCommand('block_discharge', 9000, 9000, required_discharge_w=500), {})
        assert not server.writes


# Other controls, restart and release

@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('mode', [1, 2, 3])
def test_a_battery_another_control_drives_is_not_commanded(version, mode):
    with controlled({34503: version}) as (driver, server, _):
        server.drive(mode, 1000)
        for command in (HOLD, CHARGE):
            assert refusal(driver, command) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.dispatch[0] == 2


@pytest.mark.parametrize('register', [43135, 44116, 44130, 44158, 44186])
@pytest.mark.parametrize('held', [False, True])
def test_the_older_remote_control_and_the_schedule_are_other_controls(register, held):
    # The schedule would go before every command as soon as the remote dispatch is switched on.
    with controlled(holdings={register: 1}) as (driver, server, _):
        driver.limits_held = held
        assert refusal(driver, HOLD) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and driver.limits_held is False


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('other', [
    lambda server: server.drive(3, 500), lambda server: server.drive(2, 500),
    lambda server: server.holdings.update({44130: 1})])
@pytest.mark.parametrize('seconds,house', [(5, 700), (plugin.RENEW_S, 500)])
def test_another_control_is_noticed_with_the_next_order_and_not_ended(version, other, seconds, house):
    with controlled({34503: version}, solar=0, house=500) as (driver, server, advance):
        run(driver, advance, LITTLE_DISCHARGE, 15)
        other(server)
        server.house = house
        advance(seconds)
        server.writes.clear()
        assert refusal(driver, LITTLE_DISCHARGE) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.dispatch[0] in (2, 3) and driver.limits_held is False


@pytest.mark.parametrize('before', [HOLD, LITTLE_DISCHARGE, CHARGE])
def test_another_control_is_noticed_before_the_command_changes(before):
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, before, 15)
        server.drive(4, 700)
        server.writes.clear()
        assert refusal(driver, BatteryCommand('grid_charge', 3000)) == 'forcible_foreign'
        assert server.dispatch == (2, 4) and not server.writes


def test_the_older_remote_control_is_noticed_before_a_charge_starts():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, HOLD, 15)
        server.holdings[43135] = 1
        assert refusal(driver, CHARGE) == 'forcible_foreign'
        assert server.dispatch == (0, 0)


def test_another_control_that_starts_after_the_release_is_not_commanded():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        assert given_back(driver, advance)
        server.requests.clear()
        advance(modbus_late.REPEAT_S)
        # Nothing of the plugin is in effect: the state is not asked any more.
        assert not asked(server, 4, 34504)
        server.drive(2, 3000)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign' and not server.writes


def test_another_control_that_starts_soon_after_the_release_with_the_same_order_is_not_ended():
    with controlled() as (driver, server, advance):
        run(driver, advance, CHARGE, 60)
        driver.release({})
        for _ in range(4):
            advance(modbus_late.REPEAT_S)
        server.drive(2, 4000, minutes=60)
        server.writes.clear()
        for _ in range(60):
            advance(10)
        assert not server.writes and server.battery == 4000 and driver.limits_held is False


@pytest.mark.parametrize('lag', [60, 300])
@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_another_control_is_noticed_and_not_ended_even_if_it_is_shown_late(lag, command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = lag
        run(driver, advance, command, 200)
        server.drive(3, 1000, minutes=60)
        server.writes.clear()
        for _ in range(0, lag + plugin.RENEW_S, 5):
            advance(5)
        assert refusal(driver, command) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.dispatch == (2, 3) and driver.limits_held is False


def test_the_older_remote_control_is_noticed_within_a_minute_of_the_own_one_which_ends():
    with controlled(solar=0, house=500) as (driver, server, advance):
        run(driver, advance, LITTLE_DISCHARGE, 120)
        server.holdings[43135] = 1
        with pytest.raises(ModbusError, match='Another control'):
            # Not even an order that changes all the time puts it off.
            for second in range(0, plugin.RENEW_S + 5, 5):
                server.house = 500 + 20 * second
                run(driver, advance, LITTLE_DISCHARGE, 5)
        assert server.dispatch == (0, 0) and given_back(driver, advance)


def test_a_schedule_that_runs_is_not_ended_by_the_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.holdings[44116] = 1
        advance(5)
        server.writes.clear()
        with pytest.raises(ModbusError):
            driver.release({})
        driver.release({})
        assert not server.writes and server.dispatch[0] == 3 and driver.limits_held is False
        # Also after a restart of Home Assistant.
        driver = restarted(driver)
        driver.limits_held = True
        with pytest.raises(ModbusError):
            driver.release({})
        driver.release({})
        assert not server.writes and driver.limits_held is False
        driver.client.close()


# After a restart of Home Assistant

@contextmanager
def after_restart(version, command):
    """A plugin after a restart of Home Assistant that has not ended the command."""
    with controlled({34503: version}, solar=0, house=2000) as (first, server, advance):
        first.apply(command, {})
        server.writes.clear()
        driver = restarted(first)

        def advance_restarted(seconds):
            advance(seconds, reads=False)
            driver.read({}, NOW)
        yield driver, server, advance_restarted
        driver.client.close()


def order(driver, command):
    """A command or a release; whether control has to wait as a former remote dispatch may still run."""
    if command is None:
        return driver.release({})
    try:
        driver.apply(command, {})
    except ModbusError as error:
        assert error.reason == 'former_command' and pauses_control(error)
        return True


@pytest.mark.parametrize('late', [False, True])
@pytest.mark.parametrize('version,sent', [(1, CHARGE), (2, CHARGE), (2, HOLD)])
@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_the_own_remote_dispatch_from_before_a_restart_is_ended_at_once(command, version, sent, late):
    with after_restart(version, sent) as (driver, server, _):
        if late:
            server.freeze()
        for _ in range(3):
            assert order(driver, command) == (late and command and True or None)
            assert server.writes[0] == (16, 44100, [0])
            assert server.battery == (0 if command is HOLD and not late else -2000)
        # What is still shown then may be another one: that is not ended.
        assert not late or len(server.writes) == 1


@pytest.mark.parametrize('shown', [None, HOLD])
@pytest.mark.parametrize('answer', ['lost', 'dropped', 4])
def test_an_end_without_an_acknowledgement_after_a_restart_is_repeated(shown, answer):
    with after_restart(2, HOLD) as (driver, server, advance):
        driver.client.timeout = .05
        if shown is None:
            server.restart()
        server.errors[16, 44100] = answer
        for _ in range(4):
            with pytest.raises(ModbusError):
                driver.release({})
            advance(modbus_late.REPEAT_S)
        server.errors.clear()
        server.writes.clear()
        driver.release({})
        assert (16, 44100, [0]) in server.writes and server.dispatch == (0, 0)


@pytest.mark.parametrize('block,answer', [(REALTIME, 'dropped'), (REALTIME, 4), ((4, 34502), 4)])
def test_a_charge_shown_late_after_a_restart_is_ended_even_after_a_failed_end_and_a_long_gap(block, answer):
    with after_restart(2, CHARGE) as (driver, server, advance):
        driver.client.timeout = .05
        # Something else keeps it going.
        shown, server.inputs[34504], server.left = server.inputs[34504], 0, 0
        server.errors[block] = answer
        with patch.object(server, 'balance'), pytest.raises(ModbusError):
            driver.release({})
        server.inputs[34504] = shown
        server.tick(plugin.OVER_S)
        server.errors.clear()
        assert server.battery == 4000
        with patch.object(plugin, 'monotonic', side_effect=lambda: 1000. + plugin.OVER_S):
            driver.release({})
        assert server.battery == -2000


@pytest.mark.parametrize('held', [True, None])
@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('command', [None, FREE, HOLD, CHARGE])
def test_without_the_orders_sent_a_remote_dispatch_from_before_a_restart_is_left_to_run_out(version, held, command):
    with after_restart(version, CHARGE) as (driver, server, advance):
        driver.limits_held, driver.held_settings = held, {}
        for _ in range(0, plugin.FAILSAFE_MIN * 60, 5):
            assert order(driver, command) == (command and True)
            assert not server.writes and server.battery == 4000
            advance(5)
        assert not order(driver, command)
        assert server.battery == {HOLD: 0, CHARGE: 4000}.get(command, -2000)
        assert driver.limits_held if command in (HOLD, CHARGE) else given_back(driver, advance) and server.target == 0


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('sent', [HOLD, CHARGE])
def test_under_a_new_address_the_own_remote_dispatch_is_left_to_run_out(version, sent):
    with after_restart(version, sent) as (driver, server, advance):
        driver.limits_held, driver.held_settings = False, {}
        before = server.dispatch
        for _ in range(0, plugin.FAILSAFE_MIN * 60, 5):
            assert order(driver, REST) and not server.writes and server.dispatch == before
            advance(5)
        assert not order(driver, REST) and server.battery == 0 and server.writes


def test_an_inverter_that_does_not_tell_its_time_limit_is_waited_for_as_well():
    with after_restart(2, HOLD) as (driver, server, _):
        driver.limits_held, driver.held_settings = False, {}
        server.errors[3, 44100] = 2
        assert order(driver, REST) and not server.writes


def test_an_order_refused_after_a_long_gap_leaves_no_other_control_behind():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, REST, 15)
        advance(plugin.OVER_S)
        server.errors[REALTIME] = 6
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        server.errors.clear()
        # Switched on, it waits for the order and still holds the values of the last one.
        advance(5)
        driver.apply(CHARGE, {})
        advance(modbus_late.REPEAT_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_what_was_found_to_be_another_control_remains_that():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, HOLD, 15)
        server.drive(2, 3000, minutes=plugin.FAILSAFE_MIN)
        server.writes.clear()
        for _ in range(3):
            assert refusal(driver, REST) == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('held', [True, False])
@pytest.mark.parametrize('command', [None, HOLD])
def test_a_remote_dispatch_that_goes_on_after_a_restart_is_another_one_and_never_ended(command, held):
    with after_restart(2, CHARGE) as (driver, server, advance):
        driver.limits_held, driver.held_settings = held, {}
        server.drive(2, 3000, minutes=60 if held else plugin.FAILSAFE_MIN)
        server.left = 3600
        for _ in range(0, plugin.OVER_S, 5):
            order(driver, command)
            assert driver.limits_held is held
            advance(5)
        if command is HOLD:
            assert refusal(driver, HOLD) == 'forcible_foreign'
        advance(5)
        driver.release({})
        assert not server.writes and server.battery == 3000 and driver.limits_held is False


@pytest.mark.parametrize('other', [(2, 3000), (3, 500)])
def test_an_order_never_sent_is_another_control_at_once_also_after_a_restart(other):
    with after_restart(2, HOLD) as (driver, server, _):
        server.drive(*other)
        server.holdings[44108] = 0x0421
        assert refusal(driver, HOLD) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and driver.limits_held is False


def test_a_group_waits_for_a_charge_from_before_a_restart_instead_of_discharging_into_it():
    command = BatteryCommand('limits', 9000, 9000, min_soc=10, max_soc=100, net_demand_w=3000)
    with controlled(solar=0, house=0) as (_, charging, advance), solis(solar=0, house=3000) as (_, idle):
        site = DeviceSite(None, [
            {'id': f'solis{number}', 'name': f'Solis {number}', 'kind': 'battery', 'plugin': 'solis_modbus',
             'capacity_wh': 12000, 'charge_w': 9000, 'discharge_w': 9000,
             'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True}}
            for number, server in enumerate((charging, idle))])
        site.batteries[0][1].limits_held = True
        charging.drive(2, 4000)
        charging.left = 30
        for _ in range(2):
            assert refusal(site, command) == 'former_command' and charging.battery == 4000
            assert idle.battery == -3000 and all(mode != 2 or not power for mode, power, _ in orders(idle))
            advance(15, reads=False)
        site.apply(command, {})
        assert (charging.battery, idle.battery) == (-1500, -1500)
        site.close()


@pytest.mark.parametrize('answers', [0, 1])
def test_a_former_remote_dispatch_that_can_not_be_checked_is_reported_after_its_time(answers):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {'order_5_2081': 5 << 16 | 0x0821}
        server.drive(5, minutes=60)
        server.holdings[44108] = 0x0821
        if not answers:
            server.errors[4, 34504] = 4
            with pytest.raises(ModbusError):
                driver.release({})
        else:
            driver.release({})
            server.errors[4, 34504] = 4
        for _ in range(0, plugin.OVER_S - 5, 5):
            advance(5)
            assert not driver.telemetry_status
        advance(5)
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and driver.limits_held is True
        server.errors.clear()
        server.restart()
        for _ in range(3):
            advance(modbus_late.REPEAT_S)
        assert not driver.telemetry_status and driver.limits_held is False


@pytest.mark.parametrize('other', [None, (2, 3000), (5, 0)])
@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_after_a_long_gap_only_an_order_of_its_own_is_ended(command, other):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # Something else has kept it going.
        server.left = 0
        advance(plugin.OVER_S, reads=False)
        assert server.battery == 4000
        server.writes.clear()
        if other:
            server.drive(*other)
            state = server.dispatch
            with pytest.raises(ModbusError) as failure:
                driver.release({}) if command is None else driver.apply(command, {})
            assert failure.value.reason == 'forcible_foreign' and not server.writes and server.dispatch == state
        else:
            order(driver, command)
            assert server.battery == (0 if command is HOLD else -2000)
            assert command is HOLD or given_back(driver, advance)


@pytest.mark.parametrize('command', [None, HOLD])
def test_what_goes_on_long_after_a_gap_and_its_end_is_another_control(command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.left = 0
        advance(plugin.OVER_S, reads=False)
        server.writes.clear()
        server.freeze()
        for _ in range(0, plugin.OVER_S, 5):
            order(driver, command)
            assert driver.limits_held is True
            advance(5)
        assert refusal(driver, HOLD) == 'forcible_foreign' and len(server.writes) == 1


@pytest.mark.parametrize('command', [None, HOLD])
def test_after_a_long_gap_the_control_goes_on(command):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        # The battery does as the inverter wants meanwhile: that is no failure to follow.
        for _ in range(2):
            advance(1800)
        order(driver, command)
        assert server.dispatch == ((2, 5) if command else (0, 0))
        assert command or given_back(driver, advance)


@pytest.mark.parametrize('command,lost', [('apply', REALTIME), ('release', GENERAL)])
def test_a_restart_between_two_writes_does_not_leave_another_control(command, lost):
    with controlled(solar=0, house=2000) as (first, server, advance):
        first.client.timeout = .1
        if command == 'release':
            first.apply(HOLD, {})
        server.errors[lost] = 'dropped'
        with pytest.raises(OSError):
            first.release({}) if command == 'release' else first.apply(HOLD, {})
        server.errors.clear()
        assert server.battery == 0
        driver = restarted(first)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)
        driver.client.close()


def test_the_orders_sent_are_kept_with_the_mark():
    with controlled(solar=0) as (driver, _, advance):
        for command in (HOLD, CHARGE, HOLD):
            run(driver, advance, command, 10)
        # Self-consumption and battery power, and the resting battery every end begins with.
        assert {value >> 16 for value in driver.held_settings.values()} == {1, 2, 5} and len(driver.held_settings) == 3
        driver.release({})
        assert given_back(driver, advance) and not driver.held_settings


def test_the_release_works_with_the_control_switched_off_and_only_the_first_needs_the_device():
    with controlled(remote_control=False) as (driver, server, advance):
        driver.limits_held = True
        driver.release({})
        server.requests.clear()
        driver.release({})
        assert not server.requests and given_back(driver, advance)
        # The state is not asked with every reading; twice each, as 0 may also be an empty answer.
        assert asked(server, 4, 34504) <= 2 * (2 + modbus_late.LATE_S // modbus_late.REPEAT_S)
        server.requests.clear()
        driver.release({})
        # Two commands each, repeated as long as the inverter may still show a state from before the restart.
        assert len(server.writes) == 2 * (1 + modbus_late.TRIES) and server.dispatch == (0, 0) and not server.requests


# Effect

@pytest.mark.parametrize('version,lag', [(1, 0), (2, 0), (2, 60)])
@pytest.mark.parametrize('command,forced', [
    (HOLD, -2000), (REST, 2000), (REST, -2000), (LITTLE_DISCHARGE, 1500), (LITTLE_DISCHARGE, -2500), (CHARGE, -4000),
    (CHARGE, 9000)])
def test_a_battery_that_does_not_follow_ends_the_control(version, lag, command, forced):
    with controlled({34503: version}, solar=0, house=2000) as (driver, server, advance):
        server.lag = lag
        driver.apply(command, {})
        server.forced = forced
        advance(5)
        run(driver, advance, command, plugin.PATIENCE_S['excess'])
        assert server.dispatch[0] == 2
        assert refusal(driver, command) == 'battery_not_following'
        assert server.dispatch == (0, 0) and given_back(driver, advance)


@pytest.mark.parametrize('command', [BatteryCommand('grid_charge', 500), BatteryCommand('limits', 9000, 500)])
@pytest.mark.parametrize('change', [0, 200, -150])
@pytest.mark.parametrize('lag', [0, 60])
def test_ten_times_the_power_is_ended_after_three_readings(command, change, lag):
    with controlled(solar=0, house=400) as (driver, server, advance):
        server.factor, server.lag = 10, lag
        driver.read({}, NOW)
        for _ in range(3):
            driver.apply(command, {})
            # A new command after the first reading does not start over.
            server.house += change
            advance(5)
            assert abs(server.battery) >= 1000
            change = 0
        assert refusal(driver, command) == 'battery_not_following'
        assert server.dispatch == (0, 0) and server.battery == -server.house


@pytest.mark.parametrize('command', [
    CHARGE, BatteryCommand('grid_charge', 500), BatteryCommand('limits', 9000, 500), HOLD])
def test_measurements_shown_late_are_not_taken_for_a_wrong_unit(command):
    with controlled(solar=0, house=200) as (driver, server, advance):
        server.behind = 8
        for _ in range(3):
            # Before the command the battery has just begun to discharge with much more power.
            server.house = 200
            advance(30)
            server.house = 5000
            advance(5)
            run(driver, advance, command, 60)
            assert server.dispatch[0] == 2
            driver.release({})


def test_the_power_of_the_command_before_shown_late_is_not_taken_for_a_wrong_unit():
    with controlled(solar=0, house=200) as (driver, server, advance):
        server.behind = 20
        advance(30)
        run(driver, advance, CHARGE, 15)
        run(driver, advance, BatteryCommand('grid_charge', 500), 60)
        assert server.dispatch[0] == 2


def test_a_wrong_unit_is_noticed_as_fast_after_a_command_with_much_power():
    with controlled(solar=0, house=200) as (driver, server, advance):
        run(driver, advance, CHARGE, 60)
        server.factor = 10
        run(driver, advance, BatteryCommand('grid_charge', 500), 15)
        assert refusal(driver, BatteryCommand('grid_charge', 500)) == 'battery_not_following'


def test_a_battery_that_took_no_pv_power_before_still_gets_time_to_charge():
    with controlled(solar=3000, house=0) as (driver, server, advance):
        server.forced = 0
        run(driver, advance, BatteryCommand('limits', 2000, 9000), plugin.PATIENCE_S['idle'] + 20)
        run(driver, advance, CHARGE, plugin.PATIENCE_S['idle'] - 10)
        assert driver.grid_charge_available


def test_a_battery_that_is_slow_to_give_way_is_not_taken_for_a_wrong_unit():
    with controlled(solar=0, house=8000) as (driver, server, advance):
        driver.read({}, NOW)
        server.forced = -8000
        for _ in range(8):
            driver.apply(LITTLE_DISCHARGE, {})
            advance(5)
        server.forced = None
        advance(5)
        driver.apply(LITTLE_DISCHARGE, {})
        assert server.battery == -1500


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
        assert driver.current is not None and not driver.failures


def test_a_battery_that_comes_down_after_a_delay_follows_the_command():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 5000
        advance(5)
        for seconds in range(30, 690, 30):
            server.forced = max(0, 5000 - 8 * max(0, seconds - 30))
            run(driver, advance, REST, 30, 30)
        assert driver.current is not None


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


@pytest.mark.parametrize('phase', [0, 5, 10, 15])
def test_a_reading_that_swings_while_the_battery_comes_down_is_not_taken_for_a_wrong_unit(phase):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 5000
        advance(5)
        for seconds in range(0, 620, 5):
            server.forced = max(1000, 5000 - 8 * seconds) + (200 if (seconds + phase) % 20 < 10 else -200)
            run(driver, advance, BatteryCommand('grid_charge', 1000), 5)
        assert driver.current is not None


@pytest.mark.parametrize('since', [200, 230, 255])
def test_a_rise_while_the_battery_comes_down_ends_the_control_at_once(since):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        with pytest.raises(ModbusError) as failure:
            for seconds in range(0, 620, 5):
                server.forced = 5000 - 8 * seconds if seconds < since else 5000
                run(driver, advance, BatteryCommand('grid_charge', 1000), 5)
        assert failure.value.reason == 'battery_not_following' and since < seconds <= since + 15


@pytest.mark.parametrize('command', [REST, BatteryCommand('grid_charge', 1000)])
@pytest.mark.parametrize('drop,swing', [(-2, 200), (0, 200), (0, 0), (1, 100)])
def test_a_battery_that_hardly_comes_down_ends_the_control(command, drop, swing):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        with pytest.raises(ModbusError) as failure:
            for seconds in range(0, 900, 5):
                server.forced = 5000 - drop * seconds + (swing if seconds % 20 < 10 else -swing)
                run(driver, advance, command, 5)
        assert failure.value.reason == 'battery_not_following' and server.dispatch == (0, 0)
        assert seconds <= plugin.PATIENCE_S['excess'] + 10


@pytest.mark.parametrize('command,forced', [
    # Less than allowed, a little more, and everything PV gives.
    (LITTLE_DISCHARGE, 0), (LITTLE_DISCHARGE, -1700), (HOLD, 9000), (HOLD, -250),
    (CHARGE, 1000), (BatteryCommand('grid_charge', 9000), 9850)])
def test_a_battery_that_does_less_or_is_not_exact_goes_on(command, forced):
    with controlled({33143: 400}, solar=0, house=2000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        run(driver, advance, command, 600)
        assert server.dispatch[0] == 2


@pytest.mark.parametrize('version', [1, 2])
def test_an_inverter_that_ended_the_dispatch_itself_is_commanded_again(version):
    with controlled({34503: version}, solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, CHARGE, 120)
        server.restart()
        # Discharging instead of charging is noticed before the next renewal, and the command repeated.
        run(driver, advance, CHARGE, modbus_late.REPEAT_S + 5)
        driver.apply(CHARGE, {})
        assert server.dispatch[0] == 2 and server.battery == 4000


def test_after_a_restart_of_the_inverter_an_order_that_is_refused_once_is_sent_again():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 60)
        server.restart()
        server.errors[16, 44105] = 6
        with pytest.raises(ModbusError):
            driver.apply(REST, {})
        server.errors.clear()
        advance(5)
        driver.apply(REST, {})
        assert server.battery == 0


def test_an_order_refused_after_a_restart_shown_late_switches_the_inverter_on_again():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 90)
        server.lag = 60
        server.restart()
        server.errors[REALTIME] = 4
        with pytest.raises(ModbusError):
            driver.apply(REST, {})
        server.errors.clear()
        driver.apply(REST, {})
        assert server.battery == 0


def test_something_that_ends_the_control_again_and_again_is_another_control():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        for _ in range(plugin.ENDED_OFTEN):
            run(driver, advance, HOLD, 120)
            assert server.dispatch == (2, 5)
            server.holdings[44100] = 0
            advance(5)
        advance(plugin.RENEW_S)
        assert refusal(driver, HOLD) == 'forcible_foreign' and server.dispatch == (0, 0)
        # Switched on again by the user, it starts to count anew.
        run(driver, advance, HOLD, 60)
        server.restart()
        run(driver, advance, HOLD, 60)
        assert server.dispatch == (2, 5)


def test_another_control_that_only_switches_the_remote_dispatch_on_is_noticed():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 10)
        driver.release({})
        for _ in range(0, modbus_late.LATE_S, 5):
            advance(5)
        server.holdings[44100], server.left = 1, 300
        server.balance()
        assert refusal(driver, HOLD) == 'forcible_foreign' and server.dispatch == (1, 1)


def test_a_repeated_order_that_is_refused_once_ends_nothing():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, modbus_late.LATE_S + 40)
        server.forced, server.errors[REALTIME] = -2000, 6
        with pytest.raises(ModbusError):
            run(driver, advance, HOLD, 30)
        server.forced = None
        server.errors.clear()
        advance(5)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


def test_another_control_is_noticed_at_once_while_the_own_order_is_not_surely_shown():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 20
        for command, seconds in ((HOLD, 30), (REST, 5), (HOLD, 5)):
            run(driver, advance, command, seconds)
        server.lag = 0
        server.drive(3)
        assert refusal(driver, HOLD) == 'forcible_foreign' and server.dispatch == (2, 3)


def test_an_order_to_rest_is_recognized_after_the_one_that_goes_with_an_end():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 10)
        driver.release({})
        server.writes.clear()
        run(driver, advance, REST, plugin.RENEW_S)
        assert len(server.writes) == 2 and server.dispatch == (2, 1)


def test_an_older_power_that_is_shown_for_good_is_an_own_one_the_inverter_does_not_give_up():
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, advance, LITTLE_DISCHARGE, 60)
        server.freeze()
        with pytest.raises(ModbusError) as failure:
            for house in range(1000, 1500, 3):
                server.house = house
                run(driver, advance, LITTLE_DISCHARGE, 5)
        assert failure.value.reason == 'readback_mismatch' and server.house >= 1000 + 3 * modbus_late.LATE_S // 5


def test_an_order_is_not_taken_for_an_older_one_a_few_watts_beside_it():
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, advance, LITTLE_DISCHARGE, 5)
        server.house = 804
        run(driver, advance, LITTLE_DISCHARGE, plugin.OVER_S + 2 * plugin.RENEW_S)
        assert server.battery == -800


def test_a_new_order_has_its_time_although_an_older_power_is_shown_for_long():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, BatteryCommand('grid_charge', 1000), 5)
        server.freeze()
        run(driver, advance, CHARGE, plugin.OVER_S - 60)
        run(driver, advance, HOLD, modbus_late.LATE_S)
        assert server.battery == 0


def test_a_power_shown_for_good_is_noticed_also_after_another_kind_of_order():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, BatteryCommand('grid_charge', 1000), 5)
        server.freeze()
        run(driver, advance, CHARGE, 295)
        run(driver, advance, HOLD, 300)
        with pytest.raises(GridChargeUnavailable):
            run(driver, advance, CHARGE, 2 * plugin.RENEW_S)


def test_another_control_with_the_power_of_an_order_long_ago_is_another_one():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, CHARGE, 30)
        driver.release({})
        advance(plugin.OVER_S)
        run(driver, advance, BatteryCommand('grid_charge', 2000), 30)
        server.drive(2, 4000)
        advance(plugin.RENEW_S)
        assert refusal(driver, BatteryCommand('grid_charge', 2000)) == 'forcible_foreign'


def test_a_small_reduction_the_inverter_does_not_take_is_noticed():
    with controlled(solar=0) as (driver, server, advance):
        run(driver, advance, BatteryCommand('grid_charge', 1000), 30)
        write = server.write

        def another(function, address, words):
            write(function, address, words)
            server.holdings[44107] = 100
            server.balance()
        # Within what a measurement may be wrong by.
        with patch.object(server, 'write', another), pytest.raises(GridChargeUnavailable):
            run(driver, advance, BatteryCommand('grid_charge', 800), plugin.OVER_S + plugin.RENEW_S)


def test_after_a_restart_the_inverter_keeps_the_registers_not_used_as_they_are_then():
    with controlled({34503: 3}, {44111: 25, 44112: 8000}, solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.restart()
        server.holdings[44112] = 9000
        run(driver, advance, HOLD, plugin.RENEW_S + 5)
        assert server.dispatch == (2, 5) and server.holdings[44112] == 9000


def test_a_control_that_ends_only_now_and_then_goes_on():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        for _ in range(2 * plugin.ENDED_OFTEN):
            run(driver, advance, HOLD, plugin.ENDED_S // (plugin.ENDED_OFTEN - 1) + plugin.RENEW_S)
            assert server.dispatch == (2, 5)
            server.restart()


@pytest.mark.parametrize('offset', [0, 15, 30, 45])
def test_an_inverter_that_takes_no_command_for_a_minute_is_commanded_again_afterwards(offset):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.lag = 60
        run(driver, advance, HOLD, 120 + offset)
        server.restart()
        server.obeys = False
        run(driver, advance, HOLD, 100)
        server.obeys = True
        run(driver, advance, HOLD, 30)
        assert server.dispatch == (2, 5)


def test_a_lost_change_of_the_power_is_repeated_before_the_battery_is_blamed():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', 6000), {})
        server.swallowed = 1
        run(driver, advance, CHARGE, modbus_late.REPEAT_S + 5)
        assert server.battery == 6000
        driver.apply(CHARGE, {})
        assert server.battery == 4000
        # A second one as well.
        run(driver, advance, CHARGE, 30)
        server.swallowed = 1
        less = BatteryCommand('grid_charge', 2000)
        run(driver, advance, less, modbus_late.REPEAT_S + 5)
        driver.apply(less, {})
        assert server.battery == 2000


def test_the_command_is_repeated_once_when_the_battery_does_not_follow():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.writes.clear()
        server.forced = -2000
        run(driver, advance, HOLD, plugin.RENEW_S)
        assert len(server.writes) == 2


def test_the_measurements_ask_for_no_command_before_the_first_one():
    with controlled() as (driver, server, _):
        driver.limits_held = True
        driver.read({}, NOW)
        assert not asked(server, 4, 34504)


def test_a_change_of_the_power_without_an_answer_is_sent_again_at_once():
    with controlled(solar=0, house=1000) as (driver, server, _):
        driver.client.timeout = .1
        driver.apply(CHARGE, {})
        server.errors[REALTIME] = 'dropped'
        with pytest.raises(OSError):
            driver.apply(BatteryCommand('grid_charge', 2000), {})
        server.errors.clear()
        driver.apply(BatteryCommand('grid_charge', 2000), {})
        assert server.battery == 2000


def test_a_battery_that_is_late_now_and_then_goes_on():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        for second in range(0, 600, 5):
            server.forced = None if second % 60 == 0 else -2000
            driver.apply(HOLD, {})
            advance(5)
        assert server.dispatch == (2, 5)


# Charging from the grid

def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.requests


def test_a_charge_never_asks_for_more_than_battery_and_inverter_take():
    with controlled({33143: 100}, solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', 9000)) == [(2, 3000, 0x0411)]


@pytest.mark.parametrize('forced', [0, 400])
def test_a_charge_with_little_effect_is_declined_for_a_while(forced):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # 400 instead of 4000 W: the unit may be another one, too.
        server.forced = forced
        advance(5)
        run(driver, advance, CHARGE, plugin.PATIENCE_S['idle'])
        for _ in range(2):
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert server.dispatch == (0, 0)
        assert not server.writes and not driver.grid_charge_available
        # Control holds the charge meanwhile.
        server.forced = None
        driver.apply(HOLD, {})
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


@pytest.mark.parametrize('command', [None, FREE, HOLD])
def test_a_charge_that_was_not_answered_is_ended_when_the_next_one_is_refused(command):
    with controlled(solar=0) as (driver, server, _):
        driver.client.timeout = .05
        server.errors[REALTIME] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        assert server.battery == 4000
        server.errors[REALTIME] = server.errors[16, 44100] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.battery == 4000
        server.errors.clear()
        driver.release({}) if command is None else driver.apply(command, {})
        assert server.battery <= 0


@pytest.mark.parametrize('soc,starts', [(50, False), (94, False), (95, True)])
def test_a_battery_that_takes_nothing_at_the_moment_is_charged_as_soon_as_it_does(soc, starts):
    with controlled({33139: soc, 33143: 0}, solar=0) as (driver, server, advance):
        # A nearly full battery is no failure.
        if starts:
            return driver.apply(CHARGE, {})
        for _ in range(100):
            advance(5)
            assert not driver.grid_charge_available
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            driver.apply(HOLD, {})
        assert {watts for _, watts, *_ in orders(server)} == {0}
        server.inputs[33143] = 300
        advance(5)
        driver.apply(CHARGE, {})
        assert server.battery == 4000
        # Too cold during the charge.
        server.inputs[33143] = 0
        advance(5)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert driver.retry_at is None


def test_a_battery_that_takes_nothing_is_noticed_without_a_measurement_before():
    with controlled({33143: 0}, solar=0) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


def test_a_charge_the_inverter_never_takes_is_declined_before_it_is_sent_once_more():
    with controlled(solar=0, house=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.obeys = False
        run(driver, advance, CHARGE, modbus_late.LATE_S)
        advance(5)
        # From now on it would take the charge, which control holds for refused.
        server.obeys = True
        server.writes.clear()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and server.battery == 0 and driver.limits_held is True
        advance(modbus_late.REFUSED_MOST_S)
        assert not driver.grid_charge_available
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


@pytest.mark.parametrize('before', [None, HOLD])
def test_a_refused_order_is_none_of_the_own_ones(before):
    with controlled(solar=0) as (driver, server, advance):
        if before:
            driver.apply(before, {})
        server.errors[REALTIME] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        server.errors.clear()
        # The order before is still in effect and not sent again.
        assert sent(server, driver, HOLD) == ([] if before else [(5, 0, 0x0821)])
        advance(5)
        server.drive(2, 4000)
        server.holdings[44108] = 0x0411
        assert refusal(driver, REST) == 'forcible_foreign' and server.dispatch == (2, 2)


@pytest.mark.parametrize('power,follows,ends', [
    (100, 100, False), (100, 30, True), (150, 90, False), (300, 80, True), (300, 280, False)])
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
        assert (server.dispatch == (0, 0)) == ends


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled({33139: 95}, solar=0) as (driver, server, advance):
        server.forced = 0
        run(driver, advance, CHARGE, 600)
        assert server.dispatch == (2, 2)


def test_less_power_to_charge_with_counts_at_once_and_more_only_in_steps():
    with controlled(solar=0) as (driver, server, advance):
        for power, writes in ((3000, 1), (2990, 1), (2985, 0), (3080, 0), (3090, 1)):
            written = sent(server, driver, BatteryCommand('grid_charge', power))
            assert [order[1] for order in written] == [power] * writes
            advance(5)


def test_a_new_command_ends_an_idle_charge_without_a_failure():
    with controlled(solar=0) as (driver, server, advance):
        server.forced = 0
        run(driver, advance, CHARGE, plugin.PATIENCE_S['idle'])
        advance(5)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


@pytest.mark.parametrize('code', [1, 3, 4])
@pytest.mark.parametrize('block', [GENERAL, REALTIME])
def test_a_refused_charge_is_declined_and_tried_again_soon_and_then_less_often(code, block):
    with controlled(solar=0) as (driver, server, advance):
        for pause in (10, 20, 30, 40, 50, 60, 60):
            server.errors[block] = code
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            server.errors.clear()
            driver.release({})
            advance(pause - 5)
            assert server.dispatch == (0, 0) and not driver.grid_charge_available
            advance(5)
            assert driver.grid_charge_available
        driver.apply(CHARGE, {})
        assert server.battery == 4000
        server.errors[REALTIME] = code
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 3000), {})
        advance(10)
        assert driver.grid_charge_available


# A data logger that shows changes late, answers with zeros or loses an answer

@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('lag', [8, 60, 300])
@pytest.mark.parametrize('command', [HOLD, REST, CHARGE, LITTLE_DISCHARGE, LITTLE_CHARGE])
def test_a_command_shown_late_neither_ends_the_control_nor_counts_as_another_control(version, lag, command):
    with controlled({34503: version}, solar=0, house=2000) as (driver, server, advance):
        server.lag = lag
        for _ in range(2):
            for next_command in (HOLD, command, CHARGE):
                # Powers that follow the house are shown late as well.
                for house in range(1000, 1800, 200):
                    server.house = house
                    run(driver, advance, next_command, 10)
            driver.release({})
            assert server.dispatch == (0, 0)
        run(driver, advance, command, 300)
        assert server.dispatch[0] == 2
        driver.release({})
        assert server.dispatch == (0, 0) and given_back(driver, advance) and server.dispatch == (0, 0)


def test_an_order_is_renewed_while_the_inverter_may_still_show_an_earlier_one():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.swallowed = 1
        driver.apply(CHARGE, {})
        for _ in range(100):
            driver.apply(HOLD, {})
            assert server.left > 100 and server.dispatch == (2, 5)
            advance(5)


@pytest.mark.parametrize('readable', [True, False])
def test_the_inverter_is_released_although_it_does_not_show_the_command_yet(readable):
    with controlled(solar=0, house=2000) as (first, server, advance):
        advance(5)
        server.lag = 60
        first.apply(HOLD, {})
        server.tick(30)
        driver = restarted(first)
        driver.release({})
        assert server.dispatch == (0, 0) and len(server.writes) == 4
        # Whoever starts next still knows that a command shown late is an own one.
        last = restarted(driver)
        if not readable:
            last.limits_held, last.held_settings = None, {}
        for _ in range(0, 120, 5):
            last.apply(CHARGE, {})
            assert server.battery == 4000
            advance(5, reads=False)
            last.read({}, NOW)
        last.client.close()


@pytest.mark.parametrize('swallowed', [1, 2])
@pytest.mark.parametrize('lag', [0, 60])
def test_a_lost_end_is_noticed_and_repeated_until_no_power_is_left(swallowed, lag):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        advance(5)
        server.lag = lag
        driver.apply(CHARGE, {})
        advance(5)
        server.swallowed = swallowed
        # The inverter may still show that it is off, as before the command.
        driver.release({})
        assert server.target == 4000
        for _ in range(0, 80, 5):
            advance(5)
        assert server.dispatch == (0, 0) and server.target == 0
        assert given_back(driver, advance)


def test_an_end_that_can_never_be_checked_is_reported():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[4, 34504] = 4
        for _ in range(0, plugin.OVER_S - 5, 5):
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
            assert len(server.writes) == 2 * (1 + repeats)
            for _ in range(3):
                advance(5)
        # The time counts from the last end 15 s ago, which begins with a command to rest.
        for _ in range(15, plugin.OVER_S - 5, 5):
            advance(5)
            assert not driver.telemetry_status
        for _ in range(4):
            advance(5)
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and driver.limits_held is True
        server.requests.clear()
        for _ in range(60):
            advance(5)
        assert len(server.writes) == 8 and asked(server, 4, 34504) <= 300 // modbus_late.REPEAT_S
        server.frozen = {}
        for _ in range(2):
            advance(modbus_late.REPEAT_S)
        assert not driver.telemetry_status and driver.limits_held is False


def test_power_that_someone_leaves_after_the_release_is_no_reason_to_write_for_long():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, CHARGE, 30)
        driver.release({})
        server.writes.clear()
        for _ in range(40):
            server.holdings[44107] = 300
            advance(10)
        assert len(server.writes) == 2 * modbus_late.TRIES and driver.limits_held is False


def test_another_control_ends_the_notice_of_an_end_that_was_not_shown():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.freeze()
        driver.release({})
        for _ in range(120):
            advance(5)
        assert driver.telemetry_status
        server.frozen = {}
        server.drive(3, 1000)
        advance(modbus_late.REPEAT_S)
        assert not driver.telemetry_status and driver.limits_held is False and server.dispatch == (2, 3)


def test_a_new_command_ends_the_notice_of_an_end_that_was_not_shown():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 30)
        server.freeze()
        driver.release({})
        for _ in range(120):
            advance(5)
        assert driver.telemetry_status
        server.frozen = {}
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5) and not driver.telemetry_status


def test_another_command_gets_its_own_time_after_one_the_inverter_did_not_take():
    with controlled(solar=0, house=0) as (driver, server, advance):
        server.swallowed = 100
        run(driver, advance, HOLD, modbus_late.LATE_S)
        server.swallowed = 0
        advance(5)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_the_measurements_go_on_while_the_end_cannot_be_checked():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.lag = 60
        driver.release({})
        server.errors[4, 34504] = 4
        assert advance(5).discharge == 2000 and not driver.read_diagnostics['failure']
        server.errors.clear()
        assert given_back(driver, advance)


@pytest.mark.parametrize('answer', [5, 6, 10, 11, 'dropped'])
@pytest.mark.parametrize('block', [GENERAL, REALTIME])
def test_a_charge_that_fails_only_for_a_moment_is_sent_again(answer, block):
    with controlled(solar=0) as (driver, server, _):
        driver.client.timeout = .1
        server.errors[block] = answer
        with pytest.raises(OSError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value) and not isinstance(failure.value, GridChargeUnavailable)
        server.errors.clear()
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_command_that_is_never_shown_ends_the_control_and_the_inverter_is_free():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        server.freeze()
        run(driver, advance, HOLD, modbus_late.LATE_S)
        advance(5)
        assert refusal(driver, HOLD) == 'readback_mismatch'
        driver.release({})
        assert server.dispatch == (0, 0)
        # What it shows is no command: nothing tells that the end is not in effect.
        assert given_back(driver, advance)


BLOCKS = [(4, 35000), (4, 34278), (4, 33057), (4, 33133), (4, 33251), (4, 34502), (3, 43391), (3, 43135), (3, 44116),
          (3, 44100), (3, 44111), (4, 34504), (3, 44105)]


@pytest.mark.parametrize('block', [(4, 35000), (4, 33057), (4, 33133), (4, 34502), (3, 44105), (3, 44111)])
def test_a_known_inverter_that_answers_with_zeros_only_pauses_the_control(block):
    with controlled({34503: 3}, solar=0, house=2000) as (driver, server, advance):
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
    kept = {44111: 25, 44112: 8000, 44115: 7}
    with controlled({34503: 3}, kept, solar=0, house=2000) as (driver, server, advance):
        server.zeros[block] = 1
        assert watts(driver.read({}, NOW))['grid'] == 0 and driver.read({}, NOW).soc == 50
        run(driver, advance, HOLD, 120)
        for repeated in range(4):
            server.zeros = dict.fromkeys(BLOCKS, 1)
            run(driver, advance, HOLD, 60)
        assert server.dispatch == (2, 5) and server.battery == 0 and not driver._source_problems
        assert {key: server.holdings[key] for key in kept} == kept


@pytest.mark.parametrize('block', [(4, 35000), (4, 33057), (4, 33133), (4, 34502), (3, 44111)])
def test_zeros_for_longer_are_a_brief_failure_and_never_kept(block):
    with controlled({34503: 3}, solar=0, house=2000) as (driver, server, _):
        server.zeros[block] = 2
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not orders(server)
        driver.connection.sample = None
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5) and server.holdings[44112] == 10000


def test_a_running_order_without_content_is_a_brief_failure():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 60)
        server.zeros[3, 44105] = 2
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


@pytest.mark.parametrize('target,answer', [(GENERAL, 'lost'), (REALTIME, 'lost')] + [
    (target, answer) for target in (GENERAL, REALTIME, (4, 33057), (4, 34504), (3, 44105), (4, 34502))
    for answer in (1, 3, 4, 5, 6, 'dropped')])
def test_a_single_refusal_or_lost_answer_is_tried_again(target, answer):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.client.timeout = .1
        server.errors[target] = answer
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        server.errors.clear()
        # Meanwhile the inverter may wait for its first order.
        advance(5)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


@pytest.mark.parametrize('failure', [socket.gaierror(8, 'name not known'), OSError(errno.EADDRNOTAVAIL, 'no address')])
def test_a_failure_to_connect_of_any_kind_is_a_lost_connection(failure):
    with controlled(solar=0, house=2000) as (driver, server, _):
        with patch.object(modbus_tcp.socket, 'create_connection', side_effect=failure), \
                pytest.raises(OSError) as raised:
            driver.apply(HOLD, {})
        assert brief_device_failure(raised.value) and pauses_control(raised.value)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


@pytest.mark.parametrize('answer', [4, 'dropped'])
def test_the_end_is_sent_even_if_the_state_cannot_be_read(answer):
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.client.timeout = .1
        driver.apply(HOLD, {})
        server.errors[4, 34504] = answer
        with pytest.raises(OSError):
            driver.release({})
        assert server.dispatch == (0, 0)


def test_after_an_end_without_an_answer_the_next_command_starts_anew():
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.client.timeout = .1
        driver.apply(HOLD, {})
        server.errors[GENERAL] = 'lost'
        with pytest.raises(OSError):
            driver.release({})
        server.errors.clear()
        assert server.dispatch == (0, 0)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)


def test_the_measurements_go_on_while_a_command_from_before_a_restart_cannot_be_checked():
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.apply(HOLD, {})
        new = restarted(driver)
        new.held_settings = {}
        assert order(new, HOLD)
        server.errors[4, 34504] = 4
        assert new.read({}, NOW).discharge == 0 and new.limits_held is True
        assert [row['details']['reason'] for row in new.telemetry_status] == ['former_command']
        new.client.close()


def test_a_start_just_before_a_restart_of_home_assistant_may_be_shown_late():
    with controlled(solar=0, house=2000) as (first, server, advance):
        server.lag = 60
        server.errors[REALTIME] = 6
        with pytest.raises(ModbusError):
            first.apply(HOLD, {})
        server.errors.clear()
        advance(5, reads=False)
        driver = restarted(first)
        driver.release({})
        advance(server.lag - 5, reads=False)
        driver.apply(HOLD, {})
        assert server.dispatch == (2, 5)
        driver.client.close()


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
        assert refusal(driver, CHARGE) == 'battery_not_following' and server.dispatch == (0, 0)
        driver.client.close()


def test_a_changing_battery_voltage_does_not_switch_the_control_on_and_off():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        limit = BatteryCommand('limits', 9000, 7800)
        for cycle in range(720):
            # What the battery allows swings around the limit: 8.4 to 9.3 kW.
            server.inputs[33133] = 2800 + cycle % 30 * 10
            driver.apply(limit, {})
            advance(5)
        # Once for the start, then for every renewal.
        assert len(server.writes) <= 2 + 3600 // plugin.RENEW_S


def test_a_power_a_little_below_that_of_the_battery_is_none_right_after_a_block():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        run(driver, advance, HOLD, 60)
        driver.apply(BatteryCommand('limits', 8000, 8000), {})
        assert server.dispatch == (0, 0) and server.battery == -2000


def test_a_changed_pv_limit_is_kept_from_the_next_control_on():
    with controlled({34503: 3}, solar=0, house=2000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.holdings[44112] = 7000
        driver.apply(HOLD, {})
        assert server.holdings[44112] == 7000


def test_a_limit_of_one_direction_says_nothing_about_the_other():
    with controlled({33144: 310}, solar=0, house=2000) as (driver, server, _):
        # 7800 W is none of 9000 W for charging, but one of 9300 W for discharging.
        driver.apply(BatteryCommand('limits', 7800, 7800), {})
        assert server.dispatch == (2, 2)
        driver.apply(BatteryCommand('limits', 7800, 9300), {})
        assert server.dispatch == (0, 0)


def test_a_block_of_discharging_does_not_depend_on_its_power():
    with controlled(solar=0, house=2000) as (driver, server, _):
        driver.apply(BatteryCommand('block_discharge', 9000, 9000), {})
        assert server.dispatch == (2, 5)
