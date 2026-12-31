"""E3/DC home power stations: register profile, limits and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import e3dc_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import GridChargeUnavailable, brief_device_failure

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.e3dc_modbus import SETPOINT, STOP, e3dc

FREE, HOLD = BatteryCommand('limits', 9000, 9000), BatteryCommand('block_discharge', 9000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
ENDED = [(STOP, 1)]
CYCLE_S = 5


def power(watts):
    return [(SETPOINT, watts)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with e3dc(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds):
            now[0] += seconds
            server.tick(seconds)
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]):
            yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def run(driver, server, advance, command, seconds):
    """Control for a while, one command per cycle: [(second, register, value)]."""
    written = []
    for second in range(CYCLE_S, seconds + 1, CYCLE_S):
        advance(CYCLE_S)
        written += [(second, *item) for item in sent(server, driver, command)]
    return written


# Reading

@pytest.mark.parametrize('solar,house,battery,grid', [
    (3000, 500, (2500, 0), 0), (0, 1700, (0, 1700), 0), (12000, 500, (9000, 0), -2500), (0, 10500, (0, 9000), 1500)])
def test_measurements_have_canonical_signs(solar, house, battery, grid):
    with e3dc(solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, *battery)
        assert watts(value) == {'solar': solar, 'inverter_ac': house - grid, 'grid': grid, 'house_total': house}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


@pytest.mark.parametrize('feeders,solar', [(-2000, 5000), (30, 3000)])
def test_additional_generators_count_as_pv_but_not_what_they_draw(feeders, solar):
    with e3dc() as (driver, server):
        server.feeders = feeders
        server.balance()
        assert watts(driver.read({}, NOW))['solar'] == solar


def test_the_grid_meter_can_be_left_to_another_device():
    with e3dc(grid_meter_enabled=False) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 3000, 'inverter_ac': 500}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('register,missing', [
    (40068, {'solar'}), (40070, {'battery_charge', 'battery_discharge'}),
    (40072, {'inverter_ac', 'house_total'}), (40074, {'inverter_ac', 'grid'}), (40083, {'battery_soc'})])
def test_an_impossible_value_is_missing_and_named(register, missing):
    with e3dc() as (driver, server):
        server.set(register, 0x7FFFFFFF)
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_an_empty_answer_is_a_failed_read_but_an_empty_battery_at_night_is_not():
    with e3dc({40083: 0}, solar=0, house=300) as (driver, server):
        assert driver.read({}, NOW).soc == 0
        server.registers.update(dict.fromkeys(range(40068, 40086), 0))
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'invalid_response'


@pytest.mark.parametrize('identity', [{40001: 0x5375}, None], ids=['SunSpec', 'unknown address'])
def test_only_an_e3dc_with_its_own_protocol_is_accepted(identity):
    with e3dc(identity) as (driver, server):
        if identity is None:
            del server.registers[40001]
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and len(server.requests) == 1


def test_backup_power_is_reported_as_the_device_has_said_last():
    with controlled({40084: 0}) as (driver, server, advance):
        # Without backup power, its switch off or not available: that says nothing about the grid. Backup operation
        # then keeps the time it was reported at.
        for second, (status, mode, reported) in enumerate((
                (0, None, None), (4, None, None), (3, None, None), (2, 'grid', 3), (3, 'grid', 4), (4, 'grid', 5),
                (1, 'backup', 6), (3, 'backup', 6), (9, 'backup', 6), (1, 'backup', 9), (2, 'grid', 10))):
            server.registers[40084] = status
            supply = driver.read({}, NOW + timedelta(seconds=second)).power_supply
            assert (supply and (supply.mode, supply.sample)) == (mode and (mode, NOW + timedelta(seconds=reported)))
        # Identified again after an interruption.
        server.registers[40084] = 3
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S)
        assert driver.read({}, NOW).power_supply.mode == 'grid'


def test_only_backup_pauses_the_control_not_a_switch_that_is_off():
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # The whole way of the reading: through the devices of the site and the check of their values.
        config.battery = DeviceSite(ha, [{
            'id': 'one', 'name': 'Home power station', 'kind': 'battery', 'plugin': 'e3dc_modbus', 'grid_source': True,
            'capacity_wh': 13000, 'charge_w': 9000, 'discharge_w': 9000,
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True}}])
        config.battery.batteries[0][1].client = driver.client
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        paused = []
        for clock, status in enumerate((0, 4, 2, 4, 3, 1, 3, 2), 1):
            server.registers[40084] = status
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 5 + [True, True, False]


# Setup

@pytest.mark.parametrize('allowed,expected', [
    ((9000, 6000, 13000), 13000), ((0, 0, 0), None), (None, None)])
def test_the_setup_takes_the_size_but_not_the_powers_of_this_moment(allowed, expected):
    with e3dc() as (driver, server):
        server.allowed = allowed
        server.balance()
        plate = driver.nameplate()
        assert plate == BatteryNameplate(expected, hybrid=True, grid_meter=plate.grid_meter)
        assert not server.writes and not driver.client.connected


@pytest.mark.parametrize('solar,house,hybrid,grid_meter', [(0, 12000, None, True), (3000, 500, True, None)])
def test_the_setup_claims_only_what_is_measured_right_now(solar, house, hybrid, grid_meter):
    with e3dc(solar=solar, house=house) as (driver, _):
        plate = driver.nameplate()
        assert (plate.hybrid, plate.grid_meter) == (hybrid, grid_meter)


# Limits

def test_without_consent_nothing_is_written():
    with e3dc() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('command', [FREE, HOLD, BatteryCommand('limits', 2500, 0), BatteryCommand('limits', 2460, 0)])
def test_limits_the_battery_keeps_by_itself_are_not_written(command):
    with controlled() as (driver, server, advance):
        assert run(driver, server, advance, command, 120) == []
        driver.release({})
        assert not server.writes and server.battery == 2500


@pytest.mark.parametrize('solar,house,command,expected', [
    (0, 800, HOLD, 0), (3000, 500, BatteryCommand('limits', 0, 0), 0), (0, 800, BatteryCommand('limits', 0, 0), 0),
    (3000, 500, BatteryCommand('limits', 1000, 9000), 1000), (0, 3000, BatteryCommand('limits', 9000, 1200), -1200)])
def test_beyond_a_limit_the_battery_power_is_set_and_kept_alive(solar, house, command, expected):
    with controlled(solar=solar, house=house) as (driver, server, advance):
        assert sent(server, driver, command) == power(expected) and server.battery == expected
        # The device drops the power after 30 s: every second cycle repeats it.
        repeated = [(second, SETPOINT, expected) for second in range(10, 61, 10)]
        assert run(driver, server, advance, command, 60) == repeated
        assert server.battery == expected and plugin.RENEW_S + CYCLE_S < plugin.EXPIRY_S / 2


def test_the_power_follows_the_need_of_the_house_and_never_feeds_the_grid():
    limit = BatteryCommand('limits', 9000, 1200)
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(limit, {})
        for house, expected in ((1100, power(-1100)), (1050, []), (900, power(-900)), (3000, power(-1200))):
            server.house = house
            server.balance()
            assert sent(server, driver, limit) == expected


def test_control_goes_back_to_the_device_once_the_need_stays_within_the_limits():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        # Surplus for a moment, or only a little of it: the battery rests or follows, control stays.
        server.solar = 3000
        advance(CYCLE_S)
        assert sent(server, driver, HOLD) == power(2200)
        server.solar = 0
        advance(CYCLE_S)
        assert sent(server, driver, HOLD) == power(0)
        server.solar = 950
        assert (STOP, 1) not in {item[1:] for item in run(driver, server, advance, HOLD, 120)}
        server.solar = 3000
        written = run(driver, server, advance, HOLD, 120)
        assert written[-1] == (CYCLE_S + plugin.END_S, STOP, 1) and server.setpoint is None and server.battery == 2200
        # A cloud: the battery would discharge again. The surplus after it has to last again as well.
        for solar, expected in ((0, power(0)), (3000, power(2200))):
            server.solar = solar
            advance(CYCLE_S)
            assert sent(server, driver, HOLD) == expected


def test_limits_as_high_as_the_battery_end_the_control_also_with_more_surplus():
    with controlled(solar=14000) as (driver, server, advance):
        server.allowed = (4500, 4500, 13000)
        server.balance()
        driver.apply(BatteryCommand('limits', 1000, 4500), {})
        written = run(driver, server, advance, BatteryCommand('limits', 4500, 4500), 60)
        assert written[-1] == (CYCLE_S + plugin.END_S, STOP, 1) and server.battery == 4500


def test_in_a_group_the_share_of_the_common_need_counts():
    with controlled(solar=0, house=3000) as (driver, server, _):
        share = BatteryCommand('limits', 0, 1000, net_demand_w=600)
        assert sent(server, driver, share) == power(-600)


def test_a_small_change_waits_but_resting_does_not():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 9000, 90), {})
        assert [sent(server, driver, BatteryCommand('limits', 9000, limit)) for limit in (60, 120)] == [[], []]
        assert sent(server, driver, HOLD) == power(0)


def test_the_release_ends_the_control_once_and_nothing_stays_in_the_device():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(HOLD, {})
        server.writes.clear()
        driver.release({})
        asked = len(server.requests)
        driver.release({})
        assert len(server.requests) == asked and server.writes == ENDED
        assert server.battery == -800 and driver.limits_held is False


def test_without_home_assistant_the_device_regulates_itself_again():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.EXPIRY_S)
        assert server.battery == -800
        advance(plugin.LAPSED_S - plugin.EXPIRY_S)
        # Back after a pause: there is nothing to end, and the limit is kept anew.
        server.writes.clear()
        driver.release({})
        assert not server.writes and sent(server, driver, HOLD) == power(0)
        advance(plugin.LAPSED_S)
        assert sent(server, driver, FREE) == []


def test_after_a_restart_an_own_charge_lapses_and_is_no_other_control():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        address = {'host': '127.0.0.1', 'port': driver.client.port}
        again = BATTERY_DRIVERS['e3dc_modbus'](None, {**address, 'remote_control': True})
        again.client.pause = 0
        assert run(again, server, advance, FREE, 90) == [] and server.battery == -800
        again.close()


def test_a_lost_answer_is_repeated_in_the_next_cycle_and_ended_by_the_release():
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.errors[SETPOINT] = 'lost'
        for _ in range(2):
            advance(CYCLE_S)
            server.writes.clear()
            with pytest.raises(OSError) as failure:
                driver.apply(HOLD, {})
            assert brief_device_failure(failure.value) and server.writes[-1:] == power(0)
        server.writes.clear()
        driver.release({})
        assert server.writes == ENDED


def test_after_a_release_without_an_answer_a_block_is_sent_anew():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(HOLD, {})
        server.errors[STOP] = 'lost'
        with pytest.raises(OSError):
            driver.release({})
        server.errors.clear()
        assert sent(server, driver, HOLD) == power(0)


# A slow or busy device

@pytest.mark.parametrize('delay', [0, 8, 60, 90])
def test_measurements_that_come_late_neither_end_the_control_nor_look_like_another_one(delay):
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.delay = delay
        run(driver, server, advance, FREE, 2 * delay)
        for command, solar, expected in (
                (HOLD, 0, 0), (HOLD, 3000, 2200), (CHARGE, 0, 4000), (FREE, 0, -800), (CHARGE, 0, 4000), (HOLD, 0, 0),
                (BatteryCommand('limits', 9000, 300), 0, -300)):
            server.solar = solar
            run(driver, server, advance, command, 300)
            assert server.battery == expected
        # Home Assistant stops while the battery charges and comes back at once.
        run(driver, server, advance, CHARGE, 300)
        again = BATTERY_DRIVERS['e3dc_modbus'](None, {'host': '127.0.0.1', 'port': driver.client.port,
                                                      'remote_control': True})
        again.client.pause = 0
        assert run(again, server, advance, FREE, 300) == [] and server.battery == -800
        again.close()


@pytest.mark.parametrize('seed', range(40))
def test_whatever_happens_the_battery_can_discharge_after_the_release(seed):
    chance = Random(seed)
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.delay = chance.choice([0, 8, 60])
        for _ in range(80):
            server.errors.clear()
            if chance.random() < .3:
                server.errors[chance.choice([40068, STOP, SETPOINT])] = chance.choice(['lost', 3, 4, 6])
            server.zeros = chance.random() < .1
            advance(chance.choice([5, 5, 5, 10, 35, 200]))
            command = chance.choice([FREE, HOLD, CHARGE, BatteryCommand('limits', 9000, 300), None])
            try:
                driver.apply(command, {}) if command else driver.release({})
            except GridChargeUnavailable:
                assert command is CHARGE
                continue
            except OSError as error:
                # Nothing else controls the battery here, and only an answer of the device is a refusal.
                assert brief_device_failure(error) or error.reason == 'rejected' and server.errors
                continue
            # A block that is acknowledged is in effect, unless the device still shows an earlier battery power.
            if command is HOLD and not server.delay:
                assert server.battery >= 0
        server.errors.clear()
        server.zeros = 0
        driver.release({})
        assert server.setpoint is None and server.battery == -800


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
@pytest.mark.parametrize('known', [True, False])
def test_a_single_answer_of_zeros_is_a_brief_failure_that_changes_nothing(known, command):
    with controlled(solar=0, house=800) as (driver, server, advance):
        if known:
            driver.apply(command, {})
        before = server.battery
        for operation in (lambda: driver.read({}, NOW), lambda: driver.apply(command, {})):
            advance(CYCLE_S)
            server.writes.clear()
            server.zeros = 1
            with pytest.raises(OSError) as failure:
                operation()
            assert not server.writes and server.battery == before
        assert brief_device_failure(failure.value)
        driver.apply(command, {})


def test_a_refused_measurement_before_a_command_is_a_brief_failure():
    with controlled(solar=0, house=800) as (driver, server, _):
        server.errors[40068] = 4
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and not server.writes


def test_another_device_at_the_address_ends_the_control():
    with controlled({40001: 0x5375}) as (driver, server, _):
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'device_identity' and not brief_device_failure(failure.value)
        assert not server.writes


# Devices and states without control

@pytest.mark.parametrize('errors', [{STOP: 2}, {SETPOINT: 1}, {SETPOINT: 2}],
                         ids=['old firmware', 'no FC16', 'no register'])
def test_a_device_without_battery_control_is_only_read_and_says_so(errors):
    with controlled(solar=0, house=800) as (driver, server, _):
        server.errors.update(errors)
        for command in (HOLD, CHARGE):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {})
            assert failure.value.reason == 'remote_control_missing' and not brief_device_failure(failure.value)
        driver.release({})
        assert not server.writes and driver.read({}, NOW).discharge == 800


def test_in_backup_operation_the_battery_is_left_to_the_device():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(HOLD, {})
        server.registers[40084] = 1
        assert sent(server, driver, HOLD) == ENDED and sent(server, driver, CHARGE) == []


@pytest.mark.parametrize('solar,house,forced,soc,refused', [
    (0, 800, 3000, 50, True), (3000, 500, -2000, 50, True), (0, 800, 3000, 5, False), (3000, 500, 2700, 50, False)],
    ids=['charges from the grid', 'feeds the grid', 'protects an empty battery', 'small overlap'])
def test_a_battery_driven_by_something_else_is_not_commanded(solar, house, forced, soc, refused):
    with controlled({40083: soc}, solar=solar, house=house) as (driver, server, advance):
        server.forced = forced
        assert run(driver, server, advance, FREE, plugin.FOREIGN_S) == []
        advance(CYCLE_S)
        if not refused:
            assert sent(server, driver, FREE) == []
            return
        with pytest.raises(ModbusError) as failure:
            driver.apply(FREE, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes
        server.forced = None
        server.balance()
        driver.apply(FREE, {})


@pytest.mark.parametrize('house,command,forced', [
    (3000, HOLD, -3000), (250, HOLD, -250), (800, HOLD, 400), (3000, BatteryCommand('limits', 9000, 1000), -1400)])
def test_a_battery_that_does_not_follow_its_power_is_reported(house, command, forced):
    # Whether 0 W means a battery at rest is only checked here, on the measured power.
    with controlled(solar=0, house=house) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        run(driver, server, advance, command, plugin.EFFECT_S)
        advance(CYCLE_S)
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert failure.value.reason == 'readback_mismatch' and server.remaining > plugin.EXPIRY_S / 2
        server.forced = None
        server.balance()
        driver.apply(command, {})


@pytest.mark.parametrize('command,forced', [(HOLD, -90), (HOLD, 90), (BatteryCommand('limits', 9000, 1000), -1290),
                                            (BatteryCommand('limits', 9000, 1000), 0)])
def test_a_battery_power_near_or_below_its_limit_is_no_failure(command, forced):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        run(driver, server, advance, command, 3 * plugin.EFFECT_S)


def test_a_brief_deviation_is_no_failure():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        for cycle in range(60):
            server.forced = None if cycle % 10 == 0 else -3000
            run(driver, server, advance, HOLD, CYCLE_S)


def test_the_time_to_follow_starts_anew_when_a_charge_becomes_a_limit():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = -3000
        for command in (CHARGE, HOLD, CHARGE):
            run(driver, server, advance, command, plugin.EFFECT_S)


# Charging from the grid

def test_a_grid_charge_starts_is_kept_alive_follows_the_plan_and_ends():
    with controlled(solar=1000) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == power(4000) and server.battery == 4000 and server.value(40074) == 3500
        assert run(driver, server, advance, CHARGE, 60) == [(second, SETPOINT, 4000) for second in range(10, 61, 10)]
        assert sent(server, driver, BatteryCommand('grid_charge', 4099)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4100)) == power(4100)
        assert sent(server, driver, FREE) == ENDED and server.battery == 500


def test_after_a_grid_charge_a_block_rests_the_battery_at_once():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(CHARGE, {})
        assert sent(server, driver, HOLD) == power(0)


def test_a_charge_is_lowered_at_once_and_raised_from_100_w_on():
    """The limit of the grid connection may be the reason."""
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for watts, written in ((3990, power(3990)), (4040, []), (4090, power(4090))):
            advance(1)
            assert sent(server, driver, BatteryCommand('grid_charge', watts)) == written


def test_a_charge_asks_for_no_more_than_the_battery_takes():
    with controlled(solar=0) as (driver, server, _):
        server.allowed = (3000, 9000, 13000)
        server.balance()
        assert sent(server, driver, CHARGE) == power(3000)


def test_a_tiny_grid_charge_is_a_limit():
    with controlled(solar=0, house=800) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', 99, 9000)) == power(0)


def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


@pytest.mark.parametrize('soc,forced,seconds', [(50, 0, plugin.START_S), (50, -800, plugin.EFFECT_S), (96, 0, None)],
                         ids=['idle', 'discharges', 'nearly full'])
def test_a_charge_without_effect_is_given_up(soc, forced, seconds):
    with controlled({40083: soc}, solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = forced
        if seconds is None:
            run(driver, server, advance, CHARGE, 2 * plugin.START_S)
            return
        run(driver, server, advance, CHARGE, seconds)
        advance(CYCLE_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.writes[-1] == ENDED[0] and server.setpoint is None and not driver.grid_charge_available


@pytest.mark.parametrize('code,final', [(3, True), (4, True), (6, False)])
def test_a_refused_charge_is_tried_again_after_a_pause_and_not_for_ever(code, final):
    with controlled(solar=0) as (driver, server, advance):
        for attempt in range(plugin.ATTEMPTS):
            assert driver.grid_charge_available
            server.errors[SETPOINT] = code
            with pytest.raises(GridChargeUnavailable if final else ModbusError) as failure:
                driver.apply(CHARGE, {})
            assert brief_device_failure(failure.value) is not final
            assert driver.grid_charge_available is not final
            advance(plugin.RETRY_S)
        assert driver.grid_charge_available is not final


def test_a_charge_that_works_clears_the_count_of_failures():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.ATTEMPTS + 1):
            server.errors[SETPOINT] = 3
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            server.errors.clear()
            advance(plugin.RETRY_S)
            run(driver, server, advance, CHARGE, 2 * CYCLE_S)
            driver.release({})
        assert driver.grid_charge_available


@pytest.mark.parametrize('code', [3, 4])
def test_a_refused_change_waits_while_the_power_before_keeps_the_limits(code):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[SETPOINT] = code
        wider = BatteryCommand('limits', 9000, 400)
        for _ in range(2):
            assert sent(server, driver, wider) == [] and server.battery == 0
        server.errors.clear()
        assert sent(server, driver, wider) == power(-400)
        # Without a power that keeps the limits the refusal counts, also when it may just have lapsed.
        server.errors[SETPOINT] = code
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'rejected'
        server.errors.clear()
        driver.apply(HOLD, {})
        server.errors[SETPOINT] = code
        advance(plugin.EXPIRY_S)
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})


@pytest.mark.parametrize('end', [FREE, None], ids=['wider limits', 'charge without effect'])
def test_where_the_end_is_refused_the_power_lapses_by_itself(end):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD if end else CHARGE, {})
        server.errors[STOP] = 4
        if end:
            run(driver, server, advance, end, 120)
        else:
            server.forced = -800
            run(driver, server, advance, CHARGE, plugin.EFFECT_S)
            advance(CYCLE_S)
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            advance(plugin.EXPIRY_S)
        assert server.setpoint is None and server.battery == -800


def test_a_release_the_device_refuses_stays_unconfirmed_until_the_power_has_lapsed():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[STOP] = 4
        for seconds in (0, plugin.EXPIRY_S):
            advance(seconds)
            with pytest.raises(ModbusError):
                driver.release({})
        # The command may have reached the device later than it was sent.
        advance(plugin.LAPSED_S - plugin.EXPIRY_S)
        driver.release({})
        assert server.battery == -800


def test_a_refused_limit_leaves_the_power_before_in_effect():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(HOLD, {})
        server.errors[SETPOINT] = 6
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 9000, 400), {})
        server.writes.clear()
        driver.release({})
        assert server.writes == ENDED


@pytest.mark.parametrize('allowed,expected', [((9000, 6000, 13000), (9000, 6000)), (None, None)])
def test_the_powers_for_the_planning_are_those_of_the_battery(allowed, expected):
    with controlled() as (driver, server, _):
        server.allowed = allowed
        server.balance()
        assert driver.power_limits({}) == expected


def test_every_write_is_reported_in_watts_with_its_name():
    with controlled(solar=0, house=3000) as (driver, _, _):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        driver.apply(BatteryCommand('limits', 9000, 1000), {})
        driver.release({})
        assert reported == [('power_setpoint', -1000), ('power_setpoint_active', 1)]


def test_the_device_gets_time_between_two_requests():
    driver = BATTERY_DRIVERS['e3dc_modbus'](None, {'host': '192.0.2.10'})
    assert driver.client.pause == .1 and driver.device_key == 'modbus:192.0.2.10:502:1'
