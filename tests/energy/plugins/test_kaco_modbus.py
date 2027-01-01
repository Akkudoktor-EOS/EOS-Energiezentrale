"""KACO blueplanet hybrid NH3: measurements, limits of the state of charge and their return over a local emulator."""
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
import logging
from unittest.mock import patch
from zlib import crc32

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.plugin_registry import describe
from custom_components.eos_energiezentrale.energy.plugins import kaco_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, BatteryNameplate
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.common import NOW
from helpers.kaco_modbus import CONTROL, GRID, LOWER, MODE, NAME, SECOND, STATE, UPPER, driver_for, kaco, text

FREE, HOLD = BatteryCommand('limits', 9000, 9000), BatteryCommand('block_discharge', 9000, 9000)
KEEP, REST = BatteryCommand('limits', 0, 9000), BatteryCommand('limits')
OWN = {'lower_soc_limit': 1000, 'upper_soc_limit': 10000}
# What control remembers: also which inverter these limits belong to.
KEPT = {**OWN, 'device': crc32(b'10.0NH300000001')}
MAX_AGE_S, SETTLE_S = plugin.SocLimits.MAX_AGE_S, plugin.SocLimits.SETTLE_S


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(holdings=None, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]), \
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
        server.clock = now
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


@pytest.mark.parametrize('shown', [{1: 50}, {3: 500}, {5: 70}])
def test_a_second_battery_without_a_voltage_is_no_proof_of_a_single_one(shown):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.fixed = {SECOND+register: shown.get(register, 0) for register in range(6)}
        other = restarted(driver, server)
        assert other.read({}, NOW).soc is None
        assert reason(other.apply, HOLD, {}) == 'invalid_response' and len(server.writes) == 1
        assert other.connection.diagnostics['failure']['stage'] == 'second_battery'
        # Without a second battery its registers may as well say that they are not available.
        server.second = None
        server.fixed = {SECOND: 0xFFFF, SECOND+1: 0x8000, SECOND+2: 0x8000, SECOND+4: 0xFC18, SECOND+5: 0xFFFF}
        assert other.read({}, NOW).soc == 50
        other.release({})
        assert server.holdings[LOWER] == 1000


def test_a_rejected_register_is_no_proof_of_a_single_battery_once_there_was_a_sign_of_another():
    with controlled() as (driver, server, advance):
        server.fixed = {SECOND: 0, SECOND+5: 70}
        assert driver.read({}, NOW).soc is None
        server.errors[SECOND] = 2
        for _ in range(3):
            assert driver.read({}, NOW).soc is None and reason(driver.apply, HOLD, {}) == 'invalid_response'
        server.fixed, server.second = {}, 70
        server.errors.clear()
        assert driver.read({}, NOW).soc == 60 and reason(driver.apply, HOLD, {}) == 'two_batteries'
        assert not server.writes


@pytest.mark.parametrize('house, options, measures', [
    (12000, {}, True), (12000, {'grid_meter_enabled': False}, None), (1000, {}, None)])
def test_the_setup_learns_whether_the_inverter_measures_the_grid(house, options, measures):
    with kaco(house=house, **options) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(hybrid=True, grid_meter=measures)
        assert not driver.client.connected and not server.writes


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
        assert (driver.limits_held, dict(driver.held_settings)) == (bool(writes), KEPT if writes else {})
        driver.release({})
        advance(SETTLE_S+60)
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


def test_an_empty_battery_is_not_blocked_by_a_limit_that_could_not_be_read_back():
    with controlled({LOWER: 0}, soc=0) as (driver, server, advance):
        with pytest.raises(OSError) as failure:
            driver.apply(KEEP, {})
        assert failure.value.reason == 'limit_not_returnable' and pauses_control(failure.value)
        assert not server.writes and driver.limits_held is False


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


def test_a_vehicle_gets_the_support_while_a_power_limit_blocks_the_battery():
    limited = BatteryCommand('limits', 9000, 2000)
    with controlled(house=5000) as (driver, server, advance):
        advance(60, limited)
        server.solar, server.house = 1100, 300
        advance(60, limited)
        assert server.writes == [(LOWER, 5000)]
        support = BatteryCommand('limits', 0, 2000)
        advance(5, support)
        server.house = 1680
        advance(5, support)
        assert server.battery == -580
        # Too much meanwhile: it rests again, and the same command does not end that.
        server.house = 5000
        advance(60, support)
        server.house = 1680
        advance(60, support)
        assert server.battery == 0 and len(server.writes) == 4


# In a group of storages

@contextmanager
def group(house, solar=0, socs=(60, 45)):
    """Two inverters at one grid connection, as control commands them; for each the power of the other is a load."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]), \
            kaco(soc=socs[0], **CONTROL) as (one, first), kaco(soc=socs[1], **CONTROL) as (other, second):
        second.serial = '10.0NH300000002'
        servers = first, second
        site = DeviceSite(None, [
            {'id': name, 'name': name, 'kind': 'battery', 'plugin': 'kaco_modbus', 'grid_source': name == 'a',
             'capacity_wh': 10000, 'charge_w': 9000, 'discharge_w': 9000,
             'parameters': {'host': f'192.0.2.{number}', **CONTROL}} for number, name in enumerate('ab')])
        for devices in site.devices, site.batteries, site.grid_sources:
            devices[:] = [(row, driver) for (row, _), driver in zip(devices, (one, other))]
        power = {'house': house, 'solar': solar}

        def grid():
            return power['house']-power['solar']+sum(server.battery for server in servers)

        def advance(seconds, plan=None, meter=True):
            for _ in range(0, seconds, 5):
                now[0] += 5
                loads = [0, 0]
                for _ in range(20):
                    loads = [round((load+server.battery)/2) for load, server in zip(loads, servers)]
                    first.solar, first.house = power['solar'], power['house']+loads[1]
                    second.house = power['house']-power['solar']+loads[0]
                for (_, driver), server in zip(site.batteries, servers):
                    server.tick(5)
                    driver.read({}, NOW)
                if plan is not None:
                    demand = power['house']-power['solar'] if meter else None
                    site.apply(replace(plan, min_soc=5, max_soc=100, net_demand_w=demand), {})
        yield site, servers, power, advance, grid


BOTH = BatteryCommand('limits', 18000, 18000)


def written(servers):
    return [word for server in servers for word in server.writes]


@pytest.mark.parametrize('house, solar', [
    (60, 0), (250, 0), (2000, 0), (5000, 0), (9000, 0), (16000, 0), (500, 1500), (500, 6000), (500, 500),
    (500, 560)])
def test_a_group_covers_the_house_as_without_control(house, solar):
    with group(house, solar) as (_, servers, _, advance, grid):
        advance(30)
        alone = grid()
        advance(300, BOTH)
        assert grid() == pytest.approx(alone, abs=30) and not written(servers)


def test_a_group_writes_no_limit_when_the_sun_comes_and_goes():
    with group(800) as (_, servers, power, advance, grid):
        for moment in range(20):
            power['solar'] = moment % 2*3000
            advance(20, BOTH)
            assert abs(grid()) < 30
        assert not written(servers)


@pytest.mark.parametrize('plan, limit, dark, sunny', [
    (BatteryCommand('block_discharge', 18000), LOWER, 800, 0), (BatteryCommand('limits', 18000), LOWER, 800, 0),
    (BatteryCommand('limits', 0, 18000), UPPER, 0, -2200)])
def test_a_blocked_direction_of_a_group_stays_blocked_while_the_other_one_is_used(plan, limit, dark, sunny):
    with group(800) as (site, servers, power, advance, grid):
        for solar, expected in 2*((0, dark), (3000, sunny)):
            power['solar'] = solar
            # Short in the free direction: what moves the battery less than 2 % from the limit may go back.
            advance(60 if expected else 10, plan)
            assert grid() == pytest.approx(expected, abs=30)
        assert [[register for register, _ in server.writes] for server in servers] == 2*[[limit]]
        site.release({})
        assert all((server.holdings[LOWER], server.holdings[UPPER]) == (1000, 10000) for server in servers)


@pytest.mark.parametrize('plan, solar', [
    (BatteryCommand('block_discharge', 18000), 0), (BatteryCommand('limits', 0, 18000), 3000)])
def test_a_group_uses_a_direction_as_soon_as_the_plan_allows_it_again(plan, solar):
    with group(800, solar) as (_, servers, _, advance, grid):
        advance(60, plan)
        assert grid() == 800-solar
        advance(15, BOTH)
        assert abs(grid()) < 30 and len(written(servers)) == 4


@pytest.mark.parametrize('solar', [0, 3000])
def test_an_idle_group_rests(solar):
    with group(800, solar) as (_, servers, _, advance, grid):
        advance(60, BatteryCommand('limits'))
        assert grid() == 800-solar and len(written(servers)) == 2


def test_a_limit_on_the_discharge_of_a_group_counts_for_the_share_of_each_storage():
    limited = BatteryCommand('limits', 18000, 3000)
    with group(2900) as (_, servers, power, advance, grid):
        advance(60, limited)
        assert abs(grid()) < 30 and not written(servers)
        power['house'] = 5000
        advance(60, limited)
        assert grid() == 5000 and [limit for limit, _ in written(servers)] == [LOWER, LOWER]


def test_a_limit_on_the_charge_of_a_group_is_no_reason_to_charge_less():
    with group(500, 5500) as (_, servers, _, advance, grid):
        advance(60, BatteryCommand('limits', 2000, 18000))
        assert abs(grid()) < 30 and not written(servers)


@pytest.mark.parametrize('plan, house, solar, expected', [
    (BatteryCommand('limits', 0, 18000), 800, 0, 0), (BatteryCommand('limits', 18000), 800, 0, 800),
    (BatteryCommand('limits', 18000), 800, 3000, 0), (BatteryCommand('limits', 0, 18000), 800, 3000, -2200)])
def test_without_a_grid_meter_a_group_follows_the_plan(plan, house, solar, expected):
    with group(house, solar) as (_, _, _, advance, grid):
        advance(60, plan, meter=False)
        assert grid() == pytest.approx(expected, abs=30)


def test_a_vehicle_gets_the_support_of_a_group():
    support = BatteryCommand('limits', 0, 18000, required_discharge_w=580)
    with group(300, 1100) as (_, _, power, advance, grid):
        for before in BatteryCommand('limits'), BOTH:
            advance(60, before)
            advance(5, support)
            power['house'] = 1680
            advance(5, support)
            assert abs(grid()) < 30
            power['house'] = 300


def test_a_vehicle_gets_the_support_while_a_power_limit_blocks_a_group():
    limited = BatteryCommand('limits', 18000, 3000)
    with group(5000) as (_, servers, power, advance, grid):
        advance(60, limited)
        assert grid() == 5000 and len(written(servers)) == 2
        power.update(solar=1100, house=300)
        advance(60, limited)
        support = BatteryCommand('limits', 0, 3000, required_discharge_w=580)
        advance(10, support)
        power['house'] = 1680
        advance(5, support)
        assert abs(grid()) < 30


# Another state of the device

@pytest.mark.parametrize('mode, cause', [(4, 'forcible_foreign'), (3, 'storage_mode'), (1, 'storage_mode')])
def test_nothing_is_written_in_another_operating_mode(mode, cause):
    with controlled({MODE: mode}) as (driver, server, _):
        assert reason(driver.apply, HOLD, {}) == cause and not server.writes


def test_a_changed_operating_mode_is_noticed_and_the_limits_are_still_given_back():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.holdings[MODE] = 4
        with pytest.raises(OSError):
            advance(MAX_AGE_S, HOLD)
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_a_takeover_asks_for_the_mode_and_the_limits_anew():
    with controlled() as (driver, server, advance):
        advance(120, FREE)
        assert max(server.requests.count(setting) for setting in (
            (3, UPPER, 2), (3, MODE, 1), (4, STATE, 1))) <= 3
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
        advance(MAX_AGE_S if command == REST else plugin.SAMPLE_MAX_AGE_S)
        driver = restarted(driver, server) if restart else driver
        if command is None or restart:
            driver.release({})
        else:
            assert reason(driver.apply, command, {}) == 'forcible_foreign'
            driver.release({})
        other = LOWER+UPPER-limit
        written = list(server.writes)
        assert set(written)-{(limit, word)} == {(other, own[other])}
        advance(SETTLE_S+60, driver=driver)
        assert driver.limits_held is False and server.writes == written


def test_after_a_restart_two_limits_of_somebody_else_stay_and_end_the_mark():
    with controlled({LOWER: 1000, UPPER: 9500}) as (driver, server, advance):
        advance(20, HOLD)
        server.writes.clear()
        server.fixed = {LOWER: 500, UPPER: 10000}
        driver = restarted(driver, server)
        driver.release({})
        advance(SETTLE_S+60, driver=driver)
        # They may be older than the block, which the device then still shows late: they are written again.
        assert driver.limits_held is False and server.writes == [(UPPER, 10000), (LOWER, 500)]


def test_a_block_above_the_users_upper_limit_is_known_after_a_restart():
    with controlled({UPPER: 8000}, soc=95) as (driver, server, advance):
        advance(20, HOLD)
        assert server.writes == [(LOWER, 9500)]
        driver = restarted(driver, server)
        driver.release({})
        assert server.writes[1:] == [(UPPER, 8000), (LOWER, 1000)]


@pytest.mark.parametrize('shown', [{UPPER: 0}, {LOWER: 0xFFFF}])
def test_impossible_limits_are_nobodys(shown):
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.fixed = shown
        advance(plugin.SAMPLE_MAX_AGE_S)
        assert reason(driver.apply, FREE, {}) == 'invalid_response' and dict(driver.held_settings) == KEPT
        # Asked again at once, not only when they are out of date.
        server.fixed = {}
        driver.apply(FREE, {})
        assert server.holdings[LOWER] == 1000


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
        advance(MAX_AGE_S+5, REST)
        assert dict(driver.held_settings) == {**KEPT, 'lower_soc_limit': 2000}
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
            advance(MAX_AGE_S+5, HOLD)
        assert failure.value.reason == 'storage_fault' and pauses_control(failure.value)
        server.errors[STATE] = silent
        advance(MAX_AGE_S)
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
        assert reason(driver.apply, HOLD, {}) == 'invalid_response'


@pytest.mark.parametrize('told, code', [(False, 4), (True, 2), (True, 3), (True, 4)])
def test_an_inverter_that_may_tell_its_state_is_asked_again(told, code):
    with controlled() as (driver, server, advance):
        if told:
            advance(5, HOLD)
        server.errors[STATE] = code
        advance(MAX_AGE_S+5, HOLD)
        server.errors.clear()
        server.fixed = {STATE: plugin.FAULT}
        with pytest.raises(OSError):
            advance(MAX_AGE_S+5, HOLD)


@pytest.mark.parametrize('silent', ['zeros', 2, 4])
def test_an_inverter_that_does_not_tell_its_state_any_more_gets_no_new_command_after_a_while(silent):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.errors[STATE] = silent
        advance(plugin.STATE_MAX_AGE_S-20, HOLD)
        driver.apply(REST, {})
        assert len(server.writes) == 2
        advance(30)
        assert reason(driver.apply, KEEP, {}) == 'invalid_response' and len(server.writes) == 2
        driver.release({})
        assert server.holdings[LOWER] == 1000
        server.errors.clear()
        driver.apply(HOLD, {})


def test_a_planned_grid_charge_is_refused_so_that_control_can_hold_the_charge():
    with controlled() as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        site = DeviceSite(None, [{
            'id': 'storage', 'name': 'Storage', 'kind': 'battery', 'plugin': 'kaco_modbus', 'capacity_wh': 10000,
            'charge_w': 9000, 'discharge_w': 9000, 'parameters': {'host': '192.0.2.4', **CONTROL}}])
        for shown in driver, site:
            assert describe(shown)['features'] == {
                **dict.fromkeys(describe(shown)['features'], False), 'charge_limit': True, 'discharge_limit': True}
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert not server.writes


@pytest.mark.parametrize('fixed, cause', [
    ({1621: 0xFFFF}, 'invalid_response'), ({1618: 0x8000, 1619: 0}, 'invalid_response'),
    ({1616: 0}, 'invalid_response'), ({MODE: 0xFFFF}, 'invalid_response'), ({UPPER: 1000}, 'soc_limits_invalid')])
def test_without_a_usable_state_nothing_is_written(fixed, cause):
    with controlled() as (driver, server, _):
        server.fixed = fixed
        driver = restarted(driver, server)
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == cause and not server.writes
        # What is missing may come again, limits the user has to change do not.
        assert pauses_control(failure.value) == (cause == 'invalid_response')


@pytest.mark.parametrize('register', [1616, SECOND, MODE, UPPER, 50052])
@pytest.mark.parametrize('code', [4, 6])
def test_a_refused_question_before_a_command_only_pauses_control(register, code):
    with controlled() as (driver, server, _):
        server.errors[register] = code
        with patch.object(plugin, 'SAMPLE_MAX_AGE_S', 0), pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert pauses_control(failure.value) and failure.value.exception_code == code and not server.writes
        assert driver.read_diagnostics['failure']['address'] == register


@pytest.mark.parametrize('code, pauses, sent', [(4, False, 4), (6, True, kept_settings.REPEATS)])
def test_a_refused_limit_ends_control_and_a_busy_inverter_pauses_it(code, pauses, sent):
    with controlled() as (driver, server, advance):
        server.refused[LOWER] = code
        for _ in range(4):
            advance(5)
            with pytest.raises(OSError) as failure:
                driver.apply(HOLD, {})
            # Also while it is not sent any more.
            assert pauses_control(failure.value) is pauses
        assert server.requests.count((6, LOWER, 5000)) == sent


@pytest.mark.parametrize('register', [UPPER, 50052])
def test_a_refused_question_before_the_return_only_pauses_control(register):
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.errors[register] = 4
        with pytest.raises(OSError) as failure:
            driver.release({})
        assert pauses_control(failure.value) and len(server.writes) == 1
        server.errors.clear()
        driver.release({})
        assert server.holdings[LOWER] == 1000


def test_control_goes_on_as_soon_as_the_user_has_corrected_the_limits():
    with controlled({LOWER: 10000}) as (driver, server, _):
        assert reason(driver.apply, HOLD, {}) == 'soc_limits_invalid'
        server.holdings[LOWER] = 1000
        server.history[LOWER] = [(0, 1000)]
        driver.apply(HOLD, {})
        assert server.writes == [(LOWER, 5000)]


@pytest.mark.parametrize('fixed, cause', [({}, None), ({1621: 0xFFFF}, 'invalid_response')])
def test_a_limit_comes_from_a_measurement_that_still_holds_after_all_checks(fixed, cause):
    with controlled() as (driver, server, _):
        device = driver.limits.device

        def slow(since):
            server.clock[0] += plugin.SAMPLE_MAX_AGE_S
            server.soc, server.fixed = 80, fixed
            return device(since)
        with patch.object(driver.limits, 'device', side_effect=slow):
            if cause is None:
                driver.apply(HOLD, {})
            else:
                assert reason(driver.apply, HOLD, {}) == cause
        assert server.writes == ([] if cause else [(LOWER, 8000)])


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
        assert dict(other.held_settings) == KEPT and server.holdings[UPPER] == 10000
        other = restarted(other, server)
        other.release({})
        advance(SETTLE_S+60, driver=other)
        assert (server.holdings[LOWER], server.holdings[UPPER], other.limits_held) == (1000, 10000, False)


@pytest.mark.parametrize('restart', [False, True])
def test_another_inverter_at_the_same_address_keeps_its_own_limits(restart):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.serial = '10.0NH300000002'
        server.holdings.update({LOWER: 2000, UPPER: 9000})
        server.history = {LOWER: [(0, 2000)], UPPER: [(0, 9000)]}
        server.writes.clear()
        advance(MAX_AGE_S+5)
        driver = restarted(driver, server) if restart else driver
        for call in partial(driver.apply, HOLD), driver.release:
            assert reason(call, {}) == 'device_identity' and driver.limits_held is True
        advance(SETTLE_S, driver=driver)
        driver.release({})
        assert not server.writes and driver.limits_held is False


def test_what_the_former_inverter_did_not_know_does_not_count_for_its_successor():
    with controlled() as (driver, server, advance):
        server.errors[SECOND] = server.errors[STATE] = 2
        advance(10, HOLD)
        driver.release({})
        advance(SETTLE_S+MAX_AGE_S)
        assert driver.limits_held is False
        server.serial, server.fixed, server.second = '10.0NH300000002', {STATE: plugin.FAULT}, 70
        server.errors.clear()
        server.writes.clear()
        advance(MAX_AGE_S+5)
        assert reason(driver.apply, HOLD, {}) == 'invalid_response'
        assert reason(driver.apply, HOLD, {}) == 'storage_fault'
        server.fixed = {}
        advance(MAX_AGE_S+5)
        assert reason(driver.apply, HOLD, {}) == 'two_batteries' and not server.writes


def test_what_the_former_inverter_had_does_not_count_for_its_successor():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.release({})
        advance(SETTLE_S+MAX_AGE_S)
        server.second = 70
        advance(5)
        assert reason(driver.apply, HOLD, {}) == 'two_batteries'
        server.writes.clear()
        server.serial, server.second, server.soc = '10.0NH300000002', None, 80
        # Without a new reading in between.
        server.clock[0] += 1
        assert reason(driver.connection.serial, server.clock[0]) == 'invalid_response'
        # Nor does it have to know the state the former one has told.
        server.errors[STATE] = 2
        driver.apply(HOLD, {})
        assert server.writes == [(LOWER, 8000)]
        advance(plugin.STATE_MAX_AGE_S+MAX_AGE_S, HOLD)


def test_another_model_at_the_same_address_is_not_limited():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.release({})
        advance(SETTLE_S+MAX_AGE_S)
        server.serial = '10.0TL300000002'
        server.marker.update(enumerate(text('blueplanet 10.0 TL3'), 50020))
        server.writes.clear()
        assert reason(driver.apply, HOLD, {}) == 'invalid_response'
        assert reason(driver.apply, HOLD, {}) == 'device_identity' and not server.writes


def test_an_inverter_without_a_serial_number_is_not_limited():
    with controlled() as (driver, server, _):
        server.serial = ''
        assert reason(driver.apply, HOLD, {}) == 'invalid_response' and not server.writes


def test_a_return_is_checked_and_repeated_although_another_measurement_fails():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = {(LOWER, 1000)}
        driver.release({})
        server.errors[1600] = 4
        for _ in range(0, 45*60, 10):
            server.clock[0] += 10
            server.tick(10)
            with pytest.raises(OSError):
                driver.read({}, NOW)
            assert driver.read_diagnostics['failure']['stage'] == 'solar'
        assert server.writes.count((LOWER, 1000)) == 1+kept_settings.REPEATS
        assert 'settings_unconfirmed' in [notice['details']['reason'] for notice in driver.telemetry_status]


def test_a_block_from_before_a_restart_that_is_shown_late_is_still_known():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored, server.fixed = {(LOWER, 1000)}, {LOWER: 4800}
        other = restarted(driver, server)
        other.release({})
        server.fixed = {}
        advance(SETTLE_S, driver=other)
        server.ignored = set()
        advance(3*SETTLE_S, driver=other)
        assert server.holdings[LOWER] == 1000 and other.limits_held is False


@pytest.mark.parametrize('held', [
    None, {**OWN, 'lower_soc_limit': -1}, {**OWN, 'upper_soc_limit': 0}, {**OWN, 'upper_soc_limit': 0xFFFF},
    {**OWN, 'lower_soc_limit': 0xFFFF}, {'lower_soc_limit': 2000, 'upper_soc_limit': 2000}])
def test_without_two_usable_remembered_limits_those_in_the_device_count_from_the_next_command(held):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.limits_held, driver.held_settings = held and True, held or {}
        other = restarted(driver, server)
        assert reason(other.release, {}) == 'soc_limits_invalid' and len(server.writes) == 1
        # The block cannot be told from a limit of the user, who has to correct it.
        advance(5, KEEP, other)
        assert other.held_settings == {**KEPT, 'lower_soc_limit': 5000}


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
        advance(SETTLE_S+60)
        assert dict(driver.held_settings) == KEPT and driver.limits_held
        # Nor is a limit that cannot be true a confirmation.
        for limit, word in (UPPER, 0), (UPPER, 0xFFFF), (LOWER, 0xFFFF):
            server.fixed = {limit: word}
            advance(SETTLE_S+60)
            assert driver.limits_held
        server.fixed = {}
        advance(SETTLE_S+60)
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
        advance(SETTLE_S+60, FREE)
        assert driver.limits_held is False
        server.fixed = {LOWER: 3000}
        advance(MAX_AGE_S, FREE)
        advance(10, HOLD)
        assert driver.held_settings['lower_soc_limit'] == 3000


@pytest.mark.parametrize('waited', [0, SETTLE_S+60])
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
        advance(SETTLE_S+60)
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


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
@pytest.mark.parametrize('command, source', [(HOLD, 'house'), (KEEP, 'solar')])
def test_a_battery_that_comes_down_slowly_follows_the_limit(command, source):
    with controlled(house=0) as (driver, server, advance):
        server.follows = False
        for second in range(0, 650, 10):
            setattr(server, source, max(0, 5000 - 8*second))
            advance(10, command)
        assert server.battery == 0 and len(server.writes) == 1


@pytest.mark.parametrize('command, source', [(HOLD, 'house'), (KEEP, 'solar')])
def test_a_battery_whose_power_only_goes_up_and_down_passes_the_limit(command, source):
    with controlled(house=0) as (driver, server, advance):
        server.follows = False
        with pytest.raises(OSError) as failure:
            for turn in range(100):
                setattr(server, source, 4000 + (200 if turn % 2 else -200))
                advance(10, command)
        # It takes some time until the state of charge is beyond the limit.
        assert failure.value.reason == 'readback_mismatch' and server.now <= kept_settings.EFFECT_S + 110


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
