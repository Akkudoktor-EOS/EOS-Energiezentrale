"""sonnenBatterie: measurements, reserve, setpoints and their return over a local emulator of the JSON API v2."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import sonnen_http_v2 as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings
from custom_components.eos_energiezentrale.energy.plugins._transport.kept_settings import EFFECT_S, REPEATS
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, connection_lost, pauses_control,
)
from custom_components.eos_energiezentrale.energy.sdk.power_supply import supply_view

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.sonnen import TOKEN, control, driver_for, sonnen

FREE, HOLD = BatteryCommand('limits', 4600, 4600), BatteryCommand('block_discharge', 4600)
REST, CHARGE = BatteryCommand('limits'), BatteryCommand('grid_charge', 3000)
STOP = ('setpoint', 0)
CONTROL = {'remote_control': True, 'api_token': TOKEN}
SETTLE_S = plugin.BackupReserve.SETTLE_S


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(**options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]), \
            sonnen(**{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds, command=None, step=5, driver=driver):
            """Control cycles: read, then the command."""
            for _ in range(0, seconds, step):
                now[0] += step
                server.tick(step)
                driver.read({}, NOW)
                if command is not None:
                    driver.apply(command, {})
        yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def restarted(driver, server):
    """The driver after a restart of Home Assistant, with the mark control has kept."""
    other = driver_for(server, remote_control=True, grid_charge_supported=True, api_token=TOKEN)
    other.limits_held, other.held_settings = driver.limits_held, driver.held_settings
    return other


def reason(call, *args):
    with pytest.raises(plugin.SonnenError) as caught:
        call(*args)
    return caught.value.reason


# Reading

@pytest.mark.parametrize('site,battery,expected', [
    ({'solar': 3000, 'house': 500}, (2500, 0), {'inverter_ac': -2500, 'solar': 3000, 'grid': 0, 'house_total': 500}),
    ({'solar': 0, 'house': 1700}, (0, 1700), {'inverter_ac': 1700, 'solar': 0, 'grid': 0, 'house_total': 1700}),
    ({'solar': 0, 'house': 6000}, (0, 4600), {'inverter_ac': 4600, 'solar': 0, 'grid': 1400, 'house_total': 6000}),
    ({'solar': 9000, 'house': 400}, (4600, 0),
     {'inverter_ac': -4600, 'solar': 9000, 'grid': -4000, 'house_total': 400}),
])
def test_values_have_canonical_signs_and_need_no_token(site, battery, expected):
    with sonnen(**site) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, *battery) and watts(value) == expected
        assert value.soc_sample == NOW and value.power_supply.mode == 'grid'
        assert server.requests == [('GET', 'status')] and not driver._source_problems


def test_without_the_meter_only_the_battery_is_reported():
    with sonnen(grid=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'inverter_ac'}


@contextmanager
def supplied():
    """``look`` at a word after some seconds: whether the control pauses, and the state of the grid it knows."""
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha, clock = Mock(), [0]
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # A reading passes the site and its checks on the way to control.
        config.battery = site = DeviceSite(None, [{
            'id': 'storage', 'name': 'Storage', 'kind': 'battery', 'plugin': 'sonnen_http_v2', 'grid_source': True,
            'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 3000, 'parameters': {'host': '192.0.2.4'}}])
        site.devices = site.batteries = [(site.devices[0][0], driver)]
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()

        def look(word, seconds=60):
            clock[0] += seconds
            now = NOW + timedelta(seconds=clock[0])
            server.status_changes['SystemStatus'] = word
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, clock[0])
            return app.backup_paused, supply_view(app.power_supply, now)['state']
        yield look, server


def test_control_pauses_until_the_device_reports_grid_operation_again():
    with supplied() as (look, _):
        assert [look(word) for word in (None, 'made-up', 'OnGrid', 'OffGrid', None, ['OnGrid'], 'OnGrid')] == [
            *[(False, 'unsupported')]*2, (False, 'grid'), *[(True, 'backup')]*2, (True, 'unknown'), (False, 'grid')]


@pytest.mark.parametrize('word', [None, 'made-up', {}])
def test_an_unknown_word_bridges_two_minutes_and_ends_no_pause(word):
    with supplied() as (look, _):
        look('OnGrid')
        assert [look(word, seconds) for seconds in (60, 55, 5, 60)] == [*[(False, 'grid')]*2, *[(True, 'unknown')]*2]
        assert look('OnGrid') == (False, 'grid')


@pytest.mark.parametrize('word, seen', [('OffGrid', (True, 'backup')), ('OnGrid', (False, 'grid'))])
def test_the_word_about_the_grid_arrives_although_the_battery_values_are_missing(word, seen):
    with supplied() as (look, server):
        look('OnGrid')
        server.status_changes['USOC'] = None
        assert look(word, 5) == seen


def test_an_answer_without_battery_values_is_reported_as_such_during_backup_as_well():
    with sonnen() as (driver, server):
        server.status_changes.update(USOC=None, SystemStatus='OffGrid')
        for seconds in 5, 60:
            assert driver.read({}, NOW + timedelta(seconds=seconds)).power_supply.mode == 'backup'
        assert [row['code'] for row in driver.telemetry_status] == ['plugin_read_failed']


def test_an_old_answer_tells_nothing_about_the_grid():
    with controlled() as (driver, server, advance):
        server.frozen, server.status_changes['SystemStatus'] = 'made-up', 'OffGrid'
        advance(plugin.STALE_S)
        with patch.object(plugin, 'monotonic', return_value=2000), pytest.raises(plugin.SonnenReadError):
            driver.read({}, NOW + timedelta(seconds=65))


@pytest.mark.parametrize('house,charging,discharging,known', [
    (2000, False, True, True), (2000, None, None, True), (2000, False, False, False), (2000, True, True, False),
    (200, False, False, True)])
def test_a_battery_power_whose_direction_the_device_does_not_confirm_is_unknown(house, charging, discharging, known):
    with sonnen(house=house) as (driver, server):
        server.status_changes.update(BatteryCharging=charging, BatteryDischarging=discharging)
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == ((0, house) if known else (None, None))


def test_the_battery_power_of_a_hybrid_that_reports_its_pv_power_as_well_is_unknown():
    with sonnen(solar=3000, house=200, strings=400) as (driver, server):
        server.battery = 1000  # Output 2000 W although the battery charges.
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, None, None)
        assert driver._source_problems['battery_charge']['reason'] == 'sign_conflict'
        assert watts(value)['inverter_ac'] == 2000


@pytest.mark.parametrize('fault', [503, 'broken', 'zeros', 'lost', 429])
def test_a_failed_or_empty_answer_is_a_short_read_failure(fault):
    with sonnen() as (driver, server):
        server.faults['status'] = fault
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        server.faults.clear()
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('fault, shown_after', [(503, 30), (429, 30), (404, 0), ('broken', 0)])
def test_a_failure_that_soon_passes_is_no_notice(fault, shown_after):
    with sonnen() as (driver, server):
        server.faults['status'] = fault
        shown = []
        for seconds in 0, 25, 30:
            with pytest.raises(plugin.SonnenError):
                driver.read({}, NOW + timedelta(seconds=seconds))
            shown.append(bool(driver.telemetry_status))
        assert shown == [seconds >= shown_after for seconds in (0, 25, 30)]


@pytest.mark.parametrize('limit', ['TIMEOUT_S', 'DEADLINE_S'])
def test_a_device_that_does_not_answer_is_given_up_in_time(limit):
    with sonnen() as (driver, server), patch.object(plugin, limit, .05):
        server.faults['status'] = 'silent'
        with pytest.raises(DeviceReadError) as caught:
            driver.read({}, NOW)
        assert connection_lost(caught.value)


@pytest.mark.parametrize('field, value', [('USOC', None), ('USOC', 101), ('USOC', -1), ('Pac_total_W', None)])
def test_an_answer_without_battery_values_is_a_read_failure(field, value):
    with sonnen() as (driver, server):
        server.status_changes[field] = value
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)


def test_missing_meter_values_leave_the_battery_readable():
    with sonnen() as (driver, server):
        server.status_changes.update(dict.fromkeys(('Production_W', 'Consumption_W', 'GridFeedIn_W')))
        value = driver.read({}, NOW)
        assert value.discharge == 1000
        assert watts(value) == {'inverter_ac': 1000, 'solar': None, 'grid': None, 'house_total': None}


def test_a_device_without_the_interface_is_named():
    with sonnen() as (driver, server):
        server.faults['status'] = 404
        with pytest.raises(plugin.SonnenError) as caught:
            driver.read({}, NOW)
        assert caught.value.reason == 'device_identity' and not brief_device_failure(caught.value)


def test_a_repeated_old_answer_is_no_measurement():
    with controlled() as (driver, server, advance):
        server.frozen = '2026-12-31 11:00:00'
        advance(plugin.STALE_S)
        with pytest.raises(DeviceReadError):
            advance(5)
        server.frozen = None
        advance(5)


def test_an_answer_the_device_repeats_is_as_old_as_the_first_one():
    with controlled() as (driver, server, advance):
        server.frozen = '2026-12-31 11:00:00'
        advance(45)
        value, first = driver.read({}, NOW), NOW - timedelta(seconds=40)
        assert {value.soc_sample, value.power_supply.sample, value.measurements['grid'].sample} == {first}
        advance(10)
        assert driver.read({}, NOW).measurements['grid'].value is None  # Too old for the control.


@pytest.mark.parametrize('site, changes, meter', [
    ({'house': 6000}, {}, True), ({'solar': 9000, 'house': 400}, {}, True),
    # Nothing flows, no value, or powers that do not fit together: that may be a device without a meter.
    ({'house': 1000}, {}, None), ({'house': 6000}, {'GridFeedIn_W': None}, None),
    ({'house': 6000}, {'Consumption_W': 1000}, None)])
def test_the_setup_learns_of_a_grid_meter_only_from_powers_that_fit_together(site, changes, meter):
    with sonnen(**site) as (driver, server):
        server.status_changes.update(changes)
        assert driver.nameplate() == plugin.BatteryNameplate(grid_meter=meter)
        assert server.requests == [('GET', 'status')]


# Configuration

@pytest.mark.parametrize('params,field', [
    ({'host': 'http://192.0.2.1'}, 'host'), ({'port': 0}, 'port'), ({'port': 80.5}, 'port'),
    ({'remote_control': True}, 'api_token'), ({'api_token': 'with\nbreak'}, 'api_token'),
    *(({**CONTROL, 'battery_charge_power': value}, 'battery_charge_power') for value in (None, 0, 'much', 100001)),
    ({**CONTROL, 'battery_charge_power': 3300}, 'battery_discharge_power')])
def test_a_wrong_setting_is_named(params, field):
    with pytest.raises(PluginParameterError) as caught:
        BATTERY_DRIVERS['sonnen_http_v2'](None, {'host': '192.0.2.1', **params})
    assert caught.value.parameter == field


def test_control_is_off_by_default():
    driver = BATTERY_DRIVERS['sonnen_http_v2'](None, {'host': '192.0.2.1'})
    assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))


def test_the_token_is_in_no_error_log_identity_or_diagnosis(caplog):
    caplog.set_level(logging.DEBUG)
    with controlled() as (driver, server, advance):
        for fault in (401, 503, 'broken', 'lost'):
            server.faults['configurations'] = fault
            with pytest.raises(plugin.SonnenError) as caught:
                driver._settings(plugin.inf)
            assert TOKEN not in repr(caught.value)+repr(caught.value.__cause__)+repr(caught.value.__dict__)
        with pytest.raises(plugin.SonnenError):
            driver.apply(HOLD, {})
        assert TOKEN not in caplog.text+driver.device_key+repr(driver.telemetry_status)


def test_the_same_device_is_recognized_however_its_address_is_written():
    keys = {BATTERY_DRIVERS['sonnen_http_v2'](None, {'host': host}).device_key for host in ('SB-1.local', 'sb-1.LOCAL')}
    assert keys == {'sonnen:sb-1.local:80'}


# Commands

def test_full_power_is_left_to_the_device_and_writes_nothing():
    with controlled() as (driver, server, advance):
        advance(60, FREE)
        assert not server.writes and driver.limits_held is False and server.battery == -1000
        assert server.requests.count(('GET', 'configurations')) <= 2


def test_a_blocked_discharge_fills_the_reserve_once_and_pv_still_charges():
    with controlled() as (driver, server, advance):
        advance(300, HOLD)
        # The first setpoint only shows whether the device takes commands.
        assert server.writes == [STOP, ('reserve', 100)] and server.battery == 0
        assert driver.limits_held is True and dict(driver.held_settings) == {'backup_reserve': 5}
        server.solar = 3000
        advance(2*plugin.REFILL_S, HOLD)
        assert server.battery == 2000 and len(server.writes) == 2


def test_the_reserve_of_the_user_comes_back_and_the_mark_goes_once_it_is_shown():
    with controlled(reserve=20) as (driver, server, advance):
        advance(10, HOLD)
        assert sent(server, driver, FREE) == [('reserve', 20)]
        advance(SETTLE_S-5, FREE)
        assert driver.limits_held is True
        advance(5, FREE)
        assert driver.limits_held is False and server.writes == [('reserve', 20)]


@pytest.mark.parametrize('reserve,given_back', [(0, 0), (3, 5), (5, 5), (99, 99)])
def test_a_reserve_the_device_would_refuse_is_given_back_as_its_smallest(reserve, given_back):
    with controlled(reserve=reserve, soc=100) as (driver, server, advance):
        advance(5, HOLD)
        driver.release({})
        assert server.reserve == given_back


def test_rest_is_a_setpoint_that_is_repeated_and_leaves_the_reserve_alone():
    with controlled(solar=3000) as (driver, server, advance):
        advance(60, REST)
        assert server.battery == 0 and set(server.writes) == {STOP} and len(server.writes) == 6
        assert driver.limits_held is False


def test_without_repetitions_the_device_regulates_itself_again():
    with controlled() as (driver, server, advance):
        driver.apply(REST, {})
        assert server.battery == 0
        server.tick(30)
        assert server.battery == -1000


def test_a_grid_charge_is_repeated_follows_the_power_and_ends_at_once():
    with controlled() as (driver, server, advance):
        assert sent(server, driver, CHARGE) == [('setpoint', 3000)] and server.battery == 3000
        advance(60, CHARGE)
        assert set(server.writes) == {('setpoint', 3000)} and server.battery == 3000
        assert sent(server, driver, BatteryCommand('grid_charge', 1500)) == [('setpoint', 1500)]
        assert sent(server, driver, FREE) == [STOP]
        assert sent(server, driver, FREE) == []
        advance(30, FREE)
        assert not server.writes


def test_a_charge_that_could_not_be_ended_is_ended_with_the_next_command():
    with controlled() as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.faults['setpoint'] = 503
        with pytest.raises(plugin.SonnenError) as caught:
            driver.apply(FREE, {})
        assert connection_lost(caught.value)
        server.faults.clear()
        assert sent(server, driver, FREE) == [STOP] and server.battery == 0


@pytest.mark.parametrize('refused', [False, True])
def test_a_charge_whose_answer_is_lost_is_ended_all_the_same(refused):
    with controlled() as (driver, server, advance):
        driver.apply(REST, {})
        server.faults['setpoint'] = 'lost'
        with pytest.raises(plugin.SonnenError):
            driver.apply(CHARGE, {})
        assert server.battery == 3000
        server.faults.clear()
        if refused:  # A second start tells nothing about the first one.
            server.faults['setpoint'] = 400
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            server.faults.clear()
        assert sent(server, driver, FREE) == [STOP] and server.battery == 0


def test_a_release_returns_the_reserve_although_the_charge_could_not_be_ended():
    with controlled(reserve=20) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        server.faults['setpoint'] = 503
        assert reason(driver.release, {}) == 'connection_closed' and server.reserve == 20
        # It has not ended before the device says so, or the time of the setpoint is over.
        assert reason(driver.release, {}) == 'connection_closed'
        advance(plugin.CHARGE_ENDS_S)
        driver.release({})


def test_a_charge_that_may_go_on_keeps_the_next_command_unconfirmed():
    with controlled() as (driver, server, advance):
        advance(10, CHARGE)
        server.faults['setpoint'] = 400
        with pytest.raises(GridChargeUnavailable):
            advance(10, CHARGE)
        assert reason(driver.apply, FREE, {}) == 'rejected' and server.battery == 3000
        server.faults.clear()
        assert sent(server, driver, FREE) == [STOP]


def test_in_manual_mode_not_even_the_end_of_a_charge_is_written():
    with controlled(reserve=20) as (driver, server, advance):
        advance(10, HOLD)
        advance(10, CHARGE)
        server.mode = 1
        advance(15)
        server.writes.clear()
        assert reason(driver.release, {}) == 'automatic_mode_off' and server.writes == [('reserve', 20)]
        # There a setpoint does not run out: the release stays open until the battery has stopped charging.
        advance(20*plugin.CHARGE_ENDS_S)
        assert server.battery == 3000 and reason(driver.release, {}) == 'automatic_mode_off'
        server.status_changes['BatteryCharging'] = False
        advance(2*plugin.CHARGE_ENDS_S)
        assert reason(driver.release, {}) == 'automatic_mode_off'
        server.setpoint = None
        server.status_changes.clear()
        advance(plugin.CHARGE_ENDS_S-5)
        assert reason(driver.release, {}) == 'automatic_mode_off'
        advance(5)
        driver.release({})
        assert len(server.writes) == 1


def test_small_changes_of_a_charge_wait_for_its_repetition():
    with controlled() as (driver, server, advance):
        driver.apply(CHARGE, {})
        assert sent(server, driver, BatteryCommand('grid_charge', 3080)) == []
        advance(10, BatteryCommand('grid_charge', 3080))
        assert server.writes == [('setpoint', 3080)]
        # Less may be needed at once, to keep to the limit of the grid connection.
        assert sent(server, driver, BatteryCommand('grid_charge', 3070)) == [('setpoint', 3070)]


def test_a_charge_is_no_more_than_the_rated_power_and_a_tiny_one_means_rest():
    with controlled() as (driver, server, advance):
        assert sent(server, driver, BatteryCommand('grid_charge', 9000)) == [('setpoint', 4600)]
        advance(5, BatteryCommand('grid_charge', 50))
        assert server.battery == 0 and server.reserve == 5


def test_without_permission_a_planned_grid_charge_is_refused_so_that_control_can_hold_the_charge():
    with controlled(grid_charge_supported=False) as (driver, server, advance):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not driver.grid_charge_available and not server.writes
        advance(40, HOLD)
        assert server.battery == 0


@pytest.mark.parametrize('charge,discharge,house,solar,battery', [
    (4600, 2000, 1500, 0, -1500), (4600, 2000, 2500, 0, 0), (2000, 4600, 500, 2000, 1500), (2000, 4600, 500, 4000, 0),
    (0, 4600, 2000, 0, -2000), (0, 4600, 500, 3000, 0), (4600, 4600, 9000, 0, -4600), (4490, 4490, 4590, 0, 0),
    (4550, 4550, 9000, 0, -4600)])
def test_above_a_partial_limit_the_battery_rests(charge, discharge, house, solar, battery):
    with controlled(house=house, solar=solar) as (driver, server, advance):
        advance(20, BatteryCommand('limits', charge, discharge))
        assert server.battery == battery and driver.limits_held is False


def test_a_battery_that_charges_its_reserve_in_spite_of_a_limit_rests():
    with controlled(soc=3) as (driver, server, advance):
        server.refills = True
        advance(30, FREE)
        assert server.battery == 2000 and not server.writes
        advance(30, BatteryCommand('limits', 0, 4600))
        assert server.battery == 0


def test_rest_because_of_a_partial_limit_is_noted_once(caplog):
    with controlled(house=2500) as (driver, server, advance):
        advance(20, REST)
        assert 'rests_above_limit' not in caplog.text
        server.solar = 5000
        advance(60, BatteryCommand('limits', 0, 4600))
        assert 'rests_above_limit' not in caplog.text
        server.solar = 0
        advance(300, BatteryCommand('limits', 4600, 2000))
        assert caplog.text.count('rests_above_limit') == 1 and '2000 W discharging' in caplog.text


@pytest.mark.parametrize('params,command,house,battery', [
    # Its battery gives 3300 W, although its inverter could do more: that is no limit to rest for.
    ({'battery_discharge_power': 3300}, (3300, 3300), 4000, -4000),
    ({'battery_discharge_power': 9000}, (4600, 4600), 5000, -4600),
    ({'battery_charge_power': 3300}, (3300, 4600), -4000, 4000),
    ({}, (4600, 3300), 4000, 0), ({}, (3300, 4600), -4000, 0)])
def test_a_limit_counts_against_the_power_the_storage_itself_has(params, command, house, battery):
    with controlled(params=params, house=max(0, house), solar=max(0, -house)) as (driver, server, advance):
        advance(30, BatteryCommand('limits', *command))
        assert server.battery == battery


def test_a_charge_is_no_more_than_the_storage_can_take():
    with controlled(params={'battery_charge_power': 2500}) as (driver, server, _):
        driver.apply(CHARGE, {})
        assert server.battery == 2500 and driver.power_limits({}) == (2500, 4600)


def test_a_full_battery_need_not_rest_to_take_no_more():
    with controlled(solar=3000, soc=100) as (driver, server, advance):
        advance(300, BatteryCommand('limits', 0, 4600))
        assert not server.writes


@pytest.mark.parametrize('before', [FREE, HOLD, REST, BatteryCommand('limits', 0, 4600)])
@pytest.mark.parametrize('delay', [0, 15, 40])
@pytest.mark.parametrize('limit', [4600, 3000])
def test_a_vehicle_gets_its_support_without_a_rest_in_between(before, delay, limit):
    """Control ends the support when more than 100 W come from the grid for 30 s."""
    support = BatteryCommand('limits', 0, limit, required_discharge_w=580)
    with controlled(house=300, solar=1100) as (driver, server, advance):
        imported = []
        for _ in range(3):
            advance(60, before)
            advance(delay, support)
            server.house = 1680
            advance(10, support)
            imported.append(server.battery == 0)
            server.house = 300
        # A battery at rest needs one attempt to end that.
        assert imported == [before not in (FREE, HOLD) and not delay, False, False]


def test_control_tells_which_support_a_vehicle_needs():
    with sonnen(remote_control=True) as (driver, _):
        regulation = SimpleNamespace(
            config=SimpleNamespace(battery=driver, daily={'battery_min_soc': 5, 'battery_max_soc': 100}),
            pv_support=SimpleNamespace(active=True, required_w=580), grid_target=lambda command, order: None)
        assert Controller.battery_dispatch(regulation, FREE, {}).required_discharge_w == 580


def test_some_time_after_a_support_a_charging_limit_counts_again():
    with controlled(house=300, solar=1100) as (driver, server, advance):
        advance(30, BatteryCommand('limits', 0, 4600, required_discharge_w=580))
        assert server.battery == 800
        advance(plugin.SUPPORT_S+5, BatteryCommand('limits', 0, 4600))
        assert server.battery == 0


def test_a_rest_is_commanded_before_the_house_needs_power():
    with controlled(house=500, solar=500) as (driver, server, _):
        assert sent(server, driver, REST) == [STOP]


def test_without_a_limit_the_rest_for_it_ends():
    with controlled(house=3000) as (driver, server, advance):
        advance(20, BatteryCommand('limits', 4600, 2000))
        assert server.battery == 0
        # As soon as the last setpoint has run out.
        advance(plugin.SETPOINT_S+5, FREE)
        assert server.battery == -3000


def test_an_idle_battery_does_not_discharge_after_a_support():
    with controlled(house=300, solar=1100) as (driver, server, advance):
        advance(30, BatteryCommand('limits', 0, 4600, required_discharge_w=580))
        server.solar = 0
        advance(10, REST)
        assert server.battery == 0 and driver.limits_held is False


def test_rest_because_of_a_limit_does_not_flap_with_the_house_load():
    with controlled(house=2500) as (driver, server, advance):
        partly = BatteryCommand('limits', 4600, 2000)
        for _ in range(3):
            server.house = 2500
            advance(5, partly)
            server.house = 1500
            advance(plugin.REST_MIN_S-5, partly)
            assert server.battery == 0
        advance(30, partly)
        assert server.battery == -1500


@pytest.mark.parametrize('missing', ['Production_W', 'Consumption_W'])
def test_without_the_house_power_a_partial_limit_means_rest(missing):
    with controlled() as (driver, server, advance):
        server.status_changes[missing] = None
        advance(5, FREE)
        assert not server.writes
        advance(5, BatteryCommand('limits', 4600, 2000))
        assert server.battery == 0


def test_alternating_plans_do_not_wear_the_stored_reserve():
    with controlled() as (driver, server, advance):
        for _ in range(12):
            advance(300, HOLD)
            assert server.battery == 0
            advance(300, FREE)
        # Two hours: blocked by a setpoint of 0 W for a while after each return.
        assert sum(kind == 'reserve' for kind, _ in server.writes) <= 2*7200/plugin.RESERVE_PAUSE_S


# In a group of storages

@contextmanager
def group(house, solar=0, socs=(60, 40), **params):
    """Two devices at one grid connection, as control commands them; for each the power of the other is a load."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]), \
            sonnen(soc=socs[0]) as (_, one), sonnen(soc=socs[1]) as (_, other):
        servers = one, other
        site = DeviceSite(None, [{'id': name, 'name': name, 'kind': 'battery', 'plugin': 'sonnen_http_v2',
                                  'grid_source': name == 'a', 'capacity_wh': 11000, 'charge_w': 4600,
                                  'discharge_w': 4600,
                                  'parameters': control(server, **params)} for name, server in zip('ab', servers)])
        power = {'house': house, 'solar': solar}

        def grid():
            return power['house']-power['solar']+one.battery+other.battery

        def advance(seconds, plan=None, meter=True):
            for _ in range(0, seconds, 5):
                now[0] += 5
                for server in servers:
                    server.clock += 5
                for this, that in [(one, other), (other, one)]*8:
                    this.solar, this.house, before = power['solar'], round(power['house']+that.battery), this.battery
                    this.follow()
                    if this.setpoint is None:
                        this.battery = round((this.battery+before)/2)
                if plan is not None:
                    demand = power['house']-power['solar'] if meter else None
                    site.apply(replace(plan, min_soc=5, max_soc=100, net_demand_w=demand), {})
        yield site, servers, power, advance, grid


BOTH = BatteryCommand('limits', 9200, 9200)


@pytest.mark.parametrize('house,solar', [
    (60, 0), (250, 0), (800, 0), (2000, 0), (5000, 0), (9000, 0), (12000, 0), (500, 1500), (500, 6000), (500, 9000),
    (500, 500)])
def test_a_group_covers_the_house_as_without_control(house, solar):
    with group(house, solar) as (_, servers, _, advance, grid):
        advance(60)
        alone = grid()
        advance(300, BOTH)
        assert grid() == pytest.approx(alone, abs=30)
        assert not one_of(servers, 'writes')


def one_of(servers, name):
    return [item for server in servers for item in getattr(server, name)]


def test_a_group_does_not_stand_still_when_the_sun_comes_and_goes():
    with group(800) as (_, servers, power, advance, grid):
        for moment in range(20):
            power['solar'] = moment % 2*3000
            advance(20, BOTH)
            assert abs(grid()) < 30
        assert not one_of(servers, 'writes')


@pytest.mark.parametrize('plan', [BatteryCommand('block_discharge', 9200), BatteryCommand('limits', 9200)])
def test_a_group_that_must_not_discharge_rests_only_while_the_house_needs_power(plan):
    with group(800) as (_, servers, power, advance, grid):
        advance(60, plan)
        assert grid() == 800
        power['solar'] = 3000
        advance(60, plan)
        assert abs(grid()) < 30
        power['solar'] = 0
        advance(20, plan)
        assert grid() == 800
        # Its share changes with every cloud: that would wear the stored reserve.
        assert {kind for kind, _ in one_of(servers, 'writes')} == {'setpoint'}


@pytest.mark.parametrize('solar', [0, 3000])
def test_an_idle_group_rests(solar):
    with group(800, solar) as (_, _, _, advance, grid):
        advance(60, BatteryCommand('limits'))
        assert grid() == 800-solar


def test_a_limit_on_the_discharge_of_a_group_counts_for_the_share_of_each_storage():
    limited = BatteryCommand('limits', 9200, 3000)
    # A few watts more than the limit are the usual deviation.
    with group(3060) as (_, _, power, advance, grid):
        advance(60, limited)
        assert abs(grid()) < 30
        power['house'] = 4000
        advance(60, limited)
        assert grid() == 4000
        # It does not flap with the load of the house.
        power['house'] = 2000
        advance(plugin.REST_MIN_S-10, limited)
        assert grid() == 2000
        advance(plugin.SETPOINT_S+20, limited)
        assert abs(grid()) < 30


def test_a_limit_on_the_charge_of_a_group_is_no_reason_to_rest():
    # A share does not tell of how much; at rest the PV power would be lost.
    with group(500, 6500) as (_, _, _, advance, grid):
        advance(60, BatteryCommand('limits', 2000, 9200))
        assert abs(grid()) < 30


def test_an_empty_storage_of_a_group_rests_while_the_other_one_discharges():
    with group(800, socs=(60, 5)) as (_, (one, other), _, advance, grid):
        other.reserve = 0
        advance(60, BOTH)
        assert (one.battery, other.battery) == (pytest.approx(-800, abs=30), 0) and abs(grid()) < 30


@pytest.mark.parametrize('plan,house,solar,expected', [
    (BatteryCommand('limits', 0, 9200), 800, 0, 0), (BatteryCommand('limits', 9200), 800, 0, 800),
    (BatteryCommand('limits', 9200), 800, 3000, 0), (BatteryCommand('limits', 0, 9200), 800, 3000, -2200)])
def test_without_a_grid_meter_each_storage_of_a_group_goes_by_its_own(plan, house, solar, expected):
    with group(house, solar) as (_, _, _, advance, grid):
        advance(60, plan, meter=False)
        assert grid() == pytest.approx(expected, abs=30)


@pytest.mark.parametrize('before', [BOTH, BatteryCommand('limits')])
def test_a_vehicle_gets_the_support_of_a_group(before):
    support = BatteryCommand('limits', 0, 9200, required_discharge_w=580)
    with group(300, 1100) as (_, _, power, advance, grid):
        imported = []
        for _ in range(3):
            advance(60, before)
            advance(5, support)
            power['house'] = 1680
            advance(5, support)
            imported.append(grid() > 100)
            power['house'] = 300
        assert imported == [before is not BOTH, False, False]


def test_a_storage_of_a_group_ends_its_grid_charge_before_the_others_discharge():
    shared = dict(min_soc=5, max_soc=100, net_demand_w=800)
    with controlled(house=800) as (driver, server, _):
        driver.power_limits({})
        driver.apply(replace(CHARGE, **shared), {})
        assert sent(server, driver, replace(REST, **shared)) == [STOP]


def test_a_tiny_share_of_a_grid_charge_means_rest():
    with controlled(house=800) as (driver, server, advance):
        driver.power_limits({})
        advance(20, BatteryCommand('grid_charge', 50, min_soc=5, max_soc=100, net_demand_w=800))
        assert server.battery == 0


def test_a_group_charges_from_pv_as_soon_as_the_last_rest_has_run_out():
    with group(800) as (_, servers, power, advance, grid):
        advance(20, BatteryCommand('block_discharge', 9200))
        for server in servers:
            server.writes.clear()
        power['solar'] = 3000
        advance(plugin.SETPOINT_S+5, BatteryCommand('block_discharge', 9200))
        assert abs(grid()) < 30 and not one_of(servers, 'writes')


def test_full_storages_of_a_group_need_no_rest():
    with group(800, 3000, socs=(100, 100)) as (_, servers, _, advance, _):
        advance(60, BOTH)
        assert not one_of(servers, 'writes')


def test_a_group_without_any_power_of_the_house_does_not_discharge_against_the_plan():
    with group(800) as (_, servers, _, advance, grid):
        for server in servers:
            server.status_changes['Consumption_W'] = None
        advance(60, BatteryCommand('block_discharge', 9200), meter=False)
        assert grid() == 800


def test_a_storage_without_a_share_of_a_grid_charge_does_not_discharge_into_the_others():
    with group(800, socs=(60, 100), grid_charge_supported=True) as (_, servers, _, advance, _):
        advance(60, BatteryCommand('grid_charge', 2000))
        assert [server.battery for server in servers] == [2000, 0]


def test_a_group_that_leaves_a_reserve_behind_gives_it_back():
    with group(800) as (site, (one, _), _, advance, grid):
        one.reserve = 100
        driver = site.batteries[0][1]
        driver.hold_limits(True, {'backup_reserve': 20})
        advance(60, BOTH)
        assert one.reserve == 20 and abs(grid()) < 30


# Return and restart

def test_a_release_after_a_restart_returns_the_remembered_reserve():
    with controlled(reserve=30) as (driver, server, advance):
        advance(5, HOLD)
        other = restarted(driver, server)
        server.writes.clear()
        other.release({})
        assert server.writes == [('reserve', 30)] and other.limits_held is True
        requests = len(server.requests)
        other.release({})
        assert len(server.requests) == requests
        advance(300, driver=other)
        assert other.limits_held is False and len(server.writes) == 1


def test_a_release_without_a_command_writes_nothing():
    with controlled() as (driver, server, _):
        driver.release({})
        assert not server.requests


def test_a_release_ends_a_charge_at_once():
    with controlled() as (driver, server, _):
        driver.apply(CHARGE, {})
        assert sent(server, driver, REST) == [STOP]
        driver.apply(CHARGE, {})
        server.writes.clear()
        driver.release({})
        assert server.writes == [STOP]


def test_a_charge_ends_although_the_reserve_cannot_be_given_back():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        server.writes.clear()
        server.faults['PUT'] = 503
        with pytest.raises(plugin.SonnenError):
            driver.apply(FREE, {})
        assert server.writes == [STOP]


@pytest.mark.parametrize('lag', [0, 8, 60, 290])
def test_a_late_display_never_makes_the_own_value_the_users(lag):
    with controlled(reserve=20) as (driver, server, advance):
        server.lag = lag
        for command in (HOLD, FREE, HOLD, FREE):
            advance(15, command)
        driver.release({})
        for _ in range(0, 700, 5):
            advance(5)
            assert driver.limits_held or server.shown_reserve() == 20
        assert server.reserve == 20 and driver.limits_held is False


def test_the_mark_stays_as_long_as_the_device_shows_a_full_reserve():
    with controlled(reserve=20) as (driver, server, advance):
        advance(10, HOLD)
        server.lag = SETTLE_S+60
        advance(SETTLE_S+50, FREE)
        assert driver.limits_held is True
        advance(2*SETTLE_S, FREE)
        assert driver.limits_held is False and server.reserve == 20


@pytest.mark.parametrize('command', [FREE, None])
def test_a_return_that_is_acknowledged_without_effect_is_repeated_and_the_battery_discharges_again(command):
    with controlled(reserve=20) as (driver, server, advance):
        advance(40, HOLD)
        server.ignored = {20}
        driver.release({})
        advance(60, command)
        assert server.battery == 0
        server.ignored = set()
        advance(SETTLE_S, command)
        assert not driver.telemetry_status
        advance(SETTLE_S+60, command)
        assert server.battery == -1000 and driver.limits_held is False


def test_a_reserve_the_user_sets_after_the_return_stays():
    with controlled(reserve=20) as (driver, server, advance):
        advance(10, HOLD)
        driver.release({})
        server.reserve = 40
        advance(SETTLE_S+60)
        assert server.reserve == 40 and driver.limits_held is False and not driver.telemetry_status


@pytest.mark.parametrize('held,ignored', [(FREE, 20), (None, 20), (HOLD, 100)])
def test_a_reserve_that_is_never_carried_out_is_reported_and_rarely_written(held, ignored):
    with controlled(reserve=20, house=200) as (driver, server, advance):
        if ignored == 20:
            advance(10, HOLD)
            driver.release({})
            server.reserve, server.shown = 100, []
        server.ignored = {ignored}
        # The first fill of the reserve is no repetition.
        repeats = REPEATS+(ignored == 100)
        server.writes.clear()
        advance(3600, held)
        assert server.writes.count(('reserve', ignored)) == repeats
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed'
        advance(6*3600, held, step=60)
        # Once given back, a full reserve may also be the user's by now: it is not written over again and again.
        assert server.writes.count(('reserve', ignored)) == repeats+(ignored == 100)
        assert driver.limits_held is True and driver.held_settings['backup_reserve'] == 20
        server.ignored = set()
        advance(6*3600+600, held, step=60)
        assert bool(driver.telemetry_status) is (ignored != 100) and server.reserve == 100


def test_a_write_without_an_answer_is_counted_and_a_refused_one_is_not():
    with controlled() as (driver, server, _):
        counted = []
        driver.write_listener = lambda setting, value: counted.append((setting, value))
        driver.apply(REST, {})
        for path, command in (('PUT', HOLD), ('setpoint', CHARGE)):
            for fault in (400, 'lost'):
                server.faults[path] = fault
                with pytest.raises(plugin.SonnenError if path == 'PUT' or fault == 'lost' else GridChargeUnavailable):
                    driver.apply(command, {})
                driver.retry_at = 0
            server.faults.clear()
        assert counted == [('battery_setpoint', 0), ('backup_reserve', 100), ('battery_setpoint', 3000)]


@pytest.mark.parametrize('fault', ['lost', 'failed', 503])
def test_a_missing_answer_to_the_reserve_is_retried_and_the_value_still_returned(fault):
    with controlled(reserve=20) as (driver, server, advance):
        driver.apply(REST, {})
        server.faults['PUT'] = fault
        with pytest.raises(plugin.SonnenError) as caught:
            driver.apply(HOLD, {})
        assert connection_lost(caught.value) and driver.limits_held is True
        server.faults.clear()
        assert sent(server, driver, HOLD) == [('reserve', 100)]
        server.faults['PUT'] = fault
        with pytest.raises(plugin.SonnenError):
            driver.release({})
        server.faults.clear()
        driver.release({})
        assert server.reserve == 20


@pytest.mark.parametrize('fault', ['lost', 'failed', 'differs'])
def test_a_reserve_that_may_have_been_filled_is_given_back(fault):
    with controlled(reserve=20) as (driver, server, _):
        server.faults['PUT'] = fault
        with pytest.raises(plugin.SonnenError):
            driver.apply(HOLD, {})
        assert server.reserve == 100
        server.faults.clear()
        driver.release({})
        assert server.reserve == 20


def test_a_refused_reserve_is_sent_again_with_every_command():
    with controlled(reserve=20) as (driver, server, _):
        server.faults['PUT'] = 400
        for _ in range(REPEATS+2):
            assert reason(driver.apply, HOLD, {}) == 'rejected'
        server.faults.clear()
        driver.apply(HOLD, {})
        assert server.reserve == 100


@pytest.mark.parametrize('command', [FREE, REST, CHARGE, None])
def test_after_a_restart_the_reserve_is_given_back_whatever_the_device_shows(command):
    with controlled(reserve=20) as (driver, server, advance):
        server.lag = 10**6
        advance(10, HOLD)
        assert (server.reserve, server.shown_reserve()) == (100, 20)
        driver = restarted(driver, server)
        driver.release({}) if command is None else driver.apply(command, {})
        assert server.reserve == 20


def test_an_unreadable_mark_never_makes_a_full_reserve_the_users():
    with controlled() as (driver, server, advance):
        driver.limits_held = None
        server.reserve = 100
        assert reason(driver.apply, FREE, {}) == 'backup_reserve_full'
        assert reason(driver.release, {}) == 'backup_reserve_full'
        assert driver.limits_held is None and not server.writes
        server.reserve = 15
        advance(5)
        driver.release({})
        assert driver.limits_held is False and server.reserve == 15


# States in which the battery is not commanded

@pytest.mark.parametrize('command', [HOLD, FREE, REST, CHARGE])
def test_a_full_reserve_of_the_user_is_reported_instead_of_guessed(command):
    with controlled(reserve=100) as (driver, server, advance):
        assert reason(driver.apply, command, {}) == 'backup_reserve_full' and not server.writes
        # Corrected by the user, who takes over control again at once.
        server.reserve = 20
        advance(5, command)
        driver.release({})
        assert server.reserve == 20


@pytest.mark.parametrize('mode', [1, 4, 6])
@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
def test_outside_the_automatic_modes_nothing_is_written(mode, command):
    with controlled(mode=mode) as (driver, server, _):
        assert reason(driver.apply, command, {}) == 'automatic_mode_off' and not server.writes


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
def test_a_missing_operating_mode_is_a_short_read_failure(command):
    with controlled() as (driver, server, advance):
        advance(5, FREE)
        server.status_changes['OperatingMode'] = None
        with pytest.raises(DeviceReadError) as caught:
            advance(5, command)
        assert brief_device_failure(caught.value) and not server.writes


@pytest.mark.parametrize('mode,house,noted', [(1, 1000, True), (2, 1000, False), (1, 0, True)])
def test_a_battery_that_goes_on_charging_in_manual_mode_is_noted_once_also_after_a_restart(mode, house, noted, caplog):
    with controlled(house=house) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.mode = mode
        after = restarted(driver, server)
        advance(300, driver=after)
        assert caplog.text.count('charges_in_manual_mode') == noted
        assert not noted or '3000 W' in caplog.text


@pytest.mark.parametrize('solar,may_control,seconds,noted', [
    (0, True, 100, 0), (0, True, 200, 1), (5000, True, 300, 0), (0, False, 300, 0)])
def test_only_a_lasting_charge_from_the_grid_is_noted_in_manual_mode(solar, may_control, seconds, noted, caplog):
    with controlled(solar=solar, mode=1) as (driver, server, advance):
        server.stuck = 3000
        advance(seconds, driver=driver if may_control else driver_for(server))
        assert caplog.text.count('charges_in_manual_mode') == noted


@pytest.mark.parametrize('mode', [2, 10, 11])
def test_every_automatic_mode_can_be_controlled(mode):
    with controlled(mode=mode) as (driver, server, _):
        driver.apply(CHARGE, {})
        assert server.battery == 3000


def test_a_mode_changed_during_an_own_charge_is_noticed():
    with controlled() as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.mode = 1
        with pytest.raises(plugin.SonnenError) as caught:
            advance(5, CHARGE)
        assert caught.value.reason == 'automatic_mode_off'


@pytest.mark.parametrize('command', [HOLD, REST, CHARGE])
def test_a_device_of_the_virtual_power_plant_keeps_its_reserve(command):
    with controlled() as (driver, server, _):
        server.vpp = True
        assert reason(driver.apply, command, {}) == 'read_only_device'
        assert not server.writes and driver.limits_held is False


def test_a_device_that_joins_the_virtual_power_plant_later_keeps_its_reserve_as_well():
    with controlled() as (driver, server, advance):
        advance(10, HOLD)
        driver.release({})
        advance(plugin.RESERVE_PAUSE_S+60)
        server.vpp = True
        server.writes.clear()
        assert reason(driver.apply, HOLD, {}) == 'read_only_device'
        assert not server.writes and driver.limits_held is False


@pytest.mark.parametrize('closed', ['write', 'token'])
def test_missing_access_is_named(closed):
    with controlled() as (driver, server, _):
        if closed == 'write':
            server.write_access = False
        else:
            server.faults['configurations'] = 401
        with pytest.raises(plugin.SonnenError) as caught:
            driver.apply(HOLD, {})
        assert caught.value.reason == 'access_denied' and not brief_device_failure(caught.value) and not server.writes


def test_a_wrong_token_is_named_and_leaves_the_measurements_alone():
    with sonnen() as (_, server):
        driver = driver_for(server, remote_control=True, api_token='another-token')
        assert driver.read({}, NOW).soc == 50
        assert reason(driver.apply, FREE, {}) == 'access_denied' and not server.writes


def test_a_hybrid_is_recognized_in_daylight_and_not_controlled():
    with controlled(solar=2000, strings=420) as (driver, server, _):
        assert reason(driver.apply, REST, {}) == 'read_only_device' and not server.writes


def test_the_question_for_pv_strings_ends_with_its_answer_and_its_failure_does_no_harm():
    with controlled(solar=2000) as (driver, server, advance):
        server.faults['inverter'] = 500
        advance(5, FREE)
        server.faults.clear()
        volts, server.strings = server.strings, None  # An answer without one.
        advance(plugin.SETTINGS_MAX_AGE_S+5, FREE)
        assert driver.hybrid is None and server.requests.count(('GET', 'inverter')) == 2
        server.strings = volts
        advance(300, FREE)
        assert driver.hybrid is False and server.requests.count(('GET', 'inverter')) == 3


def test_somebody_else_changing_the_filled_reserve_ends_control_and_keeps_the_new_value():
    with controlled() as (driver, server, advance):
        advance(SETTLE_S+10, HOLD)
        server.reserve = 40
        with pytest.raises(plugin.SonnenError) as caught:
            advance(70, HOLD)
        assert caught.value.reason == 'forcible_foreign'
        server.writes.clear()
        driver.release({})
        advance(5)
        assert not server.writes and server.reserve == 40 and driver.limits_held is False


def test_a_reserve_the_user_sets_before_the_device_has_filled_it_is_not_filled_again():
    with controlled(house=200) as (driver, server, advance):
        server.ignored = {100}
        advance(10, HOLD)
        server.reserve = 40
        server.writes.clear()
        with pytest.raises(plugin.SonnenError) as caught:
            advance(SETTLE_S+60, HOLD)
        assert caught.value.reason == 'forcible_foreign' and not server.writes
        assert driver.held_settings['backup_reserve'] == 40


@pytest.mark.parametrize('command', [None, FREE])
@pytest.mark.parametrize('restart', [False, True])
def test_a_reserve_somebody_else_has_set_is_not_written_over_by_the_return(restart, command):
    with controlled(reserve=20) as (driver, server, advance):
        advance(SETTLE_S+20, HOLD)
        server.requests.clear()
        while ('GET', 'configurations') not in server.requests:
            advance(5, HOLD)
        # Right after the plugin has read it.
        server.reserve = 40
        server.writes.clear()
        driver = restarted(driver, server) if restart else driver
        advance(1, step=1, driver=driver)
        if command is not None:
            advance(plugin.SETTINGS_MAX_AGE_S, driver=driver)
            assert reason(driver.apply, command, {}) == 'forcible_foreign'
        driver.release({})
        assert set(server.writes) <= {('reserve', 40)}
        advance(SETTLE_S+5, driver=driver)
        assert server.reserve == 40 and driver.limits_held is False
        advance(plugin.RESERVE_PAUSE_S, HOLD, driver=driver)
        assert dict(driver.held_settings) == {'backup_reserve': 40}


def test_a_hybrid_that_is_recognized_late_gets_its_reserve_back():
    with controlled(reserve=20, strings=420) as (driver, server, advance):
        advance(10, HOLD)
        server.solar = 3000
        advance(5)
        server.writes.clear()
        assert reason(driver.apply, FREE, {}) == 'read_only_device' and not server.writes
        driver.release({})
        assert server.writes == [('reserve', 20)]


@pytest.mark.parametrize('command', [HOLD, REST, CHARGE])
def test_a_hybrid_that_only_daylight_shows_gets_no_command(command):
    with controlled(strings=420) as (driver, server, advance):
        advance(10, FREE)
        server.solar = 3000
        advance(5)
        assert reason(driver.apply, command, {}) == 'read_only_device' and not server.writes


@pytest.mark.parametrize('state', plugin.FAULTS.items())
def test_a_device_with_a_fault_gets_no_new_command_but_its_reserve_back(state):
    with controlled(reserve=20) as (driver, server, advance):
        advance(10, HOLD)
        server.states.update([state])
        with pytest.raises(plugin.SonnenError) as caught:
            advance(plugin.SETTINGS_MAX_AGE_S+5, HOLD)
        assert caught.value.reason == 'storage_fault' and pauses_control(caught.value)
        # Only the word of the same part ends it.
        for server.states in ({}, None, {key: 'ready' for key in plugin.FAULTS if key != state[0]}, {state[0]: None}):
            advance(plugin.SETTINGS_MAX_AGE_S+5)
            assert reason(driver.apply, CHARGE, {}) == 'storage_fault'
        server.faults['latestdata'] = 503
        advance(plugin.SETTINGS_MAX_AGE_S+5)
        assert reason(driver.apply, CHARGE, {}) == 'storage_fault'
        driver.release({})
        assert server.reserve == 20
        server.faults.clear()
        server.states = {state[0]: 'ready'}
        advance(plugin.SETTINGS_MAX_AGE_S+5)
        driver.apply(CHARGE, {})


def test_a_fault_seen_only_right_before_the_reserve_is_filled_forbids_it():
    with controlled() as (driver, server, advance):
        advance(5, FREE)
        server.states = {'statebms': 'error'}
        advance(5)
        assert reason(driver.apply, HOLD, {}) == 'storage_fault' and server.reserve == 5


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_device_that_does_not_tell_its_state_any_more_gets_no_command_after_a_while(command):
    with controlled() as (driver, server, advance):
        server.states = {}
        advance(2*plugin.STATES_MAX_AGE_S, command, step=30)  # Not every version has them.
        server.states = {'statebms': 'ready'}
        advance(plugin.SETTINGS_MAX_AGE_S+5, command)
        server.states = {}
        advance(230, command)
        with pytest.raises(plugin.SonnenReadError) as caught:
            advance(plugin.SETTINGS_MAX_AGE_S+10, command)
        assert caught.value.reason == 'invalid_response'


@pytest.mark.parametrize('command', [HOLD, REST, CHARGE])
def test_backup_operation_seen_only_right_before_a_command_forbids_it(command):
    with controlled(reserve=20) as (driver, server, advance):
        advance(10, HOLD)
        driver.apply(CHARGE, {})
        server.writes.clear()
        server.status_changes['SystemStatus'] = 'OffGrid'
        driver.sampled_at -= plugin.SAMPLE_MAX_AGE_S
        with pytest.raises(DeviceReadError):
            driver.apply(command, {})
        # Neither a failure nor an unknown word ends that.
        server.faults['status'] = 503
        with pytest.raises(DeviceReadError):
            advance(5)
        with pytest.raises(DeviceReadError):
            driver.apply(command, {})
        server.faults.clear()
        server.status_changes['SystemStatus'] = 'made-up'
        advance(5)
        with pytest.raises(DeviceReadError):
            driver.apply(command, {})
        assert not server.writes
        driver.release({})
        assert server.writes == [STOP, ('reserve', 20)]


def test_reading_alone_never_fills_the_reserve_again():
    with controlled(reserve=20, house=200) as (driver, server, advance):
        server.ignored = {100}
        advance(10, HOLD)
        server.writes.clear()
        advance(2*SETTLE_S)
        assert not server.writes
        advance(5, HOLD)
        assert server.writes == [('reserve', 100)]


@pytest.mark.parametrize('house', [200, 1000])
def test_a_reserve_the_device_has_lost_is_filled_again(house):
    with controlled(house=house) as (driver, server, advance):
        advance(10, HOLD)
        server.reserve = 5
        advance(400, HOLD)
        assert server.reserve == 100 and driver.held_settings['backup_reserve'] == 5


# Effect

def test_a_battery_that_discharges_in_spite_of_its_reserve_is_reported():
    with controlled() as (driver, server, advance):
        server.obeys = False
        # The setpoint that asks whether the device takes commands blocks the discharge for 30 s.
        advance(30+EFFECT_S, HOLD)
        assert server.writes.count(('reserve', 100)) == 2
        with pytest.raises(plugin.SonnenError) as caught:
            advance(5, HOLD)
        assert caught.value.reason == 'readback_mismatch' and brief_device_failure(caught.value)


@pytest.mark.parametrize('before, command, power', [
    (BatteryCommand('grid_charge', 3000), BatteryCommand('grid_charge', 1500), 3000),
    (BatteryCommand('grid_charge', 500), BatteryCommand('grid_charge', 200), 500), (CHARGE, REST, 3000)])
def test_a_reduction_that_is_not_carried_out_is_reported(before, command, power):
    with controlled() as (driver, server, advance):
        advance(20, before)
        server.stuck = power
        advance(plugin.EFFECT_S, command)
        with pytest.raises(plugin.SonnenError) as caught:
            advance(10, command)
        assert caught.value.reason == 'readback_mismatch'


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
@pytest.mark.parametrize('before, command, start, end', [
    (CHARGE, BatteryCommand('grid_charge', 1000), 4600, 1000), (CHARGE, REST, 4600, 0), (FREE, REST, -4600, 0),
    (CHARGE, HOLD, 4600, 0), (FREE, HOLD, -4600, 0)])
def test_a_battery_that_comes_down_slowly_follows_the_command(before, command, start, end, caplog):
    with controlled() as (driver, server, advance):
        advance(20, before)
        for second in range(0, 600, 10):
            rest = max(end, abs(start) - 8*second)
            server.stuck = rest if start > 0 else -rest
            advance(10, command)
        assert abs(server.battery) == end and not caplog.text
        # The reserve goes on blocking the discharge, and is not filled once more.
        assert server.writes.count(('reserve', 100)) == (command is HOLD) and server.reserve == (
            100 if command is HOLD else 5)


@pytest.mark.parametrize('before, command, power', [
    (CHARGE, BatteryCommand('grid_charge', 1000), 3000), (CHARGE, REST, 3000), (FREE, REST, -3000),
    (FREE, HOLD, -3000)])
def test_a_battery_whose_power_only_goes_up_and_down_does_not_follow_the_command(before, command, power):
    with controlled() as (driver, server, advance):
        advance(20, before)
        begin = server.clock
        with pytest.raises(plugin.SonnenError) as caught:
            for turn in range(60):
                server.stuck = power + (200 if turn % 2 else -200)
                advance(10, command)
        assert caught.value.reason == 'readback_mismatch'
        assert server.clock-begin <= (EFFECT_S if command is HOLD else plugin.EFFECT_S)+20


def test_a_reserve_that_fills_with_a_power_that_goes_up_and_down_is_given_back_in_time(caplog):
    with controlled() as (driver, server, advance):
        advance(20, HOLD)
        for turn in range(plugin.REFILL_S//10 + 1):
            assert 'reserve_refills' not in caplog.text
            server.stuck = 2000 + (200 if turn % 2 else -200)
            advance(10, HOLD)
        assert 'reserve_refills' in caplog.text and server.reserve == 5


def test_a_charge_from_pv_or_in_manual_mode_that_slowly_ends_is_not_noted(caplog):
    for site, command in (({'house': 500, 'solar': 6000}, REST), ({'mode': 1}, None)):
        with controlled(**site) as (driver, server, advance):
            for second in range(0, 600, 10):
                server.stuck = max(0, 4600 - 8*second)
                advance(10, command)
    assert not caplog.text


@pytest.mark.parametrize('command', [REST, BatteryCommand('limits', 0, 4600), BatteryCommand('limits', 1000, 4600),
                                     BatteryCommand('grid_charge', 1000)])
def test_a_battery_that_pv_charges_in_spite_of_its_setpoint_is_noted_and_control_goes_on(command, caplog):
    with controlled(house=500, solar=3000) as (driver, server, advance):
        server.performance = True
        advance(plugin.EFFECT_S-10, command)
        assert 'pv_charges_on' not in caplog.text
        advance(500, command)
        assert server.battery == 2500 and caplog.text.count('pv_charges_on') == 1


@pytest.mark.parametrize('power', [3000, -3000])
def test_a_battery_that_charges_from_the_grid_or_discharges_in_spite_of_a_rest_is_reported(power):
    with controlled(house=500, solar=3000) as (driver, server, advance):
        advance(20, REST)
        server.stuck = power
        with pytest.raises(plugin.SonnenError) as caught:
            advance(plugin.EFFECT_S+10, REST)
        assert caught.value.reason == 'readback_mismatch'


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_moment_without_a_battery_power_does_not_start_the_wait_for_an_effect_again(command):
    with controlled(house=2500) as (driver, server, advance):
        server.stuck = -2500
        server.tick(0)
        with pytest.raises(OSError):
            for moment in range(40):
                server.status_changes['BatteryDischarging'] = bool(moment % 4)
                advance(5, command)
        assert moment*5 <= EFFECT_S+10


@pytest.mark.parametrize('watts, power', [(3000, 3350), (500, 620)])
def test_a_battery_that_charges_a_little_more_than_its_setpoint_follows_it(watts, power):
    with controlled() as (_, server, advance):
        server.stuck = power
        advance(300, BatteryCommand('grid_charge', watts))


def test_without_the_house_power_a_charge_during_a_block_is_no_refill(caplog):
    with controlled(solar=3000) as (_, server, advance):
        server.status_changes['Consumption_W'] = None
        advance(300, HOLD)
    assert 'reserve_refills' not in caplog.text


def test_a_setpoint_that_has_run_out_is_not_blamed_for_its_missing_effect():
    with controlled() as (driver, server, advance):
        advance(20, CHARGE)
        advance(95)  # The maker lets it run out after 30 s.
        assert server.battery == -1000
        advance(20, CHARGE)
        assert server.battery == 3000


@pytest.mark.parametrize('step', [3, 9, 11])
def test_a_setpoint_is_repeated_in_time_however_long_the_control_cycles_are(step):
    with controlled() as (driver, server, advance):
        ends = set()
        for _ in range(20):
            advance(step, REST, step=step)
            ends.add(server.setpoint_ends)
        ends = sorted(ends)
        assert max(later-former for former, later in zip(ends, ends[1:])) <= 11


@pytest.mark.parametrize('solar', [0, 1500])
def test_a_reserve_that_fills_from_the_grid_is_replaced_by_a_setpoint(solar, caplog):
    with controlled(solar=solar) as (driver, server, advance):
        server.refills = True
        advance(120, HOLD)
        assert server.reserve == 5 and server.battery == max(0, solar-1000) and 'reserve_refills' in caplog.text
        advance(1200, HOLD)
        assert server.battery == max(0, solar-1000) and server.writes.count(('reserve', 100)) == 1


def test_a_charge_without_effect_is_given_up_and_tried_again_later():
    with controlled() as (driver, server, advance):
        server.charges = False
        for attempt in range(plugin.ATTEMPTS):
            with pytest.raises(GridChargeUnavailable):
                advance(200, CHARGE)
            assert not driver.grid_charge_available
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            advance(plugin.RETRY_S, HOLD)
            assert driver.grid_charge_available is (attempt < plugin.ATTEMPTS-1)
        # The battery may only have been too cold.
        advance(plugin.LATE_RETRY_S, HOLD, step=60)
        server.charges = True
        advance(30, CHARGE)
        assert server.battery == 3000


def test_a_successful_charge_clears_the_failed_attempts():
    with controlled() as (driver, server, advance):
        for _ in range(plugin.ATTEMPTS):
            server.charges = False
            with pytest.raises(GridChargeUnavailable):
                advance(200, CHARGE)
            server.charges = True
            advance(plugin.RETRY_S, HOLD)
            advance(30, CHARGE)
        assert driver.grid_charge_available


def test_a_nearly_full_battery_need_not_charge():
    with controlled(soc=99) as (driver, server, advance):
        server.charges = False
        advance(300, CHARGE)
        # But it never discharges then.
        server.stuck = -500
        with pytest.raises(GridChargeUnavailable):
            advance(plugin.START_S+10, CHARGE)


@pytest.mark.parametrize('fault', [400, 500, 'failed'])
def test_a_refused_charge_keeps_control_on(fault):
    with controlled() as (driver, server, _):
        driver.apply(REST, {})
        server.faults['setpoint'] = fault
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.battery == 0  # It may have started all the same.


@pytest.mark.parametrize('fault', ['lost', 503, 429])
@pytest.mark.parametrize('path, command', [('setpoint', REST), ('PUT', HOLD)])
def test_an_unreachable_or_busy_device_pauses_control(path, command, fault):
    with controlled() as (driver, server, _):
        driver.apply(REST, {})
        driver.setpoint = None
        server.faults[path] = fault
        with pytest.raises(plugin.SonnenError) as caught:
            driver.apply(command, {})
        assert pauses_control(caught.value)


def test_a_command_uses_no_old_measurement():
    with controlled(house=2500) as (driver, server, advance):
        advance(5)
        server.requests.clear()
        driver.apply(REST, {})
        assert ('GET', 'status') not in server.requests
        advance(20, step=20)
        server.house = 1000
        driver.sampled_at -= plugin.SAMPLE_MAX_AGE_S
        driver.apply(BatteryCommand('limits', 4600, 2000), {})
        assert driver.need == 1000


def test_power_limits_are_those_of_the_battery_and_of_the_inverter_once_that_is_known():
    with sonnen() as (reader, _):
        assert reader.power_limits({}) is None
    with controlled() as (driver, _, __):
        driver.highest = [5000, 3300]
        assert driver.power_limits({}) == (5000, 3300)
        driver.apply(FREE, {})
        assert driver.power_limits({}) == (4600, 3300)
