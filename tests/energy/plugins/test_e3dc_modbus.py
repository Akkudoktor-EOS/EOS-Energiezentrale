"""E3/DC home power stations: register profile, limits and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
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
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.e3dc_modbus import SETPOINT, STOP, e3dc

FREE, HOLD = BatteryCommand('limits', 9000, 9000), BatteryCommand('block_discharge', 9000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
SUPPORT = BatteryCommand('limits', 0, 9000, required_discharge_w=880)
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
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            e3dc(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds):
            now[0] += seconds
            server.tick(seconds)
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
    (40068, {'solar'}), (40076, {'solar'}), (40070, {'battery_charge', 'battery_discharge'}),
    (40072, {'inverter_ac', 'house_total'}), (40074, {'inverter_ac', 'grid'}), (40083, {'battery_soc'})])
def test_an_impossible_value_is_missing_and_named_and_backup_is_reported_all_the_same(register, missing):
    with e3dc() as (driver, server):
        server.set(register, 0x7FFFFFFF)
        server.registers[40084] = 1
        value = driver.read({}, NOW)
        assert (value.power_supply.mode, value.power_supply.sample) == ('backup', NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)
        assert all(problem['address'] == register for problem in driver._source_problems.values())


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
        # Without backup power, its switch off, not available or unknown: that says nothing about the grid, and the
        # last report keeps its time.
        for second, (status, mode, reported) in enumerate((
                (0, None, None), (4, None, None), (3, None, None), (2, 'grid', 3), (3, 'grid', 3), (4, 'grid', 3),
                (0, 'grid', 3), (9, 'grid', 3), (1, 'backup', 8), (3, 'backup', 8), (9, 'backup', 8),
                (1, 'backup', 11), (2, 'grid', 12))):
            server.registers[40084] = status
            supply = driver.read({}, NOW + timedelta(seconds=second)).power_supply
            assert (supply and (supply.mode, supply.sample)) == (mode and (mode, NOW + timedelta(seconds=reported)))
        # Identified again after an interruption.
        server.registers[40084] = 3
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S)
        assert driver.read({}, NOW + timedelta(seconds=13)).power_supply.mode == 'grid'


@contextmanager
def paused(server, driver):
    """Whether control pauses after a reading with this backup status, this many seconds later."""
    with temporary_project_directory() as directory:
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
        clock = 1

        def tick(status, seconds=1):
            nonlocal clock
            clock += seconds
            now = NOW + timedelta(seconds=clock)
            ha.states.return_value = ControllerCase.states(when=now)
            server.registers[40084] = status
            app.tick(now, clock)
            return app.backup_paused
        yield tick


def test_only_backup_pauses_the_control_not_a_switch_that_is_off():
    with controlled() as (driver, server, _), paused(server, driver) as tick:
        assert [tick(status) for status in (0, 4, 2, 4, 3, 1, 3, 2)] == [False] * 5 + [True, True, False]


@pytest.mark.parametrize('status', [0, 3, 4, 9])
def test_after_a_gap_only_a_new_report_of_the_grid_counts(status):
    """E3/DC does not say that 3 (not available) and 4 (its switch is off) cannot appear while the grid is down."""
    with controlled() as (driver, server, _), paused(server, driver) as tick:
        assert [tick(2), tick(status, 60), tick(2, 60)] == [False] * 3
        assert [tick(status, 130), tick(status, 5), tick(2, 5), tick(2, 5)] == [True, True, False, False]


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


@pytest.mark.parametrize('register,hybrid,grid_meter', [(40068, None, True), (40074, True, None)])
def test_the_setup_claims_nothing_from_an_impossible_value(register, hybrid, grid_meter):
    with e3dc(solar=3000, house=13000) as (driver, server):
        server.set(register, 0x7FFFFFFF)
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


@pytest.mark.parametrize('cycle,longest', [(2.6, 10.4), (5, 10), (7.9, 15.8), (11, 11)])
def test_the_power_is_renewed_in_time_whatever_the_cycle_of_control(cycle, longest):
    with controlled(solar=0, house=800) as (driver, server, advance):
        written = []
        for number in range(40):
            advance(cycle)
            server.writes.clear()
            driver.apply(HOLD, {})
            written += [number * cycle] * len(server.writes)
            assert server.battery == 0
        assert max(later - sooner for sooner, later in zip(written, written[1:])) == pytest.approx(longest)
        assert 2 * longest < plugin.EXPIRY_S + cycle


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


def test_a_limited_charge_from_pv_ends_with_the_sun():
    limit = BatteryCommand('limits', 1000, 9000)
    with controlled(grid_charge_supported=False) as (driver, server, advance):
        driver.apply(limit, {})
        for solar, expected in ((1450, 950), (1440, 940), (540, 40), (490, -10), (300, -200), (0, -500)):
            server.solar = solar
            advance(1)
            driver.apply(limit, {})
            # Whatever the change: no more than the sun gives, from the next cycle on.
            assert server.battery <= max(0, solar - server.house) and server.setpoint == expected
        # Nobody commands any more.
        server.solar = 3000
        advance(1)
        driver.apply(limit, {})
        server.solar = 0
        advance(plugin.EXPIRY_S)
        assert server.battery == -500


def test_limits_as_high_as_the_battery_end_the_control_also_with_more_surplus():
    with controlled(solar=14000) as (driver, server, advance):
        server.allowed = (4500, 4500, 13000)
        server.balance()
        driver.apply(BatteryCommand('limits', 1000, 4500), {})
        written = run(driver, server, advance, BatteryCommand('limits', 4500, 4500), 60)
        assert written[-1] == (CYCLE_S + plugin.END_S, STOP, 1) and server.battery == 4500


@pytest.mark.parametrize('before,after', [((3000, 500), (0, 12000)), ((0, 12000), (14000, 500))],
                         ids=['charge limited, then a large need', 'discharge limited, then a large surplus'])
def test_a_limit_that_no_longer_matters_ends_although_the_other_side_is_at_its_most(before, after):
    limit = BatteryCommand('limits', 1000, 9000) if before[0] else BatteryCommand('limits', 9000, 1000)
    with controlled(solar=before[0], house=before[1]) as (driver, server, advance):
        driver.apply(limit, {})
        assert server.setpoint is not None
        server.solar, server.house = after
        run(driver, server, advance, limit, 60)
        assert server.setpoint is None


def test_a_device_that_does_not_say_what_its_battery_can_do_keeps_the_limit():
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.allowed = None
        server.balance()
        run(driver, server, advance, HOLD, 120)
        assert server.setpoint == 0


def test_in_a_group_the_share_of_the_common_need_counts():
    with controlled(solar=0, house=3000) as (driver, server, _):
        share = BatteryCommand('limits', 0, 1000, net_demand_w=600)
        assert sent(server, driver, share) == power(-600)


def test_the_only_storage_goes_by_what_it_measures_right_before_the_command():
    with controlled(solar=3000, house=800) as (driver, server, _):
        # Control passes on the need it has read at the beginning of the cycle.
        value = driver.read({}, NOW)
        need = value.measurements['grid'].value + value.discharge - value.charge
        server.solar = 1300
        server.balance()
        assert sent(server, driver, BatteryCommand('limits', 300, 9000, net_demand_w=need)) == power(300)
        server.solar = 900
        server.balance()
        assert sent(server, driver, BatteryCommand('limits', 300, 9000, net_demand_w=need)) == power(100)


def test_without_the_own_grid_meter_the_common_need_counts():
    limit = BatteryCommand('limits', 1000, 500)
    with controlled(grid_meter_enabled=False) as (driver, server, advance):
        assert driver.uses_dispatch_context
        # At its own meter there is a surplus of 2500 W. Without a common need the battery rests.
        for need, expected in ((500, -500), (None, 0), (-700, 700)):
            assert sent(server, driver, replace(limit, net_demand_w=need)) == power(expected)
        # Unknown does not mean that it is within the limits, also where the own meter shows no need at all.
        server.solar = server.house
        for part in (limit, replace(limit, charge_w=9000), replace(limit, discharge_w=9000)):
            assert {item[1:] for item in run(driver, server, advance, part, 120)} == {(SETPOINT, 0)}


def test_another_grid_meter_does_not_end_a_limit_the_device_would_not_keep_by_its_own_one():
    hold = replace(HOLD, net_demand_w=-600)
    with controlled(solar=0, house=800, grid_meter_enabled=False) as (driver, server, advance):
        run(driver, server, advance, hold, 120)
        assert server.setpoint == 600 and (STOP, 1) not in server.writes
        # Neither is enough alone.
        server.solar = 3000
        run(driver, server, advance, replace(hold, net_demand_w=600), 60)
        assert server.setpoint == 0
        run(driver, server, advance, hold, 60)
        assert server.setpoint is None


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


@pytest.mark.parametrize('restarted', [False, True])
def test_a_charge_that_has_lapsed_but_is_still_shown_does_not_count_as_a_kept_block(restarted):
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.delay = 60
        run(driver, server, advance, CHARGE, 120)
        if restarted:
            driver = BATTERY_DRIVERS['e3dc_modbus'](None, {'host': '127.0.0.1', 'port': driver.client.port,
                                                           'remote_control': True})
            driver.client.pause = 0
        advance(plugin.LAPSED_S)
        assert server.value(40070) == -800 and driver.read({}, NOW).charge == 4000
        assert sent(server, driver, HOLD) == power(0)
        driver.close()


@pytest.mark.parametrize('solar,charge', [(3000, 9000), (10000, 0)], ids=['surplus', 'full battery'])
def test_after_a_battery_power_has_lapsed_a_limit_the_device_keeps_needs_no_command(solar, charge):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.solar, server.allowed = solar, (charge, 9000, 13000)
        advance(plugin.LAPSED_S)
        assert sent(server, driver, BatteryCommand('block_discharge', 5000, 0)) == []


@pytest.mark.parametrize('answer', ['lost', 'garbled', 'gateway'])
def test_a_command_without_a_valid_answer_is_repeated_in_the_next_cycle_and_ended_by_the_release(answer):
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.errors[SETPOINT] = answer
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
                server.errors[chance.choice([40068, STOP, SETPOINT])] = chance.choice(['lost', 'unheard', 3, 4, 6])
            server.zeros = chance.random() < .1
            server.solar = chance.choice([0, 0, 1000, 3000])
            # Now and then the battery is cold, full or empty.
            server.allowed = (*chance.choice([(9000, 9000)] * 5 + [(300, 300), (0, 9000), (9000, 0)]), 13000)
            advance(chance.choice([2.6, 5, 5, 11, 35, 200]))
            command = chance.choice([FREE, HOLD, CHARGE, BatteryCommand('limits', 1000, 300), SUPPORT, None])
            try:
                driver.apply(command, {}) if command else driver.release({})
            except GridChargeUnavailable:
                assert command is CHARGE
                continue
            except OSError as error:
                # Nothing else controls the battery here, and only an answer of the device is a refusal.
                assert (brief_device_failure(error) or command is SUPPORT and error.reason == 'support_unavailable'
                        or server.errors and error.reason == ('command_refused' if command else 'rejected'))
                continue
            # What is acknowledged is in effect, unless the device still shows an earlier battery power.
            if not server.delay:
                assert command is not HOLD or server.battery >= 0
                assert command is CHARGE or server.battery <= max(0, server.solar - 800) + plugin.TOLERANCE_W
        server.errors.clear()
        server.zeros = server.solar = 0
        server.allowed = (9000, 9000, 13000)
        server.balance()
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


@pytest.mark.parametrize('register,words', [(40070, (0, 0x8000)), (40074, (0xFFFF, 0x7FFF)), (40083, (0xFFFF,))],
                         ids=['battery', 'grid', 'state of charge'])
@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE, BatteryCommand('limits', 1000, 1000)])
def test_nothing_is_commanded_on_an_impossible_measurement(command, register, words):
    with controlled(solar=0, house=800) as (driver, server, _):
        server.registers.update(enumerate(words, register))
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert brief_device_failure(failure.value) and pauses_control(failure.value) and not server.writes
        server.registers[40083] = 50
        server.balance()
        driver.apply(command, {})


def test_a_refused_measurement_before_a_command_is_a_brief_failure():
    with controlled(solar=0, house=800) as (driver, server, _):
        server.errors[40068] = 4
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and pauses_control(failure.value) and not server.writes


@pytest.mark.parametrize('register', [40202, STOP], ids=['limits of the battery', 'remote control'])
@pytest.mark.parametrize('code', [3, 4, 'garbled'])
def test_a_refused_read_before_a_command_is_no_refused_charge(register, code):
    with controlled(solar=0, house=800) as (driver, server, _):
        server.errors[register] = code
        for _ in range(plugin.ATTEMPTS):
            with pytest.raises(OSError) as failure:
                driver.apply(CHARGE, {})
            assert brief_device_failure(failure.value) and pauses_control(failure.value) and not server.writes
        server.errors.clear()
        assert sent(server, driver, CHARGE) == power(4000)


@pytest.mark.parametrize('register,before,operation', [
    (40001, None, 'power_limits'), (40202, None, 'power_limits'), (40202, HOLD, 'apply'), (40001, HOLD, 'release')])
def test_a_refused_read_is_a_brief_failure_wherever_it_happens(register, before, operation):
    with controlled(solar=0, house=800) as (driver, server, advance):
        if before:
            run(driver, server, advance, before, modbus_device.IDENTITY_RECHECK_S - CYCLE_S)
        if operation == 'release':
            driver.client.close()
            advance(2 * CYCLE_S)
        server.errors[register] = 4
        server.writes.clear()
        with pytest.raises(OSError) as failure:
            getattr(driver, operation)(*(() if operation != 'apply' else (before,)), {})
        assert brief_device_failure(failure.value) and not server.writes


@pytest.mark.parametrize('register,value', [(40202, -4000), (40204, 9000), (40202, 2000000), (40208, -13000)])
def test_impossible_powers_of_the_battery_are_not_used(register, value):
    with controlled(solar=0, house=800) as (driver, server, _):
        server.set(register, value)
        for operation in (lambda: driver.apply(CHARGE, {}), lambda: driver.power_limits({})):
            with pytest.raises(OSError) as failure:
                operation()
            assert brief_device_failure(failure.value) and not server.writes


def test_another_device_at_the_address_ends_the_control():
    with controlled({40001: 0x5375}) as (driver, server, _):
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'device_identity' and not brief_device_failure(failure.value)
        assert not server.writes


def test_an_empty_identification_before_the_end_of_a_block_is_a_brief_failure():
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, server, advance, HOLD, modbus_device.IDENTITY_RECHECK_S - CYCLE_S)
        driver.client.close()
        advance(2 * CYCLE_S)
        server.writes.clear()
        server.zeros = 2
        with pytest.raises(OSError) as failure:
            driver.release({})
        assert brief_device_failure(failure.value) and not server.writes
        driver.release({})
        assert server.writes == ENDED


def test_the_release_writes_nothing_to_another_device_at_the_address():
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, server, advance, HOLD, modbus_device.IDENTITY_RECHECK_S - CYCLE_S)
        driver.client.close()
        advance(2 * CYCLE_S)
        server.registers[40001] = 0x5375
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.release({})
        assert failure.value.reason == 'device_identity' and not server.writes
        advance(plugin.LAPSED_S)
        driver.release({})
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


def test_in_backup_operation_the_battery_is_left_to_the_device_and_no_command_counts_as_done():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(HOLD, {})
        server.registers[40084] = 1
        # The device may refuse the end of the battery power at first.
        for command, code, expected in ((HOLD, 4, []), (HOLD, None, ENDED), (CHARGE, None, []), (SUPPORT, None, [])):
            server.writes.clear()
            server.errors[STOP] = code
            # A vehicle that counts on the battery must not start.
            with pytest.raises(OSError) as failure:
                driver.apply(command, {})
            assert brief_device_failure(failure.value) and pauses_control(failure.value)
            assert server.writes == expected


@pytest.mark.parametrize('allowed,done', [
    ((9000, 9000, 13000), True), ((9000, 880, 13000), True), ((9000, 800, 13000), False), ((9000, 0, 13000), False),
    (None, True)])
def test_a_support_the_battery_cannot_give_is_refused_and_ends_nothing_else(allowed, done):
    with controlled(solar=0, house=300) as (driver, server, _):
        server.allowed = allowed
        server.balance()
        assert driver.uses_dispatch_context
        if done:
            driver.apply(SUPPORT, {})
            return
        with pytest.raises(ModbusError) as failure:
            driver.apply(SUPPORT, {})
        assert failure.value.reason == 'support_unavailable' and not server.writes
        # Control ends the support alone and at once, unlike after a lost connection.
        assert not pauses_control(failure.value) and not brief_device_failure(failure.value)
        server.allowed = (9000, 9000, 13000)
        server.balance()
        assert sent(server, driver, HOLD) == power(0)


@pytest.mark.parametrize('code', [5, 6])
@pytest.mark.parametrize('command', [HOLD, CHARGE, None])
def test_a_device_that_stays_busy_pauses_control(command, code):
    with controlled(solar=0, house=800) as (driver, server, advance):
        if command is None:
            driver.apply(HOLD, {})
        server.errors[SETPOINT if command else STOP] = code
        for _ in range(3):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {}) if command else driver.release({})
            assert pauses_control(failure.value) and brief_device_failure(failure.value)
            advance(CYCLE_S)
        server.errors.clear()
        driver.apply(command or HOLD, {})
        assert server.setpoint == (4000 if command is CHARGE else 0)


@pytest.mark.parametrize('trouble', ['lost', 'unheard'])
def test_a_write_without_an_answer_keeps_its_own_cause(trouble):
    with controlled(solar=0, house=800) as (driver, server, _):
        server.errors[SETPOINT] = trouble
        with pytest.raises((OSError, ModbusError)) as failure:
            driver.apply(HOLD, {})
        assert pauses_control(failure.value) and not isinstance(failure.value, modbus_device.ModbusReadError)


@pytest.mark.parametrize('solar,house,forced,soc,refused', [
    (0, 800, 3000, 50, True), (3000, 500, -2000, 50, True), (0, 800, 3000, 5, False), (3000, 500, 2700, 50, False)],
    ids=['charges from the grid', 'feeds the grid', 'protects an empty battery', 'small overlap'])
def test_a_battery_driven_by_something_else_is_not_commanded(solar, house, forced, soc, refused):
    with controlled({40083: soc}, solar=solar, house=house) as (driver, server, advance):
        server.forced = forced
        assert run(driver, server, advance, FREE, plugin.EFFECT_S) == []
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


@pytest.mark.parametrize('before', [None, FREE, HOLD, CHARGE], ids=['start', 'free', 'block', 'charge'])
def test_no_charge_is_started_while_something_else_charges_the_battery(before):
    with controlled(solar=0, house=800) as (driver, server, advance):
        if before:
            run(driver, server, advance, before, 2 * CYCLE_S)
        # Out of touch: an own power has lapsed long ago.
        advance(600)
        server.forced = 3800
        server.balance()
        server.writes.clear()
        for _ in range(3):
            advance(CYCLE_S)
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            driver.apply(HOLD, {})
        assert not server.writes
        server.forced = None
        advance(CYCLE_S)
        assert sent(server, driver, CHARGE) == power(4000)


@pytest.mark.parametrize('solar,forced,instead', [
    (3000, -3000, HOLD), (0, 3000, BatteryCommand('block_discharge', 1000, 0))], ids=['discharges', 'charges'])
def test_an_own_block_does_not_hide_what_something_else_does(solar, forced, instead):
    with controlled(solar=solar) as (driver, server, advance):
        server.forced = forced
        with pytest.raises(ModbusError) as failure:
            for _ in range(plugin.EFFECT_S // CYCLE_S + 1):
                advance(CYCLE_S)
                with pytest.raises(GridChargeUnavailable):
                    driver.apply(CHARGE, {})
                driver.apply(instead, {})
        assert failure.value.reason == 'forcible_foreign' and (SETPOINT, 4000) not in server.writes
        # The command of the other control is not ended by the release, and stays known after it.
        server.writes.clear()
        driver.release({})
        advance(CYCLE_S)
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        assert not server.writes
        server.forced = None
        server.balance()
        assert sent(server, driver, CHARGE) == power(4000)


@pytest.mark.parametrize('certain,forced,status,expected', [
    (False, 3000, 2, []), (True, None, 2, ENDED), (True, 3000, 1, [])],
    ids=['certain only now', 'over by now', 'not seen in backup operation'])
def test_the_release_looks_once_more_whether_something_else_drives_the_battery(certain, forced, status, expected):
    with controlled() as (driver, server, advance):
        server.forced = 3000
        limit = BatteryCommand('block_discharge', 1000, 0)
        run(driver, server, advance, FREE, CYCLE_S)
        run(driver, server, advance, limit, plugin.EFFECT_S - CYCLE_S)
        advance(CYCLE_S)
        if certain:
            with pytest.raises(ModbusError):
                driver.apply(limit, {})
        server.forced, server.registers[40084] = forced, status
        if status == 1:
            server.solar = 3500
        server.balance()
        server.writes.clear()
        driver.release({})
        assert server.writes == expected


@pytest.mark.parametrize('error', [3, 'garbled'])
def test_the_release_needs_no_measurement(error):
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(HOLD, {})
        server.writes.clear()
        server.errors[40068] = error
        driver.release({})
        assert server.writes == ENDED


def test_the_release_of_a_device_that_does_not_answer_fails_and_is_tried_again():
    with controlled(solar=0, house=800) as (driver, server, _):
        driver.apply(HOLD, {})
        server.writes.clear()
        server.errors[40068] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.release({})
        assert brief_device_failure(failure.value) and not server.writes
        server.errors.clear()
        driver.release({})
        assert server.writes == ENDED


def test_another_control_that_begins_during_an_own_block_is_not_ended():
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, server, advance, HOLD, 60)
        server.forced = 3000
        with pytest.raises(ModbusError) as failure:
            run(driver, server, advance, HOLD, plugin.EFFECT_S + 2 * CYCLE_S)
        assert failure.value.reason == 'forcible_foreign'
        server.writes.clear()
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('before,forced', [(HOLD, -3800), (CHARGE, 6000), (CHARGE, -3800)])
def test_only_what_fits_an_own_power_of_before_counts_as_shown_late(before, forced):
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, server, advance, before, 10)
        driver.release({})
        server.forced = forced
        advance(CYCLE_S)
        server.writes.clear()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


@pytest.mark.parametrize('pause', [0, 10])
def test_an_own_charge_that_is_shown_late_does_not_stop_the_next_one(pause):
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.delay = 60
        run(driver, server, advance, CHARGE, 120)
        run(driver, server, advance, HOLD, pause)
        driver.release({})
        driver.apply(CHARGE, {})
        run(driver, server, advance, CHARGE, 2 * plugin.EFFECT_S)


def test_what_was_seen_before_a_long_pause_does_not_count_as_another_control():
    with controlled(solar=0, house=800) as (driver, server, advance):
        for _ in range(2):
            # The battery follows the house a moment late.
            server.forced = 3000
            advance(CYCLE_S)
            driver.apply(FREE, {})
            driver.release({})
            advance(3600)


@pytest.mark.parametrize('house,command,forced', [
    (3000, HOLD, -3000), (250, HOLD, -250), (3000, BatteryCommand('limits', 9000, 1000), -1400),
    (3000, BatteryCommand('limits', 9000, 300), -450)])
def test_a_battery_that_does_not_follow_its_power_is_reported(house, command, forced):
    # Whether 0 W means a battery at rest is only checked here, on the measured power.
    with controlled(solar=0, house=house) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        run(driver, server, advance, command, plugin.EFFECT_S)
        advance(CYCLE_S)
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert failure.value.reason == 'readback_mismatch'
        server.forced = None
        server.balance()
        driver.apply(command, {})


@pytest.mark.parametrize('command,solar', [(HOLD, 3300), (FREE, 0)], ids=['surplus', 'no limit'])
def test_a_battery_that_does_not_follow_gets_no_other_power_but_is_released(command, solar):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -150
        run(driver, server, advance, HOLD, plugin.EFFECT_S)
        advance(CYCLE_S)
        for again in (HOLD, BatteryCommand('limits', 9000, 400), CHARGE):
            server.writes.clear()
            with pytest.raises(ModbusError) as failure:
                driver.apply(again, {})
            assert failure.value.reason == 'readback_mismatch' and not server.writes
        server.solar = solar
        server.balance()
        assert sent(server, driver, command) == ENDED


@pytest.mark.parametrize('command,forced', [(HOLD, -90), (HOLD, 90), (BatteryCommand('limits', 9000, 1000), -1090),
                                            (BatteryCommand('limits', 9000, 2500), -2740),
                                            (BatteryCommand('limits', 9000, 1000), 0)])
def test_a_battery_power_near_or_below_its_limit_is_no_failure(command, forced):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        run(driver, server, advance, command, 3 * plugin.EFFECT_S)


@pytest.mark.parametrize('before,command,low', [
    ('charge', HOLD, 0), ('charge', FREE, -800), ('charge', BatteryCommand('limits', 1000, 9000), -800),
    ('charge', BatteryCommand('grid_charge', 1000), 1000),
    # A charge from before a restart, and one from PV.
    ('restart', HOLD, 0), ('restart', FREE, -800), ('restart', BatteryCommand('limits', 1000, 9000), -800),
    ('pv', BatteryCommand('limits', 1000, 9000), 1000), ('pv', BatteryCommand('limits', 0, 0), 0)])
def test_a_battery_that_comes_down_slowly_follows_its_power(before, command, low):
    with controlled(solar=5800 if before == 'pv' else 0, house=800) as (driver, server, advance):
        if before == 'charge':
            run(driver, server, advance, BatteryCommand('grid_charge', 5000), 60)
        for second in range(0, 900, CYCLE_S):
            # As fast as a real hybrid inverter of another maker.
            server.forced = max(low, 5000 - 8 * second)
            run(driver, server, advance, command, CYCLE_S)
        assert server.battery == low


@pytest.mark.parametrize('command,reason', [
    (HOLD, 'readback_mismatch'), (FREE, 'forcible_foreign'),
    (BatteryCommand('grid_charge', 1000), 'grid_charge_disabled')])
@pytest.mark.parametrize('fallen', [0, 1600])
def test_a_battery_that_no_longer_comes_down_does_not_follow_its_power(command, reason, fallen):
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, server, advance, BatteryCommand('grid_charge', 5000), 60)
        for second in range(0, fallen // 8, CYCLE_S):
            server.forced = 5000 - 8 * second
            run(driver, server, advance, command, CYCLE_S)
        with pytest.raises((ModbusError, GridChargeUnavailable)) as failure:
            for second in range(0, 600, CYCLE_S):
                # Up and down around the same power.
                server.forced = 5000 - fallen + (200 if second % 10 else -200)
                run(driver, server, advance, command, CYCLE_S)
        assert failure.value.reason == reason
        # Since it came down last, an own power may be shown for a while.
        longest = plugin.SHOWN_S + plugin.EFFECT_S
        assert longest - 30 <= second <= longest + 2 * CYCLE_S


def test_a_charge_goes_on_while_the_battery_briefly_takes_more():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for forced, seconds in ((4400, 60), (None, 10), (4400, 60)):
            server.forced = forced
            run(driver, server, advance, CHARGE, seconds)
        assert server.setpoint == 4000


def test_a_battery_that_ignores_its_limit_is_reported_until_it_is_released():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -800
        run(driver, server, advance, HOLD, plugin.EFFECT_S)
        # Also after the power has lapsed, and with cycles of any length.
        for seconds in (5, 10, 10, 10, 10, 30, 70):
            advance(seconds)
            server.writes.clear()
            with pytest.raises(ModbusError) as failure:
                driver.apply(HOLD, {})
            assert failure.value.reason == 'readback_mismatch' and not server.writes
        driver.release({})
        assert sent(server, driver, HOLD) == power(0)


@pytest.mark.parametrize('pauses,ended', [([CYCLE_S], ENDED), ([CYCLE_S, plugin.LAPSED_S, plugin.SHOWN_S], [])])
def test_a_battery_that_ignored_its_limit_may_get_another_one_once_it_keeps_it_by_itself(pauses, ended):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -800
        run(driver, server, advance, HOLD, plugin.EFFECT_S)
        for seconds in pauses:
            advance(seconds)
            with pytest.raises(ModbusError):
                driver.apply(HOLD, {})
        assert sent(server, driver, FREE) == ended and sent(server, driver, FREE) == []
        assert sent(server, driver, HOLD) == power(0)


def test_an_own_charge_of_before_does_not_hide_another_control_during_a_block():
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, server, advance, CHARGE, 60)
        driver.release({})
        advance(600)
        driver.apply(HOLD, {})
        server.forced = 3800
        with pytest.raises(ModbusError) as failure:
            run(driver, server, advance, HOLD, plugin.EFFECT_S + 2 * CYCLE_S)
        assert failure.value.reason == 'forcible_foreign'


def test_only_what_is_measured_counts_as_time():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = 3000
        run(driver, server, advance, HOLD, plugin.EFFECT_S - CYCLE_S)
        # Nothing is known of the time after the last reading.
        server.errors[40068] = 3
        advance(2 * CYCLE_S)
        server.writes.clear()
        driver.release({})
        assert server.writes == ENDED


@pytest.mark.parametrize('other', [-500, 60])
def test_a_charge_that_never_begins_is_given_up_whatever_the_battery_does_instead(other):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        outcomes = []
        for cycle in range(2 * plugin.START_S // CYCLE_S):
            server.forced = other if cycle // 6 % 2 else 0
            advance(CYCLE_S)
            try:
                driver.apply(CHARGE, {})
            except GridChargeUnavailable:
                outcomes.append((cycle + 1) * CYCLE_S)
                break
        assert outcomes == [plugin.START_S + CYCLE_S]


@pytest.mark.parametrize('delay', [0, 60])
def test_a_charge_that_is_lowered_again_and_again_and_shown_late_is_no_failure(delay):
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.delay = delay
        run(driver, server, advance, CHARGE, 120)
        for watts in [*range(4000, 400, -400), *range(400, 4000, 400)] * 2:
            run(driver, server, advance, replace(CHARGE, charge_w=watts), 30)
        assert server.setpoint == watts


def test_a_suspected_other_control_is_known_before_a_charge_is_asked_for():
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.forced = 3000
        advance(CYCLE_S)
        assert driver.grid_charge_available
        driver.apply(FREE, {})
        assert not driver.grid_charge_available
        server.forced = None
        advance(CYCLE_S)
        driver.apply(HOLD, {})
        assert driver.grid_charge_available
        # An own charge goes on until it is certain.
        driver.apply(CHARGE, {})
        server.forced = -3000
        run(driver, server, advance, CHARGE, 60)
        assert driver.grid_charge_available


def test_a_report_of_the_grid_right_before_a_command_has_its_time_as_well():
    with controlled({40084: 3}) as (driver, server, _):
        assert driver.read({}, datetime.now(timezone.utc)).power_supply is None
        server.registers[40084] = 2
        driver.apply(FREE, {})
        server.registers[40084] = 3
        now = datetime.now(timezone.utc)
        supply = driver.read({}, now).power_supply
        assert supply.mode == 'grid' and now - supply.sample < timedelta(minutes=1)


def test_a_brief_deviation_is_no_failure():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        for cycle in range(60):
            server.forced = None if cycle % 10 == 0 else -3000
            run(driver, server, advance, HOLD, CYCLE_S)


def test_a_refused_charge_does_not_hide_that_the_battery_ignores_its_limit():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        run(driver, server, advance, HOLD, plugin.EFFECT_S)
        server.errors[SETPOINT] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        server.errors.clear()
        advance(CYCLE_S)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'readback_mismatch'


def test_the_time_to_follow_starts_anew_when_a_charge_becomes_a_limit():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = -3000
        for command in (CHARGE, HOLD, CHARGE):
            run(driver, server, advance, command, plugin.EFFECT_S - CYCLE_S)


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


def test_a_limit_asks_for_no_more_than_the_battery_can_do_at_present():
    limit = BatteryCommand('limits', 9000, 1000)
    with controlled(solar=0, house=3000) as (driver, server, _):
        for allowed, solar, expected in (((9000, 9000), 0, -1000), ((9000, 500), 0, -500), ((400, 9000), 9000, 400)):
            server.allowed, server.solar = (*allowed, 13000), solar
            server.balance()
            assert sent(server, driver, limit) == power(expected)


@pytest.mark.parametrize('missing', [{}, dict.fromkeys(range(40202, 40210), 0)], ids=['no registers', 'only zeros'])
def test_powers_of_the_battery_that_are_no_longer_reported_do_not_raise_a_charge(missing):
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.allowed = (1000, 9000, 13000)
        server.balance()
        assert sent(server, driver, CHARGE) == power(1000)
        advance(CYCLE_S)
        before = {register: server.registers.pop(register) for register in range(40202, 40210)}
        server.registers.update(missing)
        for command in (CHARGE, BatteryCommand('limits', 9000, 9000)):
            with pytest.raises(OSError) as failure:
                sent(server, driver, command)
            assert brief_device_failure(failure.value) and not server.writes and server.battery == 1000
        server.registers.update(before)
        advance(CYCLE_S)
        assert sent(server, driver, CHARGE) == power(1000)


def test_a_device_that_has_never_reported_the_powers_of_its_battery_charges_as_asked():
    with controlled(solar=0, house=800) as (driver, server, _):
        server.allowed = (0, 0, 0)
        server.balance()
        for watts in 4000, 3000:
            assert sent(server, driver, BatteryCommand('grid_charge', watts)) == power(watts)
            assert driver.power_limits({}) is None


def test_powers_of_the_battery_count_also_without_its_capacity():
    with controlled(solar=0, house=800) as (driver, server, _):
        server.allowed = (1000, 1000, 0)
        server.balance()
        assert sent(server, driver, CHARGE) == power(1000) and driver.nameplate().capacity_wh is None


def test_a_battery_that_takes_nothing_is_not_charged_and_a_full_one_is_no_failure():
    with controlled(solar=0, house=800) as (driver, server, advance):
        server.allowed = (0, 9000, 13000)
        server.balance()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert sent(server, driver, HOLD) == power(0) and driver.grid_charge_available
        server.registers[40083] = plugin.FULL_SOC
        run(driver, server, advance, CHARGE, 2 * plugin.START_S)
        server.registers[40083], server.allowed = 50, (9000, 9000, 13000)
        server.balance()
        assert sent(server, driver, CHARGE) == power(4000)


def test_a_full_battery_does_not_clear_the_count_of_failures():
    with controlled(solar=0) as (driver, server, advance):
        for attempt in range(plugin.ATTEMPTS):
            server.registers[40083], server.allowed = plugin.FULL_SOC, (0, 9000, 13000)
            server.balance()
            run(driver, server, advance, CHARGE, 60)
            driver.release({})
            server.registers[40083], server.allowed = 50, (9000, 9000, 13000)
            server.balance()
            server.errors[SETPOINT] = 3
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            server.errors.clear()
            advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


def test_a_tiny_grid_charge_is_a_limit():
    with controlled(solar=0, house=800) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', 99, 9000)) == power(0)


def test_without_consent_to_grid_charging_a_planned_one_is_declined_without_writing():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        assert driver.features.grid_charge and not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


@pytest.mark.parametrize('charge,soc,forced,seconds', [
    (4000, 50, 0, plugin.START_S), (4000, 50, -800, plugin.EFFECT_S), (4000, 96, -200, plugin.EFFECT_S),
    (200, 50, 0, plugin.START_S), (4000, 96, 0, None), (100, 50, 60, None), (4000, 50, 1000, None)],
    ids=['idle', 'discharges', 'discharges nearly full', 'little idle', 'nearly full', 'little', 'less than asked for'])
def test_a_charge_without_effect_is_given_up(charge, soc, forced, seconds):
    command = BatteryCommand('grid_charge', charge)
    with controlled({40083: soc}, solar=0, house=800) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        if seconds is None:
            run(driver, server, advance, command, 2 * plugin.START_S)
            return
        run(driver, server, advance, command, seconds)
        advance(CYCLE_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(command, {})
        assert not driver.grid_charge_available
        # Control holds the charge instead.
        assert sent(server, driver, HOLD) == power(0)


@pytest.mark.parametrize('charge,forced', [(4000, -3000), (200, 400), (4000, 4350)])
def test_more_from_the_grid_than_the_own_charge_or_into_it_is_another_control(charge, forced):
    command = BatteryCommand('grid_charge', charge)
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = forced
        run(driver, server, advance, command, plugin.EFFECT_S)
        advance(CYCLE_S)
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert failure.value.reason == 'forcible_foreign'


def test_a_charge_that_is_not_lowered_is_given_up():
    lower = BatteryCommand('grid_charge', 1500)
    with controlled(solar=0, house=800) as (driver, server, advance):
        run(driver, server, advance, CHARGE, 60)
        server.forced = 4000
        # First it may still be shown with the power of before.
        run(driver, server, advance, lower, plugin.SHOWN_S + plugin.EFFECT_S)
        advance(CYCLE_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(lower, {})
        assert sent(server, driver, HOLD) == power(0)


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


def test_a_charge_that_has_no_effect_again_and_again_is_tried_every_six_hours():
    with controlled(solar=0, house=800) as (driver, server, advance):
        for _ in range(plugin.ATTEMPTS):
            assert driver.grid_charge_available
            server.forced, server.solar = 0, 0
            with pytest.raises(GridChargeUnavailable):
                run(driver, server, advance, CHARGE, 600)
            driver.apply(HOLD, {})
            # Charging from PV up to a limit meanwhile is no proof of a charge from the grid.
            server.forced, server.solar = None, 3800
            run(driver, server, advance, BatteryCommand('limits', 1000, 0), plugin.RETRY_S)
        for _ in range(2):
            assert not driver.grid_charge_available
            advance(plugin.LATE_S - 2 * plugin.RETRY_S)
            assert not driver.grid_charge_available
            advance(2 * plugin.RETRY_S)
            server.forced, server.solar = 0, 0
            with pytest.raises(GridChargeUnavailable):
                run(driver, server, advance, CHARGE, 600)
        # One that works clears the count.
        advance(plugin.LATE_S)
        server.forced = None
        run(driver, server, advance, CHARGE, 60)
        assert server.battery == 4000 and driver.grid_charge_available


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
        assert failure.value.reason == 'command_refused' and pauses_control(failure.value)
        server.errors.clear()
        driver.apply(HOLD, {})
        server.errors[SETPOINT] = code
        advance(plugin.EXPIRY_S)
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})


def test_a_refused_renewal_counts_when_the_power_has_lapsed_meanwhile():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.EXPIRY_S - 1)
        server.errors[SETPOINT] = 4
        # The answers to the reads before take a moment.
        read = driver.connection.allowed
        with patch.object(driver.connection, 'allowed', side_effect=lambda: advance(2) or read()):
            with pytest.raises(ModbusError) as failure:
                driver.apply(HOLD, {})
        assert failure.value.reason == 'command_refused' and server.battery == -800


def test_a_refused_end_of_a_charge_is_tried_again_in_the_next_cycle():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.errors[STOP] = 4
        advance(CYCLE_S)
        assert sent(server, driver, FREE) == power(-800)
        server.errors.clear()
        advance(CYCLE_S)
        assert sent(server, driver, FREE) == ENDED


@pytest.mark.parametrize('code', [3, 4])
@pytest.mark.parametrize('before', [HOLD, CHARGE])
def test_where_the_end_is_refused_the_power_follows_the_need_instead(before, code):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(before, {})
        server.errors[STOP] = code
        run(driver, server, advance, FREE, plugin.END_S + CYCLE_S)
        assert server.battery == -800 and server.setpoint == -800
        server.errors.clear()
        assert sent(server, driver, FREE) == ENDED


@pytest.mark.parametrize('command', [FREE, HOLD, BatteryCommand('limits', 9000, 1000)])
def test_a_charge_that_cannot_be_ended_is_not_reported_as_ended(command):
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.errors.update({STOP: 4, SETPOINT: 4})
        advance(CYCLE_S)
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert failure.value.reason == 'command_refused' and server.battery == 4000


@pytest.mark.parametrize('before,register,answer,command,battery', [
    (CHARGE, SETPOINT, 'unheard', HOLD, 4000), (HOLD, STOP, 'lost', None, -800)], ids=['still charges', 'has ended'])
def test_a_refusal_after_a_command_without_an_answer_is_reported(before, register, answer, command, battery):
    """What is in effect then is not known."""
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(before, {})
        server.errors[register] = answer
        with pytest.raises(OSError):
            driver.apply(command, {}) if command else driver.release({})
        server.errors.update({SETPOINT: 4, STOP: 4})
        for _ in range(2):
            advance(CYCLE_S)
            with pytest.raises(ModbusError) as failure:
                driver.apply(HOLD, {})
            assert failure.value.reason == 'command_refused' and server.battery == battery


def test_a_refused_power_is_reported_when_the_one_before_would_feed_the_grid():
    limit = BatteryCommand('limits', 9000, 1000)
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(limit, {})
        server.errors[SETPOINT] = 4
        for house, refused in ((3000, False), (970, False), (300, True)):
            server.house = house
            advance(CYCLE_S)
            if not refused:
                driver.apply(limit, {})
                continue
            with pytest.raises(ModbusError):
                driver.apply(limit, {})


@pytest.mark.parametrize('answer', ['lost', 'gateway'])
def test_after_an_end_without_an_answer_nothing_else_is_sent_in_the_same_cycle(answer):
    with controlled(solar=3000) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.errors[STOP] = answer
        server.writes.clear()
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and {*server.writes} == {*ENDED}


def test_a_refused_change_of_a_charge_leaves_it_a_charge():
    with controlled(solar=0, house=800) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.errors[SETPOINT] = 4
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.errors.clear()
        server.solar = 3000
        advance(CYCLE_S)
        assert sent(server, driver, HOLD) == ENDED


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


def test_the_write_monitor_knows_how_often_a_power_is_repeated():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        for _ in range(100):
            driver.apply(HOLD, {})
            advance(1)
        (name, period), = driver.write_durability.renewed.items()
        assert reported == [(name, 0)] * (100 // period + 1)


def test_the_device_gets_time_between_two_requests():
    driver = BATTERY_DRIVERS['e3dc_modbus'](None, {'host': '192.0.2.10'})
    assert driver.client.pause == .1 and driver.device_key == 'modbus:192.0.2.10:502:1'
