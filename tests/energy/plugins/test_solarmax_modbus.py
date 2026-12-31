"""SolarMax MAX.STORAGE: measurements, resting and releasing over a local Modbus TCP emulator."""
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import solarmax_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure,
)

from helpers.common import NOW
from helpers.solarmax_modbus import LIFE_SIGN, SETPOINT, restarted, solarmax

FREE, REST = BatteryCommand('limits', 8000, 8000), BatteryCommand('limits')
HOLD = BatteryCommand('block_discharge', 8000, 0)
SECOND = [(LIFE_SIGN, plugin.LIFE[1])]
FIRST = [(SETPOINT, 0), (SETPOINT + 1, 0), (LIFE_SIGN, plugin.LIFE[0])]
FREED = [(LIFE_SIGN, 0)]
CONTROL = {'remote_control': True, 'battery_max_charge_w': 8000, 'battery_max_discharge_w': 8000}


def needing(watts, command=HOLD):
    """The command with what the house needs beyond its PV power."""
    return BatteryCommand(command.mode, command.charge_w, command.discharge_w, net_demand_w=watts)


@contextmanager
def controlled(**options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with solarmax(**{**CONTROL, **options}) as (driver, server):
        rig = SimpleNamespace(driver=driver, server=server)

        def send(command):
            server.writes.clear()
            rig.driver.apply(command, {})
            return list(server.writes)

        def release():
            server.writes.clear()
            rig.driver.release({})
            return list(server.writes)

        def wait(seconds, command=None, step=10):
            """Let time pass with a reading every ``step`` seconds, and the command again."""
            for _ in range(max(1, round(seconds / step))):
                now[0] += step
                server.tick(step)
                rig.driver.read({}, NOW)
                if command is not None:
                    rig.driver.apply(command, {})

        def restart(**changed):
            rig.driver = restarted(server, rig.driver, **{**CONTROL, **changed})
            return rig.driver

        rig.send, rig.release, rig.wait, rig.restart = send, release, wait, restart
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]):
            yield rig
        rig.driver.close()


# Settings

@pytest.mark.parametrize('field', ['battery_max_charge_w', 'battery_max_discharge_w'])
def test_the_control_needs_the_powers_of_the_battery(field):
    def built(value, control=True):
        return BATTERY_DRIVERS['solarmax_modbus'](None, {**CONTROL, 'host': 'solarmax.local',
                                                         'remote_control': control, field: value})
    assert built(100) and built(20000) and built(None, False).power_limits({}) is None
    for wrong in (None, '', 0, 99, 20001):
        with pytest.raises(PluginParameterError) as failure:
            built(wrong)
        assert failure.value.parameter == field


def test_without_control_nothing_is_offered_or_written():
    with solarmax(need=600) as (driver, server):
        defaults = {field.key: field.default for field in driver.configuration}
        assert not defaults['remote_control']
        assert driver.read({}, NOW).discharge == 600 and driver.power_limits({}) is None
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        driver.release({})
        assert not server.writes


# Reading

@pytest.mark.parametrize('need,charge,discharge,grid', [
    (900, 0, 900, 0), (-800, 800, 0, 0), (9500, 0, 8000, 1500), (-9500, 8000, 0, -1500)])
def test_the_powers_have_the_low_word_first_and_the_common_signs(need, charge, discharge, grid):
    with solarmax(need=need, solar=70000, other=2000, soc=63) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (63, charge, discharge)
        measured = {key: item.value for key, item in value.measurements.items()}
        # The PV power of another inverter is part of the house, but not of this device.
        assert measured == {'solar': 70000, 'inverter_ac': 70000 + discharge - charge, 'grid': grid,
                            'house_total': need + 72000}
        assert {item.sample for item in value.measurements.values()} == {NOW}
        assert not driver._source_problems and value.soc_sample == value.charge_sample == NOW
        # The device names no state of the mains.
        assert value.power_supply is None


def test_without_the_grid_meter_no_grid_power_is_reported():
    with solarmax(need=900, grid_meter_enabled=False) as (driver, _):
        assert set(driver.read({}, NOW).measurements) == {'solar', 'inverter_ac'}


@pytest.mark.parametrize('change,missing', [
    ({'soc': 101}, {'battery_soc'}), ({'capacity': 0}, {'battery_soc'}),
    ({'forced': 200000}, {'battery_charge', 'battery_discharge', 'inverter_ac', 'grid'}),
    ({'solar': -5, 'need': 5}, {'solar'}), ({'need': -100}, {'house_total'})])
def test_an_impossible_value_is_missing_and_named(change, missing):
    with solarmax() as (driver, server):
        vars(server).update(change)
        value = driver.read({}, NOW)
        assert set(driver._source_problems) == missing
        assert (value.soc is None) == ('battery_soc' in missing) == (value.soc_sample is None)
        assert (value.charge is None) == ('battery_charge' in missing) == (value.discharge_sample is None)
        vars(server).update(soc=50, capacity=12, forced=None, solar=0, need=0)
        driver.read({}, NOW)
        assert not driver._source_problems


@pytest.mark.parametrize('register', [102, 110])
def test_an_answer_of_zeros_is_a_brief_failure(register):
    with solarmax(need=100) as (driver, server):
        server.stale[register] = 1
        with pytest.raises(DeviceReadError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)
        assert driver.read({}, NOW).discharge == 100


@pytest.mark.parametrize('change', [{'firmware': 99}, {'firmware': 1000}, {'state': 4}, {'rated': 999},
                                    {'rated': 30001}, {'errors': {102: 2}}])
def test_another_device_is_not_read(change):
    with solarmax() as (driver, server):
        vars(server).update(change)
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


def test_a_device_that_does_not_answer_is_not_taken_for_another_one():
    with solarmax() as (driver, server):
        server.errors[102] = 6
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)


def test_the_storage_says_its_size_but_not_the_powers_of_its_battery():
    with solarmax(need=9000) as (driver, server):
        plate = driver.nameplate()
        assert (plate.capacity_wh, plate.hybrid, plate.grid_meter) == (12000, True, True)
        assert plate.charge_w is None and plate.discharge_w is None
        # Without any grid power it is not known whether a meter is there.
        server.capacity = server.need = 0
        plate = driver.nameplate()
        assert plate.capacity_wh is None and plate.grid_meter is None


# Resting and releasing

def test_the_storage_rests_only_with_a_life_sign_that_changes_and_then_regulates_itself_again():
    with controlled(need=600) as rig:
        assert not rig.send(FREE) and rig.driver.power_limits({}) == (8000, 8000)
        assert rig.send(HOLD) == FIRST and rig.server.battery == 0 and rig.driver.limits_held
        assert rig.send(HOLD) == SECOND and rig.send(HOLD) == FIRST[-1:]
        rig.wait(900, HOLD)
        assert rig.server.battery == 0 and len(rig.server.writes) == 91
        assert rig.send(FREE) == FREED and rig.server.battery == 600 and rig.driver.limits_held is False
        rig.wait(900, FREE)
        assert rig.server.writes == FREED


@pytest.mark.parametrize('empty', [0, 2])
def test_a_power_left_by_another_control_never_takes_effect(empty):
    with controlled(need=300, settings=(7000, 7001, 0)) as rig:
        assert not rig.send(FREE)
        # Also when the storage has answered with zeros only.
        rig.server.stale[SETPOINT] = empty
        rig.server.refused[SETPOINT] = 'lost'
        with pytest.raises(ModbusError):
            rig.send(HOLD)
        assert rig.server.battery == 300
        rig.server.refused.clear()
        assert rig.send(HOLD) == FIRST and rig.server.battery == 0


@pytest.mark.parametrize('command,need,free', [
    (HOLD, -1000, True), (HOLD, 1000, False), (HOLD, None, False),
    # From a rest only with a clear surplus or demand.
    (HOLD, -200, False), (HOLD, -201, True), (BatteryCommand('block_discharge', 8000, 8000), 1000, False),
    (BatteryCommand('limits', 0, 8000), 1000, True), (BatteryCommand('limits', 0, 8000), -1000, False),
    (BatteryCommand('limits', 0, 8000), 200, False),
    # A limit in between holds as long as the storage would not exceed it.
    (BatteryCommand('limits', 8000, 700), 800, True), (BatteryCommand('limits', 8000, 700), 801, False),
    (BatteryCommand('limits', 700, 8000), -800, True), (BatteryCommand('limits', 700, 8000), -801, False),
    (BatteryCommand('limits', 7900, 7900), -9000, True), (BatteryCommand('limits', 7899, 7899), -9000, False),
    (BatteryCommand('limits', 7900, 7900), None, True), (BatteryCommand('limits', 7899, 8000), None, False),
    (REST, 1000, False), (REST, -1000, False), (REST, 0, False)])
def test_a_limit_becomes_the_state_that_stays_within_it(command, need, free):
    with controlled() as rig:
        rig.send(REST)
        assert rig.send(needing(need, command)) == (FREED if free else SECOND)


def test_a_storage_that_regulates_itself_goes_on_until_it_would_break_the_limit():
    with controlled() as rig:
        assert not rig.send(needing(-1)) and rig.send(needing(0)) == FIRST


def test_a_rest_starts_at_once_but_ends_at_most_every_two_minutes():
    with controlled() as rig:
        rig.send(HOLD)
        assert rig.send(needing(-1000)) == FREED and rig.send(needing(500)) == FIRST
        rig.wait(plugin.CHANGE_S - 10, needing(-1000, BatteryCommand('block_discharge', 8000, 8000)))
        assert FREED[0] not in rig.server.writes
        rig.wait(10, needing(-1000))
        assert rig.server.writes[-1:] == FREED


@pytest.mark.parametrize('command', [FREE, needing(500, BatteryCommand('limits', 0, 8000))])
def test_a_battery_that_may_discharge_freely_never_waits_for_the_end_of_its_rest(command):
    with controlled(need=500) as rig:
        for _ in range(3):
            rig.send(HOLD)
            # The control counts on this power as soon as the command has returned.
            assert rig.send(command) == FREED and rig.server.battery == 500


def test_a_rest_after_a_long_time_without_one_ends_at_once():
    with controlled() as rig:
        rig.wait(300, FREE)
        assert rig.send(HOLD) == FIRST and rig.send(needing(-1000)) == FREED


def test_a_planned_charge_from_the_grid_is_refused_without_a_request():
    with controlled() as rig:
        assert rig.driver.features.grid_charge and not rig.driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            rig.send(BatteryCommand('grid_charge', 1500))
        assert not rig.server.requests


@pytest.mark.parametrize('state,brief', [(0, True), (2, False), (3, False)])
def test_a_storage_with_a_warning_or_a_fault_gets_no_command_but_is_released(state, brief):
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.state = state
        rig.driver.read({}, NOW)
        for command in (HOLD, FREE):
            with pytest.raises(ModbusError) as failure:
                rig.send(command)
            assert brief_device_failure(failure.value) is brief and not rig.server.writes
            assert brief or failure.value.reason == 'telemetry_missing'
        assert rig.release() == FREED


# Connectivity+

@pytest.mark.parametrize('error', [None, 2])
def test_without_connectivity_plus_the_storage_is_read_but_never_commanded(error):
    with controlled(unlocked=False, need=600) as rig:
        rig.server.errors[plugin.FREQUENCY] = error
        for attempt in range(plugin.DOUBTS + 1):
            assert rig.driver.read({}, NOW).discharge == 600
            with pytest.raises(ModbusError) as failure:
                rig.send(HOLD)
            assert brief_device_failure(failure.value) is (attempt < plugin.DOUBTS - 1)
        assert failure.value.reason == 'remote_block_unreadable' and not rig.server.writes


def test_connectivity_plus_is_asked_for_once_and_a_power_cut_does_not_take_it_away():
    with controlled() as rig:
        rig.server.stale[plugin.FREQUENCY] = plugin.DOUBTS - 1
        for _ in range(plugin.DOUBTS - 1):
            with pytest.raises(DeviceReadError):
                rig.send(HOLD)
        assert rig.send(HOLD) == FIRST
        rig.server.unlocked = False
        assert rig.send(HOLD) == SECOND


def test_another_device_gets_no_command_and_has_to_show_connectivity_plus_itself():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.settings[LIFE_SIGN] = rig.server.settings[SETPOINT] = 0
        rig.server.unlocked, rig.driver.connection.identified = False, None
        with pytest.raises(DeviceReadError):
            rig.send(HOLD)
        rig.server.rated = 0
        for action in (lambda: rig.send(HOLD), rig.release):
            rig.driver.connection.identified = None
            with pytest.raises(ModbusError) as failure:
                action()
            assert failure.value.reason == 'device_identity' and not rig.server.writes and rig.driver.limits_held


# Another control

@pytest.mark.parametrize('settings', [(0, 0, 1), (7000, 0, 31000), (0, 0, plugin.LIFE[0]),
                                      (500, 0, plugin.LIFE[0]), (0, 500, plugin.LIFE[1])])
@pytest.mark.parametrize('held', [False, None])
def test_a_storage_driven_by_another_control_is_left_alone(settings, held):
    with controlled(settings=settings) as rig:
        rig.driver.limits_held = held
        # Without a mark of this plugin its own life sign is that of another Home Assistant.
        foreign = held is False or settings[:2] != (0, 0) or settings[2] not in plugin.LIFE
        for command in (FREE, HOLD) if foreign else ():
            with pytest.raises(ModbusError) as failure:
                rig.send(command)
            assert failure.value.reason == 'forcible_foreign'
        assert rig.release() == ([] if foreign else FREED)
        assert rig.driver.limits_held is False


@pytest.mark.parametrize('register,value', [(LIFE_SIGN, 7), (SETPOINT, 700), (SETPOINT + 1, 65535)])
@pytest.mark.parametrize('command', [HOLD, FREE])
def test_another_control_is_noticed_during_a_rest(register, value, command):
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(register, value)
        with pytest.raises(ModbusError) as failure:
            rig.send(command)
        assert failure.value.reason == 'forcible_foreign'
        assert not rig.release() and not rig.server.writes and rig.driver.limits_held is False


def test_a_storage_taken_over_is_not_touched_by_the_release_either():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(LIFE_SIGN, 7)
        with pytest.raises(ModbusError):
            rig.send(HOLD)
        # Between two life signs of the other control nothing tells that it is there.
        rig.server.set(LIFE_SIGN, 0)
        rig.server.requests.clear()
        assert not rig.release() and not rig.server.requests and rig.driver.limits_held is False


@pytest.mark.parametrize('command', [HOLD, FREE])
def test_another_control_is_noticed_behind_an_empty_answer(command):
    with controlled(settings=(0, 0, 500)) as rig:
        rig.driver.limits_held = command is FREE
        rig.server.stale[SETPOINT] = 1
        with pytest.raises(ModbusError) as failure:
            rig.send(command)
        assert failure.value.reason == 'forcible_foreign' and not rig.server.writes


@pytest.mark.parametrize('empty', [0, 1])
def test_a_release_leaves_a_storage_alone_that_was_taken_over_since_the_last_command(empty):
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(LIFE_SIGN, 7)
        rig.server.stale[SETPOINT] = empty
        assert not rig.release() and rig.driver.limits_held is False


# Lost, refused and ignored commands

@pytest.mark.parametrize('fault', ['lost', 'landed', 'ignored', 6])
def test_a_command_without_a_confirmation_is_sent_again(fault):
    with controlled(need=300) as rig:
        for action in (lambda: rig.send(HOLD), rig.release):
            rig.server.refused[LIFE_SIGN] = fault
            with pytest.raises(ModbusError) as failure:
                action()
            assert brief_device_failure(failure.value) and rig.driver.limits_held
            rig.server.refused.clear()
            action()
        assert rig.server.battery == 300 and rig.driver.limits_held is False


@pytest.mark.parametrize('end', [lambda rig: rig.send(FREE), lambda rig: rig.release()])
@pytest.mark.parametrize('restart', [False, True])
def test_a_refused_end_comes_by_itself_and_is_no_other_control(end, restart):
    with controlled(need=300) as rig:
        rig.send(HOLD)
        rig.server.refused[LIFE_SIGN] = 4
        assert not end(rig) and rig.server.battery == 0 and rig.driver.limits_held
        if restart:
            rig.restart()
        rig.wait(70, FREE)
        assert rig.server.battery == 300 and rig.driver.limits_held is False


def notices(rig):
    return [notice['details']['reason'] for notice in rig.driver.telemetry_status]


@pytest.mark.parametrize('command', [FREE, None])
def test_an_end_that_is_refused_and_does_not_come_by_itself_is_reported(command):
    with controlled(need=300, patience=600) as rig:
        rig.send(HOLD)
        rig.server.refused[LIFE_SIGN] = 4
        rig.release() if command is None else rig.send(command)
        rig.wait(plugin.LAPSED_S - 10, command)
        assert not notices(rig)
        rig.wait(20, command)
        assert notices(rig) == ['settings_unconfirmed'] and rig.driver.limits_held
        # Without a command only the measurements go on: they clear the mark once the storage has ended the rest.
        rig.wait(600, command)
        assert not notices(rig) and rig.driver.limits_held is False and rig.server.battery == 300


def test_a_storage_that_is_to_rest_again_has_nothing_left_to_end():
    with controlled(patience=600) as rig:
        rig.send(HOLD)
        rig.server.refused[LIFE_SIGN] = 4
        rig.send(FREE)
        rig.server.refused.clear()
        rig.wait(200, HOLD)
        assert not notices(rig)


def test_a_release_that_cannot_be_read_back_does_not_end_the_measurements():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.refused[LIFE_SIGN] = 4
        rig.release()
        rig.server.errors[SETPOINT] = 4
        rig.wait(20)
        assert rig.driver.read_diagnostics['failure'] is None and rig.driver.limits_held
        rig.server.errors.clear()
        # Another control may have started meanwhile.
        rig.server.set(LIFE_SIGN, 9)
        rig.wait(10)
        assert rig.driver.limits_held is False and rig.server.settings[LIFE_SIGN] == 9


@pytest.mark.parametrize('end', [lambda rig: rig.send(FREE), lambda rig: rig.release()])
def test_a_rest_ends_even_if_the_storage_has_answered_with_zeros_only(end):
    with controlled(need=300) as rig:
        rig.send(HOLD)
        rig.server.stale[SETPOINT] = 2
        assert end(rig) == FREED and rig.server.battery == 300


def test_an_answer_of_zeros_does_not_repeat_a_life_sign():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.stale[SETPOINT] = 2
        assert rig.send(HOLD)[-1:] == SECOND


def test_an_unanswered_life_sign_still_counts_as_own():
    with controlled() as rig:
        rig.server.refused[LIFE_SIGN] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(HOLD)
        rig.server.refused.clear()
        assert rig.send(HOLD) == SECOND


def test_a_refused_life_sign_ends_the_control():
    with controlled() as rig:
        rig.server.refused[LIFE_SIGN] = 4
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert not brief_device_failure(failure.value)


@pytest.mark.parametrize('cycles,cycle,reported', [
    # The cycle of the control takes 2.6 to 11 s.
    ([11], 3, True), ([5, 11], 10, True), ([5, 5, 11], None, False), ([2.6, 8, 10], None, False)])
def test_a_storage_that_waits_too_briefly_for_the_next_life_sign_is_reported(cycles, cycle, reported):
    with controlled(need=600, patience=10) as rig:
        rig.send(HOLD)
        done = 0
        with pytest.raises(ModbusError) if reported else nullcontext() as failure:
            for seconds in cycles * 40:
                rig.wait(1, HOLD, step=seconds)
                done += 1
        assert done == (cycle - 1 if reported else 40 * len(cycles))
        if reported:
            assert failure.value.reason == 'readback_mismatch' and rig.server.settings[LIFE_SIGN] == 0
            with pytest.raises(ModbusError):
                rig.wait(1, HOLD, step=11)
            rig.release()
            assert rig.send(HOLD)


def test_a_life_sign_that_came_too_late_does_not_write_the_power_again():
    with controlled(need=600, patience=10) as rig:
        rig.send(HOLD)
        for seconds in [5, 5, 11] * 20:
            rig.wait(1, HOLD, step=seconds)
        assert rig.server.battery == 0 and [value for _, value in rig.server.writes[:2]] == [0, 0]
        assert {register for register, _ in rig.server.writes[2:]} == {LIFE_SIGN}
        # Unless something else has set one in the meantime.
        rig.server.tick(11)
        rig.server.set(SETPOINT + 1, 700)
        assert rig.send(HOLD)[:2] == FIRST[:2]
        # That also counts for a rest that only goes on because it may not end yet.
        rig.wait(5, HOLD)
        assert rig.send(needing(-1000)) == FREED and rig.send(needing(500))[:2] == FIRST[:2]
        rig.server.tick(11)
        rig.server.set(SETPOINT + 1, 700)
        assert rig.send(needing(-1000))[:2] == FIRST[:2]


def test_a_rest_that_was_ended_on_purpose_does_not_count_against_the_storage():
    with controlled() as rig:
        for _ in range(20):
            for command in (HOLD, FREE):
                assert rig.send(command)


def test_neither_a_pause_of_home_assistant_nor_empty_answers_count_against_the_storage():
    with controlled() as rig:
        rig.send(HOLD)
        for _ in range(8):
            rig.wait(70, HOLD, step=70)
        for _ in range(20):
            rig.server.stale[SETPOINT] = 1
            rig.wait(10, HOLD)
        assert rig.server.battery == 0


@pytest.mark.parametrize('power,reported', [(301, True), (-301, True), (300, False), (-300, False)])
def test_a_battery_that_does_not_rest_is_reported(power, reported):
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.forced = power
        rig.wait(plugin.EFFECT_S, HOLD)
        if not reported:
            rig.wait(600, HOLD)
            return
        with pytest.raises(ModbusError) as failure:
            rig.wait(10, HOLD)
        assert failure.value.reason == 'readback_mismatch'
        # After a release the storage gets its time again.
        rig.release()
        rig.wait(600)
        assert rig.send(HOLD)


def test_the_end_of_a_rest_does_not_fail_because_the_battery_does_not_rest():
    with controlled(need=600) as rig:
        rig.send(HOLD)
        rig.server.forced = 1000
        rig.wait(plugin.EFFECT_S + 60)
        assert rig.send(FREE) == FREED


def test_a_value_that_is_missing_once_does_not_hide_a_battery_that_does_not_rest():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        with pytest.raises(ModbusError) as failure:
            for turn in range(plugin.EFFECT_S // 10 + 2):
                rig.server.forced = 200000 if turn % 3 == 2 else 1000
                rig.wait(10, HOLD)
        assert failure.value.reason == 'readback_mismatch'


def test_values_that_are_missing_are_no_movement():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.forced = 200000
        rig.wait(plugin.EFFECT_S - 10, HOLD)
        rig.server.forced = 1000
        rig.wait(plugin.EFFECT_S, HOLD)


def test_only_an_unbroken_movement_counts_as_a_battery_that_does_not_rest():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        for _ in range(5):
            rig.server.forced = 1000
            rig.wait(plugin.EFFECT_S - 10, HOLD)
            rig.server.forced = None
            rig.wait(10, HOLD)


# Restart and outage

@pytest.mark.parametrize('command,written', [(HOLD, SECOND), (FREE, FREED), (None, FREED)])
def test_after_a_restart_a_rest_goes_on_or_ends_at_once(command, written):
    with controlled(need=400) as rig:
        rig.send(FREE)
        rig.send(HOLD)
        rig.restart()
        assert (rig.release() if command is None else rig.send(command)) == written
        assert rig.driver.limits_held is (command is HOLD) and rig.server.battery == (0 if command is HOLD else 400)


def test_a_rest_is_ended_after_control_was_switched_off():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.restart(remote_control=False, battery_max_charge_w=None, battery_max_discharge_w=None)
        assert rig.release() == FREED and rig.server.battery == 400
        rig.server.requests.clear()
        assert not rig.release() and not rig.server.requests


def test_without_home_assistant_the_storage_soon_regulates_itself_again():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.tick(61)
        assert rig.server.battery == 400


def test_the_write_monitor_gets_the_name_and_value_of_every_write():
    with controlled(settings=(7000, 7001, 0)) as rig:
        written = []
        rig.driver.write_listener = lambda setting, value: written.append((setting, value))
        rig.send(HOLD)
        rig.release()
        assert written == [('power_setpoint', 0)] * 2 + [('life_sign', plugin.LIFE[0]), ('life_sign', 0)]
