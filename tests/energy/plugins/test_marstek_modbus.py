"""Marstek Venus storages: measurements, limits and grid charging over a local Modbus TCP emulator."""
from contextlib import ExitStack, contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import patch
from zlib import crc32

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import marstek_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings, modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.common import NOW
from helpers.marstek_modbus import REMOTE_OFF, REMOTE_ON, mac, marstek, restarted, text
from helpers.storage_group import storage_group

LIMITS = (44002, 44003)
SETTLE_S = plugin.MarstekLimits.SETTLE_S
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

        def send(command, later=1):
            """The command a moment after the last action: what is read right before a write is read anew."""
            now[0] += later
            server.tick(later)
            server.writes.clear()
            rig.driver.apply(command, {})
            return list(server.writes)

        def release(later=1):
            now[0] += later
            server.tick(later)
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
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]):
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


def refused(action, reason):
    """The action fails for this reason."""
    with pytest.raises(ModbusError) as failure:
        action()
    assert failure.value.reason == reason
    return failure.value


def notices(rig):
    return [(notice['scope'].rsplit('/', 1)[1], notice['details']['reason']) for notice in rig.driver.telemetry_status]


# Limits

@pytest.mark.parametrize('model', ['venus_e3', 'venus_e'])
def test_the_storage_regulates_itself_until_a_limit_is_needed(model):
    with controlled(model, surplus=-900) as rig:
        assert not rig.send(FREE) and rig.driver.limits_held is False and rig.driver.power_limits({}) == (2500, 2500)
        assert rig.send(HOLD) == [(44003, 0)] and rig.server.ac == 0
        assert rig.driver.limits_held and dict(rig.driver.held_settings) == OWN
        rig.wait(900, HOLD)
        assert rig.server.writes == [(44003, 0)]
        assert rig.send(FREE) == [(44003, 2500)] and rig.server.ac == 900
        rig.wait(SETTLE_S + 60, FREE)
        assert rig.driver.limits_held is False and rig.server.writes == [(44003, 2500)]


@pytest.mark.parametrize('command,written', [
    (BatteryCommand('limits', 1270, 2500), [(44002, 1250)]), (BatteryCommand('limits', 49, 2500), [(44002, 0)]),
    (BatteryCommand('limits', 849, 2230), [(44003, 2150), (44002, 750)]),
    (BatteryCommand('block_discharge', 1000, 2000), [(44003, 0), (44002, 1000)]),
    (BatteryCommand('grid_charge', 99, 500), [(44003, 0), (44002, 50)]),
    (REST, [(44003, 0), (44002, 0)])])
def test_a_limit_is_a_multiple_of_50_w_but_no_power_class(command, written):
    with controlled() as rig:
        assert rig.send(command) == written


def test_small_changes_are_not_written_and_a_second_raise_waits_but_a_cut_does_not():
    def limited(watts):
        return BatteryCommand('limits', 2500, watts)

    with controlled() as rig:
        assert rig.send(limited(1000)) == [(44003, 1000)]
        assert not rig.send(limited(960)) and not rig.send(limited(1099)) and rig.send(limited(900)) == [(44003, 900)]
        assert rig.send(limited(1000)) == [(44003, 1000)] and not rig.send(limited(1500))
        assert rig.send(limited(500)) == [(44003, 500)] and rig.send(limited(50)) == [(44003, 50)]
        # A block is always worth it.
        assert rig.send(limited(0)) == [(44003, 0)]
        rig.wait(plugin.RAISE_S - 30, limited(2450))
        assert rig.server.writes == [(44003, 0)]
        rig.wait(30, limited(2450))
        assert rig.server.writes[1:] == [(44003, 2450)]
        rig.wait(plugin.RAISE_S)
        # The user's own limit is always worth a write.
        assert rig.send(FREE) == [(44003, 2500)]


def test_a_wavering_limit_is_written_at_most_100_times_a_day():
    with controlled() as rig:
        count = 0
        for turn in range(200):
            rig.wait(150)
            rig.wait(150)
            count += len(rig.send(BatteryCommand('limits', 2500, 500 if turn % 2 else 1500)))
        assert count == plugin.DAY_WRITES and rig.limits() == (2500, 500)
        assert rig.send(BatteryCommand('limits', 2500, 300)) == [(44003, 0)] and rig.release() == [(44003, 2500)]
        rig.wait(plugin.DAY_S, step=3600)
        assert rig.send(BatteryCommand('limits', 2500, 700)) == [(44003, 700)]


def test_without_a_change_the_number_of_writes_does_not_matter():
    with controlled() as rig:
        rig.send(FREE)
        rig.driver.limits.writes[44003].extend([1000.] * plugin.DAY_WRITES)
        assert not rig.send(FREE) and rig.limits() == (2500, 2500)


def test_a_small_difference_to_a_limit_above_the_entered_power_is_written():
    with controlled(battery_max_discharge_w=2480) as rig:
        assert rig.send(BatteryCommand('limits', 2500, 2470)) == [(44003, 2450)]


def test_what_does_not_change_is_read_once_a_minute_and_once_more_before_a_write():
    def limits_read(action):
        rig.server.requests.clear()
        action()
        return sum(register == 44002 for _, register, _ in rig.server.requests)

    with controlled() as rig:
        # What the controller asks for is enough for the command after it.
        assert limits_read(lambda: rig.driver.power_limits({})) == 1 and limits_read(lambda: rig.send(FREE, 30)) == 0
        assert limits_read(lambda: rig.send(HOLD)) == 1 and limits_read(lambda: rig.send(HOLD, 30)) == 0
        assert limits_read(lambda: rig.send(HOLD, 31)) == 1


def test_a_write_that_was_sent_twice_counts_twice():
    with controlled() as rig:
        rig.send(FREE)
        # The storage closes the connection, maybe after it has carried out the request.
        rig.server.refused[44003] = 'landed'
        refused(lambda: rig.send(HOLD), 'connection_closed')
        assert len(rig.driver.limits.writes[44003]) == 2
        rig.server.refused[44003] = 4
        refused(lambda: rig.send(HOLD), 'rejected')
        assert len(rig.driver.limits.writes[44003]) == 2


@pytest.mark.parametrize('lag', [0, 60])
def test_the_release_is_sent_and_ends_once_the_storage_shows_the_users_limits(lag):
    with controlled(settings={44002: 1500}, battery_max_charge_w=1500) as rig:
        rig.server.lag = lag
        rig.send(REST)
        assert rig.release() == [(44003, 2500), (44002, 1500)]
        assert rig.driver.limits_held and not rig.release()
        rig.wait(SETTLE_S + 90)
        assert rig.driver.limits_held is False and not rig.server.writes and rig.limits() == (1500, 2500)


def test_a_limit_without_a_readback_is_written_again_a_few_times_and_reported_whatever_the_other_one_does():
    with controlled() as rig:
        rig.server.refused[44003] = 'ignored'
        rig.send(HOLD)
        for turn in range(12):
            # The other limit changes all the time.
            rig.wait(60, BatteryCommand('block_discharge', 1000 if turn % 2 else 1500))
        assert [write for write in rig.server.writes if write[0] == 44003] == [(44003, 0)] * 4
        assert notices(rig) == [('readback', 'settings_unconfirmed')]
        # The release has repetitions of its own.
        rig.server.set(44003, 0)
        rig.release()
        rig.wait(4 * SETTLE_S)
        assert [write for write in rig.server.writes if write[0] == 44003] == [(44003, 2500)] * 4


def test_a_reading_repeats_no_limit_while_control_is_on():
    with controlled() as rig:
        rig.server.refused[44003] = 'ignored'
        rig.send(HOLD)
        rig.wait(3 * SETTLE_S)
        assert rig.server.writes == [(44003, 0)]


# The power class of a storage at a socket, and what the user chooses in the app

@pytest.mark.parametrize('restart', [False, True])
def test_a_lower_entered_power_holds_from_the_first_command_on_and_after_the_release(restart):
    with controlled(battery_max_discharge_w=800, surplus=-1900) as rig:
        assert rig.driver.power_limits({}) == (2500, 800)
        assert rig.send(BatteryCommand('limits', 2500, 800)) == [(44003, 800)] and rig.server.ac == 800
        if restart:
            rig.restart()
        rig.send(HOLD)
        # Also when control was switched off and the entered powers are gone.
        rig.restart(remote_control=False, battery_max_charge_w=None, battery_max_discharge_w=None)
        assert rig.release() == [(44003, 800), (44002, 2500)]
        rig.wait(SETTLE_S + 60)
        rig.restart()
        assert rig.driver.limits_held is False and not rig.send(FREE)


def test_without_a_lower_limit_of_the_plugin_nothing_is_given_back():
    with controlled(battery_max_discharge_w=800) as rig:
        rig.send(FREE)
        assert not rig.release() and rig.limits() == (2500, 800)


def test_a_lower_limit_in_the_storage_is_the_users():
    with controlled(settings={44003: 800}) as rig:
        assert not rig.send(FREE) and rig.driver.power_limits({}) == (2500, 800)
        assert rig.send(BatteryCommand('limits', 2500, 1000)) == [] and rig.send(HOLD) == [(44003, 0)]
        assert rig.driver.power_limits({}) == (2500, 800) and rig.release() == [(44003, 800)]


def test_a_limit_above_what_a_model_can_have_counts_as_the_entered_one():
    with controlled('venus_e3', {44002: 9000}, battery_max_charge_w=1500) as rig:
        assert rig.send(FREE) == [(44002, 1500)] and rig.release() == []


def test_a_lower_power_entered_while_the_limits_are_held_counts_for_the_release():
    with controlled() as rig:
        rig.send(HOLD)
        rig.restart(battery_max_discharge_w=800)
        assert rig.release() == [(44003, 800), (44002, 2500)]


@pytest.mark.parametrize('entered,chosen', [(2500, 800), (2500, 2200), (800, 2500)])
@pytest.mark.parametrize('restart', [False, True])
def test_a_power_class_chosen_in_the_app_meanwhile_stays(entered, chosen, restart):
    with controlled(battery_max_discharge_w=entered) as rig:
        rig.send(HOLD)
        rig.wait(SETTLE_S + 60, HOLD)
        if restart:
            rig.restart()
        rig.server.set(44003, chosen)
        # An empty answer is no reason to write the former one. After a restart both limits may be 0.
        rig.server.stale[44002] = plugin.DOUBTS - restart
        with pytest.raises(DeviceReadError) if not restart else nullcontext():
            rig.release(61)
        # The one from before the first command may be shown for a while, so what was entered counts again.
        chosen = min(entered, chosen) if restart else chosen
        assert (2500, chosen) == rig.limits()
        assert not [write for write in rig.release() if write[0] == 44003] and rig.limits() == (2500, chosen)
        rig.wait(SETTLE_S + 60)
        assert rig.driver.limits_held is False and rig.limits() == (2500, chosen)


def test_a_limit_that_something_else_replaces_ends_the_control():
    with controlled() as rig:
        rig.send(HOLD)
        rig.wait(SETTLE_S + 60, HOLD)
        rig.server.set(44003, 800)
        refused(lambda: rig.send(HOLD, 61), 'forcible_foreign')
        assert not rig.server.writes and not rig.release()


def test_after_a_restart_a_higher_limit_is_no_limit_of_this_plugin():
    with controlled(settings={44003: 800}) as rig:
        rig.send(HOLD)
        rig.restart()
        # Set over Modbus by something else, so it is no power class.
        rig.server.set(44003, 1500)
        assert rig.release() == [(44003, 1500), (44002, 2500)]


@pytest.mark.parametrize('before', [2500, 1350])
def test_a_restart_right_after_a_lower_power_was_set_does_not_take_the_former_one_for_a_choice(before):
    with controlled(settings={44003: before}, battery_max_discharge_w=800) as rig:
        rig.server.lag = 60
        assert rig.send(FREE) == [(44003, 800)]
        rig.restart()
        assert rig.send(FREE, 10) == [(44003, 800), (44002, 2500)] and rig.driver.held_settings == {
            **OWN, 'max_discharge_power': 800}
        # Later it is one.
        rig.wait(2 * SETTLE_S, FREE)
        rig.server.set(44003, 2200)
        rig.wait(120)
        assert not rig.release() and rig.limits() == (2500, 2200)


def test_a_higher_power_chosen_after_a_restart_stays():
    with controlled(settings={44003: 2500}, battery_max_discharge_w=800) as rig:
        rig.send(FREE)
        rig.restart()
        rig.send(FREE, 10)
        rig.server.set(44003, 2500)
        rig.wait(3 * SETTLE_S)
        assert rig.limits() == (2500, 2500) and not rig.release()


def test_after_a_restart_a_limit_of_this_plugin_is_told_from_a_power_class():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 2500, 700))
        rig.restart()
        assert rig.release() == [(44003, 2500), (44002, 2500)]
        rig.wait(SETTLE_S + 60)
        assert rig.driver.limits_held is False


@pytest.mark.parametrize('settings', [{44002: 0}, {44003: 0}, {44002: 0, 44003: 0}])
@pytest.mark.parametrize('held', [False, True, None])
def test_a_block_that_nobody_knows_about_is_left_to_the_user(settings, held):
    with controlled(settings=settings) as rig:
        rig.driver.limits_held = held
        if len(settings) == 2:
            # Nothing but zeros may be empty answers, so control only pauses for a while.
            for _ in range(4):
                assert brief_device_failure(refused(lambda: rig.send(FREE, 30), 'invalid_response'))
        for command in (FREE, HOLD, CHARGE):
            refused(lambda command=command: rig.send(command, 30), 'power_limits_invalid')
        assert not rig.server.writes and rig.driver.limits_held is held


@pytest.mark.parametrize('name,register', [('max_charge_power', 44002), ('max_discharge_power', 44003)])
def test_a_remembered_block_is_not_the_users_either(name, register):
    # As when something else has blocked the storage while this plugin had limits in it.
    with controlled(settings={register: 0}) as rig:
        rig.driver.hold_limits(True, {'max_charge_power': 2500, 'max_discharge_power': 2500, name: 0,
                                      'device': OWN['device']})
        for command in (FREE, HOLD, CHARGE):
            refused(lambda command=command: rig.send(command), 'power_limits_invalid')
        assert not rig.server.writes


@pytest.mark.parametrize('held', [
    {}, {'max_charge_power': 2500, 'max_discharge_power': 32000}, {'max_charge_power': 2500, 'max_discharge_power': 0}])
def test_a_release_without_usable_values_writes_nothing(held):
    values = {'remote_control': False, 'battery_max_charge_w': None, 'battery_max_discharge_w': None}
    with controlled(settings={44003: 700}, **values) as rig:
        rig.driver.hold_limits(True, {**held, 'device': OWN['device']} if held else {})
        if held.get('max_discharge_power') == 0:
            return
        refused(rig.release, 'power_limits_invalid')
        assert not rig.server.writes and rig.driver.limits_held


def test_a_command_without_usable_values_takes_the_limits_in_the_storage_for_the_users():
    with controlled(settings={44003: 800}) as rig:
        rig.driver.limits_held = True
        assert rig.send(HOLD) == [(44003, 0)] and rig.release() == [(44003, 800)]


@pytest.mark.parametrize('held', [False, True, None])
@pytest.mark.parametrize('register', LIMITS)
def test_a_limit_that_may_be_left_of_this_plugin_is_not_taken_for_the_users(register, held):
    # As after a new address of the storage, or without the remembered values.
    with controlled(settings={register: 700}) as rig:
        rig.driver.limits_held = held
        for command in (FREE, HOLD, CHARGE):
            assert not pauses_control(refused(lambda command=command: rig.send(command), 'power_limits_invalid'))
            assert not rig.server.writes and rig.driver.limits_held is held
        # The user chooses the power class in the app again.
        rig.server.set(register, 800)
        assert rig.send(REST, 61) == [(44003, 0), (44002, 0)]
        assert set(rig.release()) == {(register, 800), (sum(LIMITS) - register, 2500)}


def test_a_remembered_limit_stays_the_users_when_more_is_entered():
    with controlled(settings={44002: 1500}, battery_max_charge_w=1500) as rig:
        rig.send(REST)
        rig.restart(battery_max_charge_w=2500)
        assert rig.send(FREE) == [(44003, 2500), (44002, 1500)]


@pytest.mark.parametrize('field,register', [('battery_max_charge_w', 44002), ('battery_max_discharge_w', 44003)])
@pytest.mark.parametrize('watts', [1500, 2000])
def test_a_limit_the_user_has_entered_or_one_above_is_the_users(field, register, watts):
    with controlled(settings={register: watts}, **{field: 1500}) as rig:
        assert rig.send(REST) == [(44003, 0), (44002, 0)]


def test_the_limits_are_given_back_after_control_was_switched_off():
    with controlled() as rig:
        rig.send(REST)
        rig.restart(remote_control=False, battery_max_charge_w=None, battery_max_discharge_w=None)
        assert rig.release() == [(44003, 2500), (44002, 2500)]


# Empty answers

def test_both_limits_at_0_are_only_believed_at_a_command_of_this_plugin():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.stale[44002] = plugin.DOUBTS
        with pytest.raises(DeviceReadError) as failure:
            rig.send(HOLD, 61)
        assert brief_device_failure(failure.value) and not rig.send(HOLD)
        assert rig.send(REST) == [(44002, 0)]
        rig.wait(SETTLE_S + 60, REST)
        rig.restart()
        assert rig.send(REST) == [(44003, 0), (44002, 0)]
        rig.wait(SETTLE_S + 60, REST)
        # The former limits may be shown for a while.
        rig.server.lag = 100
        assert rig.send(FREE) == [(44003, 2500), (44002, 2500)] and not rig.send(FREE, 61)


def test_a_storage_that_goes_on_showing_a_block_is_reported_as_blocked():
    with controlled() as rig:
        rig.send(FREE)
        for register in LIMITS:
            rig.server.set(register, 0)
        for _ in range(2):
            refused(lambda: rig.send(FREE, 61), 'invalid_response')
        refused(lambda: rig.send(FREE, 61), 'power_limits_invalid')


def test_empty_answers_are_no_proof_of_a_release():
    with controlled() as rig:
        rig.send(REST)
        rig.release()
        rig.server.stale[44002] = 10**6
        rig.wait(kept_settings.UNREAD_S + SETTLE_S)
        assert rig.driver.limits_held and notices(rig) == [('readback', 'settings_unconfirmed')]
        rig.server.stale.clear()
        rig.wait(120)
        assert rig.driver.limits_held is False and not notices(rig)


# Models that do not show their limits

@pytest.mark.parametrize('model,most', [('venus_d', 2200), ('venus_a', 1200)])
def test_where_the_limits_are_not_shown_the_entered_powers_are_set_first_and_given_back_twice(model, most):
    entered = {'battery_max_charge_w': most, 'battery_max_discharge_w': 800}
    with controlled(model, {44002: 1200, 44003: 1200}, **entered) as rig:
        own = [(44003, 800), (44002, most)]
        assert rig.driver.power_limits({}) == (most, 800)
        assert rig.send(FREE) == own
        rig.wait(2 * SETTLE_S + 60, FREE)
        assert rig.server.writes == own * 2 and rig.driver.limits_held is False
        assert not rig.send(FREE) and rig.send(HOLD) == [(44003, 0)]
        rig.wait(2 * SETTLE_S, HOLD)
        assert rig.server.writes == [(44003, 0)] and rig.release() == own[:1]
        rig.wait(3 * SETTLE_S)
        assert rig.server.writes == own[:1] * 2 and rig.driver.limits_held is False


def test_where_the_limits_are_not_shown_a_refused_repetition_does_not_replace_the_other_one():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(REST)
        rig.server.refused.update({44002: 'ignored', 44003: 'ignored'})
        rig.release()
        rig.server.refused = {44003: 4}
        rig.wait(SETTLE_S + 30)
        assert rig.limits() == (2200, 0)
        rig.server.refused.clear()
        rig.wait(SETTLE_S)
        assert rig.limits() == (2200, 2200)
        rig.wait(SETTLE_S + 60)
        assert rig.driver.limits_held is False


def test_where_the_limits_are_not_shown_a_limit_without_an_answer_is_unknown():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(FREE)
        rig.server.refused[44003] = 'landed'
        refused(lambda: rig.send(HOLD), 'connection_closed')
        rig.server.refused.clear()
        rig.wait(SETTLE_S + 60)
        assert rig.driver.limits_held and rig.release() == [(44003, 2200)]
        rig.restart()
        # Nothing is known about what the storage has right after a restart.
        rig.server.refused[44003] = 'landed'
        refused(rig.release, 'connection_closed')
        rig.server.refused.clear()
        assert rig.release() == [(44003, 2200)]
        rig.wait(3 * SETTLE_S)
        assert rig.driver.limits_held is False


def test_where_the_limits_are_not_shown_time_does_not_confirm_a_limit_without_an_answer():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(FREE)
        rig.wait(3 * SETTLE_S, FREE)
        rig.server.refused[44003] = 'lost'
        refused(lambda: rig.send(HOLD), 'connection_closed')
        rig.server.refused.clear()
        rig.wait(SETTLE_S + 60)
        assert rig.send(HOLD) == [(44003, 0)]


def test_where_the_limits_are_not_shown_another_storage_gets_the_entered_powers_as_well():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(FREE)
        rig.wait(3 * SETTLE_S, FREE)
        assert rig.driver.limits_held is False and not rig.send(FREE)
        rig.server.registers.update(mac('venus_d', '00005E005302'))
        assert rig.send(FREE, 61) == [(44003, 2200), (44002, 2200)]
        rig.wait(3 * SETTLE_S, FREE)
        assert rig.server.writes == [(44003, 2200), (44002, 2200)] * 2 and rig.driver.limits_held is False


# The discharge the control relies on

def needing(watts, most=2500, charge=0):
    return BatteryCommand('limits', charge, most, required_discharge_w=watts)


def test_a_discharge_the_control_relies_on_does_not_wait_but_the_charge_does():
    with controlled(surplus=-2000) as rig:
        rig.send(REST)
        rig.send(BatteryCommand('limits', 500, 500))
        assert rig.send(needing(1400.5, 1400.5, 1500)) == [(44003, 1401)] and rig.server.ac == 1401
        # Never one of the power classes.
        assert rig.send(needing(2199.5, 2200)) == [(44003, 2201), (44002, 0)]
        assert not rig.send(needing(1500, 2150))
        # Control tells the driver only then what it relies on.
        assert rig.driver.uses_dispatch_context
    with controlled(settings={44003: 2200}) as rig:
        rig.send(REST)
        assert rig.send(needing(2199.5, 2199.5)) == [(44003, 2200)]


@pytest.mark.parametrize('settings,entered', [({44003: 800}, 2500), ({}, 800)])
def test_a_discharge_beyond_the_users_limit_is_refused(settings, entered):
    with controlled(settings=settings, battery_max_discharge_w=entered) as rig:
        assert brief_device_failure(refused(lambda: rig.send(needing(1400)), 'not_acknowledged'))
        assert not rig.server.writes and rig.send(needing(800, 2000)) in ([(44002, 0)], [(44003, 800), (44002, 0)])


def test_a_discharge_that_cannot_be_written_any_more_today_is_refused():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 2500, 500))
        rig.driver.limits.writes[44003].extend([1000.] * plugin.DAY_WRITES)
        refused(lambda: rig.send(needing(900)), 'not_acknowledged')
        # A lower limit cannot be written either, only the block.
        refused(lambda: rig.send(needing(400, 400)), 'not_acknowledged')
        assert not rig.server.writes


def test_a_discharge_that_the_storage_does_not_take_over_is_refused():
    with controlled() as rig:
        rig.send(HOLD)
        rig.wait(SETTLE_S + 60, HOLD)
        rig.server.refused[44003] = 'ignored'
        assert rig.send(needing(1400, charge=2500)) == [(44003, 2500)]
        for _ in range(SETTLE_S // 30):
            rig.wait(30, FREE)
        for _ in range(6):
            refused(lambda: rig.send(needing(1400, charge=2500), 61), 'not_acknowledged')


def test_where_the_limits_are_not_shown_a_block_without_an_answer_never_counts_as_set():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(BatteryCommand('limits', 2200, 1000))
        rig.restart()
        rig.server.refused[44003] = 'lost'
        refused(lambda: rig.send(HOLD), 'connection_closed')
        rig.server.refused.clear()
        rig.wait(2 * SETTLE_S)
        assert (44003, 0) in rig.send(HOLD)


def test_where_the_limits_are_not_shown_a_return_without_an_answer_never_counts_as_done():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(HOLD)
        rig.restart()
        rig.server.refused[44003] = 'lost'
        refused(rig.release, 'connection_closed')
        rig.wait(SETTLE_S + 30)
        assert rig.driver.limits_held
        rig.server.refused.clear()
        rig.release()
        rig.wait(3 * SETTLE_S)
        assert rig.driver.limits_held is False and rig.server.settings[44003] == 2200


def test_where_the_limits_are_not_shown_the_second_write_may_get_lost_after_a_restart():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(HOLD)
        rig.restart()
        rig.release()
        rig.server.refused[44003] = 'lost'
        rig.wait(SETTLE_S + 30)
        rig.server.refused.clear()
        rig.wait(4 * SETTLE_S)
        assert rig.driver.limits_held is False and rig.server.settings[44003] == 2200


def test_where_the_limits_are_not_shown_an_acknowledged_discharge_counts():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(HOLD)
        rig.wait(3 * SETTLE_S, HOLD)
        assert rig.send(needing(1400, 2200, 2200)) == [(44003, 2200)]
        assert not rig.send(needing(1400, 2200, 2200), SETTLE_S + 10)


# Which storage

@pytest.mark.parametrize('model', ['venus_e3', 'venus_e', 'venus_d'])
def test_another_storage_under_the_same_address_gets_no_release(model):
    with controlled(model, battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(HOLD)
        former = mac(model)
        rig.server.registers.update(mac(model, '00005E005302'))
        for act in (rig.release, lambda: rig.send(FREE, 61), lambda: rig.send(CHARGE)):
            refused(act, 'device_identity')
        assert not rig.server.writes and rig.driver.limits_held
        rig.server.registers.update(former)
        assert rig.release()[0][0] == 44003


def test_an_exchanged_storage_is_reported_and_the_new_one_controlled_from_the_start(caplog):
    with controlled() as rig:
        rig.send(HOLD)
        rig.send(CHARGE)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        rig.server.settings.update({44003: 800, 42000: REMOTE_OFF, 42010: 0})
        rig.server.history.update({key: [(0, value)] for key, value in rig.server.settings.items()})
        rig.server.writes.clear()
        for _ in range(9):
            if rig.driver.limits_held:
                rig.wait(30)
        assert not rig.server.writes and rig.driver.limits_held is False and 'device_exchanged' in caplog.text
        assert rig.send(CHARGE) == STARTED and rig.driver.failures == 0
        assert rig.send(HOLD) == [*STOPPED, (44003, 0)] and rig.release() == [(44003, 800)]


@pytest.mark.parametrize('answer', [2, 'lost', 'zeros'])
def test_a_storage_that_does_not_tell_which_one_it_is(answer):
    def silent():
        if answer == 'zeros':
            rig.server.registers.update(dict.fromkeys(range(30304, 30310), 0))
        else:
            rig.server.errors[30304] = answer

    with controlled() as rig:
        rig.send(HOLD)
        silent()
        # It may be another one than before.
        for act in (rig.release, lambda: rig.send(HOLD, 61)):
            assert brief_device_failure(refused(act, 'invalid_response')) and not rig.server.writes
        # It is asked again right away, not only after a minute.
        rig.server.errors.clear()
        rig.server.registers.update(mac('venus_e3'))
        assert not rig.send(HOLD)
    with controlled() as rig:
        silent()
        assert rig.send(HOLD) == [(44003, 0)] and rig.release() == [(44003, 2500)]
        assert 'device' not in rig.driver.held_settings


# Effect and foreign control

@pytest.mark.parametrize('model,ac,solar', [
    ('venus_e3', 1001, 0), ('venus_e3', -1001, 0), ('venus_d', 1401, 400), ('venus_d', -1001, 0)])
def test_a_limit_without_effect_is_sent_once_more_and_then_reported(model, ac, solar):
    command = BatteryCommand('limits', 700, 700)
    with controlled(model, battery_max_charge_w=2200, battery_max_discharge_w=2200, solar=solar) as rig:
        rig.send(command)
        rig.server.forced = ac - 1 if ac > 0 else ac + 1
        rig.wait(300, command)
        assert len(rig.server.writes) == 2
        rig.server.forced = ac
        rig.wait(120, command)
        assert len(rig.server.writes) == 4
        refused(lambda: rig.wait(90, command), 'readback_mismatch')


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
SLOW = [('venus_e3', FREE, BatteryCommand('limits', 700, 700), 2400), ('venus_e3', FREE, REST, -2400),
        ('venus_e3', CHARGE, REST, -2400), ('venus_d', FREE, BatteryCommand('limits', 700, 700), 2100),
        ('venus_d', FREE, REST, -2100)]


@pytest.mark.parametrize('model,before,command,start', SLOW)
def test_a_battery_that_comes_down_slowly_follows_the_limit(model, before, command, start):
    with controlled(model, battery_max_charge_w=2200, battery_max_discharge_w=2200, solar=300) as rig:
        rig.send(before)
        written = rig.send(command)
        for second in range(0, 320, 10):
            rest = max(0, abs(start) - 8 * second)
            rig.server.forced = rest if start > 0 else -rest
            rig.wait(10, command, step=10)
        # Nothing is sent once more.
        assert rig.server.forced == 0 and written and rig.server.writes == written


@pytest.mark.parametrize('model,before,command,power', SLOW)
def test_a_battery_whose_power_only_goes_up_and_down_ignores_the_limit(model, before, command, power):
    with controlled(model, battery_max_charge_w=2200, battery_max_discharge_w=2200, solar=300) as rig:
        rig.send(before)
        rig.send(command)
        begin = rig.server.now
        with pytest.raises(ModbusError) as failure:
            for turn in range(60):
                rig.server.forced = power + (200 if turn % 2 else -200)
                rig.wait(10, command, step=10)
        assert failure.value.reason == 'readback_mismatch'
        assert rig.server.now - begin <= kept_settings.EFFECT_S + 20


@pytest.mark.parametrize('model', ['venus_e3', 'venus_d'])
@pytest.mark.parametrize('power,reported', [(101, True), (-101, True), (100, False), (-100, False)])
def test_a_block_without_effect_is_noticed_with_a_small_power_as_well(model, power, reported):
    with controlled(model, battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(REST)
        rig.server.forced = power
        with pytest.raises(ModbusError) if reported else nullcontext():
            rig.wait(300, REST)


@pytest.mark.parametrize('impossible', [{30006: 0x7FFF}, {30038: 0xFFFF}])
def test_a_value_that_is_missing_once_does_not_hide_a_limit_without_effect(impossible):
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(REST)
        rig.server.forced, shown = 900, rig.server.shown
        with pytest.raises(ModbusError) as failure:
            for turn in range(12):
                words = impossible if turn % 3 == 2 else {}
                with patch.object(rig.server, 'shown', side_effect=lambda key, words=words: words.get(key, shown(key))):
                    rig.wait(15, REST, step=15)
        assert failure.value.reason == 'readback_mismatch'


def test_the_storages_own_regulation_is_not_judged():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(HOLD)
        rig.server.forced = -2600
        rig.wait(600, HOLD)


def test_a_storage_with_nothing_to_tell_about_its_remote_control_can_take_the_place_of_another_one():
    with controlled() as rig:
        rig.send(FREE)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        rig.server.set(42000, 0)
        assert rig.send(HOLD, 61) == [(44003, 0)]


@pytest.mark.parametrize('settings,reason', [
    ({42000: REMOTE_ON}, 'forcible_foreign'), ({43000: 2}, 'storage_mode')])
def test_a_storage_that_something_else_drives_is_not_commanded(settings, reason):
    with controlled(settings=settings) as rig:
        for command in (HOLD, FREE, CHARGE):
            refused(lambda command=command: rig.send(command), reason)
        assert not rig.release() and not rig.server.writes


def test_another_control_is_looked_for_before_every_write_and_once_a_minute():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(42000, REMOTE_ON)
        assert not rig.send(HOLD)
        for act in (lambda: rig.send(REST), lambda: rig.send(HOLD, 60)):
            refused(act, 'forcible_foreign')
        assert not rig.server.writes and rig.release() == [(44003, 2500)]


@pytest.mark.parametrize('register', [42000, 43000])
def test_an_empty_answer_is_neither_the_mode_manual_nor_the_end_of_another_control(register):
    with controlled() as rig:
        rig.send(FREE)
        rig.server.stale[register] = plugin.DOUBTS - 1
        assert rig.send(HOLD) == [(44003, 0)]
        rig.server.stale[register] = plugin.DOUBTS
        assert pauses_control(refused(lambda: rig.send(REST), 'invalid_response'))


def test_the_mode_manual_counts_once_it_is_shown_for_a_while():
    with controlled(settings={43000: 0}) as rig:
        for _ in range(2):
            for _ in range(4):
                assert pauses_control(refused(lambda: rig.send(HOLD, 30), 'invalid_response'))
            refused(lambda: rig.send(HOLD, 30), 'storage_mode')
            assert not rig.server.writes and not rig.release()
            # Another time it is new again.
            rig.server.set(43000, 1)
            assert not rig.send(FREE, 61)
            rig.server.set(43000, 0)
            rig.driver.limits_held = False


def test_nothing_but_zeros_does_not_tell_who_drives_the_storage():
    with controlled(settings={42000: 0, 43000: 0}) as rig:
        for _ in range(3):
            assert brief_device_failure(refused(lambda: rig.send(HOLD, 30), 'invalid_response'))
        rig.server.set(43000, 1)
        assert rig.send(HOLD, 30) == [(44003, 0)]
        # Each time anew, and later it is the mode manual.
        rig.server.set(43000, 0)
        for _ in range(4):
            refused(lambda: rig.send(REST, 30), 'invalid_response')
        refused(lambda: rig.send(REST, 30), 'storage_mode')


def test_a_storage_that_never_tells_its_remote_control_is_controlled_nevertheless():
    with controlled(settings={42000: 0}) as rig:
        assert rig.send(HOLD) == [(44003, 0)]


@pytest.mark.parametrize('fault', ['lost', 'landed', 6])
def test_a_limit_without_an_answer_is_sent_again(fault):
    with controlled() as rig:
        for act in (lambda: rig.send(HOLD), rig.release):
            rig.server.refused[44003] = fault
            with pytest.raises(ModbusError) as failure:
                act()
            assert brief_device_failure(failure.value) and rig.driver.limits_held
            rig.server.refused.clear()
            assert len(act()) == 1
        assert rig.limits() == (2500, 2500)


# Charging from the grid

def test_grid_charging_needs_its_own_switch():
    with controlled(grid_charge_supported=False) as rig:
        assert rig.driver.features.grid_charge and not rig.driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            rig.send(CHARGE)
        assert not rig.server.requests


def charging(watts):
    return BatteryCommand('grid_charge', watts)


def test_a_charge_starts_follows_the_command_and_ends():
    with controlled() as rig:
        assert rig.driver.grid_charge_available and rig.send(CHARGE) == STARTED and rig.server.ac == -1500
        assert dict(rig.driver.held_settings) == {**OWN, 'forcible_command': 1500}
        rig.wait(300, CHARGE)
        assert rig.server.writes == STARTED and not rig.send(charging(1599))
        # An empty answer is neither another power nor one that is not taken over.
        rig.server.stale[42020] = plugin.DOUBTS
        assert not rig.send(charging(1599))
        assert rig.send(charging(1600)) == [(42020, 1600)] and rig.send(charging(1590)) == [(42020, 1590)]
        assert rig.send(charging(9000)) == [(42020, 2500)]
        assert rig.send(HOLD) == [*STOPPED, (44003, 0)] and rig.server.ac == 0
        rig.wait(SETTLE_S + 60, HOLD)
        assert dict(rig.driver.held_settings) == OWN and rig.release() == [(44003, 2500)]


def test_too_little_power_for_a_charge_holds_the_charge():
    with controlled(settings={44002: 700}, battery_max_charge_w=700) as rig:
        assert rig.send(charging(plugin.STEP_W - 1)) == [(44003, 0), (44002, 50)]
        rig.wait(300)
        assert rig.send(charging(1500)) == [(44002, 700), (42000, REMOTE_ON), (42020, 700), (42010, 1)]


def test_a_charge_that_changes_no_limit_leaves_only_itself_to_be_ended():
    with controlled(battery_max_discharge_w=800) as rig:
        # The power class entered holds during a charge as well.
        assert rig.send(CHARGE) == [(44003, 800), *STARTED] and rig.release() == STOPPED
        assert rig.driver.limits_held and not rig.release()
        rig.wait(SETTLE_S + 60)
        assert rig.driver.limits_held is False and not rig.server.writes


OLD = [{42010: 1, 42020: 2500}, {42010: 2}, {42020: 2500}]


@pytest.mark.parametrize('settings', OLD)
def test_what_is_left_of_another_control_is_cleared_before_the_remote_control_is_on(settings):
    with controlled(settings=settings) as rig:
        assert rig.send(charging(700)) == [*([(42010, 0)] if 42010 in settings else []), (42000, REMOTE_ON),
                                           (42020, 700), (42010, 1)]


@pytest.mark.parametrize('settings', OLD)
@pytest.mark.parametrize('register', [42010, 42020])
@pytest.mark.parametrize('fault', ['landed', 'ignored', 4])
def test_what_is_left_of_another_control_never_takes_effect(settings, register, fault):
    with controlled(settings=settings) as rig:
        rig.server.refused[register] = fault
        with pytest.raises((ModbusError, GridChargeUnavailable)):
            rig.send(charging(700))
            assert rig.server.ac in (0, -700)
            for _ in range(20):
                rig.wait(30, charging(700))
                assert rig.server.ac in (0, -700)
        assert rig.server.ac in (0, -700)
        # Control goes on, and the end of the attempt is seen to.
        rig.server.refused.clear()
        rig.send(HOLD)
        rig.wait(2 * SETTLE_S + 60, HOLD)
        assert dict(rig.driver.held_settings) == OWN and rig.server.settings[42000] == REMOTE_OFF


def test_an_old_command_that_cannot_be_cleared_only_prevents_the_charge():
    with controlled(settings=OLD[0]) as rig:
        # Without the remote control this storage takes no command.
        rig.server.locked = True
        with pytest.raises(GridChargeUnavailable):
            rig.send(CHARGE)
        assert rig.send(HOLD) == [(44003, 0)] and rig.server.settings[42000] == REMOTE_OFF
        rig.wait(SETTLE_S + 60, HOLD)
        assert dict(rig.driver.held_settings) == OWN


@pytest.mark.parametrize('zeros', [plugin.DOUBTS, 2 * plugin.DOUBTS])
def test_a_charge_only_starts_once_its_power_is_shown(zeros):
    with controlled(settings={42020: 2500}) as rig:
        rig.server.refused[42020] = 'ignored'
        # Empty answers are no confirmation.
        rig.server.stale[42020] = zeros
        rig.send(charging(700))
        rig.wait(plugin.IDLE_S - 30, charging(700))
        assert (42010, 1) not in rig.server.writes and rig.server.ac == 0
        with pytest.raises(GridChargeUnavailable):
            rig.wait(60, charging(700))
        assert rig.server.settings[42000] == REMOTE_OFF and not rig.driver.grid_charge_available


@pytest.mark.parametrize('lag', [10, 60, 100])
def test_settings_shown_late_do_not_disturb_a_charge(lag):
    with controlled(settings={42020: 2500}) as rig:
        rig.server.lag = lag
        rig.send(CHARGE)
        rig.wait(900, CHARGE, step=10)
        assert rig.server.ac == -1500 and rig.server.writes[-1] == (42010, 1)
        rig.send(charging(1000))
        rig.wait(900, charging(1000), step=10)
        assert rig.server.ac == -1000 and rig.server.writes == [(42020, 1000)]
        rig.send(HOLD)
        rig.wait(900, HOLD, step=10)
        assert rig.server.writes == [*STOPPED, (44003, 0)] and 'forcible_command' not in rig.driver.held_settings


def test_a_lower_power_does_not_wait_until_the_start_is_shown():
    with controlled() as rig:
        rig.server.lag = 30
        rig.send(CHARGE)
        rig.wait(40, CHARGE, step=10)
        assert rig.server.writes == STARTED and not rig.send(charging(2000))
        assert rig.send(charging(1000)) == [(42020, 1000)]


@pytest.mark.parametrize('fault', ['lost', 'landed', 6])
@pytest.mark.parametrize('register', [42000, 42010, 42020])
def test_a_step_of_a_charge_without_an_answer_is_sent_again(fault, register):
    with controlled() as rig:
        for command, power in ((CHARGE, -1500), (charging(900), -900), (HOLD, 0)):
            rig.server.refused[register] = fault
            asked = {-1500: (42000, 42010, 42020), -900: (42020,), 0: (42000, 42010)}[power]
            with pytest.raises(ModbusError) if register in asked else nullcontext():
                rig.send(command)
            rig.server.refused.clear()
            rig.send(command)
            assert rig.server.ac == power
        assert rig.server.settings[42000] == REMOTE_OFF


def test_a_changed_power_that_is_not_taken_over_ends_the_charge():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.refused[42020] = 'ignored'
        rig.send(charging(700))
        rig.wait(SETTLE_S - 30, charging(700))
        assert rig.server.writes == [(42020, 700)]
        with pytest.raises(GridChargeUnavailable):
            rig.wait(60, charging(700))
        assert rig.server.writes[1:] == STOPPED


def test_a_power_that_changes_all_the_time_does_not_hide_that_none_is_taken_over():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.lag = 45
        for turn in range(30):
            rig.wait(30, charging(1000 if turn % 2 else 2000))
        rig.server.refused[42020] = 'ignored'
        with pytest.raises(GridChargeUnavailable):
            for turn in range(10):
                rig.wait(30, charging(500 if turn % 2 else 700))
        assert turn < 7 and rig.server.settings[42000] == REMOTE_OFF


def test_a_charge_that_the_storage_ends_early_is_given_up_and_a_long_one_started_again():
    with controlled() as rig:
        rig.server.ends = 15
        for attempt in range(plugin.ATTEMPTS):
            assert rig.driver.grid_charge_available
            rig.send(CHARGE)
            rig.wait(SETTLE_S - 30, CHARGE)
            with pytest.raises(GridChargeUnavailable):
                rig.wait(60, CHARGE)
            assert not rig.driver.grid_charge_available and rig.server.settings[42000] == REMOTE_OFF
            rig.wait(plugin.RETRY_S)
        # From now on seldom, until a charge was stable again.
        for _ in range(2):
            assert not rig.driver.grid_charge_available
            rig.wait(kept_settings.LATE_S - 2 * plugin.RETRY_S, step=300)
            assert not rig.driver.grid_charge_available
            rig.wait(plugin.RETRY_S, step=300)
            assert rig.driver.grid_charge_available
            rig.send(CHARGE)
            with pytest.raises(GridChargeUnavailable):
                rig.wait(SETTLE_S + 30, CHARGE)
            rig.wait(plugin.RETRY_S)
        rig.wait(kept_settings.LATE_S, step=300)
        rig.server.ends = None
        rig.send(CHARGE)
        rig.wait(2 * plugin.STABLE_S, CHARGE)
        assert rig.server.ac == -1500 and not rig.driver.failures
    with controlled() as rig:
        rig.server.ends = plugin.STABLE_S
        rig.send(CHARGE)
        rig.wait(4 * plugin.STABLE_S, CHARGE)
        # Each time as a whole.
        assert rig.server.writes == STARTED * (len(rig.server.writes) // 3) and len(rig.server.writes) >= 12


def test_a_charge_that_the_storage_ends_with_its_remote_control_is_noticed():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.set(42000, REMOTE_OFF)
        with pytest.raises(GridChargeUnavailable):
            rig.wait(SETTLE_S + 30, CHARGE)


def test_another_power_during_the_start_of_a_charge():
    with controlled() as rig:
        rig.server.lag = 30
        # More waits until the charge runs.
        rig.send(CHARGE)
        assert not rig.send(charging(2000), 5)
        rig.wait(120, charging(2000), step=10)
        assert rig.server.writes == [(42010, 1), (42020, 2000)] and rig.server.ac == -2000
    with controlled() as rig:
        rig.server.lag = 30
        # Less does not.
        rig.send(CHARGE)
        rig.server.refused[42020] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(charging(700), 5)
        rig.server.refused.clear()
        assert rig.send(CHARGE, 5) == STARTED[:2] and rig.send(charging(700), 5) == [STARTED[0], (42020, 700)]
        rig.wait(120, charging(700), step=10)
        assert rig.server.ac == -700


def test_a_charge_that_was_not_quite_ended_before_it_ran_starts_as_a_whole():
    with controlled() as rig:
        rig.server.lag = 30
        rig.send(CHARGE)
        rig.server.refused[43000] = 'lost'
        with pytest.raises(ModbusError):
            rig.send(HOLD)
        rig.server.refused.clear()
        assert rig.send(CHARGE)[:2] == STARTED[:2]


@pytest.mark.parametrize('watts,counts', [(1500, True), (300, False)])
def test_a_charge_without_effect_is_given_up_after_a_few_attempts(watts, counts):
    with controlled(soc=94) as rig:
        rig.server.follows = False
        for _ in range(plugin.ATTEMPTS):
            rig.send(charging(watts))
            rig.wait(plugin.IDLE_S, charging(watts))
            with pytest.raises(GridChargeUnavailable):
                rig.wait(30, charging(watts))
            rig.wait(plugin.RETRY_S)
        assert rig.driver.grid_charge_available is not counts


def test_a_charge_that_was_stable_clears_the_attempts():
    with controlled() as rig:
        rig.driver.failures = plugin.ATTEMPTS - 1
        rig.send(CHARGE)
        rig.wait(plugin.STABLE_S - 30, CHARGE)
        assert rig.driver.failures == plugin.ATTEMPTS - 1
        rig.wait(60, CHARGE)
        assert rig.driver.failures == 0


@pytest.mark.parametrize('soc,watts,ends', [(95, 0, False), (95, 100, False), (95, 101, True), (94, 0, True),
                                            (50, -100, False), (50, -99, True)])
def test_only_a_nearly_full_battery_may_take_no_power(soc, watts, ends):
    with controlled(soc=soc) as rig:
        rig.send(CHARGE)
        rig.server.forced = watts
        with pytest.raises(GridChargeUnavailable) if ends else nullcontext():
            rig.wait(600, CHARGE)


@pytest.mark.parametrize('watts,ends', [(-60, False), (-59, True)])
def test_half_of_a_small_charge_is_enough(watts, ends):
    with controlled() as rig:
        rig.send(charging(120))
        rig.server.forced = watts
        with pytest.raises(GridChargeUnavailable) if ends else nullcontext():
            rig.wait(600, charging(120))


def test_a_missing_value_neither_starts_nor_ends_the_time_without_effect():
    with controlled('venus_d', battery_max_charge_w=2200, battery_max_discharge_w=2200) as rig:
        rig.send(CHARGE)
        shown = rig.server.shown
        with patch.object(rig.server, 'shown', side_effect=lambda key: {30006: 0x7FFF}.get(key, shown(key))):
            rig.wait(600, CHARGE)
            rig.server.follows = False
        rig.wait(120, CHARGE)
        with patch.object(rig.server, 'shown', side_effect=lambda key: {30006: 0x7FFF}.get(key, shown(key))):
            rig.wait(60, CHARGE)
            with pytest.raises(GridChargeUnavailable):
                rig.wait(60, CHARGE)


@pytest.mark.parametrize('register', [42000, 42010, 42020])
def test_a_refused_step_of_a_charge_holds_the_charge_instead_of_ending_control(register):
    with controlled() as rig:
        rig.server.refused[register] = 4
        with pytest.raises(GridChargeUnavailable):
            rig.send(CHARGE)
        assert rig.server.ac == 0 and rig.driver.held_settings


def test_a_limit_that_the_storage_refuses_to_raise_does_not_end_control():
    with controlled() as rig:
        rig.send(REST)
        rig.server.refused.update({44002: 4, 44003: 4})
        assert not rig.send(FREE) and rig.limits() == (0, 0)
        # Soon again, then less often, and the other one counts all the same.
        del rig.server.refused[44002]
        assert not rig.send(FREE, 9) and rig.send(FREE, 1) == [(44002, 2500)]
        rig.server.refused.clear()
        assert not rig.send(FREE, 19) and rig.send(FREE, 1) == [(44003, 2500)]
        # An acknowledged one counts from the start.
        rig.wait(plugin.RAISE_S, REST)
        rig.server.refused[44003] = 4
        assert rig.send(FREE) == [(44002, 2500)]
        rig.server.refused.clear()
        assert rig.send(FREE, 10) == [(44003, 2500)]


def test_a_refused_raise_is_tried_once_a_minute_at_the_least():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.refused[44003] = 4
        for _ in range(60):
            assert not rig.send(FREE, 30)
        rig.server.refused.clear()
        assert not rig.send(FREE, 30) and rig.send(FREE, 30) == [(44003, 2500)]


def test_a_lower_limit_that_is_refused_and_a_discharge_that_is_needed_do_not_pass_for_done():
    with controlled() as rig:
        rig.server.refused[44003] = 4
        rig.server.requests.clear()
        refused(lambda: rig.send(BatteryCommand('limits', 2500, 1000)), 'rejected')
        assert [request for request in rig.server.requests if request[0] == 6] == [(6, 44003, 1000)]
        rig.server.refused.clear()
        rig.send(HOLD)
        rig.server.refused[44003] = 4
        refused(lambda: rig.send(needing(1400, 2200)), 'not_acknowledged')


def test_a_raise_that_is_refused_again_and_again_during_one_command_is_reported():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.refused[44003] = 4
        with patch.object(plugin, 'REFUSED_MOST_S', 0):
            refused(lambda: rig.send(FREE), 'rejected')


def test_a_charge_goes_on_with_the_limit_that_the_storage_refuses_to_raise():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 1000, 2500))
        rig.server.refused[44002] = 4
        assert rig.send(CHARGE) == STARTED and rig.server.ac == -1000
        rig.server.refused.clear()
        assert rig.send(CHARGE, 10) == [(44002, 2500)] and rig.server.ac == -1500


@pytest.mark.parametrize('restart', [False, True])
def test_a_second_start_that_is_refused_ends_the_first_one_that_had_no_answer(restart):
    with controlled() as rig:
        rig.server.refused[42010] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(CHARGE)
        assert rig.server.ac == -1500
        if restart:
            rig.restart()
        rig.server.refused = {42010: 4, 42020: 4}
        with pytest.raises(GridChargeUnavailable):
            rig.send(charging(700))
        assert rig.server.ac == 0 and rig.server.settings[42000] == REMOTE_OFF


def test_only_an_acknowledged_end_counts_for_the_repetitions():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.refused.update({42000: 4, 42010: 4})
        for _ in range(5):
            refused(rig.release, 'rejected')
        rig.server.refused = {42000: 'ignored', 42010: 'ignored'}
        rig.release()
        rig.wait(SETTLE_S)
        rig.server.refused.clear()
        rig.wait(SETTLE_S)
        assert rig.server.ac == 0 and rig.server.settings[42000] == REMOTE_OFF


@pytest.mark.parametrize('command,again', [(1, True), (0, False)])
def test_only_a_charge_that_goes_on_is_ended_again_later(command, again):
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.refused = {42000: 'ignored', 42010: 'ignored'}
        rig.release()
        rig.wait(5 * SETTLE_S)
        rig.server.set(42010, command)
        rig.server.refused.clear()
        rig.server.writes.clear()
        rig.wait(kept_settings.LATE_S - 7 * SETTLE_S, step=60)
        # By now another control may have it on without a command.
        assert not rig.server.writes and notices(rig)
        rig.wait(4 * SETTLE_S, step=60)
        assert rig.server.writes == (STOPPED if again else [])
        assert (rig.server.settings[42000] == REMOTE_OFF) == again and bool(notices(rig)) != again


def test_a_charge_raises_the_limit_for_charging_without_a_wait():
    with controlled() as rig:
        rig.send(BatteryCommand('limits', 1000, 2500))
        rig.send(BatteryCommand('limits', 1500, 2500))
        assert rig.send(charging(2400))[0] == (44002, 2500) and rig.server.ac == -2400


def test_a_battery_beyond_a_limit_before_a_charge_does_not_count_after_it():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.forced = 900
        rig.wait(30, HOLD)
        rig.send(CHARGE)
        rig.server.forced = None
        rig.wait(600, CHARGE)
        rig.send(HOLD)


def test_a_charge_that_cannot_be_ended_is_reported_and_does_not_keep_the_limits():
    with controlled(settings={44002: 1000}, battery_max_charge_w=1000) as rig:
        rig.send(HOLD)
        rig.send(charging(900))
        rig.server.refused.update(dict.fromkeys((42000, 42010), 4))
        for act in (lambda: rig.send(HOLD), rig.release):
            refused(act, 'rejected')
            assert rig.driver.held_settings['forcible_command'] == 900
        assert rig.server.writes == [(43000, 1), (44003, 2500)]
        rig.server.refused.clear()
        assert rig.release() == STOPPED


@pytest.mark.parametrize('code', [4, 'lost'])
def test_a_charge_ends_also_when_the_limits_cannot_be_read(code):
    with controlled() as rig:
        rig.send(HOLD)
        rig.send(CHARGE)
        rig.server.errors[44002] = code
        for act in (rig.release, lambda: rig.send(FREE)):
            with pytest.raises(ModbusError):
                act()
            assert rig.server.ac == 0 and rig.server.settings[42000] == REMOTE_OFF
            rig.server.errors.clear()
            rig.wait(SETTLE_S + 60)
            rig.send(CHARGE)
            rig.server.errors[44002] = code


def test_the_mode_manual_that_the_remote_control_leaves_behind_is_no_choice_of_the_user():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.set(43000, 0)
        rig.server.refused[43000] = 'ignored'
        assert rig.send(HOLD) == [*STOPPED, (44003, 0)] and not rig.send(HOLD, 61)


def test_a_charge_that_does_not_tell_what_it_does_is_ended_nevertheless():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.errors[42020] = 4
        # Only reading fails.
        with patch.dict(rig.server.errors, clear=False):
            assert rig.release() == STOPPED


@pytest.mark.parametrize('register', [42000, 43000])
def test_an_end_that_is_acknowledged_without_effect_is_sent_again_a_few_times_and_reported(register):
    with controlled() as rig:
        rig.send(CHARGE)
        # The remote control has left the storage in manual mode.
        rig.server.set(43000, 0)
        rig.server.refused[register] = 'ignored'
        assert rig.release() == STOPPED
        rig.wait(3 * SETTLE_S + 30)
        assert rig.server.writes == STOPPED * 4 and not notices(rig)
        rig.wait(3 * SETTLE_S)
        assert rig.server.writes == STOPPED * 4 and notices(rig) == [('charge_end', 'settings_unconfirmed')]
        assert rig.driver.limits_held
        rig.server.set(register, dict(STOPPED)[register])
        rig.wait(SETTLE_S + 60)
        assert not notices(rig) and rig.driver.limits_held is False


def test_a_storage_that_never_tells_its_remote_control_is_judged_by_its_command():
    with controlled() as rig:
        shown = rig.server.shown
        with patch.object(rig.server, 'shown', side_effect=lambda key: 0 if key == 42000 else shown(key)):
            assert rig.send(CHARGE) == STARTED
            rig.wait(600, CHARGE)
            assert rig.server.writes == STARTED
            rig.server.refused[42010] = 'ignored'
            assert rig.release() == STOPPED
            rig.wait(SETTLE_S + 30)
            assert rig.server.writes == STOPPED * 2 and rig.driver.limits_held
            rig.server.refused.clear()
            rig.wait(2 * SETTLE_S + 60)
            assert rig.driver.limits_held is False


def test_the_end_is_followed_while_the_measurements_are_missing():
    with controlled() as rig:
        rig.send(HOLD)
        rig.send(CHARGE)
        rig.release()
        rig.server.errors[30006] = 'lost'
        for _ in range(SETTLE_S // 30 + 3):
            with pytest.raises(OSError):
                rig.wait(30)
        # The reason of the missing measurements stays, also when the settings cannot be read either.
        assert rig.driver.limits_held is False and rig.driver.read_diagnostics['failure']['address'] == 30006
        rig.server.errors.clear()
        rig.send(CHARGE)
        rig.release()
        rig.server.errors.update({30006: 'lost', 42010: 'lost'})
        for _ in range(SETTLE_S // 30):
            with pytest.raises(OSError):
                rig.wait(30)
        assert rig.driver.limits_held and rig.driver.read_diagnostics['failure']['address'] == 30006


def test_an_end_that_cannot_be_read_is_reported_after_half_an_hour():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.release()
        rig.server.errors[42010] = 'lost'
        rig.wait(kept_settings.UNREAD_S - 60)
        assert not notices(rig) and rig.driver.read_diagnostics['failure'] is None
        rig.wait(SETTLE_S + 60)
        assert notices(rig) == [('charge_end', 'settings_unconfirmed')]
        rig.server.errors.clear()
        rig.wait(SETTLE_S + 30)
        assert not notices(rig) and rig.driver.limits_held is False


def test_a_new_charge_is_not_ended_with_the_former_one():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.refused[42010] = {0: 'ignored'}
        rig.send(HOLD)
        rig.server.refused.clear()
        rig.server.set(42010, 0)
        assert rig.send(CHARGE)[-1] == (42010, 1)
        rig.server.refused[42000] = 'ignored'
        # Its own end is tried as often as any other.
        rig.release()
        rig.wait(4 * SETTLE_S)
        assert [write for write in rig.server.writes if write[0] not in LIMITS] == STOPPED * 4
        rig.server.refused.clear()
        rig.server.set(42000, REMOTE_OFF)
        assert rig.send(CHARGE)[-1] == (42010, 1)
        rig.wait(900, CHARGE)
        assert rig.server.ac == -1500 and STOPPED[0] not in rig.server.writes and not notices(rig)


def test_an_end_that_is_shown_late_is_waited_for_before_the_next_charge():
    with controlled() as rig:
        rig.server.lag = 45
        rig.send(CHARGE)
        rig.wait(300, CHARGE)
        rig.send(HOLD)
        rig.send(CHARGE)
        assert (42010, 1) not in rig.server.writes
        rig.wait(300, CHARGE, step=15)
        assert rig.server.ac == -1500


# Another control during a charge

FOREIGN = [{42010: 2}, {42020: 2200}]


@pytest.mark.parametrize('foreign', FOREIGN)
@pytest.mark.parametrize('command', [CHARGE, charging(1000), HOLD, None])
def test_another_control_that_takes_over_a_charge_is_left_alone(foreign, command):
    with controlled() as rig:
        rig.send(CHARGE)
        rig.wait(300, CHARGE)
        for register, value in foreign.items():
            rig.server.set(register, value)
        if command is None:
            assert not rig.release()
        else:
            refused(lambda: rig.send(command), 'forcible_foreign')
        assert not rig.server.writes and 'forcible_command' not in rig.driver.held_settings
        assert not rig.release()
        rig.wait(300)
        assert not rig.server.writes and rig.driver.limits_held is False


@pytest.mark.parametrize('command', [CHARGE, HOLD, None])
@pytest.mark.parametrize('restart', [False, True])
def test_the_end_is_sent_once_although_no_charge_is_shown_and_the_app_has_another_mode(command, restart):
    # What is shown may be the state from before the charge.
    end = [STOPPED[0], STOPPED[2]]
    with controlled() as rig:
        rig.send(CHARGE)
        for register, value in {42000: REMOTE_OFF, 42010: 0, 43000: 2}.items():
            rig.server.set(register, value)
        if restart:
            rig.restart()
        if command is not None:
            refused(lambda: rig.send(command), 'storage_mode')
            assert rig.server.writes == (end if command is HOLD else [])
        assert [write for write in rig.release() if write[0] not in LIMITS] == ([] if command is HOLD else end)
        rig.wait(2 * SETTLE_S + 30)
        assert rig.server.settings[43000] == 2 and rig.driver.limits_held is False


def test_another_control_right_after_the_end_of_a_charge_is_left_alone():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.send(FREE)
        rig.server.set(42000, REMOTE_ON)
        rig.server.set(42010, 2)
        refused(lambda: rig.send(CHARGE), 'forcible_foreign')
        rig.wait(300)
        assert not rig.server.writes and rig.server.settings[42010] == 2


@pytest.mark.parametrize('watts', [1500, 2500])
def test_a_charge_from_before_a_restart_that_is_still_shown_is_neither_another_controls_nor_the_new_one(watts):
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.lag = 60
        rig.restart()
        rig.send(HOLD, 10)
        assert rig.send(charging(watts), 55) == [(42010, 0)]
        rig.wait(600, charging(watts), step=15)
        assert rig.server.ac == -watts and rig.driver.grid_charge_available


def test_an_earlier_power_from_before_a_restart_that_is_still_shown_is_not_another_controls():
    with controlled() as rig:
        rig.send(charging(2500))
        rig.server.lag = 60
        rig.send(charging(700), 5)
        rig.restart()
        rig.release(10)
        rig.send(BatteryCommand('limits', 1000, 1000), 47)
        rig.wait(300, HOLD)
        assert 'forcible_command' not in rig.driver.held_settings and rig.server.settings[42000] == REMOTE_OFF


@pytest.mark.parametrize('watts', [1500, 700])
def test_another_control_after_the_end_of_a_charge_from_before_a_restart_is_left_alone(watts):
    with controlled() as rig:
        rig.send(CHARGE)
        # The new power was remembered, but not sent.
        rig.server.set(42020, watts)
        rig.restart()
        rig.send(HOLD)
        for register, value in ((42000, REMOTE_ON), (42020, 2200), (42010, 1)):
            rig.server.set(register, value)
        rig.server.writes.clear()
        rig.wait(300)
        assert not rig.server.writes and rig.server.ac == -2200


def test_a_power_from_an_earlier_charge_is_another_controls_once_a_newer_one_was_shown():
    with controlled() as rig:
        rig.send(charging(700))
        rig.send(CHARGE)
        # It may be shown late.
        rig.server.settings[42020] = 700
        rig.server.history[42020].append((rig.server.now, 700))
        assert not rig.send(CHARGE)
        rig.server.set(42020, 1500)
        rig.wait(SETTLE_S, CHARGE)
        rig.server.set(42020, 700)
        assert not rig.release() and rig.server.ac == -700


def test_the_mode_for_trading_stays_also_while_the_remote_control_is_on():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.set(43000, 2)
        assert rig.release() == [STOPPED[0], STOPPED[2]] and rig.server.settings[43000] == 2


def test_another_storage_during_a_charge_gets_nothing():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.registers.update(mac('venus_e3', '00005E005302'))
        for act in (lambda: rig.send(charging(700)), lambda: rig.send(CHARGE), lambda: rig.send(HOLD), rig.release):
            refused(act, 'device_identity')
            assert not rig.server.writes


# Restart

@pytest.mark.parametrize('end', [None, HOLD, CHARGE, charging(900)])
def test_a_charge_from_before_a_restart_is_known(end):
    # What the limits are has to be sent again after a restart.
    own = [(44003, 2500), (44002, 2500)]
    with controlled() as rig:
        rig.send(CHARGE)
        rig.wait(60, CHARGE)
        rig.restart()
        if end is None:
            assert rig.release() == STOPPED + own
        elif end is HOLD:
            assert rig.send(HOLD) == [*STOPPED, (44003, 0), own[1]]
        else:
            assert rig.send(end) == own + ([] if end is CHARGE else [(42020, 900)])
            rig.wait(600, end)
            assert rig.server.ac == -end.charge_w and rig.release() == STOPPED


@pytest.mark.parametrize('fault', ['lost', 'landed'])
def test_a_changed_power_without_an_answer_before_a_restart_does_not_hide_the_charge(fault):
    with controlled() as rig:
        rig.send(CHARGE)
        rig.server.refused[42020] = fault
        with pytest.raises(ModbusError):
            rig.send(charging(700))
        rig.server.refused.clear()
        rig.restart()
        if fault == 'lost':
            # The storage still charges with the former power: the new one is sent again.
            assert rig.send(charging(700))[-1:] == [(42020, 700)]
            rig.wait(300, charging(700))
            assert rig.server.ac == -700
        assert rig.release()[:3] == STOPPED


def test_a_charge_without_its_mark_is_another_controls():
    with controlled() as rig:
        rig.send(CHARGE)
        rig.restart()
        rig.driver.held_settings = {}
        refused(rig.release, 'power_limits_invalid')
        refused(lambda: rig.send(HOLD), 'forcible_foreign')
        assert not rig.server.writes
        # The user ends it in the app.
        rig.server.set(42000, REMOTE_OFF)
        assert rig.send(HOLD) == [(44003, 0)]


def test_the_write_monitor_gets_the_name_and_value_of_every_write():
    with controlled() as rig:
        written = []
        rig.driver.write_listener = lambda setting, value: written.append((setting, value))
        rig.send(HOLD)
        rig.send(CHARGE)
        rig.release()
        assert written == [('max_discharge_power', 0), ('remote_mode', REMOTE_ON), ('forcible_charge_power', 1500),
                           ('forcible_command', 1), ('forcible_command', 0), ('operating_mode', 1),
                           ('remote_mode', REMOTE_OFF), ('max_discharge_power', 2500)]


# In a group, and with a car

def shared(most, need, mode='limits', charge=0):
    """What a group sends to one of its storages: the share of the demand, but the whole surplus."""
    return BatteryCommand(mode, charge, most, net_demand_w=need)


@contextmanager
def together(count=2, **options):
    """``count`` equal storages at one meter, driven by the whole controller."""
    with ExitStack() as stack:
        devices = [stack.enter_context(marstek(**CONTROL)) for _ in range(count)]
        yield stack.enter_context(storage_group(
            'marstek_modbus', devices, lambda server: server.ac,
            lambda server, watts: setattr(server, 'surplus', -watts), modules=(plugin, modbus_device, kept_settings),
            parameters={**CONTROL, 'device_model': 'venus_e3'}, most=2500, **options))


def in_group(rig, share, first=True):
    """A cycle of the group: a reading and, before a new direction, a rest."""
    rig.driver.read({}, NOW)
    written = rig.send(REST) if first else []
    return written + rig.send(share)


def test_a_share_of_the_demand_or_of_the_surplus_is_no_limit():
    with controlled() as rig:
        # The first rest is carried out, and ended at once.
        assert in_group(rig, shared(500, 500)) == [(44003, 0), (44002, 0), (44003, 2500), (44002, 2500)]
        for share in (shared(750, 750), shared(0, -900, charge=450), shared(60, 60)):
            assert not in_group(rig, share)
            assert not in_group(rig, share, first=False)
        assert rig.limits() == (2500, 2500)
        # For a car that does not draw its power yet, the storage may discharge but not charge.
        assert in_group(rig, shared(500, -800)) == [(44002, 0)]


def test_a_house_that_needs_exactly_nothing_is_no_reason_for_a_block():
    with controlled() as rig:
        in_group(rig, shared(500, 500))
        for command in (shared(0, 0, charge=450), shared(500, 0)):
            assert not in_group(rig, command)


def test_a_limit_may_be_raised_again_after_exactly_five_minutes():
    def limited(watts):
        return BatteryCommand('limits', 2500, watts)

    with controlled() as rig:
        rig.send(limited(500))
        rig.wait(plugin.RAISE_S, limited(500))
        rig.send(limited(1000))
        rig.wait(plugin.RAISE_S - 30, limited(1500))
        assert rig.limits()[1] == 1000
        rig.wait(30, limited(1500))
        assert rig.limits()[1] == 1500


def test_a_real_limit_of_the_discharge_holds_in_a_group():
    with controlled() as rig:
        in_group(rig, shared(500, 500))
        assert in_group(rig, shared(600, 1000)) == [(44003, 600)]
        # A surplus, or less demand that the limit allows as well, changes nothing.
        for share in (shared(0, -900, charge=450), shared(600, 1000), shared(400, 400), shared(600, 1000)):
            assert not in_group(rig, share)
        rig.wait(plugin.RAISE_S)
        assert not in_group(rig, shared(400, 400))
        # It is raised again once the share covers a demand above it.
        assert in_group(rig, shared(1000, 1000)) == [(44003, 2500)]


def test_a_rest_the_plan_asks_for_is_carried_out_in_a_group_too():
    with controlled() as rig:
        in_group(rig, shared(500, 500))
        rest = BatteryCommand('limits', net_demand_w=900)
        rig.driver.read({}, NOW)
        assert not rig.send(rest) and rig.send(rest) == [(44003, 0)]
        surplus = BatteryCommand('limits', net_demand_w=-900)
        rig.driver.read({}, NOW)
        assert not rig.send(surplus) and rig.send(surplus) == [(44002, 0)]
        assert rig.limits() == (0, 0)


def test_in_a_group_a_block_of_the_discharge_is_written_once_and_holds():
    with controlled() as rig:
        in_group(rig, shared(500, 500))
        block = shared(0, 900, 'block_discharge')
        assert in_group(rig, block) == [(44003, 0)]
        # A surplus and back: nothing flows out of the battery then.
        for share in (shared(0, -900, 'block_discharge', 450), block) * 3:
            assert not in_group(rig, share) and rig.limits() == (2500, 0)


def test_a_block_from_the_start_is_not_raised_in_between_either():
    with controlled() as rig:
        assert in_group(rig, shared(0, -900, 'block_discharge', 450)) == [(44003, 0), (44002, 0), (44002, 2500)]
        for need in (900, 1, 900):
            assert not in_group(rig, shared(0, need, 'block_discharge'))


def test_a_limit_of_a_storage_on_its_own_does_not_depend_on_the_demand():
    with controlled() as rig:
        rig.driver.read({}, NOW)
        assert rig.send(shared(700, 500, charge=2500)) == [(44003, 700)]


def test_a_storage_that_goes_on_although_the_house_needs_nothing_is_stopped():
    # It would only feed the other one of the group.
    with controlled() as rig:
        in_group(rig, shared(500, 500))
        surplus = shared(0, -900, charge=450)
        rig.server.surplus = -600
        # Each turn takes 6 s.
        for _ in range(plugin.DRIFT_S // 6):
            rig.wait(5, step=5)
            assert not in_group(rig, surplus, first=False)
        rig.wait(5, step=5)
        assert in_group(rig, surplus, first=False) == [(44003, 0)]
        # That stays until the house needs the battery.
        rig.wait(300)
        assert not in_group(rig, surplus) and in_group(rig, shared(500, 500)) == [(44003, 2500)]


def test_a_charge_from_the_grid_ends_at_the_rest_of_a_group():
    with controlled() as rig:
        in_group(rig, shared(500, 500))
        assert in_group(rig, CHARGE)[-3:] == STARTED
        rig.driver.read({}, NOW)
        assert rig.send(REST) == STOPPED


def test_a_storage_on_its_own_is_never_taken_for_one_of_a_group():
    with controlled() as rig:
        for command in (REST, shared(700, 1000, charge=2500), HOLD, REST, FREE, REST):
            rig.driver.read({}, NOW)
            rig.send(command)
        rig.release()
        rig.send(shared(700, 1000, charge=2500))
        assert not rig.driver.grouped


@pytest.mark.parametrize('house,pv,exported', [
    (250, 0, 0), (1000, 0, 0), (5000, 0, 0), (300, 700, 0), (300, 1500, 0), (300, 4000, 0), (500, 6000, 42)])
def test_two_storages_are_never_worse_than_without_control(house, pv, exported):
    with together() as group:
        group.run(300, house, pv)
        assert group.imported < 2 and group.exported < exported + 2 and max(group.writes) <= 4


def test_two_storages_follow_every_change_without_a_write():
    with together() as group:
        for house, pv in ((250, 0), (300, 4000), (5000, 0), (2000, 1990), (2000, 2010), (700, 3000), (3000, 500)) * 2:
            group.run(60, house, pv)
        assert group.imported < 5 and group.exported < 5 and max(group.writes) <= 4


@pytest.mark.parametrize('mode,charging', [('NON_EXPORT', True), ('IDLE', False)])
def test_two_storages_keep_what_the_plan_blocks(mode, charging):
    with together(mode=mode) as group:
        for _ in range(3):
            group.run(60, 1000)
            assert group.powers == [0, 0]
            group.run(400, 300, 2300)
            assert group.powers == ([-1000, -1000] if charging else [0, 0])
        assert max(group.writes) <= 6


@pytest.mark.parametrize('count', [1, 2])
def test_a_car_goes_on_charging_with_the_support_of_the_battery(count):
    with together(count, car=True) as group:
        group.run(900, 300, 1100)
        assert group.app.armed and group.starts == 1 and group.box['on']
        assert group.charged > 300 and group.imported < 2 and max(group.writes) <= 6


def test_a_mode_that_is_not_told_for_a_moment_only_pauses_control():
    with together(1, mode='NON_EXPORT') as group:
        group.tolerant = True
        group.run(60, 800)
        group.servers[0].stale[43000] = 10**6
        group.run(80, 800)
        assert not group.app.armed and set(group.failures) == {'invalid_response'}
        group.servers[0].stale.clear()
        group.run(90, 800)
        assert group.app.armed and group.powers == [0]
