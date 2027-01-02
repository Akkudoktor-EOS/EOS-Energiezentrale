"""GoodWe ET and EH: register profile, the choice of modes and the watch after a release over a local emulator."""
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import timedelta
from itertools import count
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import goodwe_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PluginContractError, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.goodwe_modbus import AUTO, CHARGE, FALLBACK, MODE, POWER, REST, STOPPED, goodwe
from helpers.house import House

FULL, HOLD = BatteryCommand('limits', 10000, 10000), BatteryCommand('block_discharge', 10000, 0)
GRID = BatteryCommand('grid_charge', 4000)
ONES = 0xFFFF


def limits(charge, discharge):
    return BatteryCommand('limits', charge, discharge)


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def pair(address, value):
    """The two registers of a signed number."""
    return {address: value >> 16 & 0xFFFF, address + 1: value & 0xFFFF}


@contextmanager
def clocked(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]

    def wait(seconds):
        now[0] += seconds
        server.tick(seconds)
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(plugin, 'sleep', side_effect=wait, create=True) as slept, \
            goodwe(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        server.waits = slept

        def advance(seconds, step=5):
            for _ in range(0, seconds, step):
                now[0] += step
                server.tick(step)
                driver.read({}, NOW)
        driver.read({}, NOW)
        yield driver, server, advance


def sent(server, driver, command):
    server.commands.clear()
    driver.apply(command, {})
    return [words for _, *words in server.commands]


def run(server, driver, advance, command, seconds):
    """Repeat a command every 5 s, as control does; the writes with the second they were sent in."""
    writes = []
    for second in range(0, seconds, 5):
        writes += [(second, *words) for words in sent(server, driver, command)]
        advance(5)
    return writes


def refused(driver, command=HOLD):
    with pytest.raises(ModbusError) as failure:
        driver.apply(command, {})
    return failure.value.reason


def restarted(driver, **options):
    """The driver after a restart of Home Assistant, with the mark control kept."""
    again = BATTERY_DRIVERS['goodwe_modbus'](None, {'host': '127.0.0.1', 'port': driver.client.port, **options})
    again.limits_held, again.held_settings = driver.limits_held, dict(driver.held_settings)
    return again


# Reading

@pytest.mark.parametrize('solar,house,battery,expected', [
    (9000, 500, None, (8500, 0, 500, 0)), (0, 12000, None, (0, 10000, 10000, 2000)),
    (9000, 500, 0, (0, 0, 9000, -8500)),
    # Charging from PV and the grid: the inverter takes AC power although the sun shines.
    (3000, 500, 6000, (6000, 0, -3000, 3500))])
def test_battery_ac_and_grid_have_canonical_signs(solar, house, battery, expected):
    with goodwe(solar=solar, house=house) as (driver, server):
        server.forced = battery
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge, watts(value)['inverter_ac'], watts(value)['grid']) == expected
        assert (value.soc, watts(value)['solar'], watts(value)['house_total']) == (50, solar, house)
        assert value.soc_sample == NOW and not driver._source_problems and not server.commands


@pytest.mark.parametrize('minutes', [1, 600])
def test_an_inverter_that_waits_is_still_on_the_grid_also_after_a_gap(minutes):
    with clocked() as (driver, server, advance):
        server.state = 0
        later = NOW + timedelta(minutes=minutes)
        assert driver.read({}, later).power_supply == PowerSupplyReading('grid', later)
        # Identified again after an interruption.
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S, step=modbus_device.IDENTITY_RECHECK_S)
        assert driver.read({}, NOW).power_supply.mode == 'grid'
    with goodwe() as (driver, server):
        server.state = 0
        assert driver.read({}, NOW).power_supply is None


@contextmanager
def controlled():
    """``paused(state)``: whether a cycle in this state pauses the control."""
    with temporary_project_directory() as directory, clocked() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        clock = count(1)

        def paused(state):
            server.state = state
            app.tick(NOW, next(clock))
            return app.backup_paused
        yield paused, driver, server


def test_only_backup_pauses_the_control():
    with controlled() as (paused, _, _):
        assert [paused(state) for state in (0, 1, 0, 3, 5, 2, 0, 3, 1, 0)] == [False] * 5 + [True] * 3 + [False] * 2


def test_backup_pauses_the_control_although_a_measurement_fails():
    with controlled() as (paused, driver, server):
        assert not paused(1)
        # The PV power is read after the state.
        server.errors[35105] = 4
        assert not paused(1)
        assert paused(2)
        assert [row['code'] for row in driver.telemetry_status] == ['plugin_read_failed']
        # Without a new report the reading fails like any other.
        for server.state, now in ((0, NOW + timedelta(seconds=5)), (1, NOW)):
            with pytest.raises(ModbusError):
                driver.read({}, now)
        del server.errors[35105]
        assert not paused(1)


@pytest.mark.parametrize('words,missing,reason', [
    # The direction of the battery, the meter or the AC power contradicts what the inverter says elsewhere.
    ({35184: 2}, {'battery_charge', 'battery_discharge', 'inverter_ac', 'house_total'}, 'sign_conflict'),
    (pair(36025, -8500), {'grid', 'house_total'}, 'sign_conflict'),
    (pair(35137, -9000), {'inverter_ac', 'grid', 'house_total'}, 'sign_conflict'),
    # Values that are none.
    ({37007: ONES}, {'battery_soc'}, 'not_reported'), ({37007: 101}, {'battery_soc'}, 'not_reported'),
    ({35105: ONES, 35106: ONES}, {'solar', 'inverter_ac', 'house_total'}, 'not_reported'),
    ({35105: 0x1000}, {'solar', 'inverter_ac', 'house_total'}, 'not_reported'),
    (dict.fromkeys(range(36019, 36027), ONES), {'grid', 'house_total'}, 'not_reported'),
    (pair(35171, 2000000), {'grid', 'house_total'}, 'not_reported'),
    # No battery, or a second one whose share is not known.
    ({35184: 0}, {'battery_soc', 'battery_charge', 'battery_discharge', 'inverter_ac', 'house_total'}, 'not_reported'),
    ({39005: 60}, {'battery_soc', 'battery_charge', 'battery_discharge', 'inverter_ac', 'house_total'},
     'second_battery')])
def test_what_is_no_certain_reading_is_missing_and_named(words, missing, reason):
    battery = 500 if 35184 in words else 0
    with goodwe(words, solar=9000) as (driver, server):
        server.forced = battery
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)
        assert reason in {item['reason'] for item in driver._source_problems.values()}


@pytest.mark.parametrize('words', [
    {35184: 1}, pair(36025, -1), pair(35182, -1), {**pair(36025, -200), **pair(35171, 300)}])
def test_small_powers_are_readings_whatever_their_direction(words):
    with goodwe(words, solar=500) as (driver, _):
        assert None not in watts(driver.read({}, NOW)).values() and not driver._source_problems


def test_loads_at_the_backup_output_do_not_look_like_a_wrong_sign():
    # The house draws 500 W, another 4000 W go to the backup output and are not in the AC power.
    with goodwe({**pair(35169, 4000), **pair(35137, 2000), **pair(36025, 1500)}, solar=6000) as (driver, _):
        assert watts(driver.read({}, NOW))['grid'] == -1500


def test_zero_at_night_is_a_reading_and_a_vanished_input_is_none():
    with goodwe(solar=0, house=0) as (driver, server):
        assert watts(driver.read({}, NOW))['solar'] == 0 and not driver._source_problems
        server.words = {35113: ONES, 35114: ONES}
        assert watts(driver.read({}, NOW))['solar'] is None
        driver.connection.inputs_seen = {0, 1}  # An inverter that never had a third input.
        assert watts(driver.read({}, NOW))['solar'] == 0


@pytest.mark.parametrize('rating,total,expected', [(10000, 9000, 3000), (20000, 9000, 9000), (20000, 2900, 3000),
                                                   (ONES, 9000, 9000)])
def test_a_large_inverter_has_more_inputs_than_the_first_four(rating, total, expected):
    with goodwe({35001: rating, **pair(35301, total)}) as (driver, _):
        assert watts(driver.read({}, NOW))['solar'] == expected


@pytest.mark.parametrize('series', ['BTU', 'BHN'])
def test_a_battery_inverter_without_pv_inputs_reports_no_pv(series):
    with goodwe(dict.fromkeys(range(35105, 35119), ONES), solar=0, series=series) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 0, 'inverter_ac': 500, 'grid': 0, 'house_total': 500}


def test_an_inverter_without_a_battery_may_have_nothing_to_say_about_one():
    with goodwe(dict.fromkeys((35184, 37004, 37005, 37007), 0)) as (driver, server):
        server.forced = 0
        value = driver.read({}, NOW)
        assert value.soc is None and watts(value)['solar'] == 3000


def test_the_grid_meter_can_be_left_to_another_device():
    with goodwe(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'} and not driver._source_problems
        assert not any(address == 36019 for _, address, _ in server.requests)


def test_control_uses_the_meter_even_if_another_device_measures_the_grid_connection():
    with clocked(solar=6000, grid_meter_enabled=False) as (driver, server, advance):
        assert sent(server, driver, limits(3000, 10000)) == [[CHARGE, 3000]]
        server.words = pair(36025, -2500)
        advance(5)
        assert not driver._source_problems


@pytest.mark.parametrize('series', ['DTU', 'ESU', 'MSU', '\0\0\0'])
def test_another_device_is_not_read(series):
    with goodwe(series=series) as (driver, server):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'
        assert {address for _, address, _ in server.requests} == {35001}


def test_diagnostics_name_the_series_and_the_behaviour_without_commands_but_no_serial_number():
    with goodwe() as (driver, _):
        driver.read({}, NOW)
        assert driver.read_diagnostics['firmware'] == {'detected': 'ETU', 'raw_words': [10]}


@pytest.mark.parametrize('words,series,expected', [
    ({}, 'ETU', (10000, 10000, 10000, True, True)), ({35001: 8000}, 'EHU', (10000, 8000, 8000, True, True)),
    # A full battery, no size, a rating in other units, no power at the meter, a battery inverter, a newer series.
    ({37004: 0, 37083: 0}, 'ETT', (None, 10000, 10000, True, True)),
    ({35001: 100, **pair(36025, 0)}, 'BTU', (10000, None, None, False, None)),
    ({37004: ONES}, 'AEB', (10000, 10000, 10000, None, True))])
def test_the_setup_takes_size_and_powers_from_the_device(words, series, expected):
    with goodwe(words, series=series) as (driver, server):
        server.forced = 0
        assert driver.nameplate() == BatteryNameplate(*expected[:3], hybrid=expected[3], grid_meter=expected[4])
        assert not server.commands and not driver.client.connected


@pytest.mark.parametrize('solar,house,words,known', [
    (3000, 200, {}, True),
    # What a meter in the line to the house reads; at night both places read the same. No meter may read 0 as well.
    (3000, 200, pair(36025, -200), None), (0, 200, {}, None), (400, 400, {}, None)])
def test_the_setup_offers_the_meter_only_if_it_fits_the_place_at_the_grid_connection(solar, house, words, known):
    with goodwe(words, solar=solar, house=house) as (driver, server):
        server.forced = 0
        assert driver.nameplate().grid_meter is known


# Conditions of control

def test_a_device_that_is_only_read_cannot_be_written_to_at_all():
    with goodwe(series='BTU') as (driver, server):
        driver.read({}, NOW)
        with pytest.raises(ModbusError):
            driver.connection.write(MODE, [AUTO, 0], 'test')
        assert not server.commands


@pytest.mark.parametrize('address,words', [
    (MODE, [STOPPED, 0]), (MODE, [2, 0]), (MODE, [12, 500]), (MODE, [0, 0]), (MODE, [CHARGE, 10001]),
    (MODE, [CHARGE, -1]),
    (MODE, [REST, 100]), (MODE, [AUTO, 100]), (MODE, [AUTO]), (MODE, [AUTO, 0, 0]), (POWER, [AUTO, 0]),
    (FALLBACK, [10, 0]), (47509, [1, 0]), (42000, [AUTO, 0])])
def test_nothing_but_the_three_modes_can_be_written(address, words):
    with goodwe() as (driver, server):
        with pytest.raises(PluginContractError):
            driver.connection.write(address, words, 'test')
        with pytest.raises(PluginContractError):
            driver.connection.send(address, words[0], 'test')
        assert not server.requests


def test_without_consent_nothing_is_written():
    with goodwe(grid_charge_supported=True) as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge,
                        driver.grid_charge_available))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.commands


@pytest.mark.parametrize('fallback,accepted', [(3, True), (10, True), (2, False), (0, False), (1, False), (ONES, False),
                                               (None, False), ('fails', False)])
def test_an_inverter_that_would_shut_down_without_commands_is_not_commanded(fallback, accepted):
    code = {None: 2, 'fails': 4}.get(fallback)
    with clocked({} if code else {FALLBACK: fallback}, solar=0) as (driver, server, advance):
        if code:
            # It has never told.
            server.errors[FALLBACK] = code
            driver = restarted(driver, remote_control=True, grid_charge_supported=True)
        if accepted:
            assert sent(server, driver, HOLD) == [[REST, 0]]
            return
        if fallback in (0, ONES, 'fails'):
            # May be an empty answer: asked again before it counts, but not for as long as control bridges it.
            for _ in range(4):
                assert refused(driver) == 'invalid_response'
                advance(5)
        for command in (HOLD, GRID):
            assert refused(driver, command) == 'fallback_unsafe'
        assert not server.commands and driver.limits_held is False


def test_a_lost_answer_does_not_say_what_the_inverter_does_without_commands():
    with clocked(solar=0) as (driver, server, _):
        server.errors[FALLBACK] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not server.commands


def test_the_behaviour_without_commands_is_checked_again_on_every_new_connection():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.fallback = 2
        driver.apply(HOLD, {})
        driver.client.close()
        assert refused(driver) == 'fallback_unsafe'


@pytest.mark.parametrize('change,reason', [
    (lambda server: setattr(server, 'fallback', 2), 'fallback_unsafe'),
    (lambda server: server.empty.update({FALLBACK: 100000}), 'invalid_response')])
def test_the_behaviour_without_commands_is_read_again_during_control(change, reason):
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, 60)
        change(server)
        run(server, driver, advance, HOLD, 840)
        assert refused(driver) == reason


def test_two_single_empty_answers_long_after_each_other_are_no_value():
    with clocked(solar=0) as (driver, server, advance):
        for _ in range(2):
            driver.connection.stated = False
            driver.client.close()
            # Asked with the identity and again before the first command.
            server.empty = {FALLBACK: 2}
            assert refused(driver) == 'invalid_response'
            advance(60)
        driver.apply(HOLD, {})


def test_empty_answers_do_not_replace_the_behaviour_that_was_read_before():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.fallback = 0
        for _ in range(5):
            driver.client.close()
            assert refused(driver) == 'invalid_response'
        server.fallback = 10
        driver.apply(HOLD, {})


@pytest.mark.parametrize('series,words', [('BTU', {}), ('BHN', {}), ('AEB', {}), ('XYZ', {}), ('ETU', {39005: 60})])
def test_other_series_and_two_batteries_are_only_read(series, words):
    with clocked(words, series=series) as (driver, server, _):
        assert refused(driver) == refused(driver, GRID) == 'control_unsupported' and not server.commands


@pytest.mark.parametrize('mode,reason', [
    (CHARGE, 'forcible_foreign'), (2, 'forcible_foreign'), (STOPPED, 'inverter_stopped')])
def test_an_inverter_in_a_mode_of_somebody_else_is_not_commanded(mode, reason):
    with clocked(solar=0) as (driver, server, _):
        server.command_of_another(mode)
        assert refused(driver) == reason and not server.commands


@pytest.mark.parametrize('command,mode', [(HOLD, REST), (FULL, AUTO)])
def test_a_rest_left_behind_in_the_inverter_is_taken_over_and_ended_by_the_release(command, mode):
    # By another control, or by this plugin before the address changed. With 47505 = 10 nothing else would end it.
    with clocked({FALLBACK: 10}, solar=0, house=1000) as (driver, server, advance):
        server.command_of_another(REST)
        advance(300)
        driver.connection.fallback = None  # The first answer for it was empty.
        driver.apply(command, {})
        assert server.mode == mode and driver.limits_held is True
        driver.release({})
        advance(plugin.WATCH_S + 10)
        assert server.battery == -1000 and driver.limits_held is False


@pytest.mark.parametrize('mode,fallback', [(REST, 3), (CHARGE, 3), (CHARGE, 10)])
def test_a_rest_another_control_keeps_alive_and_any_charge_are_not_taken_over(mode, fallback):
    with clocked({FALLBACK: fallback}, solar=0) as (driver, server, _):
        server.command_of_another(mode, 3000)
        assert refused(driver) == 'forcible_foreign'
        driver.release({})
        assert not server.commands and driver.limits_held is False


@pytest.mark.parametrize('mode', [CHARGE, 2])
def test_a_mode_replaced_by_another_control_is_noticed_at_once(mode):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.command_of_another(mode)
        advance(5)
        assert refused(driver) == 'forcible_foreign'


# Limits

def test_an_inverter_without_a_limit_to_keep_is_left_alone():
    with clocked(house=9000) as (driver, server, advance):
        assert run(server, driver, advance, FULL, 60) == [] and driver.limits_held is False
        # The limits fit what the battery does in self-use.
        assert run(server, driver, advance, limits(500, 7000), 60) == []


def test_blocked_discharging_rests_the_battery_and_lets_pv_charge_it():
    with clocked(solar=0, house=1000) as (driver, server, advance):
        assert run(server, driver, advance, HOLD, 30) == [(second, REST, 0) for second in (0, 10, 20)]
        assert server.battery == 0
        server.solar = 4000
        advance(5)
        writes = run(server, driver, advance, HOLD, 90)
        # Self-use follows once the surplus has lasted for a minute; it is repeated as well.
        assert [row for row in writes if row[1] == AUTO] == [(60, AUTO, 0), (70, AUTO, 0), (80, AUTO, 0)]
        assert server.battery == 3000
        server.solar = 900
        advance(5)
        assert sent(server, driver, HOLD) == [[REST, 0]]


@pytest.mark.parametrize('solar,house,command,expected', [
    # More surplus than the limit: the limit. Less than 100 W cannot be ordered.
    (6000, 500, limits(2000.9, 10000), [CHARGE, 2000]), (6000, 500, limits(60, 10000), [REST, 0]),
    # The house needs more than the limit: the battery rests, there is no mode for a limited discharge.
    (0, 3000, limits(10000, 2000), [REST, 0]), (0, 500, limits(0, 0), [REST, 0]), (3000, 500, limits(0, 0), [REST, 0])])
def test_a_limit_in_between_is_kept_by_the_nearest_safe_mode(solar, house, command, expected):
    with clocked(solar=solar, house=house) as (driver, server, _):
        assert sent(server, driver, command) == [expected]


def test_a_capped_charge_takes_nothing_from_the_grid():
    with clocked(solar=6000) as (driver, server, advance):
        command = limits(3000, 10000)
        assert sent(server, driver, command) == [[CHARGE, 3000]]
        for solar, expected in ((2500, [CHARGE, 2000]), (2560, []), (2440, [CHARGE, 1940]),
                                (1000, [CHARGE, 500]), (550, [REST, 0])):
            server.solar = solar
            advance(5)
            assert sent(server, driver, command) == ([expected] if expected else [])


def test_an_unknown_surplus_rests_the_battery_after_a_while():
    with clocked(solar=4000) as (driver, server, advance):
        assert sent(server, driver, limits(3000, 10000)) == [[CHARGE, 3000]]
        server.words = dict.fromkeys(range(36019, 36027), ONES)
        writes = run(server, driver, advance, limits(3000, 10000), 45)
        assert [row[1] for row in writes] == [CHARGE] * 3 + [REST]


def test_full_power_returns_to_self_use_at_once():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        assert sent(server, driver, FULL) == [[AUTO, 0]] and driver.limits_held is True


@pytest.mark.parametrize('command,changes', [(HOLD, 20), (limits(2000, 1500), 60), (limits(0, 10000), 50)],
                         ids=['blocked discharge', 'both limits', 'no charging'])
def test_an_hour_of_passing_clouds_and_changing_loads_changes_the_mode_only_now_and_then(command, changes):
    chance = Random(7)
    with clocked() as (driver, server, advance):
        modes, writes, crossings, sun, load = [], [], 0, True, 800
        for second in range(0, 3600, 5):
            before = server.solar > server.house
            sun ^= chance.random() < .12
            load = chance.choice((400, 800, 1500, 3000)) if chance.random() < .1 else load
            server.solar = (4500 if sun else 700) + chance.randrange(-300, 300)
            server.house = load + chance.randrange(-100, 100)
            crossings += before != (server.solar > server.house)
            driver.read({}, NOW)
            writes += [second for _ in sent(server, driver, command)]
            assert -command.discharge_w - 100 <= server.battery <= command.charge_w + 100
            modes.append(server.mode)
            advance(5)
        switched = sum(new != old for old, new in zip(modes, modes[1:]))
        assert switched <= changes <= crossings / 2
        # The inverter never waits for a command for as long as it takes to act on its own.
        assert max(late - early for early, late in zip(writes, writes[1:])) <= 15 and set(modes) <= {AUTO, REST, CHARGE}


def test_a_battery_that_discharges_at_rest_is_reported_and_one_that_is_kept_charged_is_not():
    with clocked(solar=0, house=3000) as (driver, server, advance):
        # Charged on its own, or discharging only for a while.
        for forced, seconds in ((1000, plugin.EFFECT_S + 10), (-3000, plugin.EFFECT_S - 20), (0, 10),
                                (-3000, plugin.EFFECT_S - 20), (0, 10)):
            server.forced = forced
            advance(5)
            run(server, driver, advance, HOLD, seconds)
        server.forced = -3000
        advance(5)
        run(server, driver, advance, HOLD, plugin.EFFECT_S)
        assert refused(driver) == 'readback_mismatch'


# Silence and lost answers

@pytest.mark.parametrize('fallback,meanwhile', [(3, AUTO), (10, REST)])
def test_after_a_long_pause_of_home_assistant_the_mode_is_sent_again(fallback, meanwhile):
    with clocked(solar=0) as (driver, server, advance):
        server.fallback = fallback
        run(server, driver, advance, HOLD, plugin.LAG_S + 10)
        advance(90, step=45)
        assert server.mode == meanwhile
        assert sent(server, driver, HOLD) == [[REST, 0]]


def test_an_inverter_found_switched_off_during_control_is_started_and_control_is_locked():
    with clocked(solar=0) as (driver, server, advance):
        server.stops_after = 40
        driver.apply(HOLD, {})
        advance(45, step=45)
        assert server.mode == STOPPED
        assert refused(driver) == 'inverter_stopped' and server.mode == AUTO
        assert refused(driver) == 'inverter_stopped'


def test_a_lost_answer_is_brief_and_the_mode_is_sent_again():
    with clocked(solar=0) as (driver, server, _):
        server.refused[MODE] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        server.refused.clear()
        assert sent(server, driver, HOLD) == [[REST, 0]]
        # Whether the inverter took the next one is unknown as well: the one before is sent again.
        server.refused[MODE] = 'lost'
        with pytest.raises(OSError):
            driver.apply(FULL, {})
        server.refused.clear()
        assert sent(server, driver, HOLD) == [[REST, 0]]


def test_a_refused_first_command_leaves_nothing_to_release():
    with clocked(solar=0) as (driver, server, _):
        server.refused[MODE] = 3
        assert refused(driver) == 'rejected' and driver.limits_held is False
        server.commands.clear()
        driver.release({})
        assert not server.commands


# Charging from the grid

def test_the_behaviour_without_commands_is_read_at_the_start_of_each_charge_not_with_every_repetition():
    with clocked(solar=0) as (driver, server, advance):
        for _ in range(2):
            driver.apply(HOLD, {})
            server.requests.clear()
            run(server, driver, advance, GRID, 30)
            assert sum(1 for _, address, _ in server.requests if address == FALLBACK) == 1


def test_a_grid_charge_is_repeated_and_follows_real_changes():
    with clocked(solar=0) as (driver, server, advance):
        assert run(server, driver, advance, GRID, 30) == [(second, CHARGE, 4000) for second in (0, 10, 20)]
        assert server.battery == 4000
        assert sent(server, driver, BatteryCommand('grid_charge', 12000)) == [[CHARGE, 10000]]
        assert sent(server, driver, HOLD) == [[REST, 0]]


@pytest.mark.parametrize('amps,command,expected', [
    (5, GRID, [CHARGE, 2000]), (25, BatteryCommand('grid_charge', 90), [REST, 0])])
def test_a_grid_charge_stays_within_what_the_battery_allows(amps, command, expected):
    with clocked(solar=0) as (driver, server, _):
        server.amps = [amps, 25]
        driver.read({}, NOW)
        assert sent(server, driver, command) == [expected]


def test_a_grid_charge_of_a_large_inverter_stays_within_the_range_of_the_register():
    with clocked({35001: 20000}, solar=0) as (driver, server, _):
        server.amps = [50, 50]
        driver.read({}, NOW)
        assert sent(server, driver, BatteryCommand('grid_charge', 15000)) == [[CHARGE, 10000]]


def test_a_grid_charge_that_is_not_allowed_is_declined_without_writing():
    with clocked(grid_charge_supported=False) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(GRID, {})
        assert driver.features.grid_charge and not driver.grid_charge_available and not server.commands


def test_a_refused_grid_charge_is_no_failure_of_the_control():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[MODE] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(GRID, {})
        server.refused.clear()
        assert sent(server, driver, HOLD) == []  # Still at rest.


def test_a_charge_without_effect_is_given_up_and_a_working_one_clears_the_count():
    with clocked(solar=0) as (driver, server, advance):
        def attempt():
            server.forced = 0
            with pytest.raises(GridChargeUnavailable):
                run(server, driver, advance, GRID, plugin.START_S + 15)
            assert not driver.grid_charge_available
            assert sent(server, driver, HOLD) == [[REST, 0]]
            run(server, driver, advance, HOLD, plugin.RETRY_S)
        for _ in range(3):
            for _ in range(plugin.ATTEMPTS - 1):
                attempt()
            assert driver.grid_charge_available
            server.forced = None
            run(server, driver, advance, GRID, 10)
        for _ in range(plugin.ATTEMPTS):
            attempt()
        assert not driver.grid_charge_available


def test_less_charging_power_counts_at_once_and_a_little_more_waits_for_the_repetition():
    with clocked(solar=0) as (driver, server, advance):
        sent(server, driver, GRID)
        less, more = (BatteryCommand('grid_charge', GRID.charge_w + change) for change in (-10, 80))
        assert sent(server, driver, less) == [[CHARGE, GRID.charge_w - 10]]
        assert sent(server, driver, more) == []
        advance(plugin.REFRESH_S)
        assert sent(server, driver, more) == [[CHARGE, GRID.charge_w + 80]]


def test_a_quiet_battery_after_the_release_is_no_failed_charge():
    with clocked(solar=0, house=0) as (driver, server, advance):
        driver.apply(GRID, {})
        driver.release({})
        advance(plugin.START_S + 20)
        assert sent(server, driver, GRID) == [[CHARGE, 4000]]


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with clocked(solar=0) as (driver, server, advance):
        server.soc, server.forced = 97, 0
        run(server, driver, advance, GRID, 2 * plugin.START_S)


# Release

def notices(driver):
    """What the plugin reports after a release, also while control is off."""
    return [row['details']['reason'] for row in driver.telemetry_status if row['code'] == 'plugin_operation_failed']


@pytest.mark.parametrize('fallback', [3, 10])
def test_a_release_returns_to_self_use_once_and_ends_after_a_quiet_watch(fallback):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        server.fallback = fallback
        driver.apply(HOLD, {})
        server.commands.clear()
        for _ in range(3):
            driver.release({})  # Control may repeat it while EOS has no order.
            advance(5)
        assert server.battery == -1000 and driver.limits_held is True
        advance(plugin.WATCH_S)
        assert server.commands == [(MODE, AUTO, 0)] and driver.limits_held is False
        driver.release({})
        assert len(server.commands) == 1 and not notices(driver)


def test_an_inverter_that_shuts_down_after_the_release_is_kept_running_and_control_is_locked(caplog):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        server.stops_after = 40
        driver.apply(HOLD, {})
        driver.release({})
        advance(35)
        assert server.mode == AUTO and not caplog.records
        server.commands.clear()
        advance(5)
        assert server.mode == AUTO and server.commands == [(MODE, AUTO, 0)]
        advance(600)
        # Started again at once and repeated every 10 s for as long as Home Assistant runs.
        assert server.mode == AUTO and len(server.commands) == 61
        assert [record.getMessage().split(':')[0] for record in caplog.records
                if 'goodwe' in record.getMessage()][0] == 'goodwe_modbus inverter_stopped'
        assert notices(driver) == ['inverter_stopped']
        assert refused(driver) == 'inverter_stopped'
        server.commands.clear()
        driver.release({})
        assert driver.limits_held is True and not server.commands


@pytest.mark.parametrize('before,mode,alarm', [
    (1, AUTO, True), (0, AUTO, False), (0, STOPPED, True), (3, AUTO, False)])
def test_an_inverter_that_waits_after_the_release_is_kept_running_unless_it_did_not_work_before(before, mode, alarm):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.words = {35187: before}
        driver.release({})
        server.words = {35187: 0, MODE: mode}
        advance(5)
        assert notices(driver) == ['inverter_stopped'] * alarm


def test_home_assistant_stopped_during_the_watch_finds_the_inverter_off_and_starts_it_again():
    with clocked(solar=0) as (driver, server, _):
        server.stops_after = 40
        driver.apply(HOLD, {})
        driver.release({})
        server.tick(60)
        assert server.mode == STOPPED
        again = restarted(driver)
        again.release({})
        assert server.mode == AUTO and again.locked and notices(again) == ['inverter_stopped']
        again.close()


def test_the_lock_outlasts_a_restart_until_a_watch_goes_well():
    with clocked(solar=0) as (driver, server, advance):
        server.stops_after = 40
        driver.apply(HOLD, {})
        driver.release({})
        advance(40)
        again = restarted(driver, remote_control=True)
        again.read({}, NOW)
        assert refused(again) == 'inverter_stopped'
        again.release({})
        server.stops_after = None
        with patch.object(driver, 'read', again.read):
            advance(plugin.WATCH_S)
        assert again.limits_held is False and sent(server, again, HOLD) == [[REST, 0]]
        again.close()


def test_after_a_shutdown_and_a_restart_the_charge_of_another_control_is_not_taken_for_an_own_one():
    with clocked(solar=0) as (driver, server, advance):
        server.stops_after = 40
        driver.apply(HOLD, {})
        driver.release({})
        advance(40)
        assert driver.locked and server.mode == AUTO
        again = restarted(driver)
        server.command_of_another(CHARGE, 8000)
        server.commands.clear()
        again.release({})
        assert not server.commands and server.mode == CHARGE
        again.close()


def test_a_corrected_setting_of_the_inverter_ends_the_lock_without_a_restart():
    with clocked(solar=0) as (driver, server, advance):
        server.stops_after = 40
        driver.apply(HOLD, {})
        driver.release({})
        advance(60)
        server.fallback, server.stops_after = 3, None
        # Kept running until the watch has really begun.
        with patch.object(driver.connection, 'energy', side_effect=TimeoutError), suppress(TimeoutError):
            advance(5)
        with patch.object(driver.connection, 'energy', side_effect=TimeoutError), suppress(TimeoutError):
            advance(10)
        assert notices(driver)
        advance(10)
        assert not notices(driver)
        advance(plugin.WATCH_S)
        assert driver.limits_held is False and sent(server, driver, HOLD) == [[REST, 0]]


def test_a_setting_changed_to_shut_down_during_control_keeps_the_inverter_running():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = 2
        driver.release({})
        advance(300)
        assert server.mode == AUTO and notices(driver) == ['fallback_unsafe']
        # A corrected setting counts once the plugin has started to watch the inverter again.
        server.fallback = 10
        driver.client.close()
        assert refused(driver) == 'fallback_unsafe'
        advance(10)
        assert sent(server, driver, HOLD) == [[REST, 0]] and not notices(driver)


@pytest.mark.parametrize('kept', [False, True])
def test_another_control_that_takes_over_after_the_release_is_left_alone(kept):
    with clocked(solar=0) as (driver, server, advance):
        server.stops_after = 40 if kept else None
        driver.apply(HOLD, {})
        driver.release({})
        advance(60 if kept else 5)
        server.command_of_another(CHARGE, 3000)
        server.stops_after = None
        server.commands.clear()
        advance(60)
        assert not server.commands and driver.limits_held is kept


def test_another_control_during_the_watch_may_use_a_mode_of_this_plugin():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(plugin.LAG_S + 5)
        server.command_of_another(REST)
        server.commands.clear()
        advance(plugin.WATCH_S)
        assert driver.limits_held is False and not server.commands and server.mode == REST


def test_another_control_is_left_alone_even_with_a_mode_this_plugin_has_used():
    with clocked(solar=0) as (driver, server, advance):
        server.stops_after = 40
        driver.apply(GRID, {})
        driver.release({})
        # The inverter shut down and is kept running; what it shows by now is no late display any more.
        advance(60 + plugin.LAG_S)
        assert driver.keeping
        server.command_of_another(CHARGE, 3000)
        server.stops_after = None
        server.commands.clear()
        advance(60)
        assert not server.commands


@pytest.mark.parametrize('seconds', [20, plugin.LAG_S + 10])
def test_control_goes_on_during_the_watch(seconds):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(seconds)
        assert sent(server, driver, HOLD) == [[REST, 0]]
        for _ in range(0, plugin.WATCH_S + 30, 5):
            advance(5)
            assert server.mode == REST and driver.limits_held is True
            driver.apply(HOLD, {})


@pytest.mark.parametrize('options', [{}, {'remote_control': True}])
def test_a_mode_from_before_a_restart_is_released(options):
    with clocked(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, **options)
        again.release({})
        assert server.mode == AUTO
        again.close()


@pytest.mark.parametrize('command,mode,power', [(HOLD, CHARGE, 3000), (GRID, CHARGE, 9000), (GRID, REST, 0)])
def test_a_mode_of_another_control_after_a_restart_is_not_taken_for_an_own_one(command, mode, power):
    with clocked(solar=0) as (driver, server, _):
        driver.apply(command, {})
        again = restarted(driver, remote_control=True)
        server.command_of_another(mode, power)
        server.commands.clear()
        assert refused(again) == 'forcible_foreign'
        again.release({})
        assert not server.commands and again.limits_held is False
        again.close()


def test_the_mark_is_only_stored_again_for_another_mode():
    with clocked(solar=6000) as (driver, server, advance):
        stored = []
        driver.held_listener = lambda held, settings: stored.append(
            {name: value for name, value in settings.items() if name != plugin.DEVICE})
        for command in (limits(0, 10000), limits(3000, 10000), GRID, limits(0, 10000), limits(1000, 0), GRID):
            for solar in range(5000, 6000, 50):
                server.solar = solar
                driver.apply(command, {})
                advance(5)
        assert stored == [{'rest': 1}, {'rest': 1, 'charge': 3000}, {'rest': 1, 'charge': 4000}]


def test_a_rising_surplus_does_not_store_the_mark_with_every_command():
    with clocked(solar=0, house=0) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', 1000), {})
        stored = []
        driver.held_listener = lambda held, settings: stored.append(
            {name: value for name, value in settings.items() if name != plugin.DEVICE})
        for server.solar in range(1300, 3600, 200):
            driver.surplus, driver.surplus_at = server.solar, plugin.monotonic()
            driver.apply(limits(4000, 10000), {})
            assert server.power == server.solar
        assert stored == [{'charge': 2000}, {'charge': 3000}, {'charge': 4000}]


def test_the_lock_outlasts_a_restart_with_a_late_display():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, 100)
        server.command_of_another(STOPPED)
        assert refused(driver) == 'inverter_stopped'
        server.lag = 60
        again = restarted(driver, remote_control=True)
        again.release({})
        assert again.locked and server.mode == AUTO
        again.close()


@pytest.mark.parametrize('mode,held,writes,after', [
    (REST, None, 1, True), (2, True, 0, False),
    # The memory is unreadable: what the device shows, maybe late, does not settle it.
    (AUTO, None, 0, None), (2, None, 0, None), (STOPPED, None, 0, None)])
def test_a_release_with_an_unknown_past_only_ends_modes_of_this_plugin(mode, held, writes, after):
    with clocked(solar=0) as (driver, server, _):
        server.command_of_another(mode)
        driver.limits_held = held
        driver.release({})
        assert len(server.commands) == writes and driver.limits_held is after


@pytest.mark.parametrize('failure', [ModbusError('refused', exception_code=4), TimeoutError()])
def test_a_failed_start_of_the_inverter_is_tried_again_and_does_not_end_the_reading(failure):
    with clocked(solar=0) as (driver, server, advance):
        server.stops_after = 40
        driver.apply(HOLD, {})
        driver.release({})
        with patch.object(driver.connection, 'write', side_effect=failure):
            advance(45)
        assert server.mode == STOPPED
        advance(5)
        assert server.mode == AUTO


# Late, empty and lost answers

@pytest.mark.parametrize('lag', [8, 60, 300])
def test_a_device_that_shows_the_mode_late_is_controlled_and_released_all_the_same(lag):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        for command, mode in ((HOLD, REST), (GRID, CHARGE), (HOLD, REST), (FULL, AUTO), (HOLD, REST)):
            for _ in range(8):
                driver.apply(command, {})
                assert server.mode == mode
                advance(5)
        server.commands.clear()
        driver.release({})
        advance(plugin.WATCH_S - 10)
        assert server.commands == [(MODE, AUTO, 0)] and driver.limits_held is True
        advance(15)
        assert driver.limits_held is False and not notices(driver)


@pytest.mark.parametrize('seconds', [0, 320], ids=['at once', 'after a while in self-use'])
@pytest.mark.parametrize('lag', [0, 60, 300])
def test_an_inverter_that_shows_its_shutdown_late_is_started_again(lag, seconds):
    with clocked(solar=0) as (driver, server, advance):
        server.lag, server.stops_after = lag, 40
        driver.apply(HOLD, {})
        run(server, driver, advance, FULL, seconds)
        driver.release({})
        advance(45 + lag)
        assert server.mode == AUTO and notices(driver) == ['inverter_stopped']


def test_an_inverter_that_has_to_be_kept_running_is_so_from_the_start_even_if_it_shows_the_old_mode():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(90)
        driver.apply(HOLD, {})
        server.lag, server.fallback = 60, 2
        driver.release({})
        for _ in range(20):
            advance(5)
            assert server.mode == AUTO
        server.commands.clear()
        driver.release({})
        assert not server.commands


@pytest.mark.parametrize('failure', ['lost', 'landed'])
def test_a_release_that_did_not_arrive_is_repeated_until_the_device_shows_it(failure):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused[MODE] = failure
        with pytest.raises(OSError):
            driver.release({})
        server.refused.clear()
        assert driver.limits_held is True
        driver.release({})
        if failure == 'lost':
            # The device forgets the command although it had acknowledged it.
            server.command_of_another(REST)
            advance(plugin.WATCH_S + 5)
            assert server.mode == AUTO and driver.limits_held is True
        advance(plugin.WATCH_S + 5)
        assert server.mode == AUTO and driver.limits_held is False


def test_a_release_the_inverter_confirms_but_never_shows_is_repeated_three_times_and_then_reported_and_sent_hourly():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, plugin.LAG_S)
        server.lag = 100000
        # The inverter goes on showing the rest.
        server.shown = [(float('-inf'), REST, 0)]
        server.commands.clear()
        driver.release({})
        advance(4 * plugin.WATCH_S - 10)
        assert server.commands == [(MODE, AUTO, 0)] * 4 and not notices(driver)
        advance(plugin.AGAIN_S - plugin.WATCH_S)
        assert len(server.commands) == 4 and notices(driver) == ['settings_unconfirmed']
        advance(8 * plugin.AGAIN_S, 60)
        assert server.commands == [(MODE, AUTO, 0)] * 12 and driver.limits_held is True
        assert notices(driver) == ['settings_unconfirmed']
        server.lag = 0
        # The inverter still has to run without the last command.
        advance(plugin.WATCH_S)
        assert not notices(driver) and driver.limits_held is False and len(server.commands) == 12


def test_a_release_that_succeeds_after_hours_is_only_over_once_the_inverter_stays_on():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, plugin.LAG_S)
        server.deaf = True
        driver.release({})
        advance(4 * plugin.WATCH_S + plugin.AGAIN_S - 200)
        # The next one arrives, but 47505 says something else than what the inverter does.
        server.deaf, server.stops_after = False, 40
        advance(400)
        assert server.mode == AUTO and driver.limits_held is True
        assert notices(driver) == ['inverter_stopped']


def test_a_release_that_cannot_be_checked_is_reported_after_half_an_hour():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[MODE] = 4
        advance(1790)
        assert not notices(driver)
        advance(20)
        assert notices(driver) == ['settings_unconfirmed'] and driver.limits_held is True
        server.errors.clear()
        advance(10)
        assert not notices(driver) and driver.limits_held is False


def test_the_notice_of_an_unconfirmed_release_ends_with_the_next_command():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.lag, server.shown = 100000, [(float('-inf'), REST, 0)]
        driver.release({})
        advance(5 * plugin.WATCH_S)
        assert notices(driver) == ['settings_unconfirmed']
        driver.apply(HOLD, {})
        assert not notices(driver)
        # The next release is repeated as often as the first.
        server.commands.clear()
        driver.release({})
        advance(5 * plugin.WATCH_S)
        assert server.commands == [(MODE, AUTO, 0)] * 4


def test_a_mode_that_never_shows_is_no_success():
    with clocked(solar=0) as (driver, server, advance):
        server.words = {MODE: AUTO}
        run(server, driver, advance, HOLD, plugin.LAG_S)
        assert refused(driver) == 'readback_mismatch'


@pytest.mark.parametrize('held', [True, None], ids=['marked', 'mark unreadable'])
def test_a_mode_from_before_a_restart_shown_late_is_no_other_control(held):
    with clocked(solar=0) as (driver, server, advance):
        server.lag = 60
        driver.apply(GRID, {})
        again = restarted(driver, remote_control=True, grid_charge_supported=True)
        again.limits_held = held
        for command in (BatteryCommand('grid_charge', 2000), HOLD):
            run(server, again, advance, command, plugin.LAG_S + 10)
        assert server.mode == REST
        again.close()


def test_a_single_empty_answer_for_the_mode_is_not_even_a_brief_failure():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, plugin.LAG_S + 10)
        server.empty = {MODE: 1}
        driver.apply(HOLD, {})
        assert not server.empty[MODE]
    with clocked(solar=0) as (driver, server, advance):
        for _ in range(2):
            server.empty = {MODE: 1}
            assert sent(server, driver, HOLD) == [[REST, 0]]
            driver.release({})
            advance(plugin.WATCH_S + 10)
            assert driver.limits_held is False


@pytest.mark.parametrize('pause', [40, 400])
def test_the_mode_sent_after_a_long_pause_may_be_shown_late_again(pause):
    with clocked(solar=0) as (driver, server, advance):
        server.fallback = 3
        run(server, driver, advance, HOLD, plugin.LAG_S + 10)
        server.lag = 30
        advance(pause)
        assert run(server, driver, advance, HOLD, 60)[0] == (0, REST, 0)


@pytest.mark.parametrize('address', [35001, 35105, 35137, 36019, 37004, FALLBACK, MODE])
@pytest.mark.parametrize('word', [0, ONES])
def test_single_empty_answers_neither_end_control_nor_change_what_it_does(address, word):
    with clocked(solar=6000) as (driver, server, advance):
        def cycle(command):
            # As control does: a failed reading or a brief failure of a command is bridged.
            try:
                driver.apply(command, {})
            except OSError as failure:
                assert brief_device_failure(failure), failure
            advance(5)
        cycle(limits(3000, 10000))
        for number in range(1, 25):
            driver.connection.identified_at = -9999
            driver.client.close()
            if number % 3 == 0:
                server.words = dict.fromkeys(range(address, address + (51 if address == 35137 else 14)), word)
            with suppress(OSError):
                cycle(limits(3000, 10000))
            server.words = {}
            assert server.mode == CHARGE and 2900 <= server.power <= 3000
        assert not driver.locked


def test_an_empty_answer_during_the_watch_is_no_shutdown():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        for address in (35137, 35187, MODE):
            server.empty[address] = 1
            with suppress(OSError):
                advance(10)
            advance(10)
        assert not notices(driver)


def test_a_battery_power_without_pv_and_grid_is_no_reading():
    # PV answers with zeros by day, the meter as well.
    with goodwe(solar=6000) as (driver, server):
        server.empty = {35105: 1}
        value = watts(driver.read({}, NOW))
        assert value['solar'] is None and value['inverter_ac'] is None
        server.empty, server.forced = {36019: 1}, 0
        assert watts(driver.read({}, NOW))['grid'] is None
        assert watts(driver.read({}, NOW))['grid'] == -5500


# Refused steps

def test_a_device_that_refuses_to_end_the_rest_is_asked_again_soon_and_then_more_rarely():
    with clocked(solar=0) as (driver, server, advance):
        write, tries, refusing = server.write, [], True

        def answer(address, words):
            if words[0] == REST: return write(address, words)
            tries.append(second)
            return 3 if refusing else write(address, words)
        with patch.object(server, 'write', side_effect=answer):
            driver.apply(HOLD, {})
            for second in range(0, 155, 5):
                run(server, driver, advance, FULL, 5)
                assert server.mode == REST and driver.orders.sent == (REST, 0)
            assert tries == [0, 10, 30, 60, 100, 150]
            # Once it has worked, the next refusal is the first one again.
            refusing = False
            for second in range(155, 215, 5): run(server, driver, advance, FULL, 5)
            assert server.mode == AUTO and tries[6] == 210
            driver.apply(HOLD, {})
            refusing, tries[:] = True, []
            for second in range(0, 65, 5): run(server, driver, advance, FULL, 5)
            assert tries == [0, 10, 30, 60]
            # A release ends the count as well.
            for _ in range(2):
                refusing = False
                driver.release({})
                advance(plugin.WATCH_S + 10)
                refusing = True
                assert driver.limits_held is False
                driver.apply(HOLD, {})
                for second in range(0, 105, 5): run(server, driver, advance, FULL, 5)


def test_a_refused_charge_does_not_delay_the_return_to_self_use():
    with clocked(solar=6000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        with patch.object(server, 'write', side_effect=lambda address, words: (
                3 if words[0] == CHARGE else type(server).write(server, address, words))):
            driver.changed_at = -9999
            driver.apply(limits(3000, 10000), {})
            assert server.mode == REST
            driver.apply(FULL, {})
        assert server.mode == AUTO


def test_a_device_that_goes_on_refusing_is_reported():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        with patch.object(server, 'write', side_effect=lambda address, words: (
                3 if words[0] != REST else type(server).write(server, address, words))):
            with pytest.raises(ModbusError) as failure:
                run(server, driver, advance, FULL, 600)
        assert failure.value.exception_code == 3 and not brief_device_failure(failure.value)


@pytest.mark.parametrize('code,failure', [(3, GridChargeUnavailable), (6, ModbusError)])
def test_a_busy_device_is_asked_again_for_a_grid_charge(code, failure):
    with clocked(solar=0) as (driver, server, _):
        server.refused[MODE] = code
        with pytest.raises(failure) as raised:
            driver.apply(GRID, {})
        assert isinstance(raised.value, GridChargeUnavailable) or brief_device_failure(raised.value)
        assert driver.grid_charge_available is (code == 6)


def test_a_lost_answer_is_no_refusal_to_leave_the_rest():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[MODE] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(FULL, {})
        assert brief_device_failure(failure.value)
        server.refused.clear()
        assert sent(server, driver, FULL) == [[AUTO, 0]]


def test_refusals_only_count_in_a_row():
    with clocked(solar=0) as (driver, server, advance):
        for _ in range(4):
            driver.apply(HOLD, {})
            server.refused[MODE] = 3
            with suppress(ModbusError):
                driver.apply(FULL, {})
            server.refused.clear()
            assert run(server, driver, advance, FULL, 70) and server.mode == AUTO


@pytest.mark.parametrize('command,then,mode,power', [
    (HOLD, GRID, CHARGE, 3000), (GRID, HOLD, REST, 0), (GRID, BatteryCommand('grid_charge', 9000), CHARGE, 8000)])
def test_another_control_is_noticed_after_an_own_command_that_was_refused(command, then, mode, power):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        kept = dict(driver.held_settings)
        server.refused[MODE] = 3
        with pytest.raises((GridChargeUnavailable, ModbusError)):
            driver.apply(then, {})
        server.refused.clear()
        assert driver.held_settings == kept
        server.command_of_another(mode, power)
        advance(5)
        assert refused(driver) == 'forcible_foreign'


def test_another_control_is_noticed_after_the_release_of_the_same_mode():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(GRID, {})
        driver.release({})
        advance(plugin.WATCH_S + 10)
        assert driver.limits_held is False
        server.command_of_another(CHARGE, 3000)
        advance(5)
        assert refused(driver) == 'forcible_foreign'


def test_another_control_is_noticed_during_the_own_grid_charge():
    with clocked(solar=0) as (driver, server, advance):
        for mode, power in ((CHARGE, 9000), (2, 0)):
            driver.apply(GRID, {})
            server.command_of_another(mode, power)
            advance(5)
            assert refused(driver, GRID) == 'forcible_foreign'
            server.command_of_another(CHARGE, 4000)


@pytest.mark.parametrize('amps,power', [
    ([0, 20], 8000), ([20, 0], 8000), ([10, 20], 8000), ([3, 4], None), ([0, 0], None)])
def test_a_full_empty_or_cold_battery_does_not_state_its_powers_of_the_moment(amps, power):
    with goodwe() as (driver, server):
        server.amps = amps
        plate = driver.nameplate()
        assert (plate.charge_w, plate.discharge_w) == (power, power)


@pytest.mark.parametrize('rating', [100, ONES])
def test_an_inverter_that_does_not_state_a_plausible_rating_is_only_read(rating):
    # The largest devices have other registers for control.
    with clocked({35001: rating}, solar=0) as (driver, server, _):
        assert refused(driver) == 'control_unsupported' and not server.commands


def test_every_write_is_reported_and_declared_volatile_as_by_the_maker():
    with clocked(solar=0) as (driver, _, _):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        driver.apply(GRID, {})
        assert reported == [('operating_mode', CHARGE), ('power_setpoint', 4000)]
        assert {name for name, _ in reported} == driver.write_durability.volatile


# What was asked, what the inverter has shown of it, and since when

def mismatches(server, driver, advance, command, seconds, step=5):
    """The reasons of the commands that failed, with the second; control repeats them all the same."""
    failed = []
    for second in range(0, seconds, step):
        try:
            driver.apply(command, {})
        except ModbusError as failure:
            failed.append((second, failure.reason))
        advance(step, step)
    return failed


@pytest.mark.parametrize('words', [{}, {MODE: 0, POWER: 0}], ids=['the mode before', 'no mode'])
@pytest.mark.parametrize('battery,first', [(4000, (0,)), (0, (295, 300))], ids=['charging on', 'at rest'])
def test_a_command_that_never_shows_stays_unconfirmed_however_often_it_is_repeated(words, battery, first):
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, GRID, 400)
        server.deaf, server.words, server.forced = True, words, battery
        failed = mismatches(server, driver, advance, HOLD, 600)
        assert failed[0][0] in first and {reason for _, reason in failed} == {'readback_mismatch'}
        # Without a gap in which control would take one of them for a success.
        assert [second for second, _ in failed] == list(range(failed[0][0], 600, 5))
        server.deaf, server.words, server.forced = False, {}, None
        advance(10)
        assert mismatches(server, driver, advance, HOLD, 400)[1:] == []


def test_a_reduction_the_inverter_does_not_carry_out_is_no_success():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, GRID, 400)
        # What the battery does is checked on its own; here only the register tells.
        server.deaf, server.forced = True, 1500
        failed = mismatches(server, driver, advance, BatteryCommand('grid_charge', 1500), 400)
        assert failed[0][0] in (295, 300)
        assert {reason for _, reason in failed} == {'readback_mismatch'}


@pytest.mark.parametrize('lag', [0, 60, 290])
def test_a_charge_that_follows_a_changing_surplus_is_confirmed_in_spite_of_a_late_display(lag):
    chance = Random(5)
    with clocked(solar=6000) as (driver, server, advance):
        server.lag = lag
        for _ in range(200):
            server.solar = chance.randrange(2000, 9000)
            driver.read({}, NOW)
            driver.apply(limits(1500 if chance.random() < .3 else 3000, 10000), {})
            advance(5)


@pytest.mark.parametrize('lag', [60, 295])
def test_a_late_display_of_commands_around_lost_answers_is_no_other_control(lag):
    with clocked(solar=0) as (driver, server, advance):
        server.lag = lag
        for command in (HOLD, GRID, HOLD, FULL, GRID, FULL, HOLD) + (FULL,) * 15:
            server.refused[MODE] = 'lost'
            for _ in range(3):
                with pytest.raises(OSError) as failure:
                    driver.apply(command, {})
                assert brief_device_failure(failure.value)
                advance(8, 8)
            server.refused.clear()
            run(server, driver, advance, command, 10)


def test_a_late_display_after_a_long_outage_is_no_failure():
    with clocked(solar=0) as (driver, server, advance):
        server.lag = 60
        run(server, driver, advance, HOLD, 100)
        server.refused[MODE] = 'lost'
        for _ in range(80):
            with pytest.raises(OSError):
                driver.apply(FULL, {})
            advance(5)
        server.refused.clear()
        run(server, driver, advance, FULL, 100)


def test_a_late_display_from_before_a_restart_is_no_other_control():
    with clocked(solar=0) as (driver, server, advance):
        server.lag, charge = 60, BatteryCommand('grid_charge', 2500)
        for command in (GRID, charge, HOLD):
            run(server, driver, advance, command, 10)
        again = restarted(driver, remote_control=True, grid_charge_supported=True)
        run(server, again, advance, charge, 100)
        again.close()


def test_after_a_restart_an_own_mode_is_a_late_display_for_a_while_and_then_another_control():
    with clocked(solar=0) as (driver, server, advance):
        for command in (HOLD, GRID, HOLD):
            run(server, driver, advance, command, 10)
        again = restarted(driver, remote_control=True)
        run(server, again, advance, HOLD, 400)
        server.command_of_another(CHARGE, 3000)
        for reason in ('readback_mismatch', 'readback_mismatch', 'forcible_foreign'):
            assert refused(again) == reason
            advance(11, 11)
        again.close()


@pytest.mark.parametrize('command,other', [
    (HOLD, (CHARGE, 3000)), (BatteryCommand('grid_charge', 1500), (CHARGE, 4000)), (FULL, (REST, 0))])
def test_an_own_mode_that_returns_after_the_next_one_had_shown_is_another_control(command, other):
    with clocked(solar=0) as (driver, server, advance):
        for before in (HOLD, GRID, command):
            run(server, driver, advance, before, 30)
        server.command_of_another(*other)
        server.commands.clear()
        assert {reason for _, reason in mismatches(server, driver, advance, command, 20)} == {'readback_mismatch'}
        assert refused(driver, command) == 'forcible_foreign'
        driver.release({})
        assert not server.commands and driver.limits_held is False


def test_an_own_mode_that_shows_again_by_the_time_of_the_release_is_ended():
    with clocked(solar=0) as (driver, server, advance):
        for command in (GRID, HOLD):
            run(server, driver, advance, command, 30)
        server.command_of_another(CHARGE, 3000)
        mismatches(server, driver, advance, HOLD, 20)
        assert refused(driver) == 'forcible_foreign'
        server.command_of_another(REST)
        driver.release({})
        assert server.mode == AUTO


@pytest.mark.parametrize('fallback', [2, 10])
def test_a_refused_command_to_keep_the_inverter_running_is_reported_until_self_use_shows(fallback):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = fallback
        if fallback == 10:
            server.stops_after = 40
        driver.release({})
        if fallback == 10:
            advance(40)
        first = notices(driver)
        server.refused[MODE] = 4
        advance(20)
        assert notices(driver) == [*first, 'rejected']
        server.command_of_another(STOPPED)
        advance(60)
        assert notices(driver) == [*first, 'rejected']
        server.refused.clear()
        advance(20)
        assert notices(driver) == first and server.mode == AUTO


@pytest.mark.parametrize('mode', [STOPPED, REST])
def test_commands_to_keep_the_inverter_running_that_have_no_effect_go_on_and_are_reported(mode, caplog):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = 2
        driver.release({})
        # The device goes on showing this.
        server.words = {MODE: mode}
        advance(290)
        assert notices(driver) == ['fallback_unsafe']
        server.commands.clear()
        advance(20)
        assert notices(driver) == ['fallback_unsafe', 'settings_unconfirmed'] and server.commands
        # Said once, not with every reading.
        said = caplog.text.count('settings_unconfirmed')
        advance(60)
        assert said and caplog.text.count('settings_unconfirmed') == said


@pytest.mark.parametrize('mode,power', [(CHARGE, 8000), (2, 0)])
def test_another_control_is_not_ended_to_keep_the_inverter_running(mode, power):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(GRID, {})
        server.fallback = 2
        driver.release({})
        server.refused[MODE] = 4
        advance(10)
        assert len(notices(driver)) == 2
        server.refused.clear()
        server.command_of_another(mode, power)
        server.commands.clear()
        advance(25)
        assert not server.commands and notices(driver) == ['fallback_unsafe']


def test_brief_failures_to_keep_the_inverter_running_are_reported_only_once_they_last():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.command_of_another(STOPPED)
        again = restarted(driver)
        server.refused[MODE] = 6
        with pytest.raises(ModbusError):
            again.release({})
        with patch.object(driver, 'read', again.read):
            advance(60)
            assert notices(again) == ['inverter_stopped']
            server.refused.clear()
            advance(600)
            server.refused[MODE] = 6
            advance(290)
            assert notices(again) == ['inverter_stopped']
            server.words = {MODE: STOPPED}
            advance(310)
            assert notices(again) == ['inverter_stopped', 'rejected']
        again.close()


def test_a_corrected_setting_ends_both_notices_of_an_inverter_that_is_kept_running():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = 2
        driver.release({})
        server.words = {MODE: STOPPED}
        advance(310)
        assert len(notices(driver)) == 2
        server.fallback = 10
        # Watched once more from here on.
        advance(5)
        assert not notices(driver)


def test_an_inverter_that_stops_right_after_the_release_is_started_with_the_next_reading():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.command_of_another(STOPPED)
        advance(5)
        assert server.mode == AUTO and notices(driver) == ['inverter_stopped']


def test_a_mark_without_its_modes_is_unknown_and_not_another_control():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(GRID, {})
        again = restarted(driver)
        again.held_settings = {}
        again.release({})
        assert server.mode == AUTO and again.limits_held is True
        again.close()


# When nothing may be sent

@pytest.mark.parametrize('command', [limits(3000, 10000), HOLD])
def test_without_the_permission_to_charge_from_the_grid_no_charge_is_ordered_at_all(command):
    with clocked(solar=6000, grid_charge_supported=False) as (driver, server, advance):
        server.amps = [10, 25]
        for solar in (6000, 3000, 0, 9000, 200):
            server.solar = solar
            advance(5)
            assert CHARGE not in [row[1] for row in run(server, driver, advance, command, 90)]
            assert server.battery <= max(0, server.solar - server.house)


def test_an_old_surplus_goes_on_but_neither_starts_nor_raises_a_charge():
    with clocked(solar=6000) as (driver, server, advance):
        run(server, driver, advance, limits(0, 10000), 70)
        missing = dict.fromkeys(range(36019, 36027), ONES)
        server.words = missing
        advance(5)
        assert sent(server, driver, limits(2000, 10000)) == [[REST, 0]] or server.mode == REST
        server.words = {}
        advance(5)
        assert sent(server, driver, limits(2000, 10000)) == [[CHARGE, 2000]]
        server.words = missing
        advance(5)
        sent(server, driver, limits(3000, 10000))
        assert (server.mode, server.power) == (CHARGE, 2000)
        sent(server, driver, limits(1000, 10000))
        assert (server.mode, server.power) == (CHARGE, 1000)


def test_a_missing_reading_does_not_end_self_use():
    with clocked(solar=3000) as (driver, server, advance):
        assert sent(server, driver, limits(6000, 7000)) == []
        server.words = dict.fromkeys(range(36019, 36027), ONES)
        advance(25)
        assert sent(server, driver, limits(6000, 7000)) == []
        advance(10)
        assert sent(server, driver, limits(6000, 7000)) == [[REST, 0]]


def test_an_old_surplus_does_not_end_the_rest():
    with clocked(solar=0, house=1000) as (driver, server, advance):
        run(server, driver, advance, HOLD, 10)
        server.solar = 4000
        advance(5)
        run(server, driver, advance, HOLD, 55)
        server.words = dict.fromkeys(range(36019, 36027), ONES)
        advance(10)
        driver.apply(HOLD, {})
        assert server.mode == REST


def test_the_end_of_a_grid_charge_does_not_go_on_charging_with_an_old_surplus():
    with clocked(solar=6000) as (driver, server, advance):
        run(server, driver, advance, GRID, 30)
        server.solar, server.words = 0, dict.fromkeys(range(36019, 36027), ONES)
        advance(5)
        driver.apply(HOLD, {})
        assert server.mode == REST


@pytest.mark.parametrize('after', [False, True])
@pytest.mark.parametrize('state', [3, 4], ids=['fault', 'update'])
def test_a_faulty_inverter_gets_no_command_but_the_release(state, after):
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, 10)
        server.state = state
        advance(5)
        assert not sent_or_none(server, driver, GRID) and refused(driver, GRID) == 'device_fault'
        # The fault may also come only after the release.
        server.state = 1 if after else state
        advance(5)
        driver.release({})
        assert server.mode == AUTO
        server.state = state
        advance(5)
        # Waiting after a fault is no shutdown by the last command.
        server.state = 0
        advance(10)
        assert 'inverter_stopped' not in notices(driver)
        server.state = 1
        advance(5)
        driver.apply(HOLD, {})
        assert server.mode == REST


def sent_or_none(server, driver, command):
    server.commands.clear()
    with suppress(ModbusError):
        driver.apply(command, {})
    return server.commands


def test_a_second_battery_stays_known_through_empty_answers():
    with clocked({39005: 60}, solar=0) as (driver, server, advance):
        for word in (0, ONES):
            server.words = {39005: word}
            value = driver.read({}, NOW)
            assert value.soc is None and value.charge is None
            assert refused(driver) == 'control_unsupported' and not server.commands


def test_a_device_that_is_only_read_has_nothing_to_release_when_the_memory_is_unreadable():
    with clocked(series='BTU') as (driver, server, advance):
        driver.limits_held = None
        driver.release({})
        assert not server.commands and driver.limits_held is None


def test_a_large_inverter_that_names_no_charge_current_is_limited_by_the_command_only():
    with clocked({35001: 20000, 37004: ONES}, solar=12000) as (driver, server, _):
        assert sent(server, driver, limits(15000, 10000)) == []
        assert sent(server, driver, limits(11000, 10000)) == [[CHARGE, 10000]]


@pytest.mark.parametrize('series', ['BTU', 'DTU'])
def test_a_release_does_not_write_to_a_replaced_device(series):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.series = series
        # A mode of somebody else in this device says nothing about the other one.
        server.command_of_another(CHARGE, 9000)
        server.commands.clear()
        for _ in range(2):
            with pytest.raises(ModbusError) as failure:
                again.release({})
            assert failure.value.reason == 'device_identity' and not server.commands and again.limits_held is True
        again.close()


def test_self_use_of_a_replaced_device_does_not_end_the_watch():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.series = 'BTU'
        driver.connection.identified_at = -9999
        driver.client.close()
        advance(plugin.WATCH_S + 60)
        assert driver.limits_held is True


def test_control_taken_over_again_after_another_control_works_as_at_first():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, 30)
        server.command_of_another(CHARGE, 9000)
        mismatches(server, driver, advance, HOLD, 20)
        driver.release({})
        server.command_of_another(AUTO)
        advance(10)
        assert sent(server, driver, HOLD) == [[REST, 0]]
        run(server, driver, advance, HOLD, 60)


def test_a_release_that_is_repeated_while_the_inverter_is_kept_running_changes_nothing(caplog):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = 2
        for _ in range(4):
            driver.release({})
            advance(5)
        assert caplog.text.count('is kept running with repeated commands') == 1


def test_an_inverter_that_is_replaced_while_it_is_kept_running_gets_no_more_commands():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = 2
        driver.release({})
        server.series = 'BTU'
        driver.client.close()
        driver.connection.identified_at = -9999
        server.commands.clear()
        advance(30)
        assert not server.commands and 'device_identity' in notices(driver)


def test_a_battery_that_allows_no_charge_is_not_charged_after_a_grid_charge():
    with clocked(solar=6000) as (driver, server, advance):
        run(server, driver, advance, GRID, 30)
        server.amps = [0, 25]
        advance(5)
        for command in (GRID, GRID, HOLD, HOLD):
            # The first one ends the charge, a new one does not start; control holds the charge instead.
            with suppress(GridChargeUnavailable):
                driver.apply(command, {})
            assert server.mode == REST
            advance(5)


def test_a_missing_meter_that_only_control_needs_is_reported():
    with clocked(solar=6000, grid_meter_enabled=False) as (driver, server, advance):
        def reads(first, last):
            for second in range(first, last, 5):
                value = driver.read({}, NOW + timedelta(seconds=second))
                assert 'grid' not in value.measurements and 'grid' not in driver._source_problems
            return [problem['reason'] for row in driver.telemetry_status if row['scope'].endswith('control_meter')
                    for problem in row['source_problems']]
        server.words = dict.fromkeys(range(36019, 36027), ONES)
        assert not reads(0, 30) and reads(30, 40) == ['not_reported']
        server.words = {}
        assert not reads(40, 45)
        server.words, server.forced = pair(36025, -5500), 0
        assert not reads(45, 75) and reads(75, 85) == ['sign_conflict']


def test_a_missing_meter_of_the_site_is_not_reported_twice():
    with clocked() as (driver, server, _):
        server.words = dict.fromkeys(range(36019, 36027), ONES)
        for second in range(0, 60, 5):
            driver.read({}, NOW + timedelta(seconds=second))
        assert not [row for row in driver.telemetry_status if row['scope'].endswith('control_meter')]


@pytest.mark.parametrize('soc', [50, 97, 100])
def test_a_battery_that_discharges_in_spite_of_a_grid_charge_is_a_failed_charge(soc):
    with clocked(solar=0) as (driver, server, advance):
        server.soc, server.forced = soc, -1500
        advance(5)
        with pytest.raises(GridChargeUnavailable):
            run(server, driver, advance, GRID, 200)
        # Holding the charge only counts once the battery does it.
        assert refused(driver) == 'readback_mismatch'
        server.forced = None
        driver.apply(HOLD, {})


def test_a_battery_that_charges_with_more_than_ordered_is_a_failed_charge_each_time():
    with clocked(solar=0) as (driver, server, advance):
        for _ in range(3):
            assert driver.grid_charge_available
            server.forced = 4000
            advance(5)
            with pytest.raises(GridChargeUnavailable):
                run(server, driver, advance, BatteryCommand('grid_charge', 1500), 200)
            server.forced = None
            run(server, driver, advance, HOLD, 905)
        assert not driver.grid_charge_available


@pytest.mark.parametrize('watts,forced,words', [
    (4000, 4350, {}), (100, 60, {}),
    # The power of the battery is not known.
    (4000, 4000, {35184: 2})])
def test_a_charge_that_is_nearly_as_ordered_or_cannot_be_measured_goes_on(watts, forced, words):
    with clocked(words, solar=0) as (driver, server, advance):
        server.forced = forced
        advance(5)
        run(server, driver, advance, BatteryCommand('grid_charge', watts), 250)


# The cycle of control

@pytest.mark.parametrize('cycle', [3, 5, 7, 8, 11])
def test_the_inverter_gets_a_command_in_time_whatever_the_cycle_of_control(cycle):
    with clocked(solar=0) as (driver, server, advance):
        server.fallback = 3
        last, gaps = 0, []
        for second in range(0, 600, cycle):
            if sent(server, driver, HOLD):
                gaps.append(second - last)
                last = second
            advance(cycle, cycle)
            assert server.mode == REST
        # One of them may get lost: twice the time is still less than the 30 s after which the inverter decides.
        assert max(gaps) < 15


def test_backup_keeps_the_time_of_its_last_report():
    with goodwe() as (driver, server):
        for server.state in (1, 2):
            driver.read({}, NOW)
        server.state = 0
        later = NOW + timedelta(seconds=90)
        assert driver.read({}, later).power_supply == PowerSupplyReading('backup', NOW)


@pytest.mark.parametrize('state', [3, 4, 5, ONES], ids=['fault', 'update', 'check', 'unknown'])
def test_a_state_that_tells_nothing_does_not_renew_the_grid_status(state):
    with goodwe() as (driver, server):
        driver.read({}, NOW)
        server.state = state
        assert driver.read({}, NOW + timedelta(seconds=90)).power_supply == PowerSupplyReading('grid', NOW)


# Less power counts as freed only once the inverter shows it

@contextmanager
def two_storages(**options):
    """A site of two inverters with a common clock: ``step(command)`` is one cycle of control."""
    with clocked(solar=0, **options) as (_, first, advance), goodwe(solar=0) as (_, second):
        site = DeviceSite(None, [{
            'id': f'goodwe{number}', 'name': f'GoodWe {number}', 'kind': 'battery', 'plugin': 'goodwe_modbus',
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True,
                           'grid_charge_supported': True, 'grid_meter_enabled': number == 0},
            'charge_w': 4000, 'discharge_w': 4000, 'capacity_wh': 10000}
            for number, server in enumerate((first, second))])

        def step(command):
            try:
                site.apply(replace(command, min_soc=10, max_soc=90), {})
                return None
            except OSError as failure:
                return failure
            finally:
                advance(5)
                second.tick(5)
        try:
            yield first, second, step
        finally:
            site.close()


def test_a_second_storage_only_gets_the_power_the_first_has_given_up():
    charge = BatteryCommand('grid_charge', 4000)
    with two_storages() as (first, second, step):
        second.soc = 90
        assert step(charge) is None and (first.battery, second.battery) == (4000, 0)
        # Full now, but it acknowledges the rest without doing it.
        first.soc, second.soc, first.deaf = 90, 50, True
        for _ in range(6):
            failure = step(charge)
            assert failure.reason == 'readback_mismatch' and brief_device_failure(failure)
            assert second.battery <= 0
        first.deaf = False
        assert step(charge) is None and (first.battery, second.battery) == (0, 4000)


@pytest.mark.parametrize('sun', [0, 1500, 3000, 6000])
@pytest.mark.parametrize('load', [250, 1000, 2500, 5000])
def test_two_inverters_controlled_as_a_group_cover_the_house_as_well_as_without_control(sun, load):
    houses = [House('goodwe_modbus', goodwe, 2, sun, load, controlled=controlled) for controlled in (False, True)]
    for house in houses:
        with house:
            house.run(120)
    left_alone, controlled = houses
    assert controlled.app.armed and controlled.imported <= left_alone.imported + 1
    assert controlled.exported <= left_alone.exported + 1


@pytest.mark.parametrize('count', [1, 2])
@pytest.mark.parametrize('plan', ['SELF_CONSUMPTION', 'IDLE', 'NON_EXPORT'])
def test_a_car_that_starts_with_help_of_the_battery_goes_on_charging(count, plan):
    with House('goodwe_modbus', goodwe, count, 1100, 300, plan=plan, car=True) as house:
        house.run(600)
        assert (house.starts, house.stops) == (1, 0) and house.car_w and house.imported < 5


@pytest.mark.parametrize('plan', ['SELF_CONSUMPTION', 'IDLE', 'FORCED_CHARGE'])
@pytest.mark.parametrize('register,code', [(MODE, 4), (MODE, 2), (FALLBACK, 4), (FALLBACK, 2)])
def test_a_register_that_is_refused_for_a_moment_does_not_end_the_control(plan, register, code):
    with House('goodwe_modbus', goodwe, 1, 3000, 1000, plan=plan, grid_charge_supported=True) as house:
        house.run(20)
        house.servers[0].errors[register] = code
        house.run(25)
        house.servers[0].errors.clear()
        house.run(30)
        assert house.app.armed and 'runtime' not in house.app.errors


def test_a_battery_left_at_rest_before_the_address_changed_works_again_under_control():
    with House('goodwe_modbus', goodwe, 1, 0, 1000) as house:
        house.servers[0].command_of_another(REST)
        house.run(120)
        assert house.app.armed and house.servers[0].battery == -1000


@pytest.mark.parametrize('register', (35105, 35137, 36019, 37004, 35001))
@pytest.mark.parametrize('failure', [2, 4, 'empty'])
def test_a_brief_failure_of_one_inverter_does_not_end_the_control_of_the_group(register, failure):
    with House('goodwe_modbus', goodwe, 2, 3000, 1000) as house:
        house.run(20)
        server = house.servers[1]
        if failure == 'empty':
            server.empty[register] = 2
        else:
            server.errors[register] = failure
        house.run(10)
        server.errors.clear()
        house.run(60)
        assert house.app.armed and house.imported + house.exported < 10


@pytest.mark.parametrize('register', (35001, 35105, 35137, 36019, 37004))
def test_a_measurement_that_is_refused_although_it_was_there_is_a_brief_failure(register):
    with clocked() as (driver, server, _):
        driver.client.close()
        server.errors[register] = 2
        modbus_device.monotonic.side_effect = lambda: 1e6
        with pytest.raises(OSError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)


def test_a_register_not_every_device_has_may_be_gone_after_an_update():
    with clocked(solar=3000) as (driver, server, _):
        driver.client.close()
        server.errors[39005] = 2
        modbus_device.monotonic.side_effect = lambda: 1e6
        assert driver.read({}, NOW).soc == 50


def test_each_time_values_of_the_battery_are_missing_for_a_moment_is_a_brief_failure():
    with clocked(solar=3000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 9000, 9000, min_soc=5, max_soc=95, net_demand_w=-2500), {})
        for _ in range(2):
            server.words[35184] = 0  # No battery.
            with pytest.raises(OSError):
                driver.read({}, NOW)
            del server.words[35184]
            for _ in range(0, plugin.MISSING_S, 5):
                advance(5)


def test_values_of_the_battery_that_stay_missing_do_not_hide_the_others():
    with clocked(solar=3000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 9000, 9000, min_soc=5, max_soc=95, net_demand_w=-2500), {})
        server.words[35184] = 0  # No battery.
        with pytest.raises(OSError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)
        for _ in range(0, plugin.MISSING_S, 5):
            with suppress(OSError):
                advance(5)
        value = driver.read({}, NOW)
        assert value.soc is None and value.measurements['solar'].value == 3000


def test_with_an_older_reading_the_battery_does_not_come_back_from_the_rest_at_once():
    with clocked(solar=3000) as (driver, server, advance):
        assert sent(server, driver, limits(0, 10000)) == [[REST, 0]]
        server.house = 5000
        advance(5)
        server.errors[36019] = 4
        with suppress(OSError):
            driver.read({}, NOW)
        driver.apply(limits(0, 10000), {})
        assert server.mode == REST
        server.errors.clear()
        driver.read({}, NOW)
        driver.apply(limits(0, 10000), {})
        assert server.mode == AUTO


def share(demand, **command):
    return BatteryCommand(**{'mode': 'limits', 'net_demand_w': demand, **command})


@pytest.mark.parametrize('command,mode', [
    # What the group has to cover is more than this inverter may deliver.
    (share(3000, discharge_w=2000), REST), (share(3000, discharge_w=3000), AUTO),
    (share(3000), REST), (share(-3000), REST), (share(-800, discharge_w=290), REST), (share(0), REST),
    (share(-3000, charge_w=1000), AUTO), (share(-3000, charge_w=1000, mode='block_discharge'), AUTO)],
    ids=['too much', 'its part', 'nothing to deliver', 'nothing to take', 'a car that does not charge yet', 'nothing',
         'part of the surplus', 'part of the surplus, no discharge'])
def test_an_inverter_of_a_group_goes_by_its_share_and_not_by_the_whole_house(command, mode):
    with clocked(solar=0, house=6000) as (driver, server, _):
        driver.apply(HOLD, {})
        sent(server, driver, command)
        assert server.mode == mode


def test_a_share_within_what_the_battery_allows_needs_no_limit():
    # 10 A at 400 V: the battery delivers no more on its own.
    with clocked(solar=0, house=6000) as (driver, server, _):
        driver.apply(HOLD, {})
        server.amps = [25, 10]
        driver.read({}, NOW)
        assert sent(server, driver, share(5000, discharge_w=4000)) == [[AUTO, 0]]


def test_an_inverter_of_a_group_does_not_swing_at_the_edge_of_its_power():
    with clocked(solar=0, house=6000) as (driver, server, advance):
        modes = []
        # The last time at which it was too much is 60 s before self-use comes back.
        for demand in (2900, 3100) * 12 + (2900,) * 20:
            driver.apply(share(demand, discharge_w=min(demand, 3000)), {})
            modes.append(server.mode)
            advance(5)
        assert modes == [AUTO] + [REST] * 34 + [AUTO] * 9


@pytest.mark.parametrize('lag,waits', [(0, 0), (2, 4)])
def test_a_reduction_waits_a_moment_for_the_inverter_to_show_it(lag, waits):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(GRID, {})
        advance(5)
        # The battery needs longer than the display.
        server.lag, server.forced = lag, 4000
        server.waits.reset_mock()
        assert sent(server, driver, HOLD) == [[REST, 0]] and server.waits.call_count == waits


def test_a_battery_power_that_is_no_number_does_not_tell_that_the_battery_follows():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(GRID, {})
        advance(5)
        server.deaf = True
        server.words.update(pair(35182, 5_000_000))
        assert refused(driver) == 'readback_mismatch'


def test_a_late_display_is_no_failure_while_the_battery_follows():
    with clocked(solar=6000) as (driver, server, advance):
        server.lag = 60
        for command in (GRID, HOLD, FULL, limits(2000, 2000), GRID, FULL, limits(0, 0)):
            run(server, driver, advance, command, 30)
        assert not server.waits.called


@pytest.mark.parametrize('before,command,forced', [
    (GRID, HOLD, 4000), (GRID, FULL, 4000), (GRID, BatteryCommand('grid_charge', 1000), 4000), (None, HOLD, -2000)])
def test_a_reduction_that_does_not_show_and_the_battery_does_not_follow_is_no_success(before, command, forced):
    with clocked(solar=0) as (driver, server, advance):
        if before:
            driver.apply(before, {})
            advance(5)
        server.deaf, server.forced = True, forced
        for _ in range(3):
            assert refused(driver, command) == 'readback_mismatch'
            advance(5)
        server.deaf, server.forced = False, None
        advance(10)
        driver.apply(command, {})


# A battery that takes minutes to follow

@pytest.mark.parametrize('house,before,command,low', [
    (500, GRID, BatteryCommand('grid_charge', 1000), 1000), (500, GRID, HOLD, 0), (500, GRID, FULL, -500),
    (500, GRID, limits(0, 10000), -500), (6000, FULL, HOLD, 0), (6000, FULL, limits(10000, 1000), 0)],
    ids=['less', 'block', 'free', 'no charge', 'block discharging', 'less discharging'])
def test_a_battery_that_comes_down_slowly_follows_the_command(house, before, command, low):
    with clocked(solar=0, house=house) as (driver, server, advance):
        run(server, driver, advance, before, 60)
        start = server.battery
        assert abs(start) >= 4000
        for second in range(0, 900, 5):
            # As fast as a real hybrid inverter of another maker.
            change = min(abs(low - start), 8 * second)
            server.forced = start + (change if low > start else -change)
            advance(5)
            driver.apply(command, {})
        assert server.battery == low


def test_a_capped_charge_that_comes_down_slowly_follows_the_limit():
    with clocked(solar=6000) as (driver, server, advance):
        run(server, driver, advance, FULL, 60)
        for second in range(0, 900, 5):
            server.forced = max(1000, 5500 - 8 * second)
            advance(5)
            driver.apply(limits(1000, 10000), {})
        assert (server.mode, server.power, server.battery) == (CHARGE, 1000, 1000)


@pytest.mark.parametrize('before,command,sign', [
    (GRID, BatteryCommand('grid_charge', 1000), 1), (FULL, HOLD, -1)], ids=['charge', 'rest'])
@pytest.mark.parametrize('fallen', [200, 1600])
def test_a_battery_that_no_longer_comes_down_does_not_follow(before, command, sign, fallen):
    with clocked(solar=0, house=4000) as (driver, server, advance):
        run(server, driver, advance, before, 60)
        assert server.battery == sign * 4000
        for second in range(0, fallen // 8, 5):
            server.forced = sign * (4000 - 8 * second)
            advance(5)
            driver.apply(command, {})
        with pytest.raises(GridChargeUnavailable if sign > 0 else ModbusError) as failure:
            for second in range(0, 2 * plugin.EFFECT_S, 5):
                # Up and down around the same power.
                server.forced = sign * (4000 - fallen + (200 if second % 10 else -200))
                advance(5)
                driver.apply(command, {})
        assert sign > 0 or failure.value.reason == 'readback_mismatch'
        assert plugin.EFFECT_S - 30 <= second <= plugin.EFFECT_S + 5


def test_a_discharge_that_comes_down_slowly_ends_the_charge_but_not_the_control():
    with clocked(solar=0, house=6000) as (driver, server, advance):
        run(server, driver, advance, FULL, 60)
        declined = []
        for second in range(0, 800, 5):
            server.forced = min(0, -6000 + 8 * second)
            advance(5)
            try:
                driver.apply(GRID, {})
            except GridChargeUnavailable:
                declined.append(second)
                driver.apply(HOLD, {})
        # It took too long to charge; the rest counts all the same.
        assert plugin.START_S <= declined[0] <= plugin.START_S + 10 and server.mode == REST


# A shutdown the inverter reports

@pytest.mark.parametrize('trouble', [
    lambda server: server.empty.update({35137: 1000}), lambda server: server.errors.update({35137: 6}),
    lambda server: server.words.update(dict.fromkeys(range(35137, 35188), ONES))],
    ids=['empty', 'busy', 'nothing but ones'])
@pytest.mark.parametrize('released', [False, True])
def test_a_reported_shutdown_is_ended_at_once_although_the_measurements_fail(trouble, released):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        if released:
            driver.release({})
        advance(5)
        server.command_of_another(STOPPED)
        trouble(server)
        with pytest.raises(OSError):
            driver.read({}, NOW)
        assert server.mode == AUTO and driver.locked


def test_a_failed_measurement_keeps_its_cause_although_the_mode_cannot_be_read_either():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors.update({35137: 6, MODE: 6})
        with pytest.raises(ModbusError):
            driver.read({}, NOW)
        assert driver.read_diagnostics['failure']['stage'] == 'energy'


def test_a_device_that_does_not_answer_is_not_asked_for_its_mode_as_well():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[35137] = 'lost'
        server.requests.clear()
        with pytest.raises(OSError):
            driver.read({}, NOW)
        assert MODE not in {address for _, address, _ in server.requests}


def test_an_inverter_that_is_kept_running_is_reported_once_also_without_measurements(caplog):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[35137] = 6
        for _ in range(3):
            server.command_of_another(STOPPED)
            with pytest.raises(OSError):
                driver.read({}, NOW)
            assert server.mode == AUTO
        # The same if the inverter goes on showing the shutdown.
        server.words = {MODE: STOPPED}
        with pytest.raises(OSError):
            driver.read({}, NOW)
        assert caplog.text.count('is kept running with repeated commands') == 1


def test_a_failed_measurement_after_a_release_does_not_read_the_mode_twice():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[35137] = 6
        server.requests.clear()
        with pytest.raises(OSError):
            driver.read({}, NOW)
        assert [address for _, address, _ in server.requests].count(MODE) == 1


def test_an_older_mode_of_this_plugin_does_not_keep_an_inverter_switched_off():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = 2
        driver.release({})
        advance(20)
        assert driver.keeping
        server.command_of_another(REST)
        advance(30)
        server.command_of_another(STOPPED)
        advance(5)
        assert server.mode == AUTO


@pytest.mark.parametrize('state', [5, 7, ONES])
def test_a_release_is_only_complete_once_the_inverter_says_what_it_does(state):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.state = state
        advance(plugin.WATCH_S + 60)
        assert driver.limits_held and not notices(driver)
        advance(plugin.UNREAD_S)
        assert driver.limits_held and notices(driver)
        server.state = 1
        advance(5)
        assert driver.limits_held is False and not notices(driver)


# Who may be written to

@pytest.mark.parametrize('state,supply', [(3, 'unknown'), (4, 'unknown'), (5, 'unknown'), (ONES, 'unknown'), (0, None)])
def test_a_first_state_that_tells_nothing_about_the_grid_is_unknown(state, supply):
    with goodwe() as (driver, server):
        server.state = state
        first = driver.read({}, NOW).power_supply
        assert (first and first.mode) == supply
        server.state = 0
        assert driver.read({}, NOW).power_supply is None
        server.state = 1
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


UNSUITED = {'only read': {'series': 'BTU'}, 'too large': {35001: 60000}, 'two batteries': {39005: 40}}


def replace_device(driver, server, change):
    """Another inverter answers at the address on the next connection."""
    server.series = change.get('series', server.series)
    server.words.update({key: value for key, value in change.items() if key != 'series'})
    driver.client.close()


@pytest.mark.parametrize('change', UNSUITED.values(), ids=UNSUITED)
def test_a_device_that_took_the_place_of_the_inverter_is_never_written_to(change):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        server.commands.clear()
        replace_device(driver, server, {**change, 35010: 0x3939})
        assert refused(driver) in ('control_unsupported', 'device_identity')
        with pytest.raises(ModbusError):
            driver.release({})
        assert not server.commands and driver.limits_held is True


@pytest.mark.parametrize('change', UNSUITED.values(), ids=UNSUITED)
def test_after_a_restart_an_unsuited_device_keeps_the_mark_and_gets_no_command(change):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        replace_device(driver, server, change)
        again = restarted(driver, remote_control=True)
        # The file no longer says which inverter it was.
        again.held_settings = {}
        server.commands.clear()
        again.read({}, NOW)
        with pytest.raises(ModbusError) as failure:
            again.release({})
        assert failure.value.reason == 'control_unsupported' and not server.commands and again.limits_held is True
        again.close()


@pytest.mark.parametrize('change', UNSUITED.values(), ids=UNSUITED)
def test_an_unsuited_device_is_not_kept_running(change):
    with clocked(solar=0) as (driver, server, advance):
        server.fallback = 2
        driver.connection.fallback = 10
        with patch.object(type(driver), '_check_fallback'):
            driver.apply(HOLD, {})
        driver.release({})
        advance(10)
        assert driver.keeping
        replace_device(driver, server, {**change, 35010: 0x3939})
        server.commands.clear()
        advance(60)
        assert not server.commands and driver.limits_held is True


def test_a_new_inverter_is_controlled_once_the_former_one_was_released():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(plugin.WATCH_S + 10)
        assert driver.limits_held is False
        replace_device(driver, server, {'series': 'EHU', 35010: 0x3939})
        assert sent(server, driver, HOLD) == [[REST, 0]]


def test_a_second_battery_that_shows_up_during_control_does_not_prevent_the_release():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.words[39005] = 40
        advance(5)
        assert refused(driver) == 'control_unsupported'
        driver.release({})
        assert server.mode == AUTO


@pytest.mark.parametrize('words,second', [
    ({45374: 1, 35262: 3800}, True), ({45374: 1, 35262: 30}, False), ({45374: 0, 35262: 3800}, False),
    ({45374: ONES, 35262: ONES}, False)])
def test_a_second_battery_is_noticed_even_when_it_is_empty(words, second):
    with clocked(words, solar=0) as (driver, server, _):
        value = driver.read({}, NOW)
        assert (value.soc is None) is second and driver.connection.second_battery is second
        if second:
            assert refused(driver) == 'control_unsupported' and not server.commands


def test_a_charge_from_the_grid_begins_only_after_another_look_at_the_behaviour_without_commands():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        server.fallback = 2
        assert refused(driver, GRID) == 'fallback_unsafe' and server.mode == REST


# What happens between two readings, and what a late display proves

def test_backup_seen_while_a_command_is_checked_is_reported_although_the_next_reading_fails():
    with clocked(solar=0) as (driver, server, advance):
        server.lag, server.state = 60, 2
        driver.apply(HOLD, {})
        server.errors[35137] = 6
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('backup', NOW)
        # Said once: the state may be another one by now.
        with pytest.raises(OSError):
            driver.read({}, NOW + timedelta(seconds=5))


def test_backup_seen_while_a_command_is_checked_is_reported_although_the_inverter_then_stops_answering():
    with clocked(solar=0) as (driver, server, advance):
        server.lag, server.state = 60, 2
        driver.apply(HOLD, {})
        with patch.object(driver.connection, 'energy', side_effect=TimeoutError):
            assert driver.read({}, NOW).power_supply == PowerSupplyReading('backup', NOW)


@pytest.mark.parametrize('state', [3, 4], ids=['fault', 'update'])
def test_a_fault_that_shows_while_a_command_is_checked_pauses_the_control(state):
    with clocked(solar=0) as (driver, server, advance):
        server.lag, server.state = 60, state
        assert refused(driver) == 'device_fault'


@pytest.mark.parametrize('restart', [False, True])
def test_an_earlier_command_shown_late_does_not_confirm_the_same_one_again(restart):
    with clocked(solar=0, house=2000) as (driver, server, advance):
        server.lag = 60
        run(server, driver, advance, HOLD, 65)
        if restart:
            driver = restarted(driver, remote_control=True, grid_charge_supported=True)
            driver.read({}, NOW)
            server.command_of_another(AUTO)
        else:
            driver.apply(FULL, {})
            advance(5)
        # Acknowledged only; what shows is the rest from before.
        server.deaf = True
        assert server.display == (REST, 0) and server.battery == -2000
        assert refused(driver) == 'readback_mismatch'
        server.deaf = False
        advance(10)
        driver.apply(HOLD, {})
        driver.close()


def test_a_battery_that_asks_for_a_charge_at_rest_does_not_end_control_after_a_restart():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, HOLD, 30)
        server.forced = 900
        again = restarted(driver, remote_control=True)
        for _ in range(10):
            again.read({}, NOW)
            again.apply(HOLD, {})
            advance(5)
        again.close()


@pytest.mark.parametrize('watts', [120, 250])
def test_the_end_of_a_small_charge_is_no_success_while_the_battery_goes_on_charging(watts):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', watts), {})
        advance(5)
        server.deaf, server.lag = True, 60
        assert server.battery == watts and refused(driver) == 'readback_mismatch'


def test_after_a_charge_without_effect_the_block_only_counts_once_the_battery_stands():
    with clocked(solar=0, house=2000) as (driver, server, advance):
        server.forced = -2000
        with pytest.raises(GridChargeUnavailable):
            run(server, driver, advance, GRID, 200)
        # The inverter shows the rest at once, but its battery goes on.
        assert refused(driver) == 'readback_mismatch' and server.display[0] == REST
        advance(5)
        server.forced = None
        driver.apply(HOLD, {})


# Refusals and lost answers

@pytest.mark.parametrize('failure', ['lost', 6, 3])
def test_a_return_to_self_use_that_did_not_arrive_is_tried_until_it_does(failure):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.deaf = True
        driver.release({})
        advance(plugin.WATCH_S - 10)
        server.deaf, server.refused[MODE] = False, failure
        advance(120)
        server.refused.clear()
        advance(10)
        assert server.mode == AUTO


def test_a_second_start_of_a_charge_that_is_refused_does_not_hide_the_first_without_an_answer():
    with clocked(solar=0) as (driver, server, advance):
        server.refused[MODE] = 'landed'
        with pytest.raises(OSError):
            driver.apply(GRID, {})
        advance(5)
        server.refused[MODE] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(GRID, {})
        assert server.battery == 4000 and driver.limits_held is True
        server.refused.clear()
        driver.release({})
        assert server.mode == AUTO


@pytest.mark.parametrize('shown', [AUTO, 0], ids=['self-use', 'nothing'])
def test_a_charge_from_before_a_restart_is_ended_whatever_the_inverter_shows(shown):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(GRID, {})
        server.words = {MODE: shown, POWER: 0}
        again = restarted(driver, remote_control=True)
        again.read({}, NOW)
        again.release({})
        assert server.mode == AUTO
        again.close()


def test_an_inverter_that_refuses_to_charge_a_battery_within_a_limit_rests_it_and_stays_controlled():
    with clocked(solar=6000) as (driver, server, advance):
        with patch.object(server, 'write', side_effect=lambda address, words: (
                3 if words[0] == CHARGE else type(server).write(server, address, words))):
            run(server, driver, advance, limits(3000, 10000), 900)
            assert server.mode == REST
            # Later on still tried about once a minute.
            server.write.reset_mock()
            run(server, driver, advance, limits(3000, 10000), 300)
            assert sum(call.args[1][0] == CHARGE for call in server.write.call_args_list) >= 4


@pytest.mark.parametrize('amps,command', [([0, 25], limits(0, 10000)), ([25, 0], HOLD), ([0, 0], limits(0, 0))],
                         ids=['full', 'empty', 'cold'])
def test_a_direction_the_battery_blocks_itself_needs_no_command_that_could_be_refused(amps, command):
    with clocked(solar=0) as (driver, server, advance):
        server.amps, server.refused[MODE] = amps, 3
        advance(5)
        assert run(server, driver, advance, command, 60) == []


@pytest.mark.parametrize('soc,available', [(97, True), (50, False)])
def test_a_charge_refused_because_the_battery_is_full_does_not_switch_charging_off_for_good(soc, available):
    with clocked(solar=0) as (driver, server, advance):
        server.soc, server.refused[MODE] = soc, 3
        for _ in range(plugin.ATTEMPTS):
            advance(plugin.RETRY_S, 60)
            with pytest.raises(GridChargeUnavailable):
                driver.apply(GRID, {})
        server.refused.clear()
        advance(plugin.RETRY_S, 60)
        assert driver.grid_charge_available is available


def test_a_refused_end_of_a_charge_leaves_the_time_without_effect_counting():
    with clocked(solar=0) as (driver, server, advance):
        server.forced = 0
        for second in range(0, plugin.START_S + 5, 5):
            driver.apply(GRID, {})
            if second == 100:
                server.refused[MODE] = 6
                refused(driver)
                server.refused.clear()
            advance(5)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(GRID, {})


def test_the_behaviour_without_commands_is_read_before_a_charge_that_keeps_a_limit_as_well():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.solar = 6000
        run(server, driver, advance, HOLD, 20)
        server.fallback = 2
        with pytest.raises(ModbusError) as failure:
            run(server, driver, advance, limits(3000, 10000), 70)
        assert failure.value.reason == 'fallback_unsafe' and CHARGE not in {words[1] for words in server.commands}


# The inverter that got the commands

OTHER = {35010: 0x3939}


@pytest.mark.parametrize('watching', [False, True])
def test_after_a_restart_another_inverter_does_not_get_the_end_of_a_command(watching, caplog):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        if watching: driver.release({})
        replace_device(driver, server, OTHER)
        again = restarted(driver, remote_control=True)
        server.commands.clear()
        again.read({}, NOW)
        for _ in range(3):
            with pytest.raises(ModbusError) as failure:
                again.release({})
            assert failure.value.reason == 'device_identity'
        assert again.limits_held is True
        # The former one answers again: a garbled number, or the addresses were only swapped for a while.
        server.words.clear()
        again.release({})
        assert server.commands == [(MODE, AUTO, 0)]
        again.close()


def test_an_inverter_that_was_exchanged_is_controlled_after_a_second_look(caplog):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        replace_device(driver, server, OTHER)
        server.commands.clear()
        assert refused(driver) == 'device_identity'
        advance(60)
        driver.release({})
        assert not server.commands and driver.limits_held is False
        assert caplog.text.count('goodwe_modbus device_exchanged') == 1
        driver.apply(HOLD, {})
        assert server.mode == REST


@pytest.mark.parametrize('released', [True, False], ids=['after the release', 'during control'])
def test_an_inverter_in_place_of_the_former_is_left_alone_until_it_is_controlled(released):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        if released:
            driver.release({})
        replace_device(driver, server, OTHER)
        server.command_of_another(AUTO)
        server.commands.clear()
        if not released:
            assert refused(driver) == 'device_identity'
        advance(65)
        driver.release({})
        advance(10)
        assert not server.commands and driver.limits_held is False


def test_an_inverter_in_place_of_the_former_that_is_switched_off_is_not_started():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        replace_device(driver, server, OTHER)
        server.command_of_another(STOPPED)
        server.commands.clear()
        server.errors[35105] = 4
        for _ in range(16):
            with suppress(OSError):
                advance(5)
        assert not server.commands and not driver.locked


def test_a_charge_soon_after_a_release_gets_its_full_time():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(GRID, {})
        driver.release({})
        advance(plugin.START_S + 20)
        assert sent(server, driver, GRID) == [[CHARGE, 4000]]


def test_a_release_that_worked_only_after_hours_is_watched_like_any_other():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.deaf = True
        driver.release({})
        advance(2 * plugin.AGAIN_S)
        assert server.mode == REST
        server.deaf = False
        for _ in range(0, plugin.AGAIN_S + 60, 5):
            if server.mode != AUTO:
                advance(5)
        assert server.mode == AUTO
        advance(plugin.LAG_S)
        assert driver.limits_held is True
        advance(plugin.WATCH_S - plugin.LAG_S + 10)
        assert driver.limits_held is False


@pytest.mark.parametrize('between', [{}, {35010: 0x3838}], ids=['the former one', 'a third one'])
def test_an_inverter_only_counts_as_exchanged_if_the_same_other_one_answers_all_the_time(between):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        former, kept = dict(server.words), dict(driver.held_settings)
        for words in (OTHER, between):
            server.words = {**former, **words}
            driver.client.close()
            with suppress(ModbusError):
                driver.apply(HOLD, {})
            advance(60)
        server.words = {**former, **OTHER}
        driver.client.close()
        assert refused(driver) == 'device_identity' and driver.held_settings == kept


def test_a_serial_number_that_is_missing_right_now_leaves_the_release_open():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=True)
        server.commands.clear()
        server.empty[35001] = 3
        for _ in range(3):
            with pytest.raises(OSError) as failure:
                again.release({})
            assert brief_device_failure(failure.value) and again.limits_held is True and not server.commands
        again.release({})
        assert server.mode == AUTO
        again.close()


@pytest.mark.parametrize('change', [{39005: 40}, {35001: 60000}], ids=['two batteries', 'too large'])
def test_the_inverter_that_got_the_commands_is_released_after_a_restart_although_it_is_only_read_by_now(change):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.words.update(change)
        again = restarted(driver, remote_control=True)
        again.read({}, NOW)
        again.release({})
        assert server.mode == AUTO
        again.close()


@pytest.mark.parametrize('enabled', [True, False])
def test_the_setup_does_not_propose_a_meter_the_user_has_switched_off(enabled):
    with goodwe(solar=15000, house=500, grid_meter_enabled=enabled) as (driver, _):
        assert driver.nameplate().grid_meter is (True if enabled else None)


# A battery that does not take a charge, and answers without content

def test_a_charge_without_effect_is_tried_again_every_six_hours_after_the_third_time():
    with clocked(solar=0) as (driver, server, advance):
        server.forced = 0
        tries = []
        for _ in range(5):
            with pytest.raises(GridChargeUnavailable):
                run(server, driver, advance, GRID, 200)
            driver.apply(HOLD, {})
            waited = 0
            while not driver.grid_charge_available and waited < 30000:
                advance(300, 300)
                waited += 300
            tries.append(waited)
        assert tries == [900, 900, 21600, 21600, 21600]
        # Once it charges, the count starts anew.
        server.forced = None
        run(server, driver, advance, GRID, 30)
        server.forced = 0
        with pytest.raises(GridChargeUnavailable):
            run(server, driver, advance, GRID, 200)
        advance(900, 300)
        assert driver.grid_charge_available


def test_no_charge_starts_while_the_battery_takes_nothing_and_that_is_no_failed_attempt():
    with clocked(solar=0) as (driver, server, advance):
        server.amps = [0, 25]
        advance(5)
        for _ in range(plugin.ATTEMPTS + 1):
            with pytest.raises(GridChargeUnavailable):
                driver.apply(GRID, {})
            advance(5)
        assert not server.commands and driver.grid_charge_available
        server.amps = [25, 25]
        advance(5)
        assert sent(server, driver, GRID) == [[CHARGE, 4000]]


def test_a_charge_goes_over_into_rest_once_the_battery_takes_nothing_any_more():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, GRID, 20)
        server.amps = [0, 25]
        advance(5)
        assert sent(server, driver, GRID) == [[REST, 0]] and driver.failures == 0


# Registers of everything the plugin reads, each answering without content.
BLOCKS = [35001, 35103, 35137, 35171, 35180, 35187, 35301, 36025, 37002, 37004, 39005, 45374, FALLBACK, MODE]


@pytest.mark.parametrize('connected', [True, False], ids=['connected', 'new connection'])
@pytest.mark.parametrize('command', [HOLD, GRID, FULL, None], ids=['block', 'charge', 'full power', 'release'])
@pytest.mark.parametrize('word', [0, ONES], ids=['zeros', 'ones'])
@pytest.mark.parametrize('address', BLOCKS)
def test_an_answer_without_content_never_switches_the_control_off(address, word, command, connected):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        if not connected:
            driver = restarted(driver, remote_control=True, grid_charge_supported=True)
        server.words.update(dict.fromkeys(range(address, address + 100), word))
        for _ in range(3):
            with suppress(OSError):
                driver.read({}, NOW)
            try:
                driver.apply(command, {}) if command else driver.release({})
            except GridChargeUnavailable:
                pass  # Control holds the charge instead.
            except OSError as error:
                assert isinstance(error, DeviceReadError) and error.reason == 'invalid_response', repr(error)
            server.tick(5)
        driver.close()


def test_after_another_control_has_taken_over_a_charge_starts_anew():
    with clocked(solar=0) as (driver, server, advance):
        server.forced = 0
        run(server, driver, advance, GRID, 100)
        server.command_of_another(CHARGE, 9000)
        driver.release({})
        assert driver.limits_held is False
        server.command_of_another(AUTO)
        advance(5)
        # The time without effect counts from the new start.
        run(server, driver, advance, GRID, 100)


def test_a_battery_that_stood_after_a_charge_without_effect_may_deviate_for_a_moment_again():
    with clocked(solar=0) as (driver, server, advance):
        server.forced = 0
        run(server, driver, advance, GRID, 185)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(GRID, {})
        run(server, driver, advance, HOLD, 60)
        server.forced = -2000
        driver.apply(HOLD, {})


def test_a_charge_that_starts_again_after_a_pause_without_commands_gets_its_full_time():
    with clocked(solar=0) as (driver, server, advance):
        server.forced = 0
        run(server, driver, advance, GRID, 150)
        server.refused[MODE] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(GRID, {})
        server.refused.clear()
        advance(60)
        driver.apply(GRID, {})
        assert server.mode == CHARGE


def test_a_new_inverter_in_place_of_one_that_was_kept_running_is_controlled():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.fallback = 2
        driver.release({})
        replace_device(driver, server, OTHER)
        server.fallback = 3
        server.commands.clear()
        advance(30)
        assert 'device_identity' in notices(driver)
        advance(60)
        assert not server.commands and not notices(driver)
        driver.apply(HOLD, {})
        assert server.mode == REST


def test_rest_does_not_count_while_the_battery_still_charges_the_surplus_of_before():
    with clocked(solar=3000) as (driver, server, advance):
        server.lag, server.forced = 60, 2000
        assert refused(driver, BatteryCommand('limits', 0, 0)) == 'readback_mismatch'


def test_after_a_release_the_display_counts_again_although_a_charge_had_no_effect():
    with clocked(solar=0) as (driver, server, advance):
        server.forced = 0
        run(server, driver, advance, GRID, 185)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(GRID, {})
        driver.release({})
        advance(720)
        assert driver.limits_held is False
        server.forced = -2000
        driver.apply(HOLD, {})
