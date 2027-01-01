"""FoxESS inverters: register map of each series, current limits and grid charging over a local emulator."""
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from unittest.mock import ANY, Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import foxess_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.diagnostics import checked_plugin_read
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DEVICE_STATE_REASONS, DeviceReadError, GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.foxess_modbus import H1, H1_G2, H1_LAN, H3, SMART, driver_for, foxess, model_words
from helpers.storage_pair import storage_pair

SERIES = [('H1-5.0-E', H1), ('H1-5.0-E', H1_LAN), ('H1-5.0-E-G2', H1_G2), ('H3-10.0-E', H3), ('H3-10.0-Smart', SMART)]
READ_ONLY, CONTROLLED = SERIES[:3], SERIES[3:]
IDS = ['H1', 'H1 at the LAN socket', 'H1 G2', 'H3', 'H3 Smart']
CHARGE, DISCHARGE, REMOTE, TIMEOUT, POWER, REMAINING = 46607, 46608, 46001, 46002, 46003, 46007
# 200 V and 50 A at a 10 kW inverter.
FREE, HOLD = ('limits', 10000, 10000), ('block_discharge', 10000)


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def power(value):
    """The AC power of the remote control as one write (export positive)."""
    return POWER, [value >> 16 & 0xFFFF, value & 0xFFFF]


def started(value):
    return [power(value), (REMOTE, [1]), power(value)]


class Plant:
    """A driver that may control, its device, and a clock that only moves on demand."""

    def __init__(self, driver, server, now):
        self.driver, self.server, self.now = driver, server, now
        self.value = driver.read({}, NOW)

    def advance(self, seconds):
        self.now[0] += seconds
        self.server.tick(seconds)
        self.value = self.driver.read({}, NOW)

    def send(self, mode, charge=0, discharge=0):
        self.server.writes.clear()
        self.driver.apply(BatteryCommand(mode, charge, discharge), {})
        return list(self.server.writes)

    def run(self, seconds, *command, step=5):
        """The same command in every cycle; returns all writes with their time."""
        written = []
        for second in range(0, seconds, step):
            written += [(second, item) for item in self.send(*command)]
            self.advance(step)
        return written

    def follow(self, seconds, *command, step=5):
        """Like ``run``, but holds the battery while it cannot be charged from the grid, as the control does."""
        written = []
        for second in range(0, seconds, step):
            try:
                sent = self.send(*command)
            except GridChargeUnavailable:
                sent = [*self.server.writes, *self.send(*HOLD)]
            written += [(second, item) for item in sent]
            self.advance(step)
        return written

    def refused(self, *command):
        with pytest.raises(ModbusError) as failure:
            self.send(*command)
        return failure.value.reason

    def foreign(self, *command):
        """The command is refused at once, and for good once the power of something else lasts."""
        for _ in range(plugin.DOUBT_S // 5):
            assert self.refused(*command) == 'readback_mismatch' and not self.server.writes
            self.advance(5)
        return self.refused(*command) == 'forcible_foreign' and not self.server.writes

    def refused_for_good(self, *command):
        """Like ``refused``, for an answer of 0 that has to last."""
        with pytest.raises(DeviceReadError):
            self.send(*command)
        self.advance(plugin.ZERO_S)
        return self.refused(*command)

    def notices(self, seconds=5):
        """The reasons of the notices about this device after another reading."""
        self.now[0] += seconds
        self.server.tick(seconds)
        checked_plugin_read(self.driver, NOW, lambda: (self.driver.read({}, NOW),) * 2)
        return [issue['details']['reason'] for issue in self.driver.telemetry_status]

    def release(self):
        self.server.writes.clear()
        self.driver.release({})
        return list(self.server.writes)

    def release_until_confirmed(self):
        """The release in every cycle until it is confirmed, as control sends it; returns how long it took."""
        for seconds in range(0, 2 * plugin.LEASE_S, 5):
            try:
                self.release()
                return seconds
            except ModbusError as error:
                assert error.reason == 'readback_mismatch' and brief_device_failure(error)
            self.advance(5)

    def restart(self, seconds=0, **options):
        """Home Assistant starts anew; control hands over what it stored for this device."""
        held = self.driver.limits_held, self.driver.held_settings
        self.driver.close()
        self.now[0] += seconds
        self.server.tick(seconds)
        self.driver = driver_for(self.server, **{'remote_control': True, 'grid_charge_supported': True, **options})
        self.driver.limits_held, self.driver.held_settings = held
        self.value = self.driver.read({}, NOW)


@contextmanager
def controlled(*args, **options):
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            foxess(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        plant = Plant(driver, server, now)
        try:
            yield plant
        finally:
            plant.driver.close()


# Reading

@pytest.mark.parametrize('name,layout', SERIES, ids=IDS)
@pytest.mark.parametrize('solar,house,charge,discharge,grid', [
    (3000, 500, 2500, 0, 0), (0, 700, 0, 700, 0), (3000, 500, 1000, 0, -1500), (0, 7000, 0, 5000, 2000)])
def test_every_series_reports_the_same_values_with_canonical_signs(name, layout, solar, house, charge, discharge, grid):
    with foxess(name, layout, solar=solar, house=house) as (driver, server):
        server.forced = charge - discharge
        server.balance()
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, charge, discharge)
        assert watts(value) == {'solar': solar, 'inverter_ac': solar - charge + discharge, 'grid': grid,
                                'house_total': house}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes and driver.read_diagnostics['failure'] is None


@pytest.mark.parametrize('name,rated', [
    ('H3-8.0-E', 8000), ('H3-8.0', 8000), (' H3-12.0-E', 12000), ('AC3-10.0-E', 10000), ('H3-Pro-20.0', 20000),
    ('P3-Pro-15.0', 15000), ('H3-12.0-SMART', 12000), ('H3-10.0-M', 10000), ('P3-9.9-SH', 9900),
    ('VSN THREE 12KW', 12000)])
def test_the_model_name_decides_about_the_register_map(name, rated):
    layout = H3 if rated == 8000 or name.endswith('-E') else SMART
    with foxess(name, layout) as (driver, _):
        assert driver.read({}, NOW).charge == 2500 and driver.connection.rated_w == rated


def test_a_name_with_one_character_per_register_is_understood():
    with foxess('H3-10.0-E', registers=dict(enumerate(model_words('H3-10.0-E', single=True), 30000))) as (driver, _):
        assert driver.read({}, NOW).charge == 2500


@pytest.mark.parametrize('name', ['KH10.5', 'H1-7.6-US', 'P1-5.0-E', 'AIO-H3-10.0', 'EVO 10-5.0-H', 'S3000-G2',
                                  'Kuara 10.0-3-H', 'H3-10.0-X', 'VSN ONE 5KW', 'VSN MAX 15KW'])
def test_an_unknown_series_is_refused_before_anything_else_is_read(name):
    with foxess(name, H3) as (driver, server):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and len(server.requests) == 1


def test_a_device_of_another_maker_without_the_model_register_is_refused():
    with foxess() as (driver, server):
        server.errors[30000] = 2
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


@pytest.mark.parametrize('name,layout', SERIES, ids=IDS)
@pytest.mark.parametrize('state', [0, 2])
def test_without_a_battery_only_its_values_are_unknown_and_named(name, layout, state):
    with foxess(name, layout, {layout['state']: state}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge, value.soc_sample) == (None,) * 4
        assert watts(value)['solar'] == 3000
        assert set(driver._source_problems) == {'battery_soc', 'battery_charge', 'battery_discharge'}


def test_an_h3_that_reports_another_battery_state_still_has_its_battery():
    with foxess('H3-10.0-E', registers={H3['state']: 247}) as (driver, _):
        assert driver.read({}, NOW).soc == 50


def test_small_negative_pv_values_at_night_are_no_power():
    with foxess('H1-5.0-E-G2', H1_G2, solar=0) as (driver, server):
        server.registers[39280] = 0xFFFE
        assert watts(driver.read({}, NOW))['solar'] == 0


def test_impossible_values_are_unknown_and_named():
    with foxess(registers={SMART['soc']: 101}) as (driver, server):
        for register in (39279, 38814, 39134):
            server.registers[register] = 0x7FFF
        value = driver.read({}, NOW)
        assert value.soc is None and set(watts(value).values()) == {None}
        assert {key: item['reason'] for key, item in driver._source_problems.items()} == {
            'battery_soc': 'not_reported', 'solar': 'out_of_range', 'inverter_ac': 'out_of_range',
            'grid': 'out_of_range', 'house_total': 'not_reported'}


def test_the_grid_meter_can_be_left_to_another_device():
    with foxess(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


# Setup

@pytest.mark.parametrize('name,layout,registers,expected', [
    ('H3-10.0-Smart', SMART, {CHARGE: 250}, BatteryNameplate(10360, 5000, 10000, hybrid=True, grid_meter=True)),
    ('H3-5.0-Smart', SMART, {37635: 0}, BatteryNameplate(None, 5000, 5000, hybrid=True, grid_meter=True)),
    ('VSN THREE 10KW', SMART, {}, BatteryNameplate(None, 10000, 10000, hybrid=True, grid_meter=True)),
    # Far below the inverter: a limit left behind.
    ('H3-10.0-Smart', SMART, {CHARGE: 200}, BatteryNameplate(10360, None, 10000, hybrid=True, grid_meter=True)),
    ('H3-10.0-Smart', SMART, {37002: 0}, BatteryNameplate(10360, None, None, hybrid=True, grid_meter=True)),
    ('H3-10.0-Smart', SMART, {DISCHARGE: 0}, BatteryNameplate(10360, 10000, None, hybrid=True, grid_meter=True)),
    ('H3-10.0-E', H3, {41007: 260, 41008: 260}, BatteryNameplate(None, 5200, 5200, hybrid=True, grid_meter=True)),
    ('AC3-10.0-E', H3, {}, BatteryNameplate(None, 10000, 10000, hybrid=False, grid_meter=True)),
    ('H1-5.0-E', H1, {}, BatteryNameplate(None, None, None, hybrid=True, grid_meter=True))])
def test_the_setup_takes_what_the_device_says_about_itself(name, layout, registers, expected):
    with foxess(name, layout, registers) as (driver, server):
        server.forced = 0
        server.balance()
        assert driver.nameplate() == expected
        assert not server.writes and not driver.client.connected


def test_the_setup_offers_no_meter_that_the_user_has_switched_off():
    with foxess(solar=0, house=14000, grid_meter_enabled=False) as (driver, _):
        assert driver.nameplate().grid_meter is None


def test_the_setup_does_without_a_capacity_and_claims_no_meter_at_exactly_zero():
    with foxess('H3-Pro-20.0') as (driver, server):
        server.errors[37635] = 2
        assert driver.nameplate() == BatteryNameplate(None, 10000, 10000, hybrid=True, grid_meter=None)


# Control

def test_without_consent_the_device_is_not_even_asked():
    with foxess() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(BatteryCommand(*HOLD), {})
        driver.release({})
        assert not server.requests


@pytest.mark.parametrize('name,layout', READ_ONLY, ids=IDS[:3])
@pytest.mark.parametrize('command', [HOLD, FREE, ('grid_charge', 3000)])
def test_a_series_whose_limits_nobody_has_measured_is_only_read(name, layout, command):
    with controlled(name, layout) as plant:
        assert plant.refused(*command) == 'control_unsupported' and 'control_unsupported' in DEVICE_STATE_REASONS
        assert plant.release() == [] and plant.driver.power_limits({}) is None


@pytest.mark.parametrize('name,layout', CONTROLLED, ids=IDS[3:])
@pytest.mark.parametrize('command,charge,discharge', [
    (HOLD, None, 0), (('limits', 0, 10000), 0, None), (('limits', 0, 0), 0, 0), (('limits', 3000, 10000), 150, None),
    (('limits', 10000, 1234), None, 61), (('block_discharge', 3000, 3000), 150, 0),
    # Nearly the largest power: the current of the device stays.
    (('limits', 9000, 9000), None, None), (('limits', 8900, 9000), 445, None)])
def test_a_command_lowers_only_the_currents_it_limits_and_the_release_restores_them(
        name, layout, command, charge, discharge):
    with controlled(name, layout, solar=0, house=0) as plant:
        first, second = layout['limits']
        written = [(second, [discharge])] * (discharge is not None) + [(first, [charge])] * (charge is not None)
        assert plant.send(*command) == written
        assert plant.driver.limits_held == bool(written) and plant.send(*command) == []
        assert plant.release() == [(register, [500]) for register, _ in reversed(written)]
        assert plant.release() == []
        plant.advance(plugin.SETTLE_S)
        assert not plant.driver.limits_held


def test_the_battery_keeps_to_its_limits_and_the_inverter_regulates_within_them():
    with controlled(solar=0, house=1700) as plant:
        for solar, house, battery in ((0, 1700, -1000), (4000, 500, 2000), (0, 300, -300)):
            plant.server.solar, plant.server.house = solar, house
            plant.advance(60)
            plant.send('limits', 2000, 1000)
            assert plant.server.battery == battery


def test_the_limit_never_exceeds_the_current_of_the_device():
    with controlled(registers={CHARGE: 200, SMART['volts']: 1000}) as plant:
        assert plant.driver.power_limits({}) == (2000, 5000)
        plant.send('limits', 10000, 0)
        assert plant.server.registers[CHARGE] == 200


def test_small_changes_are_not_written_and_others_at_most_once_a_minute():
    with controlled(solar=0, house=0) as plant:
        assert plant.send('limits', 10000, 4000) == [(DISCHARGE, [200])]
        plant.advance(plugin.CURRENT_PAUSE_S)
        assert plant.send('limits', 10000, 4190) == [] and plant.send('limits', 10000, 4200) == [(DISCHARGE, [210])]
        plant.advance(plugin.CURRENT_PAUSE_S - 1)
        assert plant.send('limits', 10000, 6000) == []
        # A block does not wait.
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]
        assert plant.send('limits', 10000, 100) == []
        plant.advance(plugin.CURRENT_PAUSE_S)
        assert plant.send('limits', 10000, 100) == [(DISCHARGE, [5])]


def test_the_way_back_to_the_own_current_is_never_too_small_a_change():
    with controlled(registers={DISCHARGE: 80}, solar=0, house=0) as plant:
        plant.send('limits', 0, 0)
        plant.advance(plugin.CURRENT_PAUSE_S)
        assert plant.send('limits', 0, 1430) == [(DISCHARGE, [71])]
        plant.advance(plugin.CURRENT_PAUSE_S)
        assert plant.send('limits', 0, 1600) == [(DISCHARGE, [80])]


def test_a_wish_that_swings_around_the_largest_power_does_not_write_in_every_cycle():
    with controlled(solar=0, house=0) as plant:
        assert plant.run(120, 'limits', 10000, 8000, step=60) == [(0, (DISCHARGE, [400]))]
        assert plant.send(*FREE) == [(DISCHARGE, [500])]
        for _ in range(11):
            plant.advance(5)
            assert plant.send('limits', 10000, 8000) == [] and plant.send(*FREE) == []
        plant.advance(5)
        assert plant.send('limits', 10000, 8000) == [(DISCHARGE, [400])]


def test_the_limits_are_marked_before_the_first_write_and_given_back_after_a_restart():
    with controlled(registers={CHARGE: 260, DISCHARGE: 320}) as plant:
        marks = []
        plant.driver.held_listener = lambda held, settings: marks.append(
            (held, dict(settings), list(plant.server.writes)))
        plant.send(*HOLD)
        assert marks == [(True, {'max_charge_current': 260, 'max_discharge_current': 320, 'model': ANY,
                                 'serial': ANY}, [])]
        plant.restart()
        assert plant.driver.power_limits({}) == (5200, 6400)
        # What is in effect is not known any more: sent once, then compared again.
        assert plant.send(*HOLD) == [(DISCHARGE, [0]), (CHARGE, [260])] and plant.send(*HOLD) == []
        assert plant.release() == [(DISCHARGE, [320])]


@pytest.mark.parametrize('fault', ['refused', 'not read'])
def test_settings_from_before_a_restart_are_given_back_however_long_the_device_does_not_let_them(fault):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.run(2 * plugin.CURRENT_PAUSE_S, 'limits', 2000, 2000)
        plant.restart()
        assert plant.server.registers[TIMEOUT] == 60 and plant.server.registers[DISCHARGE] == 100
        if fault == 'refused':
            plant.server.refuses = lambda register, words: 3 if register in (CHARGE, DISCHARGE) else None
        else:
            assert plant.driver.power_limits({})
            plant.server.errors.update({CHARGE: 6, DISCHARGE: 6})
        for _ in range(20):
            with pytest.raises(ModbusError):
                plant.driver.release({})
            plant.advance(plugin.SETTLE_S // 10)
        plant.server.errors.clear()
        plant.server.refuses = lambda register, words: None
        plant.driver.release({})
        plant.advance(5)
        assert [plant.server.registers[register] for register in (CHARGE, DISCHARGE, TIMEOUT)] == [500, 500, 3660]


@pytest.mark.parametrize('late', [180, 10**6])
def test_how_long_a_charge_lasts_is_given_back_after_a_restart_however_late_the_device_shows_it(late):
    with controlled(solar=0) as plant:
        plant.server.late = late
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 4000)
        plant.restart(30)
        plant.server.refuses = lambda register, words: 3 if register in (CHARGE, DISCHARGE) else None
        for _ in range(20):
            with pytest.raises(ModbusError):
                plant.driver.release({})
            plant.advance(plugin.SETTLE_S // 10)
        plant.server.refuses = lambda register, words: None
        plant.driver.release({})
        plant.advance(5)
        assert plant.server.registers[TIMEOUT] == 3660


def test_a_limit_shown_again_after_a_return_without_an_answer_is_an_own_one():
    with controlled(solar=0) as plant:
        plant.server.late = 10**6
        plant.run(2 * plugin.CURRENT_PAUSE_S, 'limits', 10000, 2000)
        plant.advance(2 * plugin.SETTLE_S)
        plant.server.errors[DISCHARGE] = 'dropped'
        for _ in range(3):
            with pytest.raises(ModbusError):
                plant.driver.release({})
            plant.advance(plugin.SETTLE_S)
        plant.server.errors.clear()
        plant.server.late = 0
        assert plant.server.shown(DISCHARGE) == 100
        plant.driver.release({})
        assert plant.server.registers[DISCHARGE] == 500


def test_a_current_may_be_shown_late_after_the_next_write_although_one_between_got_no_answer():
    with controlled(solar=0) as plant:
        plant.server.late = 120
        plant.server.errors[DISCHARGE] = 'dropped'
        with pytest.raises(ModbusError):
            plant.send('limits', 2000, 2000)
        plant.server.errors.clear()
        plant.advance(plugin.SETTLE_S - 30)
        plant.send(*HOLD)
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.run(2 * plugin.SETTLE_S, 'limits', 2000, 10000)
        assert (plant.server.registers[CHARGE], plant.server.registers[DISCHARGE]) == (100, 500)


def test_a_return_without_an_answer_is_sent_again_although_the_device_shows_the_own_current():
    with controlled(solar=0) as plant:
        # It never shows a change.
        plant.server.late = 10**6
        plant.send(*HOLD)
        plant.advance(2 * plugin.SETTLE_S)
        plant.server.errors[DISCHARGE] = 'dropped'
        with pytest.raises(ModbusError):
            plant.driver.release({})
        plant.advance(2 * plugin.SETTLE_S)
        plant.server.errors.clear()
        plant.driver.release({})
        assert plant.server.registers[DISCHARGE] == 500


def test_limits_from_before_a_restart_are_given_back_even_if_control_is_off_now():
    with controlled() as plant:
        plant.send(*HOLD)
        plant.restart(remote_control=False)
        assert plant.release() == [(CHARGE, [500]), (DISCHARGE, [500])]
        # The charging current looks as before all the time, so the mark stays a while.
        assert plant.driver.limits_held
        plant.advance(plugin.SETTLE_S)
        assert plant.release() == []
        plant.advance(plugin.SETTLE_S)
        assert not plant.driver.limits_held


@pytest.mark.parametrize('name,layout,change', [
    ('H3-10.0-Smart', SMART, {30016: 0x4132}), ('H3-10.0-E', H3, {30002: 0x322E}), ('H3-10.0-E', H3, None)],
    ids=['serial number', 'model', 'a series that is only read'])
@pytest.mark.parametrize('restarted', [True, False])
def test_limits_are_not_given_back_to_another_inverter_at_the_same_address(name, layout, change, restarted):
    with controlled(name, layout, solar=0) as plant:
        plant.send(*HOLD)
        mark = plant.driver.held_settings
        if change is None:
            layout, change = H1_G2, dict(enumerate(model_words('H1-5.0-E-G2'), 30000))
            plant.server.layout, plant.server.wide = layout, False
            plant.server.registers.update({layout['soc']: 50, layout['volts']: 2000, layout['state']: 1})
        plant.server.registers.update(change)
        plant.driver.client.close()
        plant.now[0] += modbus_device.IDENTITY_RECHECK_S
        if restarted:
            plant.restart()
        for _ in range(2):
            plant.server.writes.clear()
            with pytest.raises(ModbusError) as failure:
                plant.driver.release({})
            assert failure.value.reason == 'device_identity' and not plant.server.writes
            assert plant.driver.limits_held and plant.driver.held_settings == mark


@pytest.mark.parametrize('restarted', [True, False])
def test_control_of_a_new_inverter_at_the_address_starts_with_its_own_currents(restarted):
    with controlled(solar=0) as plant:
        plant.send(*HOLD)
        plant.server.registers.update({30016: 0x4132, CHARGE: 260, DISCHARGE: 320})
        plant.driver.client.close()
        plant.now[0] += modbus_device.IDENTITY_RECHECK_S
        if restarted:
            plant.restart()
        assert plant.refused(*HOLD) == 'device_identity' and not plant.server.writes
        with pytest.raises(ModbusError):
            plant.release()
        # Taken over again by the user.
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]
        assert plant.driver.held_settings['max_discharge_current'] == 320
        assert 'settings_unconfirmed' not in plant.notices()
        plant.restart()
        assert (DISCHARGE, [320]) in plant.release()


def test_nothing_is_given_back_to_an_inverter_that_has_just_taken_the_address():
    with controlled() as plant:
        plant.send('limits', 5000, 5000)
        plant.server.registers[30016] = 0x4132
        plant.driver.client.close()
        with pytest.raises(ModbusError) as failure:
            plant.release()
        assert failure.value.reason == 'device_identity' and not plant.server.writes


def test_nothing_is_repeated_after_the_release_at_an_inverter_that_has_just_taken_the_address():
    with controlled() as plant:
        plant.send('limits', 10000, 5000)
        plant.server.errors[DISCHARGE] = 'ignored'
        plant.release()
        plant.server.errors.clear()
        plant.server.registers[30016] = 0x4132
        for _ in range(3):
            plant.driver.client.close()
            plant.advance(plugin.SETTLE_S)
        assert not plant.server.writes


def test_the_mark_belongs_to_the_inverter_that_gets_the_first_limit():
    with controlled() as plant:
        plant.server.registers[30016] = 0x4132
        plant.driver.client.close()
        plant.send(*HOLD)
        plant.restart()
        assert (DISCHARGE, [500]) in plant.release()


@pytest.mark.parametrize('restarted', [False, True])
def test_without_the_serial_number_it_had_the_release_stays_open(restarted):
    with controlled() as plant:
        plant.send(*HOLD)
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if 30016 <= register < 30032 else shown(register)
        if restarted:
            plant.restart()
        with pytest.raises(DeviceReadError):
            plant.release()
        assert not plant.server.writes and plant.driver.limits_held
        plant.server.shown = shown
        assert (DISCHARGE, [500]) in plant.release()


def test_an_inverter_that_never_told_its_serial_number_is_known_by_its_model():
    with controlled(registers=dict.fromkeys(range(30016, 30032), 0)) as plant:
        plant.send(*HOLD)
        plant.restart()
        assert (DISCHARGE, [500]) in plant.release()


def test_an_inverter_that_does_not_tell_its_serial_number_for_a_moment_is_still_the_same():
    with controlled(registers={37700: 1}) as plant:
        plant.server.registers.update({**dict.fromkeys(range(30016, 30032), 0), 37700: 0})
        plant.driver.client.close()
        plant.advance(modbus_device.IDENTITY_RECHECK_S)
        assert plant.refused(*HOLD) == 'control_unsupported'


def test_what_an_inverter_has_reported_does_not_count_for_the_next_one_at_its_address():
    with controlled(registers={37700: 1}) as plant:
        assert plant.refused(*HOLD) == 'control_unsupported'
        plant.server.registers.update({30016: 0x4132, 37700: 0})
        show(plant, EMPTY)
        plant.driver.client.close()
        plant.advance(modbus_device.IDENTITY_RECHECK_S)
        assert plant.value.power_supply is None and plant.send(*HOLD)


@pytest.mark.parametrize('settings,ended', [({}, []), ({'remote_mode': 1}, [(REMOTE, [0])])])
def test_a_mark_without_its_currents_is_no_reason_to_do_nothing(settings, ended):
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        if not settings:
            plant.server.registers[REMOTE] = 0
        plant.restart()
        plant.driver.held_settings = settings
        plant.server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            plant.driver.release({})
        assert failure.value.reason == 'power_limits_invalid' and plant.server.writes == ended
        assert plant.driver.limits_held


def test_a_mark_without_its_currents_does_not_fit_a_series_that_is_only_read():
    with controlled(*SERIES[2]) as plant:
        assert plant.release() == []
        plant.driver.limits_held = True
        with pytest.raises(ModbusError) as failure:
            plant.release()
        assert failure.value.reason == 'device_identity' and plant.driver.limits_held


def test_currents_found_under_a_mark_without_them_are_reported_as_uncertain():
    with controlled(registers={CHARGE: 100}) as plant:
        plant.driver.limits_held = True
        assert plant.notices() == [] and plant.send(*HOLD) == [(DISCHARGE, [0])]
        assert plant.notices() == ['settings_unconfirmed']
        assert plant.release() == [(DISCHARGE, [500])]
        assert plant.notices(plugin.SETTLE_S) == ['settings_unconfirmed']


@pytest.mark.parametrize('commanded', [True, False])
def test_after_a_restart_several_older_limits_shown_one_after_the_other_are_the_own_ones(commanded):
    with controlled(registers={CHARGE: 260}) as plant:
        plant.server.late = 100
        plant.run(70, 'limits', 4000, 5000)
        plant.run(70, 'limits', 1000, 2000)
        plant.restart()
        if commanded:
            plant.run(plugin.SETTLE_S, *HOLD)
        else:
            plant.server.refuses = lambda register, words: 4
            with pytest.raises(ModbusError):
                plant.release()
            plant.server.refuses = lambda register, words: None
            plant.advance(40)
        for _ in range(3):
            plant.release()
            plant.advance(plugin.SETTLE_S)
        assert [plant.server.registers[register] for register in (CHARGE, DISCHARGE)] == [260, 500]
        assert not plant.driver.limits_held


@pytest.mark.parametrize('held', [False, True])
def test_a_current_of_zero_left_by_another_control_is_not_taken_for_the_own_one(held):
    with controlled(registers={DISCHARGE: 0}) as plant:
        plant.driver.limits_held = held
        assert plant.refused_for_good(*HOLD) == 'limit_zero' and 'limit_zero' in DEVICE_STATE_REASONS
        for command in (FREE, ('grid_charge', 3000)):
            assert plant.refused(*command) == 'limit_zero'
        assert not plant.server.writes


@pytest.mark.parametrize('registers,reason', [
    ({49203: 3}, 'storage_mode'), ({CHARGE: 501}, 'power_limits_invalid'),
    ({DISCHARGE: 0xFFFF}, 'power_limits_invalid'), ({REMOTE: 1, REMAINING: 30}, 'forcible_foreign')])
def test_a_device_in_another_state_is_not_commanded(registers, reason):
    with controlled(registers=registers) as plant:
        for command in (HOLD, ('grid_charge', 3000)):
            assert plant.refused(*command) == reason
        assert not plant.server.writes and plant.release() == []


def test_a_working_mode_of_zero_has_to_last():
    with controlled(registers={49203: 0}) as plant:
        assert plant.refused_for_good(*HOLD) == 'storage_mode'


def test_an_h3_in_another_working_mode_is_not_commanded():
    with controlled('H3-10.0-E', registers={41000: 1}) as plant:
        assert plant.refused(*HOLD) == 'storage_mode'


def test_a_remote_control_that_is_switched_on_but_has_ended_is_none():
    with controlled(registers={REMOTE: 1}) as plant:
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]
        plant.server.errors[REMAINING] = 2  # Without the time left the switch counts.
        assert plant.refused(*HOLD) == 'forcible_foreign'


@pytest.mark.parametrize('command', [HOLD, ('limits', 10000, 4000)])
def test_a_current_that_something_else_changes_ends_control_and_is_left_alone(command):
    with controlled() as plant:
        plant.run(60, *command)
        plant.server.registers[DISCHARGE] = 300
        assert plant.refused(*command) == 'forcible_foreign'
        assert plant.release() == [] and plant.server.registers[DISCHARGE] == 300 and not plant.driver.limits_held


def test_the_first_limit_relies_on_nothing_read_a_moment_ago():
    with controlled() as plant:
        assert plant.driver.power_limits({}) == (10000, 10000) and not plant.send(*FREE)
        plant.server.registers.update({CHARGE: 260, DISCHARGE: 320})
        plant.send(*HOLD)
        assert plant.release() == [(DISCHARGE, [320])]
        plant.server.registers[SMART['mode'][0]] = 2
        assert plant.refused(*HOLD) == 'storage_mode' and not plant.server.writes


@pytest.mark.parametrize('limit,current', [(('limits', 10000, 8000), 250), (HOLD, 250), (HOLD, 500)])
def test_an_earlier_current_set_by_the_user_is_kept_once_the_device_has_shown_the_new_one(limit, current):
    with controlled() as plant:
        plant.send('limits', 10000, 5000)
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.run(30, *limit)
        plant.server.registers[DISCHARGE] = current
        assert plant.refused(*limit) == 'forcible_foreign'
        assert plant.release() == [] and not plant.driver.limits_held


def test_only_a_command_repeats_a_limit_that_was_not_carried_out():
    with controlled(solar=0, house=0) as plant:
        plant.server.errors[DISCHARGE] = 'ignored'
        plant.send(*HOLD)
        plant.server.errors.clear()
        for _ in range(3):
            plant.advance(plugin.SETTLE_S)
        assert not plant.server.writes and plant.send(*HOLD) == [(DISCHARGE, [0])]


def test_a_write_without_an_answer_is_not_repeated_once_the_device_shows_it():
    with controlled(solar=0, house=0) as plant:
        plant.server.errors[DISCHARGE] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('limits', 10000, 4000)
        assert plant.send('limits', 10000, 4000) == []
        plant.advance(5)
        assert plant.send('limits', 10000, 6000) == []  # Changes keep their distance from it as well.
        with pytest.raises(ModbusError):
            plant.release()
        assert plant.release() == [] and not plant.driver.limits_held


def test_a_current_shown_from_before_does_not_acknowledge_a_write_without_an_answer():
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 10000, 4000)
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.send('limits', 10000, 6000)
        plant.server.late = plugin.CURRENT_PAUSE_S + 20
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.server.errors[DISCHARGE] = 'dropped'
        with pytest.raises(ModbusError):
            plant.send('limits', 10000, 4000)
        plant.server.errors.clear()
        assert plant.send('limits', 10000, 4000) == [(DISCHARGE, [200])]


def test_an_empty_answer_does_not_prove_that_the_device_shows_a_block():
    with controlled(solar=0, house=0) as plant:
        plant.run(60, 'limits', 5000, 5000)
        plant.server.late = 60
        shown = plant.server.shown
        for second in range(0, 90, 5):
            plant.server.shown = (lambda register: 0 if register == DISCHARGE else shown(register)
                                  ) if second in (5, 30) else shown
            plant.send(*HOLD)
            plant.advance(5)


def test_a_write_the_transport_has_repeated_counts_twice():
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 10000, 4000)
        before = plant.driver._left((DISCHARGE, True))
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.server.errors[DISCHARGE] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('limits', 10000, 6000)
        assert len(plant.server.writes) == 2 and before - plant.driver._left((DISCHARGE, True)) > 1.9


def test_a_current_set_by_something_else_is_left_alone_even_if_an_empty_answer_follows():
    with controlled() as plant:
        plant.run(10, 'limits', 5000, 5000)
        plant.server.registers[DISCHARGE] = 123
        assert plant.refused('limits', 5000, 5000) == 'forcible_foreign'
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register == DISCHARGE else shown(register)
        assert plant.release() == [(CHARGE, [500])]


def test_a_current_set_back_by_the_user_is_given_back_again_after_the_next_command():
    with controlled() as plant:
        plant.send('limits', 5000, 5000)
        for current, reason in ((123, 'forcible_foreign'), (250, None)):
            plant.server.registers[DISCHARGE] = current
            assert plant.refused('limits', 5000, 5000) == reason if reason else plant.send('limits', 5000, 5000) == []
        assert (DISCHARGE, [500]) in plant.release()


@pytest.mark.parametrize('noticed', [True, False])
def test_a_current_of_something_else_is_not_overwritten_when_it_later_looks_like_an_earlier_limit(noticed):
    with controlled() as plant:
        plant.run(70, 'limits', 5000, 5000)
        plant.run(70, 'limits', 5000, 8000)
        plant.server.registers[DISCHARGE] = 123
        if noticed:
            assert plant.refused('limits', 5000, 8000) == 'forcible_foreign'
        assert plant.release() == [(CHARGE, [500])]
        plant.server.registers[DISCHARGE] = 250
        for _ in range(3):
            plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[DISCHARGE] == 250


def test_the_time_of_a_remote_control_that_something_else_uses_is_given_back_after_its_end():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({POWER: 0, POWER + 1: 1500, REMAINING: 60})
        assert plant.foreign('grid_charge', 3000)
        assert plant.release() == [(DISCHARGE, [500])]
        plant.advance(40)
        assert plant.server.registers[TIMEOUT] == 60 and plant.driver.limits_held
        plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[TIMEOUT] == 3660


def test_a_current_the_device_has_refused_is_not_an_own_one():
    with controlled(solar=0) as plant:
        plant.send('limits', 10000, 5000)
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.server.refuses = lambda register, words: 4
        assert plant.refused('limits', 10000, 2000) == 'rejected'
        plant.server.registers[DISCHARGE] = 100
        assert plant.refused('limits', 10000, 5000) == 'forcible_foreign'


def test_a_limit_that_is_not_carried_out_is_noticed_even_if_it_changes_all_the_time():
    with controlled(solar=0, house=0) as plant:
        plant.run(120, 'limits', 10000, 8000)
        plant.server.errors[DISCHARGE] = 'ignored'
        found = []
        for step in range(3 * plugin.REPEATS * plugin.SETTLE_S // 120):
            plant.send('limits', 10000, 6000 - step % 2 * 1000)
            found = plant.notices(120)
        assert found == ['settings_unconfirmed']


def test_a_current_from_before_is_a_foreign_one_once_the_device_shows_the_new_one():
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 10000, 4000)
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.run(plugin.SETTLE_S + 60, 'limits', 10000, 6000)
        plant.server.registers[DISCHARGE] = 200
        assert plant.refused('limits', 10000, 6000) == 'forcible_foreign'


def test_a_device_without_the_remote_control_is_limited_all_the_same():
    with controlled() as plant:
        plant.server.errors[REMOTE] = 2
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]


def test_a_current_the_user_sets_is_kept_during_and_after_control():
    with controlled() as plant:
        plant.send(*HOLD)
        plant.server.registers[DISCHARGE] = 300
        assert plant.release() == []
        plant.server.registers[DISCHARGE] = 200
        assert plant.send(*HOLD) == [(DISCHARGE, [0])] and plant.release() == [(DISCHARGE, [200])]


@pytest.mark.parametrize('register,command', [(DISCHARGE, HOLD), (REMOTE, ('grid_charge', 4000))])
def test_a_write_whose_answer_takes_too_long_may_be_in_effect(register, command):
    with controlled(solar=0) as plant:
        plant.driver.client.timeout = .1
        plant.server.errors[register] = 'silent'
        with pytest.raises(TimeoutError):
            plant.send(*command)
        plant.driver.client.timeout = 3
        plant.server.errors.clear()
        plant.run(60, *command)
        assert plant.release_until_confirmed() == 0 and plant.server.registers[REMOTE] == 0
        assert plant.server.registers[DISCHARGE] == 500


@pytest.mark.parametrize('fault', ['lost', 'dropped'])
def test_an_unanswered_command_is_repeated_and_never_taken_for_a_foreign_one(fault):
    with controlled() as plant:
        plant.send('limits', 10000, 4000)
        plant.server.errors[DISCHARGE] = fault
        with pytest.raises(ModbusError) as failure:
            plant.send(*HOLD)
        assert brief_device_failure(failure.value) and plant.driver.limits_held
        plant.server.errors.clear()
        # Nobody knows whether it has arrived: even the limit from before is sent again.
        assert plant.send('limits', 10000, 4000) == [(DISCHARGE, [200])]
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.server.errors[DISCHARGE] = fault
        with pytest.raises(ModbusError):
            plant.send('limits', 10000, 6000)
        with pytest.raises(ModbusError):
            plant.release()
        plant.server.errors.clear()
        plant.release()
        plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[DISCHARGE] == 500 and not plant.driver.limits_held


def test_a_command_before_the_first_reading_knows_the_battery_voltage():
    with foxess(remote_control=True) as (driver, server):
        assert driver.power_limits({}) == (10000, 10000)
    with foxess(remote_control=True) as (driver, server):
        driver.apply(BatteryCommand('limits', 3000, 0), {})
        assert (server.registers[CHARGE], server.registers[DISCHARGE]) == (150, 0)


def test_without_a_battery_voltage_a_power_is_not_turned_into_a_current():
    with controlled(registers={SMART['volts']: 0xFFF0}) as plant:
        for command in (('limits', 3000, 0), ('grid_charge', 3000)):
            assert plant.refused(*command) == 'invalid_response' and not plant.server.writes
            plant.advance(plugin.ZERO_S)
        assert plant.driver.power_limits({}) is None


@pytest.mark.parametrize('name,layout', CONTROLLED, ids=IDS[3:])
@pytest.mark.parametrize('command,forced,fails', [
    (HOLD, -400, True), (('limits', 2000, 10000), 2400, True), (HOLD, -250, False),
    (('limits', 2000, 10000), 2250, False), (FREE, -9000, False), (HOLD, 11000, False)])
def test_a_limit_without_effect_is_reported_after_a_while(name, layout, command, forced, fails):
    with controlled(name, layout) as plant:
        plant.send(*command)
        plant.server.forced = forced
        plant.advance(5)
        written = plant.run(2 * plugin.EFFECT_S, *command)
        # Sent once more in between.
        assert [second for second, _ in written] == [plugin.EFFECT_S] * 2 * fails
        if not fails:
            return
        assert plant.refused(*command) == 'readback_mismatch'
        # The limit works again: a new deviation is given its time anew.
        plant.server.forced = None
        plant.advance(5)
        plant.send(*command)
        plant.server.forced = forced
        plant.advance(5)
        assert len(plant.run(plugin.EFFECT_S + 5, *command)) == 2


@pytest.mark.parametrize('name,layout', CONTROLLED, ids=IDS[3:])
@pytest.mark.parametrize('solar,house,command,start,low', [
    (0, 6000, HOLD, -6000, 0), (0, 6000, ('limits', 10000, 1000), -6000, -1000),
    (6000, 500, ('limits', 0, 10000), 5500, 0), (6000, 500, ('limits', 2000, 10000), 5500, 2000)])
def test_a_battery_that_comes_down_slowly_follows_the_limits(name, layout, solar, house, command, start, low):
    with controlled(name, layout, solar=solar, house=house) as plant:
        plant.run(60, *FREE)
        assert plant.server.battery == start
        written = []
        for second in range(0, 900, 5):
            # As fast as a real hybrid inverter of another maker.
            change = min(abs(low - start), 8 * second)
            plant.server.forced = start + (change if low > start else -change)
            plant.advance(5)
            written += plant.send(*command)
        # Nor are the limits sent once more.
        assert plant.server.battery == low and len(written) == 1


@pytest.mark.parametrize('command,low', [
    (('grid_charge', 1000), 1000), (('limits', 1000, 0), 1000), (('limits', 0, 10000), -2000), (HOLD, 0),
    (FREE, -2000)])
def test_a_charge_that_comes_down_slowly_follows_the_next_command(command, low):
    with controlled(solar=0, house=2000) as plant:
        plant.run(60, 'grid_charge', 5000)
        assert plant.server.battery == 5000
        for second in range(0, 1000, 5):
            plant.server.forced = max(low, 5000 - 8 * second)
            plant.advance(5)
            plant.send(*command)
        assert plant.server.battery == low


@pytest.mark.parametrize('command', [('grid_charge', 1000), ('limits', 1000, 0)])
@pytest.mark.parametrize('fallen', [200, 1600])
def test_a_charge_that_no_longer_comes_down_does_not_follow(command, fallen):
    with controlled(solar=0) as plant:
        plant.run(60, 'grid_charge', 5000)
        for second in range(0, fallen // 8, 5):
            plant.server.forced = 5000 - 8 * second
            plant.advance(5)
            plant.send(*command)
        charging = command[0] == 'grid_charge'
        allowed = plugin.EFFECT_S * (1 if charging else 2)
        with pytest.raises(GridChargeUnavailable if charging else ModbusError) as failure:
            for second in range(0, 2 * allowed, 5):
                # Up and down around the same power.
                plant.server.forced = 5000 - fallen + (200 if second % 10 else -200)
                plant.advance(5)
                plant.send(*command)
        assert charging or failure.value.reason == 'readback_mismatch'
        assert allowed - 30 <= second <= allowed + 10


# Devices that answer late, with zeros, or not as asked

LATE = [8, 60, 300, 10**6]


@pytest.mark.parametrize('late', LATE)
def test_what_the_device_shows_late_is_never_taken_for_its_own_current(late):
    with controlled(registers={CHARGE: 260, DISCHARGE: 320}, solar=0, house=0) as plant:
        plant.server.late = late
        for command in (HOLD, ('limits', 2600, 5000), HOLD, ('limits', 2600, 5000)):
            plant.run(300, *command, step=20)
        for _ in range(3):
            plant.run(60, *HOLD, step=20)
            plant.run(20, 'limits', 2600, 5000)
        assert plant.release() == [(CHARGE, [260]), (DISCHARGE, [320])]
        # Without waiting for the display, or with a restart meanwhile.
        for restart in (False, True):
            plant.advance(20)
            if restart:
                plant.restart()
            plant.send(*HOLD)
            assert plant.driver.power_limits({}) == (5200, 6400)
            plant.release()
            assert (plant.server.registers[CHARGE], plant.server.registers[DISCHARGE]) == (260, 320)
        # The mark goes once the device shows its own currents.
        for seconds in range(0, plugin.SETTLE_S + 80, 5):
            plant.advance(5)
            assert plant.driver.limits_held or seconds + 5 >= min(late, plugin.SETTLE_S)
        assert not plant.driver.limits_held
        plant.send(*HOLD)
        plant.release()
        plant.advance(5)
        assert plant.driver.limits_held
        plant.run(200, *HOLD, step=20)
        assert plant.driver.limits_held and plant.release()


@pytest.mark.parametrize('name,layout', [SERIES[0], SERIES[-1]], ids=['input registers', 'holding registers'])
def test_an_answer_of_zeros_is_asked_again(name, layout):
    with foxess(name, layout) as (driver, server):
        driver.read({}, NOW)
        server.zeros = 1
        assert watts(driver.read({}, NOW))['solar'] == 3000
        # A part of them is no better.
        server.registers[layout['volts']] = 0
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)


@pytest.mark.parametrize('zeros', [1, 2])
@pytest.mark.parametrize('command', [HOLD, ('limits', 10000, 4000), ('grid_charge', 4000)])
def test_an_answer_of_zeros_never_ends_control(command, zeros):
    with controlled(solar=0) as plant:
        plant.send(*command)
        # Longer than the settings are kept: the zeros meet each of the reads.
        for step in range(20):
            plant.now[0] += 5
            plant.server.tick(5)
            if zeros == 1:
                plant.server.zeros = 1
                assert plant.driver.read({}, NOW).soc == 50
            plant.server.zeros = zeros * (step % 2)
            try:
                plant.send(*command)
            except OSError as failure:
                assert isinstance(failure, DeviceReadError) and brief_device_failure(failure)
            plant.server.zeros = 0
        assert plant.release()[0] == (REMOTE, [0]) if command[0] == 'grid_charge' else plant.release()
        assert (plant.server.registers[CHARGE], plant.server.registers[DISCHARGE]) == (500, 500)


@pytest.mark.parametrize('name', ['H3-10.0-Smart', 'H3-10.0-E'])
def test_a_device_that_answers_only_with_zeros_is_a_failed_reading_however_long_that_lasts(name):
    with controlled(name, solar=0) as plant:
        plant.send(*HOLD)
        plant.server.zeros = 10**6
        for _ in range(24):
            plant.now[0] += 5
            for action in (lambda: plant.driver.read({}, NOW), lambda: plant.send(*HOLD), plant.release):
                with pytest.raises(DeviceReadError) as failure:
                    action()
                assert failure.value.reason == 'invalid_response'


@pytest.mark.parametrize('stuck,other', [(CHARGE, DISCHARGE), (DISCHARGE, CHARGE)])
def test_a_current_the_device_does_not_raise_is_asked_again_and_the_other_one_is_set(stuck, other):
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 2000, 2000)
        plant.advance(plugin.CURRENT_PAUSE_S)
        plant.server.refuses = lambda register, words: 3 if register == stuck and words[0] > 100 else None
        assert plant.send('limits', 4000, 4000) == [(other, [200])]
        assert plant.send('limits', 4000, 4000) == []
        with pytest.raises(ModbusError):
            plant.release()
        assert plant.server.registers[other] == 500 and plant.driver.limits_held
        plant.server.refuses = lambda register, words: None
        assert plant.release() == [(stuck, [500])]
        plant.advance(plugin.SETTLE_S)
        assert not plant.driver.limits_held


def test_a_first_reading_without_battery_voltage_does_not_end_control():
    with controlled(registers={SMART['volts']: 0}) as plant:
        with pytest.raises(DeviceReadError):
            plant.send(*HOLD)
        plant.server.registers[SMART['volts']] = 2000
        plant.advance(5)
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]


@pytest.mark.parametrize('name', ['H3-10.0-Smart', 'H3-10.0-E'])
def test_measurements_of_zeros_only_are_no_powers_of_0_w_however_long_that_lasts(name):
    with controlled(name, solar=0) as plant:
        shown = plant.server.shown
        reads = plant.driver.connection.profile.reads
        empty = {address + offset for address, count in reads for offset in range(count)}
        plant.server.shown = lambda register: 0 if register in empty else shown(register)
        for _ in range(6):
            plant.now[0] += 5
            with pytest.raises(DeviceReadError):
                plant.driver.read({}, NOW)


def test_a_display_that_stood_still_does_not_confirm_a_block_and_may_catch_up_after_it():
    with controlled(solar=0) as plant:
        plant.send(*HOLD)
        plant.advance(plugin.ZERO_S + 5)
        plant.send(*HOLD)
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register == DISCHARGE else shown(register)
        for _ in range(plugin.SETTLE_S // 5 + 12):
            plant.send('limits', 5000, 2000)
            plant.advance(5)
        for _ in range(12):
            plant.send(*HOLD)
            plant.advance(5)
        plant.server.shown = lambda register: 100 if register == DISCHARGE else shown(register)
        plant.run(60, *HOLD)
        plant.server.shown = shown
        plant.run(60, *HOLD)


def test_a_limit_from_before_a_restart_may_be_shown_late_after_the_next_write_too():
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        plant.server.shown = lambda register: 500 if register == DISCHARGE else shown(register)
        plant.send('limits', 5000, 2000)
        plant.restart()
        plant.send('limits', 5000, 3000)
        plant.advance(plugin.SETTLE_S - 60)
        plant.send(*HOLD)
        plant.advance(90)
        plant.server.shown = lambda register: 100 if register == DISCHARGE else shown(register)
        plant.run(60, *HOLD)
        plant.server.shown = shown
        plant.run(60, *HOLD)


def test_refused_limits_do_not_delay_when_another_control_is_noticed_after_a_restart():
    with controlled(solar=0) as plant:
        plant.send('limits', 5000, 2000)
        plant.restart()
        shown = plant.server.shown
        plant.server.refuses = lambda register, words: 4
        for _ in range(plugin.SETTLE_S // 5 + 2):
            assert plant.refused(*HOLD) == 'rejected'
            plant.advance(5)
        plant.server.shown = lambda register: 300 if register == DISCHARGE else shown(register)
        assert plant.refused(*HOLD) == 'forcible_foreign'


def test_an_answer_of_zeros_does_not_keep_the_release_from_giving_back():
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 10000, 4000)
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register == DISCHARGE else shown(register)
        assert plant.release() == [(DISCHARGE, [500])] and plant.driver.limits_held


@pytest.mark.parametrize('restarted,current', [(False, 0), (True, 300)], ids=['0 A', 'limit from before a restart'])
def test_what_the_device_shows_after_the_release_does_not_pass_for_a_setting_of_the_user(restarted, current):
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 10000, 4000)
        if restarted:
            plant.restart()
        shown = plant.server.shown
        plant.server.shown = lambda register: current if register in (CHARGE, DISCHARGE) else shown(register)
        released = plant.release()
        plant.advance(5)
        assert plant.driver.limits_held and plant.server.writes == released


def test_a_limit_the_device_refuses_ends_control():
    with controlled(solar=0) as plant:
        plant.server.refuses = lambda register, words: 3
        assert plant.refused(*HOLD) == 'rejected'


def test_an_empty_battery_is_charged_although_the_device_refuses_to_block_its_discharge():
    with controlled(solar=0) as plant:
        plant.server.takes = (10000, 0)
        plant.advance(5)
        plant.server.refuses = lambda register, words: 3 if register == DISCHARGE else None
        plant.run(60, 'grid_charge', 4000)
        assert plant.server.battery == 4000


@pytest.mark.parametrize('command,register,solar', [(HOLD, DISCHARGE, 0), (('limits', 2000, 10000), CHARGE, 3000)])
def test_a_limit_refused_while_the_battery_takes_nothing_is_asked_again_and_ends_control_only_once_it_does(
        command, register, solar):
    with controlled(solar=solar) as plant:
        plant.server.refuses = lambda address, words: 3 if address == register else None
        # Since the last reading.
        plant.server.takes = (0, 0)
        plant.server.balance()
        assert plant.run(60, *command) == []
        plant.server.takes = (10000, 10000)
        plant.advance(5)
        assert plant.refused(*command) == 'rejected'
        plant.server.refuses = lambda address, words: None
        assert [address for address, _ in plant.send(*command)] == [register]
        plant.release()
        assert plant.server.registers[register] == 500


def test_without_the_stored_values_a_limit_is_not_stored_as_one_of_the_device():
    with controlled(registers={DISCHARGE: 150}) as plant:
        plant.driver.limits_held = None
        marks = []
        plant.driver.held_listener = lambda *mark: marks.append(mark)
        plant.send(*HOLD)
        assert plant.release() == [(DISCHARGE, [150])]
        assert marks == [] and plant.driver.limits_held is None


@pytest.mark.parametrize('wish', [
    lambda step: ('limits', 10000, 5000),  # The voltage alone.
    lambda step: ('limits', 10000, 2000 + step * 700 % 6000),  # A share of a group.
    lambda step: (HOLD, FREE)[step % 2]])
def test_a_wish_that_changes_every_minute_costs_few_writes(wish):
    with controlled(solar=0, house=0) as plant:
        count, hours = 0, 6
        for step in range(hours * 60):
            plant.server.registers[SMART['volts']] = 2000 + step % 7 * 10
            plant.advance(60)
            count += len(plant.send(*wish(step)))
        # The first ones, one every half hour, and as many blocks.
        assert 0 < count <= 2 * (plugin.CHANGES + 2 * hours)


def test_without_a_change_left_the_battery_rests_instead_of_giving_far_too_much():
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 10000, 8000)
        plant.driver.changes[DISCHARGE, True] = (0, plant.now[0])
        plant.advance(plugin.CURRENT_PAUSE_S)
        assert plant.send('limits', 10000, 5000) == []
        assert plant.send('limits', 10000, 3000) == [(DISCHARGE, [0])]
        plant.advance(plugin.CURRENT_PAUSE_S)
        assert plant.send('limits', 10000, 3000) == []
        plant.advance(plugin.CHANGE_S)
        assert plant.send('limits', 10000, 3000) == [(DISCHARGE, [150])]


@pytest.mark.parametrize('resting', [False, True])
def test_a_block_ends_soon_even_when_limits_have_used_up_the_changes(resting):
    with controlled(solar=0, house=0) as plant:
        for step in range(plugin.CHANGES + 5):
            plant.run(60, 'limits', 10000, 4000 + step % 2 * 2000)
        if resting:
            assert plant.send('limits', 10000, 1000) == [(DISCHARGE, [0])]
        plant.run(60, *HOLD)
        plant.send(*FREE)
        assert plant.server.registers[DISCHARGE] == 500


@pytest.mark.parametrize('command,wanted', [(('limits', 10000, 4000), 200), (FREE, 500), (None, 500)],
                         ids=['next limit', 'full power', 'release'])
def test_an_acknowledged_change_without_effect_is_repeated(command, wanted):
    with controlled(solar=0, house=0) as plant:
        plant.run(200, *HOLD)
        plant.server.errors[DISCHARGE] = 'ignored'
        if not command:
            plant.release()
        for _ in range(plugin.SETTLE_S // 5 - 1):
            if command:
                plant.send(*command)
            plant.advance(5)
        assert plant.server.registers[DISCHARGE] == 0
        plant.server.errors.clear()
        for _ in range(20):
            if command:
                plant.send(*command)
            plant.advance(5)
        assert plant.server.registers[DISCHARGE] == wanted and not plant.driver.telemetry_status


def test_the_notice_about_a_limit_without_effect_ends_with_its_effect():
    with controlled(solar=0, house=0) as plant:
        def notices(seconds):
            for _ in range(0, seconds, 60):
                plant.send('limits', 10000, 4000)
                plant.now[0] += 60
                checked_plugin_read(plant.driver, NOW, lambda: (plant.driver.read({}, NOW),) * 2)
            return len(plant.driver.telemetry_status)

        plant.run(200, *HOLD)
        plant.server.errors[DISCHARGE] = 'ignored'
        assert notices((plugin.REPEATS + 2) * plugin.SETTLE_S) == 1
        plant.server.errors.clear()
        assert notices(plugin.LATE_S) == 0 and plant.driver.limits_held


def test_the_release_is_repeated_however_often_the_limit_before_it_was():
    with controlled(solar=0, house=0) as plant:
        plant.run(200, *HOLD)
        plant.server.errors[DISCHARGE] = 'ignored'
        plant.run((plugin.REPEATS + 2) * plugin.SETTLE_S, 'limits', 10000, 4000, step=20)
        plant.release()
        plant.advance(plugin.SETTLE_S)
        plant.server.errors.clear()
        plant.advance(plugin.SETTLE_S)
        plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[DISCHARGE] == 500


def test_a_repeated_release_without_an_answer_is_repeated_once_more():
    with controlled(solar=0, house=0) as plant:
        plant.run(200, *HOLD)
        for fault in ('ignored', 'dropped'):
            plant.server.errors[DISCHARGE] = fault
            if fault == 'ignored':
                plant.release()
            plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[DISCHARGE] == 0
        plant.server.errors.clear()
        plant.advance(plugin.SETTLE_S)
        plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[DISCHARGE] == 500 and not plant.driver.limits_held


@pytest.mark.parametrize('commanded', [True, False])
def test_a_change_that_stays_without_effect_is_reported_and_seldom_repeated_unless_control_has_ended(commanded):
    with controlled(solar=0, house=0) as plant:
        def writes(seconds, step=30):
            plant.server.requests.clear()
            for _ in range(0, seconds, step):
                if commanded:
                    plant.send(*FREE)
                plant.now[0] += step
                plant.server.tick(step)
                checked_plugin_read(plant.driver, NOW, lambda: (plant.driver.read({}, NOW),) * 2)
            return plant.server.requests.count((6, DISCHARGE, 500))

        plant.run(200, *HOLD)
        plant.server.errors[DISCHARGE] = 'ignored'
        if not commanded:
            plant.release()
        assert writes(3600) == plugin.REPEATS + commanded
        assert [issue['details']['reason'] for issue in plant.driver.telemetry_status] == ['settings_unconfirmed']
        # After the release it may be the user who has set it.
        assert writes(plugin.LATE_S) == commanded and plant.driver.limits_held
        plant.server.errors.clear()
        if not commanded:
            assert plant.driver.telemetry_status
            plant.server.registers[DISCHARGE] = 300
        writes(plugin.LATE_S + 2 * plugin.SETTLE_S)
        assert not plant.driver.telemetry_status and not plant.driver.limits_held


@pytest.mark.parametrize('taken_over', [False, True], ids=['taken back', 'changed by the user'])
def test_a_return_the_device_refuses_after_the_release_is_offered_until_it_is_taken(taken_over):
    with controlled(solar=0, house=0) as plant:
        plant.run(200, *HOLD)
        plant.server.errors[DISCHARGE] = 'ignored'
        plant.release()
        plant.server.errors.clear()
        plant.server.refuses = lambda register, words: 4
        assert plant.notices() == []
        for _ in range(6 * 60):
            plant.advance(60)
        assert plant.notices() == ['settings_unconfirmed'] and plant.driver.limits_held
        if taken_over:
            plant.server.registers[DISCHARGE] = 300
        plant.server.refuses = lambda register, words: None
        plant.advance(5)
        plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[DISCHARGE] == (300 if taken_over else 500) and not plant.driver.limits_held
        assert plant.notices() == []


def test_a_change_of_the_user_is_noticed_although_the_device_goes_on_refusing_the_return():
    with controlled(solar=0, house=0) as plant:
        plant.run(60, *HOLD)
        plant.server.refuses = lambda register, words: 4
        for _ in range(2 * plugin.SETTLE_S // 5):
            with pytest.raises(ModbusError):
                plant.release()
            plant.advance(5)
        plant.server.registers[DISCHARGE] = 300
        assert plant.release() == []
        plant.advance(5)
        assert plant.server.registers[DISCHARGE] == 300 and not plant.driver.limits_held


def test_less_never_waits_because_the_device_has_refused_more():
    with controlled(solar=0, house=0) as plant:
        plant.run(100, 'limits', 10000, 6000)
        plant.server.refuses = lambda register, words: 3 if words[0] > 300 else None
        assert plant.send('limits', 10000, 8000) == []
        plant.advance(5)
        assert plant.send('limits', 10000, 4000) == [(DISCHARGE, [200])]


def test_a_refused_change_is_tried_again_soon_and_then_less_often_and_uses_up_no_changes():
    with controlled(solar=0, house=0) as plant:
        plant.run(100, *HOLD)
        plant.server.refuses = lambda register, words: 3
        tried = []
        for second in range(0, 1200, 5):
            plant.server.requests.clear()
            plant.send('limits', 10000, 4000)
            tried += [second] * ((6, DISCHARGE, 200) in plant.server.requests)
            plant.advance(5)
        assert tried[:7] == [0, 10, 30, 60, 100, 150, 210]
        assert {later - earlier for earlier, later in zip(tried[6:], tried[7:])} == {60}
        plant.server.refuses = lambda register, words: None
        plant.run(60, 'limits', 10000, 4000)
        assert plant.server.registers[DISCHARGE] == 200


@pytest.mark.parametrize('soc,watts,noticed', [(97, 0, False), (97, -3000, True), (50, 0, True), (101, 0, True)])
def test_a_battery_that_discharges_during_a_charge_is_noticed_even_when_it_is_nearly_full(soc, watts, noticed):
    with controlled(registers={SMART['soc']: soc}, solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.server.forced = watts
        plant.advance(5)
        plant.run(plugin.START_S - 5, 'grid_charge', 4000)
        plant.advance(5)
        with pytest.raises(GridChargeUnavailable) if noticed else nullcontext():
            plant.send('grid_charge', 4000)


@pytest.mark.parametrize('command,forced', [(('limits', 2000, 2000), 4000), (('grid_charge', 4000), 0)])
def test_a_missing_reading_does_not_hide_that_the_battery_does_not_follow(command, forced):
    with controlled(solar=0) as plant:
        plant.send(*command)
        with pytest.raises((ModbusError, GridChargeUnavailable)):
            for second in range(0, 600, 5):
                plant.server.forced = plugin.LARGEST_POWER_W + 1 if second % 30 == 0 else forced
                plant.advance(5)
                plant.send(*command)


def test_after_a_change_refused_once_the_next_ones_wait_as_long_as_ever():
    with controlled(solar=0, house=0) as plant:
        plant.run(100, *HOLD)
        plant.server.refuses = lambda register, words: 3
        plant.send('limits', 10000, 4000)
        plant.server.refuses = lambda register, words: None
        plant.advance(plugin.REFUSED_STEP_S)
        assert plant.send('limits', 10000, 4000) == [(DISCHARGE, [200])]
        plant.advance(plugin.CURRENT_PAUSE_S - 5)
        assert plant.send('limits', 10000, 6000) == []
        plant.advance(5)
        assert plant.send('limits', 10000, 6000) == [(DISCHARGE, [300])]


def test_less_from_the_grid_is_commanded_at_once_and_more_only_when_it_is_worth_it():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.send('grid_charge', 4000)
        for watts, written in ((3990, True), (4080, False), (4090, True)):
            assert plant.send('grid_charge', watts) == ([power(-watts)] if written else [])


def test_more_power_does_not_wait_until_the_device_is_seen_to_count():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 3000)
        assert plant.send('grid_charge', 4000) == [power(-4000)]


@pytest.mark.parametrize('step', [0, 5])
def test_a_charging_power_that_is_not_carried_out_is_noticed_however_small_the_change(step):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.errors[POWER] = 'ignored'
        shown = plant.server.shown
        plant.server.shown = lambda register: (
            60 - int(plant.now[0]) % 30 if register == REMAINING else shown(register))
        plant.server.tick = lambda seconds: None
        with pytest.raises(GridChargeUnavailable):
            for second in range(0, 2 * plugin.SETTLE_S, 5):
                plant.send('grid_charge', 3950 - second // 5 * step)
                plant.advance(5)
        assert plant.now[0] - 1000 <= plugin.SETTLE_S + 60 and plant.server.registers[REMOTE] == 0


@pytest.mark.parametrize('ignored,seconds', [(5, 15), (10**6, 45)])
def test_the_release_goes_on_until_the_charge_has_really_ended(ignored, seconds):
    with controlled(solar=0, house=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.errors[REMOTE] = 'ignored'
        ends = plant.now[0] + ignored
        read = plant.server.tick

        def tick(passed):
            read(passed)
            if plant.now[0] >= ends:
                plant.server.errors.clear()
        plant.server.tick = tick
        assert plant.release_until_confirmed() == seconds
        assert plant.server.battery == 0 and plant.server.registers[DISCHARGE] == 500
        assert plant.release() == []


def test_a_charge_that_is_to_be_given_up_is_never_sent_again_even_if_the_device_refuses_its_end():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 100)
        plant.server.forced = 4900
        for _ in range(0, plugin.EFFECT_S, 5):
            plant.advance(5)
            plant.send('grid_charge', 100)
        plant.advance(5)
        plant.server.refuses = lambda register, words: 6 if (register, words) == (REMOTE, [0]) else None
        assert plant.refused('grid_charge', 100) == 'rejected'
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 100)
        assert not plant.server.writes
        plant.server.refuses = lambda register, words: None
        assert plant.send(*HOLD) == [(REMOTE, [0])]


@pytest.mark.parametrize('command', [HOLD, ('grid_charge', 4000)])
def test_an_empty_answer_does_not_make_room_beside_another_control(command):
    with controlled(solar=0) as plant:
        plant.server.registers.update({REMOTE: 1, REMAINING: 1800, POWER + 1: 1500})
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register in (REMOTE, TIMEOUT) else shown(register)
        with pytest.raises(DeviceReadError):
            plant.send(*command)
        plant.server.shown = shown
        assert plant.refused(*command) == 'forcible_foreign' and not plant.server.writes


@pytest.mark.parametrize('restarted', [False, True])
def test_an_own_charge_is_ended_although_something_else_has_made_it_longer(restarted):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({TIMEOUT: 1800, REMAINING: 1800})
        if restarted:
            plant.restart()
        else:
            with pytest.raises(GridChargeUnavailable):
                plant.run(60, 'grid_charge', 4000)
        plant.send(*HOLD)
        assert plant.server.registers[REMOTE] == 0
        plant.run(plugin.SETTLE_S, *HOLD)
        plant.release()
        plant.advance(5)
        # The time is a setting of whatever has changed it.
        assert plant.server.registers[TIMEOUT] == 1800 and not plant.driver.limits_held


@pytest.mark.parametrize('released', [False, True])
@pytest.mark.parametrize('seconds,watts', [
    (plugin.LEASE_S, 1500), (plugin.LEASE_S + plugin.SETTLE_S, -4000 & 0xFFFFFFFF)])
def test_a_charge_that_has_ended_on_its_own_makes_room_for_another_control(seconds, watts, released):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.advance(seconds)
        plant.server.registers.update({POWER: watts >> 16, POWER + 1: watts & 0xFFFF, REMAINING: 50})
        if released:
            assert plant.release() == [(DISCHARGE, [500])]
        else:
            assert plant.refused('grid_charge', 4000) == 'forcible_foreign' and not plant.server.writes


@pytest.mark.parametrize('own', [False, True], ids=['switch found on', 'after a charge'])
def test_a_charge_does_not_begin_before_the_device_shows_its_power_because_the_switch_is_still_on(own):
    with controlled(registers={REMOTE: 1}, solar=0) as plant:
        if own:
            plant.run(30, 'grid_charge', 4000)
            plant.advance(100)
        plant.server.late = 8
        for _ in range(20):
            try:
                plant.send('grid_charge', 3000)
            except GridChargeUnavailable:
                assert plant.server.battery <= 0
            plant.advance(5)
        assert plant.server.battery == 3000


def test_a_new_power_does_not_revive_a_charge_that_was_not_renewed_in_time():
    with controlled(solar=0) as plant:
        plant.server.late = 30
        while plant.driver.charging is None:
            plant.advance(5)
            try:
                plant.send('grid_charge', 4000)
            except GridChargeUnavailable:
                pass
        plant.advance(plugin.LEASE_S + 15)
        assert not plant.driver.counted and plant.server.battery <= 0
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 2500)
        assert plant.server.battery <= 0
        plant.send(*HOLD)
        assert plant.server.battery <= 0


def test_a_charge_that_has_ended_on_its_own_may_be_shown_a_little_longer():
    with controlled(solar=0) as plant:
        plant.server.late = 60
        plant.follow(200, 'grid_charge', 4000)
        plant.advance(plugin.LEASE_S + 10)
        assert plant.server.shown(REMOTE) and plant.send(*HOLD) == []


@pytest.mark.parametrize('shown,foreign', [((1500, -4000), False), ((1500, 0), True)])
def test_only_the_own_power_shown_again_ends_the_doubt_about_another_control(shown, foreign):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        reasons = set()
        for step in range(8):
            _, (high, low) = power(shown[step % 2])
            plant.server.registers.update({POWER: high, POWER + 1: low})
            try:
                plant.driver.apply(BatteryCommand('grid_charge', 3000 - step), {})
            except ModbusError as failure:
                reasons.add(failure.reason)
            plant.advance(5)
        assert ('forcible_foreign' in reasons) == foreign


@pytest.mark.parametrize('waited', [0, 4000])
def test_a_power_left_in_the_device_is_not_that_of_another_control(waited):
    with controlled(registers={POWER + 1: 1500}, solar=0) as plant:
        plant.server.late = 20
        if waited:
            plant.follow(60, 'grid_charge', 4000)
            plant.run(waited, *HOLD, step=60)
        plant.follow(90, 'grid_charge', 2500)
        assert plant.server.battery == 2500


def test_without_the_pv_power_a_charge_is_lowered_but_neither_started_nor_raised():
    with controlled(solar=0) as plant:
        plant.run(10, 'grid_charge', 3000)
        plant.server.solar = plugin.LARGEST_POWER_W + 1
        plant.advance(5)
        for watts, sent in ((4000, [power(-3000)]), (2000, [power(-2000)])):
            assert plant.send('grid_charge', watts) == sent
        plant.send(*HOLD)
        with pytest.raises(DeviceReadError):
            plant.send('grid_charge', 4000)
        assert not plant.server.writes


def test_a_charge_does_not_start_on_the_values_of_an_earlier_reading():
    with controlled(solar=3000) as plant:
        plant.server.solar = 0
        plant.server.balance()
        with patch.object(plant.driver.connection, 'telemetry', side_effect=DeviceReadError('busy')), \
                pytest.raises(DeviceReadError):
            plant.driver.read({}, NOW)
        assert plant.send('grid_charge', 4000)[-1] == power(-4000)


@pytest.mark.parametrize('command', [HOLD, ('grid_charge', 4000)])
def test_a_fault_of_the_inverter_pauses_the_control_but_not_the_release(command):
    with controlled(solar=0) as plant:
        plant.run(10, *command)
        show(plant, FAULT)
        plant.advance(5)
        with pytest.raises(ModbusError) as failure:
            plant.send(*command)
        assert failure.value.reason == 'storage_fault' and pauses_control(failure.value) and not plant.server.writes
        assert plant.release()[-1] in ((DISCHARGE, [500]), (TIMEOUT, [3660]))


def test_a_second_battery_once_seen_ends_control_until_home_assistant_restarts():
    with controlled(registers={37700: 1}) as plant:
        plant.server.registers[37700] = 0
        plant.advance(5)
        assert plant.refused(*HOLD) == 'control_unsupported' and not plant.server.writes


@pytest.mark.parametrize('step', [3, 11])
def test_a_charge_goes_on_whether_the_control_comes_by_often_or_seldom(step):
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        # At first the device is not seen to count.
        plant.server.shown = lambda register: (
            60 if register == REMAINING and plant.now[0] < 1100 else shown(register))
        for _ in range(0, 600, step):
            plant.send('grid_charge', 4000)
            plant.advance(step)
            # Even one missed cycle does not end it.
            assert plant.server.battery == 4000 and plant.server.registers[REMAINING] > step


def test_a_long_pause_of_the_control_does_not_prove_that_a_charge_would_not_end():
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        plant.server.shown = lambda register: 60 if register == REMAINING else shown(register)
        plant.run(30, 'grid_charge', 4000)
        plant.advance(2 * plugin.STUCK_S)
        plant.send('grid_charge', 4000)
        assert plant.driver.grid_charge_available


def test_a_device_that_does_not_count_is_noticed_between_empty_and_lost_answers():
    with controlled(solar=0) as plant:
        shown, started_at = plant.server.shown, plant.now[0]
        plant.server.shown = lambda register: (
            60 * (int(plant.now[0]) // 5 % 2) if register == REMAINING else shown(register))
        for _ in range(30):
            plant.server.errors[POWER] = 'lost' if plant.now[0] % 50 < 5 else None
            try:
                plant.run(5, 'grid_charge', 4000)
            except ModbusError:
                plant.advance(5)
            except GridChargeUnavailable:
                break
        assert plant.now[0] - started_at <= 150
        plant.advance(plugin.RETRY_S)
        assert not plant.driver.grid_charge_available


@pytest.mark.parametrize('command', [('grid_charge', 3000), HOLD, FREE], ids=['charge', 'limited', 'given back'])
def test_nothing_is_written_over_the_command_of_another_control(command):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({POWER: 0, POWER + 1: 1500, REMAINING: 60})
        assert plant.foreign(*command)


@pytest.mark.parametrize('command', [('grid_charge', 3000), HOLD])
def test_a_control_of_something_else_with_0_w_is_not_ended_either(command):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({POWER: 0, POWER + 1: 0, REMAINING: 60})
        assert plant.foreign(*command)


def test_a_charge_is_prepared_only_when_nothing_else_has_changed_the_currents():
    with controlled(solar=0) as plant:
        plant.run(30, 'limits', 5000, 5000)
        plant.server.registers[DISCHARGE] = 123
        assert plant.refused('grid_charge', 4000) == 'forcible_foreign' and not plant.server.writes


def test_the_switch_waits_until_the_device_shows_the_power_of_the_charge():
    with controlled(registers={POWER: 0, POWER + 1: 9000}, solar=0) as plant:
        plant.server.errors[POWER] = 'ignored'
        written = plant.follow(plugin.SETTLE_S + 5, 'grid_charge', 4000)
        assert (REMOTE, [1]) not in [write for _, write in written] and not plant.driver.grid_charge_available
        plant.server.errors.clear()
        plant.advance(plugin.RETRY_S)
        assert plant.send('grid_charge', 4000) == started(-4000)


def test_a_charge_starts_with_less_power_as_soon_as_less_is_wanted():
    with controlled(solar=0) as plant:
        plant.send(*HOLD)
        plant.server.late = 30
        plant.follow(40, 'grid_charge', 4000)
        written = plant.follow(30, 'grid_charge', 2000)
        assert [item for _, item in written] == [power(-2000)]
        plant.run(20, 'grid_charge', 2000)
        assert plant.server.battery == 2000


@pytest.mark.parametrize('restarted', [False, True])
def test_a_time_or_a_power_shown_from_before_does_not_prove_that_the_next_charge_ends(restarted):
    with controlled(solar=0) as plant:
        plant.server.late = 100
        plant.follow(300, 'grid_charge', 4000)
        plant.release_until_confirmed()
        while plant.server.registers[TIMEOUT] != 3660:
            plant.advance(5)
        if restarted:
            plant.restart()
        for register in (TIMEOUT, POWER):
            plant.server.errors[register] = 'ignored'
            assert (REMOTE, [1]) not in [write for _, write in plant.follow(150, 'grid_charge', 4000)]
            plant.server.errors.clear()
            plant.advance(plugin.SETTLE_S + plugin.RETRY_S)
            plant.send(*HOLD)


def test_a_charge_does_not_start_with_a_higher_power_while_a_lower_one_is_shown_from_before():
    with controlled(registers={TIMEOUT: 60}, solar=0) as plant:
        plant.server.late = 100
        plant.follow(300, 'grid_charge', 2000)
        plant.follow(60, 'grid_charge', 4000)
        plant.run(5, *HOLD)
        plant.server.errors[POWER] = 'ignored'
        assert plant.server.registers[REMOTE] == 0
        assert (REMOTE, [1]) not in [write for _, write in plant.follow(100, 'grid_charge', 2000)]


def test_a_power_that_the_device_drops_after_a_charge_is_not_that_of_another_control():
    with controlled(solar=0) as plant:
        plant.run(plugin.SETTLE_S + 40, 'grid_charge', 4000)
        plant.server.late = 30
        plant.send(*HOLD)
        for register in (POWER, POWER + 1):
            plant.server.set(register, 0)
        plant.advance(20)
        plant.follow(120, 'grid_charge', 3000)
        assert plant.server.battery == 3000


def test_how_long_a_charge_lasts_is_given_back_after_a_restart_although_its_first_answer_is_empty():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.restart(plugin.LEASE_S)
        shown = plant.server.shown
        # Bit 0 is the switch.
        plant.server.shown = lambda register: {TIMEOUT: 0, REMOTE: 2}.get(register, shown(register))
        assert (TIMEOUT, [3660]) in plant.release()


def test_how_long_a_charge_lasts_is_not_changed_while_another_control_uses_it():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({POWER: 0, POWER + 1: 1500, REMAINING: 4 * plugin.SETTLE_S})
        assert plant.foreign(*HOLD)
        plant.release()
        for steps, seconds in ((3, 60), (2, 3660)):
            for _ in range(steps):
                plant.advance(plugin.SETTLE_S)
            assert plant.server.registers[TIMEOUT] == seconds


def test_a_time_set_by_another_control_is_left_alone_even_when_it_later_looks_like_the_own_one():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers[TIMEOUT] = 600
        plant.release()
        plant.server.registers[REMAINING] = 0
        plant.advance(5)
        plant.server.registers[TIMEOUT] = 60
        for _ in range(3):
            plant.advance(plugin.SETTLE_S)
        assert plant.server.registers[TIMEOUT] == 60


@pytest.mark.parametrize('charging', [False, True])
def test_a_charge_never_relies_on_a_remembered_working_mode(charging):
    with controlled(solar=0) as plant:
        plant.run(30, *(('grid_charge', 4000) if charging else HOLD))
        plant.server.registers[SMART['mode'][0]] = 3
        assert plant.refused('grid_charge', 3000) == 'storage_mode' and not plant.server.writes


def test_a_charge_whose_start_got_no_answer_is_still_an_own_one_when_it_is_shown_late():
    with controlled(solar=0) as plant:
        plant.server.late = 20
        plant.follow(60, 'grid_charge', 4000)
        plant.run(60, *HOLD)
        plant.server.errors[REMOTE] = 'lost'
        with pytest.raises(ModbusError):
            plant.follow(60, 'grid_charge', 2500)
        plant.server.errors.clear()
        plant.advance(15)
        plant.run(60, *HOLD)


def test_a_time_left_over_while_the_remote_control_is_off_is_no_other_control():
    with controlled(solar=0) as plant:
        plant.server.registers.update({REMOTE: 0, REMAINING: 30})
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]


def test_after_a_charge_another_control_is_noticed_at_once_by_its_power():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.run(20, *HOLD)
        plant.server.registers.update({REMOTE: 1, REMAINING: 30, POWER: 0, POWER + 1: 1500})
        assert plant.refused(*HOLD) == 'forcible_foreign'


def test_an_earlier_block_shown_late_does_not_confirm_a_later_one():
    with controlled(solar=0, house=0) as plant:
        plant.server.late = 60
        plant.run(10, *HOLD)
        plant.release()
        for _ in range(8):
            plant.advance(5)
        plant.run(10, *HOLD)
        plant.server.errors[DISCHARGE] = 'ignored'
        plant.release()
        plant.server.errors.clear()
        plant.advance(5)
        plant.run(300, 'limits', 10000, 4000)
        assert plant.server.registers[DISCHARGE] == 200


def test_zeros_now_and_then_never_count_as_a_current_of_0_a():
    with controlled(solar=0, house=0) as plant:
        plant.server.zeros = 10**6
        with pytest.raises(DeviceReadError):
            plant.send(*HOLD)
        plant.server.zeros = 0
        plant.server.errors[DISCHARGE] = 'lost'
        with pytest.raises(ModbusError):
            plant.send(*HOLD)
        plant.server.errors.clear()
        plant.server.zeros = 10**6
        with pytest.raises(DeviceReadError):
            plant.send(*HOLD)


def test_the_first_limit_without_effect_is_repeated_too():
    with controlled(solar=0, house=0) as plant:
        plant.server.errors[DISCHARGE] = 'ignored'
        plant.send(*HOLD)
        plant.server.errors.clear()
        plant.run(plugin.SETTLE_S + 10, *HOLD)
        assert plant.server.registers[DISCHARGE] == 0


@pytest.mark.parametrize('released', [False, True])
def test_currents_that_cannot_be_read_back_after_the_release_are_reported(released):
    with controlled(solar=0, house=0) as plant:
        def read(seconds):
            for _ in range(0, seconds, 60):
                plant.now[0] += 60
                checked_plugin_read(plant.driver, NOW, lambda: (plant.driver.read({}, NOW),) * 2)
            return [issue['details']['reason'] for issue in plant.driver.telemetry_status]

        plant.send(*HOLD)
        if released:
            plant.release()
        plant.server.errors[DISCHARGE] = 2
        assert read(plugin.UNREAD_S - 60) == []
        assert read(120) == ['settings_unconfirmed'] * released
        plant.server.errors.clear()
        assert read(120) == [] and plant.driver.limits_held != released


@pytest.mark.parametrize('command', [None, HOLD], ids=['one that worked', 'control again'])
def test_only_currents_that_cannot_be_read_back_all_the_time_are_reported(command):
    with controlled(solar=0, house=0) as plant:
        def read(seconds):
            for _ in range(0, seconds, 60):
                plant.now[0] += 60
                checked_plugin_read(plant.driver, NOW, lambda: (plant.driver.read({}, NOW),) * 2)
                assert not plant.driver.telemetry_status

        plant.send(*HOLD)
        plant.release()
        plant.server.errors[DISCHARGE] = 2
        read(plugin.UNREAD_S - 60 if command else 60)
        plant.server.errors.clear()
        if command:
            plant.send(*command)
        read(60)
        plant.server.errors[DISCHARGE] = 2
        read(plugin.UNREAD_S - 60)


# Status 1 (bit 0 standby, bit 2 operation, bit 6 fault) and the two words of status 3 (bit 0: off-grid).
GRID, OUTAGE, STANDBY, FAULT, EMPTY = (4, 0, 0), (4, 0, 1), (1, 0, 0), (0x44, 0, 0), (0, 0, 0)


def show(plant, state):
    plant.server.registers.update(zip((39063, 39065, 39066), state))


@pytest.mark.parametrize('states', [
    [(EMPTY, None, 0), (STANDBY, None, 0), (FAULT, None, 0), (GRID, 'grid', 4), (STANDBY, 'grid', 5),
     (FAULT, 'grid', 5), (EMPTY, 'grid', 5), (None, 'grid', 5)],
    [(OUTAGE, 'backup', 1), (STANDBY, 'backup', 1), (EMPTY, 'backup', 1), (None, 'backup', 1), (GRID, 'grid', 5)],
    [((4, 1, 0), 'backup', 1)]], ids=['grid', 'outage', 'other word'])
def test_the_last_word_about_the_grid_counts_until_the_device_says_another(states):
    """``None``: the device refuses the registers. The third value: the reading its report is from."""
    with controlled() as plant:
        plant.driver.connection.supply = None
        for number, (state, mode, sample) in enumerate(states, 1):
            show(plant, state or EMPTY)
            plant.server.errors[39063] = None if state else 2
            plant.driver.connection.absent.clear()
            supply = plant.driver.read({}, NOW + timedelta(seconds=number)).power_supply
            assert (supply and (supply.mode, supply.sample)) == (mode and (mode, NOW + timedelta(seconds=sample)))
        # A new connection does not take it back.
        plant.driver.client.close()
        plant.now[0] += modbus_device.IDENTITY_RECHECK_S
        assert plant.driver.read({}, NOW + timedelta(seconds=9)).power_supply.mode == mode


def test_a_grid_status_the_device_stops_to_report_becomes_unknown():
    with controlled() as plant:
        address = {'host': '127.0.0.1', 'port': plant.server.server_address[1]}
        site = DeviceSite(None, [{'id': 'foxess', 'name': 'FoxESS', 'kind': 'battery', 'plugin': 'foxess_modbus',
                                  'parameters': address, 'charge_w': 5000, 'discharge_w': 5000, 'capacity_wh': 10000}])
        client = site.batteries[0][1].client
        client.pause = client.connect_delay = 0
        for state, minutes, mode in (
                (GRID, 0, 'grid'), (STANDBY, 1, 'grid'), (STANDBY, 9, 'grid'), (EMPTY, 10, 'grid'),
                (EMPTY, 12, 'unknown'), (GRID, 13, 'grid'), (FAULT, 14, 'grid'), (FAULT, 16, 'unknown'),
                (GRID, 17, 'grid'), (OUTAGE, 18, 'backup'), (STANDBY, 21, 'unknown')):
            show(plant, state)
            now = NOW + timedelta(minutes=minutes)
            supply = site.read({}, now).power_supply
            assert supply.mode == mode and (supply.sample is None) == (mode == 'unknown')
        site.close()


@pytest.mark.parametrize('state,reason', [(2, 'storage_fault'), (0, 'invalid_response')])
def test_a_battery_that_loses_its_connection_pauses_the_control_instead_of_ending_it(state, reason):
    with controlled(solar=0) as plant:
        plant.send(*HOLD)
        kept = {SMART[name]: plant.server.registers[SMART[name]] for name in ('state', 'volts', 'soc')}
        plant.server.registers.update({SMART['state']: state, SMART['volts']: 0, SMART['soc']: 0})
        for _ in range(plugin.EMPTY_READS):
            with pytest.raises(DeviceReadError):
                plant.advance(5)
        plant.advance(5)
        with pytest.raises(ModbusError) as failure:
            plant.send(*HOLD)
        # Zeros may be empty answers: the command is only sent again.
        assert failure.value.reason == reason and not plant.server.writes
        assert brief_device_failure(failure.value) if not state else pauses_control(failure.value)
        assert plant.release() == [(DISCHARGE, [500])]
        plant.server.registers.update(kept)
        plant.advance(5)
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]


@pytest.mark.parametrize('register', [30016, SMART['mode'][0], CHARGE, 39063, TIMEOUT])
def test_a_block_the_device_fails_to_read_for_a_moment_is_no_refusal(register):
    with controlled(solar=0) as plant:
        plant.server.errors[register] = 4
        plant.now[0] += modbus_device.IDENTITY_RECHECK_S
        plant.driver.client.close()
        with pytest.raises(DeviceReadError) as failure:
            plant.driver.read({}, NOW)
            plant.send('grid_charge', 3000)
        assert failure.value.reason == 'invalid_response' and not plant.server.writes
        plant.server.errors.clear()
        plant.advance(5)
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]


def test_only_an_outage_pauses_the_control_not_standby_or_a_charge_of_the_plugin():
    with temporary_project_directory() as directory, controlled(solar=0) as plant:
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = plant.driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        paused = []
        for clock, state in enumerate((GRID, STANDBY, FAULT, GRID, OUTAGE, STANDBY, EMPTY, GRID), 1):
            show(plant, state)
            if clock == 2:
                plant.send('grid_charge', 4000)
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 4 + [True] * 3 + [False]


def test_an_outage_pauses_the_control_although_a_measurement_fails():
    with controlled() as plant:
        plant.server.errors[SMART['battery']] = 4
        for state, mode in ((OUTAGE, 'backup'), (GRID, None), (STANDBY, None)):
            show(plant, state)
            with nullcontext() if mode else pytest.raises(ModbusError):
                value = plant.driver.read({}, NOW)
                assert (value.power_supply.mode, value.charge) == (mode, None)
        show(plant, OUTAGE)
        checked_plugin_read(plant.driver, NOW, lambda: (plant.driver.read({}, NOW),) * 2)
        assert [issue['details']['address'] for issue in plant.driver.telemetry_status] == [SMART['battery']]


def test_a_fault_is_noticed_before_a_command_even_if_the_last_reading_failed():
    with controlled() as plant:
        show(plant, FAULT)
        plant.server.errors[39063] = 6
        with pytest.raises(ModbusError):
            plant.advance(5)
        plant.server.errors.clear()
        assert plant.refused(*HOLD) == 'storage_fault' and not plant.server.writes


def test_an_unreadable_mark_is_no_failure_on_a_series_that_is_only_read():
    with controlled('H1-5.0-E', H1) as plant:
        plant.driver.limits_held = None
        assert plant.release() == []


def test_a_second_release_does_not_need_the_device():
    with controlled() as plant:
        plant.send(*HOLD)
        plant.release()
        plant.server.requests.clear()
        assert plant.release() == [] and not plant.server.requests


def test_an_answer_of_zeros_does_not_confirm_a_block():
    with controlled() as plant:
        plant.server.late = 10**6
        plant.run(plugin.SETTLE_S, *HOLD)
        for late in (0, 10**6):  # For the driver the 0 A it has set look like such an answer.
            plant.server.late = late
            plant.send(*HOLD)


# Charging from the grid

def test_a_charge_from_the_grid_adds_to_pv_and_keeps_the_discharge_blocked():
    with controlled(solar=1000) as plant:
        assert plant.send('grid_charge', 4000) == [(TIMEOUT, [60]), (DISCHARGE, [0]), *started(-3000)]
        plant.advance(5)
        assert plant.value.charge == 4000 and watts(plant.value)['grid'] == 3500
        plant.server.solar = 2000
        plant.advance(5)
        assert plant.send('grid_charge', 4000) == [power(-2000)]
        # Without a share of the grid the inverter charges from PV on its own.
        plant.server.solar = 3950
        plant.advance(5)
        assert plant.send('grid_charge', 4000) == [(REMOTE, [0])]
        assert plant.release() == [(DISCHARGE, [500]), (TIMEOUT, [3660])]


def test_a_charge_does_not_wait_for_the_limit_before_it():
    with controlled(solar=0) as plant:
        plant.send('limits', 0, 10000)
        plant.send('grid_charge', 4000)
        assert plant.server.registers[CHARGE] == 500 and plant.server.battery == 4000


def test_a_steady_charge_is_renewed_before_it_ends():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.advance(5)
        assert plant.run(45, 'grid_charge', 4000) == [(second, power(-4000)) for second in (10, 25, 40)]


def test_a_charge_never_asks_for_more_than_battery_and_inverter_take():
    with controlled(registers={CHARGE: 200}, solar=0) as plant:
        assert plant.send('grid_charge', 9000)[-1] == power(-4000)
    with controlled('H3-5.0-Smart', solar=0) as plant:
        assert plant.send('grid_charge', 9000)[-1] == power(-5000)


def test_without_home_assistant_the_charge_ends_and_starts_anew_afterwards():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.advance(59)
        assert plant.server.battery == 4000
        plant.advance(1)
        assert plant.server.battery == 0
        # Its switch is still on: the new power alone would start it.
        assert plant.send('grid_charge', 4000) == [(REMOTE, [0]), *started(-4000)]


@pytest.mark.parametrize('late', [0, 300])
def test_the_release_after_a_restart_ends_a_charge_before_it_gives_back_how_long_one_lasts(late):
    with controlled(solar=0) as plant:
        plant.server.late = late
        plant.follow(2 * late + 30, 'grid_charge', 4000)
        plant.restart()
        assert plant.release()[0] == (REMOTE, [0])
        assert plant.server.registers[REMOTE] == 0


@pytest.mark.parametrize('released', [False, True])
@pytest.mark.parametrize('restarted', [False, True])
def test_a_charge_that_changes_no_current_is_ended_and_given_back_too(released, restarted):
    with controlled(solar=0) as plant:
        if released:
            plant.run(30, 'grid_charge', 4000)
            plant.release()
        assert plant.send('grid_charge', 4000, 10000)[0] == (TIMEOUT, [60])
        plant.run(plugin.SETTLE_S + 60, 'grid_charge', 4000, 10000)
        assert plant.server.battery == 4000 and plant.driver.limits_held
        if restarted:
            plant.restart()
        plant.release()
        assert plant.server.registers[REMOTE] == 0 and plant.server.registers[TIMEOUT] == 3660


@pytest.mark.parametrize('display', [{}, {REMAINING: 0}, {REMOTE: 0, REMAINING: 0}],
                         ids=['the charge', 'no time', 'nothing'])
def test_after_a_restart_a_charge_counts_as_running_until_its_end_is_acknowledged(display):
    with controlled(solar=0) as plant:
        plant.server.counts = False
        plant.run(30, 'grid_charge', 4000)
        shown = plant.server.shown
        plant.server.shown = lambda register: display.get(register, shown(register))
        plant.restart()
        for fault in 'dropped', None:
            plant.advance(2 * plugin.SETTLE_S)
            assert plant.server.battery == 4000
            plant.server.errors[REMOTE] = fault
            with pytest.raises(ModbusError) if fault else nullcontext():
                plant.release()
        assert plant.server.writes[0] == (REMOTE, [0]) and plant.server.battery == -500
        plant.advance(5)
        plant.server.requests.clear()
        plant.release()
        assert not plant.server.requests


@pytest.mark.parametrize('command,writes', [(('grid_charge', 4000, 10000), 4), (('grid_charge', 4000), 5)],
                         ids=['no limit', 'blocked'])
def test_a_charge_that_starts_control_can_be_given_back_from_every_write_on(command, writes):
    for last in range(writes + 1):
        with controlled(solar=0) as plant:
            marked = []
            plant.driver.held_listener = lambda held, settings: marked.append((held, len(plant.server.writes)))

            def crash(register, words):
                if len(plant.server.writes) >= last:
                    raise ConnectionError
            plant.server.handle_error = lambda *args: None
            plant.server.refuses = crash
            with pytest.raises(ModbusError) if last < writes else nullcontext():
                plant.send(*command)
            assert len(plant.server.writes) == last and marked[0] == (True, 0)
            plant.server.refuses = lambda register, words: None
            plant.restart()
            plant.release()
            settings = [plant.server.registers[register] for register in (REMOTE, TIMEOUT, CHARGE, DISCHARGE)]
            assert settings == [0, 3660, 500, 500], last


def test_a_charge_shown_after_its_end_keeps_the_mark_for_a_while_but_not_for_good():
    with controlled(registers={TIMEOUT: 60}, solar=0) as plant:
        plant.run(30, 'grid_charge', 4000, 10000)
        shown = plant.server.shown
        plant.server.shown = lambda register: {REMOTE: 1, REMAINING: 40}.get(register) or shown(register)
        assert plant.release_until_confirmed() == 45 and plant.driver.limits_held
        plant.advance(plugin.SETTLE_S)
        assert not plant.driver.limits_held


def test_a_device_without_remote_control_is_never_asked_for_it():
    with controlled(*SERIES[3], solar=0, house=0) as plant:
        plant.send(*HOLD)
        plant.release()
        plant.advance(5)
        assert not {REMOTE, TIMEOUT, REMAINING} & {address for _, address, _ in plant.server.requests}


def test_after_a_restart_an_ended_charge_may_be_shown_a_little_longer():
    with controlled(solar=0) as plant:
        plant.server.late = 60
        plant.follow(120, 'grid_charge', 4000)
        plant.restart()
        plant.run(120, *HOLD)
        assert plant.server.registers[REMOTE] == 0 and plant.server.battery == 0


def test_an_ended_charge_may_be_shown_without_a_power():
    with controlled(registers={POWER + 1: 1500}, solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        shown = plant.server.shown
        plant.server.shown = lambda register: {REMOTE: 1, REMAINING: 40}.get(register) or shown(register)
        plant.send(*HOLD)
        plant.server.registers.update({POWER: 0, POWER + 1: 0})
        plant.run(30, *HOLD)


def test_another_command_ends_the_charge():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.advance(5)
        assert plant.send(*HOLD) == [(REMOTE, [0])]
        plant.send('grid_charge', 4000)
        plant.advance(plugin.CURRENT_PAUSE_S)
        assert plant.send(*FREE) == [(REMOTE, [0]), (DISCHARGE, [500]), (TIMEOUT, [3660])]
        assert plant.send(*FREE) == []
        plant.advance(plugin.SETTLE_S)
        assert not plant.driver.limits_held


@pytest.mark.parametrize('seconds,held,left,ends', [
    (10, True, 30, True), (10, True, 3000, True), (10, False, 30, False), (plugin.SETTLE_S, True, 30, True),
    (10, None, 3000, False)])
def test_after_a_restart_a_charge_counts_as_an_own_one_if_the_mark_tells_of_it(seconds, held, left, ends):
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.restart()
        plant.driver.limits_held = held
        if not held:
            plant.driver.held_settings = {}
        plant.advance(seconds)
        plant.server.registers[REMAINING] = left
        if ends:
            assert plant.send(*HOLD)[0] == (REMOTE, [0])
            assert plant.release()
        else:
            assert plant.refused(*HOLD) == 'forcible_foreign'


def test_with_an_unreadable_mark_a_short_charge_may_be_an_own_one():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.restart()
        plant.driver.limits_held, plant.driver.held_settings = None, {}
        with pytest.raises(DeviceReadError):  # The 0 A found.
            plant.send(*HOLD)
        assert plant.server.writes == [(REMOTE, [0])]


def test_with_an_unreadable_mark_only_a_charge_the_device_shows_is_ended():
    with controlled() as plant:
        plant.driver.limits_held = None
        assert plant.send(*HOLD) == [(DISCHARGE, [0])]


def test_a_display_that_lags_behind_two_charges_does_not_make_the_second_one_foreign():
    with controlled(solar=0) as plant:
        plant.server.late = 60
        plant.follow(140, 'grid_charge', 4000)
        for watts in (2500, 3000):
            plant.follow(70, 'grid_charge', watts)
            plant.release_until_confirmed()
            for _ in range(8):
                plant.advance(5)
        plant.run(plugin.SETTLE_S, *HOLD)


@pytest.mark.parametrize('charged', [False, True])
def test_a_charge_of_another_control_is_left_alone_after_a_restart(charged):
    with controlled(solar=0) as plant:
        if charged:
            plant.run(30, 'grid_charge', 4000)
        plant.run(plugin.SETTLE_S + 5, *HOLD)
        plant.restart()
        plant.server.registers.update({REMOTE: 1, REMAINING: 30})
        assert plant.refused(*HOLD) == 'forcible_foreign'
        plant.release()
        assert plant.server.registers[REMOTE] == 1


@pytest.mark.parametrize('register,code', [(TIMEOUT, 3), (POWER, 1), (REMOTE, 4), (CHARGE, 4)])
def test_a_device_that_refuses_a_step_of_the_charge_is_held_instead_and_asked_again_later(register, code):
    with controlled(solar=0) as plant:
        plant.send('limits', 2000, 0)
        plant.server.refuses = lambda address, words: code if address == register else None
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 4000)
        assert not plant.driver.grid_charge_available
        plant.send('limits', 2000, 0)
        plant.server.refuses = lambda address, words: None
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 4000)
        plant.advance(plugin.RETRY_S)
        assert plant.send('grid_charge', 4000)[-3:] == started(-4000)


@pytest.mark.parametrize('fault', ['lost', 'dropped'])
def test_a_lost_answer_while_charging_starts_or_ends_is_repeated(fault):
    with controlled(solar=0) as plant:
        plant.send(*HOLD)
        plant.server.errors[REMOTE] = fault
        with pytest.raises(ModbusError) as failure:
            plant.send('grid_charge', 4000)
        assert brief_device_failure(failure.value)
        plant.server.errors.clear()
        # The power is in the device already.
        assert plant.send('grid_charge', 4000) == started(-4000)[1:]
        plant.server.errors[REMOTE] = fault
        with pytest.raises(ModbusError):
            plant.send(*HOLD)
        plant.server.errors.clear()
        # Whether it has ended is not known, so another charge starts anew.
        assert plant.send('grid_charge', 4000) == started(-4000)
        plant.send(*HOLD)
        assert plant.server.registers[REMOTE] == 0


def test_a_change_of_the_power_without_an_answer_is_followed_by_a_new_command_even_for_the_old_one():
    with controlled(solar=0) as plant:
        plant.run(10, 'grid_charge', 4000)
        plant.server.errors[POWER] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 3000)
        plant.server.errors.clear()
        assert plant.send('grid_charge', 4000)[-1] == power(-4000) and plant.server.battery == 4000


def test_a_charge_that_may_have_started_is_not_forgotten_when_the_device_refuses_to_end_it():
    with controlled(solar=0) as plant:
        plant.server.errors[REMOTE] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 4000)
        plant.server.errors.clear()
        plant.server.refuses = lambda register, words: 4 if register == REMOTE else None
        assert plant.refused(*HOLD) == 'rejected' and plant.server.battery == 4000
        plant.server.refuses = lambda register, words: None
        assert plant.send(*HOLD)[0] == (REMOTE, [0])


def test_a_refused_start_does_not_prove_that_the_one_before_it_without_an_answer_was_lost():
    with controlled(solar=0) as plant:
        plant.server.errors[REMOTE] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 4000)
        plant.server.errors.clear()
        plant.server.refuses = lambda register, words: 4 if register == REMOTE else None
        assert plant.refused('grid_charge', 4000) == 'rejected' and plant.server.battery == 4000
        plant.server.refuses = lambda register, words: None
        plant.release_until_confirmed()
        assert plant.server.battery == -500 and plant.server.registers[TIMEOUT] == 3660


@pytest.mark.parametrize('watts,forced,seconds', [
    (4000, 0, 180), (4000, 1500, None), (4000, 4400, 90), (4000, 4200, None),
    (200, 0, 180), (200, 90, 180), (100, 60, None)])
def test_a_charge_that_the_battery_does_not_follow_is_given_up(watts, forced, seconds):
    with controlled(solar=0) as plant:
        plant.send('grid_charge', watts)
        plant.server.forced = forced
        plant.advance(5)
        plant.run((seconds or 300) - 5, 'grid_charge', watts)
        plant.advance(5)
        if seconds is None:
            return
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', watts)
        assert plant.server.writes == [(REMOTE, [0])] and not plant.driver.grid_charge_available


def test_only_a_charge_from_the_grid_that_lasts_ends_the_long_pause():
    with controlled(solar=3000) as plant:
        plant.driver.failures = plugin.ATTEMPTS
        plant.run(2 * plugin.EFFECT_S, *HOLD)
        assert plant.server.battery > 0
        plant.server.solar = 0
        while plant.driver.charging is None:
            plant.follow(5, 'grid_charge', 4000)
        plant.run(plugin.EFFECT_S - 10, 'grid_charge', 4000)
        assert plant.server.battery == 4000 and plant.driver.failures == plugin.ATTEMPTS
        plant.run(20, 'grid_charge', 4000)
        assert not plant.driver.failures


def test_a_charge_without_effect_is_tried_three_times_and_then_every_six_hours_until_one_has_an_effect():
    with controlled(solar=0) as plant:
        def attempts(seconds):
            started, end = [], plant.now[0] + seconds
            while plant.now[0] < end:
                before = plant.driver.charging
                try:
                    plant.send('grid_charge', 4000)
                except GridChargeUnavailable:
                    plant.send(*HOLD)
                started += [plant.now[0]] * (before is None and plant.driver.charging is not None)
                plant.advance(10 if plant.driver.grid_charge_available else plugin.RETRY_S)
            return [later - earlier for earlier, later in zip(started, started[1:])]
        plant.server.takes = (0, 10**6)
        # The cycle after START_S gives it up.
        soon, late = (plugin.START_S + 10 + pause for pause in (plugin.RETRY_S, plugin.LATE_S))
        assert attempts(3 * late) == [soon] * 2 + [late] * 2
        # A full battery takes nothing either and proves nothing.
        plant.server.registers[SMART['soc']] = 97
        assert attempts(late) == []
        plant.server.registers[SMART['soc']] = 50
        assert attempts(4 * plugin.RETRY_S) == []
        plant.advance(plugin.LATE_S)
        plant.server.takes = (10**6, 10**6)
        assert attempts(plugin.START_S) == [] and plant.server.battery == 4000
        plant.server.takes = (0, 10**6)
        assert attempts(4 * plugin.RETRY_S) == [soon]


def test_the_time_of_a_charge_that_is_too_strong_does_not_count_against_the_next_limit():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.server.forced = 4400
        plant.advance(5)
        plant.run(60, 'grid_charge', 4000)
        plant.run(2 * plugin.EFFECT_S - 30, 'limits', 2000, 10000)


@pytest.mark.parametrize('late,ends', [(5, [0]), (8, [0]), (60, [0, 15, 30, 45]), (300, [0, 15, 30]), (10**6, [])])
def test_a_charge_goes_on_only_if_the_device_shows_that_it_ends(late, ends):
    with controlled(solar=0) as plant:
        plant.server.late = late
        plant.follow(800, 'grid_charge', 4000)
        assert plant.server.registers[REMOTE] == plant.driver.grid_charge_available == bool(ends)
        # What the device still shows of it afterwards is not another control, and only ended again while it may go on.
        assert [second for second, (register, _) in plant.run(150, *HOLD) if register == REMOTE] == ends


def test_a_time_of_zero_proves_no_end_of_a_later_charge_either():
    with controlled(solar=0) as plant:
        plant.server.late = 20
        plant.follow(60, 'grid_charge', 4000)
        # Its end is shown late.
        assert plant.release_until_confirmed()
        plant.server.late = 0
        plant.advance(2 * plugin.LEASE_S)
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register == REMAINING else shown(register)
        plant.follow(30, 'grid_charge', 4000)
        plant.server.errors[REMOTE] = 'ignored'
        assert plant.server.remote and plant.release_until_confirmed() > 20 and not plant.server.remote


@pytest.mark.parametrize('counts,seconds', [(True, 30), (False, 4 * plugin.LEASE_S)])
def test_after_a_restart_a_charge_shown_without_its_time_has_to_be_shown_as_ended(counts, seconds):
    with controlled(solar=0) as plant:
        plant.server.counts = counts
        plant.run(30, 'grid_charge', 4000)
        plant.restart()
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register == REMAINING else shown(register)
        plant.server.errors[REMOTE] = 'ignored'
        for _ in range(seconds // 5):
            with pytest.raises(ModbusError):
                plant.release()
            plant.advance(5)


def test_a_start_the_device_refuses_twice_does_not_end_control():
    with controlled(solar=0) as plant:
        def refuses(register, words):
            if register == REMOTE:
                # The end of the refused start gets no answer.
                plant.server.errors[REMOTE] = 'dropped'
                return 4
        plant.server.refuses = refuses
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 4000)
        assert plant.driver.charging is not None
        plant.advance(plugin.RETRY_S)
        plant.server.errors.clear()
        plant.server.refuses = lambda register, words: 4 if register == REMOTE else None
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 4000)


def test_a_charge_that_is_never_shown_is_over_after_its_time():
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register in (REMOTE, REMAINING) else shown(register)
        plant.follow(10, 'grid_charge', 4000)
        plant.server.errors[REMOTE] = 'ignored'
        assert plant.release_until_confirmed() <= plugin.LEASE_S


def test_a_charge_that_something_else_has_made_longer_at_once_may_be_tried_again_later():
    with controlled(solar=0) as plant:
        plant.server.counts = False
        plant.run(5, 'grid_charge', 4000)
        plant.server.registers.update({TIMEOUT: 3000, REMAINING: 3000})
        with pytest.raises(GridChargeUnavailable):
            for _ in range(plugin.SETTLE_S // 5):
                plant.send('grid_charge', 4000)
                plant.server.registers[REMAINING] = 3000
                plant.advance(5)
        assert plant.driver.grid_charge


@pytest.mark.parametrize('switch_shown', [True, False])
def test_the_switch_of_a_charge_that_ended_on_its_own_is_put_off_once_before_the_next(switch_shown):
    def writes(*command):
        """What is written until the charge runs."""
        written = []
        while plant.driver.charging is None:
            written += [item for _, item in plant.follow(5, *command)]
        return written
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.advance(2 * plugin.LEASE_S)
        shown = plant.server.shown
        if not switch_shown:
            plant.server.shown = lambda register: 0 if register in (REMOTE, REMAINING) else shown(register)
        assert plant.send(*HOLD) == []
        assert writes('grid_charge', 3000)[0] == (REMOTE, [0])
        plant.server.shown = shown
        plant.run(30, 'grid_charge', 3000)
        plant.send(*HOLD)
        assert (REMOTE, [0]) not in writes('grid_charge', 2500)


def test_with_an_unreadable_mark_a_charge_is_that_of_another_control_later():
    with controlled(solar=0) as plant:
        plant.driver.limits_held = None
        plant.advance(2 * plugin.SETTLE_S)
        plant.server.registers.update({POWER: 0xFFFF, POWER + 1: 0xFFFF - 3000, REMOTE: 1, REMAINING: 30})
        assert plant.refused(*HOLD) == 'forcible_foreign' and not plant.server.writes


def test_another_power_long_after_a_restart_is_that_of_another_control():
    with controlled(solar=0) as plant:
        plant.server.counts = False
        plant.run(30, 'grid_charge', 4000)
        plant.restart()
        plant.server.refuses = lambda register, words: 4
        for _ in range(plugin.SETTLE_S // 5 + 2):
            assert plant.refused(*HOLD) == 'rejected'
            plant.advance(5)
        plant.server.registers[POWER + 1] += 1000
        assert plant.refused(*HOLD) == 'forcible_foreign'


def test_a_return_without_an_answer_is_not_repeated_once_the_device_shows_it():
    with controlled() as plant:
        plant.send(*HOLD)
        plant.server.errors[DISCHARGE] = 'lost'
        with pytest.raises(ModbusError):
            plant.release()
        plant.advance(plugin.SETTLE_S + 5)
        plant.server.errors.clear()
        assert plant.release() == []


def test_what_a_device_may_show_follows_from_what_it_has_answered():
    now = [0.]

    def send(known, value, answered=True):
        def write():
            if not answered:
                raise OSError
        with nullcontext() if answered else pytest.raises(OSError):
            known.send(value, write)
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]):
        def shown(value):
            known = plugin.Shown(value)
            assert known.expects(value)
            return known
        # Sent again without an answer: what was shown before the first time counts.
        known = shown(500)
        send(known, 100, answered=False)
        assert known.expects(100)
        send(known, 100, answered=False)
        assert known.confirms(100)
        # An answer ends the doubt.
        known = shown(500)
        send(known, 100, answered=False)
        send(known, 500)
        now[0] += plugin.SETTLE_S
        assert known.confirms(500)
        # A value without an answer may have been in effect until the next one, as well as the one before it.
        known, start = shown(500), now[0]
        send(known, 100, answered=False)
        now[0] = start + plugin.SETTLE_S - 60
        send(known, 200)
        now[0] = start + plugin.SETTLE_S + 60
        assert not known.late(500) and not known.late(100)
        now[0] += plugin.SETTLE_S
        assert known.late(500) and known.late(100)
        # Once one is confirmed, those before it are not in effect any more.
        known, start = shown(500), now[0]
        send(known, 100, answered=False)
        assert known.expects(100)
        known.allow(500)
        now[0] = start + 100
        send(known, 200)
        now[0] = start + plugin.SETTLE_S + 50
        assert known.late(500) and not known.late(100)


def test_a_time_of_zero_does_not_prove_the_end_of_a_charge_while_its_switch_is_on():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        shown = plant.server.shown
        plant.server.shown = lambda register: 0 if register == REMAINING else shown(register)
        plant.server.errors[REMOTE] = 'ignored'
        assert plant.release_until_confirmed() > 30 and not plant.server.remote


def test_an_ignored_end_is_repeated_as_long_as_a_device_that_does_not_count_shows_the_charge():
    with controlled(solar=0) as plant:
        plant.server.counts = False
        plant.run(30, 'grid_charge', 4000)
        plant.server.errors[REMOTE] = 'ignored'
        for _ in range(3 * plugin.LEASE_S // 5):
            with pytest.raises(ModbusError):
                plant.release()
            plant.advance(5)
        plant.server.errors.clear()
        assert plant.release_until_confirmed() < plugin.RENEW_S and plant.server.battery == -500


def test_the_end_of_a_charge_from_before_a_restart_has_to_be_shown_as_well():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.restart()
        plant.server.errors[REMOTE] = 'ignored'
        assert plant.release_until_confirmed() == 45 and not plant.server.remote


def test_a_charge_first_shown_after_its_end_is_over_once_it_is_no_longer_shown():
    with controlled(solar=0) as plant:
        plant.server.late = 20
        plant.follow(45, 'grid_charge', 4000)
        assert plant.server.registers[REMOTE] == 1 and not plant.server.shown(REMOTE)
        assert plant.release_until_confirmed() <= 25


@pytest.mark.parametrize('restarted', [False, True])
def test_the_next_charge_does_not_wait_until_the_one_before_can_no_longer_be_shown(restarted):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.release()
        plant.advance(5)
        if restarted:
            plant.restart()
        plant.follow(15, 'grid_charge', 4000)
        assert plant.server.registers[REMOTE] == 1


def test_a_charge_takes_a_time_that_was_set_without_an_answer():
    with controlled(solar=0) as plant:
        plant.server.errors[TIMEOUT] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 4000)
        plant.server.errors.clear()
        assert plant.send('grid_charge', 4000) == [(DISCHARGE, [0]), *started(-4000)]


def test_a_device_that_drops_the_power_of_a_charge_at_its_end_is_not_driven_by_something_else():
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        plant.server.shown = lambda register: 60 if register == REMAINING else shown(register)
        plant.run(10, 'grid_charge', 4000)
        plant.server.registers.update({REMOTE: 0, POWER: 0, POWER + 1: 0})
        plant.advance(plugin.LEASE_S)
        assert (REMOTE, [0]) in plant.send(*HOLD)


@pytest.mark.parametrize('present', [0, 1500])
def test_a_charge_put_off_for_a_while_starts_with_a_new_power(present):
    with controlled(solar=0) as plant:
        plant.server.late = 20
        plant.follow(30, 'grid_charge', 4000)
        plant.run(plugin.LEASE_S, *HOLD)
        assert plant.server.registers[REMOTE] == 0
        for register, word in enumerate((0, present), POWER):
            plant.server.set(register, word)
        plant.follow(60, 'grid_charge', 4000)
        assert plant.server.registers[REMOTE] == 1


def test_after_a_lost_answer_a_running_charge_only_gets_its_power_again():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.errors[POWER] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 3000)
        plant.server.errors.clear()
        assert plant.send('grid_charge', 3000) == [power(-3000)]


def test_nothing_shown_from_before_a_charge_does_not_prove_its_end():
    with controlled(solar=0) as plant:
        plant.server.late = 40
        plant.follow(95, 'grid_charge', 4000)
        assert plant.server.registers[REMOTE] == 1 and not plant.server.shown(REMOTE)
        plant.server.errors[REMOTE] = 'ignored'
        assert plant.release_until_confirmed() > 30 and not plant.server.remote


@pytest.mark.parametrize('left,seconds', [
    (60, 115), (59, 115), (30, 115), (3000, 5 + plugin.DOUBT_S), (0, plugin.SETTLE_S)])
def test_a_device_whose_time_is_not_seen_to_fall_is_not_charged(left, seconds):
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        plant.server.shown = lambda register: left if register == REMAINING else shown(register)
        started_at = plant.now[0]
        with pytest.raises(GridChargeUnavailable):
            plant.run(2 * plugin.SETTLE_S, 'grid_charge', 4000)
        # A few answers may be old ones.
        assert plant.now[0] - started_at == seconds and plant.server.registers[REMOTE] == 0
        # If Home Assistant failed during another attempt, it would not end. Without a time shown that is not known.
        plant.advance(plugin.RETRY_S)
        assert plant.driver.grid_charge_available == (not left)


@pytest.mark.parametrize('command', [HOLD, FREE], ids=['limited', 'given back'])
def test_a_charge_the_device_refuses_to_end_is_no_foreign_one_and_ended_later(command):
    with controlled(solar=0) as plant:
        plant.run(100, 'grid_charge', 4000)
        plant.server.refuses = lambda register, words: 4 if register == REMOTE else None
        for _ in range(2):
            assert plant.refused(*command) == 'rejected' and plant.driver.held_settings['remote_mode']
        plant.restart()
        plant.server.refuses = lambda register, words: None
        assert plant.send(*command)[0] == (REMOTE, [0]) and plant.send(*command) == []


def test_a_charge_only_starts_once_the_device_shows_that_it_will_end_soon():
    with controlled(solar=0) as plant:
        plant.server.late = 20
        with pytest.raises(GridChargeUnavailable):  # Waiting does not count as a confirmed charge.
            plant.send('grid_charge', 4000)
        # First how long it lasts, then its power.
        assert not any(register == REMOTE for _, (register, _) in plant.follow(40, 'grid_charge', 4000))
        plant.run(5, 'grid_charge', 4000)
        assert plant.server.battery == 4000


def test_a_device_that_does_not_take_over_how_long_a_charge_lasts_is_not_charged_until_it_does():
    with controlled(solar=0) as plant:
        plant.server.errors[TIMEOUT] = 'ignored'
        plant.follow(plugin.SETTLE_S, 'grid_charge', 4000)
        assert plant.driver.grid_charge_available
        plant.follow(5, 'grid_charge', 4000)
        assert not plant.driver.grid_charge_available and plant.server.registers[REMOTE] == 0
        plant.server.errors.clear()
        plant.advance(plugin.RETRY_S)
        plant.run(10, 'grid_charge', 4000)
        assert plant.server.battery == 4000


@pytest.mark.parametrize('left', [lambda second: 0 if second == 10 else 60, lambda second: 3000 - second],
                         ids=['an empty answer', 'far too long'])
def test_not_every_time_that_falls_proves_that_a_charge_would_end(left):
    with controlled(solar=0) as plant:
        shown, started_at = plant.server.shown, plant.now[0]
        plant.server.shown = lambda register: (
            left(int(plant.now[0] - started_at)) if register == REMAINING else shown(register))
        with pytest.raises(GridChargeUnavailable):
            plant.run(2 * plugin.SETTLE_S, 'grid_charge', 4000)
        plant.advance(plugin.RETRY_S)
        assert not plant.driver.grid_charge_available


@pytest.mark.parametrize('held', [True, False])
def test_every_charge_has_to_prove_anew_that_it_would_end_and_a_long_one_again_and_again(held):
    with controlled(solar=0) as plant:
        plant.run(40, 'grid_charge', 4000)
        if held:
            plant.send(*HOLD)
        shown = plant.server.shown
        plant.server.shown = lambda register: 30 if register == REMAINING else shown(register)
        with pytest.raises(GridChargeUnavailable):
            plant.run(2 * plugin.SETTLE_S, 'grid_charge', 4000)


def test_a_device_that_counts_the_time_down_in_large_steps_is_charged():
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        plant.server.shown = lambda register: (
            -(-shown(register) // 20) * 20 if register == REMAINING else shown(register))
        plant.run(300, 'grid_charge', 4000)
        assert plant.server.battery == 4000


def test_a_device_that_has_counted_the_time_down_before_is_charged_again_later():
    with controlled(solar=0) as plant:
        plant.run(60, 'grid_charge', 4000)
        shown = plant.server.shown
        plant.server.shown = lambda register: 3000 if register == REMAINING else shown(register)
        with pytest.raises(GridChargeUnavailable):
            plant.run(60, 'grid_charge', 4000)
        assert not plant.driver.grid_charge_available
        # Shown a little longer after its end it is no foreign one.
        plant.server.shown = lambda register: {REMOTE: 1, REMAINING: 3000}.get(register) or shown(register)
        plant.run(30, *HOLD)
        plant.server.shown = shown
        plant.advance(plugin.RETRY_S)
        assert plant.driver.grid_charge_available


def test_another_control_during_a_charge_is_noticed_and_left_alone():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({POWER: 0, POWER + 1: 1500, TIMEOUT: 600, REMAINING: 600})
        assert plant.foreign('grid_charge', 3000)
        assert plant.release() == [(DISCHARGE, [500])]
        assert (plant.server.registers[REMOTE], plant.server.registers[TIMEOUT]) == (1, 600)
        # Its time is the one to give back from now on.
        plant.advance(600)
        assert not plant.driver.limits_held
        plant.follow(30, 'grid_charge', 4000)
        plant.release()
        assert plant.server.registers[TIMEOUT] == 600


def test_after_a_restart_too_another_control_is_left_alone_by_the_release():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({POWER: 0, POWER + 1: 1500, TIMEOUT: 600, REMAINING: 600})
        assert plant.foreign('grid_charge', 3000)
        plant.restart()
        assert not any(register == REMOTE for register, _ in plant.release())


def test_after_a_restart_a_remote_control_that_discharges_is_never_an_own_one():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.restart()
        plant.server.registers.update({POWER: 0, POWER + 1: 1500})
        assert plant.refused(*HOLD) == 'forcible_foreign' and plant.server.registers[REMOTE] == 1


def test_a_restart_does_not_make_a_control_that_took_over_an_own_one():
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 4000)
        plant.server.registers.update({POWER: 0, POWER + 1: 1500, REMAINING: 60})
        assert plant.foreign('grid_charge', 3000)
        plant.restart()
        plant.server.registers[REMAINING] = 30
        assert plant.refused(*HOLD) == 'forcible_foreign' and plant.server.registers[REMOTE] == 1


def test_a_device_without_a_time_for_the_remote_control_is_not_charged():
    with controlled(registers={TIMEOUT: 0}, solar=0) as plant:
        for reason in DeviceReadError, GridChargeUnavailable:
            with pytest.raises(reason):
                plant.send('grid_charge', 4000)
            plant.advance(plugin.ZERO_S)
        assert not plant.server.writes and plant.send(*HOLD) == [(DISCHARGE, [0])]


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled(registers={SMART['soc']: 96}, solar=0) as plant:
        plant.server.forced = 0
        plant.run(2 * plugin.START_S, 'grid_charge', 4000)


@pytest.mark.parametrize('name,options', [('H3-10.0-E', {}), ('H3-10.0-Smart', {'grid_charge_supported': False})])
def test_a_planned_charge_is_declined_without_consent_or_on_a_series_without_it(name, options):
    with controlled(name, **options) as plant:
        assert plant.driver.features.grid_charge and not plant.driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 3000)
        assert not plant.server.writes


def test_every_write_is_reported_with_its_unit():
    with controlled(solar=0) as plant:
        reported = []
        plant.driver.write_listener = lambda *item: reported.append(item)
        plant.send('grid_charge', 3000)
        plant.release()
        assert reported == [
            ('remote_timeout', 60), ('max_discharge_current', 0), ('remote_power', -3000), ('remote_mode', 1),
            ('remote_power', -3000), ('remote_mode', 0), ('max_discharge_current', 50), ('remote_timeout', 3660)]


def test_the_write_monitor_knows_how_often_the_power_of_a_charge_is_repeated():
    with controlled(solar=0) as plant:
        plant.run(120, 'grid_charge', 3000)
        reported = []
        plant.driver.write_listener = lambda *item: reported.append(item)
        plant.run(300, 'grid_charge', 3000)
        renewed = plant.driver.write_durability.renewed
        assert reported == [('remote_power', -3000)] * (300 // renewed['remote_power'])


def test_the_device_gets_the_pauses_it_needs():
    client = BATTERY_DRIVERS['foxess_modbus'](None, {'host': 'inverter.local'}).client
    assert (client.pause, client.connect_delay) == (.03, 1)


def test_two_spellings_of_an_address_are_the_same_device():
    keys = {BATTERY_DRIVERS['foxess_modbus'](None, {'host': host}).device_key
            for host in ('Speicher.local', 'speicher.LOCAL')}
    assert keys == {'modbus:speicher.local:502:247'}


# Two inverters as a group

def bounds(server):
    """The lowest and the highest battery power the inverter allows (200 V)."""
    charge, discharge = (min(most, server.registers[register] * 20)
                         for most, register in zip(server.takes, (CHARGE, DISCHARGE)))
    if not server.remote:
        return -discharge, charge
    power_w = server.registers[POWER] << 16 | server.registers[POWER + 1]
    fixed = max(-discharge, min(charge, server.solar - (power_w - (1 << 32) if power_w >> 31 else power_w)))
    return fixed, fixed


@contextmanager
def group():
    with controlled(solar=0, house=0) as plant, foxess('H3-10.0-Smart', solar=0, house=0) as (_, other), \
            storage_pair('foxess_modbus', (plant.server, other), bounds, plant.now) as pair:
        plant.driver.client.close()
        yield pair


# House and PV power in W, each for some control cycles.
WEATHER = ((250, 0), (3000, 0), (5000, 800), (400, 6000), (2500, 1000), (300, 400), (4000, 6000), (5000, 0))


def test_a_group_covers_every_change_of_house_and_sun_as_well_as_without_control():
    with group() as pair:
        assert [pair.cycle(*powers) for powers in WEATHER * 3 for _ in range(4)] == [0] * 96
        assert not pair.writes


def test_a_group_keeps_to_a_planned_discharge_and_goes_on_storing_all_sun():
    with group() as pair:
        for _ in range(3):
            pair.cycle(3000, 0, discharge=1000)
        assert pair.grid == 2000 and pair.powers == [-500, -500]
        # Opened again, a storage does not wait.
        assert pair.cycle(3000, 0) == 0
        pair.now[0] += plugin.CURRENT_PAUSE_S
        for _ in range(3):
            pair.cycle(3000, 0, discharge=1000)
        assert pair.cycle(300, 6000, discharge=1000) == 0
        assert [server.registers[CHARGE] for server in pair.servers] == [500, 500]


@pytest.mark.parametrize('command,stored', [(('block_discharge', 10000), 2700), (('limits', 0, 0), 0)])
def test_a_group_that_holds_its_charge_changes_little_with_the_weather(command, stored):
    with group() as pair:
        for house, solar in WEATHER * 3:
            for _ in range(4):
                pair.cycle(house, solar, *command)
            assert not any(watts < 0 for watts in pair.powers[:1 if stored else 2])
        pair.cycle(300, 3000, *command)
        for _ in range(3):
            pair.cycle(300, 3000, *command)
        assert sum(pair.powers) == stored and len(pair.writes) <= 4


@pytest.mark.parametrize('command', [('block_discharge', 10000), ('grid_charge', 5000, 0)])
def test_a_group_that_has_sun_left_is_blocked_before_the_house_needs_more(command):
    with group() as pair:
        pair.settle(300, 3000)
        for _ in range(4):
            pair.cycle(300, 3000, *command)
        assert [server.registers[DISCHARGE] for server in pair.servers] == [0, 0]


def test_the_last_change_of_a_current_is_not_used_up_for_a_share():
    with group() as pair:
        pair.servers[0].registers[SMART['soc']] = 90
        pair.servers[1].takes = (1000, 5000)
        driver = pair.site.batteries[0][1]
        pair.settle(300, 5300)
        for _ in range(3 * plugin.SHARE_S // 5):
            driver.changes[driver._kind(CHARGE)] = 1, pair.now[0]
            pair.cycle(300, 5300)
        assert not pair.writes


def test_an_inverter_that_takes_the_share_of_another_one_is_limited_to_its_own():
    with group() as pair:
        full, other = pair.servers
        full.registers[SMART['soc']] = 90
        other.takes = (1000, 5000)
        pair.settle(300, 5300)
        for _ in range(plugin.SHARE_S // 5):
            pair.cycle(300, 5300)
        assert not pair.writes and pair.powers == [4000, 1000]
        for _ in range(3):
            pair.cycle(300, 5300)
        assert [register for register, _ in full.writes] == [CHARGE] and not other.writes
        # Much more sun: it is opened again.
        for _ in range(plugin.CURRENT_PAUSE_S // 5 + 1):
            pair.cycle(300, 15000)
        assert full.registers[CHARGE] == 500


@pytest.mark.parametrize('late', [0, 60])
def test_a_group_charges_from_the_grid_without_giving_the_batteries_free_before(late):
    with group() as pair:
        for server in pair.servers:
            server.late = late
        pair.settle(1000, 0)
        for _ in range(60):
            pair.cycle(1000, 0, 'grid_charge', 3000, 0)
            assert all(watts >= 0 for watts in pair.powers)
        assert pair.powers == [1500, 1500]
        assert not any(write == (POWER, [0, 0]) for write in pair.writes)


def test_a_car_goes_on_charging_with_the_support_of_a_group():
    """Sun 1100 W, house 300 W, car 1380 W: two cycles with more than 100 W from the grid stop the car."""
    with group() as pair:
        pair.settle(300, 1100)
        pair.cycle(300, 1100, charge=0, required_discharge_w=580)
        grids = [pair.cycle(house, 1100, charge=0, required_discharge_w=580) for house in (1680, 1900, 1500, 2100) * 5]
        assert max(grids) <= 0
