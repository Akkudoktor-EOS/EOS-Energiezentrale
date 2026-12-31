"""KACO blueplanet hybrid NH3: measurements, limits of the state of charge and their return over a local emulator."""
from contextlib import contextmanager
import logging
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins import kaco_modbus as plugin
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.common import NOW
from helpers.kaco_modbus import CONTROL, GRID, LOWER, MODE, NAME, SECOND, STATE, UPPER, driver_for, kaco

FREE, HOLD = BatteryCommand('limits', 9000, 9000), BatteryCommand('block_discharge', 9000, 9000)
KEEP, REST = BatteryCommand('limits', 0, 9000), BatteryCommand('limits')
OWN = {'lower_soc_limit': 1000, 'upper_soc_limit': 10000}


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(holdings=None, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            kaco(holdings, **{**CONTROL, **options}) as (driver, server):
        def advance(seconds, command=None, driver=driver, step=5):
            """Control cycles: read, then the command."""
            for _ in range(0, seconds, step):
                now[0] += step
                server.tick(step)
                driver.read({}, NOW)
                if command is not None:
                    driver.apply(command, {})
        driver.read({}, NOW)
        yield driver, server, advance


def restarted(driver, server):
    """The driver after a restart of Home Assistant, with the mark control has kept."""
    other = driver_for(server, **CONTROL)
    other.limits_held, other.held_settings = driver.limits_held, driver.held_settings
    other.read({}, NOW)
    return other


def reason(call, *args):
    with pytest.raises(OSError) as caught:
        call(*args)
    return caught.value.reason


# Reading

@pytest.mark.parametrize('soc, solar, house, battery, grid', [
    (50, 3000, 1000, 2000, 0), (50, 0, 700, -700, 0), (100, 3000, 1000, 0, -2000), (50, 0, 12000, -9000, 3000)])
def test_measurements(soc, solar, house, battery, grid):
    with kaco(soc=soc, solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (soc, max(0, battery), max(0, -battery))
        assert watts(value) == {'solar': solar, 'inverter_ac': solar-battery, 'grid': grid, 'house_total': house}
        assert not server.writes and driver.device_key == f'modbus:127.0.0.1:{server.server_address[1]}:3'


def test_without_the_grid_meter_grid_and_house_are_left_to_others():
    with kaco(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not [request for request in server.requests if request[1] == GRID]


@pytest.mark.parametrize('fixed, missing', [
    ({1621: 0xFFFF}, ('battery_soc', 'battery_charge', 'battery_discharge')),
    ({1616: 0}, ('battery_soc', 'battery_charge', 'battery_discharge')),
    ({1618: 0x8000, 1619: 0}, ('battery_charge', 'battery_discharge')),
    ({1600: 0xFFFF, 1601: 0xFFFF}, ('solar',)),
    ({1370: 0x8000, 1371: 0}, ('inverter_ac', 'house_total')),
    ({GRID: 0x8000, GRID+1: 0}, ('grid', 'house_total')),
])
def test_values_marked_as_not_available_are_reported_as_missing(fixed, missing):
    with kaco() as (driver, server):
        server.fixed = fixed
        value = driver.read({}, NOW)
        values = {'battery_soc': value.soc, 'battery_charge': value.charge, 'battery_discharge': value.discharge,
                  **watts(value)}
        assert {key for key, number in values.items() if number is None} == set(missing)
        assert set(driver.connection.problems) == set(missing)


def test_an_old_firmware_without_the_grid_register_is_asked_once():
    with kaco() as (driver, server):
        server.errors[GRID] = 2
        for _ in range(3):
            assert watts(driver.read({}, NOW))['grid'] is None
        assert server.requests.count((3, GRID, 2)) == 1
        assert driver.connection.problems['grid']['reason'] == 'not_reported'


@pytest.mark.parametrize('register', [50000, 1616, UPPER, MODE])
def test_an_answer_of_only_zeros_is_a_brief_failure_and_not_kept(register):
    with controlled() as (driver, server, advance):
        driver = restarted(driver, server) if register != 50000 else driver_for(server, **CONTROL)
        driver.connection.look = None
        server.errors[register] = 'zeros'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not server.writes
        server.errors.clear()
        driver.apply(HOLD, {})
        assert server.writes == [(LOWER, 5000)]


@pytest.mark.parametrize('name', [('KACO new energy', 'blueplanet 10.0 NX3 M2'), ('made-up', '10.0 NH3')])
def test_other_devices_are_not_taken_for_an_nh3(name):
    with kaco(name=name) as (driver, _):
        assert reason(driver.read, {}, NOW) == 'device_identity'


def test_a_device_without_the_sunspec_marker_is_not_taken_for_an_nh3():
    with kaco() as (driver, server):
        server.fixed = {50000: 1}
        assert reason(driver.read, {}, NOW) == 'device_identity'


def test_two_batteries_are_read_together_but_not_controlled():
    with controlled(solar=3000) as (driver, server, _):
        server.second = 70
        value = driver.read({}, NOW)
        assert (value.soc, value.charge) == (60, 2000)
        assert reason(driver.apply, HOLD, {}) == 'two_batteries' and not server.writes
        # Its voltage is missing for a moment: the first one alone would be a jump.
        server.fixed = {SECOND: 0}
        assert driver.read({}, NOW).soc is None
        driver.connection.identified = None
        assert driver.read({}, NOW).soc is None and reason(driver.apply, HOLD, {}) == 'two_batteries'


# Control

@pytest.mark.parametrize('missing', ['battery_charge_power', 'battery_discharge_power'])
def test_control_needs_the_highest_powers(missing):
    with pytest.raises(PluginParameterError) as failure:
        plugin.KacoModbus(None, {'host': '192.0.2.4', **CONTROL, missing: None})
    assert failure.value.parameter == missing


def test_read_only_by_default_and_the_highest_powers_are_those_of_the_user():
    driver = plugin.KacoModbus(None, {'host': '192.0.2.4'})
    assert not driver.features.charge_limit and not driver.features.discharge_limit
    assert driver.power_limits({}) is None
    powers = {'battery_charge_power': 5000, 'battery_discharge_power': 8000}
    assert plugin.KacoModbus(None, {'host': '192.0.2.4', **CONTROL, **powers}).power_limits({}) == (5000, 8000)


@pytest.mark.parametrize('command, writes', [
    (FREE, []), (HOLD, [(LOWER, 5000)]), (KEEP, [(UPPER, 5000)]), (REST, [(UPPER, 5000), (LOWER, 5000)])])
def test_a_direction_is_blocked_at_the_present_state_of_charge_and_given_back(command, writes):
    with controlled() as (driver, server, advance):
        assert driver.power_limits({}) == (9000, 9000)
        advance(20, command)
        assert server.writes == writes
        assert (driver.limits_held, dict(driver.held_settings)) == (bool(writes), OWN if writes else {})
        driver.release({})
        advance(plugin.SETTLE_S+60)
        assert (server.holdings[LOWER], server.holdings[UPPER]) == (1000, 10000)
        assert server.battery == -1000 and driver.limits_held is False and len(server.writes) == 2*len(writes)


def test_the_block_holds_the_charge_while_pv_may_still_charge():
    with controlled() as (driver, server, advance):
        advance(60, HOLD)
        assert server.battery == 0
        server.solar = 4000
        advance(60, HOLD)
        assert server.battery == 3000


@pytest.mark.parametrize('command, solar, house', [(HOLD, 6000, 1000), (KEEP, 0, 5000)])
def test_a_limit_follows_the_state_of_charge_only_when_the_battery_turns_round(command, solar, house):
    with controlled(solar=solar, house=house) as (driver, server, advance):
        advance(3600, command)
        assert len(server.writes) == 1
        server.solar, server.house = house, solar
        soc = server.soc
        advance(3600, command)
        assert len(server.writes) == 2 and abs(server.soc-soc) < 1 and server.battery == 0


@pytest.mark.parametrize('holdings, soc, command, writes', [
    ({LOWER: 6000}, 50, HOLD, []), ({UPPER: 8000}, 90, KEEP, []), ({LOWER: 2000}, 5, KEEP, [(UPPER, 2000)]),
    ({}, 100, HOLD, [(LOWER, 10000)])])
def test_a_limit_never_leaves_the_users_own_range(holdings, soc, command, writes):
    with controlled(holdings, soc=soc) as (driver, server, advance):
        advance(20, command)
        assert server.writes == writes


@pytest.mark.parametrize('command, solar, house', [
    (BatteryCommand('limits', 9000, 2000), 0, 5000), (BatteryCommand('limits', 2000, 9000), 5000, 0)])
def test_a_direction_rests_for_a_while_when_the_battery_exceeds_a_power_limit(command, solar, house, caplog):
    with controlled(solar=solar/5, house=house/5) as (driver, server, advance):
        advance(60, command)
        server.solar, server.house = solar*.44, house*.44
        advance(60, command)
        assert abs(server.battery) == 2200 and not server.writes
        server.solar, server.house = solar, house
        advance(plugin.PARTIAL_S, command)
        assert len(server.writes) == 1 and server.battery == 0
        server.solar, server.house = solar/5, house/5
        advance(60, command)
        assert len(server.writes) == 2 and abs(server.battery) == 1000
        server.solar, server.house = solar, house
        advance(60, command)
        # Without the limit the direction is free at once.
        advance(5, FREE)
        assert abs(server.battery) == 5000 and server.writes[-1] in ((LOWER, 1000), (UPPER, 10000))
        server.solar, server.house = solar/5, house/5
        advance(60, command)
        assert abs(server.battery) == 1000
        notes = [record for record in caplog.records if 'blocks_above_limit' in record.message]
        assert [note.levelno for note in notes] == [logging.WARNING]


@pytest.mark.parametrize('mode, cause', [(4, 'forcible_foreign'), (3, 'storage_mode'), (1, 'storage_mode')])
def test_nothing_is_written_in_another_operating_mode(mode, cause):
    with controlled({MODE: mode}) as (driver, server, _):
        assert reason(driver.apply, HOLD, {}) == cause and not server.writes


def test_a_changed_operating_mode_is_noticed_and_the_limits_are_still_given_back():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.holdings[MODE] = 4
        with pytest.raises(OSError):
            advance(plugin.SETTINGS_MAX_AGE_S, HOLD)
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_a_takeover_asks_for_the_mode_and_the_limits_anew():
    with controlled() as (driver, server, advance):
        advance(120, FREE)
        assert server.requests.count((3, UPPER, 2)) <= 3
        server.holdings[MODE] = 4
        advance(plugin.SAMPLE_MAX_AGE_S)
        assert reason(driver.apply, HOLD, {}) == 'forcible_foreign' and not server.writes
        server.holdings[MODE] = 2
        # Set by the user a moment ago.
        server.fixed = {LOWER: 2000}
        driver.apply(HOLD, {})
        assert driver.held_settings['lower_soc_limit'] == 2000


@pytest.mark.parametrize('restart, limit, word', [
    (False, LOWER, 3000), (False, UPPER, 9000), (True, LOWER, 500), (True, UPPER, 10000)])
@pytest.mark.parametrize('command', [None, FREE, REST])
def test_a_limit_somebody_else_has_set_is_not_written_over(restart, limit, word, command):
    own = {LOWER: 1000, UPPER: 9500}
    with controlled(own) as (driver, server, advance):
        advance(20, REST)
        server.writes.clear()
        server.fixed = {limit: word}
        # Without anything to write the limits are read less often.
        advance(plugin.SETTINGS_MAX_AGE_S if command == REST else plugin.SAMPLE_MAX_AGE_S)
        driver = restarted(driver, server) if restart else driver
        if command is None or restart:
            driver.release({})
        else:
            assert reason(driver.apply, command, {}) == 'forcible_foreign'
            driver.release({})
        other = LOWER+UPPER-limit
        assert server.writes == [(other, own[other])]
        advance(plugin.SETTLE_S+60, driver=driver)
        assert driver.limits_held is False and len(server.writes) == 1


def test_after_a_restart_two_limits_of_somebody_else_end_the_mark_without_a_write():
    with controlled({LOWER: 1000, UPPER: 9500}) as (driver, server, advance):
        advance(20, HOLD)
        server.writes.clear()
        server.fixed = {LOWER: 500, UPPER: 10000}
        driver = restarted(driver, server)
        driver.release({})
        advance(plugin.SETTLE_S+60, driver=driver)
        assert driver.limits_held is False and not server.writes


def test_a_block_above_the_users_upper_limit_is_known_after_a_restart():
    with controlled({UPPER: 8000}, soc=95) as (driver, server, advance):
        advance(20, HOLD)
        assert server.writes == [(LOWER, 9500)]
        driver = restarted(driver, server)
        driver.release({})
        assert server.writes[1:] == [(LOWER, 1000), (UPPER, 8000)]


@pytest.mark.parametrize('shown', [{UPPER: 0}, {LOWER: 0xFFFF}])
def test_impossible_limits_are_nobodys(shown):
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.fixed = shown
        advance(plugin.SAMPLE_MAX_AGE_S)
        assert reason(driver.apply, FREE, {}) == 'invalid_response' and dict(driver.held_settings) == OWN


def test_a_block_whose_answer_was_lost_stays_known_when_its_repetition_is_refused():
    with controlled() as (driver, server, advance):
        server.refused[LOWER] = 'lost'
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        server.refused[LOWER] = 4
        assert reason(driver.apply, HOLD, {}) == 'rejected'
        server.refused.clear()
        advance(plugin.SAMPLE_MAX_AGE_S)
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_the_limits_are_given_back_although_a_second_battery_has_appeared():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.second = 50
        advance(5)
        assert reason(driver.apply, HOLD, {}) == 'two_batteries'
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_an_own_limit_the_user_changes_beside_a_block_is_given_back_as_changed():
    with controlled() as (driver, server, advance):
        advance(20, KEEP)
        server.holdings[LOWER] = 2000
        server.history[LOWER].append((server.now, 2000))
        advance(plugin.SETTINGS_MAX_AGE_S+5, REST)
        assert dict(driver.held_settings) == {**OWN, 'lower_soc_limit': 2000}
        driver.release({})
        assert server.holdings[LOWER] == 2000


def test_a_refused_value_does_not_count_as_one_of_this_plugin():
    with controlled(house=0) as (driver, server, advance):
        advance(20, KEEP)
        server.refused[LOWER] = 3
        assert reason(driver.apply, REST, {}) == 'rejected'
        server.fixed = {LOWER: 5000}
        advance(plugin.SAMPLE_MAX_AGE_S)
        driver.release({})
        assert driver.held_settings['lower_soc_limit'] == 5000


@pytest.mark.parametrize('silent', ['zeros', 2, 3])
def test_an_inverter_with_a_fault_gets_no_new_command_but_its_limits_back(silent):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.fixed = {STATE: plugin.FAULT}
        with pytest.raises(OSError) as failure:
            advance(5, HOLD)
        assert failure.value.reason == 'storage_fault' and pauses_control(failure.value)
        server.errors[STATE] = silent
        assert reason(driver.apply, KEEP, {}) == 'storage_fault'
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_a_stick_that_does_not_tell_the_state_is_asked_once():
    with controlled() as (driver, server, advance):
        server.errors[STATE] = 3
        advance(60, HOLD)
        assert server.writes and server.requests.count((4, STATE, 1)) == 1
        assert driver.read_diagnostics['failure'] is None
        server.errors[STATE] = 6
        driver.connection.absent.clear()
        assert reason(driver.apply, HOLD, {}) == 'rejected'


@pytest.mark.parametrize('told, code', [(False, 4), (True, 2), (True, 3), (True, 4)])
def test_an_inverter_that_may_tell_its_state_is_asked_again(told, code):
    with controlled() as (driver, server, advance):
        if told:
            advance(5, HOLD)
        server.errors[STATE] = code
        advance(5, HOLD)
        server.errors.clear()
        server.fixed = {STATE: plugin.FAULT}
        with pytest.raises(OSError):
            advance(5, HOLD)


def test_a_planned_grid_charge_is_refused_so_that_control_can_hold_the_charge():
    with controlled() as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert not server.writes


@pytest.mark.parametrize('fixed, cause', [
    ({1621: 0xFFFF}, 'telemetry_missing'), ({1618: 0x8000, 1619: 0}, 'telemetry_missing'),
    ({UPPER: 1000}, 'soc_limits_invalid')])
def test_without_a_usable_state_nothing_is_written(fixed, cause):
    with controlled() as (driver, server, _):
        server.fixed = fixed
        driver = restarted(driver, server)
        assert reason(driver.apply, HOLD, {}) == cause and not server.writes


def test_a_command_reads_old_measurements_again():
    with controlled() as (driver, server, advance):
        server.soc = 80
        with patch.object(plugin, 'SAMPLE_MAX_AGE_S', 0):
            driver.apply(HOLD, {})
        assert server.writes == [(LOWER, 8000)]


# Return

def test_after_a_restart_the_remembered_limits_are_given_back():
    with controlled() as (driver, server, advance):
        advance(10, REST)
        other = restarted(driver, server)
        advance(20, HOLD, other)
        assert dict(other.held_settings) == OWN and server.holdings[UPPER] == 10000
        other = restarted(other, server)
        other.release({})
        advance(plugin.SETTLE_S+60, driver=other)
        assert (server.holdings[LOWER], server.holdings[UPPER], other.limits_held) == (1000, 10000, False)


def test_after_a_restart_an_inverter_with_two_batteries_keeps_its_limits_and_the_mark():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.second = 70
        other = restarted(driver, server)
        assert reason(other.release, {}) == 'two_batteries'
        assert len(server.writes) == 1 and other.limits_held is True
        # Known to be this one: the block does not stay because a battery was added.
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_a_block_from_before_a_restart_that_is_shown_late_is_still_known():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored, server.fixed = {(LOWER, 1000)}, {LOWER: 4800}
        other = restarted(driver, server)
        other.release({})
        server.fixed = {}
        advance(plugin.SETTLE_S, driver=other)
        server.ignored = set()
        advance(3*plugin.SETTLE_S, driver=other)
        assert server.holdings[LOWER] == 1000 and other.limits_held is False


@pytest.mark.parametrize('held', [
    None, {**OWN, 'upper_soc_limit': 0}, {**OWN, 'upper_soc_limit': 0xFFFF}, {**OWN, 'lower_soc_limit': 0xFFFF}])
def test_a_mark_without_two_usable_limits_makes_no_limit_the_users_own(held):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.limits_held, driver.held_settings = held and True, held or {}
        other = restarted(driver, server)
        for call in (lambda: other.apply(FREE, {}), lambda: other.release({})):
            assert reason(call) == 'soc_limits_invalid'
        assert len(server.writes) == 1 and other.limits_held is driver.limits_held


def test_a_release_without_a_command_or_a_second_one_needs_no_device():
    with controlled() as (driver, server, advance):
        requests = len(server.requests)
        driver.release({})
        assert len(server.requests) == requests
        advance(10, HOLD)
        driver.release({})
        driver.connection.identified = None
        requests = len(server.requests)
        driver.release({})
        assert len(server.requests) == requests


def test_the_mark_stays_until_the_device_shows_the_own_limits_again():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.release({})
        # Such a limit must not be taken for the user's.
        server.fixed = {LOWER: 5000}
        advance(plugin.SETTLE_S+60)
        assert dict(driver.held_settings) == OWN and driver.limits_held
        # Nor is a limit that cannot be true a confirmation.
        for limit, word in (UPPER, 0), (UPPER, 0xFFFF), (LOWER, 0xFFFF):
            server.fixed = {limit: word}
            advance(plugin.SETTLE_S+60)
            assert driver.limits_held
        server.fixed = {}
        advance(plugin.SETTLE_S+60)
        assert driver.limits_held is False and set(server.writes[1:]) == {(LOWER, 1000)}


@pytest.mark.parametrize('lag', [8, 60, 290])
def test_a_limit_shown_late_is_never_taken_for_the_users(lag):
    with controlled() as (driver, server, advance):
        server.lag = lag
        advance(10, HOLD)
        driver.release({})
        for _ in range(0, 700, 5):
            advance(5)
            assert driver.limits_held or server.holding(LOWER) == 1000
        assert driver.limits_held is False and len(server.writes) == 2


def test_limits_the_user_changes_while_none_is_blocked_are_the_new_own_ones():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        advance(plugin.SETTLE_S+60, FREE)
        assert driver.limits_held is False
        server.fixed = {LOWER: 3000}
        advance(plugin.SETTINGS_MAX_AGE_S, FREE)
        advance(10, HOLD)
        assert driver.held_settings['lower_soc_limit'] == 3000


def noted(driver):
    return [notice['details']['reason'] for notice in driver.telemetry_status]


def test_a_return_without_effect_is_repeated_and_then_reported():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = {(LOWER, 1000)}
        driver.release({})
        advance(plugin.REPEATS*plugin.SETTLE_S)
        assert noted(driver) == []
        advance(plugin.LATE_S+3600, step=60)
        # The user may have set the value that is shown: it is not written over again and again.
        assert server.writes.count((LOWER, 1000)) == 1+plugin.REPEATS and driver.limits_held
        assert noted(driver) == ['settings_unconfirmed']
        # Set by the user meanwhile.
        server.fixed = {LOWER: 1500}
        advance(plugin.SETTLE_S+60)
        assert noted(driver) == [] and driver.limits_held is False


def test_limits_that_cannot_be_read_after_the_return_are_reported_after_half_an_hour():
    with controlled() as (driver, server, advance):
        advance(3600, HOLD)
        server.errors[UPPER] = 4
        advance(120)
        # A short failure during a long block is none of it.
        assert noted(driver) == []
        server.errors.clear()
        driver.release({})
        server.errors[UPPER] = 4
        advance(1700)
        assert noted(driver) == [] and driver.read_diagnostics['failure'] is None
        advance(200)
        assert noted(driver) == ['settings_unconfirmed'] and driver.limits_held
        # Read again, but still the former value: that confirms nothing.
        server.errors.clear()
        server.fixed = {LOWER: 5000}
        advance(120)
        assert noted(driver) == ['settings_unconfirmed']
        server.fixed = {}
        advance(2*plugin.SETTLE_S)
        assert noted(driver) == [] and driver.limits_held is False


@pytest.mark.parametrize('restart', [False, True])
def test_after_a_confirmed_return_a_limit_used_before_may_be_the_users(restart):
    with controlled(house=0) as (driver, server, advance):
        advance(10, HOLD)
        if restart:
            driver = restarted(driver, server)
        driver.release({})
        advance(plugin.SETTLE_S+60, driver=driver)
        server.soc = 60
        advance(10, HOLD, driver)
        server.fixed = {LOWER: 5000}
        with pytest.raises(OSError) as failure:
            advance(2*plugin.SETTLE_S, HOLD, driver)
        assert failure.value.reason == 'forcible_foreign' and driver.held_settings['lower_soc_limit'] == 5000
        assert [value for register, value in server.writes if register == LOWER] == [5000, 1000, 6000]


def test_a_new_return_is_repeated_although_the_former_one_was_given_up():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = {(LOWER, 1000)}
        advance((plugin.REPEATS+2)*plugin.SETTLE_S, FREE)
        advance(100, HOLD)
        driver.release({})
        server.ignored = set()
        advance(2*plugin.SETTLE_S+60)
        assert server.holdings[LOWER] == 1000 and driver.limits_held is False


def test_a_new_block_is_repeated_although_the_return_before_it_was_given_up():
    with controlled(house=0) as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = {(LOWER, 1000), (LOWER, 6000)}
        advance((plugin.REPEATS+2)*plugin.SETTLE_S, FREE)
        server.soc = 60
        advance(10, HOLD)
        server.ignored = set()
        advance(2*plugin.SETTLE_S+60, HOLD)
        assert server.holdings[LOWER] == 6000


def test_a_return_is_repeated_although_the_block_before_it_was_given_up():
    with controlled(house=0) as (driver, server, advance):
        server.ignored = {(LOWER, 5000)}
        advance((plugin.REPEATS+2)*plugin.SETTLE_S, HOLD)
        driver.release({})
        server.fixed = {LOWER: 5000}
        advance(plugin.SETTLE_S+60)
        assert server.writes.count((LOWER, 1000)) == 2


def test_a_block_that_is_not_carried_out_is_repeated_a_few_times_and_then_rarely():
    with controlled(house=0) as (driver, server, advance):
        server.ignored = {(LOWER, 5000)}
        advance(3600, HOLD)
        assert len(server.writes) == 1+plugin.REPEATS
        advance(plugin.LATE_S, HOLD, step=60)
        assert len(server.writes) == 2+plugin.REPEATS


def test_a_repetition_that_gets_no_answer_is_made_up_for():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = {(LOWER, 1000)}
        driver.release({})
        advance(plugin.SETTLE_S-5)
        server.errors[LOWER] = 6
        advance(60)
        server.errors.clear()
        server.ignored = set()
        advance(2*plugin.SETTLE_S+60)
        assert server.holdings[LOWER] == 1000 and driver.limits_held is False


@pytest.mark.parametrize('waited', [0, plugin.SETTLE_S+60])
def test_a_command_whose_answer_gets_lost_counts_as_sent(waited):
    with controlled() as (driver, server, advance):
        server.refused[LOWER] = 'lost'
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        server.refused.clear()
        advance(waited)
        assert server.holdings[LOWER] == 5000 and driver.limits_held
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_a_refused_block_leaves_nothing_to_give_back():
    with controlled() as (driver, server, advance):
        server.refused[LOWER] = 3
        assert reason(driver.apply, HOLD, {}) == 'rejected'
        driver.release({})
        advance(plugin.SETTLE_S+60)
        assert not server.writes and driver.limits_held is False


def test_a_refused_limit_fails_and_leaves_the_other_one_to_be_given_back():
    with controlled() as (driver, server, advance):
        advance(10, REST)
        server.refused[LOWER] = 3
        assert reason(driver.release, {}) == 'rejected'
        assert server.holdings[UPPER] == 10000 and driver.limits_held
        server.refused.clear()
        driver.release({})
        assert server.holdings[LOWER] == 1000


@pytest.mark.parametrize('house, delay, follows', [(200, 0, False), (4000, 85, True)])
def test_a_little_power_or_a_limit_that_works_late_is_no_failure(house, delay, follows):
    with controlled(house=house) as (driver, server, advance):
        server.follows, server.delay = follows, delay
        advance(3600, HOLD)
        assert len(server.writes) == 1


@pytest.mark.parametrize('command, house, solar', [(HOLD, 4000, 0), (KEEP, 0, 4000)])
def test_a_battery_that_passes_the_limit_gets_it_once_more_and_then_a_failure(command, house, solar):
    with controlled(house=house, solar=solar) as (driver, server, advance):
        server.follows = False
        with pytest.raises(OSError) as failure:
            advance(3600, command)
        assert failure.value.reason == 'readback_mismatch' and brief_device_failure(failure.value)
        assert len(server.writes) == 2 and server.writes[0] == server.writes[1]


def test_a_moment_without_a_battery_power_does_not_start_the_wait_for_an_effect_again():
    with controlled(house=4000) as (driver, server, advance):
        server.follows = False
        with pytest.raises(OSError) as failure:
            for moment in range(200):
                server.fixed = {} if moment % 4 else {1618: 0x8000, 1619: 0}
                advance(5)
                if moment % 4:
                    driver.apply(HOLD, {})
        assert failure.value.reason == 'readback_mismatch'
