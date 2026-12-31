"""Solis hybrid inverters: measurements and remote dispatch over a local Modbus TCP emulator."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins import solis_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device, modbus_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure,
)

from helpers.common import NOW
from helpers.solis_modbus import S5, S6, solis, signed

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
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]):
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


# Reading

@pytest.mark.parametrize('kind', [S5, S6, 0x2073, 0x2181])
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


def test_one_cycle_takes_three_requests_and_none_asks_for_many_registers():
    with controlled() as (driver, server, advance):
        driver.read({}, NOW)
        server.requests.clear()
        advance(5)
        assert server.requests == [(4, 33057, 24), (4, 33133, 18), (4, 33251, 14)]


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


def test_the_grid_meter_can_be_left_to_another_device():
    with solis(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys) and driver.uses_dispatch_context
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
    ({}, (9000, 9000)), ({33143: 150}, (4500, 9000)),
    # A full battery reports 0 A for charging.
    ({33143: 0}, (9000, 9000)), ({33143: 0, 33144: 0}, (10000, 10000)), ({33143: 500}, (10000, 9000))])
def test_the_setup_takes_the_powers_from_the_device_but_no_size(inputs, expected):
    with solis(inputs, solar=0, house=0) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(None, *expected, hybrid=True, grid_meter=True)
        assert not server.writes and not driver.client.connected
    with solis({**inputs, 33251: 0}, solar=0, house=0) as (driver, _):
        assert driver.nameplate().grid_meter is None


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
        # Four steps of 5 s so far.
        advance(plugin.RENEW_S - 4 * 5 - 5)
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
        server.writes.clear()
        driver.release({})
        assert not server.writes and driver.limits_held is False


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


def test_an_acknowledged_command_without_effect_is_noticed():
    with controlled(solar=0) as (driver, server, _):
        server.obeys = False
        assert refusal(driver, HOLD) == 'readback_mismatch'
        assert asked(server, 3, 44105) == plugin.CONFIRM_READS
        server.obeys = True
        driver.apply(HOLD, {})
        server.obeys = False
        assert refusal(driver, CHARGE) == 'readback_mismatch'
        with pytest.raises(ModbusError) as failure:
            driver.release({})
        assert failure.value.reason == 'readback_mismatch' and driver.limits_held is True
        server.obeys = True
        driver.release({})
        assert server.dispatch == (0, 0) and driver.limits_held is False


@pytest.mark.parametrize('register,word', [(44106, 1), (44107, 1), (44108, 0x0411), (44108, 0x0821), (44108, 0x0422)])
def test_every_value_of_a_command_is_read_back(register, word):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(LITTLE_DISCHARGE, {})
        write = server.write

        def another(function, address, words):
            write(function, address, words)
            server.holdings[register] = word
        with patch.object(server, 'write', another):
            advance(plugin.RENEW_S)
            assert refusal(driver, LITTLE_DISCHARGE) == 'readback_mismatch'


def test_a_switch_that_is_not_used_may_have_any_value():
    with controlled(holdings={44108: 0x5148}, solar=0) as (driver, server, _):
        assert len(sent(server, driver, HOLD)) == 1 and server.holdings[44108] == 0x5969


@pytest.mark.parametrize('command,version,state,accepted', [
    (REST, 1, 2, True), (REST, 1, 1, True), (REST, 2, 0x0102, True), (REST, 2, 0x0101, True), (REST, 2, 0x0502, False),
    (REST, 2, 0, False), (REST, 2, 3, False), (CHARGE, 1, 1, False), (CHARGE, 2, 0x0101, False)])
def test_only_a_resting_battery_may_show_as_the_default_state(command, version, state, accepted):
    with controlled({34503: version}) as (driver, server, _):
        balance = server.balance

        def another():
            balance()
            if server.ordered:
                server.inputs[34504] = state
        with patch.object(server, 'balance', another):
            if accepted:
                driver.apply(command, {})
            else:
                assert refusal(driver, command) == 'readback_mismatch'


def test_a_battery_that_reports_no_state_is_not_commanded():
    with controlled({33139: 0}) as (driver, server, _):
        assert refusal(driver, HOLD) == 'telemetry_missing' and not server.writes


def test_a_device_without_power_limits_is_not_commanded():
    with controlled({33143: 0, 33144: 0, 33067: 0}) as (driver, server, _):
        assert refusal(driver, HOLD) == 'power_limits_invalid' and not server.writes


def test_the_power_limits_are_those_of_battery_and_inverter():
    with solis({33144: 500}) as (driver, _):
        assert driver.power_limits({}) == (9000, 10000)


# Which devices are controlled

@pytest.mark.parametrize('inputs,holdings', [
    ({34502: 0}, {}), ({34502: 0xAA54}, {}), ({34503: 0}, {}), ({35000: 0x2073}, {}), ({35000: 0x2080}, {}),
    ({}, {43391: 1})])
def test_without_remote_dispatch_and_in_a_parallel_system_a_device_is_only_read(inputs, holdings):
    with controlled(inputs, holdings) as (driver, server, advance):
        assert sent(server, driver, FREE) == []
        for _ in range(2):
            assert refusal(driver, HOLD) == 'remote_control_unsupported'
        assert not server.writes and advance(5).soc == 50 and driver.limits_held is False


def test_a_device_that_refuses_the_registers_of_the_remote_dispatch_is_only_read():
    with controlled() as (driver, server, _):
        server.errors[4, 34502] = 2
        assert refusal(driver, HOLD) == 'remote_control_unsupported' and not server.writes


def test_the_remote_dispatch_is_looked_for_once_per_device():
    with controlled(solar=0) as (driver, server, advance):
        for command in (HOLD, REST, CHARGE):
            driver.apply(command, {})
        assert asked(server, 4, 34502) == asked(server, 3, 43391) == 1
        # Another firmware may answer after a while.
        driver.client.close()
        server.inputs[34502] = 0
        advance(modbus_device.IDENTITY_RECHECK_S)
        assert refusal(driver, HOLD) == 'remote_control_unsupported'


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
def test_another_control_is_noticed_within_a_minute_and_not_ended(version, other):
    with controlled({34503: version}, solar=0, house=500) as (driver, server, advance):
        # A power that follows the house does not put the check off.
        for second in range(0, plugin.RENEW_S, 5):
            server.house = 500 + 20 * second
            driver.apply(LITTLE_DISCHARGE, {})
            advance(5)
        other(server)
        server.balance()
        advance(0)
        server.writes.clear()
        assert refusal(driver, LITTLE_DISCHARGE) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.dispatch[0] in (2, 3)


def test_a_schedule_that_runs_is_not_ended_by_the_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.holdings[44116] = 1
        advance(5)
        server.writes.clear()
        driver.release({})
        assert not server.writes and server.dispatch[0] == 3 and driver.limits_held is False


@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('held', [True, None])
def test_what_is_left_from_before_a_restart_is_ended_or_taken_over(version, held):
    for command in (None, FREE, HOLD):
        with controlled({34503: version}, solar=0, house=2000) as (driver, server, _):
            driver.limits_held = held
            server.drive(2, 3000)
            if command is None:
                driver.release({})
            else:
                driver.apply(command, {})
            assert server.battery == (0 if command is HOLD else -2000) and driver.limits_held is (command is HOLD)


def test_the_release_works_with_the_control_switched_off_and_writes_only_once():
    with solis() as (driver, server):
        driver.limits_held = True
        server.drive(5)
        driver.release({})
        driver.release({})
        assert len(server.writes) == 2 and server.dispatch == (0, 0) and driver.limits_held is False


# Effect

@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('command,forced,kind', [
    (HOLD, -2000, 'excess'), (REST, 2000, 'excess'), (REST, -2000, 'excess'),
    (LITTLE_DISCHARGE, 1500, 'opposite'), (LITTLE_DISCHARGE, -2500, 'excess'),
    (CHARGE, -4000, 'opposite'), (CHARGE, 9000, 'excess')])
def test_a_battery_that_does_not_follow_ends_the_control(version, command, forced, kind):
    with controlled({34503: version}, solar=0, house=2000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        advance(5)
        run(driver, advance, command, plugin.PATIENCE_S[kind])
        server.writes.clear()
        assert refusal(driver, command) == 'battery_not_following'
        assert len(server.writes) == 2 and server.dispatch == (0, 0) and driver.limits_held is False


@pytest.mark.parametrize('command', [BatteryCommand('grid_charge', 500), BatteryCommand('limits', 9000, 500)])
@pytest.mark.parametrize('change', [0, 200, -150])
def test_ten_times_the_power_is_noticed_with_the_second_reading(command, change):
    with controlled(solar=0, house=400) as (driver, server, advance):
        server.factor = 10
        driver.read({}, NOW)
        driver.apply(command, {})
        # A new command after the first reading does not start over.
        server.house += change
        advance(5)
        assert abs(server.battery) >= 2500
        driver.apply(command, {})
        advance(5)
        assert refusal(driver, command) == 'battery_not_following'
        assert server.dispatch == (0, 0) and server.battery == -server.house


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
        driver.apply(CHARGE, {})
        advance(5)
        server.restart()
        advance(5)
        # Discharging instead of charging is noticed before the next renewal.
        run(driver, advance, CHARGE, plugin.PATIENCE_S['opposite'])
        server.writes.clear()
        driver.apply(CHARGE, {})
        assert len(server.writes) == 2 and server.battery == 4000
        advance(5)
        driver.apply(CHARGE, {})
        # Another control that has taken over is named as such.
        server.drive(2, -500)
        advance(5)
        run(driver, advance, CHARGE, plugin.PATIENCE_S['opposite'])
        assert refusal(driver, CHARGE) == 'forcible_foreign' and server.battery == -500


def test_each_kind_of_deviation_has_its_own_time():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(LITTLE_DISCHARGE, {})
        for forced, kind in ((-2500, 'excess'), (1500, 'opposite')) * 5:
            server.forced = forced
            run(driver, advance, LITTLE_DISCHARGE, plugin.PATIENCE_S[kind] - 5)
        assert server.dispatch == (2, 2)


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


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled({33139: 95}, solar=0) as (driver, server, advance):
        server.forced = 0
        run(driver, advance, CHARGE, 600)
        assert server.dispatch == (2, 2)
