"""VARTA storages: register profile, models, limits that expire and foreign control over a local Modbus TCP emulator."""
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import varta_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device, modbus_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.common import NOW, instruction, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.storage_group import storage_group
from helpers.varta_modbus import POWERS, STEP_S, varta

DISCHARGE, CHARGE = 1074, 1075
FREE, HOLD = BatteryCommand('limits', 4000, 4000), BatteryCommand('block_discharge', 4000, 0)
REST, GRID = BatteryCommand('limits', 0, 0), BatteryCommand('grid_charge', 3000)
SUNNY = {'solar': 5000, 'house': 500}
LIFTED = [(DISCHARGE, 4000), (CHARGE, 4000)]
OWN = {'max_discharge_power': 4000, 'max_charge_power': 4000}


class Site:
    """A driver that may control, its storage, and a clock that only moves on demand and while the driver waits."""

    def __init__(self, driver, server):
        self.driver, self.server, self.now = driver, server, 1000.

    def advance(self, seconds):
        self.now += seconds
        self.server.tick(seconds)

    def set(self, **state):
        self.server.__dict__.update(state)
        self.server.balance()

    def look(self):
        return self.driver.read({}, NOW + timedelta(seconds=self.now))

    def over(self):
        """The storage has shown for long enough that nothing limits it; only then the mark goes."""
        self.look()
        assert self.driver.limits_held is True
        self.run_looks(plugin.CONFIRM_S)
        return self.driver.limits_held is False

    def run_looks(self, seconds):
        for _ in range(0, seconds, 5):
            self.advance(5)
            self.look()

    def cycle(self, command, every=5):
        """One cycle of control: read, command, wait."""
        began = self.now
        try:
            self.driver.read({}, NOW)
            self.driver.apply(command, {})
        finally:
            self.advance(max(0, began + every - self.now))

    def run(self, command, seconds, every=5):
        for _ in range(0, seconds, every):
            self.cycle(command, every)

    def sent(self, command):
        self.server.writes.clear()
        self.cycle(command)
        return list(self.server.writes)

    def restart(self, held=None, settings=None, **options):
        """Another driver for the same device, which knows only the mark and the settings kept by control."""
        held = self.driver.limits_held if held is None else held
        settings = self.driver.held_settings if settings is None else settings
        self.driver.client.close()
        self.driver = BATTERY_DRIVERS['varta_modbus'](None, {
            'host': '127.0.0.1', 'port': self.driver.client.port, 'remote_control': True, **POWERS, **options})
        self.driver.client.pause = 0
        self.driver.limits_held, self.driver.held_settings = held, settings

    def refused(self, command, reason, seconds=0):
        """The command fails for good with this reason, for ``seconds`` only for the moment."""
        for _ in range(0, seconds, 5):
            with pytest.raises(OSError) as failure:
                self.cycle(command)
            assert brief_device_failure(failure.value), failure.value
        with pytest.raises(ModbusError) as failure:
            self.cycle(command)
        assert failure.value.reason == reason and not brief_device_failure(failure.value)


@contextmanager
def controlled(state=None, pause=False, **options):
    """``pause``: keep the pause between two requests, the clock moves on meanwhile."""
    with varta(state, pause=pause, remote_control=True, **options) as (driver, server):
        site = Site(driver, server)
        with patch.object(plugin, 'monotonic', side_effect=lambda: site.now), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: site.now), \
                patch.object(modbus_tcp, 'monotonic', side_effect=lambda: site.now), \
                patch.object(modbus_tcp, 'sleep', side_effect=site.advance):
            yield site
        site.driver.client.close()
        # Only the two limits, never a value that the storage ignores.
        assert all(register in (DISCHARGE, CHARGE) and (watts == 0 or 500 <= watts <= 5000)
                   for register, watts in server.writes)


# Reading

@pytest.mark.parametrize('state,charge,discharge,grid', [
    (SUNNY, 4000, 0, -500), ({'house': 1500}, 0, 1500, 0), ({'house': 6000}, 0, 4000, 2000)])
def test_battery_and_grid_power_have_canonical_signs(state, charge, discharge, grid):
    with varta(state) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, charge, discharge)
        assert {key: item.value for key, item in value.measurements.items()} == {'grid': grid}
        assert not driver.provides_site_consumption and not driver._source_problems and not server.writes


@pytest.mark.parametrize('register,word,missing', [
    (1068, 65535, {'battery_soc'}), (1066, 32768, {'battery_charge', 'battery_discharge'}), (1078, 32768, {'grid'})])
def test_a_value_that_is_not_available_is_missing_and_named(register, word, missing):
    with varta() as (driver, server):
        server.reported[register] = word
        value = driver.read({}, NOW)
        reported = {'battery_soc': value.soc, 'battery_charge': value.charge, 'battery_discharge': value.discharge,
                    'grid': value.measurements['grid'].value}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_backup_operation_is_reported_until_the_storage_runs_with_the_grid_again():
    with varta() as (driver, server):
        # No state means operation with the grid, except that islanding is over.
        for minute, (state, mode) in enumerate((
                (1, None), (5, None), (7, 'backup'), (0, 'backup'), (5, 'backup'), (3, 'grid'), (6, 'grid'),
                (7, 'backup'), (4, 'grid'))):
            server.state = state
            server.balance()
            # Also when the storage is asked again what it is.
            driver.connection.identified = driver.connection.look = None
            now = NOW + timedelta(minutes=minute)
            supply = driver.read({}, now).power_supply
            assert (supply and supply.mode) == mode
            assert supply is None or timedelta(0) <= now - supply.sample < timedelta(seconds=5)


def test_only_backup_pauses_the_control_not_a_state_that_tells_nothing_about_the_grid():
    with temporary_project_directory() as directory, varta() as (driver, server):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        paused = []
        for clock, state in enumerate((1, 5, 0, 2, 7, 5, 0, 3, 5, 6, 4), 1):
            server.state, driver.connection.look = state, None
            server.balance()
            now = NOW + timedelta(minutes=clock)
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, 60 * clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 4 + [True] * 3 + [False] * 4


def test_everything_of_a_cycle_comes_from_one_request():
    with controlled({'house': 1500}) as site:
        site.run(FREE, 30)
        assert site.server.requests == [(3, 1000, 17), (3, 1051, 1), (3, 2066, 1), (3, 1083, 1)] + [(3, 1065, 14)] * 6


def test_a_second_read_in_the_same_cycle_asks_nothing_and_keeps_the_time_of_the_first():
    with controlled({'state': 7}) as site:
        site.driver.read({}, NOW)
        site.advance(2)
        count = len(site.server.requests)
        value = site.driver.read({}, NOW)
        assert value.soc_sample == value.power_supply.sample == NOW - timedelta(seconds=2)
        assert len(site.server.requests) == count


@pytest.mark.parametrize('block,requests', [(13, [(1065, 11), (1078, 1)]), (7, [(1065, 7), (1078, 1)])])
def test_a_storage_that_returns_less_at_once_is_asked_in_parts(block, requests):
    with varta({'block': block, 'limited': block > 7, **SUNNY}) as (driver, server):
        driver.read({}, NOW)
        # The next cycle knows how much the storage returns.
        driver.connection.look = driver.connection.look._replace(at=0)
        server.requests.clear()
        assert driver.read({}, NOW).measurements['grid'].value == -500
        assert [(register, count) for _, register, count in server.requests] == requests


def test_without_the_grid_meter_no_grid_is_offered():
    with varta({'block': 11}, grid_meter_enabled=False) as (driver, server):
        assert not driver.read({}, NOW).measurements and (3, 1078, 1) not in server.requests


def test_a_pulse_neo_tells_the_scale_of_its_values():
    with varta({'model': 'neo', 'exponents': {2066: 1, 2078: -1, 2071: 0}, 'house': 1500}) as (driver, server):
        server.reported.update({1066: 65536 - 150, 1078: 20})
        value = driver.read({}, NOW)
        assert (value.discharge, value.measurements['grid'].value) == (1500, -2)


@pytest.mark.parametrize('state', [
    {'model': 'link'}, {'model': 'flex', 'capacity': 7500}, {'firmware': 'NO DIGITS'}, {'firmware': '\x01\x02'},
    {'model': 'neo', 'exponents': {2066: 12}}])
def test_another_device_is_refused(state):
    with varta(state) as (driver, _):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


def test_a_storage_that_is_busy_while_it_is_asked_what_it_is_fails_only_for_the_moment():
    with varta() as (driver, server):
        server.errors[1000] = 6
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)
        server.errors.clear()
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('register', [1000, 1051, 1065])
def test_an_answer_of_only_zeros_is_a_brief_failure(register):
    with varta() as (driver, server):
        server.empty[register] = 1
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('state,expected', [
    ({}, BatteryNameplate(6500, hybrid=False)), (SUNNY, BatteryNameplate(6500, hybrid=False, grid_meter=True)),
    ({'capacity': 0}, BatteryNameplate(hybrid=False))])
def test_the_setup_learns_the_installed_capacity(state, expected):
    with varta(state) as (driver, server):
        assert driver.nameplate() == expected and not driver.client.connected and not server.writes


# Commands

def test_control_is_off_by_default():
    with varta() as (driver, server):
        for command in (FREE, HOLD, GRID):
            with pytest.raises(UnsupportedFeature):
                driver.apply(command, {})
        driver.release({})
        assert not server.requests and driver.power_limits({}) is None


@pytest.mark.parametrize('missing', POWERS)
@pytest.mark.parametrize('value', [None, 0, 499, 40000])
def test_control_needs_the_highest_powers_of_the_battery(missing, value):
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['varta_modbus'](None, {'host': '192.0.2.10', 'remote_control': True, **POWERS, missing: value})
    assert failure.value.parameter == missing


def test_a_group_of_storages_learns_the_highest_powers_of_the_battery():
    with controlled(battery_charge_power=3000) as site:
        assert site.driver.power_limits({}) == (3000, 4000) and not site.server.requests


@pytest.mark.parametrize('command', [FREE, BatteryCommand('limits', 9000, 5000)])
def test_full_power_in_both_directions_leaves_the_storage_alone(command):
    with controlled() as site:
        site.run(command, 300)
        assert not site.server.writes and site.driver.limits_held is False


@pytest.mark.parametrize('state,command,power,limits', [
    ({}, HOLD, 0, [0, None]), (SUNNY, HOLD, 4000, [0, None]),
    ({}, BatteryCommand('block_discharge', 4000, 4000), 0, [0, None]),
    (SUNNY, REST, 0, [0, 0]), ({'house': 3000}, REST, 0, [0, 0]),
    ({'house': 3000}, BatteryCommand('limits', 4000, 1200), -1200, [1200, None]),
    (SUNNY, BatteryCommand('limits', 700, 4000), 700, [None, 700]),
    # The storage ignores less than 500 W: it rests instead of using more than allowed.
    ({'house': 3000}, BatteryCommand('limits', 4000, 499), 0, [0, None]),
    (SUNNY, BatteryCommand('limits', 300, 4000), 0, [None, 0]),
    ({'house': 3000}, BatteryCommand('limits', 499.9, 500.7), -500, [500, 0])])
def test_limits_hold_as_long_as_they_are_commanded(state, command, power, limits):
    with controlled(state) as site:
        site.cycle(command)
        site.server.charged = site.server.discharged = 0
        site.run(command, 900)
        assert (site.server.power, site.server.limits) == (power, limits)
        assert site.server.charged + site.server.discharged == pytest.approx(abs(power) / 4)


def test_charging_from_the_grid_is_not_possible_and_the_charge_is_held_instead():
    with controlled() as site:
        assert site.driver.features.grid_charge and not site.driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            site.driver.apply(GRID, {})
        assert not site.server.requests


def test_the_highest_power_is_allowed_again_at_once_and_then_nothing_more_is_sent():
    with controlled({'house': 3000}) as site:
        site.run(HOLD, 60)
        assert site.sent(FREE) == [(DISCHARGE, 4000)] and site.server.power == -3000
        assert site.over()
        site.server.writes.clear()
        site.run(FREE, 300)
        assert not site.server.writes and site.server.limits == [None, None]


@pytest.mark.parametrize('delay,cycles', [(0, 1), (8, 2), (60, 12)])
def test_the_lower_limit_is_sent_first_and_the_higher_one_once_the_storage_shows_it(delay, cycles):
    with controlled({**SUNNY, 'delay': delay}) as site:
        site.run(BatteryCommand('limits', 1000, 0), 70)
        changed = BatteryCommand('limits', 0, 2000)
        assert site.sent(changed) == [(CHARGE, 0)]
        site.run(changed, 5 * cycles - 5)
        assert site.server.limits == [0, 0] and site.sent(changed) == [(DISCHARGE, 2000)]


def test_small_changes_wait_for_the_next_renewal():
    with controlled(SUNNY) as site:
        assert site.sent(BatteryCommand('limits', 1000, 4000)) == [(CHARGE, 1000)]
        assert site.sent(BatteryCommand('limits', 1099, 4000)) == [] == site.sent(BatteryCommand('limits', 901, 4000))
        site.advance(plugin.RENEW_S)
        assert site.sent(BatteryCommand('limits', 950, 4000)) == [(CHARGE, 950)]
        assert site.sent(BatteryCommand('limits', 1050, 4000)) == [(CHARGE, 1050)]
        assert site.sent(BatteryCommand('limits', 950, 4000)) == [(CHARGE, 950)]


# Countdown and pace

def test_limits_are_renewed_well_before_they_expire_and_one_at_a_time():
    with controlled(SUNNY, pause=True) as site:
        most, least = 0, 120
        site.run(REST, 10)
        for _ in range(120):
            site.server.requests.clear()
            site.cycle(REST)
            most, least = max(most, len(site.server.requests)), min(least, site.server.countdown)
        assert (most, site.server.power) == (2, 0) and least > 70
        assert not site.server.hasty and 28 <= len(site.server.writes) <= 32


def test_a_cycle_never_needs_more_than_three_requests():
    with controlled(SUNNY, pause=True) as site:
        site.cycle(FREE)
        for command in (HOLD, REST, BatteryCommand('limits', 2000, 1000), REST, FREE) * 3:
            site.server.requests.clear()
            site.cycle(command)
            assert len(site.server.requests) <= 3
        assert not site.server.hasty


@pytest.mark.parametrize('lag,delay', [(0, 0), (3, 0), (3, 60)])
@pytest.mark.parametrize('other', [BatteryCommand('limits', 2000, 2000), HOLD, FREE])
def test_limits_that_change_with_every_command_are_kept_up(other, lag, delay):
    with controlled({**SUNNY, 'lag': lag, 'delay': delay}, pause=True) as site:
        site.cycle(FREE)
        site.server.requests.clear()
        for step in range(120):
            site.cycle(other if step % 2 else BatteryCommand('limits', 1000, 0 if other is HOLD else 3000))
        # Only now and then another look at the countdown, a few more when a write takes effect late.
        assert len([register for _, register, _ in site.server.requests if register == 1065]) <= 128 + 3 * lag
        site.run(HOLD, 300)
        assert site.server.limits[0] == 0 and not site.server.hasty


@pytest.mark.parametrize('first', [120, 115, 59])
@pytest.mark.parametrize('other', [BatteryCommand('limits', 2000, 2000), HOLD, FREE])
def test_a_countdown_that_does_not_run_is_noticed_although_the_limits_change_with_every_command(first, other):
    with controlled({**SUNNY, 'counts': False, 'first': first}, pause=True) as site:
        with pytest.raises(ModbusError) as failure:
            for step in range(60):
                site.cycle(other if step % 2 else BatteryCommand('limits', 1000, 0 if other is HOLD else 3000))
        assert failure.value.reason == 'limits_unsupported'


def test_without_commands_the_storage_regulates_alone_after_two_minutes():
    with controlled() as site:
        site.run(HOLD, 30)
        site.advance(site.server.countdown - 1)
        assert site.server.power == 0
        site.advance(1)
        assert site.server.power == -1500
        site.advance(60)
        # The next command takes over again; the time in between is no failure.
        assert site.sent(HOLD) == [(DISCHARGE, 0)] and site.server.power == 0
        # What the storage has dropped needs no lifting.
        site.advance(200)
        assert site.sent(FREE) == [] and site.driver.limits_held is False


@pytest.mark.parametrize('every,blocked', [(30, True), (55, True), (110, True), (150, False)])
@pytest.mark.parametrize('delay', [0, 60])
def test_slow_regulation_holds_until_the_storage_drops_the_limit(every, blocked, delay):
    with controlled({'delay': delay}, pause=True) as site:
        site.cycle(HOLD, every)
        site.server.discharged = 0
        site.run(HOLD, 20 * every, every)
        assert (site.server.discharged < 1) is blocked


def test_a_countdown_that_is_nearly_over_is_renewed_early():
    with controlled() as site:
        site.cycle(HOLD)
        site.server.countdown = 50
        site.advance(5)
        assert site.sent(HOLD) == []
        site.advance(5)
        assert site.sent(HOLD) == [(DISCHARGE, 0)]


@pytest.mark.parametrize('state,every', [
    ({'counts': False}, 5), ({'counts': False}, 150), ({'counts': False, 'first': 118}, 5),
    ({'counts': False, 'first': 59}, 5)])
def test_a_countdown_that_does_not_run_ends_control(state, every):
    with controlled(pause=True) as site:
        site.cycle(FREE)
        site.set(**state)
        began, most = site.now, 0
        with pytest.raises(ModbusError) as failure:
            for _ in range(0, 1000, every):
                site.server.requests.clear()
                site.cycle(HOLD, every)
                most = max(most, len(site.server.requests))
        assert failure.value.reason == 'limits_unsupported' and most <= 5
        assert plugin.TIMER_S <= site.now - began <= plugin.TIMER_S + 4 * every


def test_a_countdown_that_stops_running_ends_control_and_the_limits_can_still_be_lifted():
    with controlled() as site:
        site.run(HOLD, 60)
        site.set(counts=False, first=59)
        site.run(HOLD, 100)
        assert site.sent(FREE) == [(DISCHARGE, 4000)]
        with pytest.raises(ModbusError) as failure:
            site.run(HOLD, 300)
        assert failure.value.reason == 'limits_unsupported'
        site.driver.release({})
        assert site.server.power == -1500


# Late, lost and refused answers

@pytest.mark.parametrize('delay', [8, 60])
@pytest.mark.parametrize('lag', [0, 3])
def test_a_storage_that_shows_its_values_late_is_controlled_without_failure(delay, lag):
    with controlled({'house': 3000, 'delay': delay, 'lag': lag}) as site:
        for command, power in ((HOLD, 0), (BatteryCommand('limits', 4000, 1000), -1000), (REST, 0), (FREE, -3000)) * 3:
            site.run(command, 300)
            assert site.server.power == power


@pytest.mark.parametrize('settings', [None, {}])
@pytest.mark.parametrize('apart', [False, True])
def test_the_own_limits_of_the_storage_may_be_lower_than_the_highest_powers_entered(apart, settings):
    powers = {'battery_charge_power': 5000, 'battery_discharge_power': 5000}
    with controlled({'apart': apart}, **powers) as site:
        full, hold = BatteryCommand('limits', 5000, 5000), BatteryCommand('block_discharge', 5000, 0)
        for command in (full, REST, hold, full, BatteryCommand('limits', 4000, 4000), hold):
            site.run(command, 300)
        site.restart(settings=settings, **powers)
        site.server.writes.clear()
        site.run(hold, 600)
        assert len([item for item in site.server.writes if item[0] == CHARGE]) == 1
        assert site.server.power == 0 and not site.driver.foreign


@pytest.mark.parametrize('way', ['lost', 'landed', 6])
def test_a_command_that_failed_briefly_is_repeated(way):
    with controlled() as site:
        site.server.errors[DISCHARGE] = way
        with pytest.raises(OSError) as failure:
            site.cycle(HOLD)
        assert brief_device_failure(failure.value) and site.driver.limits_held is True
        site.server.errors.clear()
        site.server.writes.clear()
        assert site.sent(HOLD) == [(DISCHARGE, 0)] and site.server.power == 0


@pytest.mark.parametrize('way', ['empty', 'lost'])
def test_a_failed_read_does_not_end_the_limit(way):
    with controlled() as site:
        site.run(HOLD, 30)
        (site.server.empty if way == 'empty' else site.server.errors).update({1065: 2 if way == 'empty' else 'lost'})
        with pytest.raises(OSError) as failure:
            site.driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        site.server.empty.clear()
        site.server.errors.clear()
        site.run(HOLD, 300)
        assert site.server.discharged < 1


def test_a_limit_refused_for_a_moment_is_repeated_and_one_refused_for_long_ends_control():
    with controlled() as site:
        site.cycle(FREE)
        site.server.errors[DISCHARGE] = 4
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.advance(5)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.reason == 'rejected' and not brief_device_failure(failure.value)
        assert site.driver.limits_held is False and not site.driver.sent
        site.server.errors.clear()
        site.cycle(HOLD)
        assert site.server.power == 0 and 'refused' not in site.driver.since


def test_a_higher_limit_that_is_refused_does_not_stop_the_other_and_is_sent_again_later():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 4000), 45)
        site.server.errors[CHARGE] = 3
        raised = BatteryCommand('limits', 2000, 0)
        assert site.sent(raised) == [(DISCHARGE, 0)]
        for _ in range(5):
            site.cycle(raised)
            assert site.driver.read_diagnostics['failure'] is None
        assert site.server.limits == [0, 1000]
        site.server.errors.clear()
        assert site.sent(raised) == [(CHARGE, 2000)]


def test_a_block_after_a_refused_limit_is_lifted_at_once():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 4000), 10)
        site.server.errors[CHARGE] = 3
        site.cycle(FREE)
        site.server.errors.clear()
        site.cycle(REST)
        site.cycle(FREE)
        assert site.server.power == 4000 and site.over()


@pytest.mark.parametrize('state,highest,watts', [
    ({}, 4000, 0), ({}, 5000, 0), ({'apart': True}, 5000, 4000), ({'delay': 60}, 4000, 0)])
def test_a_lifted_limit_is_not_sent_again_while_the_other_is_renewed(state, highest, watts):
    lifted = BatteryCommand('limits', 0, highest)
    with controlled({**SUNNY, **state}, battery_discharge_power=highest) as site:
        site.run(BatteryCommand('limits', 0, watts), 60)
        site.server.writes.clear()
        site.run(lifted, 300)
        assert [item for item in site.server.writes if item[0] == DISCHARGE] == [(DISCHARGE, highest)]
        # A limit of somebody else is not lifted either.
        site.server.write(DISCHARGE, 65536 - 2000)
        site.run(lifted, 10)
        assert site.server.limits == [2000, 0]


def test_limits_the_storage_keeps_although_it_confirmed_the_highest_powers_are_lifted_once_more():
    with controlled() as site:
        site.run(REST, 60)
        site.server.ignored = 2
        assert site.sent(FREE) == LIFTED
        site.server.writes.clear()
        site.run(FREE, 60)
        assert not site.server.writes and site.driver.limits_held is True
        site.run(FREE, 300)
        assert site.server.writes == LIFTED and site.server.limits == [None, None]
        assert site.driver.limits_held is False


@pytest.mark.parametrize('delay', [0, 60])
def test_a_limit_whose_answer_was_lost_is_lifted_when_none_is_needed_any_more(delay):
    with controlled({'delay': delay}) as site:
        site.cycle(FREE)
        site.server.errors[DISCHARGE] = 'landed'
        with pytest.raises(OSError):
            site.cycle(HOLD)
        site.server.errors.clear()
        assert site.sent(FREE) == [(DISCHARGE, 4000)] and site.server.power == -1500


def test_a_limit_the_storage_keeps_although_it_confirmed_the_higher_one_is_lifted_again():
    with controlled({'house': 3000}) as site:
        site.run(REST, 60)
        site.server.ignored = 1
        site.run(BatteryCommand('limits', 0, 4000), 300)
        assert site.server.limits == [4000, 0] and site.server.power == -3000


@pytest.mark.parametrize('ignored', [1, 2])
def test_a_limit_that_was_confirmed_but_not_carried_out_is_sent_again(ignored):
    with controlled({'ignored': ignored}) as site:
        site.run(HOLD, 15 * ignored + 5)
        assert site.server.power == 0


def test_a_limit_not_carried_out_is_sent_again_although_the_other_keeps_the_countdown_running():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 4000), 10)
        site.server.ignored = 1
        site.run(BatteryCommand('limits', 1000, 0), 20)
        assert site.server.limits == [0, 1000]


@pytest.mark.parametrize('restart,over,watts', [
    (True, False, 0), (False, True, 0), (True, True, 0), (False, True, 1000)])
def test_a_limit_that_is_still_shown_is_never_taken_for_a_value_of_the_storage_itself(restart, over, watts):
    with controlled({'house': 3000}) as site:
        limited = BatteryCommand('limits', watts, watts)
        site.run(limited, 60)
        if restart:
            site.restart()
        if over:
            # The countdown is over, the limits are shown for one more look.
            site.server.reported[1073] = 0
            site.driver.read({}, NOW)
            site.server.reported.clear()
        site.run(limited, 60)
        site.server.ignored = 1
        site.run(BatteryCommand('limits', watts, 4000), 300)
        assert site.server.limits == [4000, watts] and site.server.power == -3000


@pytest.mark.parametrize('way', ['lost', 'landed'])
def test_a_higher_limit_without_an_answer_is_sent_again_with_the_next_command(way):
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 4000), 10)
        site.server.errors[CHARGE] = way
        with pytest.raises(OSError) as failure:
            site.cycle(FREE)
        assert brief_device_failure(failure.value)
        site.server.errors.clear()
        assert site.sent(FREE) == [(CHARGE, 4000)] and site.over()


def test_the_lower_limit_stays_in_effect_while_a_higher_one_is_refused():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 4000), 10)
        send = site.driver.connection.send

        def refuse(register, value, stage):
            if value == 2000:
                raise ModbusError('refused', exception_code=3, reason='rejected')
            send(register, value, stage)
        with patch.object(site.driver.connection, 'send', refuse):
            site.run(BatteryCommand('limits', 2000, 4000), 600)
            assert site.server.limits == [None, 1000]
        site.run(BatteryCommand('limits', 2000, 4000), 60)
        assert site.server.limits == [None, 2000]


# Release and restart

def test_the_release_allows_the_highest_powers_once():
    with controlled(SUNNY) as site:
        site.run(REST, 30)
        site.server.writes.clear()
        site.driver.release({})
        assert site.server.writes == LIFTED and site.server.power == 4000 and site.over()
        site.server.requests.clear()
        site.driver.release({})
        assert not site.server.requests


def test_the_release_also_lifts_a_limit_the_storage_kept_although_it_confirmed_the_higher_one():
    with controlled(SUNNY) as site:
        site.run(REST, 60)
        site.server.ignored = 1
        site.cycle(BatteryCommand('limits', 4000, 0))
        site.driver.release({})
        assert site.server.power == 4000 and site.over()


@pytest.mark.parametrize('register,failure', [
    (DISCHARGE, 'lost'), (DISCHARGE, 'landed'), (DISCHARGE, 6), (1065, 'lost'), (1065, 'empty')])
def test_a_release_that_failed_is_repeated(register, failure):
    with controlled() as site:
        site.run(HOLD, 30)
        (site.server.empty if failure == 'empty' else site.server.errors).update(
            {register: 1 if failure == 'empty' else failure})
        with pytest.raises(OSError):
            site.driver.release({})
        assert site.driver.limits_held is True
        site.server.errors.clear()
        site.driver.release({})
        assert site.server.power == -1500 and site.over()


@pytest.mark.parametrize('delay', [0, 60])
def test_a_refused_release_waits_until_the_storage_drops_the_limits(delay):
    with controlled({'delay': delay}) as site:
        site.run(HOLD, 30)
        site.server.errors[DISCHARGE] = 3
        while site.server.countdown:
            with pytest.raises(ModbusError):
                site.driver.release({})
            site.advance(5)
        site.advance(delay)
        site.driver.release({})
        assert site.driver.limits_held is False and site.server.power == -1500


def test_after_control_was_switched_off_the_limits_expire_without_a_write():
    with controlled() as site:
        site.run(HOLD, 30)
        site.restart(remote_control=False)
        site.server.writes.clear()
        with pytest.raises(DeviceReadError):
            site.driver.release({})
        site.advance(120)
        site.driver.release({})
        assert site.driver.limits_held is False and not site.server.writes


def test_limits_that_do_not_expire_are_not_taken_for_released():
    with controlled({'counts': False}) as site:
        site.run(HOLD, 30)
        site.restart(remote_control=False)
        for _ in range(10):
            with pytest.raises(DeviceReadError):
                site.driver.release({})
            site.advance(60)
        assert site.driver.limits_held is True


def test_a_storage_that_does_not_show_its_limits_yet_is_not_taken_for_released():
    with controlled({'delay': 60}) as site:
        site.run(HOLD, 10)
        site.restart(remote_control=False)
        while site.server.countdown:
            with pytest.raises(DeviceReadError):
                site.driver.release({})
            site.advance(5)
        site.advance(60)
        site.driver.release({})


@pytest.mark.parametrize('held', [True, 'unknown'])
def test_limits_from_before_a_restart_are_lifted_or_replaced(held):
    with controlled(SUNNY) as site:
        for command, expected, later in ((HOLD, [(DISCHARGE, 0)], [(CHARGE, 4000)]), (FREE, LIFTED, [])):
            site.run(REST, 30)
            site.restart(held)
            if held == 'unknown':
                site.driver.limits_held = None
            assert site.sent(command) == expected and site.sent(command) == later
            assert site.over() is (command is FREE)


@pytest.mark.parametrize('delay', [0, 60])
@pytest.mark.parametrize('release', [True, False])
def test_a_countdown_from_before_a_restart_is_not_taken_for_another_control(release, delay):
    with controlled({'delay': delay}) as site:
        site.run(HOLD, 10)
        if release:
            site.driver.release({})
        site.restart()
        for _ in range(6):
            site.run(HOLD, 60)
            site.run(FREE, 60)
        assert not site.driver.foreign


# What must not be controlled

@pytest.mark.parametrize('state,reason,seconds', [
    ({'model': 'pulse'}, 'control_unsupported', 0), ({'version': 14}, 'control_unsupported', 0),
    ({'limited': False}, 'limits_unsupported', 20)])
def test_a_storage_without_a_known_way_to_control_it_is_only_read(state, reason, seconds):
    with controlled(state) as site:
        site.refused(HOLD, reason, seconds)
        assert site.driver.read({}, NOW).soc == 50 and not site.server.writes and site.driver.limits_held is False


@pytest.mark.parametrize('reported', [{1073: 300}, {1074: 500}])
def test_limits_that_make_no_sense_are_not_touched(reported):
    with controlled() as site:
        site.server.reported.update(reported)
        site.refused(HOLD, 'limits_unsupported', plugin.DOUBT_S)
        assert not site.server.writes


@pytest.mark.parametrize('block', [14, 7])
def test_the_limits_missing_for_a_moment_do_not_end_control(block):
    with controlled({'block': block}) as site:
        site.run(HOLD, 30)
        for state in ({'limited': False}, {'empty': {1073: 1 if block == 7 else 0}}):
            site.set(**state)
            if state.get('empty') != {1073: 0}:
                with pytest.raises(DeviceReadError):
                    site.cycle(HOLD)
            site.set(limited=True)
            site.cycle(HOLD)
            assert site.driver.connection.layout == (0 if block == 14 else 2) and site.server.power == 0


@pytest.mark.parametrize('model', ['element', 'neo'])
def test_an_element_and_a_pulse_neo_are_controlled(model):
    with controlled({'model': model}) as site:
        site.run(HOLD, 300)
        assert site.server.power == 0


@pytest.mark.parametrize('state', [0, 5, 6, 7])
def test_a_storage_that_is_not_ready_pauses_control(state):
    with controlled({'state': state}) as site:
        with pytest.raises(ModbusError) as failure:
            site.cycle(HOLD)
        assert failure.value.reason == 'storage_not_ready' and pauses_control(failure.value) and not site.server.writes


@pytest.mark.parametrize('command', [FREE, HOLD])
def test_a_running_limit_of_another_control_is_noticed_before_the_first_command(command):
    with controlled() as site:
        for _ in range(50):
            site.server.write(DISCHARGE, 0)
            site.driver.read({}, NOW)
            site.advance(5)
        site.refused(command, 'forcible_foreign')
        assert not site.server.writes
        # Once it has ended, control can be taken over.
        for _ in range(90):
            site.driver.read({}, NOW)
            site.advance(5)
        site.cycle(command)


@pytest.mark.parametrize('watts', [2000, 4000])
def test_another_control_that_writes_in_between_is_noticed(watts):
    with controlled({'house': 3000}) as site:
        site.run(HOLD, 200)
        with pytest.raises(ModbusError) as failure:
            for _ in range(5):
                site.server.write(DISCHARGE, 65536 - watts)
                site.run(HOLD, 60)
        assert failure.value.reason == 'forcible_foreign'


@pytest.mark.parametrize('ours,seconds,watts', [(HOLD, 0, 0), (FREE, 0, 0), (FREE, 300, 0), (FREE, 300, 4000)])
def test_another_control_that_writes_the_other_limit_is_noticed(ours, seconds, watts):
    with controlled() as site:
        site.run(HOLD, 200)
        site.run(ours, seconds)
        with pytest.raises(ModbusError) as failure:
            for _ in range(50):
                site.server.write(CHARGE, watts)
                site.cycle(ours)
        assert failure.value.reason == 'forcible_foreign'


@pytest.mark.parametrize('command,forced', [(HOLD, -2000), (REST, 2000)])
def test_a_limit_without_effect_ends_control_and_an_effect_forgives(command, forced):
    with controlled(SUNNY) as site:
        site.run(command, 30)
        site.set(forced=forced)
        site.run(command, 100)
        site.set(forced=0)
        site.run(command, 10)
        site.set(forced=forced)
        site.run(command, plugin.EFFECT_S)
        site.refused(command, 'battery_not_following')


@pytest.mark.parametrize('command,power', [
    (REST, 4000), (REST, -4000), (HOLD, -4000), (BatteryCommand('limits', 1000, 1000), 4000),
    (BatteryCommand('limits', 1000, 1000), -4000)])
@pytest.mark.parametrize('every', [5, 30])
def test_a_battery_that_comes_down_slowly_follows_the_limit(command, power, every):
    with controlled(SUNNY) as site:
        site.set(forced=power)
        site.run(FREE, 30)
        for seconds in range(every, 4000 // 8 + 2 * every, every):
            left = max(0, 4000 - 8 * seconds)
            site.set(forced=left if power > 0 else -left)
            site.cycle(command, every)
        site.run(command, 2 * plugin.EFFECT_S, every)


@pytest.mark.parametrize('command', [REST, BatteryCommand('limits', 1000, 1000)])
@pytest.mark.parametrize('drop,swing', [(-2, 200), (0, 200), (0, 0), (1, 100)])
def test_a_battery_that_hardly_comes_down_ends_control(command, drop, swing):
    with controlled(SUNNY) as site:
        with pytest.raises(ModbusError) as failure:
            for seconds in range(0, 900, 5):
                site.set(forced=3500 - drop * seconds + (swing if seconds % 20 < 10 else -swing))
                site.cycle(command)
        assert failure.value.reason == 'battery_not_following'
        # A limit counts from the moment at which a late storage shows it, too.
        assert seconds <= plugin.CONFIRM_S + plugin.EFFECT_S + 10


def test_the_write_monitor_gets_watts_of_both_limits():
    with controlled(SUNNY) as site:
        reported = []
        site.driver.write_listener = lambda *item: reported.append(item)
        site.cycle(BatteryCommand('limits', 0, 1000))
        site.driver.release({})
        assert reported == [('max_charge_power', 0), ('max_discharge_power', 1000),
                            ('max_charge_power', 4000), ('max_discharge_power', 4000)]


def test_the_write_monitor_knows_how_often_a_limit_is_renewed():
    with controlled(SUNNY) as site:
        reported, renewed = [], site.driver.write_durability.renewed
        site.driver.write_listener = lambda name, watts: reported.append(name)
        site.run(REST, 3600)
        # An unchanged limit is not repeated more often than that.
        assert {name: reported.count(name) <= 3600 // seconds + 1 for name, seconds in renewed.items()} == {
            'max_charge_power': True, 'max_discharge_power': True}


# What is in effect, what is proven, and since when

SUPPORT = BatteryCommand('limits', 0, 4000, required_discharge_w=1200)


def released(site, seconds=400, every=5):
    """Ask for the release until it is proven, as control does; how often it failed."""
    failed = 0
    for _ in range(0, seconds, every):
        try:
            site.driver.release({})
        except OSError:
            failed += 1
        site.advance(every)
        site.look()
        if site.driver.limits_held is False:
            break
    return failed


@pytest.mark.parametrize('ignored', [1, 2])
@pytest.mark.parametrize('counts', [True, False])
@pytest.mark.parametrize('restart', [False, True])
def test_a_release_that_is_only_confirmed_stays_open_until_the_storage_shows_it(ignored, counts, restart):
    with controlled(SUNNY) as site:
        site.run(REST, 30)
        if restart:
            site.restart()
        site.server.ignored, site.server.counts = ignored, counts
        site.driver.release({})
        assert site.driver.limits_held is True
        for _ in range(0, 300, 5):
            site.driver.release({})
            site.advance(5)
            site.look()
            assert site.driver.limits_held is True or site.server.limits in ([None, None], [4000, 4000])
        assert site.driver.limits_held is False and site.server.power == 4000


def test_a_lower_limit_that_is_only_confirmed_is_noticed_although_the_other_one_changes():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 4000, 1000), 30)
        send = site.driver.connection.send

        def ignore(register, value, stage):
            site.server.ignored = 1 if register == CHARGE else 0
            send(register, value, stage)
        with patch.object(site.driver.connection, 'send', ignore):
            with pytest.raises(ModbusError) as failure:
                for step in range(60):
                    site.cycle(BatteryCommand('limits', 700, 1000 + 500 * (step % 2)))
        # Only 700 W were allowed; the storage goes on charging with more.
        assert failure.value.reason in ('readback_mismatch', 'battery_not_following') and site.server.power == 4000


def test_the_release_leaves_the_limit_of_somebody_else_alone():
    with controlled({'house': 3000}) as site:
        site.run(HOLD, 200)
        with pytest.raises(ModbusError) as failure:
            for _ in range(50):
                site.server.write(DISCHARGE, 65536 - 2000)
                site.cycle(HOLD)
        assert failure.value.reason == 'forcible_foreign'
        site.server.write(DISCHARGE, 65536 - 2000)
        site.server.writes.clear()
        for _ in range(3):
            with pytest.raises(ModbusError) as failure:
                site.driver.release({})
            assert failure.value.reason == 'forcible_foreign'
            site.advance(5)
            site.look()
        assert not site.server.writes and site.server.limits[0] == 2000
        released(site)
        assert site.driver.limits_held is False and not site.server.writes


def test_the_release_lifts_the_own_limit_and_not_the_one_somebody_else_has_set():
    with controlled(SUNNY) as site:
        site.run(HOLD, 200)
        with pytest.raises(ModbusError):
            for _ in range(50):
                site.server.write(CHARGE, 1000)
                site.cycle(HOLD)
        site.server.writes.clear()
        site.driver.release({})
        assert site.server.writes == [(DISCHARGE, 4000)] and site.server.limits == [4000, 1000]
        # What was noticed still counts until the other limit is over.
        site.refused(HOLD, 'forcible_foreign')


@pytest.mark.parametrize('state', [{'model': 'pulse'}, {'version': 14}])
def test_the_release_writes_nothing_to_a_storage_that_must_not_be_controlled(state):
    with controlled(state) as site:
        site.restart(True)
        with pytest.raises(ModbusError) as failure:
            site.driver.release({})
        assert failure.value.reason == 'control_unsupported' and site.driver.limits_held is True
        assert released(site) > 10 and site.driver.limits_held is False and not site.server.writes


@pytest.mark.parametrize('way', [3, 'ignored'])
def test_support_for_a_vehicle_is_not_confirmed_while_the_discharge_stays_blocked(way):
    with controlled({'house': 3000}, pause=True) as site:
        site.run(HOLD, 30)
        if way == 'ignored':
            site.server.ignored = 2
        else:
            site.server.errors[DISCHARGE] = way
        with pytest.raises(ModbusError):
            site.cycle(SUPPORT)
        assert site.server.power == 0


def test_support_for_a_vehicle_is_confirmed_once_the_storage_shows_the_higher_limit():
    with controlled({'house': 3000}, pause=True) as site:
        site.run(HOLD, 30)
        site.server.requests.clear()
        # First the storage must show that it does not charge any more.
        with pytest.raises(ModbusError) as failure:
            site.cycle(SUPPORT)
        assert brief_device_failure(failure.value) and site.server.power == 0
        site.cycle(SUPPORT)
        assert site.server.power == -3000 and len(site.server.requests) == 2 + 3 and not site.server.hasty
        site.run(SUPPORT, 30)
        assert site.server.power == -3000 and len(site.server.requests) <= 2 + 3 + 6


@pytest.mark.parametrize('state', [{'state': 8}, {'state': 0xFFFF}, {'reported': {1066: 0x8000}}])
def test_without_a_known_state_and_battery_power_the_battery_may_only_be_stopped(state):
    with controlled(SUNNY) as site:
        site.run(REST, 30)
        site.server.reported.update(state.get('reported', {}))
        site.set(**{key: value for key, value in state.items() if key != 'reported'})
        for command in (BatteryCommand('limits', 1000, 1000), FREE):
            with pytest.raises(DeviceReadError):
                site.cycle(command)
        assert site.server.limits == [0, 0]
        site.cycle(REST)
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError) as failure:
                site.cycle(BatteryCommand('limits', 1000, 1000))
        assert pauses_control(failure.value) and site.server.limits == [0, 0]


def test_a_storage_that_does_not_tell_its_state_is_only_stopped_and_not_limited():
    with controlled({**SUNNY, 'state': 8}) as site:
        with pytest.raises(DeviceReadError):
            site.cycle(BatteryCommand('limits', 0, 1000))
        assert site.server.writes == [(CHARGE, 0)] and site.server.limits == [None, 0]
        site.driver.release({})
        assert site.server.power == 4000


def test_a_state_that_is_none_does_not_tell_that_the_grid_is_there():
    with varta({'state': 7}) as (driver, server):
        for state, mode in ((7, 'backup'), (0xFFFF, 'backup'), (1, 'grid'), (5, 'grid'), (0xFFFF, 'unknown'),
                            (2, 'grid')):
            server.state, driver.connection.look = state, None
            server.balance()
            supply = driver.read({}, NOW).power_supply
            assert supply.mode == mode and (supply.sample is None) is (mode == 'unknown')


def test_a_missing_battery_power_does_not_forgive_a_limit_without_effect():
    with controlled({**SUNNY, 'forced': 2000}) as site:
        site.run(REST, plugin.CONFIRM_S + plugin.EFFECT_S - 20)
        site.server.reported[1066] = 0x8000
        site.run(REST, 10)
        site.server.reported.clear()
        site.run(REST, 15)
        site.refused(REST, 'battery_not_following')


def test_a_higher_limit_refused_after_the_lower_one_has_expired_is_a_failure():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 4000), 10)
        site.advance(plugin.EXPIRY_S)
        site.server.errors[CHARGE] = 3
        with pytest.raises(DeviceReadError):
            site.cycle(BatteryCommand('limits', 2000, 4000))
        assert not site.driver.sent and site.driver.limits_held is False


def test_a_first_limit_whose_answer_never_came_is_remembered():
    with controlled({'house': 3000, 'delay': 60}) as site:
        site.cycle(FREE)
        with patch.object(site.driver.connection, 'send', side_effect=lambda register, value, stage: (
                site.server.write(register, value), site.server.balance(), (_ for _ in ()).throw(TimeoutError()))):
            with pytest.raises(TimeoutError):
                site.cycle(HOLD)
        assert site.server.power == 0
        assert site.sent(FREE) == [(DISCHARGE, 4000)] and site.server.power == -3000


@pytest.mark.parametrize('settings', [None, {}])
@pytest.mark.parametrize('watts', [0, 1000])
def test_a_limit_of_somebody_else_after_a_restart_is_noticed(settings, watts):
    with controlled(SUNNY) as site:
        site.run(HOLD, 30)
        site.restart(settings=settings)
        site.run(HOLD, 200)
        site.server.write(CHARGE, watts)
        with pytest.raises(ModbusError) as failure:
            site.run(HOLD, 300)
        assert failure.value.reason == 'forcible_foreign'


def test_a_storage_for_businesses_is_refused_as_soon_as_it_tells_its_capacity():
    with controlled({'model': 'flex', 'capacity': 0, **SUNNY}) as site:
        with pytest.raises(OSError):
            site.cycle(HOLD)
        site.set(capacity=7500)
        for action in (site.look, lambda: site.driver.apply(HOLD, {})):
            with pytest.raises(ModbusError) as failure:
                action()
            assert failure.value.reason == 'device_identity'
        assert not site.server.writes


def test_a_capacity_missing_for_a_moment_does_not_stop_control():
    with controlled({'house': 3000}) as site:
        site.run(HOLD, 30)
        site.set(capacity=0)
        site.run(HOLD, 300)
        assert site.server.power == 0


def test_another_storage_at_the_same_address_must_tell_its_capacity_first():
    with controlled() as site:
        site.run(FREE, 10)
        site.set(capacity=0)
        site.driver.connection.identified = None
        with pytest.raises(DeviceReadError):
            site.driver.apply(HOLD, {})
        assert not site.server.writes


def test_a_storage_that_never_tells_its_capacity_is_not_controlled():
    with controlled({'capacity': 0}) as site:
        site.refused(HOLD, 'telemetry_missing', plugin.DOUBT_S)
        assert not site.server.writes and site.driver.read({}, NOW).soc == 50


def test_limits_that_never_end_are_reported_until_they_do():
    with controlled({**SUNNY, 'counts': False}) as site:
        site.run(REST, 30)
        site.server.ignored = 1000
        noted = []
        with patch.object(plugin, 'report_plugin_read', side_effect=lambda *_, error, **__: noted.append(error)):
            site.driver.release({})
            site.run_looks(plugin.REPEATS * plugin.CONFIRM_S)
            assert not any(noted) and site.driver.limits_held is True
            site.run_looks(400)
            assert noted[-1].reason == 'settings_unconfirmed' and len(site.server.writes) < 20
            site.server.ignored = 0
            site.run_looks(plugin.SETTLE_S + plugin.CONFIRM_S + 10)
            assert site.driver.limits_held is False and noted[-1] is None and site.server.power == 4000
            # The next time the attempts are counted anew.
            noted.clear()
            site.set(counts=True)
            site.run(REST, 200)
            site.set(ignored=2, counts=False)
            site.driver.release({})
            site.run_looks(2 * plugin.CONFIRM_S + 10)
            assert not any(noted) and site.driver.limits_held is False


@pytest.mark.parametrize('failure', [4, 'lost'])
def test_limits_that_cannot_be_lifted_again_do_not_end_the_readings(failure):
    with controlled({**SUNNY, 'counts': False}) as site:
        site.run(REST, 30)
        site.server.ignored = 2
        site.driver.release({})
        site.server.errors[DISCHARGE] = failure
        noted = []
        with patch.object(plugin, 'report_plugin_read', side_effect=lambda *_, error, **__: noted.append(error)):
            for _ in range(0, plugin.REPEATS * plugin.CONFIRM_S, 5):
                site.advance(5)
                site.look()
                assert site.driver.read_diagnostics['failure'] is None and site.driver.limits_held is True
        # Tried now and then, not with every look.
        assert not any(noted) and len([item for item in site.server.requests if item[0] == 6]) < 14
        site.server.errors.clear()
        site.run_looks(plugin.SETTLE_S + plugin.CONFIRM_S + 10)
        assert site.driver.limits_held is False and site.server.power == 4000


def test_limits_are_not_lifted_again_in_another_device():
    with controlled({**SUNNY, 'counts': False}) as site:
        site.run(REST, 30)
        site.server.ignored = 2
        site.driver.release({})
        site.server.writes.clear()
        site.set(version=14)
        site.driver.connection.identified = None
        site.run_looks(300)
        assert not site.server.writes and site.driver.limits_held is True


@pytest.mark.parametrize('watts', [0, 1000])
def test_limits_that_go_on_after_a_restart_without_settings_are_not_taken_for_own_values(watts):
    with controlled({**SUNNY, 'counts': False}) as site:
        site.run(BatteryCommand('limits', watts, watts), 30)
        site.restart(settings=OWN if watts else {})
        site.run_looks(300)
        assert site.driver.limits_held is True and site.server.limits == [watts, watts]


def test_a_release_waits_for_a_storage_that_shows_its_values_late_without_writing_again():
    with controlled({**SUNNY, 'delay': 60}) as site:
        site.run(REST, 100)
        site.driver.release({})
        site.server.requests.clear()
        for _ in range(11):
            site.advance(5)
            site.driver.release({})
        assert not site.server.requests and site.driver.limits_held is True
        site.run_looks(15)
        assert site.driver.limits_held is False and not [item for item in site.server.requests if item[0] == 6]


def test_a_late_storage_that_does_not_show_the_limit_yet_is_not_taken_for_free():
    with controlled({'delay': 60, 'house': 3000}) as site:
        site.run(HOLD, 100)
        site.run(FREE, 200)
        site.run(HOLD, 10)
        site.server.ignored = 1
        site.driver.release({})
        for _ in range(40):
            site.advance(5)
            site.look()
            assert site.driver.limits_held is True or site.server.power == -3000
        assert site.driver.limits_held is False


@pytest.mark.parametrize('error', [TimeoutError, ConnectionResetError, 'landed'])
@pytest.mark.parametrize('limited', [True, False])
def test_a_limit_without_an_answer_is_not_forgotten_before_a_late_storage_shows_it(error, limited):
    with controlled({'delay': 60}) as site:
        site.run(FREE, 100)
        send = site.driver.connection.send

        def lost(register, value, stage):
            if error == 'landed':
                site.server.errors[register] = error
            send(register, value, stage)
            raise error
        with patch.object(site.driver.connection, 'send', lost), pytest.raises(OSError):
            site.cycle(HOLD)
        site.server.errors.clear()
        site.set(limited=limited)
        for _ in range(23):
            site.look()
            assert site.driver.limits_held is True and site.server.power == 0
            site.advance(5)


def test_an_old_limit_that_a_late_storage_shows_after_a_restart_is_no_other_control():
    with controlled({'delay': 60}) as site:
        site.run(BatteryCommand('limits', 4000, 2000), 10)
        site.restart()
        site.run(HOLD, 55)
        site.driver.release({})
        assert site.server.power == -1500


@pytest.mark.parametrize('state', [0, 5, 6, 7])
def test_the_release_also_works_while_the_storage_is_not_ready(state):
    with controlled() as site:
        site.run(HOLD, 30)
        site.set(state=state)
        site.driver.release({})
        assert site.server.power == -1500 and site.over()


def test_the_release_lifts_nothing_twice():
    with controlled(SUNNY) as site:
        site.run(HOLD, 30)
        site.restart()
        site.run(HOLD, 10)
        site.server.writes.clear()
        site.driver.release({})
        assert site.server.writes == [(DISCHARGE, 4000)]


def test_every_release_lifts_at_once_what_the_storage_has_kept():
    with controlled(SUNNY) as site:
        for _ in range(2):
            site.run(REST, 60)
            site.server.ignored = 2
            site.cycle(FREE)
            site.driver.release({})
            assert site.server.power == 4000


def test_a_failure_before_the_release_does_not_count_for_the_next_command():
    with controlled() as site:
        site.run(HOLD, 30)
        for _ in range(2):
            site.server.errors[1065] = 4
            site.advance(5)
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.server.errors.clear()
            site.driver.release({})
            site.advance(100)


def test_a_storage_without_limits_is_taken_for_free_once_their_time_is_over():
    with controlled({'limited': False}) as site:
        site.restart(True)
        assert 23 <= released(site) <= 24 and site.now - 1000 == plugin.EXPIRY_S


def test_control_that_goes_on_after_a_long_pause_does_not_take_its_own_limit_for_another_control():
    with controlled({'counts': False}) as site:
        site.run(HOLD, 30)
        site.run_looks(260)
        site.cycle(HOLD)
        assert not site.driver.foreign


def test_a_countdown_that_stood_still_does_not_count_once_the_limits_are_gone():
    with controlled({'counts': False}) as site:
        site.run(HOLD, plugin.PROOF_S + 30)
        site.set(raw=list(site.server.idle), limits=[None, None])
        site.run_looks(100)
        assert site.driver.limits_held is False
        site.cycle(HOLD)
        assert site.server.power == 0


def test_a_limit_somebody_else_keeps_up_does_not_keep_the_own_release_open():
    with controlled() as site:
        site.run(HOLD, 200)
        with pytest.raises(ModbusError):
            for _ in range(50):
                site.server.write(DISCHARGE, 65536 - 2000)
                site.cycle(HOLD)
        for step in range(30):
            site.server.write(DISCHARGE, 65536 - 2000)
            site.advance(5)
            site.look()
        assert site.driver.limits_held is False and site.server.limits[0] == 2000
        site.driver.release({})
        site.refused(HOLD, 'forcible_foreign')


def test_a_storage_that_dropped_the_limits_itself_is_not_taken_for_another_control():
    with controlled({'house': 0, 'delay': 60}) as site:
        site.run(REST, 200)
        send, ignored = site.driver.connection.send, [DISCHARGE, CHARGE]

        def some(register, value, stage):
            site.server.ignored = int(register in ignored)
            send(register, value, stage)
        with patch.object(site.driver.connection, 'send', some):
            for seconds, registers in ((130, [DISCHARGE, CHARGE]), (100, [CHARGE]), (60, [])):
                ignored[:] = registers
                for _ in range(0, seconds, 5):
                    try:
                        site.cycle(REST)
                    except ModbusError as error:
                        assert error.reason == 'readback_mismatch'
            assert site.server.limits == [0, 0]


@pytest.mark.parametrize('delay', [0, 8, 20])
def test_limits_that_end_between_two_looks_are_not_taken_for_another_control(delay):
    with controlled({'house': 0, 'delay': delay}) as site:
        for _ in range(20):
            site.cycle(REST, 11)
        send, ignored = site.driver.connection.send, [DISCHARGE, CHARGE]

        def some(register, value, stage):
            site.server.ignored = int(register in ignored)
            send(register, value, stage)
        with patch.object(site.driver.connection, 'send', some):
            # The storage drops both limits, then takes only one of them again at first: 0 is never shown.
            while site.server.countdown > 11:
                site.cycle(REST, 11)
            site.advance(site.server.countdown)
            for registers in ([DISCHARGE], []):
                ignored[:] = registers
                for _ in range(4):
                    try:
                        site.cycle(REST, 11)
                    except ModbusError as error:
                        # True, and control bridges it.
                        assert error.reason == 'readback_mismatch' and brief_device_failure(error)
        assert site.server.limits == [0, 0]


@pytest.mark.parametrize('delay', [0, 60])
def test_a_limit_from_before_a_restart_is_not_taken_for_the_own_value_of_the_storage(delay):
    hold = BatteryCommand('limits', 4000, 0)
    with controlled({**SUNNY, 'delay': delay}) as site:
        site.run(BatteryCommand('limits', 900, 1500), 100)
        site.restart(settings={})
        for _ in range(20):
            site.cycle(hold, 11)
        assert site.server.limits[1] in (None, 4000) and site.server.power == 4000


def test_another_control_is_noticed_although_every_look_shows_the_same_countdown():
    with controlled({'house': 3000}) as site:
        for _ in range(10):
            site.cycle(HOLD, 30)
        with pytest.raises(ModbusError) as failure:
            for _ in range(20):
                site.server.write(DISCHARGE, 65536 - 4000)
                site.cycle(HOLD, 30)
        assert failure.value.reason == 'forcible_foreign'


@pytest.mark.parametrize('pause', [16, 24, 32])
def test_the_proof_of_the_countdown_begins_with_the_limits_and_not_with_what_was_lifted_before(pause):
    with controlled({**SUNNY, 'delay': 60, 'lag': 3}) as site:
        for _ in range(10):
            site.cycle(BatteryCommand('limits', 4000, 0), 8)
        # The storage keeps the limit until its time is over: lifting it starts no countdown.
        site.server.ignored = 100
        while site.driver.limits_held is not False:
            site.cycle(FREE, 8)
        site.server.ignored = 0
        for _ in range(0, pause, 8):
            site.cycle(FREE, 8)
        for _ in range(40):
            site.cycle(REST, 8)
        assert site.server.power == 0


@pytest.mark.parametrize('release', [True, False])
def test_after_a_restart_the_limits_are_lifted_once_although_the_storage_shows_none(release):
    with controlled(SUNNY) as site:
        site.run(REST, 30)
        site.restart()
        site.server.writes.clear()
        # A gateway goes on telling old values.
        site.server.reported = {1073: 0, DISCHARGE: 65536 - 4000, CHARGE: 4000}
        site.run_looks(100)
        assert site.driver.limits_held is True
        if release:
            site.driver.release({})
        else:
            site.run(FREE, 5)
        assert site.server.writes == LIFTED and site.over()


@pytest.mark.parametrize('refused', [DISCHARGE, CHARGE])
def test_a_limit_that_may_be_in_effect_stays_known_when_the_next_one_is_refused(refused):
    with controlled(SUNNY) as site:
        site.server.errors[refused] = 'landed'
        with pytest.raises(OSError):
            site.cycle(REST)
        site.server.errors[refused] = 3
        with suppress(DeviceReadError):
            site.cycle(REST)
        assert site.driver.limits_held is True
        site.server.errors.clear()
        site.driver.release({})
        assert (refused, 4000) in site.server.writes and site.server.power == 4000 and site.over()


@pytest.mark.parametrize('before', [0, 60])
@pytest.mark.parametrize('refused,soc,state', [(CHARGE, 100, SUNNY), (DISCHARGE, 0, {'house': 3000})])
def test_a_limit_the_storage_refuses_does_not_end_control_while_the_battery_keeps_to_it_anyway(
        refused, soc, state, before):
    with controlled({**state, 'soc': soc, 'apart': True}) as site:
        # Also when it took the limit at first and refuses to renew it.
        site.run(REST, before)
        site.server.errors[refused] = 3
        site.run(REST, 600)
        # The other limit is not held up by it.
        assert site.server.limits == ([0, None] if refused == CHARGE else [None, 0])
        # As soon as the battery could go beyond it, or does not tell, it counts.
        site.server.reported = {1066: 32768}
        with pytest.raises(DeviceReadError):
            site.cycle(REST)
        site.server.reported = {}
        site.cycle(REST)
        site.set(soc=50)
        site.refused(REST, 'rejected', plugin.DOUBT_S)


def test_a_refused_limit_counts_only_beyond_the_same_margin_as_one_without_effect():
    with controlled({**SUNNY, 'forced': 200}) as site:
        site.server.errors[CHARGE] = 3
        site.run(REST, 60)
        site.set(forced=400)
        site.refused(REST, 'rejected', plugin.DOUBT_S)


def test_a_storage_that_refuses_every_charge_limit_goes_on_with_the_one_it_has():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 4000), 10)
        site.server.errors[CHARGE] = 3
        site.run(BatteryCommand('limits', 2000, 4000), 100)
        assert site.server.power == 1000


def test_a_refused_charge_limit_is_not_judged_by_the_discharging_a_late_storage_still_shows():
    with controlled({'house': 3000, 'soc': 100, 'delay': 60}) as site:
        site.run(FREE, 70)
        site.server.errors[CHARGE] = 3
        site.run(REST, 300)
        assert site.server.limits == [0, None]


def test_a_limit_without_an_answer_is_not_over_because_a_late_storage_does_not_show_it_yet():
    with controlled({**SUNNY, 'delay': 60}) as site:
        site.run(HOLD, 30)
        site.driver.release({})
        site.run_looks(200)
        assert site.driver.limits_held is False
        site.server.errors[DISCHARGE] = 'landed'
        with pytest.raises(OSError):
            site.cycle(HOLD)
        site.run_looks(50)
        assert site.driver.limits_held is True and site.server.limits[0] == 0


def test_an_older_value_of_a_late_storage_is_no_proof_that_a_limit_was_lifted():
    with controlled({**SUNNY, 'delay': 60}) as site:
        hold = BatteryCommand('limits', 4000, 0)
        for charge, seconds in ((900, 100), (4000, 35), (2000, 40)):
            site.run(BatteryCommand('limits', charge, 0), seconds)
        # The storage confirms that it lifts the last limit, but keeps it.
        send = site.driver.connection.send

        def keep(register, value, stage):
            site.server.ignored = int(register == CHARGE)
            send(register, value, stage)
        with patch.object(site.driver.connection, 'send', keep):
            site.cycle(hold)
        assert site.server.limits == [0, 2000]
        site.run(hold, 300)
        assert site.server.power == 4000


def test_a_limit_that_was_refused_does_not_count_as_an_own_value():
    with controlled({'house': 3000}) as site:
        site.run(HOLD, 200)
        send = site.driver.connection.send

        def refuse(register, value, stage):
            if value == 65536 - 2000:
                raise ModbusError('refused', exception_code=3, reason='rejected')
            send(register, value, stage)
        with patch.object(site.driver.connection, 'send', refuse):
            site.cycle(BatteryCommand('limits', 4000, 2000))
        site.cycle(HOLD)
        with pytest.raises(ModbusError) as failure:
            for _ in range(5):
                site.server.write(DISCHARGE, 65536 - 2000)
                site.cycle(HOLD)
        assert failure.value.reason == 'forcible_foreign'


def test_a_stop_is_renewed_although_nothing_else_may_be_sent():
    with controlled(SUNNY) as site:
        site.cycle(BatteryCommand('limits', 1000, 4000))
        site.run(BatteryCommand('limits', 1000, 0), 30)
        site.set(state=8)
        site.server.writes.clear()
        for _ in range(4):
            try:
                site.cycle(BatteryCommand('limits', 1000, 0))
            except DeviceReadError:
                pass
        assert site.server.writes == [(DISCHARGE, 0)]


def test_support_is_not_confirmed_when_the_limits_are_missing_meanwhile():
    with controlled({'house': 3000}) as site:
        site.run(BatteryCommand('block_discharge', 0, 0), 30)
        telemetry, looks = site.driver.connection.telemetry, []

        def once():
            looks.append(telemetry())
            return looks[-1] if len(looks) < 2 else looks[-1]._replace(limits={}, countdown=None)
        with patch.object(site.driver.connection, 'telemetry', once):
            with pytest.raises(ModbusError):
                site.cycle(SUPPORT)
        assert len(looks) == 2


def test_control_tells_the_plugin_the_power_a_vehicle_needs():
    with temporary_project_directory() as directory, varta(remote_control=True) as (driver, _):
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, Mock(), directory)
        config.battery = driver
        app = Controller(Mock(), config)
        app.pv_support = Mock(active=True, required_w=1200)
        assert app.battery_dispatch(BatteryCommand('limits', 0, 4000), {}).required_discharge_w == 1200


def test_a_storage_that_takes_no_lower_limit_ends_control():
    with controlled({'house': 3000, 'ignored': 1000}) as site:
        with pytest.raises(ModbusError) as failure:
            site.run(HOLD, 120)
        assert failure.value.reason == 'readback_mismatch' and brief_device_failure(failure.value)
        assert site.now - 1000 >= plugin.CONFIRM_S and len(site.server.writes) <= 8


@pytest.mark.parametrize('every', [3, 5, 8, 11, 30])
@pytest.mark.parametrize('delay', [0, 60])
def test_limits_that_go_down_all_the_time_are_no_failure_of_a_late_storage(every, delay):
    with controlled({**SUNNY, 'delay': delay}, pause=True) as site:
        for _ in range(3):
            for watts in range(3900, 500, -110):
                site.cycle(BatteryCommand('limits', watts, 4000), every)
                assert site.server.power <= watts
        assert not site.server.hasty


def test_the_own_limits_of_the_storage_are_known_again_after_a_restart():
    powers = {'battery_charge_power': 5000, 'battery_discharge_power': 5000}
    with controlled({'apart': True, 'house': 3000}, **powers) as site:
        site.run(HOLD, 30)
        site.restart(**powers)
        site.look()
        site.server.write(DISCHARGE, 65536 - 4000)
        site.server.requests.clear()
        site.look()
        site.advance(5)
        site.look()
        # The storage shows its own 4000 W again: nothing is left to lift.
        assert site.driver.idle == {DISCHARGE: 4000, CHARGE: 4000} == dict(site.driver.first) | {DISCHARGE: 4000}


def test_control_goes_on_releasing_after_a_restart_until_the_storage_is_free():
    with temporary_project_directory() as directory, varta({'house': 3000}, remote_control=True) as (first, server):
        clock = [1000.]
        options = {**DEFAULTS, 'battery_type': 'varta_modbus', 'battery_parameters': json.dumps(
            {'host': '127.0.0.1', 'port': first.client.port, 'remote_control': True, **POWERS})}

        def started():
            app = Controller(Mock(), Configuration(options, Mock(), directory))
            app.config.battery.client.pause = 0
            return app

        def held():
            return json.loads((directory / 'held_limits.json').read_text(encoding='utf-8'))
        with patch.object(plugin, 'monotonic', side_effect=lambda: clock[0]):
            app = started()
            app.config.battery.apply(HOLD, {})
            app.config.battery.close()
            app = started()
            key = app.config.battery.device_key
            assert app.owned and held() == {
                'devices': [key], 'settings': {key: OWN}}
            server.errors[DISCHARGE] = 4
            app.retry_release({}, NOW)
            assert app.owned and 'release' in app.errors and server.power == 0
            del server.errors[DISCHARGE]
            clock[0] += 5
            app.retry_release({}, NOW)
            assert not app.owned and 'release' not in app.errors and server.power == -3000
            # The mark tells no direction: that charging is free as well is certain only after a while.
            assert held()['devices'] == [key]
            clock[0] += plugin.CONFIRM_S
            app.config.battery.read({}, NOW)
            assert held() == {'devices': []}
            app.config.battery.close()


def test_limits_are_asked_for_alone_when_the_storage_returns_little_at_once():
    with controlled({'block': 7, 'house': 3000}, pause=True) as site:
        site.run(HOLD, 300)
        assert site.server.power == 0 and not site.server.hasty
        site.advance(5)
        site.server.requests.clear()
        site.cycle(HOLD)
        assert [item[1:] for item in site.server.requests][:3] == [(1065, 7), (1073, 3), (1078, 1)]


def test_a_refusal_from_before_a_release_does_not_count_afterwards():
    with controlled() as site:
        site.run(BatteryCommand('limits', 4000, 1500), 30)
        for _ in range(2):
            site.server.errors[DISCHARGE] = 4
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.server.errors.clear()
            site.driver.release({})
            site.advance(100)
            site.look()


def test_a_release_repeated_because_of_a_foreign_limit_does_not_keep_that_limit_alive():
    with controlled() as site:
        site.run(BatteryCommand('limits', 2000, 1500), 200)
        # It goes on showing its former charging limit, and somebody else stops the discharging.
        site.server.reported = {CHARGE: 2000}
        site.server.write(DISCHARGE, 0)
        site.run_looks(10)
        site.server.writes.clear()
        for _ in range(30):
            with suppress(ModbusError):
                site.driver.release({})
            site.advance(5)
        assert len(site.server.writes) <= 2 and site.server.limits[0] is None


# Groups of storages, a vehicle, and parts that fail for a while

@contextmanager
def group(directory, count=2, options=POWERS):
    """Storages in the real controller; the pause between two requests takes its time."""
    @contextmanager
    def emulator(**state):
        with varta(state) as pair:
            yield pair
    def wait(seconds):
        site.monotonic += -(-seconds // STEP_S) * STEP_S
        for server in site.servers:
            server.tick(-(-seconds // STEP_S) * STEP_S)
    with storage_group(directory, emulator, plugin, count, 4000, **options) as site, \
            patch.object(modbus_tcp, 'monotonic', side_effect=lambda: site.monotonic), \
            patch.object(modbus_tcp, 'sleep', side_effect=wait):
        yield site


@pytest.mark.parametrize('load,most', [
    (lambda cycle: (250, 0), 0), (lambda cycle: (1100, 0), 0), (lambda cycle: (250 + 20 * cycle, 0), 0),
    (lambda cycle: (300, 1100), 0), (lambda cycle: (300, 500), 0), (lambda cycle: (500, 6000), 0),
    (lambda cycle: (500, 500 + 20 * cycle), 40)])
def test_two_equal_storages_leave_no_more_to_the_grid_than_without_control(tmp_path, load, most):
    with group(tmp_path) as site:
        site.app.set_armed(True)
        grid = [site.step(*load(cycle)) for cycle in range(240)]
        assert site.app.armed and max(map(abs, grid[4:])) <= most


def test_a_change_of_direction_costs_a_group_at_most_one_cycle(tmp_path):
    with group(tmp_path) as site:
        site.app.set_armed(True)
        grid = [site.step((300, 2500)[cycle // 5 % 2], 1500) for cycle in range(100)]
        assert site.app.armed and not any(power for cycle, power in enumerate(grid) if cycle > 4 and cycle % 5)


@pytest.mark.parametrize('storages', [1, 2])
@pytest.mark.parametrize('unsteady', [0, 1])
def test_a_car_that_the_battery_supports_goes_on_charging(tmp_path, unsteady, storages):
    with group(tmp_path, storages) as site:
        site.site.settings(pv=True, phase_auto=False, battery_pv_start=True, battery_pv_support=True,
                           battery_pv_min_soc=30, battery_pv_wait_s=20)
        site.app.set_armed(True)
        car = []
        for cycle in range(240):
            site.step(300 + unsteady * 30 * (cycle % 7), 1100 + unsteady * 40 * (cycle % 5))
            car.append(site.car)
        assert car[6:] == [1380] * 234


def test_a_storage_that_refuses_to_support_the_car_ends_only_that_support(tmp_path):
    with group(tmp_path, 1) as site:
        site.site.settings(pv=True, phase_auto=False, battery_pv_start=True, battery_pv_support=True,
                           battery_pv_min_soc=30, battery_pv_wait_s=20)

        def plan(now, *_, **__):
            when = now - timedelta(minutes=5)
            return {'generated_at': now.isoformat(), 'instructions': [instruction(when), {
                **instruction(when, 'IDLE', 0), 'resource_id': site.site.options['vehicle_resource']}]}
        site.site.plan = plan
        site.app.set_armed(True)
        car = []
        for cycle in range(260):
            # For some minutes it takes the lower limit, but not a higher one.
            site.servers[0].errors = {DISCHARGE: 4} if 2 < cycle < 60 else {}
            try:
                site.step(300, 1100)
            except (OSError, ValueError) as error:
                assert site.app.retry_command(error, site.monotonic)
            car.append(site.car)
        # The next attempt follows after 15 minutes.
        assert site.app.armed and not any(car[:180]) and car[-20:] == [1380] * 20


@pytest.mark.parametrize('need,charge,discharge,limits', [
    # The share is all this storage has to deliver or to take: no limit.
    (1000, 0, 1000, [None, 0]), (300.4, 0, 300, [None, 0]), (-900, 900, 0, [0, None]),
    # The plan allows less, or nothing.
    (3000, 0, 1000, [1000, 0]), (3000, 0, 0, [0, 0]), (-3000, 0, 0, [0, 0]),
    # A part of the surplus gets some room, and never less than the storage takes.
    (-3000, 1500, 0, [0, 1800]), (-800, 400, 0, [0, 600]), (-200, 100, 0, [0, 500]),
    # Support for a vehicle that does not charge yet.
    (-800, 0, 290, [500, 0]), (-200, 0, 300, [500, 0]),
    # A command that names no need, e.g. while the charge is held.
    (None, 4000, 0, [0, None]), (None, 1500, 0, [0, 1500])])
def test_the_share_of_a_group_is_no_limit_as_long_as_it_covers_the_need(need, charge, discharge, limits):
    with controlled(SUNNY) as site:
        assert site.driver.power_limits({}) == (4000, 4000)
        command = BatteryCommand('limits', charge, discharge, net_demand_w=need)
        site.run(command, 30)
        assert site.server.limits == limits


def test_the_limit_for_a_changing_share_of_the_surplus_stays_while_it_fits():
    with controlled(SUNNY) as site:
        site.driver.power_limits({})
        for charge in (1000, 1100, 1190, 1000, 850):
            site.run(BatteryCommand('limits', charge, 0, net_demand_w=-3 * charge), 5)
            assert site.server.limits == [0, 1200]
        for charge, limit in ((700, 900), (1000, 1200), (0, 0)):
            site.run(BatteryCommand('limits', charge, 0, net_demand_w=-3 * charge), 10)
            assert site.server.limits == [0, limit]


def test_a_single_storage_keeps_exactly_to_the_powers_set_by_the_user():
    with controlled(SUNNY) as site:
        for need, command, limits in ((-4000, BatteryCommand('limits', 1000, 0), [0, 1000]),
                                      (1000, BatteryCommand('limits', 0, 1500), [1500, 0])):
            site.run(replace(command, net_demand_w=need), 30)
            assert site.server.limits == limits


@pytest.mark.parametrize('limits', [(900, 0), (0, 1500), (0, 0), (900, 4000)])
def test_limits_of_unknown_origin_are_neither_renewed_nor_taken_for_the_values_of_the_storage(limits):
    # E.g. after a new address, or without the file of the marks.
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', *limits), 100)
        site.restart(False, settings={})
        site.server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            site.cycle(HOLD)
        assert failure.value.reason == 'storage_not_ready' and pauses_control(failure.value)
        assert not site.server.writes
        site.run_looks(120)
        site.run(HOLD, 300)
        assert site.server.limits == [0, None] and site.server.power == 4000


@pytest.mark.parametrize('before', [[], [HOLD, FREE]])
def test_without_a_limit_that_counts_down_control_begins_at_once_also_without_a_mark(before):
    with controlled(SUNNY) as site:
        for command in before:
            site.run(command, 10)
        site.server.reported = {} if before else {CHARGE: 0}
        site.restart(False, settings={})
        site.cycle(HOLD)
        assert site.server.limits[0] == 0


def test_limits_of_unknown_origin_that_are_shown_late_are_not_renewed_either():
    with controlled({'delay': 40, **SUNNY}) as site:
        site.cycle(REST)
        site.restart(False, settings={})
        site.run(FREE, 60)
        site.server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            site.cycle(HOLD)
        assert failure.value.reason == 'storage_not_ready' and not site.server.writes


def test_limits_of_unknown_origin_that_never_end_are_from_another_control():
    with controlled(SUNNY) as site:
        for _ in range(6):
            site.server.write(CHARGE, 900)
            site.run_looks(50)
        with pytest.raises(ModbusError) as failure:
            site.cycle(HOLD)
        assert failure.value.reason == 'forcible_foreign' and not site.server.writes


@pytest.mark.parametrize('command', [BatteryCommand('limits', 4000, 1500), REST])
@pytest.mark.parametrize('failing', [
    {'reported': {1066: 32768}}, {'reported': {1065: 9}}, {'reported': {1071: 0}},
    {'reported': {1073: 999}}, {'limited': False}, {'errors': {1065: 4}}, {'errors': {1065: 2}}, {'state': 5}])
def test_a_part_that_fails_for_a_while_pauses_the_control(failing, command):
    with controlled(SUNNY) as site:
        site.run(command, 60)
        former = {key: getattr(site.server, key) for key in failing}
        site.set(**failing)
        # Asked anew who it is.
        site.driver.client.close()
        site.advance(1000)
        for _ in range(8):
            with suppress(OSError):
                site.look()
            try:
                site.driver.apply(command, {})
            except OSError as error:
                assert brief_device_failure(error) or pauses_control(error)
                failure = error
            else:
                failure = None
            site.advance(5)
        # A battery that only has to stop goes on without its power or state.
        assert failure is None and command is REST or pauses_control(failure)
        site.set(**former)
        site.run(command, 200)
        assert site.server.limits[0] == command.discharge_w


def test_a_storage_that_is_only_read_and_refuses_that_for_a_while_pauses_the_control_of_others():
    with varta() as (driver, server):
        driver.read({}, NOW)
        server.errors[1065] = 4
        driver.connection.look = None
        with pytest.raises(DeviceReadError) as failure:
            driver.read({}, NOW)
        assert pauses_control(failure.value)


def test_a_storage_that_has_never_answered_ends_control_instead_of_pausing_it():
    with controlled() as site:
        site.server.errors[1065] = 4
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.advance(5)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.reason == 'rejected' and not pauses_control(failure.value)


def test_another_device_at_the_same_address_ends_control():
    with controlled() as site:
        site.run(HOLD, 30)
        site.driver.client.close()
        site.set(firmware='NO DIGITS')
        site.advance(1000)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.reason == 'device_identity'


def test_a_part_that_fails_does_not_switch_control_off(tmp_path):
    with group(tmp_path, 1) as site:
        site.app.set_armed(True)
        site.step(1100, 0)
        for reported in ({1066: 32768}, {1068: 200}, {1071: 0}, {1078: 32768}):
            site.servers[0].reported = reported
            for _ in range(60):
                try:
                    site.step(1100, 0)
                except (OSError, ValueError) as error:
                    assert site.app.retry_command(error, site.monotonic) or pauses_control(error)
            site.servers[0].reported = {}
            for _ in range(10):
                site.step(1100, 0)
            assert site.app.armed
