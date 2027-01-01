"""INGECON SUN STORAGE 1Play: measurements, settings of the web interface and their return over a local emulator."""
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import timedelta
from functools import partial
import json
import logging
from unittest.mock import Mock, patch
from zlib import crc32

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.plugin_registry import describe
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import ingeteam_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, BatteryNameplate
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, connection_lost, pauses_control,
)
from custom_components.eos_energiezentrale.energy.sdk.power_supply import PowerSupplyReading, supply_view

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.ingeteam import (
    CONTROL, CURRENT, LOWEST, MODE, OPTIONS, PASSWORD, RESUME, SCHEDULES, USER, driver_for, ingeteam,
)

FREE, HOLD = BatteryCommand('limits', 3000, 6000), BatteryCommand('block_discharge', 3000, 6000)
KEEP, REST = BatteryCommand('limits', 0, 6000), BatteryCommand('limits')
OWN = {'max_charge_current': 60, 'lowest_soc': 20, 'discharge_resume_soc': 25}
# What control remembers: also which inverter these settings belong to.
KEPT = {**OWN, 'device': crc32(b'TEST-0001')}
OWN_WORDS = {CURRENT: 60, LOWEST: 20, RESUME: 25}
MAX_AGE_S, SETTLE_S = plugin.BatterySettings.MAX_AGE_S, plugin.BatterySettings.SETTLE_S
BLOCK, UNBLOCK = [(LOWEST, 95), (RESUME, 98)], [(LOWEST, 20), (RESUME, 25)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(holdings=None, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]), \
            ingeteam(holdings, **{**CONTROL, **options}) as (driver, server):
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


def own(server):
    return {name: server.holdings[address] for address, name in plugin.BatterySettings.SETTINGS.items()}


def site_of(driver, **row):
    """The storage page of a site with this driver."""
    site = DeviceSite(None, [{
        'id': 'storage', 'name': 'Storage', 'kind': 'battery', 'plugin': 'ingeteam_modbus', 'grid_source': True,
        'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 3000, 'parameters': {'host': '192.0.2.4'}, **row}])
    for devices in site.devices, site.batteries, site.grid_sources:
        devices[:] = [(record, driver) for record, _ in devices]
    return site


# Reading

@pytest.mark.parametrize('soc, solar, house, battery', [
    (50, 3000, 1000, 2000), (50, 0, 700, -700), (100, 3000, 1000, 0), (50, 0, 9000, -6000)])
def test_measurements_of_the_tl_m(soc, solar, house, battery):
    with ingeteam(soc=soc, solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (soc, max(0, battery), max(0, -battery))
        assert watts(value) == {'solar': solar, 'inverter_ac': solar-battery, 'grid': house-solar+battery,
                                'house_total': house}
        assert not driver.connection.problems and driver.power_limits({}) is None
        assert not server.web_requests and {function for function, *_ in server.requests} == {4}
        assert driver.device_key == f'modbus:127.0.0.1:{server.server_address[1]}:1'


def test_charging_from_the_grid_makes_the_ac_power_negative():
    with ingeteam() as (driver, server):
        server.fixed = {37: 0x10000-200}
        assert watts(driver.read({}, NOW))['inverter_ac'] == -200


@pytest.mark.parametrize('solar, house, state, charge, discharge', [
    (3000, 1000, 2, 2000, 0), (3000, 1000, 3, 2000, 0), (0, 700, 1, 0, 700), (0, 700, 0, None, None),
    (0, 50, 0, 0, 0)])
def test_the_series_without_m_tells_the_direction_only_by_the_state_of_its_battery(
        solar, house, state, charge, discharge):
    with ingeteam(old=True, solar=solar, house=house) as (driver, server):
        server.state = state
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, charge, discharge) and value.power_supply is None
        assert watts(value) == {'solar': solar}


def test_the_series_without_m_is_complete_without_what_it_cannot_tell():
    with ingeteam(old=True, grid_meter_enabled=False) as (driver, _):
        site = site_of(driver, grid_source=False)
        site.read({}, NOW)
        assert not driver.telemetry_status and site.site_summary['devices'][0]['available']


def test_the_series_without_m_is_only_read():
    with controlled(old=True) as (driver, server, _):
        assert reason(driver.apply, HOLD, {}) == 'read_only_device' and not server.web_requests


def test_without_the_grid_meter_grid_and_house_are_left_to_others():
    with ingeteam(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not [request for request in server.requests if request[1] >= 69]


@pytest.mark.parametrize('fixed, missing', [
    ({20: 0xFFFF}, ('battery_soc',)),
    ({19: 0x8000}, ('battery_charge', 'battery_discharge')),
    ({26: 7}, ('battery_soc', 'battery_charge', 'battery_discharge')),
    ({26: 6}, ('battery_soc', 'battery_charge', 'battery_discharge')),
    ({17: 0}, ('battery_soc', 'battery_charge', 'battery_discharge')),
    ({33: 0xFFFF}, ('solar',)),
    ({37: 0x8000}, ('inverter_ac',)),
    ({69: 0, 70: 0, 71: 0}, ('grid',)),
    ({71: 0x8000, 78: 0}, ('grid', 'house_total')),
])
def test_implausible_values_are_reported_as_missing(fixed, missing):
    with ingeteam() as (driver, server):
        server.fixed = fixed
        value = driver.read({}, NOW)
        values = {'battery_soc': value.soc, 'battery_charge': value.charge, 'battery_discharge': value.discharge,
                  **watts(value)}
        assert {key for key, number in values.items() if number is None} == set(missing)
        assert set(driver.connection.problems) == set(missing)
        server.fixed = {}
        driver.read({}, NOW)
        assert not driver.connection.problems


@pytest.mark.parametrize('errors, grid, house', [({69: 2}, 1300, 1300), ({69: 2, 71: 2}, None, None)])
def test_a_firmware_without_the_newer_values_is_asked_for_them_once(errors, grid, house):
    with ingeteam({LOWEST: 60}, house=1300) as (driver, server):
        server.errors = errors
        for _ in range(3):
            values = watts(driver.read({}, NOW))
        assert (values['grid'], values['house_total']) == (grid, house)
        assert server.requests.count((4, 69, 10)) == 1


@pytest.mark.parametrize('devices, measures, house', [(1, True, 2000), (2, True, None), (1, False, None)])
def test_the_house_power_the_inverter_has_measured_counts_while_it_is_the_only_device(devices, measures, house):
    with ingeteam(house=2000) as (driver, server):
        if not measures:
            driver.measures_consumption = False
        # Without the AC power it cannot be calculated.
        server.fixed = {37: 0x8000}
        site = site_of(driver)
        site.devices = site.devices*devices
        assert site.read({}, NOW).measurements['house_total'].value == house


@pytest.mark.parametrize('options, fixed, measures', [
    ({}, {}, True), ({'grid_meter_enabled': False}, {}, None), ({'old': True}, {}, None),
    # No meter, no power at it, a house power that does not match, no AC power.
    ({}, {69: 0, 70: 0, 71: 0}, None), ({'house': 1000}, {}, None), ({}, {78: 7000}, None), ({}, {37: 0x8000}, None)])
def test_the_setup_learns_whether_the_inverter_measures_the_grid(options, fixed, measures):
    with ingeteam(**{'house': 9000, **options}) as (driver, server):
        server.fixed = fixed
        assert driver.nameplate() == BatteryNameplate(hybrid=True, grid_meter=measures)
        assert not driver.client.connected and not server.web_requests
        # Any other device may show a power at the same place.
        server.fixed = {1: 13}
        assert reason(driver_for(server).nameplate) == 'device_identity'


def test_the_inverter_gets_time_between_small_requests():
    assert plugin.IngeteamModbus(None, {'host': '192.0.2.4'}).client.pause >= 1
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        assert max(count for _, _, count in server.requests) <= 10


@pytest.mark.parametrize('fixed, cause, brief', [
    ({45: 0, 50: 0}, 'invalid_response', True), ({45: 2300, 50: 700}, 'device_identity', False),
    ({1: 13}, 'device_identity', False), ({2: 0}, 'device_identity', False)])
def test_another_device_is_refused_and_an_inverter_that_stands_still_is_asked_again(fixed, cause, brief):
    with ingeteam() as (driver, server):
        server.fixed = fixed
        with pytest.raises(OSError) as failure:
            driver.read({}, NOW)
        assert (failure.value.reason, isinstance(failure.value, DeviceReadError)) == (cause, brief)
        server.fixed = {}
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('fixed, old', [({45: 0}, False), ({50: 0}, False), ({28: 0}, True), ({36: 0}, True)])
def test_one_mains_frequency_is_enough_to_tell_the_series(fixed, old):
    with ingeteam(old=old) as (driver, server):
        server.fixed = fixed
        driver.read({}, NOW)
        assert driver.connection.old is old


@contextmanager
def supplied():
    """``look`` at a state after some seconds: whether the control pauses, and the state of the grid it knows."""
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha, clock = Mock(), [0]
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # A reading passes the site and its checks on the way to control.
        config.battery = site_of(driver)
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        driver.connection.supply = PowerSupplyReading('unknown', None)

        def look(state, seconds=60):
            clock[0] += seconds
            now = NOW + timedelta(seconds=clock[0])
            driver.connection.identified, server.status = None, state or 0
            # An empty answer is no state.
            server.errors[plugin.UPTIME] = 'zeros' if state is None else None
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, clock[0])
            return app.backup_paused, supply_view(app.power_supply, now)['state']
        yield look, server


@pytest.mark.parametrize('state', [0, 1, 6])
def test_without_a_report_of_the_grid_so_far_its_state_is_unknown(state):
    with ingeteam() as (driver, server):
        server.status = state
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('unknown', None)


def test_control_pauses_until_the_inverter_reports_grid_operation_again():
    with supplied() as (look, _):
        assert [look(state) for state in (0, 1, 3, 2, 0, 6, 3, 2, 4)] == [
            *[(True, 'unknown')]*2, (False, 'grid'), *[(True, 'backup')]*2, (True, 'unknown'), (False, 'grid'),
            (True, 'backup'), (False, 'grid')]


@pytest.mark.parametrize('state, renews', [
    *((state, True) for state in (0, 6, 8)), *((state, False) for state in (1, 5, 7, 9, 10, 11, None))])
def test_only_a_state_that_rules_out_an_island_renews_a_report_of_the_grid(state, renews):
    with supplied() as (look, _):
        look(3)
        # A short gap, and one after which the report has expired.
        assert (look(state), look(state, 55)) == ((False, 'grid'),)*2
        assert look(state) == ((False, 'grid') if renews else (True, 'unknown'))
        look(3)
        assert look(None, 130) == (True, 'unknown')
        assert look(state, 5) == ((False, 'grid') if renews else (True, 'unknown'))


@pytest.mark.parametrize('state, seen', [(2, (True, 'backup')), (3, (False, 'grid'))])
def test_the_state_of_the_grid_arrives_although_a_measurement_fails(state, seen):
    with supplied() as (look, server):
        look(3)
        server.errors[17] = 4
        assert look(state, 5) == seen


def test_a_measurement_that_fails_is_reported_as_such_during_backup_as_well():
    with controlled() as (driver, server, _):
        server.errors[17], driver.connection.supply = 4, PowerSupplyReading('unknown', None)

        def look(state, seconds):
            server.status = state
            return driver.read({}, NOW + timedelta(seconds=seconds))
        with pytest.raises(OSError):
            look(0, 0)
        for seconds in 5, 60:
            assert look(2, seconds).power_supply.mode == 'backup'
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', 17)]
        # Neither an old report of backup nor one of the grid makes a reading of it.
        for state in 0, 3:
            with pytest.raises(OSError):
                look(state, 65)


@pytest.mark.parametrize('register', [0, 17, CURRENT, MODE])
def test_an_answer_of_only_zeros_is_a_brief_failure_and_not_kept(register):
    with controlled() as (driver, server, _):
        driver.connection.look = driver.connection.identified = None
        server.errors[register] = 'zeros'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not server.writes
        server.errors.clear()
        driver.apply(HOLD, {})
        assert server.writes == BLOCK


# Settings of the plugin

@pytest.mark.parametrize('changed', [
    {'web_user': ''}, {'web_user': 'made:up'}, {'web_user': 'made\nup'}, {'web_password': ''},
    {'web_password': 'made-up-€'}, {'battery_charge_power': None}, {'battery_discharge_power': None}])
def test_control_needs_a_user_and_the_highest_powers(changed):
    with pytest.raises(PluginParameterError) as failure:
        plugin.IngeteamModbus(None, {'host': '192.0.2.4', **CONTROL, **changed})
    assert failure.value.parameter == next(iter(changed))


def test_control_is_off_by_default_and_the_highest_powers_are_those_of_the_user():
    assert not plugin.IngeteamModbus(None, {'host': '192.0.2.4'}).features.discharge_limit
    driver = plugin.IngeteamModbus(None, {'host': '192.0.2.4', **CONTROL})
    assert driver.features.discharge_limit and driver.power_limits({}) == (3000, 6000)


def test_the_address_of_the_web_interface_may_be_an_ipv6_one():
    driver = plugin.IngeteamModbus(None, {'host': '2001:db8::4', **CONTROL})
    assert driver.connection.web.url == 'http://[2001:db8::4]:80/'


def test_user_and_password_are_in_no_error_log_identity_or_diagnosis(caplog):
    caplog.set_level(logging.DEBUG)
    with controlled() as (driver, server, _):
        for fault in (401, 500, b'<html>', 'lost', 'refused', 'partial'):
            server.faults = {'write': fault}
            with pytest.raises(OSError) as failure:
                driver.apply(HOLD, {})
            shown = [repr(part) for part in (failure.value, failure.value.__cause__, failure.value.__dict__,
                                             driver.read_diagnostics, driver.telemetry_status, driver.device_key)]
            for secret in (USER, PASSWORD, driver.connection.web.authorization):
                assert secret not in caplog.text+''.join(shown)


# Control

@pytest.mark.parametrize('command, writes', [
    (FREE, []), (HOLD, BLOCK), (KEEP, [(CURRENT, 1)]), (REST, [(CURRENT, 1), *BLOCK]),
    (BatteryCommand('limits', 1990, 6000), [(CURRENT, 39)])])
def test_limits_are_settings_that_are_remembered_and_given_back(command, writes):
    with controlled() as (driver, server, advance):
        advance(60, command)
        assert server.writes == writes
        assert (driver.limits_held, dict(driver.held_settings)) == (bool(writes), KEPT if writes else {})
        driver.release({})
        advance(SETTLE_S+60)
        assert own(server) == OWN and driver.limits_held is False and len(server.writes) == 2*len(writes)


def test_a_write_is_one_request_as_the_web_pages_send_it():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        assert server.web_requests == [
            ('/inverter/holding/read/1',
             '[{"address":86,"length":1},{"address":125,"length":1},{"address":130,"length":1}]'),
            ('/inverter/holding/write/1',
             '{"Values":[{"address":125,"startbit":0,"value":95},{"address":130,"startbit":0,"value":98}],'
             f'"metadata":{{"user":"{USER}","host":"home-assistant"}}}}')]


def test_the_block_holds_the_charge_while_pv_may_still_charge():
    with controlled() as (driver, server, advance):
        advance(60, HOLD)
        assert server.battery == 0
        server.solar = 3000
        advance(60, HOLD)
        assert server.battery == 2000


@pytest.mark.parametrize('holdings, writes', [
    ({LOWEST: 97, RESUME: 100}, []), ({LOWEST: 94, RESUME: 99}, [(LOWEST, 95)]), ({LOWEST: 20, RESUME: 20}, BLOCK)])
def test_the_block_never_lowers_the_users_own_levels(holdings, writes):
    with controlled(holdings) as (driver, server, advance):
        advance(20, HOLD)
        assert server.writes == writes


def test_the_charging_current_falls_at_once_and_rises_in_steps():
    with controlled(solar=9000) as (driver, server, advance):
        for allowed, amps in ((2000, 40), (1960, 39), (2060, 39), (2500, 39), (1000, 20)):
            advance(5, BatteryCommand('limits', allowed, 6000))
            assert server.holdings[CURRENT] == amps
        advance(plugin.RAISE_S+5, BatteryCommand('limits', 1060, 6000))
        assert server.holdings[CURRENT] == 20
        advance(5, BatteryCommand('limits', 2500, 6000))
        assert server.holdings[CURRENT] == 50
        advance(5, FREE)
        assert server.holdings[CURRENT] == 60


def test_the_charging_current_is_never_more_than_the_users_own():
    with controlled({CURRENT: 20}) as (driver, server, advance):
        advance(20, BatteryCommand('limits', 2000, 6000))
        assert not server.writes


def test_discharging_rests_for_a_while_when_the_battery_exceeds_a_power_limit(caplog):
    capped = BatteryCommand('limits', 3000, 2000)
    with controlled(house=2200) as (driver, server, advance):
        advance(60, capped)
        assert not server.writes
        server.house = 5000
        advance(plugin.PARTIAL_S, capped)
        assert server.writes == BLOCK and server.battery == 0
        server.house = 1000
        advance(60, capped)
        assert server.writes == BLOCK+UNBLOCK and server.battery == -1000
        server.house = 5000
        advance(60, capped)
        # Without the limit discharging is free at once.
        advance(5, FREE)
        assert server.battery == -5000
        server.house = 1000
        advance(60, capped)
        assert server.battery == -1000
        assert [record.levelno for record in caplog.records if 'blocks_above_limit' in record.message] == [
            logging.WARNING]


# In a group of storages

@contextmanager
def group(house, solar=0, socs=(60, 45)):
    """Two inverters at one grid connection, as control commands them; for each the power of the other is a load."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]), \
            ingeteam(soc=socs[0], **CONTROL) as (one, first), ingeteam(soc=socs[1], **CONTROL) as (other, second):
        second.serial = 'TEST-0002'
        servers = first, second
        site = DeviceSite(None, [
            {'id': name, 'name': name, 'kind': 'battery', 'plugin': 'ingeteam_modbus', 'grid_source': name == 'a',
             'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 6000,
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
                for server in servers:
                    server.tick(5)
                if plan is not None:
                    demand = power['house']-power['solar'] if meter else None
                    site.apply(replace(plan, min_soc=5, max_soc=100, net_demand_w=demand), {})
        yield site, servers, power, advance, grid


BOTH = BatteryCommand('limits', 6000, 12000)


def written(servers):
    return [word for server in servers for word in server.writes]


@pytest.mark.parametrize('house, solar', [
    (60, 0), (400, 0), (2000, 0), (5000, 0), (9000, 0), (14000, 0), (500, 1500), (500, 6000), (500, 500)])
def test_a_group_covers_the_house_as_without_control(house, solar):
    with group(house, solar) as (_, servers, _, advance, grid):
        advance(30)
        alone = grid()
        advance(300, BOTH)
        assert grid() == pytest.approx(alone, abs=30) and not written(servers)


def test_a_group_writes_no_setting_when_the_sun_comes_and_goes():
    with group(800) as (_, servers, power, advance, grid):
        for moment in range(20):
            power['solar'] = moment % 2*3000
            advance(20, BOTH)
            assert abs(grid()) < 30
        assert not written(servers)


@pytest.mark.parametrize('plan, dark, sunny, words', [
    (BatteryCommand('block_discharge', 6000), 800, 0, BLOCK), (BatteryCommand('limits', 6000), 800, 0, BLOCK),
    (BatteryCommand('limits', 0, 12000), 0, -2100, [(CURRENT, 1)])])
def test_a_blocked_direction_of_a_group_stays_blocked_while_the_other_one_is_used(plan, dark, sunny, words):
    with group(800) as (site, servers, power, advance, grid):
        for solar, expected in 2*((0, dark), (3000, sunny)):
            power['solar'] = solar
            advance(60, plan)
            assert grid() == pytest.approx(expected, abs=30)
        assert written(servers) == 2*words
        site.release({})
        assert [own(server) for server in servers] == [OWN, OWN]


@pytest.mark.parametrize('solar', [0, 3000])
def test_an_idle_group_rests(solar):
    with group(800, solar) as (_, servers, _, advance, grid):
        advance(60, BatteryCommand('limits'))
        # The smallest current still charges with 50 W.
        assert grid() == pytest.approx(800-solar, abs=110)
        assert len(written(servers)) == (2 if solar else 4)


def test_a_limit_on_the_discharge_of_a_group_counts_for_the_share_of_each_storage():
    limited = BatteryCommand('limits', 6000, 3000)
    with group(2900) as (_, servers, power, advance, grid):
        advance(60, limited)
        assert abs(grid()) < 30 and not written(servers)
        power['house'] = 5000
        advance(60, limited)
        assert grid() == 5000 and written(servers) == 2*BLOCK


def test_a_limit_on_the_charge_of_a_group_is_no_reason_to_charge_less():
    with group(500, 5500) as (_, servers, _, advance, grid):
        advance(60, BatteryCommand('limits', 2000, 12000))
        assert abs(grid()) < 30 and not written(servers)
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1500, 6000, min_soc=5, max_soc=100), {})
        assert not server.writes


@pytest.mark.parametrize('plan, house, solar, expected', [
    (BatteryCommand('limits', 0, 12000), 800, 0, 0), (BatteryCommand('limits', 6000), 800, 0, 800),
    (BatteryCommand('limits', 6000), 800, 3000, 0), (BatteryCommand('limits', 0, 12000), 800, 3000, -2100)])
def test_without_a_grid_meter_a_group_follows_the_plan(plan, house, solar, expected):
    with group(house, solar) as (_, _, _, advance, grid):
        advance(60, plan, meter=False)
        assert grid() == pytest.approx(expected, abs=30)


def test_a_vehicle_gets_the_support_of_a_group():
    support = BatteryCommand('limits', 0, 12000, required_discharge_w=580)
    with group(300, 1100) as (_, _, power, advance, grid):
        for before in BatteryCommand('limits'), BOTH:
            advance(60, before)
            advance(5, support)
            power['house'] = 1680
            advance(5, support)
            assert abs(grid()) < 30
            power['house'] = 300


@pytest.mark.parametrize('holdings, cause', [
    ({MODE: 2}, 'storage_mode'), ({SCHEDULES: 1 << 5}, 'forcible_foreign'), ({SCHEDULES: 3 << 10}, 'forcible_foreign'),
    ({SCHEDULES: 2 << 12}, 'forcible_foreign'), ({SCHEDULES: 1 << 14}, 'forcible_foreign'),
    ({OPTIONS+1: 1 << 2}, 'forcible_foreign'), ({LOWEST: 50, RESUME: 49}, 'battery_settings_invalid'),
    ({CURRENT: 67}, 'invalid_response')])
def test_nothing_is_written_in_another_mode_or_during_a_schedule(holdings, cause):
    with controlled(holdings) as (driver, server, _):
        assert reason(driver.apply, HOLD, {}) == cause and not server.web_requests


def test_other_options_in_the_same_registers_are_no_schedule():
    with controlled({SCHEDULES: 0x839F, OPTIONS: 0xFFFF, OPTIONS+1: 0xFFF9}) as (driver, server, _):
        driver.apply(HOLD, {})
        assert server.writes == BLOCK


def test_a_schedule_that_starts_later_is_noticed_and_the_settings_are_still_given_back():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.holdings[SCHEDULES] = 1 << 5
        # Before the next change at once, otherwise with the next look at the settings.
        advance(20, HOLD)
        assert reason(driver.apply, REST, {}) == 'forcible_foreign'
        with pytest.raises(OSError):
            advance(MAX_AGE_S, HOLD)
        driver.release({})
        assert own(server) == OWN


def test_control_goes_on_as_soon_as_the_user_has_corrected_the_mode():
    with controlled({MODE: 2}) as (driver, server, _):
        assert reason(driver.apply, HOLD, {}) == 'storage_mode'
        server.holdings[MODE] = 1
        driver.apply(HOLD, {})
        assert server.writes == BLOCK


def test_a_takeover_asks_for_the_mode_and_the_settings_anew():
    with controlled() as (driver, server, advance):
        advance(120, FREE)
        assert server.requests.count((3, CURRENT, 1)) <= 3
        server.holdings[SCHEDULES] = 1 << 5
        assert reason(driver.apply, HOLD, {}) == 'forcible_foreign' and not server.writes
        server.holdings[SCHEDULES] = 0
        # Set by the user a moment ago.
        server.fixed = {LOWEST: 24}
        driver.apply(HOLD, {})
        assert driver.held_settings['lowest_soc'] == 24


@pytest.mark.parametrize('restart, address, word', [
    (False, CURRENT, 30), (False, LOWEST, 40), (True, CURRENT, 66), (True, LOWEST, 40), (True, RESUME, 45)])
@pytest.mark.parametrize('command', [None, FREE, REST])
def test_a_setting_somebody_else_has_changed_is_not_written_over(restart, address, word, command):
    with controlled() as (driver, server, advance):
        advance(20, REST)
        server.writes.clear()
        server.fixed = {address: word, **({RESUME: 50} if address == LOWEST else {})}
        # Without anything to write the settings are read less often.
        advance(MAX_AGE_S if command == REST else plugin.SAMPLE_MAX_AGE_S)
        driver = restarted(driver, server) if restart else driver
        if command is not None and not restart:
            assert reason(driver.apply, command, {}) == 'forcible_foreign'
        driver.release({})
        written = list(server.writes)
        assert {**OWN_WORDS, **server.fixed}.items() >= set(written) >= OWN_WORDS.items()-{
            (setting, OWN_WORDS[setting]) for setting in server.fixed}
        advance(SETTLE_S+60, driver=driver)
        assert driver.limits_held is False and server.writes == written


def test_an_own_setting_the_user_changes_beside_a_limit_is_given_back_as_changed():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.fixed = {CURRENT: 30}
        advance(MAX_AGE_S+5, HOLD)
        assert dict(driver.held_settings) == {**KEPT, 'max_charge_current': 30}
        driver.release({})
        assert set(server.writes[2:]) == set(UNBLOCK)


def test_after_a_restart_settings_of_somebody_else_stay_and_end_the_mark():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.writes.clear()
        server.fixed = {CURRENT: 66, LOWEST: 40, RESUME: 45}
        driver = restarted(driver, server)
        driver.release({})
        advance(SETTLE_S+60, driver=driver)
        # They may be older than the block, which the device then still shows late: they are written again.
        assert driver.limits_held is False and dict(server.writes) == server.fixed


@pytest.mark.parametrize('shown', [{CURRENT: 0xFFFF}, {LOWEST: 101}, {RESUME: 101}])
def test_impossible_settings_are_nobodys(shown):
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.fixed = shown
        advance(plugin.SAMPLE_MAX_AGE_S)
        assert reason(driver.apply, FREE, {}) == 'invalid_response' and dict(driver.held_settings) == KEPT


def test_a_block_whose_answer_was_lost_stays_known_when_its_repetition_is_refused():
    with controlled() as (driver, server, advance):
        server.faults['write'] = 'lost'
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        server.faults['write'] = 'refused'
        assert reason(driver.apply, HOLD, {}) == 'rejected'
        server.faults.clear()
        advance(plugin.SAMPLE_MAX_AGE_S)
        driver.release({})
        assert own(server) == OWN


def test_every_takeover_compares_the_web_interface_with_modbus():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        driver.release({})
        advance(SETTLE_S+60)
        assert driver.limits_held is False
        server.writes.clear()
        with ingeteam({LOWEST: 30, RESUME: 33}) as (_, other):
            driver.connection.web.url = f'http://127.0.0.1:{other.web.server_address[1]}/'
            assert reason(driver.apply, HOLD, {}) == 'device_identity' and not other.writes


def test_after_somebody_else_has_changed_one_level_the_other_keeps_its_distance():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.writes.clear()
        server.fixed = {LOWEST: 40}
        advance(MAX_AGE_S)
        assert reason(driver.apply, HOLD, {}) == 'forcible_foreign'
        driver.release({})
        assert server.writes == [(RESUME, 45)]


@pytest.mark.parametrize('ended', [False, True])
def test_the_other_level_does_not_follow_unless_it_is_that_of_the_block(ended):
    with controlled() as (driver, server, advance):
        server.ignored = set() if ended else {(RESUME, 98)}
        advance(20, HOLD)
        if ended:
            driver.release({})
        # Given back, but still shown.
        server.fixed = {LOWEST: 40, **({RESUME: 98} if ended else {})}
        advance(MAX_AGE_S+5)
        assert driver.held_settings == {**KEPT, 'lowest_soc': 40}


def test_the_other_level_stays_as_it_is_when_only_charging_was_limited():
    with controlled(solar=3000) as (driver, server, advance):
        advance(10, KEEP)
        server.fixed = {LOWEST: 22}
        advance(MAX_AGE_S+5)
        driver.release({})
        assert server.writes == [(CURRENT, 1), (CURRENT, 60)]


def test_a_refused_value_does_not_count_as_one_of_this_plugin():
    with controlled(house=0) as (driver, server, advance):
        advance(20, HOLD)
        server.faults['write'] = 'refused'
        assert reason(driver.apply, BatteryCommand('limits', 1000, 6000), {}) == 'rejected'
        server.faults.clear()
        server.fixed = {CURRENT: 20}
        advance(plugin.SAMPLE_MAX_AGE_S)
        driver.release({})
        assert driver.held_settings['max_charge_current'] == 20


@pytest.mark.parametrize('status', [9, 10])
def test_an_inverter_with_a_fault_gets_no_new_command_but_its_settings_back(status):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.status = status
        with pytest.raises(OSError) as failure:
            advance(5, HOLD)
        assert failure.value.reason == 'storage_fault' and pauses_control(failure.value)
        # An empty answer does not end it.
        server.errors = {plugin.UPTIME: 'zeros'}
        with pytest.raises(OSError):
            advance(5, KEEP)
        driver.release({})
        assert own(server) == OWN
        server.errors, server.status = {}, 3
        # Seen without a new reading as well.
        driver.connection.state = None
        driver.apply(HOLD, {})


def test_a_planned_grid_charge_is_refused_so_that_control_can_hold_the_charge():
    with controlled() as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert not server.web_requests
        # Nor does the list of devices offer it.
        site = site_of(driver, parameters={'host': '192.0.2.4', **CONTROL})
        assert site.features.grid_charge
        assert [describe(part)['features']['grid_charge'] for part in (driver, site)] == [False, False]


@pytest.mark.parametrize('hinder', [
    {'status': 9}, {'status': 2}, {'holdings': {SCHEDULES: 1 << 5}}, {'fixed': {26: 7}}])
def test_an_ignored_block_is_repeated_only_by_a_command_that_may_be_sent(hinder):
    with controlled(house=0) as (driver, server, advance):
        server.ignored = {(LOWEST, 95)}
        advance(5, HOLD)
        server.writes.clear()
        for name, value in hinder.items():
            setattr(server, name, {**server.holdings, **value} if name == 'holdings' else value)
        advance(2*SETTLE_S)
        with pytest.raises(OSError):
            driver.connection.look = None
            driver.apply(HOLD, {})
        assert not server.writes


def test_backup_operation_seen_only_with_the_command_stops_it():
    with controlled() as (driver, server, _):
        driver.connection.state, server.status = None, 2
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes


@pytest.mark.parametrize('fixed, cause', [
    ({20: 0xFFFF}, 'invalid_response'), ({19: 0x8000}, 'invalid_response'), ({26: 6}, 'storage_fault'),
    ({26: 7}, 'storage_fault')])
def test_without_a_state_of_the_battery_nothing_is_written_and_control_pauses(fixed, cause):
    with controlled() as (driver, server, _):
        server.fixed = fixed
        driver.read({}, NOW)
        with pytest.raises(OSError) as caught:
            driver.apply(HOLD, {})
        assert caught.value.reason == cause and pauses_control(caught.value) and not server.writes


@pytest.mark.parametrize('fixed, cause', [({}, None), ({20: 0xFFFF}, 'invalid_response')])
def test_a_limit_comes_from_a_measurement_that_still_holds_after_all_checks(fixed, cause):
    command = BatteryCommand('limits', 1000, 6000)
    with controlled(solar=3000) as (driver, server, _):
        prove = driver.limits.prove

        def slow(since):
            server.clock[0] += plugin.SAMPLE_MAX_AGE_S
            # Twice the voltage: half the current.
            server.fixed = {17: 1000, **fixed}
            prove(since)
        with patch.object(driver.limits, 'prove', side_effect=slow):
            if cause is None:
                driver.apply(command, {})
            else:
                assert reason(driver.apply, command, {}) == cause
        assert server.writes == ([] if cause else [(CURRENT, 10)])


@pytest.mark.parametrize('silent', ['zeros', 4])
def test_an_inverter_that_does_not_tell_its_state_any_more_gets_no_new_command_after_a_while(silent):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[6] = silent
        if silent == 'zeros':
            server.clock[0] += 60  # An empty answer now and then does no harm.
            driver.apply(HOLD, {})
        server.clock[0] += plugin.STATE_MAX_AGE_S
        for _ in range(2):
            with pytest.raises(OSError):
                driver.apply(REST, {})
        driver.release({})
        assert server.writes == BLOCK+UNBLOCK
        server.errors.clear()
        driver.apply(HOLD, {})


def test_an_inverter_that_has_not_told_its_state_yet_gets_no_command():
    with controlled() as (driver, server, _):
        driver.connection.state, server.errors[6] = None, 'zeros'
        assert reason(driver.apply, HOLD, {}) == 'invalid_response' and not server.writes


def test_a_command_uses_the_measurements_of_its_control_cycle_and_reads_old_ones_again():
    with controlled() as (driver, server, _):
        driver.apply(FREE, {})
        driver.read({}, NOW)
        server.requests.clear()
        driver.apply(FREE, {})
        assert not server.requests
        server.fixed = {17: 1000}
        with patch.object(plugin, 'SAMPLE_MAX_AGE_S', 0):
            driver.apply(BatteryCommand('limits', 2000, 6000), {})
        assert server.writes == [(CURRENT, 20)]


# The web interface

@pytest.mark.parametrize('action, fault, cause, lost', [
    ('read', 401, 'access_denied', False), ('read', 403, 'access_denied', False),
    ('read', 404, 'device_identity', False), ('read', 400, 'rejected', False),
    ('read', 503, 'connection_closed', True), ('read', b'<html>', 'not_acknowledged', False),
    ('read', b'{}', 'invalid_response', True), ('read', b'{"Data":[1]}', 'invalid_response', True),
    # User and password are not sent anywhere else.
    ('read', 302, 'rejected', False), ('write', 307, 'rejected', False),
    ('write', 403, 'access_denied', False), ('write', 'refused', 'rejected', False),
    ('write', 503, 'connection_closed', True), ('write', 429, 'connection_closed', True),
    ('write', b'<html>', 'not_acknowledged', False),
    ('write', b'[]', 'not_acknowledged', False), ('write', b'{}', 'not_acknowledged', False),
    ('write', b'{"result":[]}', 'not_acknowledged', False), ('write', 'partial', 'not_acknowledged', False)])
def test_refusals_and_failures_of_the_web_interface(action, fault, cause, lost):
    with controlled() as (driver, server, advance):
        server.faults[action] = fault
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert (failure.value.reason, connection_lost(failure.value)) == (cause, lost)
        brief = cause in ('connection_closed', 'not_acknowledged', 'invalid_response')
        assert brief_device_failure(failure.value) is brief
        # Before any write a brief failure keeps the last command.
        assert isinstance(failure.value, DeviceReadError) is (brief and action == 'read')
        assert bool(driver.limits_held) is (action == 'write')
        server.faults.clear()
        advance(plugin.REFUSED_S if cause == 'access_denied' else 0)
        driver.apply(HOLD, {})
        assert (server.holdings[LOWEST], server.holdings[RESUME]) == (95, 98)
        driver.release({})
        advance(SETTLE_S+60)
        assert own(server) == OWN and driver.limits_held is False


@pytest.mark.parametrize('answer', [
    [(125, True)], [(125, False)], [(125, True), (125, True)], [(125, True), (86, True)], [(125, True), (130, 1)],
    [(125, True), (130, True), (130, True)], [(125, True), (130, None)]])
def test_an_answer_counts_only_with_every_setting_exactly_once(answer):
    with controlled() as (driver, server, _):
        server.faults['write'] = json.dumps(
            {'result': [{'address': address, 'success': success} for address, success in answer]}).encode()
        assert reason(driver.apply, HOLD, {}) == 'not_acknowledged' and driver.limits_held
        # One of them may have been changed, so both are given back.
        server.faults.clear()
        driver.release({})
        assert server.writes == UNBLOCK


@pytest.mark.parametrize('success', [True, False])
def test_an_answer_without_addresses_counts_by_the_number_of_settings(success):
    with controlled() as (driver, server, _):
        server.faults['write'] = json.dumps({'result': [{'success': success}]*2}).encode()
        if success:
            driver.apply(HOLD, {})
        else:
            assert reason(driver.apply, HOLD, {}) == 'rejected'
        assert driver.limits.limit(LOWEST) == (95 if success else None)


@pytest.mark.parametrize('fault', [401, 403])
def test_after_a_refusal_the_user_is_not_logged_in_again_at_once(fault):
    """The inverter might lock a user who fails again and again."""
    with controlled() as (driver, server, advance):
        server.faults.update(read=fault, device=fault)
        for _ in range(240):
            advance(5)
            assert reason(driver.apply, HOLD, {}) == 'access_denied'
        assert server.identified+len(server.web_requests) == 4
        server.faults.clear()
        advance(plugin.REFUSED_S)
        driver.apply(HOLD, {})
        assert server.writes == BLOCK


def test_new_credentials_are_tried_at_once():
    with controlled() as (driver, server, _):
        server.faults['device'] = 401
        assert reason(driver.apply, HOLD, {}) == 'access_denied'
        server.faults.clear()
        restarted(driver, server).apply(HOLD, {})
        assert server.writes == BLOCK


def test_certificates_are_not_loaded_while_home_assistant_waits():
    with patch('ssl.SSLContext.load_default_certs') as load:
        plugin.IngeteamModbus(None, {'host': '192.0.2.4', **CONTROL})
    load.assert_not_called()


@pytest.mark.parametrize('fault', [403, 429, 'refused'])
def test_a_refused_block_leaves_nothing_to_give_back(fault):
    with controlled() as (driver, server, advance):
        server.faults['write'] = fault
        driver.write_listener = Mock()
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        driver.write_listener.assert_not_called()
        requests = len(server.web_requests)
        driver.release({})
        advance(SETTLE_S+60)
        assert not server.writes and driver.limits_held is False and len(server.web_requests) == requests


def test_a_web_interface_that_cannot_be_reached_counts_as_a_lost_connection():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.connection.web.url = 'http://127.0.0.1:1/'
        with pytest.raises(OSError) as failure:
            driver.release({})
        # Nothing was sent, so the block is still known.
        assert connection_lost(failure.value) and driver.limits.limit(LOWEST) == 95


@pytest.mark.parametrize('limit', ['WEB_TIMEOUT_S', 'WEB_DEADLINE_S'])
def test_a_web_interface_that_does_not_answer_is_given_up_in_time(limit):
    with controlled() as (driver, server, _), patch.object(plugin, limit, .05):
        server.faults['read'] = 'slow'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert connection_lost(failure.value) and not server.writes


def test_a_request_behind_one_that_is_still_open_was_not_sent():
    with controlled() as (driver, server, _), patch.object(plugin, 'WEB_DEADLINE_S', .05):
        server.faults['write'] = 'slow'
        delivered = []
        for _ in range(2):
            with pytest.raises(OSError) as failure:
                driver.connection.web.write({CURRENT: 20})
            delivered.append(failure.value.delivered)
        assert delivered == [True, False]


def test_the_web_interface_of_another_inverter_is_never_written_to():
    with controlled() as (driver, server, _), ingeteam({LOWEST: 30, RESUME: 33}) as (_, other):
        driver.connection.web.url = f'http://127.0.0.1:{other.web.server_address[1]}/'
        assert reason(driver.apply, HOLD, {}) == 'device_identity'
        assert not other.writes and driver.limits_held is False


@pytest.mark.parametrize('fault', ['lost', 'late', 'partial'])
@pytest.mark.parametrize('waited', [0, SETTLE_S+60])
def test_a_command_that_may_have_been_carried_out_counts_as_sent(fault, waited):
    with controlled() as (driver, server, advance):
        server.faults['write'] = fault
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        server.faults.clear()
        advance(waited)
        assert server.holdings[RESUME] == 98 and driver.limits_held
        driver.release({})
        assert own(server) == OWN


def test_without_a_user_a_block_cannot_be_given_back_and_stays_marked():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        other = driver_for(server)
        other.limits_held, other.held_settings = driver.limits_held, driver.held_settings
        assert reason(other.release, {}) == 'access_denied' and other.limits_held


# Return

def test_after_a_restart_the_remembered_settings_are_given_back():
    with controlled() as (driver, server, advance):
        advance(10, REST)
        other = restarted(driver, server)
        advance(20, HOLD, other)
        assert dict(other.held_settings) == KEPT and server.holdings[CURRENT] == 60
        other = restarted(other, server)
        other.release({})
        advance(SETTLE_S+60, driver=other)
        assert own(server) == OWN and other.limits_held is False


@pytest.mark.parametrize('command', [None, HOLD])
def test_after_a_restart_another_inverter_gets_nothing_and_the_mark_stays(command):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.writes.clear()
        with ingeteam({LOWEST: 30, RESUME: 33}) as (_, other):
            driver = restarted(driver, server)
            address, driver.connection.web.url = (
                driver.connection.web.url, f'http://127.0.0.1:{other.web.server_address[1]}/')
            call = driver.release if command is None else partial(driver.apply, command)
            assert reason(call, {}) == 'device_identity'
            assert not other.writes and driver.limits_held is True
        driver.connection.web.url = address
        server.old = True
        driver = restarted(driver, server)
        assert reason(driver.release, {}) == 'read_only_device' and not server.writes and driver.limits_held is True


@pytest.mark.parametrize('restart', [False, True])
def test_another_inverter_at_the_same_address_keeps_its_own_settings(restart):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.serial = 'TEST-0002'
        for address, word in {CURRENT: 40, LOWEST: 30, RESUME: 35}.items():
            server.holdings[address], server.history[address] = word, [(0, word)]
        server.writes.clear()
        advance(MAX_AGE_S+5)
        driver = restarted(driver, server) if restart else driver
        with suppress(OSError):
            driver.release({})
        for call in partial(driver.apply, HOLD), driver.release:
            assert reason(call, {}) == 'device_identity' and driver.limits_held is True
        advance(MAX_AGE_S+SETTLE_S, driver=driver)
        driver.release({})
        assert not server.writes and driver.limits_held is False


def test_an_exchanged_inverter_is_identified_anew_before_it_is_limited():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.release({})
        advance(2*MAX_AGE_S)
        assert driver.limits_held is False
        server.serial, server.old = 'TEST-0002', True
        server.writes.clear()
        assert reason(driver.apply, HOLD, {}) == 'invalid_response'
        assert reason(driver.apply, HOLD, {}) == 'read_only_device' and not server.writes


def test_what_the_former_inverter_has_measured_does_not_count_for_its_successor():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.release({})
        advance(2*MAX_AGE_S)
        server.serial = 'TEST-0002'
        assert reason(driver.apply, HOLD, {}) == 'invalid_response'
        server.requests.clear()
        driver.apply(HOLD, {})
        assert {(4, 6, 10), (4, 17, 10)} <= set(server.requests)


@pytest.mark.parametrize('answer, cause', [
    ({}, 'invalid_response'), ({'SerialNumber': None}, 'invalid_response'), ({'SerialNumber': ' '}, 'invalid_response'),
    ([], 'invalid_response'), (404, 'device_identity'), (503, 'connection_closed')])
def test_an_inverter_that_does_not_tell_its_serial_number_is_not_limited(answer, cause):
    with controlled() as (driver, server, _):
        server.faults['device'] = answer
        assert reason(driver.apply, HOLD, {}) == cause and not server.writes and driver.limits_held is False


def test_the_serial_number_is_not_asked_for_in_every_cycle():
    with controlled() as (driver, server, advance):
        advance(MAX_AGE_S, HOLD)
        assert server.identified <= 2


@pytest.mark.parametrize('register', [28, 0, 6])
def test_a_return_is_checked_and_repeated_although_another_measurement_fails(register):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = set(UNBLOCK)
        driver.release({})
        driver.connection.identified = None
        server.errors[register] = 4
        for _ in range(0, 45*60, 10):
            server.clock[0] += 10
            server.tick(10)
            with pytest.raises(OSError):
                driver.read({}, NOW)
        assert server.writes.count(UNBLOCK[0]) == 1+kept_settings.REPEATS
        assert 'settings_unconfirmed' in [notice['details']['reason'] for notice in driver.telemetry_status]


def test_a_value_from_before_a_restart_that_is_shown_late_is_still_known():
    with controlled() as (driver, server, advance):
        advance(10, KEEP)
        server.ignored, server.fixed = {(CURRENT, 60)}, {CURRENT: 7}
        other = restarted(driver, server)
        other.release({})
        server.fixed = {}
        advance(SETTLE_S, driver=other)
        server.ignored = set()
        advance(3*SETTLE_S, driver=other)
        assert own(server) == OWN and other.limits_held is False


@pytest.mark.parametrize('command, left', [(HOLD, BLOCK), (KEEP, [(CURRENT, 1)])])
@pytest.mark.parametrize('held', [
    None, {}, {**OWN, 'max_charge_current': 0}, {**OWN, 'lowest_soc': 101}, {**OWN, 'discharge_resume_soc': -1},
    {**OWN, 'lowest_soc': 30}])
def test_without_usable_remembered_settings_those_in_the_device_count_once_they_are_no_block(held, command, left):
    with controlled() as (driver, server, advance):
        advance(10, command)
        driver.limits_held, driver.held_settings = held and True, held or {}
        other = restarted(driver, server)
        for call in other.release, partial(other.apply, FREE):
            assert reason(call, {}) == 'battery_settings_invalid' and server.writes == left
        # Corrected by the user.
        server.fixed = {CURRENT: 50, LOWEST: 30, RESUME: 35}
        advance(5, BatteryCommand('limits', 1000, 6000), other)
        assert other.held_settings == {
            **KEPT, 'max_charge_current': 50, 'lowest_soc': 30, 'discharge_resume_soc': 35}
        assert server.writes == [*left, (CURRENT, 20)]


@pytest.mark.parametrize('left', [{LOWEST: 95, RESUME: 98}, {CURRENT: 1, LOWEST: 95, RESUME: 98}, {CURRENT: 1},
                                  {LOWEST: 95, RESUME: 100}, {RESUME: 98}])
@pytest.mark.parametrize('command', [FREE, HOLD, REST])
def test_a_block_left_behind_is_not_taken_for_the_settings_of_the_user(left, command):
    """At a new address, or without the file of control, nothing tells what was set before."""
    with controlled(left) as (driver, server, advance):
        for _ in range(2):
            advance(5)
            assert reason(driver.apply, command, {}) == 'battery_settings_invalid'
            driver.release({})
        assert not server.writes and driver.limits_held is False
        # Corrected by the user, who takes over control again at once.
        for address, word in OWN_WORDS.items():
            server.write(address, word)
        advance(5, command)
        driver.release({})
        assert own(server) == OWN


@pytest.mark.parametrize('levels', [{LOWEST: 94, RESUME: 97}, {LOWEST: 96, RESUME: 100}, {CURRENT: 2}])
def test_settings_of_the_user_near_a_block_are_the_users(levels):
    with controlled(levels) as (driver, server, _):
        driver.apply(REST, {})
        assert driver.limits_held
        driver.release({})
        assert own(server) == {**OWN, **{plugin.BatterySettings.SETTINGS[key]: value for key, value in levels.items()}}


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


@pytest.mark.parametrize('command', [None, FREE])
@pytest.mark.parametrize('lag', [8, 60, 298])
def test_a_setting_shown_late_is_never_taken_for_the_users(lag, command):
    with controlled() as (driver, server, advance):
        server.lag = lag
        advance(10, HOLD)
        driver.release({})
        for _ in range(0, 700, 5):
            advance(5, command)
            assert driver.limits_held or server.holding(LOWEST) == 20
        assert driver.limits_held is False and len(server.writes) == 4


def test_settings_the_user_changes_while_nothing_is_limited_are_the_new_own_ones():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        advance(SETTLE_S+60, FREE)
        assert driver.limits_held is False
        server.fixed = {LOWEST: 24}
        advance(MAX_AGE_S, FREE)
        advance(10, HOLD)
        assert driver.held_settings['lowest_soc'] == 24


@pytest.mark.parametrize('site, delay, follows, command', [
    ({'house': 200}, 0, False, HOLD), ({'house': 4000}, 70, True, HOLD), ({'house': 4000, 'soc': 97}, 0, True, HOLD),
    ({'house': 4000, 'holdings': {OPTIONS: 1 << 14}}, 0, False, HOLD), ({'solar': 1300}, 0, False, KEEP),
    ({'solar': 4000, 'holdings': {CURRENT: 20}}, 0, False, HOLD),
    # The state of charge is a whole number.
    ({'house': 4000, 'fixed': {20: 94}}, 0, False, HOLD)])
def test_a_little_power_peak_shaving_or_a_setting_that_works_late_is_no_failure(site, delay, follows, command):
    with controlled(**site) as (driver, server, advance):
        server.follows, server.delay = follows, delay
        advance(1200, command)
        assert len(server.writes) == {HOLD: 2, KEEP: 1}[command]


@pytest.mark.parametrize('command, house, solar, writes', [(HOLD, 4000, 0, BLOCK), (KEEP, 0, 3000, [(CURRENT, 1)])])
def test_a_battery_that_passes_the_limit_gets_it_once_more_and_then_a_failure(command, house, solar, writes):
    with controlled(house=house, solar=solar) as (driver, server, advance):
        server.follows = False
        with pytest.raises(OSError) as failure:
            advance(3600, command)
        assert failure.value.reason == 'readback_mismatch' and brief_device_failure(failure.value)
        assert server.writes == 2*writes


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
@pytest.mark.parametrize('command, source, start, writes', [
    (HOLD, 'house', 5000, BLOCK), (KEEP, 'solar', 3000, [(CURRENT, 1)])])
def test_a_battery_that_comes_down_slowly_follows_the_limit(command, source, start, writes):
    with controlled(house=0) as (driver, server, advance):
        server.follows = False
        for second in range(0, 650, 10):
            setattr(server, source, max(0, start - 8*second))
            advance(10, command)
        assert server.battery == 0 and server.writes == writes


@pytest.mark.parametrize('command, source', [(HOLD, 'house'), (KEEP, 'solar')])
def test_a_battery_whose_power_only_goes_up_and_down_passes_the_limit(command, source):
    with controlled(house=0) as (driver, server, advance):
        server.follows = False
        with pytest.raises(OSError) as failure:
            for turn in range(100):
                setattr(server, source, 2500 + (200 if turn % 2 else -200))
                advance(10, command)
        assert failure.value.reason == 'readback_mismatch' and server.now <= kept_settings.EFFECT_S + 20


def test_a_limit_that_works_again_is_sent_once_more_when_it_fails_the_next_time():
    with controlled(house=4000) as (driver, server, advance):
        server.follows = False
        for expected in 2, 3:
            server.house = 4000
            advance(100, HOLD)
            assert server.writes == expected*BLOCK
            server.house = 0
            advance(20, HOLD)


def test_a_moment_without_a_battery_power_does_not_start_the_wait_for_an_effect_again():
    with controlled(house=4000) as (driver, server, advance):
        server.follows = False
        with pytest.raises(OSError) as failure:
            for moment in range(200):
                server.fixed = {} if moment % 4 else {19: 0x8000}
                advance(5)
                if moment % 4:
                    driver.apply(HOLD, {})
        assert failure.value.reason == 'readback_mismatch'
