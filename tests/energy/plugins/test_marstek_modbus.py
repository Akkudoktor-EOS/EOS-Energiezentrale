"""Marstek Venus storages: measurements, limits and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager, nullcontext
import socket
from types import SimpleNamespace
from unittest.mock import patch
from zlib import crc32

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import marstek_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure,
)

from helpers.common import NOW
from helpers.marstek_modbus import REMOTE_OFF, REMOTE_ON, mac, marstek, restarted, text

LIMITS = (44002, 44003)
FREE, REST = BatteryCommand('limits', 2500, 2500), BatteryCommand('limits')
HOLD = BatteryCommand('block_discharge', 2500, 0)
CHARGE = BatteryCommand('grid_charge', 1500)
# What is remembered: the user's limits and which storage has them.
OWN = {'max_charge_power': 2500, 'max_discharge_power': 2500, 'device': crc32(b'00005E005301')}
STARTED = [(42000, REMOTE_ON), (42020, 1500), (42010, 1)]
STOPPED = [(42010, 0), (43000, 1), (42000, REMOTE_OFF)]
PLATE = {**text('VNSD-0'), **mac('venus_d')}
CONTROL = {'remote_control': True, 'grid_charge_supported': True, 'battery_max_charge_w': 2500,
           'battery_max_discharge_w': 2500}


@contextmanager
def controlled(model='venus_e3', settings=None, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now, options = [1000.], {**CONTROL, **options}
    plant = {key: options.pop(key) for key in ('surplus', 'solar', 'soc') if key in options}
    with marstek(model, settings, **plant, **options) as (driver, server):
        rig = SimpleNamespace(driver=driver, server=server)

        def send(command):
            server.writes.clear()
            rig.driver.apply(command, {})
            return list(server.writes)

        def release():
            server.writes.clear()
            rig.driver.release({})
            return list(server.writes)

        def wait(seconds, command=None, step=30):
            """Let time pass with a reading every ``step`` seconds, and the command again."""
            for _ in range(0, seconds, step):
                now[0] += step
                server.tick(step)
                rig.driver.read({}, NOW)
                if command is not None:
                    rig.driver.apply(command, {})

        def restart(**changed):
            rig.driver = restarted(server, rig.driver, device_model=model, **{**options, **changed})
            return rig.driver

        rig.send, rig.release, rig.wait, rig.restart = send, release, wait, restart
        rig.limits = lambda: tuple(server.settings[register] for register in LIMITS)
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]):
            yield rig
        rig.driver.close()


# Settings

@pytest.mark.parametrize('model,most', [('venus_e3', 2500), ('venus_e', 2500), ('venus_d', 2200), ('venus_a', 1200)])
@pytest.mark.parametrize('field', ['battery_max_charge_w', 'battery_max_discharge_w'])
def test_the_entered_powers_have_a_fixed_ceiling_per_model(model, most, field):
    def built(value):
        values = {'host': 'venus.local', 'device_model': model, 'remote_control': True,
                  'battery_max_charge_w': 800, 'battery_max_discharge_w': 800, field: value}
        return BATTERY_DRIVERS['marstek_modbus'](None, values)
    assert built(most).entered[LIMITS[field == 'battery_max_discharge_w']] == most and built(50)
    for wrong in (most + 1, 49, 0, None, ''):
        with pytest.raises(PluginParameterError) as failure:
            built(wrong)
        assert failure.value.parameter == field


def test_without_control_no_power_is_needed_and_nothing_is_offered_or_written():
    with marstek(surplus=-600) as (driver, server):
        defaults = {field.key: field.default for field in driver.configuration}
        assert not defaults['remote_control'] and not defaults['grid_charge_supported']
        assert driver.read({}, NOW).discharge == 600 and driver.power_limits({}) is None
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        driver.release({})
        assert not server.writes


# Reading

@pytest.mark.parametrize('model', ['venus_e3', 'venus_e'])
@pytest.mark.parametrize('surplus,charge,discharge', [(-700, 0, 700), (900, 900, 0), (0, 0, 0)])
def test_the_ac_power_is_the_battery_power_with_output_positive(model, surplus, charge, discharge):
    with marstek(model, surplus=surplus, soc=63) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge, dict(value.measurements)) == (63, charge, discharge, {})
        assert (value.soc_sample, value.charge_sample, value.discharge_sample) == (NOW, NOW, NOW)


@pytest.mark.parametrize('model', ['venus_d', 'venus_a'])
@pytest.mark.parametrize('surplus,solar,charge,discharge', [
    (-700, 300, 0, 400), (-300, 800, 500, 0), (400, 800, 1200, 0)])
def test_with_own_pv_inputs_the_battery_takes_what_does_not_leave_the_storage(model, surplus, solar, charge, discharge):
    with marstek(model, surplus=surplus, solar=solar) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == (charge, discharge)
        measured = {key: item.value for key, item in value.measurements.items()}
        assert measured == {'solar': solar, 'inverter_ac': -surplus}


@pytest.mark.parametrize('model,words,missing', [
    ('venus_e3', {34002: 1001}, {'battery_soc'}), ('venus_e', {32104: 101}, {'battery_soc'}),
    ('venus_e3', {30006: 0x7FFF}, {'battery_charge', 'battery_discharge'}),
    ('venus_d', {30006: 0x7FFF}, {'battery_charge', 'battery_discharge', 'inverter_ac'}),
    ('venus_d', {30038: 0xFFFF}, {'battery_charge', 'battery_discharge', 'solar'})])
def test_an_impossible_value_is_missing_and_named(model, words, missing):
    with marstek(model) as (driver, server):
        with patch.object(server, 'shown', side_effect=lambda key, shown=server.shown: words.get(key, shown(key))):
            value = driver.read({}, NOW)
    assert set(driver._source_problems) == missing
    assert (value.soc is None) == ('battery_soc' in missing) and (value.charge is None) == ('battery_charge' in missing)
    assert value.discharge == value.charge
    assert all((item.value is None) == (key in missing) == (item.sample is None)
               for key, item in value.measurements.items())


@pytest.mark.parametrize('register', [31000, 34002])
def test_an_answer_of_zeros_is_a_brief_failure_and_not_kept(register):
    with marstek() as (driver, server):
        server.stale[register] = 1
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('chosen,name,fits', [
    ('venus_e3', 'VNSE3-0', True), ('venus_e3', 'VNSD-0', False), ('venus_e3', 'Venus', False),
    ('venus_d', 'VNSD-0', True), ('venus_d', 'VNSA-0', False), ('venus_a', 'VNSA-0', True),
    ('venus_e', 'Venus', True), ('venus_e', 'VNSE3-0', False), ('venus_e', '\x01', False)])
def test_only_the_chosen_model_is_read(chosen, name, fits):
    with marstek(chosen) as (driver, server):
        server.registers = text(name)
        if fits:
            assert driver.read({}, NOW).soc == 50
            return
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and {start for _, start, _ in server.requests} == {31000}


# Limits

def test_the_storage_regulates_itself_until_a_limit_is_needed():
    with controlled(surplus=-900) as rig:
        assert rig.driver.power_limits({}) == (2500, 2500)
        assert not rig.send(FREE) and rig.driver.limits_held is False
        assert rig.send(HOLD) == [(44003, 0)] and rig.server.ac == 0
        assert rig.driver.limits_held and rig.driver.held_settings == OWN and not rig.send(HOLD)
        rig.server.surplus = 900
        assert rig.driver.read({}, NOW).charge == 900
        assert rig.send(REST) == [(44002, 0)] and rig.server.ac == 0


@pytest.mark.parametrize('command,written', [
    (BatteryCommand('limits', 1234, 2500), [(44002, 1200)]), (BatteryCommand('limits', 2500, 1049), [(44003, 1000)]),
    (BatteryCommand('limits', 40, 60), [(44002, 0), (44003, 50)]),
    (BatteryCommand('grid_charge', 99, 500), [(44002, 50), (44003, 0)]),
    # A value the app offers as a power class would be taken for the user's.
    (BatteryCommand('limits', 2500, 800), [(44003, 750)]), (BatteryCommand('limits', 2200, 2500), [(44002, 2150)])])
def test_a_limit_is_a_multiple_of_50_w_but_no_power_class(command, written):
    with controlled() as rig:
        assert rig.send(command) == written


def test_small_changes_are_not_written_and_a_second_raise_waits_but_a_cut_does_not():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 2500, 1000))
        for watts in (950, 1050):
            assert not rig.send(BatteryCommand('limits', 2500, watts))
        assert rig.send(BatteryCommand('limits', 2500, 900)) == [(44003, 900)]
        assert rig.send(BatteryCommand('limits', 50, 1300)) == [(44002, 50), (44003, 1300)]
        assert rig.send(BatteryCommand('limits', 0, 500)) == [(44002, 0), (44003, 500)]
        rig.wait(plugin.RAISE_S - 30)
        assert not rig.send(BatteryCommand('limits', 0, 1300))
        rig.wait(30)
        assert rig.send(BatteryCommand('limits', 0, 1300)) == [(44003, 1300)]


def test_a_wavering_limit_is_written_at_most_100_times_a_day():
    with controlled() as rig:
        for step in range(700):
            rig.driver.apply(BatteryCommand('limits', 2500, 400 if step % 2 else 1600), {})
            rig.wait(120, step=120)
        writes = [value for register, value in rig.server.writes if register == 44003]
        assert len(writes) == plugin.DAY_WRITES and rig.limits()[1] == 400
        assert rig.send(BatteryCommand('limits', 2500, 300)) == [(44003, 0)]
        rig.server.set(44003, 2500)
        rig.server.writes.clear()
        rig.wait(plugin.SETTLE_S + 120, HOLD)
        assert not rig.server.writes
        assert rig.release() == [(44003, 2500)]


def test_full_power_gives_the_limits_back_and_the_mark_goes_once_the_storage_shows_them():
    with controlled(settings={44002: 2000, 44003: 1350}) as rig:
        rig.send(REST)
        rig.wait(plugin.RAISE_S)
        assert rig.send(FREE) == [(44002, 2000), (44003, 1350)] and rig.driver.limits_held
        rig.wait(plugin.SETTLE_S + 30)
        assert rig.driver.limits_held is False and not rig.driver.held_settings
        assert not rig.send(FREE) and not rig.release()


@pytest.mark.parametrize('lag', [0, 8, 60])
def test_the_release_writes_what_the_storage_had_even_if_it_already_shows_that(lag):
    with controlled(settings={44002: 1000, 44003: 800}) as rig:
        rig.server.lag = lag
        rig.send(REST)
        assert rig.release() == [(44002, 1000), (44003, 800)]
        rig.driver.read({}, NOW)
        assert rig.driver.limits_held
        for _ in range(6):
            rig.server.requests.clear()
            assert not rig.release() and not rig.server.requests
            rig.wait(30)
        assert rig.driver.limits_held is False and rig.driver.power_limits({}) == (1000, 800)


@pytest.mark.parametrize('command,before,meant', [(None, HOLD, 2500), (FREE, HOLD, 2500), (HOLD, FREE, 0)])
def test_a_limit_that_is_acknowledged_without_effect_is_written_a_few_times_and_reported(command, before, meant):
    with controlled(surplus=-100) as rig:
        rig.release()
        rig.send(before)
        rig.wait(30)
        for _ in range(2):
            rig.server.refused[44003] = 'ignored'
            rig.release() if command is None else rig.send(command)
            rig.wait(plugin.SETTLE_S + 90, command)
            assert not rig.driver.telemetry_status
            rig.wait((plugin.REPEATS - 1) * (plugin.SETTLE_S + 90), command)
            assert rig.server.writes == [(44003, meant)] * (plugin.REPEATS + 1) and rig.driver.limits_held
            rig.wait(plugin.SETTLE_S + 90, command)
            (notice,) = rig.driver.telemetry_status
            assert notice['details']['reason'] == 'settings_unconfirmed'
            # From then on it is tried a few times a day only, and after the release no more.
            rig.wait(plugin.LATE_S - 1800, command, step=600)
            assert len(rig.server.writes) == plugin.REPEATS + 1 and rig.limits()[1] == 2500 - meant
            rig.server.refused.clear()
            rig.wait(3600, command, step=600)
            assert len(rig.server.writes) == plugin.REPEATS + 1 + (command is not None)
            if command is None:
                rig.server.set(44003, meant)
                rig.wait(120)
            assert rig.limits()[1] == meant and rig.server.ac == min(meant, 100)
            assert not rig.driver.telemetry_status and rig.driver.limits_held is (meant == 0)
            # Another time it is tried as soon and as often again.
            rig.send(before)
            rig.wait(plugin.RAISE_S)


def test_a_release_without_effect_is_noticed_for_a_small_difference_as_well():
    with controlled(settings={44003: 800}) as rig:
        rig.send(BatteryCommand('limits', 2500, 760))
        rig.server.refused[44003] = 'ignored'
        rig.release()
        rig.server.refused.clear()
        rig.wait(plugin.SETTLE_S + 90)
        assert rig.limits() == (2500, 800)


def test_an_empty_answer_does_not_confirm_a_release():
    with controlled(settings={44003: 800}) as rig:
        rig.send(BatteryCommand('limits', 2500, 500))
        rig.server.refused[44003] = 'ignored'
        rig.release()
        rig.server.stale[44002] = plugin.DOUBTS - 1
        rig.wait(plugin.SETTLE_S + 30)
        assert rig.driver.limits_held


@pytest.mark.parametrize('registers', [(44002,), (42000, 42010)])
def test_empty_answers_are_no_proof_of_a_release_however_many(registers):
    with controlled(soc=30) as rig:
        rig.send(BatteryCommand('limits', 750, 750))
        if 42000 in registers:
            rig.send(CHARGE)
            rig.wait(plugin.SETTLE_S, CHARGE)
        rig.release()
        rig.server.stale.update(dict.fromkeys(registers, 10**6))
        rig.wait(plugin.UNREAD_S + 300)
        assert rig.driver.limits_held and [notice['details']['reason'] for notice in rig.driver.telemetry_status] == [
            'settings_unconfirmed']
        rig.server.stale.clear()
        rig.wait(plugin.SETTLE_S + 120)
        assert not rig.driver.telemetry_status and rig.driver.limits_held is False


def test_empty_answers_do_not_make_a_limit_be_written_again():
    with controlled() as rig:
        limited = BatteryCommand('limits', 1000, 500)
        rig.send(limited)
        for turn in range(20):
            # The first one when the limits are compared for the first time.
            rig.server.stale[44002] = turn % 4 == 3
            rig.wait(30, limited)
        assert len(rig.server.writes) == 2


def test_a_block_without_a_charge_and_a_discharge_is_no_empty_answer():
    with controlled() as rig:
        rig.send(REST)
        rig.wait(plugin.UNREAD_S + 300, REST)
        assert not rig.driver.telemetry_status
        rig.server.refused.update(dict.fromkeys(LIMITS, 'ignored'))
        rig.release()
        rig.server.refused.clear()
        rig.wait(plugin.SETTLE_S + 90)
        assert rig.limits() == (2500, 2500)


def test_a_storage_that_does_not_tell_its_remote_control_is_controlled_nevertheless():
    with controlled(soc=30) as rig:
        rig.server.stale[42000] = 10**6
        rig.send(CHARGE)
        rig.send(HOLD)
        rig.release()
        rig.wait(600)
        assert rig.limits() == (2500, 2500) and rig.driver.limits_held is False


def test_after_a_restart_the_limits_are_not_written_more_often_than_needed():
    with controlled('venus_d', battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(HOLD)
        rig.restart()
        rig.send(FREE)
        rig.wait(900, FREE)
        # Without a reading, they are given back twice.
        assert rig.server.writes == [(44002, 2000), (44003, 2000)] * 2 and rig.send(HOLD) == [(44003, 0)]


def test_a_release_that_cannot_be_confirmed_does_not_end_the_measurements():
    with controlled(surplus=-600) as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.errors[44002] = 4
        rig.wait(plugin.SETTLE_S + 90)
        assert rig.driver.limits_held and rig.driver.read_diagnostics['failure'] is None
        rig.server.errors.clear()
        rig.wait(30)
        assert rig.driver.limits_held is False


def test_a_release_that_cannot_be_confirmed_for_half_an_hour_is_reported():
    with controlled(surplus=-600) as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.errors[44002] = 4
        rig.wait(plugin.UNREAD_S - 30)
        assert not rig.driver.telemetry_status
        rig.wait(30)
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        rig.server.errors.clear()
        rig.wait(60)
        assert not rig.driver.telemetry_status and rig.driver.limits_held is False


def test_after_a_release_it_is_checked_again_whether_the_storage_takes_the_users_limit():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        for _ in range(2):
            assert rig.send(HOLD) == [(44002, 2200), (44003, 2200), (44003, 0)]
            rig.release()
            rig.wait(plugin.SETTLE_S * 2)
            assert rig.driver.limits_held is False


@pytest.mark.parametrize('model', ['venus_d', 'venus_a'])
def test_without_a_reading_of_the_limits_the_entered_powers_are_given_back_twice(model):
    own = [(44002, 1000), (44003, 800)]
    with controlled(model, dict(own), battery_max_charge_w=1000, battery_max_discharge_w=800) as rig:
        assert rig.driver.power_limits({}) == (1000, 800)
        started = [(44002, 1000), (44002, 0), (44003, 800), (44003, 0)]
        assert rig.send(REST) == started
        rig.server.refused[44003] = 'ignored'
        assert rig.release() == own
        rig.server.refused.clear()
        rig.server.writes.clear()
        rig.wait(plugin.SETTLE_S)
        assert rig.server.writes == own and rig.limits() == (1000, 800) and rig.driver.limits_held
        rig.wait(plugin.SETTLE_S)
        assert rig.server.writes == own and rig.driver.limits_held is False
        assert rig.send(REST) == started and rig.release() == own
        rig.wait(plugin.SETTLE_S)
        rig.send(REST)
        rig.restart()
        for _ in range(2):
            rig.release()
            rig.wait(plugin.SETTLE_S)
            assert rig.server.writes == own * 2
            rig.wait(plugin.SETTLE_S)
            assert rig.send(FREE) == own and not rig.send(FREE)
            rig.send(REST)


def test_the_release_is_sent_twice_again_after_another_command():
    with controlled('venus_a', battery_max_charge_w=1200, battery_max_discharge_w=800) as rig:
        for _ in range(2):
            rig.send(HOLD)
            rig.release()
            rig.wait(plugin.SETTLE_S)
            assert rig.server.writes.count((44003, 800)) == 2


@pytest.mark.parametrize('model,settings,own', [
    ('venus_e3', {44003: 0}, [(44003, 800)]), ('venus_e3', {44002: 0}, [(44002, 800)]),
    ('venus_e', {44002: 0, 44003: 0}, [(44002, 800), (44003, 800)]),
    ('venus_d', {44002: 0, 44003: 0}, [(44002, 1000), (44003, 1000)])])
def test_a_block_left_by_another_control_is_lifted(model, settings, own):
    with controlled(model, settings, surplus=-700, battery_max_charge_w=1000, battery_max_discharge_w=1000) as rig:
        for _ in range(plugin.DOUBTS - 1 if model == 'venus_e' else 0):
            with pytest.raises(DeviceReadError):
                rig.send(FREE)
        assert rig.send(FREE) == own and rig.driver.limits_held
        rig.wait(plugin.RAISE_S, FREE)
        assert rig.driver.limits_held is False and not rig.send(FREE)
        assert rig.server.ac == (0 if own == [(44002, 800)] and 44003 in settings else 700)


def test_a_block_left_by_another_control_is_lifted_before_a_charge():
    with controlled(settings={44002: 0}) as rig:
        assert rig.send(BatteryCommand('grid_charge', 700))[:2] == [(44002, 800), (42000, REMOTE_ON)]
        assert rig.server.ac == -700


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
def test_a_power_the_storage_refuses_is_reported_before_anything_is_changed(command):
    entered = {'battery_max_charge_w': 2200, 'battery_max_discharge_w': 2200}
    with controlled('venus_d', {44002: 800, 44003: 800}, **entered) as rig:
        rig.server.refused.update({44002: {2200: 3}, 44003: {2200: 3}})
        with pytest.raises(ModbusError) as failure:
            rig.send(command)
        assert failure.value.reason == 'power_limits_invalid'
        assert rig.limits() == (800, 800) and rig.driver.limits_held is False and not rig.release()


# The power class of a storage at a socket

def discharge_limits(rig):
    return {value for register, value in rig.server.writes if register == 44003}


@pytest.mark.parametrize('entered,found', [(800, 800), (2500, 800), (800, 2500), (800, 3000)])
@pytest.mark.parametrize('lag', [0, 60])
@pytest.mark.parametrize('restart', [False, True])
def test_neither_the_release_nor_any_command_lifts_the_limit_of_800_w(entered, found, lag, restart):
    with controlled(settings={44003: found}, battery_max_discharge_w=entered) as rig:
        rig.server.lag = lag
        assert rig.driver.power_limits({}) == (2500, 800)
        for watts in (1000, 0, 600, 2500, 0):
            command = BatteryCommand('limits', 2500, watts)
            rig.driver.apply(command, {})
            rig.wait(plugin.RAISE_S + 30, command)
            rig.wait(60, CHARGE)
        if restart:
            rig.restart()
        for _ in range(3):
            rig.driver.release({})
            rig.wait(plugin.SETTLE_S + 90)
        assert max(discharge_limits(rig)) == 800 and rig.limits()[1] == 800 and rig.driver.limits_held is False


@pytest.mark.parametrize('settings,held', [
    ({44003: 800}, True), ({44003: 0}, True), ({44003: 800}, None), ({44003: 0}, None), ({44003: 0}, False)])
@pytest.mark.parametrize('entered,given', [(2500, 800), (500, 500)])
def test_without_the_remembered_limits_at_most_800_w_are_given_back(settings, held, entered, given):
    with controlled(settings=settings, battery_max_discharge_w=entered) as rig:
        rig.driver.limits_held = held
        assert rig.driver.power_limits({}) == (2500, given)
        rig.send(HOLD)
        rig.release()
        assert discharge_limits(rig) == {given}


def test_a_lower_power_entered_while_the_limits_are_held_counts_for_the_release():
    with controlled() as rig:
        rig.send(HOLD)
        rig.restart(battery_max_discharge_w=800)
        assert rig.driver.power_limits({}) == (2500, 800) and rig.release() == [(44002, 2500), (44003, 800)]


def test_a_limit_the_user_sets_meanwhile_is_remembered_before_it_is_overwritten():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(44003, 1200)
        rig.wait(90, HOLD)
        rig.restart()
        assert rig.release() == [(44002, 2500), (44003, 1200)]


def test_an_answer_of_zeros_is_never_the_users_limit():
    with controlled(settings={44002: 1000, 44003: 800}) as rig:
        rig.server.stale[44002] = 1
        with pytest.raises(DeviceReadError):
            rig.send(HOLD)
        assert not rig.server.writes
        rig.send(HOLD)
        rig.server.stale[44002] = 3
        rig.wait(120, HOLD)
        assert rig.release() == [(44003, 800)]


@pytest.mark.parametrize('sent', [0, 750])
@pytest.mark.parametrize('restart', [False, True])
def test_a_power_class_chosen_in_the_app_meanwhile_is_not_overwritten_by_the_release(sent, restart):
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 2500, sent))
        rig.server.set(44003, 800)
        if restart:
            rig.restart()
        rig.wait(plugin.SETTLE_S + 90, BatteryCommand('limits', 2500, sent))
        assert abs(rig.limits()[1] - sent) < 100
        rig.release()
        assert rig.limits()[1] == 800


def test_a_limit_overwritten_by_something_else_is_sent_again():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(44003, 2500)
        rig.wait(plugin.SETTLE_S + 60, HOLD)
        assert rig.limits() == (2500, 0)
        assert rig.release() == [(44003, 2500)]


# Restart, lost answers and refusals

def test_after_a_restart_the_remembered_limits_are_given_back():
    with controlled(settings={44002: 1000, 44003: 1350}) as rig:
        rig.send(BatteryCommand('limits', 300, 500))
        rig.restart()
        assert rig.driver.power_limits({}) == (1000, 1350)
        assert rig.release() == [(44002, 1000), (44003, 1350)]


@pytest.mark.parametrize('pause', [30, 300])
def test_a_limit_from_before_a_restart_that_is_shown_late_is_not_taken_for_the_users(pause):
    with controlled(settings={44003: 1350}) as rig:
        rig.server.lag = 60
        rig.send(BatteryCommand('limits', 2500, 750))
        rig.restart()
        rig.send(CHARGE)
        for empty in (pause == 300, 0, 0):
            rig.server.stale[44002] = empty
            rig.wait(pause, step=pause)
            assert rig.driver.power_limits({}) == (2500, 1350)
        rig.release()
        assert rig.limits() == (2500, 1350)


def test_a_lower_limit_the_user_sets_some_time_after_a_restart_counts():
    command = BatteryCommand('limits', 2500, 750)
    with controlled(settings={44003: 1350}) as rig:
        rig.send(command)
        rig.restart()
        rig.wait(240, command)
        rig.server.set(44003, 500)
        rig.wait(90, command)
        assert rig.driver.power_limits({}) == (2500, 500)


@pytest.mark.parametrize('command', [None, HOLD, CHARGE])
def test_a_mark_without_its_values_may_stand_for_a_charge(command):
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.restart()
        rig.driver.held_settings = {}
        for turn in range(3):
            if command is None:
                rig.release()
            else:
                with pytest.raises(ModbusError) as failure:
                    rig.send(command)
                assert failure.value.reason == 'not_acknowledged'
            assert not {register for register, _ in rig.server.writes} & {42000, 42010, 42020, 43000}
            rig.wait(300)
            if turn == 1:
                # Another restart does not make it known.
                rig.restart()
        assert rig.driver.limits_held and (command or rig.driver.telemetry_status)
        # Ended in the app.
        rig.server.set(42000, REMOTE_OFF)
        if command is None:
            rig.wait(300)
            assert rig.driver.limits_held is False and not rig.driver.telemetry_status
        else:
            assert rig.send(command)


def test_a_charge_from_before_a_restart_without_its_values_may_be_shown_late():
    with controlled(soc=30) as rig:
        rig.server.lag = 60
        rig.send(CHARGE)
        rig.restart()
        rig.driver.held_settings = {}
        rig.send(HOLD)
        rig.wait(90)
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'not_acknowledged'


def test_a_charge_can_start_with_a_mark_without_its_values():
    with controlled(soc=30) as rig:
        rig.driver.limits_held = True
        rig.send(CHARGE)
        rig.wait(300, CHARGE)
        assert rig.server.ac == -1500


def test_the_notice_of_an_unknown_charge_ends_with_it_also_where_the_limits_are_not_shown():
    with controlled('venus_d', settings={42000: REMOTE_ON}, battery_max_charge_w=2000,
                    battery_max_discharge_w=2000) as rig:
        rig.driver.limits_held = True
        rig.release()
        rig.wait(300)
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        rig.server.set(42000, REMOTE_OFF)
        rig.wait(600)
        assert not rig.driver.telemetry_status and rig.driver.limits_held is False


def test_a_charge_from_before_a_restart_is_ended_whatever_its_power():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.restart()
        rig.driver.power_limits({})
        rig.wait(300)
        assert rig.release()[:3] == STOPPED


# Which storage, and what it does, right before something is written

def test_the_limits_of_the_storage_are_read_again_right_before_the_first_one_is_written():
    with controlled(surplus=-2000) as rig:
        rig.send(FREE)
        # Chosen in the app since they were read.
        rig.server.set(44003, 800)
        assert not rig.send(BatteryCommand('limits', 2500, 1500)) and rig.driver.limits_held is False
        assert rig.send(HOLD) == [(44003, 0)] and rig.driver.held_settings['max_discharge_power'] == 800
        rig.release()
        assert rig.limits() == (2500, 800)


@pytest.mark.parametrize('register,value,reason', [(43000, 2, 'storage_mode'), (42000, REMOTE_ON, 'forcible_foreign')])
def test_what_drives_the_storage_is_asked_right_before_the_first_limit(register, value, reason):
    with controlled() as rig:
        rig.send(FREE)
        rig.server.set(register, value)
        with pytest.raises(ModbusError) as failure:
            for _ in range(plugin.DOUBTS):
                try:
                    rig.send(HOLD)
                except DeviceReadError:
                    pass
        assert failure.value.reason == reason and not rig.server.writes and rig.driver.limits_held is False


def test_a_limit_is_only_written_after_a_complete_answer():
    with controlled(settings={44003: 800}) as rig:
        rig.send(FREE)
        rig.server.stale[44002] = 1
        with pytest.raises(DeviceReadError):
            rig.send(HOLD)
        assert not rig.server.writes and rig.send(HOLD) == [(44003, 0)]


@pytest.mark.parametrize('model', ['venus_e3', 'venus_e', 'venus_d'])
def test_another_storage_under_the_same_address_gets_no_release(model):
    with controlled(model, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(HOLD)
        rig.server.registers.update(mac(model, '00005E005302'))
        rig.restart()
        for _ in range(2):
            with pytest.raises(ModbusError) as failure:
                rig.release()
            assert failure.value.reason == 'device_identity' and rig.driver.limits_held and not rig.server.writes
        rig.server.registers.update(mac(model))
        assert (44003, 2000) in rig.release()


def test_another_storage_does_not_confirm_a_release():
    with controlled() as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        rig.wait(plugin.UNREAD_S + plugin.SETTLE_S)
        assert rig.driver.limits_held and rig.driver.held_settings == OWN
        # It is not asked with every reading.
        rig.server.requests.clear()
        rig.wait(600, step=10)
        assert 5 <= rig.server.requests.count((3, 31000, 10)) <= 12
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        rig.server.registers.update(mac('venus_e3'))
        rig.wait(120)
        assert rig.driver.limits_held is False and not rig.driver.telemetry_status


@pytest.mark.parametrize('seen', [False, True])
def test_a_storage_that_replaces_another_one_is_controlled_from_the_start(seen):
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        rig.server.set(44003, 800)
        if seen:
            rig.driver.connection.identified = None
            # The former limit of the other storage is not that of this one, nor is what was sent to it.
            assert rig.driver.power_limits({}) == (2500, 800) and rig.send(HOLD) == [(44003, 0)]
        rig.send(REST)
        assert rig.driver.held_settings == {**OWN, 'max_discharge_power': 800, 'device': crc32(b'00005E005302')}
        rig.release()
        assert rig.limits() == (2500, 800)


@pytest.mark.parametrize('others,own', [(2500, 800), (2500, 300), (800, 2500)])
def test_the_limits_of_another_storage_are_not_marked_as_those_to_be_given_back(others, own):
    with controlled(settings={44003: others}) as rig:
        rig.send(HOLD)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        rig.server.set(44003, own)
        rig.restart()
        assert rig.driver.power_limits({}) == (2500, own)
        assert rig.driver.held_settings == {**OWN, 'max_discharge_power': others}


def test_a_charge_at_another_storage_is_not_ended():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'device_identity' and not rig.server.writes


def test_what_another_storage_has_shown_says_nothing_about_this_one():
    with controlled(settings={44002: 0, 44003: 0}) as rig:
        for _ in range(2):
            with pytest.raises(DeviceReadError):
                rig.send(FREE)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        rig.server.set(44002, 2500)
        rig.server.set(44003, 2500)
        # An empty answer before and one after it has told which one it is.
        rig.server.stale[44002] = 2
        with pytest.raises(DeviceReadError):
            rig.send(FREE)
        assert not rig.server.writes and rig.send(HOLD) == [(44003, 0)]
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        # This one shows nothing for the remote control.
        rig.server.set(42000, 0)
        rig.server.set(44003, 2500)
        assert rig.send(REST) == [(44002, 0), (44003, 0)]


def test_a_storage_that_does_not_tell_which_one_it_is_stays_the_one_that_is_marked():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 2500, 1000))
        rig.server.stale[30304] = 1
        rig.server.set(44002, 800)
        rig.driver.connection.identified = None
        assert rig.driver.power_limits({}) == (800, 2500)
        assert rig.driver.held_settings == {**OWN, 'max_charge_power': 800}


@pytest.mark.parametrize('answer', [{'errors': {30304: 'lost'}}, {'errors': {30304: 2}}, {'stale': {30304: 10**6}}])
def test_a_storage_that_never_tells_which_one_it_is_is_controlled_nevertheless(answer):
    with controlled() as rig:
        for key, value in answer.items():
            getattr(rig.server, key).update(value)
        rig.driver.client.timeout = .05
        rig.send(HOLD)
        assert 'device' not in rig.driver.held_settings
        rig.release()
        rig.wait(300)
        assert rig.limits() == (2500, 2500) and rig.driver.limits_held is False


def test_a_storage_that_does_not_tell_right_now_which_one_it_is_is_not_released_yet():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.stale[30304] = 1
        with pytest.raises(DeviceReadError):
            rig.release()
        assert not rig.server.writes and rig.driver.held_settings == OWN
        # Asked with the next request, and again right before the limit is written.
        rig.server.stale[30304] = 2
        with pytest.raises(DeviceReadError):
            rig.send(REST)
        assert not rig.server.writes and rig.release() == [(44003, 2500)]


def test_a_block_left_behind_is_only_lifted_when_nothing_else_drives_the_storage():
    with controlled() as rig:
        rig.send(FREE)
        rig.server.set(44003, 0)
        rig.server.set(42000, REMOTE_ON)
        # The limits are read again, the remote control was seen just before.
        rig.driver.connection.shown = None
        with pytest.raises(ModbusError) as failure:
            rig.send(FREE)
        assert failure.value.reason == 'forcible_foreign' and not rig.server.writes


def test_a_limit_that_cannot_be_raised_yet_asks_nothing():
    with controlled(surplus=-2000) as rig:
        rig.send(HOLD)
        rig.send(BatteryCommand('limits', 2500, 1000))
        rig.server.requests.clear()
        assert not rig.send(BatteryCommand('limits', 2500, 2000))
        assert (3, 31000, 10) not in rig.server.requests


def test_after_a_restart_a_block_is_not_lifted_before_it_is_set_again():
    with controlled(surplus=-2000) as rig:
        rig.send(HOLD)
        rig.restart()
        assert [value for register, value in rig.send(HOLD) if register == 44003] == [0]


def test_only_a_limit_without_effect_is_written_again():
    with controlled(surplus=-2000) as rig:
        rig.send(BatteryCommand('limits', 1000, 0))
        rig.send(HOLD)
        rig.server.writes.clear()
        rig.server.forced = 900
        for _ in range(4):
            rig.wait(30)
        assert rig.send(HOLD) == [(44003, 0)]


def test_a_limit_that_is_refused_the_second_time_stays_one_of_this_plugin():
    with controlled(surplus=-2000) as rig:
        some = BatteryCommand('limits', 2500, 1000)
        rig.send(some)
        rig.server.forced = 1500
        rig.wait(120)
        rig.server.refused[44003] = 4
        with pytest.raises(ModbusError):
            rig.send(some)
        rig.server.refused.clear()
        rig.release()
        assert rig.limits() == (2500, 2500)


def test_a_limit_found_after_a_restart_may_be_one_of_this_plugin():
    with controlled(settings={44003: 800}) as rig:
        rig.send(HOLD)
        rig.server.set(44003, 1000)
        rig.restart()
        assert (44003, 800) in rig.release()


# Values of the user

def test_an_earlier_limit_of_this_plugin_is_the_users_once_a_newer_one_was_shown():
    with controlled(surplus=-2000) as rig:
        rig.send(BatteryCommand('limits', 2500, 1000))
        rig.wait(plugin.SETTLE_S + 60)
        rig.send(BatteryCommand('limits', 2500, 500))
        rig.wait(plugin.SETTLE_S + 60)
        rig.server.set(44003, 1000)
        rig.wait(plugin.SETTINGS_MAX_AGE_S)
        assert rig.driver.power_limits({}) == (2500, 1000)
        rig.release()
        rig.wait(300)
        assert rig.limits() == (2500, 1000)


def test_a_higher_limit_the_user_has_chosen_meanwhile_stays():
    with controlled(settings={44003: 800}) as rig:
        rig.send(HOLD)
        rig.wait(plugin.SETTLE_S + 60)
        rig.server.set(44003, 2500)
        assert not rig.release()
        rig.wait(300)
        assert not rig.server.writes and rig.driver.limits_held is False and rig.limits() == (2500, 2500)


def test_a_higher_limit_that_is_only_shown_late_does_not_keep_the_one_of_this_plugin():
    with controlled(settings={44003: 800}) as rig:
        rig.send(HOLD)
        rig.wait(plugin.SETTLE_S + 60)
        rig.server.lag = 60
        rig.server.set(44003, 2500)
        rig.wait(30)
        rig.send(BatteryCommand('limits', 2500, 500))
        rig.wait(30)
        assert rig.server.shown(44003) == 2500 and not rig.release()
        rig.wait(plugin.SETTLE_S + 30)
        assert rig.limits() == (2500, 800)


# Commands are only repeated by commands

@pytest.mark.parametrize('model', ['venus_e3', 'venus_d'])
def test_a_reading_repeats_no_command_while_control_is_on(model):
    with controlled(model, soc=30, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(CHARGE)
        rig.server.refused.update({42000: {REMOTE_OFF: 'ignored'}, 42010: {0: 'ignored'}})
        rig.send(HOLD)
        rig.server.refused.clear()
        rig.server.writes.clear()
        rig.wait(300)
        assert not rig.server.writes and rig.server.ac == -1500
        assert rig.send(HOLD) == STOPPED
        rig.server.refused[44003] = 'ignored'
        rig.wait(plugin.RAISE_S)
        rig.send(BatteryCommand('limits', 2000, 2000))
        rig.server.refused.clear()
        rig.server.writes.clear()
        rig.wait(300)
        assert not rig.server.writes and rig.server.settings[44003] == 0
        assert (44003, 2000) in rig.send(BatteryCommand('limits', 2000, 2000))
        rig.wait(300, BatteryCommand('limits', 2000, 2000))
        assert rig.driver.limits_held is False


def test_a_release_ends_what_the_last_command_has_left():
    with controlled('venus_d', battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(HOLD)
        rig.server.refused[44003] = 'ignored'
        rig.send(BatteryCommand('limits', 2000, 2000))
        rig.server.refused.clear()
        # Noticed by the reading; then control ends before its next command.
        rig.wait(plugin.SETTLE_S)
        rig.release()
        rig.wait(plugin.SETTLE_S * 2)
        assert rig.limits() == (2000, 2000) and rig.driver.limits_held is False


# Starting and ending a charge

@pytest.mark.parametrize('refused', [False, True])
def test_an_old_command_does_not_take_effect_with_the_remote_control(refused):
    with controlled(soc=30, settings={42010: 2}) as rig:
        # Maybe it can only be changed under remote control.
        if refused:
            rig.server.locked = True
        assert rig.send(CHARGE) == [(42010, 0)] * (not refused) + STARTED[:1] + [(42010, 0)] * refused + STARTED[1:]


def test_a_command_that_cannot_be_cleared_does_not_start_the_remote_control():
    with controlled(soc=30, settings={42010: 2}) as rig:
        rig.server.refused[42010] = 'lost'
        with pytest.raises(ModbusError):
            rig.send(CHARGE)
        assert rig.server.settings[42000] == REMOTE_OFF


def test_a_charge_only_starts_once_no_higher_power_from_before_is_shown():
    less = BatteryCommand('grid_charge', 700)
    with controlled(soc=30) as rig:
        rig.server.lag = 45
        rig.send(CHARGE)
        rig.wait(120, CHARGE)
        rig.send(HOLD)
        rig.wait(300, HOLD)
        assert rig.send(less) == STARTED[:1] + [(42020, 700)] and rig.server.ac == 0
        rig.wait(30, less, step=10)
        # Neither is written again meanwhile.
        assert len(rig.server.writes) == 2 and rig.server.ac == 0
        # An empty answer does not show it either; the power is asked for before the start as well.
        rig.server.stale[42020] = 2
        rig.wait(10, less, step=10)
        assert rig.server.ac == 0
        rig.wait(10, less, step=10)
        assert rig.server.writes[2:] == STARTED[2:] and rig.server.ac == -700


def test_a_mode_chosen_in_the_app_during_a_charge_stays():
    for end in (lambda rig: rig.send(HOLD), lambda rig: rig.send(CHARGE), lambda rig: rig.release()):
        with controlled(soc=30) as rig:
            rig.send(CHARGE)
            rig.wait(300, CHARGE)
            for register, value in (42000, REMOTE_OFF), (42010, 0), (43000, 2):
                rig.server.set(register, value)
            rig.server.writes.clear()
            try:
                end(rig)
            except ModbusError as error:
                assert error.reason == 'forcible_foreign'
            rig.release()
            rig.wait(300)
            assert not rig.server.writes and rig.server.settings[43000] == 2 and rig.driver.limits_held is False


def test_the_mode_for_trading_stays_also_while_the_remote_control_is_on():
    for end in (lambda rig: rig.send(HOLD), lambda rig: rig.release()):
        with controlled(soc=30) as rig:
            rig.send(CHARGE)
            rig.server.set(43000, 2)
            rig.server.writes.clear()
            end(rig)
            assert rig.server.writes[:2] == [(42010, 0), (42000, REMOTE_OFF)] and rig.server.settings[43000] == 2


def test_a_storage_that_is_in_manual_mode_after_a_charge_returns_to_self_consumption():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        for register, value in (42000, REMOTE_OFF), (42010, 0), (43000, 0):
            rig.server.set(register, value)
        assert rig.send(HOLD)[:3] == STOPPED and rig.server.settings[43000] == 1


@pytest.mark.parametrize('watts,taken', [(100, 60), (1500, 400)])
def test_a_battery_that_takes_a_part_of_the_power_follows_the_command(watts, taken):
    command = BatteryCommand('grid_charge', watts)
    with controlled(soc=30) as rig:
        rig.server.forced = -taken
        rig.send(command)
        rig.wait(600, command)


def test_a_charge_that_starts_again_is_judged_anew():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.forced = 0
        rig.wait(plugin.START_S - 30, CHARGE)
        rig.send(HOLD)
        rig.send(CHARGE)
        rig.wait(120, CHARGE)
        with pytest.raises(GridChargeUnavailable):
            rig.wait(plugin.START_S, CHARGE)


def test_an_answer_to_the_start_that_was_lost_only_sends_the_start_again():
    with controlled(soc=30) as rig:
        rig.server.refused[42010] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(CHARGE)
        rig.server.refused.clear()
        assert rig.send(CHARGE) == STARTED


@contextmanager
def waiting(**options):
    """A charge with 700 W that has not started: the storage still shows 1500 W from before."""
    with controlled(soc=30, **options) as rig:
        rig.send(CHARGE)
        rig.wait(120, CHARGE)
        rig.send(HOLD)
        rig.wait(300, HOLD)
        rig.server.refused[42020] = 'ignored'
        assert rig.send(BatteryCommand('grid_charge', 700)) == STARTED[:1] + [(42020, 700)]
        yield rig


def test_a_start_that_waits_follows_another_power():
    with waiting() as rig:
        rig.server.refused[42020] = 'lost'
        with pytest.raises(ModbusError):
            rig.send(BatteryCommand('grid_charge', 600))
        rig.server.refused.clear()
        assert (42020, 600) in rig.send(BatteryCommand('grid_charge', 600)) and rig.server.ac == -600


def test_a_start_that_waits_follows_a_lower_power_at_once():
    with waiting() as rig:
        rig.server.refused.clear()
        assert (42020, 500) in rig.send(BatteryCommand('grid_charge', 500)) and rig.server.ac == -500


def test_a_start_that_was_ended_waits_as_long_the_next_time():
    with waiting() as rig:
        rig.send(HOLD)
        rig.wait(300, HOLD)
        rig.send(BatteryCommand('grid_charge', 700))
        assert rig.server.ac == 0 and rig.driver.grid_charge_available


def test_a_charge_that_has_waited_starts_again_as_a_whole():
    less = BatteryCommand('grid_charge', 700)
    with waiting() as rig:
        rig.server.refused.clear()
        rig.server.set(42020, 700)
        rig.wait(30, less)
        assert rig.server.ac == -700
        # Ended by the storage itself.
        rig.server.set(42010, 0)
        rig.server.set(42000, REMOTE_OFF)
        rig.wait(60, less)
        assert rig.server.ac == -700


def test_a_write_that_was_sent_twice_counts_twice():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 2500, 1000))
        # The storage has closed the connection meanwhile.
        rig.driver.client._connection.shutdown(socket.SHUT_RDWR)
        rig.driver._set_limit(44003, 500)
        assert rig.server.settings[44003] == 500 and len(rig.driver.writes[44003]) == 3
        rig.driver._set_limit(44003, 0)
        assert len(rig.driver.writes[44003]) == 4


def test_a_mark_without_its_values_is_known_once_no_charge_is_shown():
    with controlled() as rig:
        rig.driver.limits_held = True
        rig.send(HOLD)
        assert 'forcible_command' in rig.driver.held_settings
        rig.wait(plugin.SETTLE_S + 90, HOLD)
        assert 'forcible_command' not in rig.driver.held_settings
        rig.server.set(42000, REMOTE_ON)
        with pytest.raises(ModbusError) as failure:
            rig.wait(90, HOLD)
        assert failure.value.reason == 'forcible_foreign'


def test_another_model_under_the_address_gets_no_release():
    with controlled() as rig:
        rig.send(HOLD)
        for _ in range(2):
            rig.server.registers, rig.driver.connection.identified = text('VNSD-0'), None
            rig.server.writes.clear()
            with pytest.raises(ModbusError) as failure:
                rig.release()
            assert failure.value.reason == 'device_identity' and not rig.server.writes and rig.driver.limits_held


def test_the_limits_are_given_back_after_control_was_switched_off():
    with controlled(settings={44003: 800}) as rig:
        rig.send(HOLD)
        rig.restart(remote_control=False, battery_max_charge_w=None, battery_max_discharge_w=None)
        assert rig.release() == [(44002, 2500), (44003, 800)]


def test_a_release_with_an_unreadable_mark_is_not_confirmed():
    with controlled(settings={44003: 500}) as rig:
        rig.driver.limits_held = None
        with pytest.raises(ModbusError) as failure:
            rig.release()
        assert failure.value.reason == 'power_limits_invalid'
        assert not rig.server.writes and rig.driver.limits_held is None


@pytest.mark.parametrize('fault', ['lost', 'landed'])
def test_a_command_without_an_answer_is_sent_again(fault):
    with controlled() as rig:
        rig.server.refused[44003] = fault
        for action in (lambda: rig.send(HOLD), rig.release):
            with pytest.raises(ModbusError) as failure:
                action()
            assert brief_device_failure(failure.value) and rig.driver.limits_held
        rig.server.refused.clear()
        assert rig.send(HOLD) == [(44003, 0)]
        assert rig.release() == [(44003, 2500)]


def test_a_refused_raise_does_not_end_the_control_and_leaves_the_other_limit_to_it():
    with controlled() as rig:
        rig.send(REST)
        rig.wait(plugin.RAISE_S)
        rig.server.refused[44002] = 4
        assert rig.send(BatteryCommand('limits', 2500, 1000)) == [(44003, 1000)]
        assert not rig.send(BatteryCommand('limits', 2500, 1000)) and rig.limits()[0] == 0
        rig.server.refused.clear()
        rig.wait(30)
        assert rig.send(BatteryCommand('limits', 2500, 1000)) == [(44002, 2500)]


def test_a_refused_value_is_not_one_of_this_plugin():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 2500, 500))
        rig.server.refused[44003] = 4
        rig.send(BatteryCommand('limits', 2500, 1400))
        # Chosen by the user meanwhile.
        rig.server.set(44003, 1400)
        rig.wait(120)
        rig.server.refused.clear()
        assert rig.driver.power_limits({}) == (2500, 1400)


def test_a_refused_value_sent_before_may_still_be_shown():
    with controlled() as rig:
        rig.server.lag = 60
        rig.send(BatteryCommand('limits', 2500, 1000))
        rig.wait(30)
        rig.send(BatteryCommand('limits', 2500, 500))
        rig.server.refused[44003] = 4
        rig.send(BatteryCommand('limits', 2500, 1000))
        rig.wait(30)
        assert rig.driver.power_limits({}) == (2500, 2500)


def test_a_charge_beyond_the_storages_own_limit_is_not_judged():
    with controlled(settings={44002: 800}, battery_max_charge_w=800) as rig:
        rig.send(BatteryCommand('limits', 500, 0))
        rig.send(BatteryCommand('limits', 800, 0))
        rig.server.forced = -1200
        rig.wait(600, BatteryCommand('limits', 800, 0))


def test_a_refused_raise_does_not_hide_that_the_other_limit_is_not_in_effect():
    command = BatteryCommand('limits', 500, 2500)
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 1000, 0))
        rig.server.refused.update({44002: 'ignored', 44003: 4})
        rig.send(command)
        rig.wait(plugin.SETTLE_S + 90, command)
        assert rig.server.writes == [(44002, 500)] * 2


def test_a_refused_raise_is_tried_again_soon_and_then_less_often():
    command = BatteryCommand('limits', 1000, 2500)
    with controlled() as rig:
        rig.send(HOLD)
        rig.send(BatteryCommand('limits', 1000, 0))
        rig.server.refused[44003] = 4
        tries = []
        with patch.object(rig.driver.connection, 'command', side_effect=rig.driver.connection.command) as sent:
            for second in range(0, 7200, 5):
                rig.wait(5, command, step=5)
                if len(tries) < sent.call_count:
                    tries.append(second)
        assert [later - earlier for earlier, later in zip(tries, tries[1:])][:8] == [5, 10, 20, 30, 40, 50, 60, 60]
        # A refused write is none for the storage: afterwards the battery does not have to rest.
        assert len(tries) > plugin.DAY_WRITES
        rig.server.refused.clear()
        rig.wait(60, command)
        assert rig.limits() == (1000, 2500)


def test_after_a_refused_raise_a_block_is_lifted_at_once():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 1000, 2500))
        rig.server.refused[44002] = 4
        assert not rig.send(FREE) and not rig.send(FREE)
        rig.server.refused.clear()
        assert rig.send(REST) == [(44002, 0), (44003, 0)] and rig.send(FREE) == [(44002, 2500), (44003, 2500)]


def test_a_refused_limit_is_reported_after_the_other_one_was_given_back():
    with controlled() as rig:
        rig.send(REST)
        rig.server.refused[44002] = 4
        with pytest.raises(ModbusError):
            rig.release()
        assert rig.limits() == (0, 2500) and rig.driver.limits_held
        rig.server.refused.clear()
        assert rig.release() == [(44002, 2500)]


def test_a_refused_cut_is_reported_after_the_other_limit_was_set():
    with controlled() as rig:
        rig.server.refused[44002] = 4
        with pytest.raises(ModbusError):
            rig.send(REST)
        assert rig.limits() == (2500, 0)


# Effect and foreign control

@pytest.mark.parametrize('model,ac,solar', [('venus_e3', 900, 0), ('venus_e3', -900, 0), ('venus_d', 900, 300)])
def test_a_limit_without_effect_is_sent_once_more_and_then_reported(model, ac, solar):
    with controlled(model, solar=solar, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(REST)
        rig.server.forced = ac
        rig.server.writes.clear()
        rig.wait(plugin.EFFECT_S, REST)
        assert rig.server.writes == [(44002, 0), (44003, 0)]
        with pytest.raises(ModbusError) as failure:
            rig.wait(30, REST)
        assert failure.value.reason == 'readback_mismatch'


@pytest.mark.parametrize('model', ['venus_e3', 'venus_d'])
@pytest.mark.parametrize('power,reported', [(150, True), (-150, True), (100, False), (-100, False)])
def test_a_block_without_effect_is_noticed_with_a_small_power_as_well(model, power, reported):
    with controlled(model, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(REST)
        rig.server.forced = power
        with pytest.raises(ModbusError) if reported else nullcontext() as failure:
            rig.wait(plugin.EFFECT_S + 30, REST)
        assert not reported or failure.value.reason == 'readback_mismatch'


@pytest.mark.parametrize('impossible', [{'forced': 20000}, {'registers': {**PLATE, 30038: 0xFFFF}}])
def test_a_value_that_is_missing_once_does_not_hide_a_limit_without_effect(impossible):
    with controlled('venus_d', battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(REST)
        with pytest.raises(ModbusError) as failure:
            for turn in range(plugin.EFFECT_S // 15 + 2):
                rig.server.forced, rig.server.registers = 900, PLATE
                if turn % 3 == 2:
                    vars(rig.server).update(impossible)
                rig.wait(15, REST, step=15)
        assert failure.value.reason == 'readback_mismatch'


def test_without_the_pv_power_a_charge_beyond_the_limit_is_noticed_nevertheless():
    with controlled('venus_d', battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.server.registers[30038] = 0xFFFF
        rig.send(REST)
        rig.server.forced = 900
        rig.wait(600, REST)
        rig.server.forced = -900
        with pytest.raises(ModbusError):
            rig.wait(plugin.EFFECT_S + 30, REST)


@pytest.mark.parametrize('model,ac,solar', [('venus_e3', 550, 0), ('venus_d', 900, 700)])
def test_a_small_excess_and_passed_on_pv_power_are_no_failure(model, ac, solar):
    with controlled(model, solar=solar, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        limited = BatteryCommand('limits', 2000, 300)
        rig.send(limited)
        rig.server.forced = ac
        rig.server.writes.clear()
        rig.wait(600, limited)
        assert not rig.server.writes


@pytest.mark.parametrize('settings,reason', [({42000: REMOTE_ON}, 'forcible_foreign'), ({43000: 2}, 'storage_mode'),
                                             ({43000: 0}, 'storage_mode')])
def test_a_storage_that_something_else_drives_is_not_commanded(settings, reason):
    with controlled(settings=settings) as rig:
        for doubt in range(plugin.DOUBTS - 1 if reason == 'storage_mode' else 0):
            with pytest.raises(DeviceReadError):
                rig.send(HOLD)
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == reason and not brief_device_failure(failure.value)
        assert not rig.server.writes and not rig.release()


def test_another_control_is_looked_for_once_a_minute():
    with controlled() as rig:
        rig.wait(180, HOLD, step=10)
        assert sum(register == 42000 for _, register, _ in rig.server.requests) == 3


def test_another_control_is_noticed_while_the_limits_are_held():
    with controlled() as rig:
        rig.send(HOLD)
        rig.wait(120, HOLD)
        rig.server.set(42000, REMOTE_ON)
        with pytest.raises(ModbusError) as failure:
            rig.wait(90, HOLD)
        assert failure.value.reason == 'forcible_foreign'


def test_single_empty_answers_are_not_the_mode_manual():
    with controlled() as rig:
        for _ in range(2):
            rig.server.stale[43000] = plugin.DOUBTS - 1
            for _ in range(plugin.DOUBTS - 1):
                with pytest.raises(DeviceReadError):
                    rig.send(HOLD)
            rig.send(HOLD)
            rig.wait(90)


# Charging from the grid

def test_grid_charging_needs_its_own_switch():
    with controlled(grid_charge_supported=False) as rig:
        with pytest.raises(GridChargeUnavailable):
            rig.send(CHARGE)
        assert not rig.driver.grid_charge_available and not rig.server.requests


def test_a_charge_from_the_grid_starts_follows_the_command_and_ends():
    with controlled(soc=30) as rig:
        assert rig.send(CHARGE) == STARTED and rig.driver.read({}, NOW).charge == 1500
        assert not rig.send(CHARGE) and not rig.send(BatteryCommand('grid_charge', 1590))
        # Less is needed at once, e.g. to stay within the limit of the grid connection.
        assert rig.send(BatteryCommand('grid_charge', 1499)) == [(42020, 1450)]
        assert rig.send(BatteryCommand('grid_charge', 2000)) == [(42020, 2000)]
        assert rig.send(HOLD) == [*STOPPED, (44003, 0)]
        assert rig.driver.held_settings == {**OWN, 'forcible_command': 1}
        rig.wait(plugin.SETTLE_S + 30, HOLD)
        assert rig.driver.held_settings == OWN
        rig.send(REST)
        assert rig.driver.held_settings == OWN


def test_a_charge_that_changed_no_limit_leaves_none_to_give_back():
    with controlled() as rig:
        rig.send(CHARGE)
        assert rig.release() == STOPPED
        rig.wait(plugin.SETTLE_S + 30)
        assert rig.driver.limits_held is False


def test_a_lower_charging_limit_is_lifted_before_a_charge():
    with controlled() as rig:
        rig.send(REST)
        assert rig.send(CHARGE) == [(44002, 2500), *STARTED]


@pytest.mark.parametrize('crash', [False, True, None])
def test_a_charge_from_before_a_restart_is_ended_first(crash):
    with controlled(soc=30) as rig:
        rig.server.lag = 60
        rig.send(CHARGE)
        rig.wait(90, CHARGE)
        if not crash:
            # The storage may acknowledge the end of a charge without ending it.
            rig.server.refused[42000] = 'ignored' if crash is None else None
            rig.release()
            rig.server.refused.clear()
        rig.restart()
        # What was sent before the restart is unknown, so both limits are written once.
        assert rig.send(HOLD) == [*STOPPED, (44002, 2500), (44003, 0)]
        assert rig.server.settings[42000] == REMOTE_OFF
        rig.wait(300, HOLD)
        assert rig.limits()[1] == 0
        rig.release()
        assert rig.limits() == (2500, 2500)


def test_a_charge_is_started_anew_after_a_restart():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.restart()
        assert rig.send(CHARGE) == [*STOPPED, (44002, 2500), *STARTED]


@pytest.mark.parametrize('ends', [15, 45])
def test_a_charge_the_storage_ends_is_started_again_only_a_few_times(ends):
    with controlled(soc=30) as rig:
        rig.server.ends = ends
        rig.send(CHARGE)
        with pytest.raises(GridChargeUnavailable):
            rig.wait(600, CHARGE)
        assert rig.server.writes.count((42010, 1)) == 1 + plugin.RESTARTS
        assert rig.server.settings[42000] == REMOTE_OFF and not rig.driver.grid_charge_available


def test_a_long_charge_survives_that_the_storage_ends_it_now_and_then():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        for _ in range(plugin.RESTARTS + 2):
            rig.wait(plugin.STABLE_S + 60, CHARGE)
            rig.server.set(42010, 0)
        assert rig.driver.grid_charge_available


def test_a_charge_without_effect_is_given_up_after_a_few_attempts():
    with controlled(soc=30) as rig:
        rig.server.follows = False
        for attempt in range(1, plugin.ATTEMPTS + 1):
            rig.send(CHARGE)
            with pytest.raises(GridChargeUnavailable):
                rig.wait(plugin.START_S + 60, CHARGE)
            assert rig.server.settings[42010] == 0 and not rig.driver.grid_charge_available
            rig.wait(plugin.RETRY_S)
            assert rig.driver.grid_charge_available is (attempt < plugin.ATTEMPTS)


@pytest.mark.parametrize('soc', [50, 99])
@pytest.mark.parametrize('watts', [200, 1500])
def test_a_battery_that_discharges_during_a_charge_is_a_failure_also_when_it_is_nearly_full(soc, watts):
    with controlled(soc=soc) as rig:
        rig.send(BatteryCommand('grid_charge', watts))
        rig.server.forced = 400
        rig.wait(plugin.START_S, BatteryCommand('grid_charge', watts))
        with pytest.raises(GridChargeUnavailable):
            rig.wait(30, BatteryCommand('grid_charge', watts))
        assert rig.server.settings[42000] == REMOTE_OFF


@pytest.mark.parametrize('missing,seconds', [
    ({'forced': 20000}, 600), ({'soc': 101, 'forced': 0}, 600),
    # Without the PV power it is known nevertheless that nothing is charged from the grid.
    ({'registers': {**PLATE, 30038: 0xFFFF}, 'forced': 0}, plugin.START_S - 30)])
def test_missing_values_say_nothing_about_a_charge(missing, seconds):
    with controlled('venus_d', soc=30, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(CHARGE)
        usual = {key: getattr(rig.server, key) for key in missing}
        vars(rig.server).update(missing)
        rig.wait(seconds, CHARGE)
        vars(rig.server).update(usual)
        rig.wait(60, CHARGE)
        # But they do not hide that nothing is charged either.
        with pytest.raises(GridChargeUnavailable):
            for turn in range(plugin.START_S // 30 + 3):
                vars(rig.server).update({**usual, 'forced': 0, **(missing if turn % 3 == 2 else {})})
                rig.wait(30, CHARGE)


@pytest.mark.parametrize('watts', [100, 200, 300])
def test_a_battery_that_does_not_take_a_small_power_is_noticed_but_says_nothing_about_more(watts):
    little = BatteryCommand('grid_charge', watts)
    with controlled(soc=30) as rig:
        rig.server.forced = -watts
        rig.send(little)
        rig.wait(600, little)
        for _ in range(plugin.ATTEMPTS + 1):
            rig.server.forced = 0
            with pytest.raises(GridChargeUnavailable):
                rig.wait(600, little)
            assert not rig.driver.grid_charge_available
            rig.wait(plugin.RETRY_S)
        rig.server.forced = None
        rig.send(CHARGE)
        assert rig.server.ac == -1500


def test_a_full_battery_that_takes_no_power_is_no_failure():
    with controlled(soc=plugin.FULL_SOC) as rig:
        rig.server.follows = False
        rig.send(CHARGE)
        rig.wait(600, CHARGE)
        assert rig.driver.grid_charge_available


@pytest.mark.parametrize('register', [42000, 42010, 42020, 44002])
def test_every_refused_step_of_a_charge_holds_the_charge_instead_of_ending_control(register):
    with controlled() as rig:
        if register == 44002:
            rig.send(REST)
        rig.server.refused[register] = 4
        with pytest.raises(GridChargeUnavailable):
            rig.send(CHARGE)
        assert not rig.driver.grid_charge_available
        assert rig.send(HOLD) == ([] if register == 44002 else [(44003, 0)]) and rig.server.settings[42010] == 0


def test_a_refused_change_of_the_charging_power_ends_the_charge():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.refused[42020] = 4
        with pytest.raises(GridChargeUnavailable):
            rig.send(BatteryCommand('grid_charge', 500))
        assert rig.server.writes == STOPPED


def test_a_running_charge_that_cannot_be_ended_is_reported_and_stays_marked():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.refused.update({42020: 4, 42010: 4})
        with pytest.raises(ModbusError):
            rig.send(BatteryCommand('grid_charge', 500))
        assert rig.driver.held_settings['forcible_command'] == 1 and rig.server.ac == -1500
        rig.server.refused.clear()
        assert rig.release() == STOPPED


@pytest.mark.parametrize('register', [42000, 42010, 42020])
def test_a_charge_that_has_not_started_yet_does_not_count_as_running(register):
    with controlled(soc=30) as rig:
        # Also after an earlier one.
        for _ in range(2):
            rig.server.refused[register] = 'lost'
            with pytest.raises(ModbusError):
                rig.send(CHARGE)
            rig.server.refused.clear()
            rig.send(CHARGE)
            assert rig.server.ac == -1500
            rig.send(HOLD)
            rig.wait(300, HOLD)


def test_a_discharge_the_control_relies_on_does_not_wait():
    support = BatteryCommand('limits', 0, 2500, required_discharge_w=1400)
    with controlled(surplus=-1500) as rig:
        for watts in (1000, 1500, 1000):
            assert rig.send(BatteryCommand('limits', 2500, watts)) == [(44003, watts)]
        # Any other raise waits for the memory of the storage.
        assert not rig.send(BatteryCommand('limits', 2500, 1500))
        assert (44003, 2500) in rig.send(support) and rig.server.ac == 1500
        rig.send(BatteryCommand('limits', 2500, 1000))
        rig.server.refused[44003] = 4
        with pytest.raises(ModbusError) as failure:
            rig.send(support)
        assert failure.value.reason == 'not_acknowledged'
        assert not rig.send(BatteryCommand('limits', 2500, 1500))


def test_a_discharge_the_control_relies_on_lifts_neither_the_other_limit_nor_the_daily_one():
    support = BatteryCommand('limits', 1000, 2500, required_discharge_w=1400)
    with controlled() as rig:
        for watts in (500, 1000, 500):
            rig.send(BatteryCommand('limits', watts, 1000))
        assert rig.driver.uses_dispatch_context and rig.send(support) == [(44003, 2500)]
        rig.send(BatteryCommand('limits', 500, 1000))
        with patch.object(plugin, 'DAY_WRITES', 3):
            with pytest.raises(ModbusError) as failure:
                rig.send(support)
        assert failure.value.reason == 'not_acknowledged' and not rig.server.writes


@pytest.mark.parametrize('register', [42000, 42010, 42020])
def test_a_charge_whose_start_lost_an_answer_is_completed(register):
    with controlled() as rig:
        rig.server.refused[register] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(CHARGE)
        rig.server.refused.clear()
        rig.wait(120, CHARGE)
        assert rig.driver.read({}, NOW).charge == 1500
        rig.release()
        assert rig.server.settings[42010] == 0


@pytest.mark.parametrize('fault', ['landed', 'lost'])
def test_a_charging_power_without_an_answer_is_written_again_even_if_the_former_one_is_wanted(fault):
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.refused[42020] = fault
        with pytest.raises(ModbusError):
            rig.send(BatteryCommand('grid_charge', 2400))
        rig.server.refused.clear()
        assert rig.send(CHARGE) == [(42020, 1500)] and rig.server.ac == -1500


def test_a_refused_charging_power_is_not_one_of_this_plugin():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.refused[42020] = 4
        with pytest.raises(GridChargeUnavailable):
            rig.send(BatteryCommand('grid_charge', 2400))
        rig.server.refused.clear()
        rig.wait(plugin.RETRY_S + 30)
        rig.wait(plugin.SETTLE_S, CHARGE)
        rig.server.set(42020, 2400)
        with pytest.raises(ModbusError) as failure:
            rig.send(CHARGE)
        assert failure.value.reason == 'forcible_foreign'


def test_the_power_of_a_charge_before_a_restart_that_is_shown_late_is_not_taken_for_another_control():
    with controlled(soc=30) as rig:
        rig.server.lag = 60
        rig.send(CHARGE)
        rig.restart()
        rig.wait(600, BatteryCommand('grid_charge', 700), step=10)
        assert rig.server.ac == -700


@pytest.mark.parametrize('ended', [False, True])
def test_a_charging_power_that_is_reset_or_an_empty_answer_is_not_taken_for_another_control(ended):
    with controlled(settings={42020: 500}, soc=30) as rig:
        rig.wait(plugin.SETTLE_S + 30, CHARGE)
        if ended:
            for register, value in ((42000, REMOTE_OFF), (42010, 0), (42020, 800)):
                rig.server.set(register, value)
        else:
            rig.server.stale[42020] = 1
        rig.wait(30, CHARGE)
        assert rig.server.ac == -1500


def test_the_power_of_a_charge_before_a_restart_is_not_taken_for_another_control():
    less = BatteryCommand('grid_charge', 700)
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.restart()
        rig.server.refused[42020] = 'ignored'
        rig.send(less)
        rig.wait(60, less)
        # The higher power from before must not take effect with the new charge.
        assert rig.server.ac == 0 and rig.server.settings[42010] == 0
        assert rig.server.writes[-1] == (42020, 700)
        with pytest.raises(GridChargeUnavailable):
            rig.wait(plugin.SETTLE_S, less)
        assert rig.server.writes[-3:] == STOPPED
        rig.server.refused.clear()
        rig.wait(plugin.RETRY_S)
        rig.send(less)
        assert rig.server.ac == -700


def test_the_power_of_an_earlier_charge_is_not_taken_for_another_control():
    with controlled(soc=30) as rig:
        rig.send(BatteryCommand('grid_charge', 700))
        rig.send(HOLD)
        rig.wait(600, HOLD)
        rig.server.refused[42000] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(CHARGE)
        rig.server.refused.clear()
        rig.wait(180, CHARGE)
        assert rig.server.ac == -1500
        # Nor one whose acknowledgement was lost.
        rig.server.refused[42020] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(BatteryCommand('grid_charge', 2000))
        rig.server.refused.clear()
        rig.wait(60, BatteryCommand('grid_charge', 2000))
        assert rig.server.ac == -2000


@pytest.mark.parametrize('register', [42000, 42010])
@pytest.mark.parametrize('command', [HOLD, None])
def test_a_stop_that_is_acknowledged_without_effect_is_sent_again_a_few_times_and_reported(register, command):
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.refused[register] = 'ignored'
        rig.release() if command is None else rig.send(command)
        rig.wait(plugin.SETTLE_S + 30, command)
        assert rig.server.writes.count(STOPPED[0]) == 2 and not rig.driver.telemetry_status
        rig.wait(plugin.REPEATS * plugin.SETTLE_S - 60, command)
        assert rig.server.writes.count(STOPPED[0]) == plugin.REPEATS + 1
        if command is None:
            rig.wait(600)
            (notice,) = rig.driver.telemetry_status
            assert notice['details']['reason'] == 'settings_unconfirmed'
            assert rig.server.writes.count(STOPPED[0]) == plugin.REPEATS + 1 and rig.driver.limits_held
            rig.server.refused.clear()
            rig.wait(plugin.LATE_S + 1800, step=600)
            assert rig.server.writes.count(STOPPED[0]) == plugin.REPEATS + 1
            # Ended by the user.
            rig.server.set(42000, REMOTE_OFF)
            rig.server.set(42010, 0)
            rig.wait(120)
            assert not rig.driver.telemetry_status and rig.driver.limits_held is False
        elif register == 42000:
            with pytest.raises(ModbusError):
                rig.wait(300, command)
            assert not rig.release()[1:]


def test_a_charging_power_acknowledged_without_effect_is_sent_again_a_few_times():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        less = BatteryCommand('grid_charge', 700)
        for _ in range(2):
            rig.server.refused[42020] = 'ignored'
            rig.send(less)
            rig.wait(plugin.SETTLE_S, less)
            assert rig.server.writes == [(42020, 700)] * 2 and rig.server.ac == -1500
            rig.server.refused.clear()
            rig.wait(plugin.SETTLE_S + 30, less)
            assert rig.server.ac == -700
            rig.send(CHARGE)
        rig.server.refused[42020] = 'ignored'
        with pytest.raises(GridChargeUnavailable):
            rig.wait((plugin.REPEATS + 1) * (plugin.SETTLE_S + 30), less)
        assert rig.server.writes[1:] == [(42020, 700)] * (plugin.REPEATS + 1) + STOPPED
        # The next attempt has as many of its own, also when the storage still does not take over any.
        rig.wait(plugin.RETRY_S)
        rig.send(BatteryCommand('grid_charge', 2500))
        rig.wait(2 * (plugin.SETTLE_S + 30), BatteryCommand('grid_charge', 2500))
        rig.send(HOLD)
        rig.wait(plugin.RETRY_S)
        rig.server.refused.clear()
        rig.send(CHARGE)
        rig.server.refused[42020] = 'ignored'
        rig.send(less)
        rig.wait(2 * (plugin.SETTLE_S + 30), less)
        assert rig.server.writes.count((42020, 700)) == 3


@pytest.mark.parametrize('fault', ['lost', 4])
def test_a_stop_that_fails_again_does_not_end_the_measurements_and_is_not_sent_all_the_time(fault):
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.refused[42000] = 'ignored'
        rig.release()
        rig.server.refused[42000] = fault
        for _ in range(60):
            rig.wait(30)
            assert rig.driver.read_diagnostics['failure'] is None
        assert rig.server.writes.count(STOPPED[0]) == plugin.REPEATS + 1 and rig.driver.limits_held
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']


def test_an_empty_answer_does_not_confirm_the_end_of_a_charge():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.refused[42000] = 'ignored'
        rig.release()
        rig.server.refused.clear()
        rig.server.stale[42000] = plugin.DOUBTS - 1
        rig.wait(plugin.SETTLE_S + 120)
        assert rig.server.settings[42000] == REMOTE_OFF


def test_a_charge_that_is_not_over_yet_is_not_taken_for_another_control():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.refused[42000] = 'ignored'
        rig.send(HOLD)
        rig.server.refused.clear()
        rig.wait(60, HOLD)
        rig.wait(240, BatteryCommand('limits', 1000))
        assert rig.server.settings[42000] == REMOTE_OFF


def test_the_limits_are_given_back_also_when_a_charge_cannot_be_ended():
    with controlled() as rig:
        rig.send(REST)
        rig.send(CHARGE)
        rig.server.refused[42010] = 4
        with pytest.raises(ModbusError):
            rig.release()
        assert rig.limits() == (2500, 2500) and rig.driver.held_settings['forcible_command'] == 1
        rig.server.refused.clear()
        assert rig.release()[:3] == STOPPED


@pytest.mark.parametrize('foreign', [{42010: 2}, {42020: 700}])
def test_another_control_is_noticed_during_a_charge_and_left_alone(foreign):
    with controlled() as rig:
        rig.send(CHARGE)
        rig.wait(plugin.SETTLE_S, CHARGE)
        rig.server.writes.clear()
        for register, value in foreign.items():
            rig.server.set(register, value)
        for _ in range(2):
            with pytest.raises(ModbusError) as failure:
                rig.driver.apply(CHARGE, {})
            assert failure.value.reason == 'forcible_foreign'
        assert not rig.server.writes and not rig.release()


@pytest.mark.parametrize('foreign', [{42010: 2}, {42020: 700}])
@pytest.mark.parametrize('command', [HOLD, FREE, None])
@pytest.mark.parametrize('empty', [0, 1])
def test_another_control_that_took_over_a_charge_is_not_ended_with_it(foreign, command, empty):
    with controlled() as rig:
        rig.send(HOLD)
        rig.wait(plugin.SETTLE_S + 30, CHARGE)
        for register, value in foreign.items():
            rig.server.set(register, value)
        rig.server.stale[42000] = empty
        if command is None:
            assert rig.release() == [(44003, 2500)]
        else:
            with pytest.raises(ModbusError) as failure:
                rig.send(command)
            assert failure.value.reason == 'forcible_foreign' and not rig.server.writes
            # The limits are still those of this plugin.
            assert rig.release() == [(44003, 2500)]
        rig.wait(900)
        assert rig.server.settings[42000] == REMOTE_ON and rig.driver.limits_held is False


def test_another_control_that_starts_before_the_end_of_a_charge_is_shown_is_left_alone():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.wait(plugin.SETTLE_S, CHARGE)
        rig.release()
        for register, value in {42000: REMOTE_ON, 42010: 1, 42020: 700}.items():
            rig.server.set(register, value)
        rig.server.writes.clear()
        rig.wait(900)
        assert not rig.server.writes and rig.driver.limits_held is False


def test_a_refused_power_sent_before_may_still_be_shown():
    with controlled(soc=30) as rig:
        rig.server.lag = 60
        rig.send(CHARGE)
        rig.wait(150, CHARGE)
        rig.send(BatteryCommand('grid_charge', 2400))
        rig.server.refused[42020] = 4
        with pytest.raises(GridChargeUnavailable):
            rig.send(CHARGE)
        assert rig.server.settings[42000] == REMOTE_OFF


def test_a_charge_whose_power_cannot_be_read_is_ended_nevertheless():
    with controlled(soc=30) as rig:
        rig.send(CHARGE)
        rig.server.errors[42020] = 4
        assert rig.release() == STOPPED
        rig.wait(600)
        assert rig.driver.limits_held is False


def test_a_notice_about_a_charge_ends_while_control_goes_on():
    with controlled('venus_d', soc=30, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(CHARGE)
        rig.server.refused[42010] = {0: 'ignored'}
        rig.send(HOLD)
        rig.wait(1200, HOLD)
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        rig.server.set(42010, 0)
        rig.wait(120, HOLD)
        assert not rig.driver.telemetry_status and rig.driver.limits_held


def test_another_control_is_noticed_right_before_a_charge_starts():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(42000, REMOTE_ON)
        with pytest.raises(ModbusError) as failure:
            rig.send(CHARGE)
        assert failure.value.reason == 'forcible_foreign' and not rig.server.writes


def test_another_charging_power_is_noticed_before_a_new_one_is_written():
    with controlled(soc=30) as rig:
        for step in range(8):
            rig.wait(30, BatteryCommand('grid_charge', 1000 + 100 * step))
        rig.server.set(42020, 640)
        rig.server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            rig.driver.apply(BatteryCommand('grid_charge', 2000), {})
        assert failure.value.reason == 'forcible_foreign' and not rig.server.writes


@pytest.mark.parametrize('lag', [8, 60])
def test_settings_shown_late_do_not_disturb_a_charge(lag):
    with controlled(soc=30) as rig:
        rig.server.lag = lag
        rig.send(CHARGE)
        rig.wait(600, CHARGE)
        rig.wait(600, BatteryCommand('grid_charge', 2000))
        assert rig.server.ac == -2000 and rig.server.writes == [*STARTED, (42020, 2000)]
        rig.wait(600, HOLD)
        assert rig.limits() == (2500, 0)


def test_a_lower_charging_power_does_not_wait_until_the_start_is_shown():
    with controlled(soc=30) as rig:
        rig.server.lag = 40
        rig.send(CHARGE)
        rig.send(BatteryCommand('grid_charge', 500))
        assert rig.server.ac == -500
        rig.wait(600, BatteryCommand('grid_charge', 500))
        assert rig.server.ac == -500 and len(rig.server.writes) == 3


def test_a_notice_ends_with_the_charge_also_where_the_limits_are_not_shown():
    with controlled('venus_d', soc=30, battery_max_charge_w=2000, battery_max_discharge_w=2000) as rig:
        rig.send(CHARGE)
        rig.server.refused[42000] = 'ignored'
        rig.release()
        rig.wait(1200)
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        # Ended in the app.
        rig.server.set(42000, REMOTE_OFF)
        rig.wait(300)
        assert not rig.driver.telemetry_status and rig.driver.limits_held is False


def test_the_write_monitor_gets_the_name_and_value_of_every_write():
    with controlled() as rig:
        reported = []
        rig.driver.write_listener = lambda setting, value: reported.append((setting, value))
        rig.send(HOLD)
        rig.send(CHARGE)
        rig.release()
        assert reported == [('max_discharge_power', 0), ('remote_mode', REMOTE_ON), ('forcible_charge_power', 1500),
                            ('forcible_command', 1), ('forcible_command', 0), ('operating_mode', 1),
                            ('remote_mode', REMOTE_OFF), ('max_discharge_power', 2500)]
        assert not rig.driver.write_durability.volatile
