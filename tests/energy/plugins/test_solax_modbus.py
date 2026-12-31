"""SolaX X1- and X3-Hybrid G4: measurements and remote control over a local Modbus TCP emulator."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import solax_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, command_failure_reason,
)

from helpers.common import NOW
from helpers.solax_modbus import IDLE, PASSWORD, REMOTE, X1, X3, signed, solax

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
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]):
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


def test_the_grid_meter_can_be_left_to_another_device():
    with solax(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys) and driver.uses_dispatch_context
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
    ({0x24: 150}, (12000, 4500, 9000)),
    # A full battery reports 0 A for charging.
    ({0x24: 0}, (12000, 9000, 9000)),
    ({0x24: 0, 0x25: 0, 0x26: 0}, (None, 10000, 10000)),
    ({0x24: 500, 0x26: 0x4C08, 0x27: 1}, (85000, 10000, 9000))])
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
        # Five steps of 5 s so far.
        advance(plugin.RENEW_S - 5 * 5 - 5)
        assert sent(server, driver, command) == []
        advance(5)
        assert sent(server, driver, command) == [(4, 2000)] and server.left == plugin.DURATION_S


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
        assert server.mode == 0 and driver.limits_held is False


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


def test_a_mode_the_device_does_not_take_is_reported():
    with controlled() as (driver, server, _):
        server.obeys = False
        assert refusal(driver, HOLD) == 'readback_mismatch'
        assert asked(server, 4, 0x100) == 1 + plugin.CONFIRM_READS
        server.obeys = True
        driver.apply(HOLD, {})
        server.obeys = False
        with pytest.raises(ModbusError) as failure:
            driver.release({})
        assert failure.value.reason == 'readback_mismatch' and driver.limits_held is True
        server.obeys = True
        driver.release({})
        assert server.mode == 0 and driver.limits_held is False


def test_a_battery_that_is_not_connected_is_not_commanded():
    with controlled({0x17: 0}) as (driver, server, _):
        assert refusal(driver, HOLD) == 'telemetry_missing' and not server.writes


def test_a_device_without_power_limits_is_not_commanded():
    with controlled({0x24: 0, 0x25: 0}, {0xBA: 0}) as (driver, server, _):
        assert refusal(driver, HOLD) == 'power_limits_invalid' and not server.writes


def test_the_power_limits_are_those_of_battery_and_inverter():
    with solax({0x25: 500}) as (driver, _):
        assert driver.power_limits({}) == (9000, 10000)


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


def test_a_device_that_does_not_show_its_mode_is_only_read():
    with controlled() as (driver, server, _):
        del server.inputs[0x100]
        with patch.object(server, 'balance'):
            assert refusal(driver, HOLD) == 'remote_control_unsupported' and not server.writes


# Unlocking

def test_the_password_unlocks_the_device_once_for_the_first_command():
    with controlled(LOCKED, unlock_password=str(PASSWORD)) as (driver, server, advance):
        assert advance(5).soc == 50 and sent(server, driver, FREE) == []
        driver.apply(HOLD, {})
        assert [write[:2] for write in server.writes] == [(6, 0), (16, 0x7C)] and server.mode == 7
        # Restarted: locked again, and the remote control is gone.
        server.restart()
        advance(5)
        server.writes.clear()
        driver.apply(HOLD, {})
        assert [write[:2] for write in server.writes] == [(6, 0), (16, 0x7C)] and server.mode == 7


def test_a_refused_password_is_not_tried_again():
    with controlled(LOCKED, unlock_password='4321') as (driver, server, _):
        for _ in range(3):
            assert refusal(driver, HOLD) == 'remote_control_locked'
        assert server.writes == [(6, 0, [4321])] and server.battery == 2500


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


def test_after_a_lost_answer_the_password_may_be_sent_again():
    with controlled(LOCKED, unlock_password='0042') as (driver, server, _):
        server.password = 42
        server.errors[6, 0] = 6
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.errors.clear()
        driver.apply(HOLD, {})
        assert server.mode == 7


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

@pytest.mark.parametrize('mode', [1, 4, 7])
def test_a_battery_another_control_drives_is_not_commanded(mode):
    with controlled() as (driver, server, _):
        server.drive(mode)
        for command in (HOLD, CHARGE):
            assert refusal(driver, command) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.mode == mode


def test_another_control_is_noticed_with_the_next_renewal_and_not_ended():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.drive(3)
        advance(plugin.RENEW_S)
        server.writes.clear()
        assert refusal(driver, HOLD) == 'forcible_foreign'
        driver.release({})
        assert not server.writes and server.mode == 3


def test_a_power_that_follows_the_house_does_not_put_the_check_for_another_control_off():
    with controlled(solar=0, house=500) as (driver, server, advance):
        for second in range(0, plugin.RENEW_S, 5):
            server.house = 500 + 20 * second
            driver.apply(LITTLE_DISCHARGE, {})
            advance(5)
        server.drive(3)
        assert refusal(driver, LITTLE_DISCHARGE) == 'forcible_foreign' and server.mode == 3


@pytest.mark.parametrize('held', [True, None])
@pytest.mark.parametrize('mode', [4, 6, 7])
def test_what_is_left_from_before_a_restart_is_ended_or_taken_over(held, mode):
    for command in (None, FREE, HOLD):
        with controlled() as (driver, server, _):
            driver.limits_held = held
            server.drive(mode)
            if command is None:
                driver.release({})
            else:
                driver.apply(command, {})
            assert server.mode == (7 if command is HOLD else 0) and driver.limits_held is (command is HOLD)


def test_the_release_works_with_the_control_switched_off_and_writes_only_once():
    with solax() as (driver, server):
        driver.limits_held = True
        server.drive(7)
        driver.release({})
        driver.release({})
        assert modes(server) == [(0, 0)] and server.mode == 0 and driver.limits_held is False


def test_a_mode_that_has_ended_already_is_not_ended_again():
    with solax() as (driver, server):
        driver.limits_held = True
        driver.release({})
        assert not server.writes and driver.limits_held is False


# Effect

@pytest.mark.parametrize('command,forced,kind', [
    (HOLD, -2000, 'excess'), (REST, 2000, 'excess'), (REST, -2000, 'excess'),
    (LITTLE_DISCHARGE, 1500, 'opposite'), (LITTLE_DISCHARGE, -2500, 'excess'),
    (CHARGE, -4000, 'opposite'), (CHARGE, 9000, 'excess')])
def test_a_battery_that_does_not_follow_ends_the_control(command, forced, kind):
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        advance(5)
        # Limited powers follow the grid power, which is the same whatever the battery does.
        run(driver, advance, command, plugin.PATIENCE_S[kind])
        server.writes.clear()
        assert refusal(driver, command) == 'battery_not_following'
        assert modes(server) == [(0, 0)] and server.mode == 0 and driver.limits_held is False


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
        driver.apply(CHARGE, {})
        advance(5)
        server.drive(0)
        advance(5)
        # Discharging instead of charging is noticed before the next renewal.
        run(driver, advance, CHARGE, plugin.PATIENCE_S['opposite'])
        server.writes.clear()
        driver.apply(CHARGE, {})
        assert modes(server) == [(4, 4000)] and server.battery == 4000
        advance(5)
        driver.apply(CHARGE, {})
        # Another control that has taken over is named as such.
        server.drive(3)
        advance(5)
        run(driver, advance, CHARGE, plugin.PATIENCE_S['opposite'])
        assert refusal(driver, CHARGE) == 'forcible_foreign' and server.mode == 3


def test_each_kind_of_deviation_has_its_own_time():
    with controlled(solar=0, house=2000) as (driver, server, advance):
        driver.apply(LITTLE_DISCHARGE, {})
        for forced, kind in ((-2500, 'excess'), (1500, 'opposite')) * 5:
            server.forced = forced
            run(driver, advance, LITTLE_DISCHARGE, plugin.PATIENCE_S[kind] - 5)
        assert server.mode == 4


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


def test_a_sleeping_device_that_does_not_charge_is_no_failure_of_the_control():
    with controlled({0x09: IDLE}, solar=0) as (driver, server, advance):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        # The device shows no mode, so nothing is left to end.
        assert modes(server) == [(4, 4000)] and driver.limits_held is False
        driver.apply(HOLD, {})
        driver.release({})
        assert len(server.writes) == 1


def test_a_device_that_falls_asleep_during_a_charge_is_not_left_with_it():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.inputs[0x09] = IDLE
        advance(5)
        # It does not take the end either, but it may still have the command when it wakes up.
        assert sent(server, driver, HOLD) == [(0, 0)] and driver.limits_held is True
        assert sent(server, driver, HOLD) == []
        server.inputs[0x09] = 2
        advance(5)
        assert sent(server, driver, FREE) == [(0, 0)] and server.mode == 0 and driver.limits_held is False


def test_the_run_mode_of_the_remote_control_is_no_other_control():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(FREE, {})
        server.inputs[0x09] = REMOTE
        assert sent(server, driver, HOLD) == [(7, 0)]
