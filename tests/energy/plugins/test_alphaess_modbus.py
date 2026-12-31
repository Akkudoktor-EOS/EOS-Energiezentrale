"""AlphaESS storages: register map, commands that expire and the check of their effect over a local emulator."""
from contextlib import contextmanager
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
    DEVICE_STATE_REASONS, GridChargeUnavailable, brief_device_failure,
)

from helpers.alphaess_modbus import IDLE, alphaess
from helpers.common import NOW

START, SOC, POWER, GRID, STRINGS, METER, MAXIMUM = 0x0880, 0x0102, 0x0126, 0x0021, 0x041F, 0x00A1, 0x012C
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
        demand = None if grid is None else grid + self.value.discharge - self.value.charge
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


@contextmanager
def controlled(*args, **options):
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(plugin, 'sleep', side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)), \
            alphaess(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        yield Plant(driver, server, now)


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
    ({}, 3000, 500, (10000, 5000, 5000, True, None)), ({}, 0, 9000, (10000, 5000, 5000, None, True)),
    # A full battery takes no power at present, an empty one gives none.
    ({MAXIMUM: 0}, 0, 0, (10000, 5000, 5000, None, None)), ({MAXIMUM + 1: 0}, 0, 0, (10000, 5000, 5000, None, None)),
    ({MAXIMUM: UNSET, MAXIMUM + 1: UNSET, 0x0119: UNSET}, 0, 0, (None, None, None, None, None)),
    ({0x0119: 0}, 0, 0, (None, 5000, 5000, None, None))])
def test_the_setup_takes_size_and_powers_from_the_device(registers, solar, house, expected):
    with alphaess(registers, solar=solar, house=house) as (driver, server):
        capacity, charge, discharge, hybrid, grid = expected
        assert driver.nameplate() == BatteryNameplate(capacity, charge, discharge, hybrid=hybrid, grid_meter=grid)
        assert not server.writes and not driver.client.connected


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
    (('limits', 1000, 5000), {}, order(2, 1000, 250), 1000), (('limits', 5000, 1000), {}, order(2, 2500, 250), 2500),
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


def test_after_a_short_visit_of_another_control_the_same_command_is_sent_again():
    with controlled() as plant:
        plant.send('block_discharge', 5000)
        plant.server.command([1, 0, 27000, 0, 32000, 2, 250, 0, 120])
        plant.driver.release({})
        plant.server.command(IDLE)
        assert plant.send('block_discharge', 5000) == [order(1, 5000, 0)]


@pytest.mark.parametrize('control', [True, False])
def test_the_release_ends_a_command_from_before_a_restart_only_with_consent_to_control(control):
    with controlled(solar=0, remote_control=control) as plant:
        plant.server.command([1, 0, 27000, 0, 32000, 2, 250, 0, 90])
        plant.driver.release({})
        assert plant.server.writes == ([STOPPED] if control else [])


@pytest.mark.parametrize('age,lease,ours', [(5, 120, True), (5, 1800, False), (120, 120, False)])
def test_only_right_after_a_restart_a_short_command_counts_as_an_own_one(age, lease, ours):
    foreign = [1, 0, 27000, 0, 32000, 2, 250, 0, lease]
    with controlled(solar=0) as plant:
        plant.advance(age)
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
        plant.driver.release({})
        assert plant.server.dispatch == IDLE


def test_a_command_the_device_does_not_take_is_a_failure():
    with controlled() as plant, patch.object(plant.server, 'write'):
        assert plant.refused('block_discharge', 5000) == 'readback_mismatch'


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


@pytest.mark.parametrize('command,forced,seconds', [
    # Beyond the command by more than 1 kW, drawn from or fed into the grid.
    (('grid_charge', 3000), 4100, 0), (('limits', 0, 1000), -2100, 0), (('limits', 0, 0), 1100, 0),
    # The wrong way or a little too much, but lasting.
    (('grid_charge', 3000), -400, 90), (('grid_charge', 3000), 3400, 90), (('limits', 0, 0), -400, 90),
    (('limits', 0, 0), 250, None), (('grid_charge', 3000), 3250, None), (('grid_charge', 3000), 0, None)])
def test_a_power_beyond_the_command_ends_control_the_sooner_the_larger_it_is(command, forced, seconds):
    with controlled(solar=0, house=0) as plant:
        plant.send(*command, net_demand_w=1000)
        plant.server.forced = forced
        plant.advance(5)
        for second in range(0, 170, 5):
            if second == seconds:
                assert plant.refused(*command, net_demand_w=1000) == 'power_not_followed'
                assert plant.server.dispatch == IDLE
                return
            plant.send(*command, net_demand_w=1000)
            plant.advance(5)
        assert seconds is None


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


def test_a_nearly_full_battery_that_takes_little_is_no_failure():
    with controlled({SOC: 960}, solar=0) as plant:
        plant.server.forced = 0
        plant.run(2 * plugin.START_S, 'grid_charge', 3000)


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


def test_two_spellings_of_an_address_are_the_same_device():
    keys = {BATTERY_DRIVERS['alphaess_modbus'](None, {'host': host}).device_key
            for host in ('Speicher.local', 'speicher.LOCAL')}
    assert keys == {'modbus:speicher.local:502:85'}
