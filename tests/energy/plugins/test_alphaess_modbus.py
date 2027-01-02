"""AlphaESS storages: register map, commands that expire and the check of their effect over a local emulator."""
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import alphaess_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DEVICE_STATE_REASONS, DeviceReadError, GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.alphaess_modbus import DISPATCH, IDLE, alphaess, driver_for
from helpers.storage_pair import storage_pair
from helpers.common import NOW

START, SOC, POWER, GRID, STRINGS, METER, MAXIMUM = 0x0880, 0x0102, 0x0126, 0x0021, 0x041F, 0x00A1, 0x012C
VOLTAGE, STATE = 0x0100, 0x0440
STOPPED = (START, [0])
UNSET = 0xFFFF


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def order(mode, power, target):
    """The whole dispatch block as one write; ``power`` in W, charging positive."""
    return START, [1, 0, 32000 - power, 0, 32000, mode, target, 0, 120]


class Plant:
    """A driver that may control, its device, and a clock that only moves on demand."""

    def __init__(self, driver, server, now):
        self.driver, self.server, self.now = driver, server, now
        self.value = driver.read({}, NOW)

    def advance(self, seconds):
        self.now[0] += seconds
        self.server.tick(seconds)
        self.value = self.driver.read({}, NOW)

    def send(self, mode, charge=0, discharge=0, **context):
        """One command as control sends it, with the demand of the last reading; returns what was written."""
        self.server.writes.clear()
        grid = watts(self.value).get('grid')
        demand = None if None in (grid, self.value.charge) else grid + self.value.discharge - self.value.charge
        context = {'min_soc': 10, 'max_soc': 100, 'net_demand_w': demand, **context}
        self.driver.apply(BatteryCommand(mode, charge, discharge, **context), {})
        return list(self.server.writes)

    def run(self, seconds, *command, step=5, **context):
        """The same command in every cycle; returns all writes with their time."""
        written = []
        for second in range(0, seconds, step):
            written += [(second, item) for item in self.send(*command, **context)]
            self.advance(step)
        return written

    def refused(self, *command, **context):
        with pytest.raises(ModbusError) as failure:
            self.send(*command, **context)
        return failure.value.reason

    def release_until_confirmed(self):
        """The release in every cycle until it is confirmed, as control sends it; returns how long it took."""
        for seconds in range(0, 2 * plugin.LEASE_S, 5):
            try:
                self.driver.release({})
                return seconds
            except ModbusError as error:
                assert error.reason == 'readback_mismatch' and brief_device_failure(error)
            self.advance(5)

    @contextmanager
    def empty(self):
        """The dispatch block is answered with zeros."""
        shown = self.server.shown
        self.server.shown = lambda register: 0 if register in DISPATCH else shown(register)
        yield
        self.server.shown = shown

    def restart(self, control=True):
        """Home Assistant starts anew; control hands over whether it left the device with a command."""
        held = self.driver.limits_held, self.driver.held_settings
        self.driver.close()
        self.driver = driver_for(self.server, remote_control=control, grid_charge_supported=True)
        self.driver.limits_held, self.driver.held_settings = held
        self.value = self.driver.read({}, NOW)


@contextmanager
def controlled(*args, **options):
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            alphaess(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        plant = Plant(driver, server, now)
        try:
            yield plant
        finally:
            plant.driver.close()


# Reading

@pytest.mark.parametrize('solar,house,charge,discharge,grid', [
    (3000, 500, 2500, 0, 0), (9000, 500, 5000, 0, -3500), (0, 700, 0, 700, 0), (0, 7000, 0, 5000, 2000)])
def test_charging_export_discharging_and_import_have_canonical_signs(solar, house, charge, discharge, grid):
    with alphaess(solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, charge, discharge)
        assert watts(value) == {'solar': solar, 'inverter_ac': solar - charge + discharge, 'grid': grid,
                                'house_total': house}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


def test_all_strings_and_a_pv_meter_count_as_pv():
    with alphaess(solar=0, house=0) as (driver, server):
        for string, power in enumerate((100, 200, 400, 800, 1600, 70000)):
            server.set(STRINGS + 4 * string, power)
        server.set(METER, 3000)
        assert watts(driver.read({}, NOW))['solar'] == 76100


@pytest.mark.parametrize('metered,solar', [(-20, 3000), (-1500, None)])
def test_a_pv_meter_that_counts_the_other_way_round_is_not_taken_for_pv(metered, solar):
    with alphaess() as (driver, server):
        server.set(METER, metered)
        assert watts(driver.read({}, NOW))['solar'] == solar
        assert ('solar' in driver._source_problems) == (solar is None)


@pytest.mark.parametrize('registers,missing', [
    ({0x0100: 0}, {'battery_soc', 'battery_charge', 'battery_discharge', 'inverter_ac', 'house_total'}),
    ({0x0100: UNSET}, {'battery_soc', 'battery_charge', 'battery_discharge', 'inverter_ac', 'house_total'}),
    ({SOC: UNSET}, {'battery_soc'}), ({SOC: 1001}, {'battery_soc'})])
def test_a_missing_battery_or_state_of_charge_is_unknown_and_named(registers, missing):
    with alphaess(registers) as (driver, _):
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_strings_marked_as_not_available_are_left_out_and_zero_at_night_is_a_value():
    with alphaess(solar=0, house=0) as (driver, server):
        assert watts(driver.read({}, NOW))['solar'] == 0
        for string in range(1, 6):
            server.set(STRINGS + 4 * string, 0xFFFFFFFF)
        assert watts(driver.read({}, NOW))['solar'] == 0
        server.set(STRINGS, 0xFFFFFFFF)
        assert watts(driver.read({}, NOW))['solar'] is None


def test_a_storage_without_the_blocks_of_the_meters_is_still_read():
    with alphaess() as (driver, server):
        server.errors.update({GRID: 2, METER: 2})
        for _ in range(2):
            value = driver.read({}, NOW)
            assert value.soc == 50
            assert watts(value) == {'solar': 3000, 'inverter_ac': 500, 'grid': None, 'house_total': None}
        assert sum(1 for _, register, _ in server.requests if register == GRID) == 1
        assert driver._source_problems['grid']['reason'] == 'not_reported'


@pytest.mark.parametrize('sign', [1, -1])
def test_a_grid_power_that_moves_against_the_battery_is_not_used(sign):
    with controlled(solar=0, house=300) as plant:
        plant.server.grid_sign = sign
        for step in range(plugin.SIGN_PROOF):
            assert watts(plant.value)['grid'] is not None
            plant.send('grid_charge', 1000 + 1000 * (step % 2))
            plant.advance(5)
        assert watts(plant.value)['grid'] == (1300 if sign > 0 else None)
        assert ('grid' in plant.driver._source_problems) == (sign < 0)


def test_load_changes_the_battery_follows_do_not_make_the_sign_look_wrong():
    with controlled(solar=0, house=300) as plant:
        for step in range(20):
            # The load jumps and the battery has covered half of it at the time of the reading, then all of it.
            plant.server.house = 3000 if step % 2 else 300
            plant.server.forced = -1650
            plant.advance(5)
            plant.server.forced = None
            plant.advance(5)
            assert watts(plant.value)['grid'] is not None


def test_the_grid_meter_can_be_left_to_another_device():
    with alphaess(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('registers,errors', [({0x0743: 0x3132}, {}), ({0x0743: 0}, {}), ({}, {0x0743: 2})],
                         ids=['another serial number', 'empty', 'register map of 2020'])
def test_another_device_or_register_map_is_refused_before_anything_else_is_read(registers, errors):
    with alphaess(registers) as (driver, server):
        server.errors.update(errors)
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and len(server.requests) == 1


def test_requests_keep_the_pause_the_maker_asks_for():
    with alphaess(pause=None) as (driver, server):
        driver.read({}, NOW)
        assert min(later - earlier for earlier, later in zip(server.times, server.times[1:])) > .1


# Setup

@pytest.mark.parametrize('registers,solar,house,expected', [
    ({}, 3000, 500, (10000, True, None)), ({}, 0, 9000, (10000, None, True)), ({0x0119: 0}, 0, 0, (None, None, None)),
    ({0x0119: UNSET}, 0, 0, (None, None, None))])
def test_the_setup_takes_the_size_but_no_powers_of_the_moment(registers, solar, house, expected):
    with alphaess(registers, solar=solar, house=house) as (driver, server):
        capacity, hybrid, grid = expected
        assert driver.nameplate() == BatteryNameplate(capacity, None, None, hybrid=hybrid, grid_meter=grid)
        assert not server.writes and not driver.client.connected


def test_the_setup_offers_no_meter_that_the_user_has_switched_off():
    with alphaess(solar=0, grid_meter_enabled=False, house=9000) as (driver, _):
        assert driver.nameplate().grid_meter is None


def test_a_pv_meter_alone_does_not_make_the_storage_a_hybrid_inverter():
    with alphaess(solar=0) as (driver, server):
        server.set(METER, 3000)
        assert driver.nameplate().hybrid is None


# Control

def test_without_consent_nothing_is_written():
    with alphaess() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(BatteryCommand('block_discharge', 5000), {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('command,context,written,battery', [
    # PV 3000 W, house 500 W: 2500 W are left.
    (('block_discharge', 5000, 5000), {}, order(1, 5000, 0), 2500), (('limits', 2000, 0), {}, order(1, 2000, 0), 2000),
    (('limits', 0, 0), {}, order(2, 0, 125), 0), (('block_discharge', 0), {}, order(2, 0, 125), 0),
    (('grid_charge', 4000), {}, order(2, 4000, 250), 4000), (('limits', 0, 5000), {}, order(2, 0, 125), 0),
    # Limited or not, PV is charged in the mode that takes nothing from the grid.
    (('limits', 1000, 5000), {}, order(1, 1000, 0), 1000), (('limits', 5000, 1000), {}, order(1, 5000, 0), 2500),
    # Without the demand of the house the battery rests.
    (('limits', 5000, 1000), {'net_demand_w': None}, order(2, 0, 125), 0),
    # More than the block can hold is cut.
    (('grid_charge', 60000), {}, order(2, 32000, 250), 5000)])
def test_a_command_is_one_block_that_expires(command, context, written, battery):
    with controlled() as plant:
        assert plant.send(*command, **context) == [written]
        plant.advance(5)
        assert plant.value.charge == battery


@pytest.mark.parametrize('command,context,power,target', [
    (('limits', 5000, 1000), {}, -1000, 25), (('limits', 0, 5000), {'min_soc': 12.3}, -1700, 31),
    (('limits', 0, 5000), {'min_soc': None}, -1700, 0)])
def test_a_limited_discharge_covers_the_house_and_ends_at_the_lowest_state_of_charge(command, context, power, target):
    with controlled(solar=0, house=1700) as plant:
        assert plant.send(*command, **context) == [order(2, power, target)]


def test_a_limited_battery_follows_the_demand_of_the_house():
    with controlled(solar=0, house=1700) as plant:
        assert plant.driver.uses_dispatch_context  # Control sends the demand only then.
        for solar, house, battery in ((0, 1700, -1700), (0, 4000, -3000), (2500, 500, 1000), (0, 0, 0)):
            plant.server.solar, plant.server.house = solar, house
            plant.advance(5)
            plant.send('limits', 1000, 3000)
            plant.advance(5)
            assert plant.server.battery == battery


def test_limited_charging_takes_nothing_from_the_grid_when_the_sun_goes():
    with controlled(solar=3000, house=500) as plant:
        plant.send('limits', 2000, 1000)
        plant.advance(5)
        assert plant.server.battery == 2000
        plant.server.solar = 0
        plant.server.balance()
        assert plant.server.battery == 0


def test_around_0_w_the_storage_does_not_change_its_mode_in_every_cycle():
    with controlled(solar=1000, house=900) as plant:
        for house, written in ((900, [order(1, 5000, 0)]), (1050, []), (990, []), (1200, [order(2, -200, 25)]),
                               (1050, [order(2, -50, 25)]), (900, [order(1, 5000, 0)])):
            plant.server.house = house
            plant.advance(5)
            assert plant.send('limits', 5000, 1000) == written


def test_small_changes_wait_for_the_renewal_and_unchanged_commands_are_sent_every_30_seconds():
    with controlled(solar=0, house=1000) as plant:
        assert plant.send('limits', 0, 3000) == [order(2, -1000, 25)]
        plant.server.house = 1099
        plant.advance(5)
        assert plant.send('limits', 0, 3000) == []
        plant.advance(plugin.RENEW_S - 5)
        assert plant.send('limits', 0, 3000) == [order(2, -1099, 25)]
        plant.server.house = 1199
        plant.advance(5)
        assert plant.send('limits', 0, 3000) == [order(2, -1199, 25)]
        assert [second for second, _ in plant.run(95, 'limits', 0, 3000)] == [30, 60, 90]


@pytest.mark.parametrize('load,power', [(80, -80), (0, 80)])
def test_a_block_counts_at_once_however_little_the_battery_does(load, power):
    with controlled(solar=0, house=load) as plant:
        assert plant.send(*(('limits', 0, 3000) if load else ('grid_charge', 80))) == [
            order(2, power, 25 if load else 250)]
        plant.advance(5)
        assert plant.send('limits', 0, 0) == [order(2, 0, 125)] and plant.server.battery == 0
        # Resting it stays as it is, also when the state of charge changes a little.
        plant.server.registers[SOC] += 10
        plant.advance(5)
        assert plant.send('limits', 0, 0) == []


def test_charging_from_the_grid_ends_at_the_highest_state_of_charge():
    with controlled({SOC: 700}, solar=0) as plant:
        assert plant.send('grid_charge', 4000, max_soc=80.3) == [order(2, 4000, 200)]
        plant.advance(5)
        # Another one counts at once.
        assert plant.send('grid_charge', 4000, max_soc=70) == [order(2, 4000, 175)]
        # The storage stops there on its own, and that is no failure.
        assert plant.run(2 * plugin.START_S, 'grid_charge', 4000, max_soc=70) and plant.server.battery == 0


def test_the_storage_regulates_itself_while_both_limits_are_open():
    with controlled(solar=0, house=1000) as plant:
        assert plant.run(60, 'limits', 5000, 5000) == [] and plant.value.discharge == 1000
        plant.run(10, 'block_discharge', 5000)
        assert plant.value.discharge == 0
        assert plant.send('limits', 5000, 5000) == [STOPPED] and plant.server.dispatch == IDLE
        # What the battery allows at the moment counts, not what it could do.
        plant.server.registers.update({MAXIMUM: 0, MAXIMUM + 1: 4000})
        plant.advance(5)
        assert plant.send('limits', 3000, 4000) == []
        # But a charge that is not wanted stays blocked while the battery takes none anyway.
        assert plant.send('limits', 0, 4000) == [order(2, -1000, 25)]
        plant.server.registers[MAXIMUM] = UNSET
        plant.advance(5)
        plant.send('limits', 5000, 5000)
        assert plant.server.dispatch[0] == 1


def test_another_kind_of_command_is_sent_at_once_even_at_the_same_power():
    with controlled(solar=0) as plant:
        for command, written in (('block_discharge', order(1, 3000, 0)), ('grid_charge', order(2, 3000, 250))):
            assert plant.send(command, 3000) == [written]
            plant.advance(5)


def test_the_storage_ends_a_command_itself_without_home_assistant():
    with controlled(solar=0, house=1000) as plant:
        plant.send('block_discharge', 5000)
        plant.advance(plugin.LEASE_S - 1)
        assert plant.value.discharge == 0
        plant.advance(1)
        assert plant.value.discharge == 1000 and plant.server.dispatch == IDLE
        assert plant.send('block_discharge', 5000) == [order(1, 5000, 0)]


def test_the_release_ends_the_command_once_and_the_next_command_is_sent_again():
    with controlled() as plant:
        for _ in range(2):
            assert plant.send('grid_charge', 4000) == [order(2, 4000, 250)]
            for _ in range(2):
                plant.driver.release({})
            assert plant.server.writes == [order(2, 4000, 250), STOPPED]


@pytest.mark.parametrize('ignored,seconds', [(5, 30), (10**6, 105)])
def test_the_release_goes_on_until_the_command_has_really_ended(ignored, seconds):
    with controlled(solar=0) as plant:
        plant.run(15, 'grid_charge', 4000)
        plant.server.errors[START] = 'ignored'
        for _ in range(0, ignored, 5):
            if plant.server.battery < 4000:
                break
            with pytest.raises(ModbusError) as failure:
                plant.driver.release({})
            assert failure.value.reason == 'readback_mismatch'
            plant.advance(5)
            seconds -= 5
        plant.server.errors.clear()
        assert plant.release_until_confirmed() == seconds and plant.server.battery == -500
        plant.server.requests.clear()
        plant.driver.release({})
        assert not plant.server.requests


def test_nothing_shown_from_before_a_command_does_not_prove_its_end():
    with controlled(solar=0) as plant:
        plant.server.late = 40
        plant.run(20, 'grid_charge', 4000)
        plant.server.errors[START] = 'ignored'
        assert plant.release_until_confirmed() == plugin.LEASE_S - 20 and plant.server.dispatch == IDLE


@pytest.mark.parametrize('seconds', [40, 150])
def test_an_end_shown_from_before_the_same_command_does_not_prove_its_end(seconds):
    with controlled(solar=0) as plant:
        plant.run(300, 'limits', 5000, 5000)
        plant.server.late = 100
        plant.run(seconds, 'grid_charge', 4000)
        plant.run(40, 'limits', 5000, 5000)
        plant.run(80, 'grid_charge', 4000)
        plant.server.errors[START] = 'ignored'
        assert plant.release_until_confirmed() == plugin.LEASE_S - 20 and plant.server.dispatch == IDLE


def test_an_end_that_was_lost_before_the_same_command_does_not_prove_its_end():
    with controlled(solar=0) as plant:
        plant.run(60, 'grid_charge', 4000)
        plant.server.late = 10
        plant.server.errors[START] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('limits', 5000, 5000)
        plant.server.errors.clear()
        plant.advance(5)
        plant.send('grid_charge', 4000)
        plant.advance(5)
        plant.server.errors[START] = 'ignored'
        assert plant.release_until_confirmed() == plugin.LEASE_S - 5 and plant.server.dispatch == IDLE


def test_a_command_whose_end_the_device_has_ignored_may_be_shown_as_long_as_it_goes_on():
    with controlled(solar=0) as plant:
        plant.server.late = plugin.DISPLAY_S
        plant.run(10, 'grid_charge', 4000)
        plant.server.errors[START] = 'ignored'
        plant.release_until_confirmed()
        plant.server.errors.clear()
        plant.run(2 * plugin.DISPLAY_S, 'limits', 5000, 5000)


def test_a_command_without_an_answer_may_be_shown_as_long_as_it_goes_on_too():
    with controlled(solar=0) as plant:
        plant.server.late = plugin.DISPLAY_S
        plant.run(10, 'block_discharge', 5000)
        plant.server.errors[START] = 'lost'
        for _ in range(0, plugin.LEASE_S - 20, 5):
            with pytest.raises(ModbusError):
                plant.send('grid_charge', 4000)
            plant.advance(5)
        plant.server.errors[START] = 'ignored'
        plant.release_until_confirmed()
        plant.server.errors.clear()
        plant.run(2 * plugin.DISPLAY_S, 'limits', 5000, 5000)


@pytest.mark.parametrize('command', [('grid_charge', 4000), ('limits', 0, 0)])
def test_the_release_never_ends_the_command_of_a_storage_that_has_just_taken_the_address(command):
    running = [1, 0, 28000, 0, 32000, 2, 250, 0, 120]
    with controlled(solar=0) as plant:
        plant.run(10, *command)
        plant.server.registers[0x0745] = 0x3939
        plant.server.command(running)
        plant.server.writes.clear()
        plant.driver.release({})
        assert not plant.server.writes and plant.server.dispatch == running and not plant.driver.limits_held
        plant.server.requests.clear()
        plant.driver.release({})
        assert not plant.server.requests


def test_a_storage_that_has_just_taken_the_address_is_looked_at_before_its_first_command():
    with controlled(solar=0) as plant:
        plant.server.registers.update({0x0745: 0x3939, STATE: 4})
        assert plant.refused('grid_charge', 4000) == 'storage_fault' and not plant.driver.limits_held
        plant.server.registers[STATE] = 1
        plant.advance(5)
        plant.send('grid_charge', 4000)
        plant.restart()
        assert plant.send('limits', 5000, 5000) == [STOPPED]


def test_after_a_short_visit_of_another_control_the_same_command_is_sent_again():
    with controlled() as plant:
        plant.send('block_discharge', 5000)
        plant.server.command([1, 0, 27000, 0, 32000, 2, 250, 0, 120])
        plant.driver.release({})
        plant.server.command(IDLE)
        assert plant.send('block_discharge', 5000) == [order(1, 5000, 0)]


@pytest.mark.parametrize('control', [True, False])
def test_the_release_ends_a_command_from_before_a_restart_even_if_control_is_off_now(control):
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 5000)
        plant.restart(control)
        plant.driver.release({})
        assert plant.server.writes[-1] == STOPPED


def test_a_device_without_a_command_of_this_plugin_is_not_even_asked_for_a_release():
    with controlled(solar=0) as plant:
        plant.server.requests.clear()
        plant.driver.release({})
        assert not plant.server.requests
        plant.send('grid_charge', 5000)
        plant.driver.release({})
        plant.server.requests.clear()
        plant.driver.release({})
        assert not plant.server.requests


@pytest.mark.parametrize('held,age,lease,writes', [
    (True, 0, None, 1), (True, 0, 120, 1), (True, 0, 1800, 1), (True, plugin.LEFTOVER_S, None, 1),
    (None, 0, None, 1), (None, plugin.LEFTOVER_S, None, 0)])
def test_after_a_restart_only_the_first_release_needs_the_device(held, age, lease, writes):
    with controlled(solar=0) as plant:
        if lease:
            plant.server.command([1, 0, 27000, 0, 32000, 2, 250, 0, lease])
        plant.restart()
        plant.driver.limits_held = held
        plant.now[0] += age
        plant.driver.release({})
        assert len(plant.server.writes) == writes
        plant.server.requests.clear()
        plant.driver.release({})
        assert not plant.server.requests


def test_the_mark_stays_as_long_as_a_command_is_repeated():
    with controlled(solar=0) as plant:
        for _ in range(plugin.LEFTOVER_S // 5 + 12):
            plant.send('grid_charge', 4000)
            plant.advance(5)
            assert plant.driver.limits_held


def test_the_mark_of_a_command_goes_once_nothing_of_it_can_be_shown_any_more():
    with controlled() as plant:
        marks = []
        plant.driver.held_listener = lambda held, settings: marks.append((held, list(plant.server.writes)))
        plant.run(60, 'limits', 5000, 5000)
        assert not marks
        plant.run(60, 'block_discharge', 5000)
        assert marks == [(True, [])]
        plant.run(plugin.LEFTOVER_S - 5, 'limits', 5000, 5000)
        assert plant.driver.limits_held
        plant.advance(5)
        assert not plant.driver.limits_held


def test_the_release_leaves_another_storage_at_the_same_address_alone():
    running = [1, 0, 27000, 0, 32000, 2, 250, 0, 120]
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 5000)
        plant.server.registers[0x0745] = 0x3939
        plant.server.command(running)
        plant.server.writes.clear()
        plant.restart()
        plant.driver.release({})
        assert not plant.server.writes and plant.server.dispatch == running and not plant.driver.limits_held


def test_an_empty_answer_does_not_make_room_for_the_release_over_another_control():
    foreign = [1, 0, 28000, 0, 32000, 2, 250, 0, 120]
    with controlled(solar=0) as plant:
        plant.run(10, 'block_discharge', 5000)
        plant.server.command(foreign)
        assert plant.refused('block_discharge', 5000) == 'forcible_foreign'
        with plant.empty(), pytest.raises(DeviceReadError):
            plant.driver.release({})
        plant.driver.release({})
        assert not plant.server.writes and plant.server.dispatch == foreign


def test_an_own_command_is_ended_without_an_answer_too_but_that_is_no_proof():
    with controlled(solar=0) as plant:
        plant.run(10, 'grid_charge', 4000)
        plant.server.writes.clear()
        with plant.empty():
            assert plant.send('grid_charge', 4000) == []
            with pytest.raises(ModbusError) as failure:
                plant.driver.release({})
            assert failure.value.reason == 'readback_mismatch' and plant.server.writes == [STOPPED]
        plant.driver.release({})
        assert plant.server.writes == [STOPPED]


def test_a_power_the_device_has_refused_is_not_an_own_one():
    with controlled(solar=0) as plant:
        plant.run(10, 'block_discharge', 5000)
        plant.server.refuses = lambda register, words: 4 if words[2:3] == [27000] else None
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 5000)
        plant.server.command([1, 0, 27000, 0, 32000, 2, 250, 0, 120])
        assert plant.refused('block_discharge', 5000) == 'forcible_foreign'


@pytest.mark.parametrize('ended,seconds,foreign', [
    (False, plugin.LEASE_S + 10, False), (False, 10 * plugin.LEFTOVER_S, False),
    (True, 10, True), (True, plugin.LEFTOVER_S + 10, True)])
def test_the_same_command_is_a_foreign_one_only_once_the_device_has_shown_the_end_of_the_own_one(
        ended, seconds, foreign):
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.advance(5)
        if ended:
            plant.release_until_confirmed()
        plant.advance(seconds)
        plant.server.writes.clear()
        plant.server.command([1, 0, 28000, 0, 32000, 2, 250, 0, 120])
        if foreign:
            assert plant.refused('limits', 5000, 5000) == 'forcible_foreign'
        else:
            assert plant.send('limits', 5000, 5000) == [STOPPED]


def test_a_command_the_device_refuses_to_end_still_counts_as_an_own_one_after_a_restart():
    with controlled(solar=0) as plant:
        plant.run(300, 'grid_charge', 4000)
        plant.server.refuses = lambda register, words: 4
        assert plant.refused('grid_charge', 2500) == 'rejected'
        plant.server.refuses = lambda register, words: None
        plant.advance(5)
        plant.restart()
        assert plant.send('limits', 5000, 5000) == [STOPPED]


def test_what_the_battery_did_before_the_first_command_is_not_held_against_it():
    with controlled(solar=0) as plant:
        plant.server.late = 60
        plant.send('grid_charge', 4000)
        plant.restart()
        plant.driver.seen = (None, None)  # Not read yet.
        plant.send('limits', 0, 5000)
        plant.driver.seen = (4000, 50)  # Measured late.
        plant.send('limits', 0, 5000)


@pytest.mark.parametrize('held,age,lease,ours', [
    (True, 5, 120, True), (None, 5, 120, True), (False, 5, 120, False), (True, 5, 1800, True), (None, 5, 1800, False),
    (True, plugin.LEFTOVER_S, 120, True), (None, plugin.LEFTOVER_S, 120, False)])
def test_after_a_restart_a_command_counts_as_an_own_one_if_the_mark_tells_of_it(held, age, lease, ours):
    foreign = [1, 0, 27000, 0, 32000, 2, 250, 0, lease]
    with controlled(solar=0) as plant:
        plant.driver.limits_held = held
        plant.now[0] += age
        plant.server.command(foreign)
        if ours:
            assert plant.send('limits', 5000, 5000) == [STOPPED]
        else:
            for command in (('limits', 5000, 5000), ('block_discharge', 5000), ('grid_charge', 3000)):
                assert plant.refused(*command) == 'forcible_foreign'
            plant.driver.release({})
            assert plant.server.writes == [] and plant.server.dispatch == foreign


@pytest.mark.parametrize('command', [('block_discharge', 5000), ('limits', 5000, 5000)])
def test_another_control_is_noticed_later_and_its_command_is_left_alone(command):
    foreign = [1, 0, 27000, 0, 32000, 2, 250, 0, 120]
    with controlled(solar=0) as plant:
        # An earlier command of this plugin looked the same.
        plant.send('grid_charge', 5000)
        plant.run(10, *command)
        plant.server.command(foreign)
        plant.advance(plugin.RENEW_S)
        assert plant.refused(*command) == 'forcible_foreign'
        plant.driver.release({})
        assert plant.server.writes == []


@pytest.mark.parametrize('command', [('grid_charge', 4000), ('block_discharge', 5000), ('limits', 5000, 5000)])
def test_an_empty_answer_is_no_permission_to_take_over_the_battery(command):
    foreign = [1, 0, 28000, 0, 32000, 2, 250, 0, 1800]
    with controlled(solar=0) as plant:
        plant.server.command(foreign)
        with plant.empty(), pytest.raises(DeviceReadError):
            plant.send(*command)
        assert plant.refused(*command) == 'forcible_foreign'
        assert not plant.server.writes and plant.server.dispatch == foreign


@pytest.mark.parametrize('command', [('grid_charge', 4000), ('limits', 5000, 5000), None],
                         ids=['same', 'free', 'release'])
def test_an_own_command_is_renewed_or_ended_although_something_else_has_made_it_longer(command):
    with controlled(solar=0) as plant:
        plant.run(60, 'grid_charge', 4000)
        plant.server.command([1, 0, 28000, 0, 32000, 2, 250, 0, 1800])
        if command:
            plant.run(plugin.RENEW_S + 5, *command)
        else:
            plant.driver.release({})
        assert plant.server.dispatch[-1] <= plugin.LEASE_S


def test_a_storage_without_the_dispatch_block_is_read_but_not_commanded():
    with controlled() as plant:
        plant.server.errors[START] = 2
        assert plant.refused('block_discharge', 5000) == 'remote_block_unreadable'
        assert plant.value.soc == 50 and not plant.server.writes


@pytest.mark.parametrize('fault', ['lost', 'dropped'])
def test_an_unanswered_command_is_sent_again_and_never_taken_for_a_foreign_one(fault):
    with controlled(solar=0, house=1000) as plant:
        plant.send('limits', 0, 3000)
        plant.server.errors[START] = fault
        for house in (2000, 3000):
            plant.server.house = house
            plant.advance(5)
            with pytest.raises(OSError) as failure:
                plant.send('limits', 0, 3000)
            assert brief_device_failure(failure.value)
        plant.server.errors.clear()
        assert plant.send('limits', 0, 3000) == [order(2, -3000, 25)]
        plant.server.errors[START] = fault
        with pytest.raises(OSError):
            plant.send('limits', 5000, 5000)
        plant.server.errors.clear()
        # Whether the command has ended is not known, so the same one is sent again.
        assert plant.send('limits', 0, 3000) == [order(2, -3000, 25)]
        plant.release_until_confirmed()
        assert plant.server.dispatch == IDLE


# Devices that answer late, with zeros, or not as asked

@pytest.mark.parametrize('late', [8, 60, 300, 10**6])
def test_a_command_the_device_shows_late_is_never_taken_for_a_foreign_one(late):
    with controlled(solar=0, house=1000) as plant:
        plant.server.late = late
        for house in (1000, 2000, 1500):
            plant.server.house = house
            plant.run(20, 'limits', 0, 3000)
        # The release is sent at once, but only confirmed when the end is shown or the command has expired.
        plant.server.writes.clear()
        with pytest.raises(ModbusError):
            plant.driver.release({})
        assert plant.server.writes == [STOPPED] and plant.server.dispatch == IDLE
        assert plant.release_until_confirmed() == min(-(-late // 5) * 5, plugin.LEASE_S - 15)
        for command in (('limits', 5000, 5000), ('block_discharge', 5000), ('limits', 5000, 5000)):
            plant.run(200, *command)
        assert plant.server.dispatch == IDLE


def test_commands_that_change_in_every_short_cycle_may_be_shown_5_minutes_late():
    with controlled(solar=0) as plant:
        plant.server.late = plugin.DISPLAY_S - 3
        for step in range(250):
            assert plant.send('grid_charge', 4000 - 10 * step)
            plant.advance(2.6)


@pytest.mark.parametrize('commanded', [True, False])
@pytest.mark.parametrize('late', [60, 300])
def test_commands_from_before_a_restart_shown_one_after_the_other_are_own_ones(late, commanded):
    with controlled(solar=0) as plant:
        plant.server.late = late
        for power in (3000, 4000, 5000, 2000):
            plant.run(20, 'grid_charge', power)
        plant.restart()
        if commanded:
            plant.run(late + 40, 'grid_charge', 4000)
        plant.server.writes.clear()
        assert plant.release_until_confirmed() // plugin.RENEW_S >= len(plant.server.writes) - 1
        assert plant.server.dispatch == IDLE


def test_the_end_of_a_command_from_before_a_restart_has_to_be_shown_as_well():
    with controlled(solar=0) as plant:
        plant.run(15, 'grid_charge', 4000)
        plant.restart()
        plant.server.errors[START] = 'ignored'
        assert plant.release_until_confirmed() == plugin.LEASE_S - 15 and plant.server.dispatch == IDLE


@pytest.mark.parametrize('display', [None, IDLE, [0] * 9], ids=['the command', 'nothing', 'zeros'])
def test_after_a_restart_a_command_counts_as_running_until_its_end_is_acknowledged(display):
    with controlled(solar=0) as plant:
        plant.server.counts = False
        plant.run(15, 'grid_charge', 4000)
        shown = plant.server.shown
        if display:
            plant.server.shown = lambda register: display[register - START] if register in DISPATCH else shown(register)
        plant.restart()
        for fault in 'dropped', None:
            plant.advance(2 * plugin.LEFTOVER_S)
            assert plant.server.battery == 4000
            plant.server.errors[START] = fault
            if display == [0] * 9 and fault:
                with pytest.raises(DeviceReadError):
                    plant.driver.release({})
                plant.advance(plugin.ZERO_S)
            with pytest.raises(ModbusError) if fault else nullcontext():
                plant.driver.release({})
        assert plant.server.writes[-1] == STOPPED and plant.server.battery == -500
        plant.server.requests.clear()
        plant.driver.release({})
        assert not plant.server.requests and plant.driver.limits_held
        plant.advance(plugin.LEFTOVER_S)
        assert not plant.driver.limits_held


def test_a_storage_whose_dispatch_block_holds_only_zeros_without_a_command_is_controlled_after_a_while():
    with controlled(solar=0) as plant:
        shown = plant.server.shown
        plant.server.shown = lambda register: (
            0 if register in DISPATCH and not plant.server.dispatch[0] else shown(register))
        with pytest.raises(DeviceReadError):
            plant.send('grid_charge', 4000)
        plant.advance(plugin.ZERO_S)
        assert plant.send('grid_charge', 4000) == [order(2, 4000, 250)]
        plant.advance(5)
        for reason in 'readback_mismatch', *['invalid_response'] * (plugin.ZERO_S // 5 - 1):
            with pytest.raises(DeviceReadError if reason == 'invalid_response' else ModbusError) as failure:
                plant.driver.release({})
            assert failure.value.reason == reason and plant.server.dispatch == IDLE
            plant.advance(5)
        plant.driver.release({})


def test_after_a_restart_the_power_of_the_last_command_may_go_on_for_a_moment_whatever_the_block_shows():
    with controlled(solar=0) as plant:
        plant.run(30, 'limits', 0, 0)
        plant.server.late = 60
        plant.run(30, 'grid_charge', 2500)
        # The block still shows the pause from before that charge.
        plant.server.forced = 2500
        plant.restart()
        plant.run(30, 'limits', 0, 0)
        plant.server.forced = None
        plant.run(2 * plugin.SETTLE_S, 'limits', 0, 0)
        assert plant.server.battery == 0


def test_a_time_left_in_a_block_that_is_switched_off_is_no_command():
    with controlled(solar=0) as plant:
        plant.server.command([0, 0, 28000, 0, 32000, 2, 250, 0, 1800])
        assert plant.send('grid_charge', 4000)


def test_charging_from_the_grid_with_a_full_discharge_limit_is_the_same_command():
    with controlled(solar=0) as plant:
        assert plant.send('grid_charge', 3000, 5000)
        assert plant.server.dispatch == [1, 0, 29000, 0, 32000, 2, 250, 0, 120]
        plant.driver.release({})
        assert plant.server.dispatch == IDLE


def test_a_missing_reading_does_not_hide_that_the_battery_does_not_follow():
    with controlled(solar=0) as plant:
        plant.server.forced = 0
        plant.run(plugin.START_S - 60, 'grid_charge', 4000)
        plant.driver.seen = None, None
        plant.send('grid_charge', 4000)
        with pytest.raises(GridChargeUnavailable):
            plant.run(70, 'grid_charge', 4000)


def test_less_from_the_grid_is_commanded_at_once_and_more_only_when_it_is_worth_it():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 3000)
        for power, written in ((2990, True), (3080, False), (3090, True)):
            assert bool(plant.send('grid_charge', power)) == written


@pytest.mark.parametrize('step', [3, 11])
def test_a_command_goes_on_whether_the_control_comes_by_often_or_seldom(step):
    with controlled(solar=0) as plant:
        for _ in range(0, 600, step):
            plant.send('grid_charge', 4000)
            plant.advance(step)
            assert plant.server.battery == 4000 and plant.server.dispatch[-1] > plugin.LEASE_S / 2


@pytest.mark.parametrize('command', [('block_discharge', 5000), ('grid_charge', 4000), ('limits', 5000, 5000)])
def test_a_fault_of_the_storage_pauses_the_control_but_not_the_release(command):
    with controlled(solar=0) as plant:
        plant.run(10, 'grid_charge', 4000)
        for state in (4, 0):  # A 0 may be an empty answer.
            plant.server.registers[STATE] = state
            plant.advance(5)
            plant.server.writes.clear()
            with pytest.raises(ModbusError) as failure:
                plant.send(*command)
            assert failure.value.reason == 'storage_fault' and pauses_control(failure.value)
            assert not plant.server.writes
        plant.driver.release({})
        assert plant.server.writes == [STOPPED]
        plant.server.registers[STATE] = 1
        plant.advance(5)
        assert plant.send('grid_charge', 4000)


def test_the_fault_of_a_storage_does_not_count_for_the_next_one_at_its_address():
    with controlled({STATE: 4}, solar=0) as plant:
        assert plant.refused('grid_charge', 4000) == 'storage_fault'
        plant.server.registers.update({STATE: 0, 0x0745: 0x3939})
        plant.driver.client.close()
        plant.advance(modbus_device.IDENTITY_RECHECK_S)
        assert plant.send('grid_charge', 4000)


@pytest.mark.parametrize('read', [True, False])
def test_a_fault_is_noticed_before_a_command_even_if_no_reading_has_succeeded(read):
    with controlled(solar=0) as plant:
        plant.server.registers[STATE] = 4
        if read:
            plant.server.errors[STATE] = 6
            with pytest.raises(ModbusError):
                plant.advance(5)
            plant.server.errors.clear()
        else:
            plant.driver.seen = None, None
        assert plant.refused('grid_charge', 4000) == 'storage_fault' and not plant.server.writes


def test_a_command_does_not_rely_on_an_earlier_reading():
    with controlled(solar=0) as plant:
        plant.server.errors[VOLTAGE] = 6
        with pytest.raises(ModbusError):
            plant.advance(5)
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 4000)
        assert not plant.server.writes


def test_a_storage_that_does_not_report_its_state_is_controlled_all_the_same():
    with controlled(solar=0) as plant:
        plant.server.errors[STATE] = 2
        plant.advance(5)
        assert plant.send('grid_charge', 4000)


@pytest.mark.parametrize('register', [0x0743, STATE, 0x0100, GRID, START])
def test_a_block_the_device_fails_to_read_for_a_moment_is_no_refusal(register):
    with controlled(solar=0) as plant:
        plant.server.errors[register] = 4
        with pytest.raises(DeviceReadError) as failure:
            plant.driver.read({}, NOW)
            plant.send('grid_charge', 4000)
        assert failure.value.reason == 'invalid_response' and not plant.server.writes
        plant.server.errors.clear()
        plant.advance(5)
        assert plant.send('grid_charge', 4000)


@pytest.mark.parametrize('register,missing', [(VOLTAGE, 0), (VOLTAGE, UNSET), (POWER, 0x8000)])
def test_nothing_is_commanded_while_the_battery_power_is_unknown(register, missing):
    with controlled(solar=0) as plant:
        present = plant.server.registers[register]
        plant.server.registers[register] = missing
        assert plant.driver.read({}, NOW).charge is None
        with pytest.raises(DeviceReadError):
            plant.send('grid_charge', 4000)
        assert not plant.server.writes
        plant.server.registers[register] = present
        assert plant.send('grid_charge', 4000)


def test_right_after_a_restart_another_way_to_command_is_noticed_at_once():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.restart()
        plant.server.command([1, 0, 28000, 0, 32000, 3, 250, 0, 60])
        assert plant.refused('limits', 5000, 5000) == 'forcible_foreign'


def test_an_older_command_like_a_later_one_does_not_hide_those_in_between():
    with controlled(solar=0) as plant:
        plant.server.late = 60
        plant.run(20, 'grid_charge', 3000)
        plant.restart()
        plant.advance(plugin.LEFTOVER_S - 80)
        plant.run(40, 'grid_charge', 2000)
        plant.server.command([1, 0, 29000, 0, 32000, 2, 250, 0, 120])  # Shown at the end of the window.
        plant.run(20, 'grid_charge', 3000)
        plant.run(100, 'grid_charge', 1000)


def test_a_command_the_device_has_not_taken_yet_is_not_judged():
    with controlled(solar=0, house=0) as plant:
        plant.run(10, 'grid_charge', 3000)
        plant.server.forced = 3000
        plant.server.refuses = lambda register, words: 6
        for _ in range(0, plugin.SETTLE_S + 10, 5):
            with pytest.raises(OSError):
                plant.send('block_discharge')
            plant.advance(5)
        plant.server.refuses = lambda register, words: None
        for _ in range(2):
            plant.send('block_discharge')
            plant.advance(5)


def test_a_command_goes_on_and_may_be_shown_as_long_as_the_device_is_too_busy_for_the_next_one():
    with controlled(solar=0) as plant:
        plant.server.late = plugin.DISPLAY_S - 5
        plant.run(10, 'grid_charge', 4000)
        plant.server.refuses = lambda register, words: 6
        for _ in range(0, plugin.LEASE_S - 20, 5):
            with pytest.raises(ModbusError):
                plant.send('limits', 5000, 5000)
            plant.advance(5)
        plant.server.refuses = lambda register, words: None
        plant.run(2 * plugin.DISPLAY_S, 'limits', 5000, 5000)


def test_a_command_that_lapses_while_the_device_is_too_busy_may_be_shown_as_ended_late():
    with controlled(solar=0) as plant:
        plant.server.late = plugin.DISPLAY_S
        plant.run(10, 'grid_charge', 4000)
        plant.server.refuses = lambda register, words: 6
        for _ in range(0, plugin.LEASE_S + 10, 5):
            with pytest.raises(ModbusError):
                plant.send('grid_charge', 3000)
            plant.advance(5)
        plant.server.refuses = lambda register, words: None
        plant.run(40, 'grid_charge', 2000)
        plant.run(2 * plugin.DISPLAY_S, 'limits', 5000, 5000)


@pytest.mark.parametrize('fault,released', [('lost', False), ('silent', False), ('silent', True)])
def test_a_first_command_without_an_answer_is_an_own_one(fault, released):
    with controlled(solar=0) as plant:
        plant.driver.client.timeout = .1
        plant.server.errors[START] = fault
        with pytest.raises(TimeoutError if fault == 'silent' else ModbusError):
            plant.send('grid_charge', 4000)
        plant.driver.client.timeout = 3
        plant.server.errors.clear()
        plant.advance(5)
        if released:
            assert plant.release_until_confirmed() == 0
        else:
            assert plant.send('limits', 5000, 5000) == [STOPPED]
        assert plant.server.dispatch == IDLE


@pytest.mark.parametrize('refused_end', [False, True])
def test_a_refused_command_does_not_prove_that_the_one_before_it_without_an_answer_was_lost(refused_end):
    with controlled(solar=0) as plant:
        plant.server.errors[START] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 4000)
        plant.server.errors.clear()
        plant.server.refuses = lambda register, words: 4 if refused_end or words[0] else None
        if refused_end:
            assert plant.refused('grid_charge', 4000) == 'rejected' and plant.server.battery == 4000
            plant.server.refuses = lambda register, words: None
            plant.release_until_confirmed()
        else:
            with pytest.raises(GridChargeUnavailable):
                plant.send('grid_charge', 4000)
        assert plant.server.writes[-1] == STOPPED and plant.server.battery == -500


def test_an_empty_answer_after_a_command_from_before_a_restart_was_taken_over_is_no_failure():
    with controlled(solar=0) as plant:
        plant.run(10, 'grid_charge', 4000)
        plant.restart()
        plant.send('block_discharge', 5000)
        plant.server.zeros = 2
        plant.send('block_discharge', 5000)


@pytest.mark.parametrize('late,ended', [(60, [0, 30]), (200, [0, 30, 60])])
def test_the_end_of_a_command_is_only_sent_again_while_the_command_may_go_on(late, ended):
    with controlled(solar=0) as plant:
        plant.server.late = late
        plant.run(300, 'grid_charge', 4000)
        assert plant.run(250, 'limits', 5000, 5000) == [(second, STOPPED) for second in ended]


def test_the_time_without_an_acknowledgement_does_not_count_as_a_deviation():
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 0, 0)
        plant.server.forced = 400
        plant.advance(5)
        plant.send('limits', 0, 0)
        plant.server.refuses = lambda register, words: 6
        plant.advance(plugin.RENEW_S)
        for _ in range(0, plugin.EFFECT_S, 5):
            with pytest.raises(ModbusError):
                plant.send('limits', 0, 0)
            plant.advance(5)
        plant.server.refuses = lambda register, words: None
        for _ in range(3):
            plant.send('limits', 0, 0)
            plant.advance(5)


def test_an_answer_of_zeros_is_asked_again():
    with controlled(solar=0) as plant:
        for _ in range(3):
            plant.server.zeros = 1
            plant.advance(5)
            assert plant.value.soc == 50 and plant.driver.power_limits({}) == (5000, 5000)
            plant.server.zeros = 1
            plant.send('grid_charge', 3000)


@pytest.mark.parametrize('identified', [True, False])
def test_measurements_of_zeros_only_are_a_failed_read(identified):
    with controlled() as plant:
        if not identified:
            plant.restart()
            plant.driver.close()
            plant.driver = driver_for(plant.server)
        plant.server.zeros = 4 if identified else 2  # The state is read first, and may be missing.
        with pytest.raises(DeviceReadError) as failure:
            plant.driver.read({}, NOW)
        assert failure.value.reason == 'invalid_response' and plant.driver.read({}, NOW).soc == 50


def test_a_storage_that_answers_only_with_zeros_is_a_failed_reading_however_long_that_lasts():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.server.zeros = 10**6
        for _ in range(24):
            plant.now[0] += 5
            for action in (lambda: plant.driver.read({}, NOW), lambda: plant.send('block_discharge', 5000),
                           lambda: plant.driver.release({})):
                with pytest.raises(DeviceReadError) as failure:
                    action()
                assert failure.value.reason == 'invalid_response'


def test_a_dispatch_block_of_zeros_says_nothing_about_the_commands_shown_late():
    with controlled(solar=0) as plant:
        plant.server.late = 30
        plant.run(30, 'grid_charge', 4000)
        plant.send('grid_charge', 3000)
        plant.server.zeros = 2
        plant.send('grid_charge', 3000)
        plant.run(60, 'grid_charge', 2000)


def test_the_power_of_a_command_from_before_a_restart_may_be_measured_late():
    with controlled(solar=0) as plant:
        plant.run(20, 'grid_charge', 4000)
        plant.restart()
        for watts_before, watts_now in ((0, 0), (0, 4000)):
            plant.driver.seen = (watts_before, 50)
            plant.send('limits', 0, 0)
            plant.driver.seen = (watts_now, 50)
            plant.send('limits', 0, 0)


def test_the_discharge_before_a_block_may_be_measured_late():
    with controlled(solar=0, house=3000) as plant:
        plant.run(100, 'limits', 0, 3000)
        plant.send('block_discharge', 5000)
        plant.server.house, plant.server.forced = 0, -3000
        plant.advance(5)
        assert plant.value.discharge == 3000 and watts(plant.value)['grid'] == -3000
        plant.send('block_discharge', 5000)


def test_a_lost_answer_does_not_count_as_a_refusal():
    with controlled(solar=0) as plant:
        for command in (('grid_charge', 4000), None):
            plant.server.errors[0x0880] = 'dropped'
            with pytest.raises(ModbusError):
                plant.send(*command) if command else plant.driver.release({})
            plant.server.errors.clear()
            plant.send('grid_charge', 4000)
        # Lost with the second attempt of the transport; what is sent after it gets through.
        lost = ['dropped'] * 2
        plant.server.refuses = lambda register, words: lost.pop() if lost else None
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 5000)
        assert plant.driver.grid_charge_available
        plant.send('grid_charge', 5000)
        plant.server.forced = 0
        plant.run(10, 'grid_charge', 5000)
        plant.driver.deviation = ('idle', 0)
        lost = ['dropped'] * 2
        plant.server.refuses = lambda register, words: lost.pop() if lost else None
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 5000)
        # The battery did not follow: that counts all the same.
        assert not plant.driver.grid_charge_available


def test_the_powers_of_earlier_commands_may_be_measured_late():
    with controlled(solar=0, house=0) as plant:
        plant.server.forced = 0
        for power, measured in ((4000, 0), (2000, 0), (1000, 4000), (0, 2000), (0, 1000)):
            plant.server.forced = measured
            plant.advance(0)
            plant.run(20, 'grid_charge' if power else 'block_discharge', power)


def test_the_power_of_a_command_that_has_ended_may_be_measured_late():
    with controlled(solar=0, house=0) as plant:
        plant.server.forced = 0
        plant.run(20, 'grid_charge', 4000)
        plant.driver.release({})
        plant.send('grid_charge', 1000)
        plant.server.forced = 4000
        plant.advance(5)
        plant.run(20, 'grid_charge', 1000)


def test_a_refused_grid_charge_is_held_instead_and_another_refused_command_ends_control():
    with controlled(solar=0) as plant:
        plant.server.refuses = lambda register, words: 3
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 3000)
        assert not plant.driver.grid_charge_available
        assert plant.refused('block_discharge', 3000) == 'rejected'


@pytest.mark.parametrize('command,maximum', [
    (('block_discharge', 5000), (5000, 0)), (('limits', 2000, 5000), (0, 5000))], ids=['empty', 'full'])
def test_a_refused_command_does_not_matter_while_the_battery_keeps_to_the_limits_by_itself(command, maximum):
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 3000)
        # Since the last reading.
        plant.server.registers.update(zip((MAXIMUM, MAXIMUM + 1), maximum))
        plant.server.refuses = lambda register, words: 4 if words[0] else None
        plant.run(60, *command)
        assert plant.server.dispatch == IDLE
        plant.server.registers.update({MAXIMUM: 5000, MAXIMUM + 1: 5000})
        plant.advance(5)
        assert plant.refused(*command) == 'rejected'


def test_a_refused_block_of_the_discharge_matters_while_the_battery_could_discharge():
    with controlled({MAXIMUM + 1: 3000}, solar=0) as plant:
        plant.server.refuses = lambda register, words: 4 if words[0] else None
        assert plant.refused('block_discharge', 5000, 5000) == 'rejected'


@pytest.mark.parametrize('end_shown', [True, False])
def test_an_own_command_that_appears_long_after_its_end_is_that_of_another_control(end_shown):
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        running = list(plant.server.dispatch)
        if not end_shown:
            plant.server.errors[START] = 'ignored'
        plant.release_until_confirmed()
        plant.advance(plugin.DISPLAY_S + 5)
        plant.server.errors.clear()
        plant.server.command(running)
        assert plant.refused('grid_charge', 4000) == 'forcible_foreign' and not plant.server.writes


def test_the_mark_stays_for_a_while_when_another_control_has_taken_over():
    with controlled(solar=0) as plant:
        plant.send('grid_charge', 4000)
        plant.server.command([1, 0, 31000, 0, 32000, 2, 250, 0, 300])
        plant.driver.release({})
        plant.advance(plugin.LEFTOVER_S - 5)
        assert plant.driver.limits_held
        plant.advance(5)
        assert not plant.driver.limits_held


def test_a_battery_that_takes_nothing_is_not_charged_from_the_grid_and_that_is_no_failure():
    with controlled({MAXIMUM: 0}, solar=0) as plant:
        for _ in range(4 * plugin.START_S // 5):
            with pytest.raises(GridChargeUnavailable):
                plant.send('grid_charge', 3000)
            assert not plant.server.writes and plant.driver.grid_charge_available
            plant.send('block_discharge', 5000)
            plant.advance(5)
        plant.server.registers[MAXIMUM] = 5000
        plant.advance(5)
        plant.run(30, 'grid_charge', 3000)
        assert plant.server.battery == 3000


# Effect of a command

@pytest.mark.parametrize('sign', [1, -1])
def test_far_more_power_than_commanded_ends_the_command_at_once_and_control_with_it(sign):
    # Also on a device whose grid power has the other sign.
    with controlled(solar=0, house=200) as plant:
        plant.server.grid_sign = sign
        plant.advance(0)
        plant.send('grid_charge', 100)
        plant.server.forced = 4900
        plant.advance(5)
        assert plant.refused('grid_charge', 100) == 'power_not_followed'
        assert plant.server.writes == [STOPPED]
        assert 'power_not_followed' in DEVICE_STATE_REASONS


@pytest.mark.parametrize('command', [('grid_charge', 100), ('limits', 5000, 5000)])
def test_a_command_the_battery_did_not_follow_is_only_ended_however_long_that_takes(command):
    with controlled(solar=0, house=200) as plant:
        plant.send('grid_charge', 100)
        plant.server.forced = 4900
        plant.advance(5)
        plant.server.refuses = lambda register, words: 6
        assert plant.refused('grid_charge', 100) == 'rejected'
        plant.server.refuses = lambda register, words: 6 if words == [0] else None
        for _ in range(3):
            plant.advance(5)
            assert plant.refused(*command) == 'rejected' and not plant.server.writes
        plant.server.refuses = lambda register, words: None
        plant.server.forced = None
        plant.advance(5)
        assert plant.refused(*command) == 'power_not_followed' and plant.server.writes == [STOPPED]
        plant.advance(plugin.LEASE_S)
        plant.driver.release({})
        # Switched on again by the user.
        assert plant.send('grid_charge', 100) == [order(2, 100, 250)]


def test_after_the_release_a_battery_that_did_not_follow_is_commanded_again():
    with controlled(solar=0, house=200) as plant:
        plant.send('grid_charge', 100)
        plant.server.forced = 4900
        plant.advance(5)
        plant.server.refuses = lambda register, words: 6
        assert plant.refused('grid_charge', 100) == 'rejected'
        plant.server.refuses, plant.server.forced = lambda register, words: None, None
        plant.driver.release({})
        plant.advance(5)
        assert plant.send('grid_charge', 100) == [order(2, 100, 250)]


def test_after_a_refused_change_the_end_of_the_command_before_it_is_proof_enough():
    with controlled(solar=0) as plant:
        plant.run(10, 'grid_charge', 4000)
        plant.server.refuses = lambda register, words: 4 if words[0] else None
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 3000)
        assert plant.release_until_confirmed() == 0


def test_another_storage_does_not_answer_for_the_one_that_did_not_follow():
    with controlled(solar=0, house=200) as plant:
        plant.send('grid_charge', 100)
        plant.server.forced = 4900
        plant.advance(5)
        plant.server.refuses = lambda register, words: 6
        assert plant.refused('grid_charge', 100) == 'rejected'
        plant.server.refuses, plant.server.forced = lambda register, words: None, None
        plant.server.registers[0x0745] = 0x3939
        plant.server.command(IDLE)
        assert plant.send('grid_charge', 100) == [order(2, 100, 250)]


@pytest.mark.parametrize('before', [0, 200])
def test_far_more_power_is_noticed_as_soon_as_a_command_without_an_answer_is_acknowledged(before):
    with controlled(solar=0, house=200) as plant:
        if before:
            plant.run(10, 'grid_charge', 4900)
            plant.run(before, 'grid_charge', 100)
            plant.now[0] += plugin.RENEW_S
        plant.server.errors[START] = 'lost'
        with pytest.raises(ModbusError):
            plant.send('grid_charge', 100)
        plant.server.errors.clear()
        plant.server.forced = 4900
        plant.advance(5)
        plant.send('grid_charge', 100)
        plant.advance(5)
        assert plant.refused('grid_charge', 100) == 'power_not_followed'


def test_far_more_power_is_noticed_at_once_after_a_failed_reading_too():
    with controlled(solar=0, house=200) as plant:
        plant.send('grid_charge', 100)
        plant.server.forced = 4900
        plant.server.errors[VOLTAGE] = 6
        with pytest.raises(ModbusError):
            plant.advance(5)
        plant.server.errors.clear()
        assert plant.refused('grid_charge', 100) == 'power_not_followed'


@pytest.mark.parametrize('command,forced,seconds', [
    # Beyond the command by more than 1 kW, drawn from or fed into the grid.
    (('grid_charge', 3000), 4100, 0), (('limits', 0, 1000), -2100, 0), (('limits', 0, 0), 1100, 0),
    # The wrong way or a little too much, but lasting.
    (('grid_charge', 3000), -400, 150), (('grid_charge', 3000), 3400, 150), (('limits', 0, 0), -400, 150),
    (('limits', 0, 0), 250, None), (('grid_charge', 3000), 3250, None), (('grid_charge', 3000), 0, None)])
def test_a_power_beyond_the_command_ends_control_the_sooner_the_larger_it_is(command, forced, seconds):
    with controlled(solar=0, house=0) as plant:
        plant.send(*command, net_demand_w=1000)
        plant.server.forced = forced
        plant.advance(5)
        for second in range(0, 175, 5):
            if second == seconds:
                assert plant.refused(*command, net_demand_w=1000) == 'power_not_followed'
                assert plant.server.dispatch == IDLE
                return
            plant.send(*command, net_demand_w=1000)
            plant.advance(5)
        assert seconds is None


@pytest.mark.parametrize('stuck', [True, False])
def test_a_small_reduction_that_is_not_carried_out_is_noticed(stuck):
    with controlled(solar=0) as plant:
        plant.run(30, 'grid_charge', 3000)
        # The device goes on showing the command before, and also carries it out or only shows it.
        plant.server.late, plant.server.clock = 10**6, plant.server.clock + 10**6
        plant.server.blocks.append((plant.server.clock, plant.server.dispatch))
        if stuck:
            plant.server.forced = 3000
        with pytest.raises(ModbusError) if stuck else nullcontext() as failure:
            plant.run(2 * plugin.DISPLAY_S, 'grid_charge', 2800)
        if stuck:
            assert failure.value.reason == 'power_not_followed'
            assert plant.now[0] - 1030 <= plugin.DISPLAY_S + plugin.EFFECT_S + 5


def test_only_an_uninterrupted_deviation_counts():
    with controlled(solar=0, house=0) as plant:
        for forced in (400, 0) * 3:
            plant.server.forced = forced
            plant.advance(5)
            plant.run(plugin.EFFECT_S - 10 if forced else 5, 'limits', 0, 0)


def test_without_a_grid_reading_far_more_power_than_commanded_is_enough():
    with controlled(solar=0, house=0) as plant:
        plant.server.errors[GRID] = 2
        plant.advance(0)
        plant.send('limits', 0, 0)
        plant.server.forced = -1500
        plant.advance(5)
        assert plant.refused('limits', 0, 0) == 'power_not_followed'


def test_a_command_that_takes_effect_late_is_no_failure():
    with controlled(solar=0, house=300) as plant:
        plant.send('block_discharge', 5000)
        # Still the storage's own regulation: a new load is covered by the battery, the grid stays at 0 W.
        plant.server.house, plant.server.forced = 3300, -3300
        plant.advance(5)
        for _ in range(0, 60, 5):
            plant.send('block_discharge', 5000)
            plant.advance(5)
        plant.server.forced = None
        plant.advance(5)
        plant.run(120, 'block_discharge', 5000)


def test_a_load_beyond_the_battery_is_no_runaway_while_the_storage_still_regulates_itself():
    with controlled(solar=0, house=300) as plant:
        plant.run(10, 'grid_charge', 3000)  # The grid follows the battery: its sign is right.
        plant.send('limits', 0, 0)
        # A command without effect so far; the battery gives all it has and the grid the rest.
        plant.server.house, plant.server.forced = 9000, -5000
        plant.advance(5)
        plant.send('limits', 0, 0)


def test_the_power_before_a_command_may_last_a_moment():
    with controlled(solar=0, house=0) as plant:
        plant.run(30, 'grid_charge', 5000)
        plant.server.forced = 5000
        for _ in range(0, plugin.SETTLE_S, 5):
            plant.send('limits', 0, 0)
            plant.advance(5)
        assert plant.refused('limits', 0, 0) == 'power_not_followed'


@pytest.mark.parametrize('command,low', [
    (('grid_charge', 1000), 1000), (('limits', 0, 0), 0), (('block_discharge', 1000), 0), (('limits', 0, 2000), -500)])
@pytest.mark.parametrize('sign_known', [True, False])
def test_a_battery_that_comes_down_slowly_follows_the_command(command, low, sign_known):
    with controlled(solar=0, house=500) as plant:
        plant.run(30, 'grid_charge', 5000)
        plant.driver.connection.sign = plugin.SIGN_PROOF if sign_known else 0
        for second in range(0, 800, 5):
            # As fast as a real hybrid inverter of another maker.
            plant.server.forced = max(low, 5000 - 8 * second)
            plant.advance(5)
            plant.send(*command)
        assert plant.server.battery == low


@pytest.mark.parametrize('command', [('grid_charge', 1000), ('limits', 0, 0), ('block_discharge', 1000)])
@pytest.mark.parametrize('sign_known', [True, False])
def test_a_battery_that_reacts_late_and_then_comes_down_slowly_follows_the_command(command, sign_known):
    with controlled(solar=0, house=500) as plant:
        plant.run(30, 'grid_charge', 5000)
        plant.driver.connection.sign = plugin.SIGN_PROOF if sign_known else 0
        low = 1000 if command[0] == 'grid_charge' else 0
        for second in range(0, 800, 5):
            plant.server.forced = max(low, 5000 - 8 * max(0, second - 30))
            plant.advance(5)
            plant.send(*command)
        assert plant.server.battery == low


@pytest.mark.parametrize('command', [('grid_charge', 1000), ('limits', 0, 0), ('block_discharge', 1000)])
@pytest.mark.parametrize('fallen', [0, 1600])
def test_a_battery_that_no_longer_comes_down_does_not_follow_the_command(command, fallen):
    with controlled(solar=0, house=500) as plant:
        plant.run(30, 'grid_charge', 5000)
        for second in range(0, fallen // 8, 5):
            plant.server.forced = 5000 - 8 * second
            plant.send(*command)
            plant.advance(5)
        for second in range(0, 2 * plugin.SETTLE_S, 5):
            # Up and down around the same power.
            plant.server.forced = 5000 - fallen + (200 if second % 10 else -200)
            plant.advance(5)
            try:
                plant.send(*command)
            except ModbusError as error:
                assert error.reason == 'power_not_followed' and plant.server.writes == [STOPPED]
                break
        assert plugin.SETTLE_S - 30 <= second <= plugin.SETTLE_S


@pytest.mark.parametrize('carried', [True, False])
def test_a_battery_that_has_come_down_may_not_run_away_again(carried):
    with controlled(solar=0, house=0) as plant:
        plant.run(30, 'grid_charge', 5000)
        for second in range(0, 600, 5):
            plant.server.forced = max(1000, 5000 - 8 * second)
            plant.send('grid_charge', 1000)
            plant.advance(5)
        plant.run(plugin.SETTLE_S, 'grid_charge', 1000)
        plant.server.forced, plant.server.solar = 4900, 0 if carried else 4900
        plant.advance(5)
        if carried:
            assert plant.refused('grid_charge', 1000) == 'power_not_followed'
        else:
            plant.send('grid_charge', 1000)


def test_an_expired_command_is_not_judged():
    with controlled(solar=0, house=0) as plant:
        plant.send('limits', 0, 0)
        plant.server.solar = 9000
        plant.advance(plugin.LEASE_S)
        assert plant.value.charge == 5000
        assert plant.send('limits', 0, 0) == [order(2, 0, 125)]


def test_a_grid_charge_without_effect_is_given_up_and_tried_again_later():
    with controlled(solar=0) as plant:
        for _ in range(2):
            plant.server.forced = 0
            with pytest.raises(GridChargeUnavailable):
                plant.run(plugin.START_S + 10, 'grid_charge', 3000)
            assert plant.server.dispatch == IDLE and not plant.driver.grid_charge_available
            with pytest.raises(GridChargeUnavailable):
                plant.send('grid_charge', 3000)
            assert not plant.server.writes
            plant.send('block_discharge', 3000)  # Control holds the charge meanwhile.
            plant.advance(plugin.RETRY_S)
            assert plant.driver.grid_charge_available
        plant.server.forced = None
        plant.run(plugin.START_S + 60, 'grid_charge', 3000)
        assert plant.value.charge == 3000


def test_a_charge_without_effect_is_tried_three_times_and_then_every_six_hours_until_one_has_an_effect():
    with controlled(solar=0) as plant:
        def attempts(seconds):
            started, end = [], plant.now[0] + seconds
            while plant.now[0] < end:
                before = plant.server.dispatch[5]
                try:
                    plant.send('grid_charge', 4000)
                    started += [plant.now[0]] * (before != 2)
                except GridChargeUnavailable:
                    plant.send('block_discharge', 5000)
                    plant.run(plugin.EFFECT_S + 10, 'block_discharge', 5000)
                plant.advance(10 if plant.driver.grid_charge_available else plugin.RETRY_S - plugin.EFFECT_S - 10)
            return [later - earlier for earlier, later in zip(started, started[1:])]
        plant.server.forced = 0
        # The cycle after START_S gives it up.
        soon, late = (plugin.START_S + 10 + pause for pause in (plugin.RETRY_S, plugin.LATE_S))
        assert attempts(3 * late) == [soon] * 2 + [late] * 2
        # A full battery takes nothing either and proves nothing.
        plant.server.registers[SOC] = 970
        assert attempts(late) == []
        plant.server.registers[SOC] = 500
        assert attempts(4 * plugin.RETRY_S) == []
        plant.advance(plugin.LATE_S)
        plant.server.forced = None
        assert attempts(plugin.START_S) == [] and plant.server.battery == 4000
        plant.server.forced = 0
        assert attempts(4 * plugin.RETRY_S) == [soon]


def test_only_a_charge_from_the_grid_that_lasts_ends_the_long_pause():
    with controlled(solar=3000) as plant:
        plant.driver.failures = plugin.ATTEMPTS
        plant.run(2 * plugin.EFFECT_S, 'block_discharge', 5000)
        plant.run(plugin.EFFECT_S - 10, 'grid_charge', 4000)
        assert plant.server.battery == 4000 and plant.driver.failures == plugin.ATTEMPTS
        plant.run(20, 'grid_charge', 4000)
        assert not plant.driver.failures


@pytest.mark.parametrize('soc,forced,noticed,maximum', [
    (960, 0, False, 100), (960, -200, True, 100), (1010, 0, True, 100), (940, 0, True, 98),
    (693, 0, False, 70), (680, 0, True, 70)])
def test_only_a_battery_that_is_nearly_full_may_take_little_but_it_may_not_discharge(soc, forced, noticed, maximum):
    with controlled({SOC: soc}, solar=0) as plant:
        plant.server.forced = forced
        with pytest.raises(GridChargeUnavailable) if noticed else nullcontext():
            plant.run(2 * plugin.START_S, 'grid_charge', 3000, max_soc=maximum)


@pytest.mark.parametrize('power,forced,noticed', [
    (250, -200, True), (250, 0, True), (100, 40, True), (100, 60, False), (250, 110, False)])
def test_a_small_charge_from_the_grid_without_effect_is_given_up_too(power, forced, noticed):
    with controlled(solar=0) as plant:
        plant.server.forced = forced
        with pytest.raises(GridChargeUnavailable) if noticed else nullcontext():
            plant.run(plugin.START_S + 10, 'grid_charge', power)
        assert plant.driver.grid_charge_available != noticed


def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with controlled(grid_charge_supported=False) as plant:
        assert plant.driver.features.grid_charge and not plant.driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            plant.send('grid_charge', 3000)
        assert not plant.server.writes


def test_a_group_of_storages_learns_what_the_battery_allows_at_present():
    with controlled({MAXIMUM: 3000}) as plant:
        assert plant.driver.power_limits({}) == (3000, 5000)
        plant.server.registers[MAXIMUM] = UNSET
        plant.advance(5)
        assert plant.driver.power_limits({}) is None
    with alphaess() as (driver, _):
        assert driver.power_limits({}) == (5000, 5000)  # Also before the first reading.


def test_every_command_is_reported_as_one_power():
    with controlled(solar=0, house=1000) as plant:
        reported = []
        plant.driver.write_listener = lambda *item: reported.append(item)
        for command in (('grid_charge', 3000), ('limits', 0, 2000), ('limits', 5000, 5000)):
            plant.send(*command)
            plant.advance(5)
        assert reported == [('remote_power', -3000), ('remote_power', 1000), ('remote_mode', 0)]


def test_the_write_monitor_knows_how_often_a_command_is_repeated():
    with controlled(solar=0, house=1000) as plant:
        reported = []
        plant.driver.write_listener = lambda *item: reported.append(item)
        plant.run(600, 'grid_charge', 3000)
        renewed = plant.driver.write_durability.renewed
        assert reported == [('remote_power', -3000)] * (600 // renewed['remote_power']) and len(renewed) == 1


def test_two_spellings_of_an_address_are_the_same_device():
    keys = {BATTERY_DRIVERS['alphaess_modbus'](None, {'host': host}).device_key
            for host in ('Speicher.local', 'speicher.LOCAL')}
    assert keys == {'modbus:speicher.local:502:85'}


# Two storages as a group

def bounds(server):
    """The lowest and the highest battery power the storage allows; ``takes`` is less than it says."""
    charge, discharge = getattr(server, 'takes', (5000, 5000))
    start, high, low, _, _, mode, _, _, _ = server.dispatch
    commanded = 32000 - (high << 16 | low)
    if not start:
        return -discharge, charge
    if mode == 1:
        return 0, max(0, min(charge, commanded))
    return (max(-discharge, min(charge, commanded)),) * 2


@contextmanager
def group():
    with controlled(solar=0, house=0) as plant, alphaess({0x074A: 0x3100}, solar=0, house=0) as (_, other), \
            storage_pair('alphaess_modbus', (plant.server, other), bounds, plant.now) as pair:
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
        for _ in range(3):
            pair.cycle(300, 6000, discharge=1000)
        assert pair.grid == 0 and sum(pair.powers) == 5700


@pytest.mark.parametrize('command,stored', [(('block_discharge', 10000), 2700), (('limits', 0, 0), 0)])
def test_a_group_that_holds_its_charge_never_discharges_and_stores_what_it_may(command, stored):
    with group() as pair:
        for _ in range(3):
            pair.cycle(250, 0, *command)
        for house, solar in (*WEATHER * 3, (300, 3000)):
            # The sun after a time without is stored from the next cycle on.
            for _ in range(2):
                pair.cycle(house, solar, *command)
                assert not any(watts < 0 for watts in pair.powers)
        assert sum(pair.powers) == stored


def test_a_group_that_holds_its_charge_stores_more_sun_before_the_next_command():
    with group() as pair:
        for _ in range(3):
            pair.cycle(300, 500, 'block_discharge', 10000)
        assert pair.powers == [100, 100] and pair.cycle(300, 3000, 'block_discharge', 10000) == 0


def test_an_empty_storage_of_a_group_stores_the_sun_and_is_not_discharged():
    with group() as pair:
        pair.servers[1].registers[SOC] = 80
        # Until the first command each one regulates on its own.
        for _ in range(2):
            pair.cycle(250, 0)
        for house, solar in WEATHER * 3:
            for _ in range(4):
                pair.cycle(house, solar)
                assert pair.powers[1] >= 0
            assert pair.grid == 0


@pytest.mark.parametrize('house,solar,takes,guided', [(300, 5300, (1000, 5000), 0), (4000, 0, (5000, 500), 1)])
def test_a_storage_far_from_its_share_gets_that_as_a_command_for_a_while(house, solar, takes, guided):
    with group() as pair:
        # The second one does less than it says.
        pair.servers[1].takes = takes
        pair.settle(house, solar)
        for _ in range(plugin.SHARE_S // 5):
            pair.cycle(house, solar)
        assert not pair.writes
        for _ in range(3):
            pair.cycle(house, solar)
        assert [server.registers[START] for server in pair.servers] == [1 - guided, guided]
        pair.servers[1].takes = 5000, 5000
        for _ in range(plugin.GUIDE_S // 5 + 5):
            pair.cycle(house, solar)
        assert not any(server.registers[START] for server in pair.servers) and pair.grid == 0


def test_a_group_charges_from_the_grid():
    with group() as pair:
        pair.settle(1000, 0)
        for _ in range(10):
            pair.cycle(1000, 0, 'grid_charge', 3000, 0)
        assert pair.powers == [1500, 1500]


def test_a_car_goes_on_charging_with_the_support_of_a_group():
    """Sun 1100 W, house 300 W, car 1380 W: two cycles with more than 100 W from the grid stop the car."""
    with group() as pair:
        pair.settle(300, 1100)
        pair.cycle(300, 1100, charge=0, required_discharge_w=580)
        grids = [pair.cycle(house, 1100, charge=0, required_discharge_w=580) for house in (1680, 1900, 1500, 2100) * 5]
        assert max(grids[1:]) <= 0


def test_one_storage_supports_a_car_by_its_own_regulation():
    with controlled(solar=1100, house=1680) as plant:
        plant.send('limits', 0, 5000, required_discharge_w=580)
        for house in (1900, 1500, 2100) * 3:
            plant.server.house = house
            plant.advance(5)
            assert plant.server.grid == 0 and plant.send('limits', 0, 5000, required_discharge_w=580) == []
        # The sun covers the car: nothing is stored that is needed for it.
        plant.server.solar = 3000
        plant.advance(5)
        assert plant.send('limits', 0, 5000, required_discharge_w=580) and plant.server.battery == 0
