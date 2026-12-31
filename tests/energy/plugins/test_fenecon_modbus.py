"""FENECON FEMS: register profile, limits that follow the PV power and grid charging over a local emulator."""
from contextlib import contextmanager
from datetime import timedelta
import random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import fenecon_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.fenecon_modbus import FIXED, LOWER, NAN, POWERS, UNSET, UPPER, fenecon

FREE, HOLD = BatteryCommand('limits', 5000, 5000), BatteryCommand('block_discharge', 5000, 0)
REST = BatteryCommand('limits', 0, 0)
CHARGE = BatteryCommand('grid_charge', 3000)
NIGHT = {'solar': 0, 'house': 2000}
NEUTRAL = [(UPPER, 10000), (LOWER, -10000)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


class Site:
    """A driver that may control, its plant, and a clock that only moves on demand."""

    def __init__(self, driver, server):
        self.driver, self.server, self.now = driver, server, 1000.

    def advance(self, seconds):
        self.now += seconds
        self.server.tick(seconds)

    def set(self, **state):
        self.server.__dict__.update(state)
        self.server.balance()

    def sent(self, command):
        self.server.writes.clear()
        self.driver.apply(command, {})
        return list(self.server.writes)

    def run(self, command, seconds, every=5):
        """Command the storage every few seconds; the refusals of a planned grid charge hold it, as control does."""
        refused = 0
        for _ in range(0, seconds, every):
            try:
                self.driver.apply(command, {})
            except GridChargeUnavailable:
                refused += 1
                self.driver.apply(HOLD, {})
            self.advance(every)
        return refused

    def restart(self, held):
        """Another driver for the same device, which knows only the mark kept by control."""
        values = {'host': '127.0.0.1', 'port': self.driver.client.port, 'remote_control': True,
                  'grid_charge_supported': True, **POWERS}
        self.driver.client.close()
        self.driver = BATTERY_DRIVERS['fenecon_modbus'](None, values)
        self.driver.limits_held = held


@contextmanager
def controlled(state=None, **options):
    with fenecon(state, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        site = Site(driver, server)
        with patch.object(plugin, 'monotonic', side_effect=lambda: site.now), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: site.now):
            yield site
        site.driver.client.close()
        # Never a lower limit above the upper one, and never another register.
        assert not server.conflicts and {register for register, _ in server.writes} <= {UPPER, LOWER}


def cloudy(seed, spread=800):
    """PV power around 4000 W that jumps every ten seconds."""
    noise = random.Random(seed)
    steps = [max(200, noise.gauss(4000, spread)) for _ in range(720)]
    return lambda second: steps[second // 10 % len(steps)]


# Reading

@pytest.mark.parametrize('state,battery,expected', [
    ({'solar': 3000, 'house': 500, 'takes': 1000}, (1000, 0),
     {'solar': 3000, 'inverter_ac': 2000, 'grid': -1500, 'house_total': 500}),
    ({'solar': 0, 'house': 6000}, (0, 5000), {'solar': 0, 'inverter_ac': 5000, 'grid': 1000, 'house_total': 6000}),
    ({'solar': 3000, 'house': 4000, 'other': 2000}, (1000, 0),
     {'solar': 5000, 'inverter_ac': 4000, 'grid': 0, 'house_total': 4000})])
def test_battery_pv_grid_ac_and_house_have_canonical_signs(state, battery, expected):
    with fenecon(state) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, *battery)
        assert watts(value) == expected and driver.provides_site_consumption
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


@pytest.mark.parametrize('register,word,missing', [
    (302, UNSET, {'battery_soc'}), (302, 101, {'battery_soc'}), (303, NAN, {'inverter_ac'}), (315, NAN, {'grid'}),
    (327, NAN, {'solar'}), (331, NAN, set()), (343, NAN, {'house_total'}), (343, -200., {'house_total'}),
    (415, NAN, {'battery_charge', 'battery_discharge'})])
def test_a_value_that_is_not_available_is_missing_and_named(register, word, missing):
    with fenecon() as (driver, server):
        server.reported[register] = word
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_the_connection_to_the_grid_told_last_goes_on_to_count():
    with fenecon() as (driver, server):
        for minute, (supply, mode) in enumerate((
                (0, None), (UNSET, None), (1, 'grid'), (0, 'grid'), (2, 'backup'), (UNSET, 'backup'), (1, 'grid'))):
            server.supply = supply
            # Also when the FEMS is asked again what it is.
            driver.connection.identified = None
            now = NOW + timedelta(minutes=minute)
            value = driver.read({}, now).power_supply
            assert (value and (value.mode, value.sample)) == (mode and (mode, now))


def test_only_backup_pauses_the_control_not_a_fems_that_tells_nothing_about_the_grid():
    with temporary_project_directory() as directory, fenecon() as (driver, server):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        paused = []
        for clock, supply in enumerate((0, 1, 0, UNSET, 2, 0, 1, 0), 1):
            server.supply = supply
            now = NOW + timedelta(minutes=clock)
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, 60 * clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 4 + [True] * 2 + [False] * 2


def test_without_the_grid_meter_neither_grid_nor_house_are_offered():
    with fenecon(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'} and not driver.provides_site_consumption


def test_all_values_come_from_one_request_and_the_device_is_identified_once():
    with fenecon({'app': False}) as (driver, server):
        for _ in range(3):
            assert driver.read({}, NOW).soc == 50
        assert server.requests == [(3, 200, 16)] + [(3, 302, 116)] * 3


@pytest.mark.parametrize('name', ['ess0', 'SunSpec'])
def test_another_device_is_refused(name):
    with fenecon({'totals': name}) as (driver, _):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


@pytest.mark.parametrize('register', [200, 302])
def test_an_answer_of_only_zeros_is_a_brief_failure(register):
    with fenecon() as (driver, server):
        server.empty[register] = 1
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        assert driver.read({}, NOW).soc == 50


def test_a_lost_connection_is_followed_by_a_new_one():
    with fenecon() as (driver, server):
        driver.read({}, NOW)
        server.errors[302] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)
        del server.errors[302]
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None


@pytest.mark.parametrize('state,reported,expected', [
    ({}, {}, BatteryNameplate(8800, hybrid=True)),
    ({'house': 9000}, {}, BatteryNameplate(8800, hybrid=True, grid_meter=True)),
    ({'rated': 92000}, {}, BatteryNameplate(8800)),
    ({}, {616: NAN, 618: NAN}, BatteryNameplate()),
    ({'app': False, 'house': 9000}, {}, BatteryNameplate(grid_meter=True))])
def test_the_setup_learns_what_the_fems_says_about_the_storage(state, reported, expected):
    with fenecon(state) as (driver, server):
        server.reported.update(reported)
        assert driver.nameplate() == expected and not driver.client.connected and not server.writes


# Self-consumption and the discharge limit

def test_control_is_off_by_default():
    with fenecon() as (driver, server):
        for command in (FREE, HOLD, CHARGE):
            with pytest.raises(UnsupportedFeature):
                driver.apply(command, {})
        driver.release({})
        assert not server.writes and not driver.grid_charge_available


@pytest.mark.parametrize('missing', POWERS)
@pytest.mark.parametrize('value', [None, 0, -5000])
def test_control_needs_the_highest_powers_of_the_battery(missing, value):
    values = {'host': '192.0.2.10', 'remote_control': True, **POWERS, missing: value}
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['fenecon_modbus'](None, values)
    assert failure.value.parameter == missing
    driver = BATTERY_DRIVERS['fenecon_modbus'](None, {**values, 'remote_control': False})
    assert driver.power_limits({}) is None


def test_a_group_of_storages_learns_the_highest_powers_of_the_battery():
    with controlled(battery_charge_power=4000) as site:
        assert site.driver.power_limits({}) == (4000, 5000) and not site.server.requests


@pytest.mark.parametrize('command,state', [(HOLD, {'solar': 1000, 'house': 9000}), (REST, {'solar': 9000})])
def test_full_power_lifts_a_limit_although_the_battery_works_at_its_highest(command, state):
    with controlled(state) as site:
        site.run(command, 30)
        site.run(FREE, 10)
        assert site.driver.limits_held is False and abs(site.server.battery) == 5000


def test_more_than_the_battery_can_take_is_not_asked_for():
    with controlled(NIGHT) as site:
        site.run(BatteryCommand('grid_charge', 9000), 10)
        assert site.server.limits[UPPER] == -5000


@pytest.mark.parametrize('state', [{}, NIGHT, {'solar': 9000}, {'solar': 0, 'house': 9000}])
def test_full_power_in_both_directions_leaves_the_fems_alone(state):
    with controlled(state) as site:
        site.run(FREE, 120)
        assert not site.server.writes and site.driver.limits_held is False


def test_a_blocked_discharge_follows_the_pv_power_up_and_down():
    with controlled({'solar': 4000, 'house': 6000}) as site:
        for solar in (4000, 1500, 0, 800, 5000):
            site.set(solar=solar)
            site.run(HOLD, 10)
            # The house gets all PV; the battery rests.
            assert (round(site.server.ac), round(site.server.battery)) == (solar, 0)
            assert site.server.limits == {UPPER: solar}
        assert site.server.discharged < 1 and site.server.charged < 5 and site.server.withheld == 0


def test_a_blocked_discharge_never_sends_0_w_while_pv_produces():
    with controlled({'house': 6000, 'sky': cloudy(3, spread=2500)}) as site:
        site.run(HOLD, 1800)
        assert min(site.server.writes) >= (UPPER, 200) and site.server.withheld < 10
        site.set(sky=None, solar=0)
        site.advance(5)
        assert site.sent(HOLD) == [(UPPER, 0)]


def test_a_blocked_discharge_still_stores_the_surplus():
    with controlled({'solar': 4000, 'house': 500}) as site:
        site.run(HOLD, 60)
        assert (site.server.battery, site.server.grid) == (-3500, 0)
        site.set(house=5000)
        site.advance(5)
        assert (site.server.battery, site.server.grid) == (0, 1000)


@pytest.mark.parametrize('every,energy', [(5, 6), (30, 30)])
def test_at_night_a_blocked_battery_rests_but_for_a_short_look_for_pv(every, energy):
    with controlled(NIGHT) as site:
        site.run(HOLD, 3600, every)
        assert site.server.discharged <= energy and site.server.charged == 0


@pytest.mark.parametrize('house,seconds', [(6000, 420), (300, 60)])
def test_a_full_battery_does_not_keep_new_pv_back_for_long(house, seconds):
    with controlled({'solar': 0, 'house': house, 'soc': 100}) as site:
        site.run(HOLD, 300)
        site.set(solar=5000)
        site.run(HOLD, seconds)
        assert site.server.used == 5000 and site.server.battery == 0


def test_a_plant_that_follows_late_neither_drains_the_battery_nor_keeps_pv_back():
    with controlled({**NIGHT, 'lag': 7, 'soc': 100}) as site:
        site.run(HOLD, 3600)
        assert site.server.discharged < 12
        site.set(solar=1500)
        site.run(HOLD, 420)
        assert site.server.used == 1500


def test_a_limit_lifted_for_a_moment_comes_back():
    # With much PV and room above it the limit reaches the rated power and is none any more.
    with controlled({'solar': 9500, 'house': 300, 'soc': 100}) as site:
        site.run(HOLD, 90)
        assert site.server.limits == {}
        site.set(solar=1000, house=6000)
        site.run(HOLD, 10)
        assert site.server.limits == {UPPER: 1000} and site.server.battery == 0


def test_a_partial_discharge_limit_is_set_only_while_the_house_needs_more():
    limited = BatteryCommand('limits', 5000, 1000)
    with controlled(NIGHT) as site:
        site.run(limited, 60)
        assert (site.server.battery, site.server.limits) == (1000, {UPPER: 1000})
        site.set(solar=700)
        site.run(limited, 10)
        assert site.server.battery == 1000
        site.set(house=1200)
        site.advance(5)
        assert site.sent(limited) == [(UPPER, 10000)] and site.driver.limits_held is False
        site.advance(5)
        assert site.sent(limited) == [] and site.server.battery == 500


# The charge limit

def test_a_battery_that_must_rest_rests_and_the_surplus_is_exported():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 600)
        assert (site.server.battery, site.server.grid) == (0, -3500)
        assert site.server.limits[LOWER] == 4000 <= site.server.limits[UPPER]


@pytest.mark.parametrize('state', [NIGHT, {'solar': 500, 'house': 500}, {'solar': 4000, 'soc': 100}])
def test_the_lower_limit_is_left_alone_while_the_battery_would_not_charge(state):
    with controlled(state) as site:
        site.run(REST, 60)
        assert {register for register, _ in site.server.writes} == {UPPER}


@pytest.mark.parametrize('takes,expected', [(5000, 1500), (1200, 1200)])
def test_a_partial_charge_limit_is_only_set_for_a_battery_that_takes_more(takes, expected):
    with controlled({'solar': 4000, 'takes': takes}) as site:
        site.run(BatteryCommand('limits', 1500, 5000), 60)
        assert -site.server.battery == expected
        assert site.server.limits == ({LOWER: 2500} if takes > 1500 else {})


def test_the_battery_rests_on_average_under_a_changing_sky():
    with controlled({'house': 500, 'sky': cloudy(1)}) as site:
        site.run(REST, 3600)
        assert site.server.discharged > 20 and abs(site.server.charged - site.server.discharged) < 15


@pytest.mark.parametrize('every,energy', [(5, 5.6), (30, 33.3)])
def test_when_pv_breaks_away_a_charge_limit_costs_the_battery_one_interval(every, energy):
    with controlled({'solar': 4000}) as site:
        site.run(REST, 120, every)
        site.driver.apply(REST, {})
        site.set(solar=0)
        site.advance(every)
        site.run(REST, 120, every)
        assert energy - .1 < site.server.discharged < energy + 3 and site.server.limits.get(LOWER, -10000) == -10000


def test_what_a_resting_battery_gave_when_pv_broke_away_it_gets_back():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 55)
        site.advance(15)
        site.set(solar=2000)
        site.advance(15)
        site.run(REST, 300)
        assert site.server.discharged > 8 and abs(site.server.charged - site.server.discharged) < 2
        assert site.server.battery == 0


@pytest.mark.parametrize('command', [REST, BatteryCommand('limits', 1000, 0)])
def test_the_lower_limit_never_allows_grid_power_into_the_battery(command):
    with controlled({'solar': 500, 'forced': -3000}) as site:
        assert all(value >= 0 for register, value in site.sent(command) if register == LOWER)


@pytest.mark.parametrize('discharge', [0, 5000])
def test_a_lifted_lower_limit_is_not_set_again_for_a_battery_that_takes_less(discharge):
    limited = BatteryCommand('limits', 1000, discharge)
    with controlled({'solar': 3000}) as site:
        site.run(limited, 30)
        site.set(house=2500)
        site.run(limited, 30)
        site.set(house=500, takes=500)
        site.server.writes.clear()
        site.run(limited, 30)
        assert LOWER not in {register for register, _ in site.server.writes}


def test_a_lower_limit_no_longer_needed_is_lifted_once():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        assert [item for item in site.sent(HOLD) if item[0] == LOWER] == [(LOWER, -10000)]
        site.advance(plugin.RENEW_S)
        assert {register for register, _ in site.sent(HOLD)} == {UPPER}


def test_the_lower_limit_stays_within_what_the_fems_allows():
    with controlled({'solar': 4000}) as site:
        site.server.reported[704] = 2500.
        assert (LOWER, 2500) in site.sent(REST)


# Charging from the grid

@pytest.mark.parametrize('solar,house', [(0, 500), (1000, 500), (2000, 4000)])
def test_pv_charges_first_and_the_grid_adds_the_rest(solar, house):
    with controlled({'solar': solar, 'house': house}) as site:
        site.run(CHARGE, 300)
        assert -site.server.battery == 3000 and site.server.withheld == 0
        assert site.server.grid == house + 3000 - solar


def test_more_pv_than_asked_for_goes_into_the_battery_as_well():
    with controlled({'solar': 5000, 'house': 500}) as site:
        site.run(CHARGE, 60)
        assert (site.server.battery, site.server.grid) == (-4500, 0)


def test_grid_charging_needs_its_own_switch():
    with controlled(NIGHT, grid_charge_supported=False) as site:
        assert not site.driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            site.driver.apply(CHARGE, {})
        assert not site.server.writes


@pytest.mark.parametrize('state,withheld', [
    ({'solar': 6000, 'takes': 800}, 1), ({'solar': 6000, 'soc': 100}, 1),
    ({'solar': 3000, 'house': 4000, 'takes': 800}, 80)])
def test_a_battery_that_takes_less_does_not_cost_pv(state, withheld):
    with controlled(state) as site:
        assert site.run(BatteryCommand('grid_charge', 5000), 900) == 0
        assert site.server.used == state['solar'] and site.server.withheld < withheld
        assert site.driver.grid_charge_available


def test_a_charge_without_effect_is_tried_again_and_then_given_up():
    with controlled({**NIGHT, 'takes': 0}) as site:
        assert site.run(CHARGE, plugin.START_S + 5) == 0
        assert site.run(CHARGE, 60) == 12 and site.server.battery == 0
        assert not site.driver.grid_charge_available
        site.run(CHARGE, plugin.RETRY_S)
        assert site.driver.failures == 1
        site.set(takes=5000)
        site.run(CHARGE, 60)
        assert site.driver.failures == 0 and site.server.battery == -3000
        site.set(takes=0)
        site.run(CHARGE, 2 * (plugin.START_S + plugin.RETRY_S))
        assert site.driver.grid_charge
        site.run(CHARGE, 2 * (plugin.START_S + plugin.RETRY_S))
        assert not site.driver.grid_charge


def test_a_full_battery_is_no_failed_charge():
    with controlled({**NIGHT, 'soc': 100}) as site:
        assert site.run(CHARGE, 3600) == 0 and site.driver.failures == 0


# Time limit, writes and restarts

def test_unchanged_and_small_changes_are_only_sent_to_renew_the_limit():
    with controlled({'solar': 4000, 'house': 6000}) as site:
        assert site.sent(HOLD) == [(UPPER, 4000)]
        written = []
        for second in range(5, 65, 5):
            site.set(solar=4000 + second)
            site.advance(5)
            written += [(second, *item) for item in site.sent(HOLD)]
        assert written == [(15, UPPER, 4015), (30, UPPER, 4030), (45, UPPER, 4045), (60, UPPER, 4060)]
        site.set(solar=3900)
        site.advance(5)
        assert site.sent(HOLD) == [(UPPER, 3900)]


def test_less_charging_from_the_grid_is_sent_at_once_and_a_little_more_waits():
    with controlled(NIGHT) as site:
        site.run(CHARGE, 10)
        # The limit of the grid connection may be what asks for less.
        assert site.sent(BatteryCommand('grid_charge', 2990)) == [(UPPER, -2990)]
        assert site.sent(BatteryCommand('grid_charge', 2990)) == [] == site.sent(BatteryCommand('grid_charge', 3080))
        site.set(solar=50)
        assert site.sent(BatteryCommand('grid_charge', 3080)) == []
        site.set(takes=1000)
        site.run(CHARGE, 60)
        site.driver.apply(CHARGE, {})
        # The battery takes less anyway.
        assert site.sent(BatteryCommand('grid_charge', 2900)) == []


def test_a_limit_that_was_confirmed_but_not_carried_out_is_sent_again():
    with controlled({**NIGHT, 'ignored': 1}) as site:
        site.run(HOLD, plugin.RENEW_S + 5)
        assert site.server.battery == 0


def test_a_charge_only_begins_once_the_limit_from_before_is_lifted():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 10)
        limits = dict(site.server.limits)
        site.server.errors[LOWER] = 4
        for command, failure in ((CHARGE, GridChargeUnavailable), (HOLD, DeviceReadError)):
            with pytest.raises(failure):
                site.driver.apply(command, {})
        assert site.server.limits == limits
        site.server.errors.clear()
        assert site.run(CHARGE, 30) == 2 and site.server.limits[LOWER] == -10000 and site.server.battery <= -3000


def test_without_commands_the_fems_regulates_alone_after_its_time_limit():
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.advance(59 - site.server.age)
        assert site.server.battery == 0
        site.advance(1)
        assert site.server.battery == 2000 and not site.server.limits
        site.advance(60)
        # The next command takes over again; the time in between is no failure.
        assert site.sent(HOLD) == [(UPPER, 0)] and site.server.battery == 0


@pytest.mark.parametrize('every,blocked', [(30, True), (55, True), (90, False)])
def test_slow_regulation_holds_until_the_time_limit_and_is_no_failure(every, blocked):
    with controlled({'solar': 0, 'house': 6000}) as site:
        site.run(HOLD, 20 * every, every)
        assert (site.server.discharged < 60) is blocked


@pytest.mark.parametrize('way', ['lost', 'landed'])
def test_a_lost_answer_is_followed_by_the_limit_again(way):
    with controlled({'solar': 4000}) as site:
        site.server.errors[UPPER] = way
        with pytest.raises(OSError) as failure:
            site.driver.apply(REST, {})
        assert brief_device_failure(failure.value) and site.driver.limits_held is True
        del site.server.errors[UPPER]
        # Whatever arrived: the lower limit gives way first.
        assert site.sent(REST) == [(LOWER, -10000), (UPPER, 7500), (LOWER, 4000)]


@pytest.mark.parametrize('held', [True, None])
def test_limits_from_before_a_restart_are_not_kept_alive(held):
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        site.restart(held)
        site.set(solar=0)
        assert site.sent(HOLD) == [(LOWER, -10000), (UPPER, 0)]
        site.advance(20)
        assert site.server.limits == {LOWER: -10000, UPPER: 0} and site.sent(HOLD) == [(UPPER, 0)]


@pytest.mark.parametrize('command', [FREE, None])
def test_after_a_restart_the_limits_are_lifted_when_none_is_needed(command):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.restart(True)
        site.server.writes.clear()
        site.driver.apply(command, {}) if command else site.driver.release({})
        assert sorted(site.server.writes) == NEUTRAL and site.driver.limits_held is False


def test_the_release_lifts_the_limits_once_and_sends_nothing_more():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        site.server.writes.clear()
        site.driver.release({})
        assert site.server.writes == NEUTRAL and site.driver.limits_held is False
        assert (site.server.battery, site.server.grid) == (-3500, 0)
        site.server.requests.clear()
        site.driver.release({})
        assert not site.server.requests


@pytest.mark.parametrize('register,failure', [
    (UPPER, 'lost'), (UPPER, 'landed'), (UPPER, 4), (UPPER, 6), (500, 'empty'), (500, 2), (604, 'empty')])
def test_a_release_that_failed_is_repeated(register, failure):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        if failure == 'empty':
            site.server.empty[register] = 1
        else:
            site.server.errors[register] = failure
        with pytest.raises(OSError):
            site.driver.release({})
        assert site.driver.limits_held is True
        site.server.errors.clear()
        site.driver.release({})
        assert site.server.limits[UPPER] == 10000 and site.driver.limits_held is False


def test_the_release_also_lifts_a_limit_close_to_none():
    with controlled({'solar': 9950, 'house': 9000}) as site:
        assert site.sent(HOLD) == [(UPPER, 9950)]
        site.driver.release({})
        assert site.server.limits[UPPER] == 10000


def test_the_release_ends_a_limit_even_when_the_fems_does_not():
    with controlled({**NIGHT, 'timeout': 0}) as site:
        site.run(HOLD, 30)
        site.driver.release({})
        site.advance(600)
        assert site.server.battery == 2000


# What must not be controlled

@pytest.mark.parametrize('state,answer', [({'app': False}, None), ({'storage': ''}, None), ({}, 2), ({}, 4)])
def test_without_the_app_for_write_access_nothing_is_sent(state, answer):
    with controlled(state) as site:
        if answer:
            site.server.errors[500] = answer
        # A single answer may be wrong.
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.advance(5)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.reason == 'write_access_missing' and site.driver.limits_held is False
        assert 16 not in {function for function, *_ in site.server.requests}


@pytest.mark.parametrize('register', [302, 500, 604])
def test_a_command_goes_on_after_an_answer_of_only_zeros(register):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.server.empty[register] = 1
        with pytest.raises(OSError) as failure:
            site.driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        site.advance(5)
        site.run(HOLD, 60)
        assert site.server.discharged < 1


@pytest.mark.parametrize('code', [3, 4])
def test_a_limit_refused_for_a_moment_is_sent_again(code):
    with controlled({'solar': 1000, 'house': 6000}) as site:
        site.run(HOLD, 30)
        site.set(solar=3000)
        site.server.errors[UPPER] = code
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.advance(5)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.exception_code == code and not brief_device_failure(failure.value)
        del site.server.errors[UPPER]
        site.driver.apply(HOLD, {})
        assert site.server.limits[UPPER] == 3000 and 'refused' not in site.driver.since


def test_a_refused_charge_holds_the_battery_instead():
    with controlled(NIGHT) as site:
        site.server.errors[UPPER] = 3
        with pytest.raises(GridChargeUnavailable):
            site.driver.apply(CHARGE, {})
        del site.server.errors[UPPER]
        site.driver.apply(HOLD, {})
        assert site.server.battery == 0 and not site.driver.grid_charge_available
        site.advance(5)
        assert site.run(CHARGE, 30) == 1 and site.server.battery == -3000


def test_a_charge_that_is_refused_again_and_again_is_asked_for_less_often():
    with controlled(NIGHT) as site:
        asked = []
        for _ in range(0, 300, 5):
            site.server.errors[UPPER] = 3
            count = len(site.server.requests)
            with pytest.raises(GridChargeUnavailable):
                site.driver.apply(CHARGE, {})
            if len(site.server.requests) > count:
                asked.append(site.now)
            site.server.errors.clear()
            site.driver.apply(HOLD, {})
            site.advance(5)
        assert [later - at for at, later in zip(asked, asked[1:])] == [10, 20, 30, 40, 50, 60, 60]
        site.advance(60)
        assert site.run(CHARGE, 30) == 0 and site.server.battery == -3000
        # Once accepted, the next refusal is a first one again.
        site.server.errors[UPPER] = 3
        with pytest.raises(GridChargeUnavailable):
            site.driver.apply(CHARGE, {})
        site.server.errors.clear()
        assert site.run(CHARGE, 15) == 2


def test_what_a_full_battery_took_is_forgotten_once_it_has_discharged():
    with controlled({**NIGHT, 'takes': 500}) as site:
        site.run(CHARGE, 600)
        site.run(HOLD, 30)
        site.set(takes=5000)
        site.run(CHARGE, 60)
        assert site.server.battery == -500
        site.run(FREE, 60)
        site.run(CHARGE, 30)
        assert site.server.battery == -3000


@pytest.mark.parametrize('code', [1, 2])
def test_a_refused_limit_means_no_write_access(code):
    with controlled(NIGHT) as site:
        site.server.errors[UPPER] = code
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.reason == 'write_access_missing' and site.driver.limits_held is False
        site.driver.release({})
        assert not site.server.writes


def test_a_busy_fems_is_asked_again():
    with controlled(NIGHT) as site:
        for register in (500, UPPER):
            site.server.errors = {register: 6}
            with pytest.raises(ModbusError) as failure:
                site.driver.apply(HOLD, {})
            assert brief_device_failure(failure.value)
        site.server.errors = {}
        site.driver.apply(HOLD, {})
        assert site.server.battery == 0


def test_an_app_removed_meanwhile_does_not_block_the_release():
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.set(app=False)
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.release({})
            site.advance(5)
        site.driver.release({})
        assert site.driver.limits_held is False


@pytest.mark.parametrize('state,reported,reason', [
    ({'second': 1500}, {}, 'storage_unsupported'), ({'rated': 50000}, {}, 'storage_unsupported'),
    ({}, {339: 100.}, 'storage_unsupported'), ({}, {415: 0.}, 'storage_unsupported'),
    ({}, {303: NAN}, 'telemetry_missing'), ({}, {339: NAN}, 'telemetry_missing'), ({}, {415: NAN}, 'telemetry_missing'),
    ({}, {604: NAN}, 'telemetry_missing'), ({}, {618: NAN}, 'telemetry_missing'), ({}, {618: 0.}, 'telemetry_missing'),
    ({}, {704: NAN}, 'telemetry_missing')])
def test_values_that_do_not_fit_a_single_home_send_nothing_and_end_control(state, reported, reason):
    with controlled(state) as site:
        site.server.reported.update(reported)
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.advance(5)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.reason == reason and not site.server.writes


def test_values_that_do_not_fit_for_a_moment_do_not_add_up():
    with controlled(NIGHT) as site:
        for _ in range(5):
            site.server.reported[604] = 9000.
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.advance(15)
            del site.server.reported[604]
            site.driver.apply(HOLD, {})
            site.advance(5)


def test_a_change_between_two_requests_is_looked_at_again():
    with controlled(NIGHT) as site:
        ratings, looks = site.driver.connection.ratings, []

        def late():
            looks.append(ratings())
            return (9000., *looks[-1][1:]) if len(looks) == 1 else looks[-1]
        with patch.object(site.driver.connection, 'ratings', late):
            assert site.sent(HOLD) == [(UPPER, 0)] and len(looks) == 2


def test_losses_of_the_inverter_are_no_contradiction():
    with controlled({'solar': 0, 'house': 5000}) as site:
        site.server.reported[415] = 5400.
        site.driver.apply(HOLD, {})
        assert site.server.limits == {UPPER: 0}


def test_a_storage_with_a_fault_pauses_control():
    with controlled({**NIGHT, 'state': 3}) as site:
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.reason == 'storage_fault' and pauses_control(failure.value) and not site.server.writes


@pytest.mark.parametrize('command,forced', [(HOLD, 3000), (REST, -3000)])
def test_a_limit_without_effect_is_reported_and_an_effect_forgives(command, forced):
    with controlled({'solar': 4000, 'house': 5000 if forced > 0 else 500}) as site:
        site.run(command, 30)
        site.set(forced=forced)
        site.advance(5)
        site.run(command, plugin.EFFECT_S)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(command, {})
        assert failure.value.reason == 'battery_not_following'
        site.set(forced=None)
        site.advance(5)
        site.driver.apply(command, {})


def test_another_control_with_a_fixed_power_is_noticed_by_its_effect():
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        with pytest.raises(ModbusError) as failure:
            for _ in range(60):
                site.server.limits[FIXED] = 1500
                site.advance(5)
                site.driver.apply(HOLD, {})
        assert failure.value.reason == 'battery_not_following'


@pytest.mark.parametrize('every', [5, 30])
def test_a_changing_sky_is_not_taken_for_a_limit_without_effect(every):
    with controlled({'house': 500, 'sky': cloudy(2, spread=1500)}) as site:
        site.run(REST, 3600, every)
        site.run(HOLD, 1800, every)


def test_the_write_monitor_gets_watts_of_both_limits():
    with controlled({'solar': 4000}) as site:
        reported = []
        site.driver.write_listener = lambda *item: reported.append(item)
        site.driver.apply(REST, {})
        site.driver.release({})
        assert reported == [('min_ac_power', 4000), ('max_ac_power', 4000),
                            ('max_ac_power', 10000), ('min_ac_power', -10000)]
