"""Sungrow hybrid inverters: register profile, limits and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
from itertools import count
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import sungrow_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.sungrow_modbus import EXTERNAL_EMS, UNSET, sungrow

FREE, HOLD = BatteryCommand('limits', 10600, 10600), BatteryCommand('block_discharge', 10600, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
LIMITS = (33047, 33048)
STARTED = [(13052, 4000), (13051, 0xAA), (13050, 3), (13080, 60)]
STOPPED = [(13051, 0xCC), (13050, 0)]
# The mark left behind when Home Assistant ended during a charge of this plugin.
CHARGING = {'max_charge_power': 1060, 'max_discharge_power': 1060, 'forcible_command': 0xAA}


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, register):
    return sum(1 for _, start, _ in server.requests if start == register)


def attempts(server, register):
    """Writes sent for it, refused ones included."""
    return sum(1 for function, start, _ in server.requests if function == 6 and start == register)


def limits(server):
    return tuple(server.holdings[register] for register in LIMITS)


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with sungrow(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds, reads=True):
            now[0] += seconds
            server.tick(seconds)
            if reads:
                driver.read({}, NOW)
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'sleep', side_effect=lambda seconds: advance(seconds, reads=False)), \
                patch.object(plugin, 'sleep', side_effect=lambda seconds: advance(seconds, reads=False)):
            yield driver, server, advance


def restarted(driver):
    """The plugin after a restart of Home Assistant that did not end the control before."""
    again = BATTERY_DRIVERS['sungrow_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True})
    again.limits_held, again.held_settings = driver.limits_held, driver.held_settings
    driver.client.close()
    return again


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
@pytest.mark.parametrize('slow,start', [(8, 5000), (-8, -5000)], ids=['charge', 'discharge'])
def test_a_battery_that_comes_down_slowly_follows_the_limit(slow, start):
    with controlled(solar=0) as (driver, server, advance):
        command = BatteryCommand('limits', 1000, 1000)
        server.forced = start
        driver.apply(command, {})
        for _ in range(70):
            server.forced = start - slow * server.now
            if abs(server.forced) <= 1000:
                break
            advance(10)
            driver.apply(command, {})
        assert abs(server.forced) <= 1000


def test_a_charge_that_never_starts_is_given_up_although_the_discharge_falls():
    with controlled(solar=0) as (driver, server, advance):
        command = BatteryCommand('grid_charge', 4000)
        server.forced = -5000
        driver.apply(command, {})
        with pytest.raises(GridChargeUnavailable):
            for _ in range(60):
                server.forced = min(0, -5000 + 10 * server.now)
                advance(10)
                driver.apply(command, {})
        assert server.now <= plugin.START_S + 20


@pytest.mark.parametrize('step', [-5, 0, 1])
def test_a_battery_that_hardly_comes_down_ignores_the_limit(step):
    with controlled(solar=0) as (driver, server, advance):
        command = BatteryCommand('limits', 1000, 1000)
        server.forced = 5000
        driver.apply(command, {})
        with pytest.raises(ModbusError) as failure:
            for _ in range(40):
                # Up and down by more than it falls.
                server.forced = 5000 - step * server.now + (200 if server.now % 20 else -200)
                advance(10)
                driver.apply(command, {})
        assert failure.value.reason == 'readback_mismatch' and server.now <= 200


# Reading

def test_a_hybrid_inverter_reports_battery_pv_grid_ac_and_house():
    with sungrow(solar=0, house=1700) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, 0, 1700)
        assert watts(value) == {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


def test_charging_and_export_keep_canonical_signs():
    with sungrow(holdings={33047: 100}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == (1000, 0)
        assert watts(value) == {'solar': 3000, 'inverter_ac': 2000, 'grid': -1500, 'house_total': 500}


def test_import_is_positive():
    with sungrow(holdings={33048: 1}, solar=0, house=1700) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 0, 'inverter_ac': 10, 'grid': 1690, 'house_total': 1700}


@pytest.mark.parametrize('level,window,soc', [
    (0, (950, 50), 5), (1000, (950, 50), 95), (500, (1000, 0), 50), (333, (900, 200), 43.3),
    (1001, (950, 50), None), (UNSET, (950, 50), None), (500, (50, 950), None), (500, (UNSET, UNSET), None)])
def test_the_state_of_charge_is_converted_from_the_window_of_the_device(level, window, soc):
    with sungrow({13023: level}, {13058: window[0], 13059: window[1]}) as (driver, _):
        value = driver.read({}, NOW)
        assert value.soc == soc and (value.soc_sample is None) == (soc is None)
        assert ('battery_soc' in driver._source_problems) == (soc is None)


def test_a_changed_window_is_followed_and_not_asked_in_every_cycle():
    with controlled() as (driver, server, advance):
        for _ in range(3):
            advance(5)
        assert asked(server, 13058) == 1
        server.holdings.update({13058: 1000, 13059: 0})
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert driver.read({}, NOW).soc == 50 and asked(server, 13058) == 2
        server.inputs[13023] = 1000
        assert driver.read({}, NOW).soc == 100


def test_without_a_window_the_state_of_charge_stays_unknown_and_the_rest_is_read():
    with sungrow() as (driver, server):
        server.errors[13058] = 2
        value = driver.read({}, NOW)
        assert value.soc is None and value.charge == 2500 and watts(value)['solar'] == 3000


@pytest.mark.parametrize('solar,raw,expected', [
    (3000, 2500, (2500, 0)), (0, 500, (0, 500)), (0, 65536 - 500, (0, 500)), (0, UNSET, (None, None)),
    (0, 0x7FFF, (None, None))])
def test_older_firmware_gives_a_magnitude_and_the_direction_apart(solar, raw, expected):
    with sungrow(solar=solar) as (driver, server):
        server.errors[5214] = 2
        server.inputs[13022] = raw
        for _ in range(3):
            value = driver.read({}, NOW)
            assert (value.charge, value.discharge) == expected
        assert asked(server, 5214) == 1


@pytest.mark.parametrize('raw,flow,expected', [
    (500, 0x02, (500, 0)), (500, 0x04, (0, 500)), (500, UNSET, (None, None)), (500, 0x06, (None, None)),
    (500, 0x01, (None, None)), (50, 0x01, (0, 0))])
def test_older_firmware_without_a_clear_direction_gives_no_battery_power(raw, flow, expected):
    with sungrow() as (driver, server):
        server.errors[5214] = 2
        server.inputs.update({13022: raw, 13001: flow})
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == expected


def test_the_supply_told_last_counts_while_a_state_does_not_tell():
    with controlled() as (driver, server, advance):
        for state, expected in ((0x0008, None), (0x0040, 'grid'), (0x0008, 'grid'), (0x4000, 'grid'), (0x1000, 'backup'),
                                (0x0100, 'backup'), (0x4000, 'backup'), (0x0000, 'grid'), (0x0041, 'backup'),
                                (0x8200, 'grid'), (0x9100, 'grid')):
            server.state = state
            advance(5, reads=False)
            supply = driver.read({}, NOW).power_supply
            assert (supply and supply.mode) == expected and (supply is None or supply.sample == NOW)
        # Backup counts from its last report: later it is no longer certain, and the pause goes on.
        for state, minutes, mode, sample in ((0x1000, 1, 'backup', 1), (0x0008, 9, 'unknown', None), (0x0040, 10, 'grid', 10),
                                             (0x0008, 600, 'grid', 600)):
            server.state = state
            server.balance()
            supply = driver.read({}, NOW + timedelta(minutes=minutes)).power_supply
            assert (supply.mode, supply.sample) == (mode, sample and NOW + timedelta(minutes=sample))
        # Identified again after an interruption at night.
        server.state = 0x0008
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S, reads=False)
        assert driver.read({}, NOW).power_supply.mode == 'grid' and asked(server, 5000) == 2


@contextmanager
def regulated():
    """The control with this driver, which is not armed: a cycle with the given state, and whether it is paused."""
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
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
            server.balance()
            app.tick(NOW, next(clock))
            return app.backup_paused
        yield paused, driver, server


@pytest.mark.parametrize('state', [0x0080, 0x8100])
def test_after_backup_a_derated_inverter_is_on_the_grid_again_once_power_flows_there(state):
    with sungrow(solar=0) as (driver, server):
        def supply(house, **options):
            server.house = house
            server.balance()
            # The battery covers the house; what is beyond its limit comes from the grid.
            return driver.read({}, NOW).power_supply.mode
        server.holdings[33048] = 10
        server.state = 0x1000
        assert supply(700) == 'backup'
        server.state = state
        # The value from before the outage goes on to be shown, or there is no meter.
        assert supply(700) == 'backup'
        assert supply(105) == 'backup'
        assert supply(120) == 'grid'
    # The same after a restart during the outage.
    with sungrow(holdings={33048: 10}, solar=0, house=700) as (driver, server):
        server.state = state
        server.balance()
        assert [driver.read({}, NOW).power_supply for _ in range(2)] == [None, None]
        server.house = 900
        server.balance()
        assert driver.read({}, NOW).power_supply.mode == 'grid'


def test_only_backup_pauses_the_control_not_standby_or_a_charge_of_the_plugin():
    with regulated() as (paused, _, _):
        states = (0x0008, 0x0040, 0x4000, 0x0800, 0x0008, 0x9100, 0x1000, 0x0100, 0x0040)
        assert [paused(state) for state in states] == [False] * 6 + [True, True, False]


def test_backup_pauses_the_control_although_a_measurement_fails():
    with regulated() as (paused, driver, server):
        assert not paused(0x0040)
        # The PV power is read after the state.
        server.errors[5017] = 4
        assert paused(0x1000)
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', 5017)]
        del server.errors[5017]
        assert not paused(0x0040)
        # On the grid a reading that fails is bridged as before.
        server.errors[5017] = 4
        assert not paused(0x0040)
        # A state that does not tell is no new report: the reading fails like any other.
        server.state = 0x0100
        server.balance()
        with pytest.raises(ModbusError):
            driver.read({}, NOW + timedelta(seconds=5))


def test_an_inverter_without_a_battery_reports_none():
    with sungrow({13020: 0, 13023: 0}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (None, None, None)
        assert watts(value)['solar'] == 3000
        assert set(driver._source_problems) == {'battery_soc', 'battery_charge', 'battery_discharge'}


@pytest.mark.parametrize('register,word,missing', [
    (13010, 0x7FFFFFFF, {'grid', 'house_total'}), (13034, 0x7FFFFFFF, {'inverter_ac', 'house_total'}),
    (5017, 0xFFFFFFFF, {'solar'}), (5214, 0x7FFFFFFF, {'battery_charge', 'battery_discharge'})])
def test_a_value_marked_as_not_available_is_missing_and_named(register, word, missing):
    with sungrow() as (driver, server):
        server.set(register, word)
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_charge': value.charge, 'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)
        server.balance()
        driver.read({}, NOW)
        assert not driver._source_problems


def test_an_empty_answer_of_a_busy_stick_is_a_failed_read():
    with sungrow() as (driver, server):
        driver.read({}, NOW)
        server.stale[13000] = 1
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'invalid_response'
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('mode,house,grid', [(3, 0, None), (3, 1200, 0), (0, 0, 0)])
def test_under_an_energy_manager_with_its_own_meter_zero_is_no_reading_of_the_grid(mode, house, grid):
    with sungrow(holdings={13050: mode}, solar=0, house=house) as (driver, server):
        server.set(13010, 0)
        assert (server.inputs[13000] == EXTERNAL_EMS) is (mode == 3)
        assert watts(driver.read({}, NOW))['grid'] == grid


def test_the_grid_meter_can_be_left_to_another_device():
    with sungrow(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('code,accepted', [(0x0D0E, True), (0x0E13, True), (0x0E28, True), (0x2C06, False), (0, False)])
def test_only_hybrid_inverters_are_accepted(code, accepted):
    with sungrow({5000: code}) as (driver, server):
        if accepted:
            assert driver.read({}, NOW).soc == 50
            return
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and asked(server, 13000) == 0


# Setup

@pytest.mark.parametrize('inputs,holdings,expected', [
    # The battery allows less than the inverter: 30 A x 300 V.
    ({}, {}, (16000, 9000, 9000)),
    # A cold battery takes little for the moment.
    ({5635: 3}, {}, (16000, 9000, 9000)),
    # A full battery reports 0 A for charging.
    ({5635: 0}, {}, (16000, 9000, 9000)),
    ({5635: 0, 5636: 0}, {}, (16000, 10000, 10000)),
    ({5635: UNSET, 5636: UNSET, 5639: UNSET}, {33047: 500}, (None, 5000, 10000)),
    # Left blocked by another control.
    ({}, {33047: 1}, (16000, 9000, 9000)),
    # Cold.
    ({5635: 5, 5636: 5}, {}, (16000, None, None))])
def test_the_setup_takes_size_and_powers_from_the_device(inputs, holdings, expected):
    with sungrow(inputs, holdings, solar=3000, house=3000) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(*expected, hybrid=True, grid_meter=None)
        assert not server.writes and not driver.client.connected
    with sungrow(solar=0, house=20000) as (driver, _):
        assert driver.nameplate().grid_meter is True


# Control

def test_without_consent_nothing_is_written():
    with sungrow() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


def test_limits_the_device_has_already_are_not_written():
    with controlled(holdings={33047: 700, 33048: 800}) as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        driver.release({})
        assert not server.writes


def test_settings_that_rarely_change_are_not_asked_in_every_cycle():
    with controlled() as (driver, server, advance):
        for _ in range(0, plugin.SETTINGS_MAX_AGE_S, 5):
            driver.apply(HOLD, {})
            advance(5)
        assert [sum(1 for function, start, _ in server.requests if function == 3 and start == register)
                for register in (13050, 33047, 13058)] == [1, 1, 1]


def test_blocked_discharging_leaves_pv_charging_to_the_inverter():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        assert sent(server, driver, HOLD) == [(33048, 1060), (33048, 1)]
        assert server.battery == -10
        server.solar = 4000
        advance(5)
        assert server.battery == 3000 and server.holdings[13050] == 0
        assert sent(server, driver, HOLD) == []


def test_limits_are_rounded_down_and_only_written_on_a_real_change():
    with controlled() as (driver, server, _):
        assert sent(server, driver, BatteryCommand('limits', 2009, 1500))[-2:] == [(33048, 1060), (33048, 150)]
        assert limits(server) == (200, 150)
        assert sent(server, driver, BatteryCommand('limits', 2099, 1410)) == []
        assert sent(server, driver, BatteryCommand('limits', 2100, 1400)) == [(33047, 210), (33048, 140)]
        # Blocking and the own limit are never a small change.
        assert sent(server, driver, BatteryCommand('limits', 2100, 60)) == [(33048, 6)]
        assert sent(server, driver, BatteryCommand('limits', 2100, 0)) == [(33048, 1)]
        assert sent(server, driver, FREE) == [(33047, 1060), (33048, 1060)]


def test_a_limit_the_stick_still_shows_as_before_is_not_written_twice():
    with controlled() as (driver, server, _):
        assert sent(server, driver, HOLD)[-1] == (33048, 1)
        server.holdings[33048] = 1060
        assert sent(server, driver, HOLD) == []


def test_the_release_writes_the_former_limits_back_and_only_once():
    with controlled(holdings={33047: 700, 33048: 800}) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        assert dict(driver.held_settings) == {'max_charge_power': 700, 'max_discharge_power': 800}
        server.writes.clear()
        driver.release({})
        assert server.writes == [(33047, 700), (33048, 800)]
        server.requests.clear()
        driver.release({})
        assert not server.requests
        # The mark ends when the device has shown them for a while.
        advance(5)
        assert driver.limits_held is True
        marks = []
        driver.held_listener = lambda held, settings: marks.append(held)
        # Another release does not prolong that.
        driver.release({})
        advance(plugin.SETTLE_S - 5)
        assert marks == [False]
        for _ in range(3):
            advance(plugin.SETTLE_S)
        assert marks == [False]
        assert driver.limits_held is False and not driver.held_settings
        driver.release({})
        assert len(server.writes) == 2


@pytest.mark.parametrize('enabled', [False, True])
def test_after_a_restart_the_former_limits_are_still_known(enabled):
    with controlled(holdings={33047: 700, 33048: 800}) as (driver, server, _):
        driver.apply(HOLD, {})
        kept = dict(driver.held_settings)
        values = {'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': enabled}
        again = BATTERY_DRIVERS['sungrow_modbus'](None, values)
        again.limits_held, again.held_settings = True, kept
        if enabled:
            # Both are written once, as the device may show an old value; the full power is not given back first.
            assert sent(server, again, BatteryCommand('limits', 10600, 2000)) == [(33047, 700), (33048, 200)]
        server.writes.clear()
        again.release({})  # Also when control has been switched off in the options meanwhile.
        assert server.writes == [(33047, 700), (33048, 800)][enabled:] and limits(server) == (700, 800)
        again.close()


def test_a_limit_is_marked_as_held_before_it_is_sent():
    with controlled() as (driver, server, _):
        marks = []
        driver.held_listener = lambda held, settings: marks.append((held, list(server.writes)))
        driver.apply(HOLD, {})
        assert marks == [(True, [(33048, 1060)])] and server.writes[-1] == (33048, 1)


def test_a_second_release_needs_no_device():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.release({})
        assert limits(server) == (1060, 1060) and driver.limits_held
        server.refused.update({33047: 4, 33048: 4})
        server.stale.update({register: 9 for register in (13050, 33047, 33048)})
        driver.client.close()
        with patch.object(driver.connection, 'identity', side_effect=OSError):
            driver.release({})


def test_a_refused_lower_limit_is_tried_again_at_once():
    with controlled() as (driver, server, _):
        driver.apply(FREE, {})
        driver.apply(BatteryCommand('limits', 10600, 8000), {})
        # The limit in effect is above what the battery takes, but not what was wanted.
        server.inputs[5636] = 20
        server.refused[33048] = 4
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 10600, 2000), {})
        assert limits(server) == (1060, 800)
        server.refused.clear()
        driver.apply(BatteryCommand('limits', 10600, 2000), {})
        assert limits(server) == (1060, 200)


def test_a_release_without_a_command_before_needs_no_device():
    with controlled(holdings={33048: 1}) as (driver, server, _):
        server.errors[5000] = 'lost'
        driver.release({})
        assert not server.requests


@pytest.mark.parametrize('word', [0, UNSET])
def test_limits_the_device_does_not_name_are_not_changed(word):
    with controlled(holdings={33047: word}) as (driver, server, _):
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'power_limits_invalid' and not server.writes


def test_without_the_former_limits_the_rated_power_is_given_back():
    with controlled(holdings={33047: 700, 33048: 1}) as (driver, server, advance):
        driver.limits_held = True
        driver.release({})
        assert limits(server) == (1000, 1000)
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False


def test_a_limit_left_blocked_by_another_control_is_not_kept_for_the_release():
    with controlled(holdings={33048: 1}) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10600, 2000), {})
        assert limits(server) == (1060, 200)
        driver.release({})
        assert limits(server) == (1060, 1000)


@pytest.mark.parametrize('command', [HOLD, None])
def test_a_block_found_in_the_device_is_lifted_by_the_release_when_it_was_wanted(command):
    # E.g. left behind by this plugin under another address of the inverter.
    with controlled(holdings={33047: 300, 33048: 1}) as (driver, server, advance):
        if command is not None:
            driver.apply(command, {})
            assert not server.writes and driver.limits_held is True
        advance(5)
        server.frozen = server.now - 1
        driver.release({})
        assert limits(server) == ((300, 1000) if command is not None else (300, 1))
        advance(plugin.SETTLE_S + plugin.SETTINGS_MAX_AGE_S)
        # Still shown: not taken for a new setting of the user.
        assert driver.limits_held is (command is not None)


def test_a_device_that_would_not_take_its_own_limit_back_is_not_limited():
    with controlled() as (driver, server, _):
        server.ceilings[33048] = 500
        for _ in range(2):
            with pytest.raises(ModbusError) as failure:
                driver.apply(HOLD, {})
            assert failure.value.reason == 'limit_not_returnable'
        assert not server.writes and driver.limits_held is False
        server.ceilings[33048] = 1060
        driver.apply(HOLD, {})
        assert limits(server) == (1060, 1)


def high(server, watts, takes=None):
    """The battery takes ``watts``; the device refuses higher limits."""
    server.ceilings = dict.fromkeys(LIMITS, watts // 10 if takes is None else takes // 10)
    server.inputs.update(dict.fromkeys((5635, 5636), watts // 300))


# An SH15T as delivered: it does not take its own limits back, far above what the battery allows.
FACTORY = {33047: 3000, 33048: 1500}
FREE_T, HOLD_T = BatteryCommand('limits', 30000, 15000), BatteryCommand('block_discharge', 30000, 0)


def test_factory_limits_the_device_does_not_take_back_are_replaced_by_what_the_battery_takes():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        # Read just before, while the battery took more.
        high(server, 9000)
        driver.power_limits({})
        driver.reported = None
        high(server, 7200)
        driver.apply(HOLD_T, {})
        assert server.writes == [(33048, 720), (33048, 1)] and driver.limits_held is True
        driver.apply(FREE_T, {})
        assert limits(server) == (3000, 720)
        server.writes.clear()
        # Small changes of what the battery takes are not worth a write, and no reason to ask more often.
        tried = attempts(server, 33048)
        for watts, voltage in ((7200, 3000), (6900, 3000), (7200, 3030), (6600, 3000), (7200, 3035)) * 4:
            high(server, watts, takes=7300)
            server.inputs[13020] = voltage
            for _ in range(5):
                advance(plugin.REFUSED_S / 5)
                driver.apply(FREE_T, {})
        assert not server.writes and attempts(server, 33048) - tried <= 21 * 3
        high(server, 7200)
        server.inputs[13020] = 3000
        driver.release({})
        advance(plugin.SETTLE_S)
        assert not server.writes and driver.limits_held is True
        # Warmer: the battery takes more, and at last the own limit.
        high(server, 9000)
        advance(plugin.SETTLE_S)
        assert server.writes == [(33048, 900)]
        high(server, 15000)
        for _ in range(3):
            advance(plugin.SETTLE_S)
        assert limits(server) == (3000, 1500) and driver.limits_held is False


def test_what_the_battery_takes_is_known_as_a_substitute_after_a_restart():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        again = restarted(driver)
        try:
            again.release({})
            # Which limits were in effect is not known any more: both are offered.
            assert limits(server) == (720, 720) and again.limits_held is True
            advance(plugin.SETTLE_S, reads=False)
            again.read({}, NOW)
            high(server, 30000)
            for _ in range(3):
                advance(plugin.SETTLE_S, reads=False)
                again.read({}, NOW)
            assert limits(server) == (3000, 1500) and again.limits_held is False
        finally:
            again.client.close()


@pytest.mark.parametrize('changed', [{33048: 500}, {33047: 600}])
def test_a_limit_the_user_sets_replaces_the_one_the_device_did_not_take_back(changed):
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        driver.release({})
        advance(plugin.SETTLE_S)
        server.holdings.update(changed)
        high(server, 15000)
        for _ in range(3):
            advance(plugin.SETTLE_S)
        assert limits(server) == (changed.get(33047, 3000), changed.get(33048, 1500))
        assert driver.limits_held is False


def test_a_limit_the_user_sets_right_before_the_next_offer_is_kept():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        driver.release({})
        advance(plugin.SETTLE_S)
        # The battery takes more, but a busy stick refuses everything: offered again soon.
        high(server, 15000)
        server.refused[33048] = 4
        advance(plugin.REFUSED_S)
        server.refused.clear()
        # The limits were read just now, and are still fresh.
        server.holdings[33048] = 500
        for _ in range(2 * plugin.SETTLE_S // 15):
            advance(15)
        assert limits(server) == (3000, 500) and driver.limits_held is False


def test_a_release_that_was_not_carried_out_is_repeated_with_the_own_limit():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        driver.release({})
        assert limits(server) == (3000, 720)
        driver.apply(HOLD_T, {})
        high(server, 30000)
        advance(plugin.SETTINGS_MAX_AGE_S)
        server.ignored.add((33048, 1500))
        driver.release({})
        assert limits(server) == (3000, 1)
        server.ignored.clear()
        server.writes.clear()
        advance(plugin.SETTLE_S + plugin.SETTINGS_MAX_AGE_S)
        assert server.writes == [(33048, 1500)]


def test_a_limit_the_user_sets_is_the_own_one_while_the_other_is_still_replaced():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        driver.release({})
        advance(plugin.SETTLE_S)
        server.holdings[33047] = 600
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert driver.held_settings == {'max_charge_power': 600, 'max_discharge_power': 1500}
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        driver.release({})
        assert limits(server) == (600, 720)


def test_a_substitute_whose_answer_gets_lost_is_marked():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, _):
        high(server, 7200)
        server.refused[33048] = {720: 'landed'}
        with pytest.raises(OSError):
            driver.apply(HOLD_T, {})
        assert limits(server) == (3000, 720) and driver.limits_held is True
        assert driver.held_settings['max_discharge_power'] == 1500


def test_an_own_limit_refused_although_the_battery_takes_it_is_not_replaced():
    with controlled() as (driver, server, _):
        high(server, 12000)
        server.refused[33048] = {1060: 4}
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'limit_not_returnable' and not server.writes


def test_a_limit_that_cannot_be_replaced_either_is_not_changed_and_not_marked():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, _):
        high(server, 7200, takes=5000)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD_T, {})
        assert failure.value.reason == 'limit_not_returnable' and driver.limits_held is False
        assert not server.writes and limits(server) == (3000, 1500)
        driver.release({})
        assert not server.writes


def test_a_charge_raises_a_substitute_as_soon_as_the_battery_takes_more():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 1500)
        driver.apply(BatteryCommand('limits', 1000, 15000), {})
        driver.release({})
        assert limits(server) == (150, 1500)
        driver.apply(CHARGE, {})
        assert server.battery == 1500
        high(server, 30000)
        for _ in range(100):
            advance(10)
            driver.apply(CHARGE, {})
        assert server.battery == 4000 and limits(server) == tuple(FACTORY.values())


@pytest.mark.parametrize('command', [HOLD_T, BatteryCommand('limits', 5000, 15000)])
def test_a_full_battery_needs_no_charging_limit_which_the_device_would_refuse(command):
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        # An SH-T refuses everything above what the battery takes at the moment.
        server.ceilings[33047] = server.inputs[5635] = 0
        for _ in range(3):
            driver.apply(command, {})
            advance(20)
        assert limits(server)[0] == 3000 and not attempts(server, 33047)
        driver.release({})
        # The other one is not held back either, and the battery soon takes power again.
        assert limits(server) == (3000, 720 if command == HOLD_T else 1500)
        high(server, 7200)
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.apply(BatteryCommand('limits', 5000, 15000), {})
        assert limits(server)[0] == 500


@pytest.mark.parametrize('restart', [False, True])
def test_the_release_does_not_wait_for_a_full_battery(restart):
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(BatteryCommand('limits', 5000, 0), {})
        server.ceilings[33047] = server.inputs[5635] = 0
        advance(plugin.SETTINGS_MAX_AGE_S)
        if restart:
            driver = restarted(driver)
        driver.release({})
        assert limits(server) == (500, 720) and driver.limits_held is True
        # What it takes is given back as soon as there is something.
        high(server, 7200)
        for _ in range((plugin.SETTLE_S + plugin.SETTINGS_MAX_AGE_S) // 20 + 1):
            driver.read({}, NOW)
            advance(20, reads=False)
        assert limits(server) == (720, 720)
        driver.client.close()


@pytest.mark.parametrize('release', [False, True])
def test_a_device_that_takes_a_little_less_than_the_battery_does_not_stay_blocked(release):
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200, takes=7000)
        server.inputs[13020] = 2900
        driver.apply(HOLD_T, {})
        assert server.writes == [(33048, 696), (33048, 1)]
        server.inputs[13020] = 3000
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.release({}) if release else driver.apply(FREE_T, {})
        assert limits(server) == (3000, 648)


def test_an_own_limit_a_busy_stick_refused_at_the_release_is_offered_again():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        # The battery takes less than the own limit, which the device would take back all the same.
        server.busy[33048] = 3
        driver.release({})
        assert limits(server) == (1060, 900) and driver.limits_held is True
        for _ in range((plugin.OFFER_S + 2 * plugin.SETTLE_S) // 60):
            advance(60)
        assert limits(server) == (1060, 1060) and driver.limits_held is False


def test_a_limit_the_user_sets_later_is_theirs_even_if_this_plugin_had_set_it_once():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        for watts in (3000, 5000, 0):
            driver.apply(BatteryCommand('limits', 30000, watts), {})
            advance(20)
        driver.release({})
        for _ in range(2 * plugin.SETTLE_S // 60):
            advance(60)
        # The own limit is still not taken back.
        assert limits(server) == (3000, 720) and driver.limits_held is True
        server.writes.clear()
        server.holdings[33048] = 500
        for _ in range(2 * plugin.OFFER_S // 60):
            advance(60)
        assert limits(server) == (3000, 500) and not server.writes and driver.limits_held is False


@pytest.mark.parametrize('landed', [False, True])
def test_an_offer_whose_answer_gets_lost_does_no_harm(landed):
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        driver.release({})
        advance(plugin.SETTLE_S)
        high(server, 15000)
        server.writes.clear()
        if landed:
            server.refused[33048] = {1500: 'landed'}
        else:
            server.errors[33048] = 'lost'
        advance(plugin.REFUSED_S)
        server.refused.clear()
        server.errors.clear()
        # What it took before is refused as well now.
        if not landed:
            server.ceilings[33048] = 710
        for _ in range(3 * plugin.SETTLE_S // 60):
            advance(60)
        assert limits(server) == (3000, 1500 if landed else 720)
        assert set(server.writes) == ({(33048, 1500)} if landed else set())
        assert driver.limits_held is not landed


def test_a_substitute_the_stick_still_shows_after_the_next_offer_is_not_the_users():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        driver.release({})
        for _ in range(2 * plugin.SETTLE_S // 60):
            advance(60)
        high(server, 9000)
        # Longer than usual.
        server.lag = 2 * plugin.SETTLE_S
        for _ in range(4 * plugin.SETTLE_S // 60):
            advance(60)
        assert limits(server) == (3000, 900) and driver.held_settings['max_discharge_power'] == 1500
        high(server, 15000)
        for _ in range(8 * plugin.SETTLE_S // 60):
            advance(60)
        assert limits(server) == (3000, 1500) and driver.limits_held is False


def test_an_offer_the_device_refuses_is_no_failure_of_the_measurements():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        driver.release({})
        tried = attempts(server, 33048)
        for _ in range((plugin.OFFER_S + plugin.SETTLE_S) // 60):
            advance(60)
            assert driver.connection.diagnostics['failure'] is None
        assert attempts(server, 33048) > tried


def test_a_limit_of_0_w_is_not_even_tried():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, _):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        again = restarted(driver)
        server.ceilings[33047] = server.inputs[5635] = 0
        again.release({})
        assert (33047, 0) not in server.asked and limits(server) == (3000, 720)
        again.client.close()


def test_a_battery_that_was_empty_for_a_moment_does_not_stay_blocked():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        driver.apply(HOLD_T, {})
        # Not noticed yet: the ratings were read just now.
        server.ceilings[33048] = server.inputs[5636] = 0
        driver.apply(FREE_T, {})
        assert limits(server) == (3000, 1)
        high(server, 7200)
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.apply(FREE_T, {})
        assert limits(server) == (3000, 720)


@pytest.mark.parametrize('lag', [0, 200])
def test_a_block_from_before_a_restart_that_the_stick_does_not_show_yet_is_given_back(lag):
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        server.lag = lag
        advance(1)
        driver.apply(HOLD_T, {})
        again = restarted(driver)
        # Empty: the device refuses every limit.
        server.ceilings[33048] = server.inputs[5636] = 0
        again.release({})
        assert limits(server)[1] == 1
        high(server, 30000)
        for _ in range(4 * plugin.SETTLE_S // 20):
            advance(20, reads=False)
            again.read({}, NOW)
        assert limits(server) == (3000, 1500) and again.limits_held is False
        again.client.close()


def test_old_limits_a_stick_shows_after_a_restart_are_no_proof_that_the_block_is_over():
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        server.lag = 200
        advance(1)
        driver.apply(HOLD_T, {})
        again = restarted(driver)
        # No limit is taken at the moment, in neither direction.
        server.ceilings[33048] = server.inputs[5636] = 0
        server.refused[33047] = 4
        again.release({})
        assert limits(server)[1] == 1 and server.shown(33048) != 1
        server.refused.clear()
        high(server, 30000)
        for _ in range(4 * plugin.SETTLE_S // 20):
            advance(20, reads=False)
            again.read({}, NOW)
        assert limits(server) == (3000, 1500) and again.limits_held is False
        again.client.close()


@pytest.mark.parametrize('blocked_for', [0, 300])
def test_a_limit_from_before_a_restart_that_the_stick_does_not_show_yet_is_not_the_users(blocked_for):
    with controlled(holdings=FACTORY, solar=0) as (driver, server, advance):
        high(server, 7200)
        server.lag = 200
        advance(1)
        driver.apply(HOLD_T, {})
        advance(blocked_for)
        driver.apply(FREE_T, {})
        assert limits(server) == (3000, 720) and server.shown(33048) == (1 if blocked_for else 1500)
        again = restarted(driver)
        # Empty: the device refuses every limit for discharging.
        server.ceilings[33048] = server.inputs[5636] = 0
        again.release({})
        assert limits(server)[1] == 720 and again.limits_held is True
        high(server, 30000)
        for _ in range(4 * plugin.SETTLE_S // 20):
            advance(20, reads=False)
            again.read({}, NOW)
        assert limits(server) == (3000, 1500) and again.limits_held is False
        again.client.close()


def test_a_block_from_before_a_restart_is_not_forgotten_when_a_busy_stick_refuses_the_release():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.busy[33048] = 9
        with pytest.raises(OSError):
            again.release({})
        assert limits(server)[1] == 1
        server.busy.clear()
        again.release({})
        assert limits(server) == (1060, 1060)
        again.client.close()


def test_whether_a_limit_can_be_given_back_is_found_out_again_after_a_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False
        # Meanwhile the battery is cold: the device would not take its own limit back.
        server.ceilings[33048] = 500
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'limit_not_returnable' and limits(server) == (1060, 1060)


def test_a_refused_release_gives_back_what_the_battery_takes_and_is_repeated():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.ceilings[33048] = 450
        server.inputs[5636] = 15
        advance(plugin.SETTINGS_MAX_AGE_S)
        server.writes.clear()
        for _ in range(3):
            driver.release({})
            assert driver.limits_held is True
        assert server.writes == [(33048, 450)]
        # Without a further release: control may be off by now. The own one is offered again only every hour before
        # the battery takes more: each time it is refused three times.
        tried = attempts(server, 33048)
        for _ in range(3 * plugin.OFFER_S // 60):
            advance(60)
        assert 2 * 3 <= attempts(server, 33048) - tried <= 3 * 3
        assert limits(server) == (1060, 450) and driver.limits_held is True
        server.ceilings[33048], server.inputs[5636] = 1060, 36
        advance(plugin.REFUSED_S)
        assert limits(server) == (1060, 1060)
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False


@pytest.mark.parametrize('takes', [0, 60], ids=['no usable value', 'that one is refused, too'])
def test_a_refused_raise_without_a_way_out_is_tried_less_and_less_often(takes):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.ceilings[33048] = 500
        server.inputs.update({5635: takes, 5636: takes})
        advance(plugin.SETTINGS_MAX_AGE_S)
        server.writes.clear()
        server.requests.clear()
        tries = []
        for second in range(0, 600, 5):
            with pytest.raises(ModbusError):
                driver.release({})
            tries += [second] * (server.requests.count((6, 33048, 1060)) // 3 - len(tries))
            advance(5)
        assert not server.writes and tries[:6] == [0, 5, 15, 35, 65, 105]
        assert tries[-1] - tries[-2] == plugin.REFUSED_MOST_S
        server.ceilings[33048] = 1060
        advance(plugin.REFUSED_MOST_S)
        driver.release({})
        assert limits(server) == (1060, 1060)


def test_a_lost_answer_is_followed_by_reading_the_limit_again():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10600, 2000), {})
        server.refused[33048] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        assert driver.read({}, NOW).soc == 50
        del server.refused[33048]
        # The device had taken the value: the limit from before has to be sent again.
        server.holdings[33048] = 1
        assert sent(server, driver, BatteryCommand('limits', 10600, 2000)) == [(33048, 200)]


@pytest.mark.parametrize('mode', [2, 3, 4])
def test_a_battery_driven_by_something_else_is_not_commanded(mode):
    with controlled(holdings={13050: mode, 13080: 600 if mode > 2 else 0}) as (driver, server, advance):
        for command in (HOLD, CHARGE, FREE):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {})
            assert failure.value.reason == 'forcible_foreign'
        # Its heartbeat may run low as well.
        server.holdings[13080] = 50
        with patch.object(server, 'tick'):
            advance(plugin.SETTINGS_MAX_AGE_S)
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('command', [HOLD, CHARGE, FREE])
@pytest.mark.parametrize('heartbeat', [None, 0, 45])
def test_another_control_found_at_the_start_is_left_alone(command, heartbeat):
    with controlled(holdings={13050: 3, 13080: heartbeat or 0}) as (driver, server, _):
        if heartbeat is None:
            del server.holdings[13080]
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('mode', [2, 4])
def test_another_control_right_after_a_charge_is_left_alone(mode):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(FREE, {})
        advance(plugin.SETTINGS_MAX_AGE_S)
        server.holdings[13050] = mode
        advance(1)
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('mode', [2, 4])
def test_another_control_is_noticed_at_once_while_the_former_mode_is_awaited(mode):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(FREE, {})
        server.holdings[13050] = 3
        advance(5)
        driver.apply(FREE, {})
        server.holdings[13050] = mode
        advance(5)
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.apply(FREE, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes


def test_another_control_is_noticed_while_limits_are_in_effect():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        # A short heartbeat is that of the other control as well: this plugin has not started a charge.
        server.holdings.update({13050: 3, 13080: 50})
        with patch.object(server, 'tick'):
            advance(plugin.SETTINGS_MAX_AGE_S)
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.writes.clear()
        driver.release({})
        assert server.writes == [(33048, 1060)]


@pytest.mark.parametrize('command,power,limit', [
    (HOLD, -3000, (33048, 1)), (BatteryCommand('limits', 0, 10600), 3000, (33047, 1))])
def test_a_limit_without_effect_is_sent_once_more_and_then_reported(command, power, limit):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced, repeated = power, []
        advance(1)
        for second in range(0, plugin.EFFECT_S, 5):
            repeated += [(second, item) for item in sent(server, driver, command)]
            advance(5)
        assert repeated == [(plugin.REPEAT_S, limit)]
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert failure.value.reason == 'readback_mismatch'
        server.forced = None
        advance(5)
        driver.apply(command, {})


# Sticks that show written values late, answer with zeros or lose an answer

@pytest.mark.parametrize('lag', [0, 8, 60, 300, 'frozen'])
def test_a_limit_shown_late_is_never_taken_for_the_users_own(lag):
    with controlled(holdings={33047: 700, 33048: 800}, solar=0) as (driver, server, advance):
        server.lag = 0 if lag == 'frozen' else lag
        for command in (HOLD, CHARGE, HOLD, FREE, BatteryCommand('limits', 1000, 500), CHARGE, HOLD):
            driver.apply(command, {})
            advance(5)
        server.frozen = server.now - 1 if lag == 'frozen' else None
        for _ in range(3):
            driver.release({})
            assert limits(server) == (700, 800) and server.holdings[13050] == 0
            for _ in range(plugin.SETTLE_S // plugin.SETTINGS_MAX_AGE_S + 2):
                advance(plugin.SETTINGS_MAX_AGE_S)
            # As long as an old value is shown, the former ones stay remembered, also for a restart.
            assert driver.limits_held is (lag == 'frozen')
            assert not driver.limits_held or {**driver.held_settings, 'forcible_command': 0} == {
                'max_charge_power': 700, 'max_discharge_power': 800, 'forcible_command': 0}
            driver.apply(HOLD, {})
            assert limits(server) == (700, 1)


@pytest.mark.parametrize('command', [HOLD, None])
@pytest.mark.parametrize('discharge', [0, 10600])
@pytest.mark.parametrize('lag', [0, 8, 300, 'frozen'])
def test_after_a_reload_a_late_stick_does_not_replace_the_former_limits(lag, discharge, command):
    with controlled(holdings={33047: 700, 33048: 800}) as (driver, server, advance):
        server.lag = 0 if lag == 'frozen' else lag
        driver.apply(BatteryCommand('limits', 1000, discharge), {})
        advance(5)
        server.frozen = server.now - 1 if lag == 'frozen' else None
        driver.release({})
        again = BATTERY_DRIVERS['sungrow_modbus'](None, {
            'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True})
        again.limits_held, again.held_settings = driver.limits_held, driver.held_settings
        if command is not None:
            again.apply(command, {})
            assert limits(server) == (700, 1)
        again.release({})
        assert limits(server) == (700, 800)
        for _ in range(plugin.SETTLE_S // plugin.SETTINGS_MAX_AGE_S + 2):
            advance(plugin.SETTINGS_MAX_AGE_S, reads=False)
            again.read({}, NOW)
        assert again.limits_held is (lag == 'frozen')
        again.close()


def test_a_block_the_stick_did_not_show_before_a_restart_is_not_taken_for_the_users():
    with controlled(solar=0) as (driver, server, advance):
        advance(5)
        server.frozen = server.now - 1
        driver.apply(HOLD, {})
        driver = restarted(driver)
        server.ignored = {(33048, 1060)}
        driver.release({})
        server.frozen, server.ignored = None, set()
        for _ in range(plugin.SETTLE_S // 10 + plugin.SETTINGS_MAX_AGE_S // 10):
            advance(10, reads=False)
            driver.read({}, NOW)
        assert limits(server) == (1060, 1060)


def test_a_first_limit_that_was_not_carried_out_is_written_again():
    with controlled(solar=0, house=0) as (driver, server, advance):
        server.ignored = {(33048, 1)}
        driver.apply(HOLD, {})
        assert limits(server) == (1060, 1060)
        server.ignored = set()
        for _ in range((plugin.SETTLE_S + plugin.SETTINGS_MAX_AGE_S) // 10):
            advance(10)
            driver.apply(HOLD, {})
        assert limits(server) == (1060, 1)


def test_limits_that_cannot_be_read_after_the_release_are_reported():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[33047] = 4
        for _ in range(plugin.UNREAD_S // 60 - 1):
            advance(60)
        assert not driver.telemetry_status
        advance(60)
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed'
        server.errors.clear()
        advance(60)
        assert not driver.telemetry_status and driver.limits_held is False
        # With control on the next command reports it.
        driver.apply(HOLD, {})
        advance(plugin.UNREAD_S)
        server.errors[33047] = 4
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert not driver.telemetry_status


def test_a_limit_the_user_sets_after_the_release_is_theirs():
    with controlled() as (driver, server, advance):
        # Also one that this plugin has used some time ago.
        driver.apply(BatteryCommand('limits', 10600, 6000), {})
        driver.release({})
        advance(plugin.SETTLE_S)
        driver.apply(HOLD, {})
        driver.release({})
        server.holdings[33048] = 600
        advance(plugin.SETTLE_S - 1)
        assert driver.limits_held is True
        advance(1)
        assert driver.limits_held is False
        driver.apply(HOLD, {})
        driver.release({})
        assert limits(server) == (1060, 600)


def test_a_value_from_before_the_release_does_not_end_the_waiting():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.frozen = server.now
        advance(5)
        driver.release({})
        # The limits read last are those from before the first command.
        server.stale[33047] = 1
        advance(plugin.SETTLE_S)
        assert driver.limits_held is True


@pytest.mark.parametrize('command', [FREE, None])
def test_a_limit_that_is_acknowledged_without_effect_is_written_again_and_reported(command):
    def go_on():
        if command is not None:
            driver.apply(command, {})
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        server.ignored = {(33048, 1060)}
        server.writes.clear()
        driver.release({}) if command is None else go_on()
        for _ in range(plugin.REPEATS * (plugin.SETTLE_S + plugin.SETTINGS_MAX_AGE_S) // 10):
            assert not driver.telemetry_status
            if len(server.writes) > plugin.REPEATS:
                break
            advance(10)
            go_on()
        assert server.writes == [(33048, 1060)] * (plugin.REPEATS + 1)
        for _ in range(plugin.SETTLE_S // 10 + 6):
            advance(10)
            go_on()
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and notice['details']['stage'] == 'readback'
        if command is None:
            # An answer that fails meanwhile proves nothing.
            server.errors[33047] = 4
            advance(plugin.SETTINGS_MAX_AGE_S)
            server.errors.clear()
            assert driver.telemetry_status == [notice]
        # From then on it is tried a few times a day only.
        assert server.writes == [(33048, 1060)] * (plugin.REPEATS + 1) and driver.limits_held is True
        server.ignored = set()
        advance(plugin.LATE_S)
        go_on()
        if command is None:
            # With control off the user may have changed it meanwhile, and it is only shown late.
            assert server.writes == [(33048, 1060)] * (plugin.REPEATS + 1) and driver.limits_held is True
            server.holdings[33048] = 1060
        assert limits(server) == (1060, 1060)
        for _ in range(plugin.SETTLE_S // plugin.SETTINGS_MAX_AGE_S + 2):
            advance(plugin.SETTINGS_MAX_AGE_S)
        assert not driver.telemetry_status and driver.limits_held is (command is not None)
        # Another time it is tried as soon and as often again.
        driver.apply(HOLD, {})
        advance(5)
        server.ignored = {(33048, 1060)}
        server.writes.clear()
        driver.release({}) if command is None else go_on()
        for _ in range((plugin.SETTLE_S + plugin.SETTINGS_MAX_AGE_S) // 10):
            advance(10)
            go_on()
        assert server.writes == [(33048, 1060)] * 2


def test_a_limit_without_effect_is_counted_and_not_written_while_control_pauses():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        server.ignored = {(33048, 1060)}
        for _ in range(plugin.REPEATS + 1):
            server.writes.clear()
            driver.apply(FREE, {})
            assert server.writes == [(33048, 1060)] and not driver.telemetry_status
            server.writes.clear()
            for _ in range(3 * plugin.SETTLE_S // 10):
                advance(10)
            assert not server.writes
        assert driver.telemetry_status


def test_a_limit_that_cannot_be_written_again_does_not_end_the_measurements():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.ignored = {(33048, 1060)}
        driver.release({})
        advance(plugin.SETTLE_S, reads=False)
        server.refused[33048] = 'lost'
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        server.ignored, server.refused = set(), {}
        advance(plugin.SETTLE_S)
        assert limits(server) == (1060, 1060)


@pytest.mark.parametrize('failure', ['zeros', 'lost'])
def test_measurements_do_not_fail_while_the_former_limits_are_awaited(failure):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(plugin.SETTLE_S, reads=False)
        if failure == 'zeros':
            server.stale[33047] = 1
        else:
            server.errors[33047] = 'lost'
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        assert driver.limits_held is True
        server.errors.clear()
        driver.read({}, NOW)
        assert driver.limits_held is False


@pytest.mark.parametrize('first,register,command', [
    (HOLD, 33048, BatteryCommand('limits', 10600, 2000)), (BatteryCommand('limits', 10600, 2000), 33048, HOLD),
    (HOLD, 33047, BatteryCommand('limits', 0, 0))])
@pytest.mark.parametrize('frozen', [False, True])
def test_a_command_carried_out_without_an_answer_is_undone_by_the_release(first, register, command, frozen):
    with controlled() as (driver, server, advance):
        driver.apply(first, {})
        driver.apply(FREE, {})
        advance(5)
        server.frozen = server.now - 1 if frozen else None
        server.refused[register] = 'landed'
        with pytest.raises(OSError) as failure:
            driver.apply(command, {})
        assert brief_device_failure(failure.value)
        server.refused.clear()
        driver.release({})
        assert limits(server) == (1060, 1060)


@pytest.mark.parametrize('register', [33047, 13058, 5628, 5000, 13050])
def test_a_single_answer_of_zeros_does_not_end_the_control(register):
    with controlled() as (driver, server, advance):
        server.stale[register] = 1
        try:
            driver.apply(HOLD, {})
        except ModbusError as error:
            assert isinstance(error, DeviceReadError) and brief_device_failure(error) and not server.writes
            driver.apply(HOLD, {})
        assert limits(server) == (1060, 1)
        for _ in range(2):
            driver.read({}, NOW)
        driver.apply(HOLD, {})
        advance(plugin.SETTINGS_MAX_AGE_S, reads=False)
        # Later the values known from before stand in.
        server.stale[register] = 1
        assert driver.read({}, NOW).soc == 50
        driver.apply(HOLD, {})
        driver.release({})
        assert limits(server) == (1060, 1060)


def test_values_from_before_stand_in_for_a_busy_device_only_for_a_while():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.stale[33047] = 1000
        advance(plugin.SETTINGS_KEPT_S - 1, reads=False)
        driver.apply(HOLD, {})
        advance(1, reads=False)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'invalid_response'


def test_a_device_that_only_answers_with_zeros_is_not_commanded():
    with controlled() as (driver, server, _):
        server.stale[33047] = 100
        for _ in range(3):
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(HOLD, {})
            assert failure.value.reason == 'invalid_response'
        assert not server.writes


# A battery that takes less at the moment

def test_a_refused_raise_keeps_the_control_running_and_is_tried_again():
    with controlled() as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.ceilings.update({33047: 450, 33048: 450})
        server.inputs.update({5635: 15, 5636: 15})
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert sent(server, driver, FREE) == [(33047, 450), (33048, 450)]
        advance(5)
        tried = attempts(server, 33048)
        assert sent(server, driver, FREE) == [] and attempts(server, 33048) == tried
        assert sent(server, driver, BatteryCommand('limits', 10600, 2000)) == [(33048, 200)]
        assert sent(server, driver, BatteryCommand('limits', 10600, 3000)) == [(33048, 300)]
        server.ceilings.update({33047: 1060, 33048: 1060})
        advance(plugin.REFUSED_S)
        assert sent(server, driver, FREE) == [(33047, 1060), (33048, 1060)]


@pytest.mark.parametrize('release', [False, True])
def test_a_refusal_does_not_leave_the_battery_blocked(release):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        driver.apply(HOLD, {})
        server.ceilings.update({33047: 450, 33048: 450})
        server.inputs.update({5635: 15, 5636: 15})
        advance(plugin.SETTINGS_MAX_AGE_S)
        for _ in range(3):
            driver.apply(FREE, {})
            assert limits(server) == (1060, 450)
            advance(5)
            driver.apply(HOLD, {})
            assert limits(server) == (1060, 1)
            advance(5)
        if not release:
            driver.apply(BatteryCommand('limits', 0, 0), {})
            driver.apply(CHARGE, {})
            assert limits(server) == (450, 450) and server.battery == 4000
        # Warm again.
        server.ceilings.update({33047: 1060, 33048: 1060})
        driver.apply(HOLD, {})
        driver.release({}) if release else driver.apply(FREE, {})
        assert limits(server)[1] == 1060


def test_after_a_restart_a_block_the_device_refuses_is_a_failure():
    with controlled(holdings={33048: 1}) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, {'max_charge_power': 1060, 'max_discharge_power': 1060}
        driver.connection.identity()
        driver.connection.limit_words()
        # Shown late: the release had already lifted it.
        server.holdings[33048] = 1060
        server.refused[33048] = 4
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})


@pytest.mark.parametrize('substitute', [{'refused': {33048: 4}}, {'stale': {13020: 9}}], ids=['refused', 'unknown'])
def test_a_low_limit_is_raised_at_the_next_opportunity_when_no_substitute_was_set(substitute):
    with controlled() as (driver, server, _):
        server.ceilings.update({33048: 450})
        server.inputs[5636] = 15
        for name, value in substitute.items():
            getattr(server, name).update(value)
        driver.limits_held, driver.held_settings = True, {'max_charge_power': 1060, 'max_discharge_power': 1060}
        server.holdings[33048] = 100
        driver.apply(FREE, {})
        assert limits(server) == (1060, 100)
        server.refused.clear()
        server.stale.clear()
        driver.apply(FREE, {})
        assert limits(server) == (1060, 450)


@pytest.mark.parametrize('command', [FREE, CHARGE])
def test_what_the_battery_takes_is_asked_again_after_a_refusal(command):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10600, 1000), {})
        # Read just before, and still fresh.
        assert driver.power_limits({}) == (9000, 9000)
        server.ceilings[33048] = 450
        server.inputs.update({5635: 10, 5636: 15})
        server.refused[13052] = {4000: 4}
        driver.apply(command, {})
        assert limits(server) == (1060, 450)
        assert command is FREE or server.battery == 3000


def test_a_refused_charge_asks_the_battery_again():
    with controlled(solar=0) as (driver, server, _):
        assert driver.power_limits({}) == (9000, 9000)
        server.inputs[5635] = 10
        server.refused[13052] = {4000: 4}
        driver.apply(CHARGE, {})
        assert server.battery == 3000


def test_after_a_restart_a_block_the_device_does_not_lift_is_no_failure():
    with controlled({5636: 0}, {33048: 1}) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {'max_charge_power': 1060, 'max_discharge_power': 1060}
        server.ceilings[33048] = 1
        for _ in range(3):
            driver.apply(FREE, {})
            advance(10)
        assert limits(server) == (1060, 1)
        # As soon as the battery gives something.
        server.ceilings[33048], server.inputs[5636] = 1060, 36
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.apply(FREE, {})
        assert limits(server) == (1060, 1060)


def test_a_refused_raise_never_lowers_the_limit_in_effect():
    with controlled() as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 10600, 3000), {})
        server.ceilings[33048] = 60
        server.inputs[5636] = 2
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert sent(server, driver, FREE) == [] and limits(server) == (1060, 300)
        server.ceilings[33048] = 1060
        advance(plugin.REFUSED_S)
        assert sent(server, driver, FREE) == [(33048, 1060)]


def test_after_a_restart_a_refused_limit_is_replaced_by_what_the_battery_takes():
    with controlled({5635: 3, 5636: 3}, {33048: 1}) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, {'max_charge_power': 1060, 'max_discharge_power': 1060}
        server.ceilings[33048] = 90
        driver.apply(BatteryCommand('limits', 10600, 2000), {})
        assert limits(server) == (1060, 90)


@pytest.mark.parametrize('answers', [{1060: 6}, {1060: 4, 900: 'lost'}])
def test_a_raise_that_a_busy_device_did_not_carry_out_is_sent_again(answers):
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[33048] = answers
        with pytest.raises(OSError) as failure:
            driver.apply(FREE, {})
        assert brief_device_failure(failure.value)
        server.refused.clear()
        assert sent(server, driver, FREE) == [(33048, 1060)]


def test_a_refused_substitute_does_not_leave_the_other_limit_blocked():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        server.ceilings[33047] = 300
        server.writes.clear()
        with pytest.raises(ModbusError):
            driver.release({})
        assert server.writes == [(33048, 1060)] and driver.limits_held is True


def test_a_refused_reduction_is_a_failure():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10600, 2000), {})
        server.refused[33048] = 4
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        # It may be chance: control sends the command again for a while before it gives up.
        assert brief_device_failure(failure.value) and limits(server) == (1060, 200)
        assert not isinstance(failure.value, DeviceReadError) and attempts(server, 33048) == 5
        # Named is what was refused, not what was read after it.
        assert failure.value._plugin_failure_context['address'] == 33048


@pytest.mark.parametrize('command,writes', [(FREE, 0), (BatteryCommand('limits', 10600, 2000), 2)])
def test_a_battery_limit_that_changes_all_the_time_is_not_followed_by_writes(command, writes):
    with controlled({5635: 3, 5636: 6}) as (driver, server, advance):
        server.writes.clear()
        for step in range(60):
            server.inputs.update({13020: 3000 + 10 * (step % 2), 5635: 3 + step % 2, 5636: 6 + step % 2})
            advance(plugin.SETTINGS_MAX_AGE_S)
            driver.apply(command, {})
        assert len(server.writes) == writes


def test_a_group_of_storages_shares_by_what_the_battery_allows_without_more_writes():
    with controlled({5636: 6}) as (driver, server, advance):
        server.writes.clear()
        for step in range(60):
            server.inputs[5636] = 6 + step % 2
            advance(plugin.SETTINGS_MAX_AGE_S)
            charge, discharge = driver.power_limits({})
            assert discharge == (1800, 2100)[step % 2]
            driver.apply(BatteryCommand('limits', charge, min(2000, discharge)), {})
        assert server.writes == [(33048, 1060), (33048, 200)]
        # A battery that takes little is no reason to keep a lower limit from before.
        driver.apply(BatteryCommand('limits', 10600, 0), {})
        advance(5)
        assert sent(server, driver, BatteryCommand('limits', 10600, driver.power_limits({})[1])) == [(33048, 1060)]


# Marks that cannot be read, and the first minutes after a restart

def test_a_remembered_limit_the_device_cannot_have_had_is_replaced_by_the_rated_power():
    with controlled(holdings={33048: 1}) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, {'max_charge_power': 1060, 'max_discharge_power': UNSET}
        driver.release({})
        assert limits(server) == (1000, 1000)


def test_with_unreadable_marks_the_limits_found_are_not_taken_for_the_users():
    with controlled(holdings={33047: 700, 33048: 200}) as (driver, server, advance):
        driver.limits_held = None
        with pytest.raises(ModbusError):
            driver.release({})
        assert not server.writes and driver.limits_held is None
        driver.apply(HOLD, {})
        assert driver.limits_held is True and limits(server) == (1000, 1)
        driver.release({})
        advance(plugin.SETTLE_S)
        assert limits(server) == (1000, 1000) and driver.limits_held is False


def test_the_effect_of_a_limit_from_before_a_restart_is_checked():
    with controlled(holdings={33048: 1}, solar=0, house=3000) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {'max_charge_power': 1060, 'max_discharge_power': 1060}
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(1)
        with pytest.raises(ModbusError) as failure:
            for _ in range(0, plugin.EFFECT_S + 10, 10):
                driver.apply(HOLD, {})
                advance(10)
        assert failure.value.reason == 'readback_mismatch'


def test_a_charge_that_the_device_ended_soon_after_the_start_is_shown_late():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 60
        driver.apply(FREE, {})
        advance(20)
        driver.apply(CHARGE, {})
        advance(60)
        for _ in range(12):
            driver.apply(FREE, {})
            advance(10)


def test_the_mode_of_a_charge_that_ended_during_a_restart_is_waited_out():
    with controlled(holdings={13050: 3}) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, CHARGING
        # The stick goes on showing it.
        server.slow = {13050}
        advance(20)
        server.frozen = 0
        for _ in range(0, 10 * plugin.SETTLE_S, 20):
            driver.apply(HOLD, {})
            advance(20)
        # Whether the device had ended it is not known: it is ended once.
        assert server.writes == [*STOPPED, (33047, 1060), (33048, 1)]
        # Another energy manager keeps its heartbeat above 0.
        advance(plugin.SETTINGS_MAX_AGE_S)
        server.holdings[13080] = 30
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'forcible_foreign'


def test_an_external_control_without_a_heartbeat_is_not_taken_for_an_own_charge():
    with controlled(holdings={13050: 3}) as (driver, server, _):
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('command', [FREE, BatteryCommand('limits', 1000, 10600)])
def test_the_inverters_own_limit_is_not_judged(command):
    with controlled(holdings={33048: 500}, solar=0, house=9000) as (driver, server, advance):
        server.forced = -8000
        for _ in range(0, 2 * plugin.EFFECT_S, 10):
            driver.apply(command, {})
            advance(10)


def test_a_battery_power_within_the_margin_or_a_brief_excess_is_no_failure():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        for second in range(0, 600, 5):
            server.forced = -250 if second % 60 else -3000
            advance(5)
            assert sent(server, driver, HOLD) == []


def test_an_emergency_charge_of_the_inverter_does_not_count_against_the_limit():
    with controlled() as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        server.forced = 2000
        with patch.object(server, 'balance'):
            server.set(5214, -2000)
            server.inputs[13000] = plugin.EMERGENCY_CHARGE
            for _ in range(0, 2 * plugin.EFFECT_S, 10):
                advance(10)
                driver.apply(BatteryCommand('limits', 0, 0), {})


# Charging from the grid

def test_a_grid_charge_starts_is_kept_alive_and_ends():
    with controlled(solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == STARTED and server.battery == 4000
        beats = []
        for second in range(5, 121, 5):
            advance(5)
            beats += [second for _ in sent(server, driver, CHARGE)]
        assert beats == list(range(plugin.RENEW_S, 121, plugin.RENEW_S)) and server.battery == 4000
        assert sent(server, driver, BatteryCommand('grid_charge', 4050)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 5000)) == [(13052, 5000)]
        assert sent(server, driver, FREE) == STOPPED and server.battery == -500


def test_limits_are_given_back_before_a_grid_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        assert sent(server, driver, CHARGE) == [(33047, 1060), (33048, 1060), *STARTED]
        assert server.battery == 4000
        assert sent(server, driver, HOLD) == [*STOPPED, (33048, 1)]


def test_the_inverter_ends_the_charge_itself_without_home_assistant():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(plugin.HEARTBEAT_S)
        assert server.battery == -500 and server.holdings[13050] == 0
        # Home Assistant is back: the charge starts again as a whole.
        assert sent(server, driver, CHARGE) == STARTED
        # The same after a change to self-consumption in the app.
        server.holdings.update({13050: 0, 13080: 0})
        advance(plugin.RENEW_S)
        assert sent(server, driver, CHARGE) == [(13080, 60), *STARTED]


def test_a_charge_follows_a_lower_power_at_once_and_a_higher_one_from_a_real_change():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        # The import limit may ask for less.
        assert sent(server, driver, BatteryCommand('grid_charge', 3950)) == [(13052, 3950)]
        assert sent(server, driver, BatteryCommand('grid_charge', 4049)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4050)) == [(13052, 4050)]


def test_a_limit_refused_at_the_start_of_a_charge_is_given_back_during_it():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused[33048] = {1060: 4, 900: 4, 810: 4}
        driver.apply(CHARGE, {})
        assert limits(server) == (1060, 1)
        server.refused.clear()
        for _ in range(plugin.REFUSED_S // 5 + 1):
            advance(5)
            driver.apply(CHARGE, {})
        assert limits(server) == (1060, 1060) and server.battery == 4000


def test_a_new_power_is_sent_together_with_the_heartbeat():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(plugin.RENEW_S)
        assert sent(server, driver, BatteryCommand('grid_charge', 6000)) == [(13052, 6000), (13080, 60)]


def test_the_release_ends_a_grid_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.writes.clear()
        for _ in range(2):
            driver.release({})
            assert server.writes == STOPPED


@pytest.mark.parametrize('left,command,ours', [(45, 0xAA, True), (600, 0xAA, True), (600, 0xBB, False)])
def test_a_charge_from_just_before_a_restart_is_ended(left, command, ours):
    with controlled(holdings={13050: 3, 13051: command, 13052: 4000, 13080: left}) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, CHARGING
        if ours:
            assert sent(server, driver, FREE)[:2] == STOPPED
        else:
            with pytest.raises(ModbusError):
                driver.apply(FREE, {})
            assert not server.writes


def test_another_control_that_keeps_the_mode_after_a_restart_is_recognized_in_the_end():
    with controlled(holdings={13050: 3, 13051: 0xAA, 13052: 4000, 13080: 45}, solar=0) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, CHARGING
        with pytest.raises(ModbusError) as failure:
            for _ in range(0, 2 * plugin.SETTLE_S, 10):
                driver.apply(FREE, {})
                server.holdings.update({13050: 3, 13080: 55})
                advance(10)
        assert failure.value.reason == 'forcible_foreign'


def test_a_charge_from_just_before_a_restart_is_ended_by_the_release_as_well():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(plugin.HEARTBEAT_S)
        driver.apply(CHARGE, {})
        again = restarted(driver)
        server.writes.clear()
        again.release({})
        assert server.writes[:2] == STOPPED and server.battery == -500 and limits(server) == (1060, 1060)
        for _ in range(plugin.SETTLE_S // plugin.SETTINGS_MAX_AGE_S + 1):
            advance(plugin.SETTINGS_MAX_AGE_S, reads=False)
            again.read({}, NOW)
        assert again.limits_held is False
        again.close()


def test_a_charge_marks_the_device_until_its_end_is_shown():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(0, 3 * plugin.SETTLE_S, 10):
            driver.apply(CHARGE, {})
            advance(10)
            assert dict(driver.held_settings) == CHARGING
        driver.apply(FREE, {})
        advance(plugin.SETTLE_S - 10)
        assert dict(driver.held_settings) == CHARGING
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert driver.limits_held is False


def test_a_limit_the_user_changes_during_a_long_charge_is_kept():
    with controlled(solar=0) as (driver, server, advance):
        for step in range(0, 3 * plugin.SETTLE_S, 10):
            driver.apply(CHARGE, {})
            advance(10)
            if step == plugin.SETTLE_S:
                server.holdings[33048] = 600
        driver.apply(HOLD, {})
        driver.release({})
        assert limits(server) == (1060, 600)


@pytest.mark.parametrize('register', [13051, 13050])
def test_ending_a_charge_from_before_a_restart_is_tried_again(register):
    with controlled(holdings={13050: 3, 13051: 0xAA, 13052: 4000, 13080: 45}, solar=0) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, CHARGING
        server.refused[register] = 'lost'
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        server.refused.clear()
        driver.apply(HOLD, {})
        assert server.holdings[13050] == 0 and limits(server) == (1060, 1)


def test_a_stick_that_shows_the_former_mode_for_a_while_is_no_other_control():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(0, 2 * plugin.SETTLE_S, 10):
            driver.apply(CHARGE, {})
            advance(10)
        driver.apply(FREE, {})
        server.holdings[13050] = 3
        advance(5)
        driver.apply(FREE, {})
        server.holdings[13050] = 0
        advance(5)
        driver.apply(FREE, {})
        # The last time it was asked it still showed the former mode; that answer is not kept.
        advance(plugin.SETTLE_S - 20)
        server.holdings[13050] = 3
        driver.apply(FREE, {})
        server.holdings[13050] = 0
        advance(20)
        driver.apply(FREE, {})
        # Some show it for much longer; the heartbeat at 0 tells that nothing drives the inverter.
        server.holdings[13050] = 3
        for _ in range(0, 10 * plugin.SETTLE_S, 10):
            advance(10)
            driver.apply(FREE, {})
        server.requests.clear()
        for _ in range(0, plugin.SETTINGS_MAX_AGE_S, 10):
            advance(10)
            driver.apply(FREE, {})
        assert server.requests.count((3, 13050, 1)) == 1
        advance(plugin.SETTINGS_MAX_AGE_S)
        server.holdings[13080] = 30
        with pytest.raises(ModbusError) as failure:
            driver.apply(FREE, {})
        assert failure.value.reason == 'forcible_foreign'


@pytest.mark.parametrize('step', [3, 5, 10])
@pytest.mark.parametrize('lag', [8, 60, 180])
def test_a_stick_that_shows_the_heartbeat_late_does_not_end_the_charge(lag, step):
    with controlled(solar=0) as (driver, server, advance):
        server.slow.add(13080)
        server.lag = lag
        for number in range(3600 // step):
            began = server.now
            driver.apply(CHARGE, {})
            # Only the first command waits for the heartbeat.
            assert number == 0 or server.now == began
            assert server.battery == 4000 and server.writes.count((13050, 3)) == 1
            advance(step)
        server.writes.clear()
        for _ in range(600 // step):
            driver.apply(HOLD, {})
            advance(step)
        assert server.battery == -10 and driver.grid_charge_available
        # Once at the end, and at most once a minute while the stick goes on showing the charge.
        assert server.writes.count((13050, 0)) <= 1 + lag // plugin.HEARTBEAT_S


def test_a_stick_that_goes_on_showing_a_charge_with_a_late_heartbeat_is_no_other_control():
    with controlled(solar=0) as (driver, server, advance):
        server.slow.add(13080)
        server.lag = 60
        for _ in range(60):
            driver.apply(CHARGE, {})
            advance(5)
        server.frozen = server.now
        server.slow.discard(13080)
        for _ in range(120):
            driver.apply(HOLD, {})
            advance(10)
        assert limits(server) == (1060, 1)


def test_a_late_heartbeat_seen_to_fall_tells_that_a_charge_shown_for_long_is_the_own_one():
    with controlled(solar=0) as (driver, server, advance):
        server.slow.add(13080)
        server.lag = 62
        # Ended before the next heartbeat is sent: only its fall has been seen.
        for _ in range(15):
            driver.apply(CHARGE, {})
            advance(5)
        server.frozen = server.now
        server.slow.discard(13080)
        for _ in range(120):
            driver.apply(HOLD, {})
            advance(10)
        assert limits(server) == (1060, 1)


def test_a_stop_that_was_not_carried_out_is_repeated_when_the_charge_would_have_ended():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.heartbeat, server.ignored = 'stuck', set(STOPPED)
        driver.apply(HOLD, {})
        server.ignored = set()
        for _ in range(int(plugin.HEARTBEAT_S / 5)):
            assert server.holdings[13050] == 3
            advance(5)
            driver.apply(HOLD, {})
        assert server.holdings[13050] == 0 and server.battery == -10


def test_a_heartbeat_never_shown_ends_the_charge_and_after_some_attempts_all_of_them():
    with controlled(solar=0) as (driver, server, advance):
        def attempt():
            assert driver.grid_charge_available
            began = server.now
            with pytest.raises(GridChargeUnavailable):
                while True:
                    driver.apply(CHARGE, {})
                    advance(5)
            assert server.now - began <= plugin.UNPROVEN_LATE_S + 15 and server.battery == -500
            wait()
        def wait():
            driver.apply(HOLD, {})
            for _ in range(int(plugin.RETRY_S / 60)):
                advance(60)
        server.heartbeat = False
        for _ in range(plugin.ATTEMPTS - 1):
            attempt()
        # A charge whose heartbeat is seen to fall starts the count anew.
        server.heartbeat = True
        for _ in range(60):
            driver.apply(CHARGE, {})
            advance(5)
        wait()
        server.heartbeat = False
        for _ in range(plugin.ATTEMPTS):
            attempt()
        assert not driver.grid_charge_available


def test_a_stick_that_shows_the_heartbeat_late_from_now_on_does_not_end_the_charge():
    with controlled(solar=0) as (driver, server, advance):
        server.slow.add(13080)
        for _ in range(6):
            driver.apply(CHARGE, {})
            advance(5)
        # During a charge, and at the start of the next one.
        for pause in (0, plugin.SETTLE_S):
            if pause:
                driver.apply(HOLD, {})
                advance(pause)
            server.lag = 8
            for _ in range(60):
                driver.apply(CHARGE, {})
                advance(5)
                assert server.battery == 4000
        assert driver.failures == 0


@pytest.mark.parametrize('seconds', [30, 3600])
@pytest.mark.parametrize('command', [HOLD, None])
def test_a_charge_from_before_a_restart_is_ended_although_its_heartbeat_is_never_shown(seconds, command):
    with controlled(solar=0) as (driver, server, advance):
        # It is acknowledged, but not counted down: nothing else would end the charge.
        server.heartbeat = False
        for _ in range(12):
            driver.apply(CHARGE, {})
            advance(5)
        after = restarted(driver)
        advance(seconds, reads=False)
        assert server.battery == 4000
        after.apply(command, {}) if command else after.release({})
        assert server.holdings[13050] == 0 and server.battery <= 0
        after.client.close()


@pytest.mark.parametrize('command', [HOLD, CHARGE, None])
def test_an_end_a_busy_stick_refuses_is_repeated_by_the_next_command(command):
    with controlled(solar=0) as (driver, server, _):
        server.heartbeat = False
        server.busy[13080] = 3
        server.refused.update({13051: {0xCC: 4}, 13050: {0: 4}})
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value) and server.battery == 4000
        server.refused.clear()
        driver.apply(command, {}) if command else driver.release({})
        assert (server.battery == 4000) is (command == CHARGE)


@pytest.mark.parametrize('register', [13051, 13050])
def test_a_charge_started_without_an_answer_is_ended_when_the_next_start_is_refused(register):
    with controlled(solar=0) as (driver, server, _):
        server.heartbeat = False
        server.errors[13080] = 'lost'
        with pytest.raises(OSError):
            driver.apply(CHARGE, {})
        assert server.battery == 4000
        server.errors.clear()
        server.refused[register] = {0xAA: 4, 3: 4}
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.battery <= 0 and server.holdings[13050] == 0


@pytest.mark.parametrize('command', [HOLD, None])
def test_a_charge_from_before_a_restart_that_the_stick_shows_late_is_ended_at_once(command):
    with controlled(solar=0) as (driver, server, advance):
        server.lag, server.heartbeat = 200, False
        advance(1)
        driver.apply(CHARGE, {})
        after = restarted(driver)
        assert server.shown(13050) == 0 and server.battery == 4000
        for _ in range(2):
            after.apply(command, {}) if command else after.release({})
            assert server.holdings[13050] == 0 and server.writes.count((13050, 0)) == 1
        after.client.close()


def test_a_charge_from_before_a_restart_is_ended_even_if_the_device_could_not_be_reached_for_long():
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        driver.apply(CHARGE, {})
        after = restarted(driver)
        server.errors[13051] = 'lost'
        for _ in range(2 * plugin.SETTLE_S // 60):
            advance(60, reads=False)
            with pytest.raises(OSError):
                after.apply(HOLD, {})
        assert server.battery == 4000
        server.errors.clear()
        after.apply(HOLD, {})
        assert server.battery <= 0 and server.holdings[13050] == 0
        after.client.close()


def test_a_charge_ended_after_a_restart_is_not_somebody_elses_while_a_stick_still_shows_it():
    with controlled(solar=0) as (driver, server, advance):
        server.slow.add(13080)
        server.lag = 100
        for _ in range(25):
            driver.apply(CHARGE, {})
            advance(10)
        after = restarted(driver)
        for _ in range(12):
            after.apply(HOLD, {})
            assert server.holdings[13050] == 0
            advance(10, reads=False)
        assert server.writes.count((13050, 0)) <= 3
        after.client.close()


@pytest.mark.parametrize('end', ['release', 'hold', 'restart'])
def test_an_own_charge_is_ended_although_something_raises_its_heartbeat(end):
    with controlled(solar=0, house=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for _ in range(4):
            advance(10)
            driver.apply(CHARGE, {})
        # Another energy manager in the house, or the device itself.
        server.holdings[13080] = 600
        advance(10)
        if end == 'restart':
            driver = restarted(driver)
        driver.release({}) if end == 'release' else driver.apply(HOLD, {})
        assert server.holdings[13050] == 0 and server.battery == 0
        driver.client.close()


def test_a_charge_of_another_energy_manager_that_took_over_is_left_alone():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(10)
        server.holdings.update({13052: 2500, 13080: 600})
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert failure.value.reason == 'forcible_foreign' and server.holdings[13050] == 3
        driver.release({})
        assert not {13050, 13051} & {register for register, _ in server.writes}


def test_a_charge_goes_on_while_something_raises_its_heartbeat_now_and_then():
    with controlled(solar=0) as (driver, server, advance):
        for step in range(180):
            driver.apply(CHARGE, {})
            advance(10)
            if step % 30 == 29:
                server.holdings[13080] = 600
        assert server.battery == 4000 and driver.grid_charge is True


def test_a_heartbeat_the_device_keeps_above_ours_ends_the_charge_like_one_that_does_not_fall():
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 300
        with pytest.raises(GridChargeUnavailable):
            for _ in range(60):
                driver.apply(CHARGE, {})
                advance(10)
        assert server.holdings[13050] == 0 and driver.grid_charge is False
        driver.apply(HOLD, {})
        assert limits(server) == (1060, 1)


def test_an_ended_charge_a_stick_still_shows_with_a_raised_heartbeat_is_not_somebody_elses():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(4):
            driver.apply(CHARGE, {})
            advance(10)
        server.lag = 100
        server.slow.update((13051, 13052, 13080))
        server.holdings[13080] = 600
        for _ in range(12):
            driver.apply(HOLD, {})
            assert server.holdings[13050] == 0
            advance(10)
        assert limits(server) == (1060, 1)


def test_an_own_charge_whose_end_was_carried_out_in_part_only_is_not_somebody_elses():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(10)
        server.holdings[13080] = 600
        server.refused[13050] = 6
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        assert server.holdings[13051] == 0xCC and server.holdings[13050] == 3
        server.refused.clear()
        advance(10)
        driver.apply(HOLD, {})
        assert server.holdings[13050] == 0 and limits(server) == (1060, 1)


def test_after_a_restart_the_own_end_of_a_charge_with_a_raised_heartbeat_is_not_somebody_elses():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(10)
        server.holdings[13080] = 600
        server.refused[13050] = 6
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        assert server.holdings[13051] == 0xCC and server.holdings[13050] == 3
        server.refused.clear()
        after = restarted(driver)
        after.apply(HOLD, {})
        assert server.holdings[13050] == 0 and limits(server) == (1060, 1)
        after.client.close()


def test_the_former_charge_a_stick_still_shows_does_not_end_the_next_one():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 130
        server.slow.update((13051, 13052, 13080))
        for step in range(24):
            driver.apply(CHARGE, {})
            if step % 6 == 0:
                server.holdings[13080] = 600
                server.shown(13080)
            advance(10)
        driver.apply(HOLD, {})
        advance(10)
        for _ in range(12):
            driver.apply(BatteryCommand('grid_charge', 2500), {})
            assert server.holdings[13050] == 3 and server.holdings[13052] == 2500
            advance(10)


def test_a_charge_from_before_a_restart_a_stick_shows_late_with_a_raised_heartbeat_is_not_somebody_elses():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 130
        server.slow.update((13051, 13052, 13080))
        server.heartbeat = 300
        for _ in range(4):
            driver.apply(CHARGE, {})
            advance(10)
        after = restarted(driver)
        after.apply(BatteryCommand('grid_charge', 2500), {})
        for _ in range(15):
            advance(10, reads=False)
            after.apply(HOLD, {})
            assert server.holdings[13050] == 0
        assert limits(server) == (1060, 1)
        after.client.close()


def test_after_the_next_charge_the_former_powers_do_not_count_as_own_any_more():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.release({})
        for _ in range(plugin.SETTLE_S // 10 + 7):
            advance(10)
        driver.apply(BatteryCommand('grid_charge', 2500), {})
        server.holdings.update({13052: 4000, 13080: 600})
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
            driver.apply(HOLD, {})
        assert failure.value.reason == 'forcible_foreign' and server.holdings[13050] == 3


def test_a_battery_without_effect_is_tried_again_some_hours_later():
    with controlled(solar=0) as (driver, server, advance):
        # A hybrid inverter in standby, as at night with an empty battery.
        server.follows, tries = False, []
        for _ in range(6 * plugin.LATE_S // 60):
            advance(60)
            if driver.grid_charge_available:
                try:
                    driver.apply(CHARGE, {})
                except GridChargeUnavailable:
                    tries.append(server.now)
        assert driver.grid_charge is True and len(tries) == plugin.ATTEMPTS + 5
        assert min(later-earlier for earlier, later in zip(tries[2:], tries[3:])) >= plugin.LATE_S
        server.follows = True
        advance(plugin.LATE_S)
        driver.apply(CHARGE, {})
        advance(10)
        assert server.battery == 4000


def test_a_battery_too_cold_to_charge_starts_no_attempt_until_it_takes_something():
    with controlled(inputs={5635: 0}, solar=0) as (driver, server, advance):
        for _ in range(400):
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            driver.apply(HOLD, {})
            advance(10)
        assert not {13050, 13051, 13052} & {register for register, _ in server.asked}
        server.inputs[5635] = 30
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.apply(CHARGE, {})
        advance(10)
        assert server.battery == 4000


def test_a_charge_that_did_not_even_begin_leaves_no_mark():
    with controlled(solar=0) as (driver, server, advance):
        server.refused[13052] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.battery <= 0 and not server.holdings[13050]
        for _ in range(2 * plugin.SETTLE_S // 60):
            advance(60)
        assert driver.limits_held is False


def test_a_charge_somebody_else_started_after_a_restart_is_left_alone():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        after = restarted(driver)
        # In the app: a forced charge.
        server.holdings[13050] = 2
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            after.apply(HOLD, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes
        after.client.close()


def test_a_heartbeat_shown_late_is_waited_for():
    with controlled(solar=0) as (driver, server, _):
        server.stale[13080] = 3
        assert sent(server, driver, CHARGE) == STARTED


def test_a_device_without_the_heartbeat_is_not_charged():
    with controlled(solar=0) as (driver, server, advance):
        server.errors[13080] = 2
        for attempt in range(plugin.ATTEMPTS):
            assert driver.grid_charge_available
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert server.writes[-2:] == STOPPED and server.battery == -500
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert not server.writes  # Not tried again at once; control holds the charge meanwhile.
            driver.apply(HOLD, {})
            advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


# With 70 s between two looks a 0 is a heartbeat that has run out.
@pytest.mark.parametrize('shown', ['stuck', 59, 30])
@pytest.mark.parametrize('step, empty', [(70, 0), *((step, empty) for step in (5, 20, 30, 50) for empty in range(4))])
def test_a_heartbeat_that_does_not_count_down_ends_the_charge(step, empty, shown):
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = shown
        with pytest.raises(GridChargeUnavailable):
            for count in range((1 + (empty > 0)) * -(-plugin.UNPROVEN_S // min(step, plugin.HEARTBEAT_S)) + 1):
                kept = server.holdings[13080]
                # The stick answers with zeros always, every second or every third time.
                if empty and count % empty == empty - 1:
                    server.holdings[13080] = 0
                driver.apply(CHARGE, {})
                server.holdings[13080] = server.holdings[13080] or kept
                advance(step)
        assert server.holdings[13050] == 0 and server.battery == -500 and server.now >= plugin.UNPROVEN_S
        # It would go on without end if Home Assistant failed during another attempt.
        advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


def test_a_heartbeat_shown_late_twice_is_not_counted_across_two_charges():
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        for _ in range(3):
            for _ in range(plugin.UNPROVEN_S // plugin.PROOF_S):
                driver.apply(CHARGE, {})
                advance(plugin.PROOF_S)
            driver.apply(FREE, {})


@pytest.mark.parametrize('step', [5, 20, 30, 50, 70, 600])
def test_a_heartbeat_that_counts_down_never_ends_the_charge_however_rarely_it_is_looked_at(step):
    with controlled(solar=0) as (driver, server, advance):
        for count in range(60):
            kept = server.holdings[13080]
            if count % 4 == 3:
                server.holdings[13080] = 0
            driver.apply(CHARGE, {})
            server.holdings[13080] = server.holdings[13080] or kept
            advance(step, reads=False)
        assert driver.grid_charge_available and driver.unproven < plugin.UNPROVEN_S


def test_one_old_heartbeat_after_a_long_interruption_does_not_end_the_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(1800, reads=False)
        server.holdings[13080] = 60
        driver.apply(CHARGE, {})
        assert driver.grid_charge_available and server.battery == 4000


def test_starts_whose_answer_gets_lost_do_not_accuse_the_heartbeat():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.refused[13051] = 'landed'
        driver.renewed_at = None
        for _ in range(2 * plugin.UNPROVEN_S // 5):
            advance(5, reads=False)
            with pytest.raises(OSError):
                driver.apply(CHARGE, {})
        server.refused.clear()
        driver.apply(CHARGE, {})
        assert driver.grid_charge_available and server.battery == 4000


def test_a_heartbeat_that_is_never_acknowledged_ends_the_charge_only_for_a_while():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.refused[13080] = 'landed'
        driver.renewed_at = None
        with pytest.raises(GridChargeUnavailable):
            for _ in range(plugin.UNPROVEN_S // 5 + 1):
                advance(5, reads=False)
                try:
                    driver.apply(CHARGE, {})
                except ModbusError:
                    pass
        assert server.holdings[13050] == 0 and server.now >= plugin.UNPROVEN_S and not driver.grid_charge_available
        server.refused.clear()
        advance(plugin.RETRY_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_the_heartbeat_a_start_sets_by_itself_is_no_proof():
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        with pytest.raises(GridChargeUnavailable):
            for _ in range(8):
                driver.apply(CHARGE, {})
                # Every other start sets the heartbeat to 20 s, but its answer gets lost.
                advance(plugin.HEARTBEAT_S, reads=False)
                server.refused[13050] = 'landed'
                try:
                    driver.apply(CHARGE, {})
                except ModbusError:
                    pass
                server.refused.clear()
                advance(5, reads=False)
        assert server.now < 2 * plugin.UNPROVEN_S and server.holdings[13050] == 0
        advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


@pytest.mark.parametrize('lost', [13051, 13080])
def test_an_answer_lost_at_last_does_not_excuse_a_heartbeat_seen_not_to_count_down(lost):
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        driver.apply(CHARGE, {})
        advance(60)
        driver.apply(CHARGE, {})
        advance(60)
        server.refused[lost] = 6
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        advance(60)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.holdings[13050] == 0
        # It would go on without end if Home Assistant failed during another attempt.
        advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


@pytest.mark.parametrize('ended', [False, True])
def test_a_heartbeat_not_counted_down_before_is_not_held_against_lost_answers(ended):
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        driver.apply(CHARGE, {})
        advance(45)
        driver.apply(CHARGE, {})
        server.heartbeat = True
        advance(10)
        # Either the charge ends, or the heartbeat is seen to fall.
        driver.apply(FREE if ended else CHARGE, {})
        assert driver.unproven == 0
        server.refused[13080] = 'landed'
        driver.renewed_at = None
        with pytest.raises(GridChargeUnavailable):
            for _ in range(plugin.UNPROVEN_S // 5 + 1):
                advance(5, reads=False)
                try:
                    driver.apply(CHARGE, {})
                except ModbusError:
                    pass
        server.refused.clear()
        advance(plugin.RETRY_S)
        assert driver.grid_charge_available


def test_a_lower_heartbeat_after_a_renewal_with_a_lost_answer_is_no_proof():
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        driver.apply(CHARGE, {})
        advance(45)
        # The device takes the renewal, but shows a lower fixed value from then on.
        server.heartbeat = 30
        server.refused[13080] = 'landed'
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        for pause in (5, 45):
            advance(pause)
            driver.apply(CHARGE, {})
        advance(40)
        assert server.battery == 4000
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.holdings[13050] == 0
        advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


def test_a_heartbeat_seen_to_fall_across_an_empty_answer_is_a_proof():
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        for _ in range(3):
            driver.apply(CHARGE, {})
            advance(45 if server.now < 90 else 10)
        # The device counts from the third heartbeat on. The first answer after it is empty, the next one is the last
        # that can still prove it.
        server.heartbeat = True
        server.holdings[13080] = 0
        driver.apply(CHARGE, {})
        server.holdings[13080] = 50
        advance(35)
        driver.apply(CHARGE, {})
        assert driver.grid_charge_available and server.battery == 4000


@pytest.mark.parametrize('answer', [6, 'lost'])
def test_a_renewal_that_did_not_reach_the_device_is_repeated_before_the_charge_ends(answer):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.writes.clear()
        advance(20)
        server.refused[13080] = answer
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        for _ in range(3):
            advance(20)
            assert server.battery == 4000
            driver.apply(CHARGE, {})
        # The charge never had to be started again.
        assert {register for register, _ in server.writes} == {13080}


def test_the_time_without_a_proof_does_not_depend_on_how_often_it_is_looked_for():
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        for pause in (50, 50, plugin.UNPROVEN_S - 100):
            driver.apply(CHARGE, {})
            advance(pause)
        server.writes.clear()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert server.writes == STOPPED


@pytest.mark.parametrize('busy', [False, True])
def test_a_charge_that_would_not_end_on_its_own_is_stopped_before_it_gets_more_power(busy):
    with controlled(solar=0) as (driver, server, advance):
        server.heartbeat = 'stuck'
        for _ in range(plugin.UNPROVEN_S // plugin.PROOF_S):
            driver.apply(CHARGE, {})
            advance(plugin.PROOF_S)
        server.writes.clear()
        if busy:
            server.refused[13052] = 6
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert server.writes == STOPPED and not driver.grid_charge_available


def test_the_heartbeat_is_renewed_early_once_it_was_seen_to_fall():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        assert sent(server, driver, CHARGE) == []
        # A rise proves nothing: it is left alone for longer, but not until the charge ends.
        advance(plugin.PROOF_S - 6)
        assert server.battery == 4000
        server.holdings[13080] = 60
        assert sent(server, driver, CHARGE) == []
        advance(1)
        assert sent(server, driver, CHARGE) == [(13080, 60)]
        advance(5)
        assert sent(server, driver, CHARGE) == []
        advance(plugin.RENEW_S - 5)
        assert sent(server, driver, CHARGE) == [(13080, 60)]
        advance(5)
        assert sent(server, driver, CHARGE) == []
        # It fell, but not any more.
        kept = server.holdings[13080]
        for _ in range(2):
            advance(10)
            server.holdings[13080] = kept
            assert sent(server, driver, CHARGE) == []


def test_a_heartbeat_that_is_refused_later_ends_the_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(plugin.RENEW_S)
        server.refused[13080] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.holdings[13050] == 0


def test_a_charge_that_ran_out_is_not_started_again_without_its_power():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # Its end is refused, and then it runs out.
        server.refused[13050] = 4
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        advance(plugin.HEARTBEAT_S)
        server.refused = {13052: 4}
        server.writes.clear()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert (13050, 3) not in server.writes and server.holdings[13050] == 0


def test_a_heartbeat_refused_by_a_busy_stick_is_sent_again_while_the_last_one_counts_down():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.refused[13080] = 4
        for _ in range(4):
            advance(10)
            driver.apply(CHARGE, {})
            assert server.battery == 4000
        server.refused.clear()
        for _ in range(12):
            advance(10)
            driver.apply(CHARGE, {})
            assert server.battery == 4000
        # Refused for good, the charge ends with the last one, and control holds it instead.
        server.refused[13080] = 4
        with pytest.raises(GridChargeUnavailable):
            for _ in range(8):
                advance(10)
                driver.apply(CHARGE, {})
        assert server.holdings[13050] == 0 and driver.failures == 0


@pytest.mark.parametrize('register', [13051, 13050])
def test_a_refused_charge_is_no_failure_of_the_control(register):
    with controlled(solar=0) as (driver, server, _):
        server.refused[register] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.holdings[13051] == 0xCC and server.holdings[13050] == 0
        driver.apply(HOLD, {})
        assert limits(server) == (1060, 1)


@pytest.mark.parametrize('times', [1, 2])
def test_a_request_a_busy_stick_refuses_by_chance_is_repeated(times):
    with controlled(solar=0) as (driver, server, _):
        for command, registers in ((CHARGE, (5000, 13052, 13051, 13050, 13080)), (HOLD, LIMITS), (None, LIMITS)):
            began, server.busy = server.now, dict.fromkeys(registers, times)
            driver.apply(command, {}) if command else driver.release({})
            # Each time a little later: at once it would be as busy as before.
            if command == CHARGE:
                assert server.now - began >= len(registers) * sum(modbus_device.CHANCE_PAUSES_S[:times])
        assert server.writes == [*STARTED, *STOPPED, (33048, 1060), (33048, 1), (33048, 1060)]
        server.busy = dict.fromkeys((13000, 5017, 5214, 13058), times)
        assert driver.read({}, NOW).soc == 50


def test_a_read_that_a_busy_stick_refuses_for_long_is_a_brief_failure():
    with controlled() as (driver, server, _):
        server.busy[33047] = 3
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not server.writes
        assert failure.value._plugin_failure_context['exception_code'] == 4
        driver.apply(HOLD, {})
        assert limits(server) == (1060, 1)


@pytest.mark.parametrize('register', [13052, 13051, 13050, 13080])
def test_charging_is_not_given_up_for_a_busy_stick(register):
    with controlled(solar=0) as (driver, server, advance):
        for attempt in range(plugin.ATTEMPTS + 3):
            assert driver.grid_charge_available
            server.refused[register] = 4
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            server.refused.clear()
            assert not driver.grid_charge_available and server.holdings[13050] == 0
            # A device that always refuses this way is asked less and less often.
            for _ in range(min(plugin.RETRY_S * 2**attempt, plugin.LATE_S) // 60):
                assert not driver.grid_charge_available
                advance(60)
        driver.apply(CHARGE, {})
        assert server.battery == 4000
        driver.read({}, NOW)
        server.refused[13050] = {3: 4}
        driver.apply(HOLD, {})
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        for _ in range(plugin.RETRY_S // 60):
            advance(60)
        assert driver.grid_charge_available


@pytest.mark.parametrize('code', [5, 6, 10, 11])
def test_a_busy_device_is_asked_again_and_not_given_up(code):
    with controlled(solar=0) as (driver, server, _):
        for register in (13052, 13051, 13050, 13080):
            server.refused[register] = code
            with pytest.raises(ModbusError) as failure:
                driver.apply(CHARGE, {})
            assert failure.value.exception_code == code
            server.refused.clear()
            driver.apply(CHARGE, {})
            assert server.battery == 4000
            driver.apply(FREE, {})
        assert driver.grid_charge_available


@pytest.mark.parametrize('takeover', [
    {13050: 4, 13080: 600}, {13050: 2, 13080: 0}, {13052: 2500, 13080: 600}, {13051: 0xBB, 13080: 600},
    {13051: 0xCC, 13080: 600}])
@pytest.mark.parametrize('following', [CHARGE, FREE, None])
def test_another_control_that_takes_over_during_a_charge_is_left_alone(takeover, following):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.holdings.update(takeover)
        advance(plugin.RENEW_S)
        server.writes.clear()
        if following is None:
            driver.release({})
        else:
            with pytest.raises(ModbusError) as failure:
                driver.apply(following, {})
            assert failure.value.reason == 'forcible_foreign'
        assert not server.writes
        # The other control has ended.
        server.holdings.update({13050: 0, 13080: 0})
        driver.release({})
        assert not server.writes


def test_another_control_that_began_since_the_last_look_is_left_alone_by_a_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(FREE, {})
        advance(5)
        server.holdings.update({13050: 2, 13051: 0xBB})
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes


def test_another_control_right_after_the_start_of_a_charge_keeps_its_power():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.holdings.update({13050: 2, 13051: 0xBB, 13052: 2000})
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('register', [13051, 13050])
@pytest.mark.parametrize('failure', ['lost', 'landed'])
def test_a_charge_goes_on_at_once_after_a_lost_telegram(register, failure):
    with controlled(solar=0) as (driver, server, advance):
        # Lost while it starts.
        server.refused[register] = failure
        with pytest.raises(OSError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        driver.apply(CHARGE, {})
        assert server.battery == 4000
        advance(5)
        # Lost while it ends.
        server.refused[register] = failure
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        server.refused.clear()
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_refused_power_is_no_failure_of_the_control():
    with controlled(solar=0) as (driver, server, _):
        server.refused[13052] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and server.holdings[13050] == 0


def test_a_cold_battery_is_charged_with_what_it_takes():
    with controlled(solar=0) as (driver, server, advance):
        def cold(amps):
            server.inputs[5635] = amps
            server.refused[13052] = {value: 4 for value in range(amps * 300 + 1, 10001)}
            advance(plugin.SETTINGS_MAX_AGE_S, reads=False)
        cold(10)
        assert sent(server, driver, CHARGE) == [(13052, 3000), *STARTED[1:]]
        assert server.battery == 3000
        advance(5)
        assert sent(server, driver, CHARGE) == []
        cold(8)
        driver.apply(CHARGE, {})
        # 4000 W three times, then 3000 and 2400 W.
        assert server.battery == 2400 and attempts(server, 13052) == 5
        cold(30)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_running_charge_ends_when_the_device_refuses_another_power():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.writes.clear()
        server.refused[13052] = 4
        # More has time, also when the battery takes less than that.
        for amperes in (16, 100):
            server.inputs[5635] = amperes
            driver.connection.settings.clear()
            driver.apply(BatteryCommand('grid_charge', 6000), {})
            assert not server.writes and server.battery == 4000
        # Less has not: the import limit may ask for it.
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 2000), {})
        assert server.writes == STOPPED


def test_a_charge_whose_start_was_not_answered_is_ended_by_the_release():
    with controlled(solar=0) as (driver, server, _):
        server.refused[13051] = 'lost'
        with pytest.raises(OSError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        server.writes.clear()
        driver.release({})
        assert server.writes == STOPPED


def test_a_grid_charge_leaves_a_limit_of_another_control_alone():
    with controlled(holdings={33048: 1}, solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == STARTED
        advance(5)
        assert sent(server, driver, CHARGE) == []


def test_a_charge_without_effect_is_given_up_and_a_working_one_clears_the_count():
    with controlled(solar=0) as (driver, server, advance):
        def attempt():
            with pytest.raises(GridChargeUnavailable):
                for _ in range(0, plugin.START_S + 20, 10):
                    driver.apply(CHARGE, {})
                    advance(10)
            assert server.holdings[13050] == 0
            advance(plugin.RETRY_S)
        for _ in range(3):
            server.follows = False
            for _ in range(plugin.ATTEMPTS - 1):
                attempt()
            server.follows = True
            driver.apply(CHARGE, {})
            advance(5)
            driver.apply(FREE, {})
        assert driver.grid_charge_available
        server.follows = False
        for _ in range(plugin.ATTEMPTS):
            attempt()
        assert not driver.grid_charge_available


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled({13023: 1000}, solar=0) as (driver, server, advance):
        server.follows = False
        for _ in range(0, 2 * plugin.START_S, 10):
            driver.apply(CHARGE, {})
            advance(10)


def test_a_charge_never_asks_for_more_than_the_inverter_is_rated_for():
    with controlled({5635: 0, 5636: 0}, solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', 10600))[0] == (13052, 10000)


def test_a_charge_stays_within_the_limit_of_the_device():
    with controlled(holdings={33047: 500}, solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', 8000))[0] == (13052, 5000)


def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


def test_a_tiny_grid_charge_holds_the_battery_instead():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('grid_charge', 50, 5000), {})
        assert server.holdings[13050] == 0 and limits(server) == (5, 1)


def test_the_limits_reported_to_the_planning_follow_battery_and_device():
    with controlled(holdings={33048: 500}) as (driver, server, advance):
        assert driver.power_limits({}) == (9000, 5000)
        driver.apply(HOLD, {})
        assert driver.power_limits({}) == (9000, 5000)  # The own limits, not those just set.
        server.inputs[5635] = 5
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert driver.power_limits({}) == (1500, 5000)
        # A full battery reports 0 A for charging: that is no limit.
        for amps in (0, UNSET):
            server.inputs[5635] = amps
            advance(plugin.SETTINGS_MAX_AGE_S)
            assert driver.power_limits({}) == (10600, 5000)


def test_every_write_is_reported_in_watts_with_its_name():
    with controlled(solar=0) as (driver, _, _):
        # Only the heartbeat is no stored setting.
        assert driver.write_durability.volatile == {'remote_timeout'}
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        driver.apply(BatteryCommand('limits', 2000, 10600), {})
        driver.apply(CHARGE, {})
        assert reported[:2] == [('max_charge_power', 10600), ('max_charge_power', 2000)]
        assert reported[-4:] == [('forcible_charge_power', 4000), ('forcible_command', 0xAA), ('operating_mode', 3),
                                 ('remote_timeout', 60)]
