"""INGECON SUN STORAGE 1Play: measurements, settings of the web interface and their return over a local emulator."""
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
import logging
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import ingeteam_modbus as plugin
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, connection_lost, pauses_control,
)
from custom_components.eos_energiezentrale.energy.sdk.power_supply import supply_view

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.ingeteam import (
    CONTROL, CURRENT, LOWEST, MODE, OPTIONS, PASSWORD, RESUME, SCHEDULES, USER, driver_for, ingeteam,
)

FREE, HOLD = BatteryCommand('limits', 3000, 6000), BatteryCommand('block_discharge', 3000, 6000)
KEEP, REST = BatteryCommand('limits', 0, 6000), BatteryCommand('limits')
OWN = {'max_charge_current': 60, 'lowest_soc': 20, 'discharge_resume_soc': 25}
BLOCK, UNBLOCK = [(LOWEST, 95), (RESUME, 98)], [(LOWEST, 20), (RESUME, 25)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(holdings=None, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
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
    return {name: server.holdings[address] for address, name in plugin.SETTINGS.items()}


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
        assert watts(value) == {'solar': solar, 'inverter_ac': None, 'grid': None, 'house_total': None}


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
        config.battery = site = DeviceSite(None, [{
            'id': 'storage', 'name': 'Storage', 'kind': 'battery', 'plugin': 'ingeteam_modbus', 'grid_source': True,
            'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 3000, 'parameters': {'host': '192.0.2.4'}}])
        site.devices = site.batteries = [(site.devices[0][0], driver)]
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        driver.connection.supply = None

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


def test_control_pauses_until_the_inverter_reports_grid_operation_again():
    with supplied() as (look, _):
        assert [look(state) for state in (0, 1, 3, 2, 0, 6, 3, 2, 4)] == [
            *[(False, 'unsupported')]*2, (False, 'grid'), *[(True, 'backup')]*2, (True, 'unknown'), (False, 'grid'),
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
        server.errors[17], driver.connection.supply = 4, None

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
    assert driver.connection.web.url == 'http://[2001:db8::4]:80/inverter/holding/'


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
        assert (driver.limits_held, dict(driver.held_settings)) == (bool(writes), OWN if writes else {})
        driver.release({})
        advance(plugin.SETTLE_S+60)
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
    ({LOWEST: 97, RESUME: 100}, []), ({LOWEST: 94, RESUME: 99}, [(LOWEST, 95), (RESUME, 99)])])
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


@pytest.mark.parametrize('holdings, cause', [
    ({MODE: 2}, 'storage_mode'), ({SCHEDULES: 1 << 5}, 'forcible_foreign'), ({SCHEDULES: 3 << 10}, 'forcible_foreign'),
    ({SCHEDULES: 2 << 12}, 'forcible_foreign'), ({SCHEDULES: 1 << 14}, 'forcible_foreign'),
    ({OPTIONS+1: 1 << 2}, 'forcible_foreign'), ({LOWEST: 50, RESUME: 40}, 'battery_settings_invalid'),
    ({CURRENT: 67}, 'battery_settings_invalid')])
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
            advance(plugin.SETTINGS_MAX_AGE_S, HOLD)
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
        server.fixed = {address: word, **({RESUME: 45} if address == LOWEST else {})}
        # Without anything to write the settings are read less often.
        advance(plugin.SETTINGS_MAX_AGE_S if command == REST else plugin.SAMPLE_MAX_AGE_S)
        driver = restarted(driver, server) if restart else driver
        if command is not None and not restart:
            assert reason(driver.apply, command, {}) == 'forcible_foreign'
        driver.release({})
        assert dict(server.writes) == {setting: OWN[name] for setting, name in plugin.SETTINGS.items()
                                       if setting not in server.fixed}
        advance(plugin.SETTLE_S+60, driver=driver)
        assert driver.limits_held is False and len(server.writes) == 3-len(server.fixed)


def test_an_own_setting_the_user_changes_beside_a_limit_is_given_back_as_changed():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.fixed = {CURRENT: 30}
        advance(plugin.SETTINGS_MAX_AGE_S+5, HOLD)
        assert dict(driver.held_settings) == {**OWN, 'max_charge_current': 30}
        driver.release({})
        assert set(server.writes[2:]) == set(UNBLOCK)


def test_after_a_restart_settings_of_somebody_else_end_the_mark_without_a_write():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.writes.clear()
        server.fixed = {CURRENT: 66, LOWEST: 40, RESUME: 45}
        driver = restarted(driver, server)
        driver.release({})
        advance(plugin.SETTLE_S+60, driver=driver)
        assert driver.limits_held is False and not server.writes


@pytest.mark.parametrize('shown', [{CURRENT: 0xFFFF}, {LOWEST: 101}])
def test_impossible_settings_are_nobodys(shown):
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.fixed = shown
        advance(plugin.SAMPLE_MAX_AGE_S)
        assert reason(driver.apply, FREE, {}) == 'invalid_response' and dict(driver.held_settings) == OWN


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
        advance(plugin.SETTLE_S+60)
        assert driver.limits_held is False
        server.writes.clear()
        with ingeteam({LOWEST: 30, RESUME: 33}) as (_, other):
            driver.connection.web.url = f'http://127.0.0.1:{other.web.server_address[1]}/inverter/holding/'
            assert reason(driver.apply, HOLD, {}) == 'device_identity' and not other.writes


def test_after_somebody_else_has_changed_one_level_the_other_keeps_its_distance():
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        server.writes.clear()
        server.fixed = {LOWEST: 40}
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert reason(driver.apply, HOLD, {}) == 'forcible_foreign'
        driver.release({})
        assert server.writes == [(RESUME, 45)]


def test_a_refused_value_does_not_count_as_one_of_this_plugin():
    with controlled(house=0) as (driver, server, advance):
        advance(20, HOLD)
        server.faults['write'] = 'refused'
        assert reason(driver.apply, REST, {}) == 'rejected'
        server.faults.clear()
        server.fixed = {CURRENT: 1}
        advance(plugin.SAMPLE_MAX_AGE_S)
        driver.release({})
        assert driver.held_settings['max_charge_current'] == 1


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
        driver.connection.look = None
        driver.apply(HOLD, {})


def test_a_planned_grid_charge_is_refused_so_that_control_can_hold_the_charge():
    with controlled() as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert not server.web_requests


@pytest.mark.parametrize('fixed', [{20: 0xFFFF}, {19: 0x8000}, {26: 7}])
def test_without_a_state_of_the_battery_nothing_is_written(fixed):
    with controlled() as (driver, server, _):
        server.fixed = fixed
        driver.read({}, NOW)
        assert reason(driver.apply, HOLD, {}) == 'telemetry_missing' and not server.writes


def test_a_command_reads_old_measurements_again():
    with controlled() as (driver, server, _):
        server.fixed = {17: 1000}
        with patch.object(plugin, 'SAMPLE_MAX_AGE_S', 0):
            driver.apply(BatteryCommand('limits', 2000, 6000), {})
        assert server.writes == [(CURRENT, 20)]


# The web interface

@pytest.mark.parametrize('action, fault, cause, lost', [
    ('read', 401, 'access_denied', False), ('read', 403, 'access_denied', False),
    ('read', 404, 'device_identity', False), ('read', 400, 'rejected', False),
    ('read', 503, 'connection_closed', True), ('read', b'<html>', 'not_acknowledged', False),
    ('read', b'{}', 'invalid_response', False), ('read', b'{"Data":[1]}', 'invalid_response', False),
    ('write', 403, 'access_denied', False), ('write', 'refused', 'rejected', False),
    ('write', 503, 'connection_closed', True), ('write', b'<html>', 'not_acknowledged', False),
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
        driver.apply(HOLD, {})
        assert (server.holdings[LOWEST], server.holdings[RESUME]) == (95, 98)
        driver.release({})
        advance(plugin.SETTLE_S+60)
        assert own(server) == OWN and driver.limits_held is False


@pytest.mark.parametrize('fault', [403, 'refused'])
def test_a_refused_block_leaves_nothing_to_give_back(fault):
    with controlled() as (driver, server, advance):
        server.faults['write'] = fault
        driver.write_listener = Mock()
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        driver.write_listener.assert_not_called()
        requests = len(server.web_requests)
        driver.release({})
        advance(plugin.SETTLE_S+60)
        assert not server.writes and driver.limits_held is False and len(server.web_requests) == requests


def test_a_web_interface_that_cannot_be_reached_counts_as_a_lost_connection():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.connection.web.url = 'http://127.0.0.1:1/'
        with pytest.raises(OSError) as failure:
            driver.release({})
        # Nothing was sent, so the block is still known.
        assert connection_lost(failure.value) and driver.sent[LOWEST] == 95


@pytest.mark.parametrize('limit', ['WEB_TIMEOUT_S', 'WEB_DEADLINE_S'])
def test_a_web_interface_that_does_not_answer_is_given_up_in_time(limit):
    with controlled() as (driver, server, _), patch.object(plugin, limit, .05):
        server.faults['read'] = 'slow'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert connection_lost(failure.value) and not server.writes


def test_the_web_interface_of_another_inverter_is_never_written_to():
    with controlled() as (driver, server, _), ingeteam({LOWEST: 30, RESUME: 33}) as (_, other):
        driver.connection.web.url = f'http://127.0.0.1:{other.web.server_address[1]}/inverter/holding/'
        assert reason(driver.apply, HOLD, {}) == 'device_identity'
        assert not other.writes and driver.limits_held is False


@pytest.mark.parametrize('fault', ['lost', 'late', 'partial'])
@pytest.mark.parametrize('waited', [0, plugin.SETTLE_S+60])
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
        assert dict(other.held_settings) == OWN and server.holdings[CURRENT] == 60
        other = restarted(other, server)
        other.release({})
        advance(plugin.SETTLE_S+60, driver=other)
        assert own(server) == OWN and other.limits_held is False


@pytest.mark.parametrize('command', [None, HOLD])
def test_after_a_restart_another_inverter_gets_nothing_and_the_mark_stays(command):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.writes.clear()
        with ingeteam({LOWEST: 30, RESUME: 33}) as (_, other):
            driver = restarted(driver, server)
            address, driver.connection.web.url = (
                driver.connection.web.url, f'http://127.0.0.1:{other.web.server_address[1]}/inverter/holding/')
            call = driver.release if command is None else partial(driver.apply, command)
            assert reason(call, {}) == 'device_identity'
            assert not other.writes and driver.limits_held is True
        driver.connection.web.url = address
        server.old = True
        driver = restarted(driver, server)
        assert reason(driver.release, {}) == 'read_only_device' and not server.writes and driver.limits_held is True


def test_a_value_from_before_a_restart_that_is_shown_late_is_still_known():
    with controlled() as (driver, server, advance):
        advance(10, KEEP)
        server.ignored, server.fixed = {(CURRENT, 60)}, {CURRENT: 7}
        other = restarted(driver, server)
        other.release({})
        server.fixed = {}
        advance(plugin.SETTLE_S, driver=other)
        server.ignored = set()
        advance(3*plugin.SETTLE_S, driver=other)
        assert own(server) == OWN and other.limits_held is False


@pytest.mark.parametrize('held', [
    None, {}, {**OWN, 'max_charge_current': 0}, {**OWN, 'lowest_soc': 101}, {**OWN, 'discharge_resume_soc': 19}])
def test_a_mark_without_usable_settings_makes_no_setting_the_users_own(held):
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.limits_held, driver.held_settings = held and True, held or {}
        other = restarted(driver, server)
        for call in (lambda: other.apply(FREE, {}), lambda: other.release({})):
            assert reason(call) == 'battery_settings_invalid'
        assert len(server.writes) == 2 and other.limits_held is driver.limits_held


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
        advance(plugin.SETTLE_S+60, FREE)
        assert driver.limits_held is False
        server.fixed = {LOWEST: 24}
        advance(plugin.SETTINGS_MAX_AGE_S, FREE)
        advance(10, HOLD)
        assert driver.held_settings['lowest_soc'] == 24


def noted(driver):
    return [notice['details']['reason'] for notice in driver.telemetry_status]


def test_a_return_without_effect_is_repeated_and_then_reported():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = {(LOWEST, 20)}
        driver.release({})
        advance(plugin.REPEATS*plugin.SETTLE_S)
        assert noted(driver) == []
        advance(plugin.LATE_S+3600, step=60)
        # The user may have set the value that is shown: it is not written over again and again.
        assert server.writes.count((LOWEST, 20)) == 1+plugin.REPEATS and driver.limits_held
        assert noted(driver) == ['settings_unconfirmed']
        # Set by the user meanwhile.
        server.fixed = {LOWEST: 22}
        advance(plugin.SETTLE_S+60)
        assert noted(driver) == [] and driver.limits_held is False


def test_settings_that_cannot_be_read_after_the_return_are_reported_after_half_an_hour():
    with controlled() as (driver, server, advance):
        advance(3600, HOLD)
        server.errors[MODE] = 4
        advance(120)
        # A short failure during a long block is none of it.
        assert noted(driver) == []
        server.errors.clear()
        driver.release({})
        server.errors[MODE] = 4
        advance(1700)
        assert noted(driver) == [] and driver.read_diagnostics['failure'] is None
        advance(200)
        assert noted(driver) == ['settings_unconfirmed'] and driver.limits_held
        # Read again, but still the former value: that confirms nothing.
        server.errors.clear()
        for address, word in (LOWEST, 95), (LOWEST, 0xFFFF), (CURRENT, 67):
            server.fixed = {address: word}
            advance(plugin.SETTLE_S+60)
            assert noted(driver) == ['settings_unconfirmed']
        server.fixed = {}
        advance(2*plugin.SETTLE_S)
        assert noted(driver) == [] and driver.limits_held is False


@pytest.mark.parametrize('restart', [False, True])
def test_after_a_confirmed_return_a_value_used_before_may_be_the_users(restart):
    with controlled(house=0) as (driver, server, advance):
        advance(10, KEEP)
        if restart:
            driver = restarted(driver, server)
        driver.release({})
        advance(plugin.SETTLE_S+60, driver=driver)
        advance(10, HOLD, driver)
        server.fixed = {CURRENT: 1}
        advance(2*plugin.SETTLE_S, HOLD, driver)
        assert [value for register, value in server.writes if register == CURRENT] == [1, 60]


@pytest.mark.parametrize('first, second, given_up, wanted', [
    (HOLD, FREE, (LOWEST, 95), (LOWEST, 20)), (HOLD, None, (LOWEST, 95), (LOWEST, 20)),
    (FREE, KEEP, (LOWEST, 20), (CURRENT, 1)), (FREE, FREE, (LOWEST, 20), (LOWEST, 20))])
def test_a_new_command_is_repeated_although_the_one_before_it_was_given_up(first, second, given_up, wanted):
    with controlled(house=0) as (driver, server, advance):
        server.ignored = {given_up}
        advance(10, HOLD)
        advance((plugin.REPEATS+2)*plugin.SETTLE_S, first)
        advance(10, HOLD)
        server.ignored = {wanted}
        if second is None:
            driver.release({})
        advance(10, second)
        server.ignored = set()
        server.fixed = {wanted[0]: {LOWEST: 95, CURRENT: 60}[wanted[0]]}
        written = len(server.writes)
        advance(plugin.SETTLE_S+60, second)
        assert server.writes[written:] == [wanted]


def test_a_block_that_is_not_carried_out_is_repeated_a_few_times_and_then_rarely():
    with controlled(house=0) as (driver, server, advance):
        server.ignored = {(LOWEST, 95)}
        advance(3600, HOLD)
        assert server.writes == BLOCK+[(LOWEST, 95)]*plugin.REPEATS
        advance(plugin.LATE_S, HOLD, step=60)
        assert len(server.writes) == 3+plugin.REPEATS


def test_a_repetition_that_gets_no_answer_is_made_up_for():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        server.ignored = {(LOWEST, 20)}
        driver.release({})
        advance(plugin.SETTLE_S-5)
        server.faults['write'] = 503
        advance(60)
        server.faults.clear()
        server.ignored = set()
        advance(2*plugin.SETTLE_S+60)
        assert own(server) == OWN and driver.limits_held is False


@pytest.mark.parametrize('site, delay, follows, command', [
    ({'house': 200}, 0, False, HOLD), ({'house': 4000}, 70, True, HOLD), ({'house': 4000, 'soc': 97}, 0, True, HOLD),
    ({'house': 4000, 'holdings': {OPTIONS: 1 << 14}}, 0, False, HOLD), ({'solar': 1300}, 0, False, KEEP),
    ({'solar': 4000, 'holdings': {CURRENT: 20}}, 0, False, HOLD)])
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
