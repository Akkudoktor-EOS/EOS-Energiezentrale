"""VARTA storages: register profile, models, limits that expire and foreign control over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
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

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.varta_modbus import POWERS, varta

DISCHARGE, CHARGE = 1074, 1075
FREE, HOLD = BatteryCommand('limits', 4000, 4000), BatteryCommand('block_discharge', 4000, 0)
REST, GRID = BatteryCommand('limits', 0, 0), BatteryCommand('grid_charge', 3000)
SUNNY = {'solar': 5000, 'house': 500}
LIFTED = [(DISCHARGE, 4000), (CHARGE, 4000)]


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

    def restart(self, held=None, **options):
        """Another driver for the same device, which knows only the mark kept by control."""
        held = self.driver.limits_held if held is None else held
        self.driver.client.close()
        self.driver = BATTERY_DRIVERS['varta_modbus'](None, {
            'host': '127.0.0.1', 'port': self.driver.client.port, 'remote_control': True, **POWERS, **options})
        self.driver.client.pause = 0
        self.driver.limits_held = held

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
        assert site.driver.limits_held is False
        site.server.writes.clear()
        site.run(FREE, 300)
        assert not site.server.writes and site.server.limits == [None, None]


def test_the_lower_limit_is_sent_first():
    with controlled(SUNNY) as site:
        site.run(BatteryCommand('limits', 1000, 0), 10)
        assert site.sent(BatteryCommand('limits', 0, 2000)) == [(CHARGE, 0), (DISCHARGE, 2000)]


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
    ({'counts': False, 'first': 59}, 5), ({'delay': 100000}, 5)])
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


@pytest.mark.parametrize('apart', [False, True])
def test_the_own_limits_of_the_storage_may_be_lower_than_the_highest_powers_entered(apart):
    powers = {'battery_charge_power': 5000, 'battery_discharge_power': 5000}
    with controlled({'apart': apart}, **powers) as site:
        full, hold = BatteryCommand('limits', 5000, 5000), BatteryCommand('block_discharge', 5000, 0)
        for command in (full, REST, hold, full, hold):
            site.run(command, 300)
        site.restart(**powers)
        site.run(hold, 600)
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


@pytest.mark.parametrize('register', [1065, DISCHARGE])
def test_a_request_refused_for_a_moment_is_repeated_and_one_refused_for_long_ends_control(register):
    with controlled() as site:
        site.cycle(FREE)
        site.server.errors[register] = 4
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
        assert site.sent(raised) == [(DISCHARGE, 0)] and site.driver.read_diagnostics['failure'] is None
        site.run(raised, 25)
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
        assert site.server.power == 4000 and site.driver.limits_held is False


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


def test_nothing_is_sent_after_the_limits_were_lifted_even_if_the_storage_keeps_them():
    with controlled() as site:
        site.run(REST, 60)
        site.server.ignored = 2
        assert site.sent(FREE) == LIFTED
        site.server.writes.clear()
        site.run(FREE, 300)
        assert not site.server.writes and site.server.limits == [None, None]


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
        site.run(HOLD, 40 * ignored + 5)
        assert site.server.power == 0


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
        assert site.sent(FREE) == [(CHARGE, 4000)] and site.driver.limits_held is False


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
        assert site.server.writes == LIFTED and site.driver.limits_held is False
        assert site.server.power == 4000
        site.server.requests.clear()
        site.driver.release({})
        assert not site.server.requests


def test_the_release_also_lifts_a_limit_the_storage_kept_although_it_confirmed_the_higher_one():
    with controlled(SUNNY) as site:
        site.run(REST, 60)
        site.server.ignored = 1
        site.cycle(BatteryCommand('limits', 4000, 0))
        site.driver.release({})
        assert site.server.power == 4000 and site.driver.limits_held is False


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
        assert site.server.power == -1500 and site.driver.limits_held is False


@pytest.mark.parametrize('delay', [0, 60])
def test_a_refused_release_waits_until_the_storage_drops_the_limits(delay):
    with controlled({'delay': delay}) as site:
        site.run(HOLD, 30)
        site.server.errors[DISCHARGE] = 3
        while site.server.countdown:
            with pytest.raises(DeviceReadError):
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
        for command, expected in ((HOLD, [(DISCHARGE, 0), (CHARGE, 4000)]), (FREE, LIFTED)):
            site.run(REST, 30)
            site.restart(held)
            if held == 'unknown':
                site.driver.limits_held = None
            assert site.sent(command) == expected
            assert site.driver.limits_held is (command is HOLD)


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


def test_the_limits_missing_for_a_moment_do_not_end_control():
    with controlled() as site:
        site.run(HOLD, 30)
        site.set(limited=False)
        with pytest.raises(DeviceReadError):
            site.cycle(HOLD)
        site.set(limited=True)
        site.cycle(HOLD)
        assert site.driver.connection.layout == 0 and site.server.power == 0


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


def test_the_write_monitor_gets_watts_of_both_limits():
    with controlled(SUNNY) as site:
        reported = []
        site.driver.write_listener = lambda *item: reported.append(item)
        site.cycle(BatteryCommand('limits', 0, 1000))
        site.driver.release({})
        assert reported == [('max_discharge_power', 1000), ('max_charge_power', 0),
                            ('max_discharge_power', 4000), ('max_charge_power', 4000)]
