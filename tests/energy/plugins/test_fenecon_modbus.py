"""FENECON FEMS: register profile, limits that follow the PV power and grid charging over a local emulator."""
from contextlib import contextmanager
from datetime import timedelta
import json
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
from helpers.storage_group import storage_group

FREE, HOLD = BatteryCommand('limits', 5000, 5000), BatteryCommand('block_discharge', 5000, 0)
REST = BatteryCommand('limits', 0, 0)
CHARGE = BatteryCommand('grid_charge', 3000)
NIGHT = {'solar': 0, 'house': 2000}
SUNNY = {'solar': 5000, 'house': 500}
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

    def look(self):
        return self.driver.read({}, NOW + timedelta(seconds=self.now))

    def run_looks(self, seconds):
        for _ in range(0, seconds, 5):
            self.advance(5)
            self.look()

    def over(self):
        """The time limit has passed since the last write; only then the mark may go."""
        self.look()
        assert self.driver.limits_held is True
        self.advance(plugin.OVER_S)
        self.look()
        return self.driver.limits_held is False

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

    def restart(self, held, **options):
        """Another driver for the same device, which knows only the mark kept by control."""
        values = {'host': '127.0.0.1', 'port': self.driver.client.port, 'remote_control': True,
                  'grid_charge_supported': True, **POWERS, **options}
        self.driver.client.close()
        self.driver = BATTERY_DRIVERS['fenecon_modbus'](None, values)
        self.driver.limits_held = held


@contextmanager
def controlled(state=None, settled=True, **options):
    """``settled``: no longer the first command after a start, which lifts what may be left from before."""
    with fenecon(state, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        site = Site(driver, server)
        driver.settled = settled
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


def test_a_backup_told_last_goes_on_to_count_but_the_grid_only_as_long_as_it_is_told():
    with fenecon() as (driver, server):
        for minute, (supply, mode) in enumerate((
                (0, None), (UNSET, None), (1, 'grid'), (0, 'unknown'), (2, 'backup'), (UNSET, 'backup'), (1, 'grid'))):
            server.supply = supply
            # Also when the FEMS is asked again what it is.
            driver.connection.identified = None
            now = NOW + timedelta(minutes=minute)
            value = driver.read({}, now).power_supply
            assert (value and (value.mode, value.sample)) == (mode and (mode, None if mode == 'unknown' else now))


def test_backup_pauses_the_control_and_so_does_a_fems_that_no_longer_tells_about_the_grid():
    with temporary_project_directory() as directory, fenecon() as (driver, server):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        paused = []
        for clock, supply in enumerate((0, 1, 0, UNSET, 1, 2, 0, 1, UNSET, UNSET, UNSET, 1), 1):
            server.supply = supply
            now = NOW + timedelta(seconds=25 * clock)
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, 25 * clock)
            paused.append(app.backup_paused)
        # Never told, or missing for a moment: no pause.
        assert paused == [False] * 5 + [True] * 2 + [False] * 3 + [True, False]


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
        assert abs(site.server.battery) == 5000 and site.over()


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


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('limits', 4000, 0)])
def test_a_blocked_discharge_still_stores_the_surplus(command):
    with controlled({'solar': 4000, 'house': 500}) as site:
        site.run(command, 60)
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
        assert site.sent(limited) == [(UPPER, 10000)]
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
def test_when_pv_breaks_away_a_charge_limit_costs_the_battery_little_more_than_one_interval(every, energy):
    with controlled({'solar': 4000}) as site:
        site.run(REST, 120, every)
        site.driver.apply(REST, {})
        site.set(solar=0)
        site.advance(every)
        site.run(REST, 120, every)
        assert energy - .1 < site.server.discharged < energy + 7 and site.server.limits.get(LOWER, -10000) == -10000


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


def test_a_lower_limit_no_longer_needed_is_lifted_with_two_commands():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        # The first one may be confirmed without being carried out.
        for lifted in ([(LOWER, -10000)], [(LOWER, -10000)], []):
            assert [item for item in site.sent(HOLD) if item[0] == LOWER] == lifted
            site.advance(plugin.RENEW_S)


def test_the_lower_limit_stays_within_what_the_fems_allows():
    with controlled({'solar': 4000}) as site:
        site.server.reported[704] = 2500.
        assert (LOWER, 2500) in site.sent(REST)


@pytest.mark.parametrize('every', [5, 11])
def test_the_battery_also_rests_on_average_while_pv_changes_with_every_command(every):
    with controlled({'house': 500, 'sky': cloudy(1)}) as site:
        site.run(REST, 7200, every)
        # Everything it takes too much it gives back later, and the other way round.
        assert abs(site.server.charged - site.server.discharged) < .1 * site.server.charged + 20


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


def test_a_charge_without_effect_is_tried_again_and_then_given_up_for_hours():
    with controlled({**NIGHT, 'takes': 0, 'lowest': -5000}) as site:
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
        assert site.driver.failures == 2
        site.run(CHARGE, 2 * (plugin.START_S + plugin.RETRY_S))
        assert site.driver.failures == 3 and not site.driver.grid_charge_available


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
        assert [register for register, _ in site.sent(REST)] == [UPPER, LOWER]
        assert (site.server.battery, site.server.limits[LOWER]) == (0, 4000)
        site.server.errors[LOWER] = way
        site.set(solar=2000)
        with pytest.raises(OSError):
            site.driver.apply(REST, {})
        del site.server.errors[LOWER]
        # Whatever arrived: the lower limit gives way first, the upper one only follows once that is certain.
        assert site.sent(REST) == [(LOWER, 2000), (UPPER, 4000)]
        site.advance(5)
        assert site.sent(REST)[0] == (LOWER, 2000) and site.server.limits[UPPER] < 4000


@pytest.mark.parametrize('held', [True, None])
def test_limits_from_before_a_restart_are_not_kept_alive(held):
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        site.restart(held)
        site.set(solar=0)
        # The upper one first: it may be a charge, which must not be renewed. The lower one may be above the new one.
        assert site.sent(HOLD) == NEUTRAL
        site.advance(5)
        assert site.sent(HOLD) == [(LOWER, -10000), (UPPER, 0)]
        site.advance(20)
        assert site.sent(HOLD) == [(UPPER, 0)]


@pytest.mark.parametrize('command', [FREE, None])
def test_after_a_restart_the_limits_are_lifted_when_none_is_needed(command):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.restart(True)
        site.server.writes.clear()
        site.driver.apply(command, {}) if command else site.driver.release({})
        assert site.server.writes == NEUTRAL and site.over()


def test_the_release_lifts_the_limits_once_and_sends_nothing_more():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        site.server.writes.clear()
        site.driver.release({})
        assert site.server.writes == NEUTRAL
        assert (site.server.battery, site.server.grid) == (-3500, 0)
        for _ in range(3):
            site.server.requests.clear()
            site.driver.release({})
            assert not site.server.requests
            if site.driver.limits_held:
                assert site.over()
        assert site.server.writes == NEUTRAL
        # Nothing is left that the next command has to lift.
        assert site.sent(HOLD)[1:] == []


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
        assert site.server.limits[UPPER] == 10000 and site.over()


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


def test_a_connection_that_fails_is_no_missing_app():
    with controlled() as site:
        site.server.errors[500] = 'lost'
        for _ in range(0, plugin.DOUBT_S + 10, 5):
            with pytest.raises(ModbusError) as failure:
                site.driver.apply(HOLD, {})
            assert failure.value.reason == 'connection_closed'
            site.advance(5)


def test_the_time_limit_counts_from_a_write_whose_answer_was_lost():
    with controlled(NIGHT) as site:
        site.run(HOLD, 40)
        site.server.errors[UPPER] = 'landed'
        with pytest.raises(OSError):
            site.driver.release({})
        site.server.errors.clear()
        site.server.writes.clear()
        site.run_looks(plugin.OVER_S - 5)
        assert not site.server.writes and site.driver.limits_held is True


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


def test_an_app_removed_meanwhile_does_not_block_the_release_for_long():
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.set(app=False)
        assert released(site) >= 9 and site.driver.limits_held is False
        site.driver.release({})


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


def less(watts):
    return BatteryCommand('grid_charge', watts)


@pytest.mark.parametrize('before,state,command,start,low', [
    # Discharging is positive in the emulator.
    (less(5000), NIGHT, HOLD, -5000, 0), (less(5000), NIGHT, FREE, -5000, 2000),
    (less(5000), NIGHT, less(1000), -5000, -1000),
    (FREE, {'solar': 0, 'house': 6000}, HOLD, 5000, 0),
    (FREE, {'solar': 0, 'house': 6000}, BatteryCommand('limits', 5000, 1000), 5000, 1000),
    (FREE, {'solar': 5500, 'house': 500}, REST, -5000, 0)],
    ids=['hold', 'free', 'less', 'hold discharging', 'less discharging', 'rest'])
def test_a_battery_that_comes_down_slowly_follows_the_limits(before, state, command, start, low):
    with controlled(state) as site:
        site.run(before, 60)
        assert site.server.battery == start
        for second in range(0, 900, 5):
            # As fast as a real hybrid inverter of another maker.
            change = min(abs(low - start), 8 * second)
            site.set(forced=start + (change if low > start else -change))
            site.look()
            site.driver.apply(command, {})
            site.advance(5)
        assert site.server.battery == low


@pytest.mark.parametrize('command', [HOLD, less(1000)])
@pytest.mark.parametrize('fallen', [200, 1600])
def test_a_battery_that_no_longer_comes_down_does_not_follow_the_limits(command, fallen):
    with controlled(NIGHT) as site:
        site.run(less(5000), 60)
        for second in range(0, fallen // 8, 5):
            site.set(forced=-5000 + 8 * second)
            site.run(command, 5)
        with pytest.raises(ModbusError) as failure:
            for second in range(0, 2 * plugin.EFFECT_S, 5):
                # Up and down around the same power.
                site.set(forced=-5000 + fallen + (200 if second % 10 else -200))
                site.run(command, 5)
        assert failure.value.reason == 'battery_not_following'
        assert plugin.EFFECT_S - 30 <= second <= plugin.EFFECT_S + 5


@pytest.mark.parametrize('before,command,start', [
    (less(5000), HOLD, NIGHT), (less(5000), less(1000), NIGHT), (REST, REST, {'solar': 5000, 'house': 500})],
    ids=['hold', 'less', 'discharging'])
@pytest.mark.parametrize('powers', [(5250, 4850), (4850, 5250), (5300, 5300)])
def test_a_battery_around_the_former_limit_does_not_follow_the_new_one(before, command, start, powers):
    with controlled(start) as site:
        site.run(before, 60)
        with pytest.raises(ModbusError) as failure:
            for second in range(0, 2 * plugin.EFFECT_S, 5):
                # At times above the former limit, at times below; without the sun it is fed into the grid.
                power = powers[second // 5 % 2]
                site.set(solar=0, forced=power if before is REST else -power)
                site.look()
                site.run(command, 5)
        assert failure.value.reason == 'battery_not_following'
        assert plugin.EFFECT_S - 5 <= second <= plugin.EFFECT_S + 10


def test_a_charge_a_little_above_the_raised_one_is_no_failure():
    with controlled(NIGHT) as site:
        site.run(less(3000), 60)
        for second in range(0, 2 * plugin.EFFECT_S, 5):
            site.set(forced=-5250 if second % 10 else -5000)
            site.look()
            site.run(less(5000), 5)


@pytest.mark.parametrize('restart', [False, True])
def test_a_charge_that_comes_down_slowly_does_not_keep_the_release_open(restart):
    with controlled(NIGHT) as site:
        site.run(less(5000), 60)
        site.look()
        if restart:
            site.restart(True)
        noted = []
        with patch.object(plugin, 'report_plugin_read', side_effect=lambda *_, error, **__: noted.append(error)):
            site.server.writes.clear()
            site.driver.release({})
            for second in range(0, 1200, 5):
                site.set(forced=min(2000, -5000 + 8 * second))
                site.advance(5)
                site.look()
            # The limits are lifted again at most once a minute.
            assert set(site.server.writes) == set(NEUTRAL) and len(site.server.writes) < 20
        assert site.driver.limits_held is False and not any(noted)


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
        assert reported == [('max_ac_power', 7500), ('min_ac_power', 4000),
                            ('max_ac_power', 10000), ('min_ac_power', -10000)]


def test_the_write_monitor_knows_how_often_a_limit_is_repeated():
    with controlled({'solar': 4000}) as site:
        reported = []
        site.driver.write_listener = lambda *item: reported.append(item)
        site.run(REST, 300)
        renewed = site.driver.write_durability.renewed
        assert {name: sum(item[0] == name for item in reported) for name in renewed} == {
            'max_ac_power': 300 // renewed['max_ac_power'], 'min_ac_power': 300 // renewed['min_ac_power']}


# What is in effect, what is proven, and since when

def released(site, seconds=300, every=5):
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


@pytest.mark.parametrize('command', [None, FREE, HOLD])
@pytest.mark.parametrize('code', [3, 4])
def test_a_charge_that_cannot_be_ended_is_not_kept_alive_by_the_attempts(command, code):
    with controlled(NIGHT) as site:
        site.run(CHARGE, 30)
        site.server.errors[UPPER] = code
        for _ in range(0, plugin.EXPIRY_S, 5):
            with pytest.raises(ModbusError if command is None else OSError):
                site.driver.apply(command, {}) if command else site.driver.release({})
            site.advance(5)
        assert site.server.battery == 2000 and not site.server.limits


def test_a_charge_from_before_a_restart_is_not_kept_alive_by_the_attempts():
    with controlled(NIGHT) as site:
        site.run(CHARGE, 30)
        site.restart(True)
        site.server.errors[UPPER] = 4
        assert released(site) > 5 and site.server.battery == 2000 and not site.server.limits


@pytest.mark.parametrize('limit,battery', [(0, 0), (1000, -1000)])
def test_a_charge_limit_also_holds_back_the_power_of_another_pv_inverter(limit, battery):
    with controlled({'solar': 0, 'other': 3500, 'house': 500}) as site:
        site.run(BatteryCommand('limits', limit, 5000), 60)
        assert site.server.battery == battery and site.server.grid == -3000 - battery
        site.set(other=0)
        site.advance(5)
        # The limit never makes the battery take power from the grid.
        assert site.server.battery == 500


@pytest.mark.parametrize('rated', [-4000., 0., NAN])
@pytest.mark.parametrize('restart', [False, True])
def test_the_release_never_writes_a_rated_power_that_cannot_be_true(rated, restart):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        if restart:
            settings = dict(site.driver.held_settings)
            site.restart(True)
            site.driver.held_settings = settings
        site.server.reported[618] = rated
        site.driver.release({})
        # The one the FEMS has told before counts.
        assert site.server.limits[UPPER] == 10000 and site.server.battery == 2000


def test_without_any_rated_power_the_limits_are_left_to_their_time_limit():
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.restart(True)
        site.server.reported[618] = NAN
        site.server.writes.clear()
        assert released(site) > 5 and not site.server.writes and site.server.battery == 2000


@pytest.mark.parametrize('later', [0, UNSET])
def test_a_backup_seen_first_by_a_command_stops_it_and_is_reported(later):
    with controlled(NIGHT) as site:
        site.look()
        site.server.supply = 2
        for command in (CHARGE, HOLD):
            with pytest.raises(DeviceReadError):
                site.driver.apply(command, {})
        assert not site.server.writes
        site.server.supply = later
        assert site.look().power_supply.mode == 'backup'


def test_a_battery_that_does_not_follow_gets_no_new_command():
    with controlled({**NIGHT, 'forced': 3000}) as site:
        site.run(HOLD, plugin.EFFECT_S + 5)
        site.server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(CHARGE, {})
        assert failure.value.reason == 'battery_not_following' and not site.server.writes


@pytest.mark.parametrize('code', [1, 2])
def test_a_limit_in_effect_stays_known_when_another_value_is_refused(code):
    with controlled(NIGHT) as site:
        site.run(CHARGE, 30)
        site.server.errors[UPPER] = code
        for action in (lambda: site.driver.apply(HOLD, {}), lambda: site.driver.release({})):
            with pytest.raises(ModbusError) as failure:
                action()
            assert failure.value.reason == 'write_access_missing' and site.driver.limits_held is True
        site.server.errors.clear()
        site.driver.release({})
        assert site.server.battery == 2000


@pytest.mark.parametrize('timeout', [60, 0])
@pytest.mark.parametrize('command,ignored', [(HOLD, 1), (CHARGE, 1), (HOLD, 2)])
def test_a_release_that_is_only_confirmed_stays_open_until_the_limits_are_gone(command, ignored, timeout):
    with controlled({**NIGHT, 'timeout': timeout}) as site:
        site.run(command, 30)
        site.look()
        site.server.ignored = ignored
        site.driver.release({})
        assert site.driver.limits_held is True and site.server.battery != 2000
        for _ in range(0, 240, 5):
            site.driver.release({})
            site.advance(5)
            site.look()
            assert site.driver.limits_held is True or site.server.battery == 2000
        assert site.driver.limits_held is False


def test_a_missing_storage_block_is_no_proof_that_the_limits_are_gone():
    with controlled(NIGHT) as site:
        site.run(CHARGE, 30)
        site.server.errors[500] = 2
        for _ in range(0, plugin.EXPIRY_S, 5):
            with pytest.raises(OSError):
                site.driver.release({})
            assert site.driver.limits_held is True
            site.advance(5)
        # The time limit of the FEMS is over, some attempts later this is too.
        assert released(site) and site.driver.limits_held is False and site.server.battery == 2000


@pytest.mark.parametrize('state', [4, 0xFFFF])
def test_a_storage_that_does_not_tell_its_state_gets_no_command(state):
    with controlled({**NIGHT, 'state': state}) as site:
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.apply(CHARGE, {})
            site.advance(5)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(CHARGE, {})
        assert failure.value.reason == 'telemetry_missing' and not site.server.writes


@pytest.mark.parametrize('state', [0, 1, 2])
def test_a_note_or_a_warning_of_the_storage_does_not_end_control(state):
    with controlled({**NIGHT, 'state': state}) as site:
        assert site.sent(HOLD) == [(UPPER, 0)]


def test_the_power_of_another_pv_inverter_that_is_not_told_is_not_taken_for_none():
    with fenecon({'solar': 3000, 'house': 4000, 'other': 2000}) as (driver, server):
        server.reported[331] = NAN
        assert watts(driver.read({}, NOW))['inverter_ac'] is None and 'inverter_ac' in driver._source_problems
        del server.reported[331]
        driver.read({}, NOW)
        # At night its share cannot be told from the totals.
        server.reported.update({331: NAN, 327: 3000.})
        assert watts(driver.read({}, NOW))['inverter_ac'] is None


def test_a_first_limit_refused_again_and_again_ends_control_with_its_own_reason():
    with controlled(NIGHT) as site:
        site.server.errors[UPPER] = 4
        for _ in range(0, plugin.DOUBT_S, 5):
            with pytest.raises(DeviceReadError):
                site.driver.apply(HOLD, {})
            site.advance(5)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(HOLD, {})
        assert failure.value.exception_code == 4 and site.driver.limits_held is False


def test_a_battery_that_discharges_instead_of_charging_is_noticed_even_when_almost_full():
    with controlled({**NIGHT, 'forced': 200, 'soc': 97}) as site:
        with pytest.raises(ModbusError) as failure:
            site.run(CHARGE, plugin.EFFECT_S + 60)
        assert failure.value.reason == 'battery_not_following'


def test_a_charge_that_goes_on_although_less_is_asked_for_is_noticed():
    with controlled(NIGHT) as site:
        site.run(CHARGE, 30)
        site.server.ignored = 1000
        site.server.timeout = 0
        with pytest.raises(ModbusError) as failure:
            site.run(BatteryCommand('grid_charge', 2800), plugin.EFFECT_S + 10)
        assert failure.value.reason == 'battery_not_following'


def test_a_charge_that_never_ends_is_reported_until_it_does():
    with controlled({**NIGHT, 'timeout': 0}) as site:
        site.run(CHARGE, 30)
        site.look()
        site.server.ignored = 1000
        noted = []
        with patch.object(plugin, 'report_plugin_read', side_effect=lambda *_, error, **__: noted.append(error)):
            site.driver.release({})
            site.run_looks(400)
            assert site.driver.limits_held is True and noted[-1].reason == 'settings_unconfirmed'
            assert len(site.server.writes) < 20
            site.server.ignored = 0
            site.run_looks(200)
            assert site.driver.limits_held is False and noted[-1] is None and site.server.battery == 2000
            # The next release counts its attempts anew.
            count = len(noted)
            site.run(CHARGE, 30)
            site.server.ignored = 2
            site.driver.release({})
            site.run_looks(200)
            assert site.driver.limits_held is False and not any(noted[count:])


@pytest.mark.parametrize('command,state', [(HOLD, {**NIGHT, 'soc': 0}), (REST, {'solar': 4000})])
def test_a_battery_that_is_empty_or_full_does_not_keep_the_release_open(command, state):
    with controlled(state) as site:
        site.run(command, 60)
        site.look()
        site.set(soc=0 if command is HOLD else 100)
        site.driver.release({})
        for _ in range(0, 5 * plugin.OVER_S, 5):
            site.advance(5)
            site.look()
        assert site.driver.limits_held is False


def test_a_second_storage_once_found_is_not_forgotten_while_it_rests():
    with controlled({**NIGHT, 'second': 1500}) as site:
        for command in [HOLD] * 5:
            with pytest.raises(OSError):
                site.driver.apply(command, {})
            site.advance(5)
        site.set(second=0)
        with pytest.raises(ModbusError) as failure:
            site.driver.apply(CHARGE, {})
        assert failure.value.reason == 'storage_unsupported' and not site.server.writes


@pytest.mark.parametrize('state', [{'second': 1500}, {'rated': 50000}])
def test_the_release_does_not_write_to_another_plant(state):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.restart(True)
        site.set(**state)
        site.server.writes.clear()
        assert released(site) >= 12 and not site.server.writes and site.driver.limits_held is False


@pytest.mark.parametrize('state', [{'state': 3}, {'state': 0xFFFF}, {'supply': 2}])
@pytest.mark.parametrize('missing', [(), (303, 415, 339, 704)])
def test_the_release_also_works_with_a_fault_without_the_grid_and_without_other_values(state, missing):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.set(**state)
        site.server.reported.update(dict.fromkeys(missing, NAN))
        site.driver.release({})
        assert site.server.battery == 2000


@pytest.mark.parametrize('every', [3, 5, 8, 11])
def test_the_limits_never_lapse_at_the_pace_of_a_real_installation(every):
    with controlled(NIGHT) as site:
        site.run(HOLD, 600, every)
        assert site.server.discharged < 4
        ages = []
        for _ in range(20):
            site.driver.apply(HOLD, {})
            ages.append(site.server.age)
            site.advance(every)
        # FENECON recommends a new command after half the time limit.
        assert max(ages) + every <= 30


def test_after_a_long_pause_the_time_limit_has_ended_the_command():
    with controlled({**NIGHT, 'forced': 3000}) as site:
        site.run(HOLD, 100)
        site.advance(plugin.EXPIRY_S)
        # What was seen before and in between is no effect of the next command.
        site.run(HOLD, plugin.EFFECT_S)
        assert site.driver.limits_held is True


def test_another_plant_at_the_same_address_is_judged_anew():
    with controlled({**NIGHT, 'second': 1500}) as site:
        for _ in range(0, plugin.DOUBT_S + 5, 5):
            with pytest.raises(OSError):
                site.driver.apply(HOLD, {})
            site.advance(5)
        site.set(second=0)
        site.driver.connection.identified = None
        assert site.sent(HOLD) == [(UPPER, 0)]


def test_limits_that_cannot_be_lifted_again_yet_are_not_reported_before_some_attempts():
    with controlled({**NIGHT, 'timeout': 0}) as site:
        site.run(CHARGE, 30)
        site.look()
        site.server.ignored = 1
        site.driver.release({})
        site.server.errors[500] = 2
        noted = []
        with patch.object(plugin, 'report_plugin_read', side_effect=lambda *_, error, **__: noted.append(error)):
            site.run_looks(plugin.REPEATS * plugin.OVER_S)
            assert not any(noted) and site.driver.limits_held is True
            site.run_looks(plugin.OVER_S + 5)
            assert noted[-1].reason == 'settings_unconfirmed'


@pytest.mark.parametrize('before', [(), (CHARGE, FREE)])
def test_a_limit_stays_known_while_control_pauses_without_a_release(before):
    with controlled({**NIGHT, 'timeout': 0}) as site:
        if before:
            site.run(CHARGE, 10)
            site.driver.release({})
        site.run(HOLD, 30)
        site.run_looks(100)
        assert site.driver.limits_held is True and site.server.battery == 0


def test_a_rated_power_told_before_the_first_limit_is_enough():
    with controlled(NIGHT) as site:
        site.driver.apply(FREE, {})
        site.server.reported[618] = NAN
        assert site.sent(HOLD) == [(UPPER, 0)]


@pytest.mark.parametrize('command,state,battery', [(CHARGE, NIGHT, -3000), (HOLD, {'solar': 4000}, -3500)])
def test_a_command_without_an_answer_keeps_the_mark_as_long_as_it_may_be_in_effect(command, state, battery):
    with controlled(state) as site:
        site.run(command, 30)
        site.advance(60)
        repeat, release = lambda: site.driver.apply(command, {}), lambda: site.driver.release({})
        for failure, action in (('landed', repeat), (4, release)):
            site.server.errors[UPPER] = failure
            with pytest.raises(OSError):
                action()
        site.look()
        assert site.server.battery == battery and site.server.limits and site.driver.limits_held is True


def test_a_limit_that_was_refused_is_not_lifted():
    with controlled(SUNNY) as site:
        site.run(HOLD, 30)
        site.server.errors[LOWER] = 4
        with pytest.raises(OSError):
            site.driver.apply(BatteryCommand('limits', 1000, 0), {})
        site.server.errors.clear()
        site.server.writes.clear()
        site.run(HOLD, 30)
        assert {register for register, _ in site.server.writes} == {UPPER}


def test_a_limit_without_influence_does_not_keep_the_release_open():
    with controlled({'solar': 8000, 'house': 500}) as site:
        site.run(HOLD, 30)
        site.look()
        # The battery takes all it can, with the limit and without; the rest is exported.
        assert site.server.grid <= -1000
        site.driver.release({})
        assert site.over()


def test_every_lower_limit_is_lifted_twice():
    with controlled(SUNNY) as site:
        for _ in range(3):
            site.run(REST, 30)
            site.server.writes.clear()
            site.run(HOLD, 60)
            assert [item for item in site.server.writes if item[0] == LOWER] == [(LOWER, -10000)] * 2


def test_lifted_limits_are_not_sent_again_after_a_pause():
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        site.driver.apply(FREE, {})
        site.advance(100)
        assert site.sent(FREE) == []


def test_a_charge_gets_its_full_time_to_start_again_after_a_pause():
    with controlled({**NIGHT, 'forced': 0}) as site:
        for _ in range(4):
            assert site.run(CHARGE, plugin.START_S - 10) == 0
            site.run(FREE, 20)


@pytest.mark.parametrize('command', [CHARGE, BatteryCommand('grid_charge', 9000), HOLD])
@pytest.mark.parametrize('restart', [False, True])
def test_a_refused_release_stays_open_as_long_as_the_plant_shows_the_limit(command, restart):
    # The time limit of the FEMS can be set to more than the 60 s it is delivered with.
    with controlled({**NIGHT, 'timeout': 240, 'takes': 3000}) as site:
        site.run(command, 30)
        if restart:
            site.restart(True)
        site.server.errors[UPPER] = 4
        for _ in range(0, 200, 5):
            with pytest.raises(ModbusError):
                site.driver.release({})
            site.advance(5)
            site.look()
            assert site.driver.limits_held is True and site.server.battery != 2000
        site.server.errors.clear()
        site.driver.release({})
        assert site.server.battery == 2000 and site.over()


@pytest.mark.parametrize('way', [True, None, 'lost', 4])
def test_the_mark_stays_until_a_release_was_acknowledged_although_the_plant_shows_no_limit(way):
    # A time limit of 0 keeps every limit for good; as long as the sun shines the battery takes all there is.
    with controlled({'solar': 3000, 'house': 500, 'timeout': 0}) as site:
        site.run(HOLD, 30)
        if way in (True, None):
            site.restart(way)
        else:
            site.server.errors[UPPER] = way
            with pytest.raises(OSError):
                site.driver.release({})
        site.run_looks(plugin.OVER_S)
        assert site.driver.limits_held in (True, None)
        site.server.errors.clear()
        site.run_looks(2 * plugin.OVER_S + 5)
        assert site.driver.limits_held is False and site.server.limits[UPPER] == 10000


@pytest.mark.parametrize('answer', ['lost', 'landed'])
def test_a_charge_that_may_have_begun_is_ended_although_the_second_one_was_refused(answer):
    with controlled({**NIGHT, 'timeout': 0}) as site:
        site.server.errors[UPPER] = answer
        with pytest.raises(OSError):
            site.driver.apply(CHARGE, {})
        site.server.errors[UPPER] = 4
        with pytest.raises(GridChargeUnavailable):
            site.driver.apply(CHARGE, {})
        assert site.driver.limits_held is True
        site.server.errors.clear()
        site.driver.release({})
        assert site.server.battery == 2000 and site.over()


@pytest.mark.parametrize('held,state', [
    (True, {'solar': 3000, 'house': 500}), (None, {'solar': 3000, 'house': 500}), (None, {**NIGHT, 'forced': -2000})])
def test_with_control_switched_off_only_a_limit_that_is_known_and_shown_is_lifted(held, state):
    with controlled(state) as site:
        site.restart(held, remote_control=False, **dict.fromkeys(POWERS))
        site.run_looks(5 * plugin.OVER_S)
        assert not site.server.writes and site.driver.limits_held is False


def test_a_release_with_control_switched_off_meanwhile_ends_as_well():
    with controlled({**NIGHT, 'timeout': 240}) as site:
        site.run(HOLD, 30)
        site.restart(True, remote_control=False, **dict.fromkeys(POWERS))
        for _ in range(0, 90, 5):
            site.advance(5)
            site.look()
        assert site.server.battery == 2000
        site.run_looks(plugin.OVER_S)
        assert site.driver.limits_held is False


@pytest.mark.parametrize('ignored', [0, 1, 2])
@pytest.mark.parametrize('house', [500, 6000])
@pytest.mark.parametrize('command,limit,battery', [(HOLD, 0, 0), (CHARGE, -3000, -3000)])
def test_a_limit_never_crosses_one_that_may_still_be_in_effect(command, limit, battery, house, ignored):
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        site.set(solar=0, house=house, ignored=ignored)
        site.run(command, 30)
        assert (site.server.limits[UPPER], site.server.battery) == (limit, battery) and not site.server.conflicts


@pytest.mark.parametrize('ignored', [0, 1, 2])
@pytest.mark.parametrize('before', [HOLD, CHARGE])
def test_a_charge_limit_waits_until_the_upper_limit_has_given_way(before, ignored):
    with controlled({'solar': 1000}) as site:
        site.run(before, 30)
        site.set(solar=5000, ignored=ignored)
        site.run(REST, 30)
        assert site.server.battery == 0 and not site.server.conflicts


def test_a_limit_the_plant_still_shows_is_not_crossed_however_long_that_takes():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 30)
        send = site.driver.connection.limit

        def some(register, watts):
            site.server.ignored = int(register == LOWER)
            send(register, watts)
        site.set(solar=0)
        with patch.object(site.driver.connection, 'limit', some):
            site.run(HOLD, 60)
            assert site.server.battery == 4000 and site.server.limits == {LOWER: 4000, UPPER: 4000}
            with pytest.raises(ModbusError) as failure:
                site.run(HOLD, plugin.EFFECT_S)
            assert failure.value.reason == 'battery_not_following'
        site.server.ignored = 0
        site.driver.release({})
        site.advance(5)
        site.run(HOLD, 25)
        assert site.server.battery == 0


def test_more_pv_than_the_inverter_can_deliver_does_not_raise_the_lower_limit_above_the_upper_one():
    with controlled({'solar': 12000}) as site:
        site.run(HOLD, 30)
        site.run(REST, plugin.EFFECT_S + 60)
        assert site.server.limits[LOWER] == 10000 and site.server.ac == 10000


@pytest.mark.parametrize('solar', [0, 40, 1000, 2500])
@pytest.mark.parametrize('losses', [.02, .05, .08])
def test_losses_of_the_inverter_do_not_reduce_the_charge_again_and_again(solar, losses):
    with controlled({'solar': solar, 'house': 2000, 'losses': losses}) as site:
        assert site.run(CHARGE, 1200) == 0
        taken = -site.server.battery - losses * max(0, -site.server.ac)
        assert 3000 * (1 - losses) - 1 <= taken <= 3000 and site.server.withheld == 0


def test_without_the_totals_nothing_says_that_there_is_no_other_pv_inverter():
    with fenecon({'solar': 3000, 'house': 4000, 'other': 2000}) as (driver, server):
        # Never told, then only seen in the totals, then missing there too, then at night.
        for reported in ({331: NAN, 327: NAN}, {331: NAN}, {331: NAN, 327: NAN}, {331: NAN, 327: 3000.}):
            server.reported = reported
            value = driver.read({}, NOW)
            assert watts(value)['inverter_ac'] is None and 'inverter_ac' in driver._source_problems


@pytest.mark.parametrize('reported', [{327: NAN, 339: NAN}, {327: 1000.}])
def test_totals_that_are_missing_or_contradict_each_other_do_not_say_that_there_is_no_other_pv_inverter(reported):
    with fenecon({'solar': 3000}) as (driver, server):
        server.reported = {331: NAN, **reported}
        assert watts(driver.read({}, NOW))['inverter_ac'] is None


def test_another_pv_inverter_told_once_is_not_forgotten_when_the_totals_leave_it_out():
    with fenecon({'solar': 3000, 'other': 2000}) as (driver, server):
        for reported, power in (({327: NAN}, True), ({331: NAN, 327: 3000.}, False)):
            server.reported = reported
            assert (watts(driver.read({}, NOW))['inverter_ac'] is not None) is power


@pytest.mark.parametrize('state', [
    # The inverter is at its limit, or the battery takes the surplus of another PV inverter.
    {'solar': 12000, 'house': 15000}, {'solar': 0, 'other': 3500, 'house': 500}])
def test_what_the_fems_does_on_its_own_does_not_keep_the_release_open(state):
    with controlled({'solar': 1000}) as site:
        site.run(HOLD, 30)
        site.set(**state)
        noted = []
        with patch.object(plugin, 'report_plugin_read', side_effect=lambda *_, error, **__: noted.append(error)):
            site.driver.release({})
            site.run_looks(5 * plugin.OVER_S)
        assert site.driver.limits_held is False and not any(noted)


@pytest.mark.parametrize('refused', [False, True])
def test_a_charge_the_storage_needs_for_itself_does_not_end_a_discharge_block(refused):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        if refused:
            site.server.errors[UPPER] = 4
            with pytest.raises(GridChargeUnavailable):
                site.driver.apply(CHARGE, {})
            site.server.errors.clear()
        site.set(forced=-500)
        site.run(HOLD, 2 * plugin.EFFECT_S)
        assert site.driver.limits_held is True


def test_a_limit_without_an_answer_is_not_crossed_either():
    with controlled({'solar': 1000}) as site:
        site.server.errors[UPPER] = 'landed'
        with pytest.raises(OSError):
            site.driver.apply(HOLD, {})
        site.server.errors.clear()
        site.set(solar=5000, ignored=1)
        site.run(REST, 30)
        assert site.server.battery == 0


def test_the_last_limit_is_not_crossed_after_a_pause_either():
    with controlled({'solar': 4000, 'timeout': 0}) as site:
        site.run(REST, 30)
        site.set(solar=5000)
        site.driver.apply(REST, {})
        site.advance(plugin.EXPIRY_S)
        site.set(solar=4500, ignored=2)
        site.run(HOLD, 30)
        assert site.server.battery == -4000


def test_what_the_battery_gave_is_forgotten_once_it_was_free():
    with controlled({'solar': 4000}) as site:
        site.run(REST, 120, 30)
        site.set(solar=0)
        site.run(REST, 60, 30)
        site.run(FREE, 60)
        site.set(solar=4000)
        site.run(REST, 30)
        assert site.server.battery == 0


def test_a_release_forgets_that_the_battery_did_not_charge():
    with controlled({**NIGHT, 'takes': 0, 'lowest': -5000}) as site:
        assert site.run(CHARGE, plugin.START_S - 10) == 0
        site.driver.release({})
        site.advance(20)
        site.set(takes=5000)
        assert site.run(CHARGE, 30) == 0 and site.server.battery == -3000 and site.driver.failures == 0


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('grid_charge', 2000)])
def test_a_notice_about_the_release_goes_once_the_fems_follows_again(command):
    with controlled({**NIGHT, 'timeout': 0}) as site:
        site.run(CHARGE, 30)
        site.look()
        site.server.ignored = 1000
        noted = []
        with patch.object(plugin, 'report_plugin_read', side_effect=lambda *_, error, **__: noted.append(error)):
            site.driver.release({})
            site.run_looks(400)
            assert noted[-1].reason == 'settings_unconfirmed'
            for _ in range(4):
                site.driver.apply(command, {})
                site.advance(5)
                site.look()
            # Still the old charge.
            assert noted[-1].reason == 'settings_unconfirmed'
            site.server.ignored = 0
            for _ in range(8):
                site.driver.apply(command, {})
                site.advance(5)
                site.look()
            assert noted[-1] is None
            # The next release counts its attempts anew.
            count = len(noted)
            site.server.ignored = 1
            site.driver.release({})
            site.run_looks(200)
            assert not any(noted[count:]) and site.driver.limits_held is False


@pytest.mark.parametrize('asked', [100, 150, 300])
def test_a_small_charge_starts_from_rest(asked):
    with controlled(NIGHT) as site:
        site.run(HOLD, 30)
        assert site.run(BatteryCommand('grid_charge', asked), 60) == 0 and site.server.battery == -asked
        site.set(takes=0)
        assert site.run(BatteryCommand('grid_charge', asked), plugin.START_S + 60) > 0


def test_control_goes_on_releasing_after_a_restart_until_the_limits_are_gone():
    with temporary_project_directory() as directory, fenecon(NIGHT, remote_control=True) as (first, server):
        clock = [1000.]
        options = {**DEFAULTS, 'battery_type': 'fenecon_modbus', 'battery_parameters': json.dumps(
            {'host': '127.0.0.1', 'port': first.client.port, 'remote_control': True, **POWERS})}

        def started():
            return Controller(Mock(), Configuration(options, Mock(), directory))

        def held():
            return json.loads((directory / 'held_limits.json').read_text(encoding='utf-8'))
        with patch.object(plugin, 'monotonic', side_effect=lambda: clock[0]):
            app = started()
            # The first command lifts what may be left from before.
            for battery in (2000, 0):
                app.config.battery.apply(HOLD, {})
                assert server.battery == battery
            app.config.battery.close()
            app = started()
            key = app.config.battery.device_key
            # Kept with the mark: what the limits are lifted with, whatever the FEMS tells by then.
            kept = {'devices': [key], 'settings': {key: {'rated_power': 10000}}}
            assert app.owned and held() == kept
            server.reported[618] = -4000.
            server.errors[UPPER] = 4
            app.retry_release({}, NOW)
            assert app.owned and 'release' in app.errors and server.battery == 0
            del server.errors[UPPER]
            app.retry_release({}, NOW)
            assert not app.owned and 'release' not in app.errors and server.battery == 2000
            for gone in (False, True):
                app.config.battery.read({}, NOW)
                assert held() == ({'devices': []} if gone else kept)
                clock[0] += plugin.OVER_S
            app.config.battery.close()


# Groups of storages, a vehicle, parts that fail for a while, and limits without a mark

class Shown:
    """A FEMS as a group of storages expects it: battery power with charging positive."""

    def __init__(self, server):
        object.__setattr__(self, 'server', server)

    def __getattr__(self, name):
        return getattr(self.server, name)

    def __setattr__(self, name, value):
        setattr(self.server, name, value)

    @property
    def battery(self):
        return -self.server.battery


@contextmanager
def group(directory, count=2, **options):
    """Storages in the real controller."""
    @contextmanager
    def emulator(**state):
        with fenecon(state) as (driver, server):
            yield driver, Shown(server)
    with storage_group(directory, emulator, plugin, count, **{**POWERS, **options}) as site:
        yield site


@pytest.mark.parametrize('load', [
    lambda cycle: (250, 0), lambda cycle: (1100, 0), lambda cycle: (250 + 20 * cycle, 0),
    lambda cycle: (300, 1100), lambda cycle: (300, 500), lambda cycle: (500, 6000),
    lambda cycle: (500, 500 + 20 * cycle)])
def test_two_equal_storages_leave_no_more_to_the_grid_than_without_control(tmp_path, load):
    with group(tmp_path) as site:
        site.app.set_armed(True)
        grid = [site.step(*load(cycle)) for cycle in range(240)]
        assert site.app.armed and max(map(abs, grid[4:])) <= 1
        assert not any(server.withheld for server in site.servers)


def test_a_change_of_direction_costs_a_group_at_most_one_cycle(tmp_path):
    with group(tmp_path) as site:
        site.app.set_armed(True)
        grid = [site.step((300, 2500)[cycle // 5 % 2], 1500) for cycle in range(100)]
        assert site.app.armed
        assert not any(abs(power) > 1 for cycle, power in enumerate(grid) if cycle > 4 and cycle % 5)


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


@pytest.mark.parametrize('failing', [
    {'app': False}, {'storage': ''}, {'state': UNSET}, {'errors': {500: 2}}, {'errors': {500: 4}},
    {'errors': {302: 4}}, {'errors': {604: 4}},
    *({'reported': {register: NAN}} for register in (303, 339, 415, 604, 618, 704)),
    # The battery is not connected for the moment: its power is told wrong.
    {'reported': {415: 2000.}}])
def test_a_part_that_fails_for_a_while_pauses_the_control(failing):
    with controlled(NIGHT) as site:
        site.run(HOLD, 60)
        former = {key: getattr(site.server, key) for key in failing}
        site.set(**failing)
        failure = None
        for _ in range(0, 60, 5):
            try:
                site.driver.apply(HOLD, {})
            except OSError as error:
                assert brief_device_failure(error) or pauses_control(error)
                failure = error
            site.advance(5)
        # The rated power is known from before.
        assert pauses_control(failure) if 618 not in failing.get('reported', ()) else failure is None
        site.set(**former)
        site.run(HOLD, 30)
        assert site.server.battery == 0


def test_a_fems_that_is_only_read_and_refuses_that_for_a_while_pauses_the_control_of_others():
    with fenecon() as (driver, server):
        driver.read({}, NOW)
        server.errors[302] = 4
        with pytest.raises(DeviceReadError) as failure:
            driver.read({}, NOW)
        assert pauses_control(failure.value)
        server.errors[302] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'connection_closed'


@pytest.mark.parametrize('former,command,battery,timeout', [
    # A charge from the grid, a stop while PV produced, and a limited discharge; also if the FEMS never ends them.
    ({UPPER: -3000}, BatteryCommand('limits', 1000, 5000), 2000, 60),
    ({UPPER: -3000}, BatteryCommand('limits', 1000, 5000), 2000, 0),
    ({LOWER: 4000}, HOLD, 0, 60), ({LOWER: 4000}, HOLD, 0, 0),
    ({UPPER: 500, LOWER: 500}, BatteryCommand('limits', 5000, 1000), 1000, 60)])
def test_limits_of_unknown_origin_are_lifted_and_not_renewed(former, command, battery, timeout):
    # E.g. after a new address, or without the file of the marks.
    with controlled({**NIGHT, 'timeout': timeout}, settled=False) as site:
        site.server.limits.update(former)
        site.server.balance()
        site.run(command, 300)
        assert site.server.battery == battery


def test_only_the_first_limit_after_a_start_waits_for_those_from_before():
    with controlled(NIGHT, settled=False) as site:
        assert site.sent(HOLD) == NEUTRAL
        site.run(HOLD, 30)
        site.run(FREE, 100)
        site.look()
        assert site.driver.limits_held is False and site.sent(HOLD) == [(UPPER, 0)]


def test_a_charge_without_any_effect_is_tried_again_every_six_hours():
    with controlled({**NIGHT, 'takes': 0, 'lowest': -5000}) as site:
        began = []
        for _ in range(0, 15 * 3600, 30):
            asked = site.driver.asked
            site.run(CHARGE, 30, 30)
            if site.driver.asked and not asked:
                began.append(site.now)
        pauses = [later - at for at, later in zip(began, began[1:])]
        assert all(pause < 1200 for pause in pauses[:2]) and all(6 * 3600 <= pause < 22500 for pause in pauses[2:])
        site.set(takes=5000)
        site.run(CHARGE, 7 * 3600, 30)
        assert site.server.battery == -3000 and not site.driver.failures


def test_a_battery_that_takes_nothing_at_present_is_not_charged_and_that_is_no_failed_attempt():
    with controlled({**NIGHT, 'takes': 0, 'lowest': 0}) as site:
        assert site.run(CHARGE, 600) == 120 and not site.driver.failures
        assert site.server.battery == 0
        site.set(takes=5000, lowest=None)
        assert site.run(CHARGE, 60) == 0 and site.server.battery == -3000
        # A charge that runs is judged by its effect.
        site.set(lowest=0)
        assert site.run(CHARGE, 60) == 0 and site.server.battery == -3000


@pytest.mark.parametrize('state,reported', [
    (NIGHT, {702: NAN}),
    # The AC power contains PV: the battery may take 3000 W of it.
    ({'solar': 4000, 'house': 2000, 'lowest': 1000}, {})])
def test_a_charge_begins_unless_the_fems_tells_that_the_battery_takes_nothing(state, reported):
    with controlled(state) as site:
        site.server.reported.update(reported)
        assert site.run(CHARGE, 60) == 0 and site.server.battery == -3000
