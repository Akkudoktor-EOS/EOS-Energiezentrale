"""SAJ H2, HS2 and HS3: register profile, power limits and charge slots over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
from datetime import datetime, timedelta
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import saj_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.saj_modbus import (
    BEGIN, BY_SLOTS, CHARGE_SLOTS, DISCHARGE_SLOTS, END, MAX_CHARGE, MAX_DISCHARGE, MODE, OUTSIDE, REGISTERS, SELF_USE,
    SETTINGS, SLOT, saj,
)

FREE, HOLD = BatteryCommand('limits', 10000, 10000), BatteryCommand('block_discharge', 10000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
HS3, WEDNESDAY, THURSDAY = {0x8F00: 0x1610, 0xA03C: 1}, 4 << 8, 8 << 8
STARTED = [(MAX_DISCHARGE, 0), (BEGIN, 0x0C00), (END, 0x0C0F), (SLOT, WEDNESDAY | 40), (OUTSIDE, 1),
           (DISCHARGE_SLOTS, 0), (CHARGE_SLOTS, 64), (MODE, BY_SLOTS)]
STOPPED = [(MODE, SELF_USE), (CHARGE_SLOTS, 1), (DISCHARGE_SLOTS, 1), (OUTSIDE, 0), (BEGIN, 0x0200), (END, 0x0300),
           (SLOT, 0x7F14)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def settings(server):
    return {register: server.registers[register] for register in SETTINGS}


USERS = {register: REGISTERS[register] for register in SETTINGS}


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [100000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            saj(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds, reads=True, by=driver):
            now[0] += seconds
            server.tick(seconds)
            if reads:
                by.read({}, NOW)
        yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def restarted(driver, **options):
    """The driver after a restart of Home Assistant, with the marks that were kept."""
    again = BATTERY_DRIVERS['saj_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True,
        **options})
    again.limits_held, again.held_settings = driver.limits_held, dict(driver.held_settings)
    driver.client.close()
    return again


def reason(action):
    with pytest.raises(ModbusError) as failure:
        action()
    return failure.value.reason


# Reading

@pytest.mark.parametrize('device', [{}, HS3])
@pytest.mark.parametrize('solar,house,second,battery,expected', [
    (3000, 500, 0, (2500, 0), {'solar': 3000, 'inverter_ac': 500, 'grid': 0, 'house_total': 500}),
    (0, 1700, 0, (0, 1700), {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}),
    (9500, 200, 0, (8800, 0), {'solar': 9500, 'inverter_ac': 700, 'grid': -500, 'house_total': 200}),
    (0, 9000, 0, (0, 8800), {'solar': 0, 'inverter_ac': 8800, 'grid': 200, 'house_total': 9000}),
    # A second PV inverter without a connection of its own.
    (1000, 500, 700, (1200, 0), {'solar': 1700, 'inverter_ac': 500, 'grid': 0, 'house_total': 500})])
def test_measurements_have_canonical_signs(device, solar, house, second, battery, expected):
    with saj({**device, 0xA053: 1}, solar=solar, house=house) as (driver, server):
        server.second = second
        server.balance()
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, *battery) and watts(value) == expected
        assert not driver._source_problems and value.power_supply.mode == 'grid'


@pytest.mark.parametrize('device', [{0x40A3: 0}, {**HS3, 0xA053: 1}, {**HS3, 0xA053: 0}])
def test_what_a_second_pv_inverter_takes_at_night_is_no_pv_power(device):
    with saj(device, solar=0, house=1000) as (driver, server):
        server.second = -8
        server.balance()
        assert watts(driver.read({}, NOW))['solar'] == 0


def test_a_device_without_a_second_meter_is_not_asked_for_it_again():
    with saj(HS3) as (driver, server):
        server.errors[0xA053] = 0xA0
        for _ in range(2):
            assert watts(driver.read({}, NOW))['solar'] == 3000 and driver.read_diagnostics['failure'] is None
        assert [start for _, start, _ in server.requests].count(0xA053) == 1


def test_another_failure_of_the_second_meter_is_no_missing_meter():
    with saj(HS3) as (driver, server):
        server.errors[0xA053] = 6
        with pytest.raises(ModbusError):
            driver.read({}, NOW)
        server.errors.clear()
        assert watts(driver.read({}, NOW))['solar'] == 3000


@pytest.mark.parametrize('changes,missing', [
    ({0x4069: 0}, {'battery_soc', 'battery_charge', 'battery_discharge', 'house_total'}),
    ({0x406F: 12000}, {'battery_soc'}), ({**HS3, 0xA03C: 0}, {'grid', 'house_total'})])
def test_a_value_that_is_missing_or_impossible_is_named(changes, missing):
    with saj(changes) as (driver, _):
        value = driver.read({}, NOW)
        assert set(driver._source_problems) == missing
        absent = {key for key, number in {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                                          'battery_discharge': value.discharge}.items() if number is None}
        assert absent == missing


@pytest.mark.parametrize('states,expected', [
    ([2], 'grid'), ([4], 'grid'), ([3], 'backup'),
    # Waiting (or an empty answer) or a fault do not say whether there is a grid.
    ([1], None), ([2, 5], 'grid'),
    ([3, 0], 'backup'), ([3, 5], 'backup'), ([3, 1, 4], 'grid')])
def test_off_grid_operation_is_reported(states, expected):
    with saj() as (driver, server):
        for state in states:
            server.registers[0x4004] = state
            supply = driver.read({}, NOW).power_supply
        assert supply == (expected and PowerSupplyReading(expected, NOW))


@pytest.mark.parametrize('minutes', [1, 10])
@pytest.mark.parametrize('before,state,renewed', [
    (2, 1, True), (4, 1, True), (2, 0, False), (2, 5, False), (2, 6, False), (2, 8, False), (3, 1, False)])
def test_only_waiting_renews_the_last_report_that_there_is_a_grid(before, state, renewed, minutes):
    with saj() as (driver, server):
        server.registers[0x4004] = before
        driver.read({}, NOW)
        driver.client.close()
        server.registers[0x4004] = state
        later = NOW + timedelta(minutes=minutes)
        # Without a new report the last one counts for two minutes.
        assert driver.read({}, later).power_supply == (
            PowerSupplyReading('grid', later) if renewed else PowerSupplyReading('unknown', None) if minutes > 2 else
            PowerSupplyReading('backup' if before == 3 else 'grid', NOW))


@pytest.mark.parametrize('state', [2, 5])
def test_an_empty_state_changes_nothing_about_the_last_one(state):
    with controlled({0x4004: state}, solar=0) as (driver, server, advance):
        driver.read({}, NOW)
        server.stale = dict.fromkeys((0x4000, 0x4004), 9)
        advance(plugin.SAMPLE_MAX_AGE_S + 1)
        if state == 5:
            with pytest.raises(DeviceReadError):
                driver.apply(HOLD, {})
        else:
            driver.apply(HOLD, {})
        assert bool(server.writes) is (state == 2)


def test_the_supply_told_last_goes_on_to_count_after_an_interruption():
    with saj() as (driver, server):
        driver.read({}, NOW)
        server.registers[0x4004] = 1
        driver.client.close()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


@pytest.mark.parametrize('refused', [False, True])
def test_an_empty_state_does_not_renew_the_supply_told_last(refused):
    with saj() as (driver, server):
        if refused:
            server.errors[0x4000] = 65
        driver.read({}, NOW)
        later = NOW + timedelta(seconds=60)
        server.stale = dict.fromkeys((0x4000, 0x4004), 9)
        assert driver.read({}, later).power_supply == PowerSupplyReading('grid', NOW)
        server.stale.clear()
        assert driver.read({}, later).power_supply == PowerSupplyReading('grid', later)


def test_only_backup_pauses_the_control():
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        paused = []
        for clock, state in enumerate((1, 2, 5, 4, 8, 3, 1, 5, 2), 1):
            server.registers[0x4004] = state
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 5 + [True] * 3 + [False]


def test_the_grid_meter_can_be_left_to_another_device():
    with saj(HS3, grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'} == set(driver.measurement_keys[-2:])
        assert 0xA03C not in [start for _, start, _ in server.requests]


@pytest.mark.parametrize('kind,accepted', [
    (0x55, True), (0x5A, True), (0x5E, True), (0x6F, True), (0x1410, True), (0x1610, True), (0x4F, False),
    (0x70, False), (0x11, False), (0, False)])
def test_only_the_known_series_are_accepted(kind, accepted):
    with saj({**HS3, 0x8F00: kind}) as (driver, _):
        if accepted:
            assert driver.read({}, NOW).soc == 50
        else:
            assert reason(lambda: driver.read({}, NOW)) == 'device_identity'


@pytest.mark.parametrize('changes,expected', [
    ({}, (8800, True)), ({0xA037: 0, 0xA036: 0}, (10000, True)), ({0xA037: 100}, (8800, True)),
    ({0x4069: 4000}, (10000, True)), (HS3, (10000, True)), ({0x8F01: 0}, (None, True)),
    # Cold, full or empty at the moment: that is no rating.
    ({0xA037: 200, 0xA036: 150}, (None, True))])
def test_the_setup_takes_the_powers_from_the_device_but_not_the_size(changes, expected):
    with saj(changes, solar=0, house=12000) as (driver, server):
        powers, meter = expected
        assert driver.nameplate() == BatteryNameplate(None, powers, powers, hybrid=True, grid_meter=meter)
        assert not server.writes and not driver.client.connected


def test_a_meter_whose_values_make_no_sense_is_not_proposed():
    with saj(solar=0, house=-9000) as (driver, _):
        assert driver.nameplate().grid_meter is None


def test_the_setup_does_not_claim_a_meter_that_shows_nothing():
    with saj() as (driver, _):
        assert driver.nameplate().grid_meter is None


@pytest.mark.parametrize('register', [0x4069, 0x40A0, 0x8F00])
def test_a_single_answer_of_zeros_is_asked_again(register):
    with saj() as (driver, server):
        server.stale[register] = 1
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, watts(value)['solar']) == (50, 2500, 3000)


# Limits

def test_without_consent_nothing_is_written():
    with saj() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('changes,expected', [
    ({}, (8800, 8800)), ({MAX_DISCHARGE: 500}, (8800, 5000)), ({0xA037: 0}, (10000, 8800)),
    ({0x4069: 4000}, (10000, 10000)), ({0xA036: 100}, (8800, 2200)), ({0x8F00: 0x55}, None), (HS3, None)])
def test_the_powers_follow_device_battery_and_own_limits(changes, expected):
    with controlled(changes) as (driver, _, advance):
        advance(0)
        assert driver.power_limits({}) == expected


def test_what_flows_freely_anyway_is_not_limited():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        driver.release({})
        assert not server.writes


def test_blocked_discharging_leaves_pv_charging_to_the_inverter():
    with controlled(solar=0) as (driver, server, _):
        assert sent(server, driver, HOLD) == [(MAX_DISCHARGE, 0)] and server.battery == 0
        server.solar = 3000
        server.balance()
        assert server.battery == 2500 and sent(server, driver, HOLD) == []


def test_limits_are_rounded_down_and_only_written_on_a_real_change():
    with controlled() as (driver, server, _):
        for charge, discharge, writes in ((2599, 0, [(MAX_CHARGE, 250), (MAX_DISCHARGE, 0)]), (2990, 0, []),
                                          (3000, 90, [(MAX_CHARGE, 300)]), (2600, 0, []),
                                          (3000, 100, [(MAX_DISCHARGE, 10)]),
                                          (0, 100, [(MAX_CHARGE, 0)]), (0, 8400, [(MAX_DISCHARGE, 1100)])):
            assert sent(server, driver, BatteryCommand('limits', charge, discharge)) == writes


def test_a_battery_limit_that_changes_all_the_time_costs_few_writes():
    with controlled() as (driver, server, advance):
        chance = Random(1)
        for _ in range(2000):
            server.registers[0xA036] = chance.randint(330, 400)
            advance(43)
            driver.apply(BatteryCommand('limits', 10000, chance.randint(5800, 6200)), {})
        assert len(server.writes) <= 2


def test_a_block_holds_whatever_discharge_power_comes_with_it():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('block_discharge', 10000, 10000), {})
        assert server.registers[MAX_DISCHARGE] == server.battery == 0


def test_the_release_writes_the_former_limits_back_and_only_once():
    with controlled({MAX_DISCHARGE: 900}) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        assert dict(driver.held_settings) == {'max_charge_power': 1100, 'max_discharge_power': 900}
        server.writes.clear()
        for _ in range(3):
            driver.release({})
        assert server.writes == [(MAX_CHARGE, 1100), (MAX_DISCHARGE, 900)]
        # The mark ends when the device has shown them for a while.
        advance(5)
        assert driver.limits_held is True
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False and not driver.held_settings


def test_a_limit_is_marked_as_held_before_it_is_sent():
    with controlled() as (driver, server, _):
        marks = []
        driver.held_listener = lambda held, kept: marks.append((held, dict(kept), list(server.writes)))
        for _ in range(3):
            driver.apply(HOLD, {})
        assert marks == [(True, {'max_charge_power': 1100, 'max_discharge_power': 1100}, [])]


@pytest.mark.parametrize('enabled', [False, True])
def test_after_a_restart_the_former_limits_are_still_known(enabled):
    with controlled({MAX_CHARGE: 800, MAX_DISCHARGE: 700}) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=enabled)
        if enabled:
            # Both are written once, as the device may show an old value; the full power is not given back first.
            assert sent(server, again, BatteryCommand('limits', 8800, 2000)) == [
                (MAX_CHARGE, 800), (MAX_DISCHARGE, 200)]
        server.writes.clear()
        again.release({})  # Also when control has been switched off in the options meanwhile.
        assert server.writes == [(MAX_CHARGE, 800), (MAX_DISCHARGE, 700)][enabled:]
        again.close()


def test_a_battery_left_blocked_gets_the_full_power_back():
    with controlled({MAX_DISCHARGE: 0}) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 10000), {})
        driver.release({})
        assert (server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]) == (1100, 1000)


def test_a_release_writes_nothing_that_was_given_back_already():
    with controlled(solar=0) as (driver, server, _):
        for command in (HOLD, FREE):
            driver.apply(command, {})
        server.writes.clear()
        driver.release({})
        assert not server.writes


def test_a_value_of_an_earlier_control_counts_as_the_users_later():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 10000, 1000), {})
        former = server.registers[MAX_DISCHARGE]
        driver.release({})
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[MAX_DISCHARGE] = former
        advance(plugin.SETTLE_S)
        assert server.registers[MAX_DISCHARGE] == former and driver.limits_held is False


def test_another_device_at_the_address_gets_no_release():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.client.close()
        server.registers[0x8F00] = 0x7777
        server.writes.clear()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            assert reason(lambda: driver.release({})) == 'device_identity'
        assert not server.writes


@pytest.mark.parametrize('changes', [{0x8F00: 0x50}, {0x8F01: 0}, HS3])
@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_device_that_must_not_be_controlled_gets_no_release_either(command, changes):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        driver = restarted(driver)
        server.registers.update(changes)
        server.writes.clear()
        for _ in range(2):
            assert reason(lambda: driver.release({})) in ('control_unsupported', 'power_limits_invalid')
            advance(plugin.SETTLE_S, by=driver)
        assert not server.writes and driver.limits_held is True
        driver.close()


def test_a_release_is_not_repeated_on_another_device_and_stays_visibly_open():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers.update({0x8F00: 0x50, MAX_DISCHARGE: 0})
        server.writes.clear()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            for _ in range(2):
                driver.client.close()
                advance(plugin.SETTLE_S)
        assert not server.writes and driver.limits_held is True and len(driver.telemetry_status) == 1


def test_control_taken_back_right_after_a_release_is_released_again():
    with controlled() as (driver, server, advance):
        for command in (HOLD, FREE, HOLD):
            driver.apply(command, {})
            driver.release({})
        driver.apply(HOLD, {})
        for _ in range(plugin.SETTLE_S // 60 + 1):
            advance(60)
        assert driver.limits_held is True
        driver.release({})
        assert (server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]) == (1100, 1100)


@pytest.mark.parametrize('noticed', [0, 60])
@pytest.mark.parametrize('restart', [False, True])
def test_the_release_leaves_a_limit_that_something_else_has_set(noticed, restart):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(BatteryCommand('limits', 1000, 0), {})
            advance(60)
        server.registers[MAX_DISCHARGE] = 400
        advance(noticed, reads=bool(noticed))
        for command in (FREE, HOLD):
            assert reason(lambda: driver.apply(command, {})) == 'forcible_foreign'
        if restart:
            driver = restarted(driver)
        server.writes.clear()
        driver.release({})
        for _ in range(2):
            advance(plugin.SETTLE_S, by=driver)
        assert restart or not [limit for limit, _ in server.writes if limit == MAX_DISCHARGE]
        assert settings(server) == {**USERS, MAX_DISCHARGE: 400} and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_the_release_looks_for_changes_that_nothing_has_noticed_yet(limit):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        for _ in range(plugin.SETTLE_S // 60):
            advance(60)
        server.registers[limit] = 400
        driver.release({})
        assert settings(server) == {**USERS, limit: 400}


def test_a_limit_that_was_never_written_is_looked_at_before_the_first_write():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(HOLD, {})
            advance(60)
        server.registers[MAX_CHARGE] = 400
        advance(plugin.SAMPLE_MAX_AGE_S + 1, reads=False)
        assert reason(lambda: driver.apply(BatteryCommand('limits', 1000, 0), {})) == 'forcible_foreign'
        assert server.registers[MAX_CHARGE] == 400


@pytest.mark.parametrize('again', [False, True])
def test_a_change_just_before_the_first_command_may_be_shown_late(again):
    with controlled(solar=0) as (driver, server, advance):
        if again:
            driver.apply(HOLD, {})
            driver.release({})
        for _ in range(2 * plugin.SETTLE_S // 60):
            advance(60)
        driver.apply(HOLD, {})
        for server.frozen in ({MAX_DISCHARGE: 400}, {}):
            advance(60)
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0


def test_the_mark_stays_until_the_last_limit_is_confirmed():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        server.refused[MAX_CHARGE] = 3
        with pytest.raises(ModbusError):
            driver.release({})
        server.refused.clear()
        advance(plugin.SETTLE_S - 20)
        driver.release({})
        for seconds, held in ((60, True), (plugin.SETTLE_S, False)):
            advance(seconds)
            assert driver.limits_held is held


def test_a_limit_from_before_a_restart_may_be_shown_only_after_a_long_gap():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        server.lag = 60
        advance(1, reads=False)
        driver.apply(BatteryCommand('limits', 8000, 500), {})
        driver = restarted(driver)
        server.refused[MAX_DISCHARGE] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.refused.clear()
        advance(2 * plugin.SETTLE_S, reads=False)
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0
        driver.release({})
        assert settings(server) == USERS
        driver.close()


def test_a_limit_from_before_a_restart_is_an_own_one_also_when_the_first_command_fails():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        driver = restarted(driver)
        server.refused[MAX_CHARGE] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 500, 8000), {})
        server.refused.clear()
        advance(2 * plugin.SETTLE_S, reads=False)
        driver.apply(BatteryCommand('limits', 500, 8000), {})
        driver.release({})
        assert settings(server) == USERS
        driver.close()


def test_what_was_noted_under_the_limits_does_not_count_for_a_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 0, 8000), {})
        server.forced = 6000
        for seconds in (1, plugin.EFFECT_S - 10):
            advance(seconds)
        for _ in range(3):
            driver.apply(CHARGE, {})
            advance(10)


def test_a_limit_from_before_a_restart_is_given_back_also_by_a_late_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        again = restarted(driver)
        advance(2 * plugin.SETTLE_S, reads=False)
        again.apply(CHARGE, {})
        again.release({})
        assert settings(server) == USERS
        again.close()


def test_a_change_noticed_before_the_release_does_not_stop_the_next_control():
    with controlled() as (driver, server, advance):
        for _ in range(0, plugin.SETTLE_S + 1, plugin.SETTINGS_MAX_AGE_S):
            driver.apply(HOLD, {})
            advance(plugin.SETTINGS_MAX_AGE_S)
        server.registers[MAX_DISCHARGE] = 400
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.release({})
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0


def test_a_release_without_a_command_before_needs_no_device():
    with controlled() as (driver, server, _):
        driver.release({})
        assert not server.requests


@pytest.mark.parametrize('changes,expected', [
    ({MODE: 1}, 'storage_mode'), ({MODE: 2}, 'storage_mode'), ({MODE: 3}, 'forcible_foreign'),
    ({MODE: 1, CHARGE_SLOTS: 64}, 'storage_mode'), (HS3, 'control_unsupported'),
    ({0x8F00: 0x55}, 'control_unsupported'), ({0x8F00: 0x5F}, 'control_unsupported'),
    ({0x8F01: 0}, 'power_limits_invalid')])
def test_an_inverter_that_must_not_be_commanded_is_left_alone(changes, expected):
    with controlled(changes) as (driver, server, _):
        for command in (HOLD, CHARGE, FREE):
            assert reason(lambda: driver.apply(command, {})) == expected
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('state', [5, 6])
def test_a_device_with_a_fault_gets_no_new_command_but_the_release(state):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[0x4004] = state
        advance(60)
        server.writes.clear()
        for server.stale[0x4000] in (0, 2):
            with pytest.raises(DeviceReadError):
                driver.apply(FREE, {})
            advance(60)
        assert not server.writes
        driver.release({})
        assert settings(server) == USERS


@pytest.mark.parametrize('changes', [{0x4004: 6}, {0x4069: 0}, {0x406F: 20000}])
def test_a_battery_that_is_not_ready_is_not_commanded_until_it_is(changes):
    with controlled(solar=0) as (driver, server, _):
        before = dict(server.registers)
        server.registers.update(changes)
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes
        server.registers.update(before)
        driver.apply(HOLD, {})
        assert server.battery == 0


@pytest.mark.parametrize('register,value,expected', [
    (MODE, 3, 'forcible_foreign'), (MODE, 2, 'storage_mode'), (MAX_DISCHARGE, 400, 'forcible_foreign')])
def test_another_control_is_noticed_while_limits_are_in_effect(register, value, expected):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        for _ in range(0, plugin.SETTLE_S, plugin.SETTINGS_MAX_AGE_S):
            advance(plugin.SETTINGS_MAX_AGE_S)
            driver.apply(HOLD, {})
        server.registers[register] = value
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert reason(lambda: driver.apply(HOLD, {})) == expected
        driver.release({})
        changed = {register: value} if register == MAX_DISCHARGE else {}
        assert (server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]) == (
            1100, changed.get(MAX_DISCHARGE, 1100)) and MODE not in dict(server.writes)


def test_a_setting_that_is_not_taken_is_written_again_a_few_times_and_then_reported_once():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.frozen, server.registers[MAX_DISCHARGE] = {MAX_DISCHARGE: 1100}, 1100
        server.writes.clear()
        for minute in range(60):
            advance(60)
            driver.apply(HOLD, {})
            passed = 60 * (minute + 1) // plugin.SETTLE_S
            assert len(server.writes) == min(passed, plugin.REPEATS)
            assert len(driver.telemetry_status) == (passed > plugin.REPEATS)
        assert server.writes == [(MAX_DISCHARGE, 0)] * plugin.REPEATS
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and notice['details']['stage'] == 'readback'
        advance(plugin.LATE_S)
        assert len(server.writes) == plugin.REPEATS + 1
        server.frozen.clear()
        advance(plugin.SETTLE_S)
        assert driver.telemetry_status == [] and server.registers[MAX_DISCHARGE] == 0
        # The next one that is not taken is written again soon.
        driver.apply(BatteryCommand('limits', 10000, 4000), {})
        server.frozen, server.registers[MAX_DISCHARGE] = {MAX_DISCHARGE: 0}, 0
        advance(plugin.SETTLE_S)
        assert server.registers[MAX_DISCHARGE] == 400


def test_a_release_the_device_acknowledges_but_does_not_carry_out_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(1)
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        advance(plugin.SETTLE_S)
        assert server.registers[MAX_DISCHARGE] == 1100 and server.battery == -500 and driver.limits_held is True
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False


@pytest.mark.parametrize('before', [0, plugin.REPEATS])
def test_after_the_release_a_setting_is_not_written_again_forever(before):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        # Repetitions during the control do not count.
        server.frozen = {MAX_DISCHARGE: 1234} if before else {}
        for _ in range(before):
            advance(plugin.SETTLE_S)
        driver.release({})
        server.frozen = {MAX_DISCHARGE: 0}
        server.writes.clear()
        for _ in range(5 * plugin.LATE_S // 3600):
            advance(3600)
            driver.release({})
        assert server.writes == [(MAX_DISCHARGE, 1100)] * plugin.REPEATS
        assert len(driver.telemetry_status) == 1 and driver.limits_held is True
        server.frozen.clear()
        advance(60)
        assert driver.telemetry_status == [] and driver.limits_held is False


def test_a_limit_the_user_sets_after_the_release_stays():
    with controlled() as (driver, server, advance):
        advance(plugin.SETTLE_S)
        driver.apply(HOLD, {})
        driver.release({})
        advance(5)
        server.registers[MAX_DISCHARGE] = 600
        for _ in range(0, 2 * plugin.SETTLE_S, 60):
            advance(60)
        assert server.registers[MAX_DISCHARGE] == 600 and driver.limits_held is False


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_battery_found_blocked_is_free_after_the_release(command):
    with controlled({MAX_DISCHARGE: 0}, solar=0) as (driver, server, _):
        driver.apply(command, {})
        driver.release({})
        assert server.registers[MAX_DISCHARGE] == 1000 and server.battery == -500


@pytest.mark.parametrize('command,forced,limit', [
    (HOLD, -3000, (MAX_DISCHARGE, 0)), (BatteryCommand('limits', 0, 10000), 3000, (MAX_CHARGE, 0))])
def test_a_limit_without_effect_is_sent_once_more_and_then_reported(command, forced, limit):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced, repeated = forced, []
        advance(1)
        for second in range(0, plugin.EFFECT_S, 5):
            repeated += [(second, item) for item in sent(server, driver, command)]
            advance(5)
        assert repeated == [(plugin.REPEAT_S, limit)]
        assert reason(lambda: driver.apply(command, {})) == 'readback_mismatch'
        server.forced = None
        advance(5)
        driver.apply(command, {})


@pytest.mark.parametrize('command,writes', [(FREE, 0), (BatteryCommand('limits', 1000, 10000), 1)])
def test_a_battery_beyond_the_limits_of_the_user_is_not_the_matter_of_the_control(command, writes):
    with controlled({MAX_DISCHARGE: 200}, solar=0, house=3000) as (driver, server, advance):
        server.forced = -3000
        for _ in range(0, 2 * plugin.EFFECT_S, 10):
            driver.apply(command, {})
            advance(10)
        assert len(server.writes) == writes


@pytest.mark.parametrize('soc,failure', [(2900, False), (3100, True)])
def test_the_inverter_may_charge_a_nearly_empty_battery_on_its_own(soc, failure):
    with controlled({0x406F: soc}) as (driver, server, advance):
        command = BatteryCommand('limits', 0, 0)
        driver.apply(command, {})
        server.forced, failed = 2000, False
        for _ in range(0, 2 * plugin.EFFECT_S, 10):
            advance(10)
            try:
                driver.apply(command, {})
            except ModbusError:
                failed = True
        assert failed is failure


def test_a_refused_raise_keeps_the_control_running_and_the_mark():
    with controlled() as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.refused[MAX_CHARGE] = 65
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1100)]
        with pytest.raises(ModbusError):
            driver.release({})
        assert driver.limits_held is True
        # A lost answer is no refusal.
        advance(plugin.REFUSED_S)
        server.refused[MAX_CHARGE] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.release({})
        assert brief_device_failure(failure.value)


def test_a_refused_raise_is_tried_again_soon_and_then_less_often():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused[MAX_DISCHARGE], tried = 65, []
        for second in range(0, 300, 5):
            server.requests.clear()
            driver.apply(FREE, {})
            if any(function in (6, 16) for function, *_ in server.requests):
                tried.append(second)
            advance(5)
        assert tried == [0, 5, 15, 35, 65, 105, 155, 215, 275]
        server.refused.clear()
        assert sent(server, driver, BatteryCommand('limits', 10000, 0)) == []
        advance(plugin.REFUSED_MOST_S)
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1100)] and server.battery == -500


def test_where_the_former_limit_is_refused_the_battery_gets_what_it_can_use():
    with controlled({0xA036: 200}, solar=0, house=12000) as (driver, server, advance):
        driver.apply(HOLD, {})
        # What the battery takes now counts, not what it took at the last look.
        server.registers[0xA036] = 400
        server.highest[MAX_DISCHARGE] = 1000
        for wait, writes in ((0, [(MAX_DISCHARGE, 880)]), (0, []), (plugin.REFUSED_S, []), (0, [])):
            advance(wait, reads=wait > 0)
            assert sent(server, driver, FREE) == writes and server.battery == -8800
        # The refusal is not remembered where the limit in effect slows the battery down, now that it can take more.
        server.registers[0xA036] = 450
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 990)] and server.battery == -9900
        assert sent(server, driver, HOLD) == [(MAX_DISCHARGE, 0)]
        server.highest.clear()
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1100)]


def test_a_refused_smaller_raise_keeps_the_control_running_and_the_next_one_is_tried_again_soon():
    with controlled(solar=0, house=4000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 10000, 1000), {})
        server.refused[MAX_DISCHARGE] = 65
        for _ in range(4):
            driver.apply(BatteryCommand('limits', 10000, 2000), {})
            assert server.battery == -1000
            advance(60)
        server.refused.clear()
        driver.apply(BatteryCommand('limits', 10000, 2000), {})
        assert server.battery == -2000
        server.refused[MAX_DISCHARGE] = 65
        driver.apply(BatteryCommand('limits', 10000, 3000), {})
        server.refused.clear()
        driver.apply(BatteryCommand('limits', 10000, 3000), {})
        assert server.battery == -3000


def test_a_refusal_from_before_a_reduction_does_not_delay_the_next_raise():
    with controlled(solar=0, house=4000) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10000, 1000), {})
        server.refused[MAX_DISCHARGE] = 65
        for _ in range(3):
            driver.apply(BatteryCommand('limits', 10000, 2000), {})
        server.refused.clear()
        for command, battery in ((HOLD, 0), (FREE, -4000)):
            driver.apply(command, {})
            assert server.battery == battery


def test_a_raise_that_makes_no_difference_at_present_is_made_all_the_same():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 10000, 2000), {})
        server.registers[0xA036] = 25
        advance(plugin.SETTINGS_MAX_AGE_S)
        # Refused it can wait longer than one that slows the battery down.
        server.refused[MAX_DISCHARGE] = 65
        assert sent(server, driver, FREE) == []
        server.refused.clear()
        advance(plugin.REFUSED_S - 1)
        assert sent(server, driver, FREE) == []
        advance(1)
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1100)]


def test_a_refused_reduction_is_a_failure():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10000, 2000), {})
        server.refused[MAX_DISCHARGE] = 65
        assert reason(lambda: driver.apply(HOLD, {})) == 'rejected' and server.registers[MAX_DISCHARGE] == 200


# Charging from the grid

def test_a_grid_charge_starts_follows_the_command_and_ends():
    with controlled(solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == STARTED and server.battery == 4000
        assert dict(driver.held_settings) == {plugin.SETTINGS[register]: USERS[register]
                                              for register in USERS if register != MODE}
        advance(5)
        assert sent(server, driver, CHARGE) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4490)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 5000)) == [(SLOT, WEDNESDAY | 50)]
        assert sent(server, driver, FREE) == [*STOPPED, (MAX_DISCHARGE, 1100)] and server.battery == -500
        # What was given back is forgotten when the device has shown it.
        advance(plugin.SETTLE_S)
        assert sent(server, driver, FREE) == [] and settings(server) == USERS
        assert set(driver.held_settings) == {'max_charge_power', 'max_discharge_power'}


def test_the_slot_is_prolonged_while_the_charge_goes_on_and_ends_by_itself_after_an_outage():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.writes.clear()
        for _ in range(60):
            advance(60)
            driver.apply(CHARGE, {})
            assert server.battery == 4000
        assert {register for register, _ in server.writes} == {END} and len(server.writes) <= 6
        advance(15 * 60, reads=False)
        assert server.slot() is None and server.battery == 0


@pytest.mark.parametrize('start', [datetime(2026, 12, 30, 23, minute) for minute in (30, 50, 54, 55, 59)])
def test_a_charge_goes_on_after_midnight(start):
    with controlled(solar=0) as (driver, server, advance):
        server.start, idle = start, 0
        server.balance()
        for _ in range(60):
            driver.apply(CHARGE, {})
            idle += server.battery != 4000
            assert server.battery >= 0
            advance(60)
        assert idle <= 5 and server.registers[SLOT] == THURSDAY | 40


@pytest.mark.parametrize('clock', [{0x4000: 2026, 0x4001: 0, 0x4002: 0}, {0x4000: 2026, 0x4001: 0x0C1E, 0x4002: 0x1800},
                                   {0x4000: 2026, 0x4001: 0x0C1E, 0x4002: 0x0C3C}])
def test_without_a_valid_clock_there_is_no_charge(clock):
    with controlled() as (driver, server, _):
        with patch.object(server, 'balance'):
            server.registers.update(clock)
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
        assert not server.writes and driver.limits_held is False


def test_the_own_charge_limit_also_holds_for_a_charge():
    with controlled({MAX_CHARGE: 300}, solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        assert server.registers[SLOT] == WEDNESDAY | 30 and server.battery == 3000


def test_a_charge_lifts_the_limit_of_the_command_before():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_the_release_ends_a_charge_and_gives_everything_back():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.writes.clear()
        driver.release({})
        assert server.writes == [*STOPPED, (MAX_DISCHARGE, 1100)] and settings(server) == USERS
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False


@pytest.mark.parametrize('command,power', [(CHARGE, 4000), (HOLD, 0), (FREE, -500)])
def test_a_charge_from_before_a_restart_goes_on_or_is_ended(command, power):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        again.apply(command, {})
        assert server.battery == power
        again.release({})
        assert settings(server) == USERS
        again.close()


@pytest.mark.parametrize('elapsed', [0, 600])
@pytest.mark.parametrize('command', [HOLD, None])
@pytest.mark.parametrize('lost', [False, True])
def test_a_charge_from_before_a_restart_ends_also_late_and_without_the_remembered_settings(command, lost, elapsed):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        again.held_settings = {} if lost else again.held_settings
        advance(elapsed, reads=False)
        if command is None:
            again.release({})
        else:
            again.apply(command, {})
        assert server.battery == (-500 if command is None else 0)
        again.release({})
        assert settings(server) == {**USERS, **({**dict(STARTED), CHARGE_SLOTS: 0, MODE: SELF_USE,
                                                 MAX_CHARGE: 1000, MAX_DISCHARGE: 1000} if lost else {})}
        for _ in range(2):
            advance(plugin.SETTLE_S, by=again)
        assert again.limits_held is False
        again.close()


def test_without_the_remembered_settings_the_slots_of_the_user_are_left_alone():
    with controlled({MODE: BY_SLOTS}, solar=0) as (driver, server, _):
        driver.limits_held = True
        assert reason(lambda: driver.apply(HOLD, {})) == 'storage_mode' and not server.writes
        driver.release({})
        assert settings(server) == {**USERS, MODE: BY_SLOTS, MAX_CHARGE: 1000, MAX_DISCHARGE: 1000}


def test_with_unreadable_marks_nothing_is_guessed():
    """The charge may be that of another energy manager; one of this plugin ends with its slot."""
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        again.limits_held, again.held_settings = None, {}
        server.writes.clear()
        assert reason(lambda: again.release({})) == 'power_limits_invalid' and again.limits_held is None
        assert reason(lambda: again.apply(HOLD, {})) == 'storage_mode' and not server.writes
        again.close()


@pytest.mark.parametrize('minutes', [0, 5])
def test_a_clock_that_stands_still_ends_the_charge_for_good(minutes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(minutes):
            driver.apply(CHARGE, {})
            advance(60)
        server.clock_runs = False
        with pytest.raises(GridChargeUnavailable):
            for _ in range(20):
                driver.apply(CHARGE, {})
                advance(60)
        assert server.registers[MODE] == SELF_USE and settings(server) == {**USERS, MAX_DISCHARGE: 0}
        advance(plugin.DAY_S)
        assert not driver.grid_charge_available


def test_settings_are_only_changed_a_few_times_a_day():
    with controlled(solar=0) as (driver, server, advance):
        def charged():
            try:
                driver.apply(CHARGE, {})
            except GridChargeUnavailable:
                return False
            advance(30)
            driver.apply(HOLD, {})
            return True
        assert [charged() for _ in range(plugin.STARTS_PER_DAY + 1)] == [True] * plugin.STARTS_PER_DAY + [False]
        advance(plugin.DAY_S - plugin.STARTS_PER_DAY * 30 - 1)
        assert not driver.grid_charge_available
        advance(1)
        assert charged()


@pytest.mark.parametrize('setup,elapsed', [
    ({'follows': False}, plugin.START_S), ({'forced': 6000}, plugin.EFFECT_S), ({'forced': 0}, plugin.START_S)])
def test_a_charge_without_the_wanted_effect_is_given_up(setup, elapsed):
    with controlled(solar=0) as (driver, server, advance):
        vars(server).update(setup)
        for attempt in range(plugin.ATTEMPTS):
            driver.apply(CHARGE, {})
            advance(1)
            for _ in range(0, elapsed, 10):
                driver.apply(CHARGE, {})
                advance(10)
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert server.registers[MODE] == SELF_USE and not driver.grid_charge_available
            driver.apply(HOLD, {})
            advance(plugin.RETRY_S)
            assert driver.grid_charge_available is (attempt < plugin.ATTEMPTS - 1)


def test_only_failures_in_a_row_end_the_charging_from_the_grid():
    with controlled(solar=0) as (driver, server, advance):
        for server.follows in (False, True, False, False):
            for _ in range(0, plugin.START_S + 30, 10):
                if driver.grid_charge_available:
                    try:
                        driver.apply(CHARGE, {})
                    except GridChargeUnavailable:
                        break
                advance(10)
            driver.apply(HOLD, {})
            advance(plugin.RETRY_S)
            assert driver.grid_charge_available


def test_a_charge_right_after_the_last_one_still_gives_everything_back():
    with controlled(solar=0) as (driver, server, advance):
        before = dict(server.registers)
        for command in (CHARGE, HOLD):
            driver.apply(command, {})
        for _ in range(plugin.SETTLE_S // 60 + 2):
            driver.apply(CHARGE, {})
            advance(60)
        driver.release({})
        assert all(server.registers[key] == before[key] for key in SETTINGS)


@pytest.mark.parametrize('soc,highest,wanted,power,given_up', [
    (9600, 100, 4000, 0, False), (7600, 80, 4000, 0, False), (5000, 100, 100, 60, False), (5000, 100, 200, 0, True),
    (9600, 100, 4000, -200, True), (9600, 100, 200, -500, True)])
def test_only_a_nearly_full_battery_may_take_nothing_and_none_may_be_discharged(soc, highest, wanted, power, given_up):
    with controlled({0x406F: soc, 0x3646: highest}, solar=0) as (driver, server, advance):
        server.forced, failed = power, False
        for _ in range(0, 2 * plugin.START_S, 60):
            try:
                driver.apply(BatteryCommand('grid_charge', wanted), {})
            except GridChargeUnavailable:
                failed = True
                break
            advance(50)
            # A reading without a battery now and then does not start the time again.
            server.registers[0x4069] = 0
            advance(5)
            server.registers[0x4069] = 2200
            advance(5)
        assert failed is given_up


def test_a_reduction_that_is_not_carried_out_is_written_again_and_then_reported():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(BatteryCommand('grid_charge', 500), {})
            advance(60)
        server.frozen, server.forced = {SLOT: server.registers[SLOT]}, 500
        server.writes.clear()
        for _ in range(0, (plugin.REPEATS + 2) * plugin.SETTLE_S, 60):
            driver.apply(BatteryCommand('grid_charge', 300), {})
            advance(60)
        assert [write for write in server.writes if write[0] == SLOT] == [(SLOT, WEDNESDAY | 3)] * (plugin.REPEATS + 1)
        assert len(driver.telemetry_status) == 1


def test_a_charge_that_has_ended_with_its_slot_meanwhile_is_started_again_without_a_failure():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for _ in range(30):
            advance(60)
        assert server.battery == 0
        driver.apply(CHARGE, {})
        advance(5)
        assert server.battery == 4000 and driver.grid_charge_available


def test_a_charge_that_goes_on_after_its_end_is_ended_again_and_then_ends_the_control():
    with controlled(solar=0) as (driver, server, advance):
        for command in (CHARGE, FREE):
            driver.apply(command, {})
        server.forced = 4000
        server.writes.clear()
        for _ in range(0, plugin.EFFECT_S, 5):
            advance(5)
            driver.apply(FREE, {})
        advance(5)
        assert reason(lambda: driver.apply(FREE, {})) == 'readback_mismatch'
        assert server.writes == [(MODE, SELF_USE)]


def test_a_battery_that_takes_the_surplus_of_another_pv_system_after_a_charge_is_no_failure():
    with controlled(solar=0, house=-3000) as (driver, server, advance):
        for command in (CHARGE, *[FREE] * 60):
            driver.apply(command, {})
            advance(5)
        assert server.battery == 3000 and [write[0] for write in server.writes].count(MODE) == 2


def test_power_from_pv_on_top_of_the_slot_is_no_failure():
    with controlled(solar=4000) as (driver, server, advance):
        for _ in range(0, 2 * plugin.EFFECT_S, 10):
            driver.apply(CHARGE, {})
            advance(10)
        assert server.battery == 7500


@pytest.mark.parametrize('register', [BEGIN, END, SLOT, OUTSIDE, DISCHARGE_SLOTS, CHARGE_SLOTS, MODE])
def test_a_refused_step_of_a_charge_does_not_end_the_control(register):
    with controlled(solar=0) as (driver, server, advance):
        server.refused[register] = 65
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        assert settings(server) == {**USERS, MAX_DISCHARGE: 0} and server.battery == 0
        server.refused.clear()
        driver.release({})
        advance(plugin.SETTLE_S)
        assert settings(server) == USERS and driver.limits_held is False


@pytest.mark.parametrize('changes', [{MODE: 0}, {MODE: 3}, {CHARGE_SLOTS: 0}, {END: 0x1700}])
def test_another_control_is_noticed_while_the_battery_is_charged(changes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(0, plugin.SETTLE_S, 60):
            driver.apply(CHARGE, {})
            advance(60)
        driver.apply(CHARGE, {})
        server.registers.update(changes)
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert reason(lambda: driver.apply(CHARGE, {})) == 'forcible_foreign'
        server.writes.clear()
        driver.release({})
        # What is not from this plugin stays.
        assert settings(server) == {**USERS, MODE: SELF_USE, **changes}
        assert not set(changes) & {register for register, _ in server.writes}


def test_the_release_leaves_a_mode_of_another_control_also_when_it_is_by_slots():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.registers[MODE] = 3
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert reason(lambda: driver.apply(CHARGE, {})) == 'forcible_foreign'
        server.registers[MODE] = BY_SLOTS
        driver.release({})
        assert settings(server) == {**USERS, MODE: BY_SLOTS}


@pytest.mark.parametrize('changes', [{CHARGE_SLOTS: 0b1000010}, {CHARGE_SLOTS: 0b1000001, SLOT: 0x7F14}, {OUTSIDE: 0}])
def test_slots_that_the_user_sets_during_a_charge_stay_but_that_of_the_charge_does_not(changes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(0, plugin.SETTLE_S + 60, 60):
            driver.apply(CHARGE, {})
            advance(60)
        server.registers.update(changes)
        driver.release({})
        assert settings(server) == {**USERS, **changes, CHARGE_SLOTS: changes.get(CHARGE_SLOTS, 1) & 63}


@pytest.mark.parametrize('command', [CHARGE, HOLD])
@pytest.mark.parametrize('mode,expected', [(3, 'forcible_foreign'), (2, 'storage_mode')])
def test_another_mode_is_noticed_at_once_also_during_and_right_after_a_charge(command, mode, expected):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        driver.apply(command, {})
        server.registers[MODE] = mode
        advance(plugin.SETTINGS_MAX_AGE_S if command is CHARGE else 5)
        expected = 'forcible_foreign' if command is CHARGE else expected
        assert reason(lambda: driver.apply(command, {})) == expected
        server.writes.clear()
        assert reason(lambda: driver.apply(command, {})) == expected and not server.writes
        driver.release({})
        for _ in range(2):
            advance(plugin.SETTLE_S)
        assert settings(server) == {**USERS, MODE: mode} and driver.limits_held is False


def test_a_slot_the_device_refuses_to_take_back_is_given_back_by_the_next_release():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.refused[SLOT] = 65
        assert reason(lambda: driver.release({})) == 'rejected' and server.battery == -500
        server.refused.clear()
        driver.release({})
        assert settings(server) == USERS


def test_a_charge_ends_also_when_other_settings_are_not_shown():
    with controlled(solar=0) as (driver, server, advance):
        server.frozen = {MAX_DISCHARGE: 1100}
        driver.apply(HOLD, {})
        for _ in range(plugin.REPEATS):
            advance(plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        server.refused[MODE] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.refused.clear()
        driver.apply(HOLD, {})
        assert server.registers[MODE] == SELF_USE and server.battery == 0


def test_a_lost_answer_does_not_give_up_a_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.refused[MAX_CHARGE] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value)
        server.refused.clear()
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_charge_starts_although_a_limit_had_no_effect_before():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        for _ in range(2):
            advance(plugin.EFFECT_S)
        server.forced = None
        driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('mode,expected', [(3, 'forcible_foreign'), (BY_SLOTS, 'storage_mode')])
def test_the_mode_is_read_again_right_before_a_charge(mode, expected):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        server.registers[MODE] = mode
        server.writes.clear()
        assert reason(lambda: driver.apply(CHARGE, {})) == expected and not server.writes


@pytest.mark.parametrize('changes,minutes', [({MODE: 3}, 1), ({MODE: SELF_USE}, 8), ({SLOT: 0x7F14}, 8)])
def test_no_power_is_written_over_that_of_another_control(changes, minutes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(minutes):
            driver.apply(CHARGE, {})
            advance(60)
        driver.apply(CHARGE, {})
        server.registers.update(changes)
        server.writes.clear()
        assert reason(lambda: driver.apply(BatteryCommand('grid_charge', 6000), {})) == 'forcible_foreign'
        assert not server.writes


def test_less_power_is_set_at_once_and_more_only_from_5_percent():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        for wanted, percent in ((3990, 39), (3950, None), (4390, None), (4400, 44)):
            assert sent(server, driver, BatteryCommand('grid_charge', wanted)) == (
                [(SLOT, WEDNESDAY | percent)] if percent else [])


def test_a_charge_limit_that_is_refused_at_first_is_raised_later_during_the_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.refused[MAX_CHARGE] = 65
        driver.apply(CHARGE, {})
        assert server.battery == 1000
        server.refused.clear()
        advance(plugin.REFUSED_MOST_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_charge_the_device_acknowledges_but_does_not_take_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.registers[MODE] = SELF_USE
        advance(plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('commands', [True, False])
def test_a_mode_that_the_user_sets_after_a_charge_is_not_changed_back(commands):
    with controlled(solar=0) as (driver, server, advance):
        for command in (CHARGE, HOLD):
            driver.apply(command, {})
        server.registers[MODE] = 2
        for _ in range(plugin.SETTLE_S // 60 + 2):
            advance(60)
            if commands:
                assert reason(lambda: driver.apply(HOLD, {})) == 'storage_mode'
        assert server.registers[MODE] == 2


def test_a_small_charge_gets_a_slot_with_little_power():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('grid_charge', 300), {})
        assert server.battery == 300


def test_an_end_the_device_does_not_take_is_repeated_and_then_ends_the_control():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        server.frozen, server.registers[MODE] = {MODE: BY_SLOTS}, BY_SLOTS
        advance(plugin.SETTLE_S)
        assert server.registers[MODE] == SELF_USE
        driver.apply(HOLD, {})
        for _ in range(plugin.REPEATS):
            advance(plugin.SETTLE_S)
        assert reason(lambda: driver.apply(HOLD, {})) == 'readback_mismatch'


def test_a_charge_too_small_for_the_device_only_blocks_discharging():
    with controlled(solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', plugin.STEP_W - 1)) == [
            (MAX_CHARGE, 0), (MAX_DISCHARGE, 0)]


def test_without_permission_a_grid_charge_is_declined():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and driver.features.grid_charge


# Late, empty and lost answers

@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_a_value_the_device_has_refused_does_not_count_as_an_own_one(limit):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(FREE, {})
            driver.apply(BatteryCommand('limits', 1000, 1000), {})
            advance(60)
        server.refused[limit] = 65
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', *((400, 1000) if limit == MAX_CHARGE else (1000, 400))), {})
        server.refused.clear()
        server.registers[limit] = 40
        assert reason(lambda: driver.apply(HOLD if limit == MAX_DISCHARGE else BatteryCommand('limits', 0, 1000), {})
                      ) == 'forcible_foreign'


def test_a_repetition_after_the_release_that_is_refused_is_reported_at_once():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        server.refused[MAX_DISCHARGE] = 65
        advance(plugin.SETTLE_S)
        assert len(driver.telemetry_status) == 1 and driver.limits_held is True
        server.refused.clear()
        for _ in range(2):
            advance(plugin.SETTLE_S)
        assert driver.telemetry_status == [] and driver.limits_held is False


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_an_impossible_limit_is_no_change_by_another_control(limit):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(HOLD, {})
            advance(60)
        for server.frozen in ({limit: 0xFFFF}, {}):
            advance(60)
        driver.apply(HOLD, {})
        assert server.battery == 0


@pytest.mark.parametrize('lag', [8, 60, 300])
@pytest.mark.parametrize('commands', [(HOLD, FREE), (CHARGE, HOLD), (CHARGE, HOLD, CHARGE, FREE)])
def test_a_value_shown_late_is_never_taken_for_the_users_own(commands, lag):
    with controlled(solar=0) as (driver, server, advance):
        server.lag = lag
        for command in commands:
            driver.apply(command, {})
            advance(5)
        driver.release({})
        advance(5)
        driver.apply(commands[0], {})
        again = restarted(driver)
        again.release({})
        assert settings(server) == USERS
        server.tick(lag)
        again.close()


def test_a_block_from_before_a_restart_that_is_only_shown_later_is_not_taken_for_the_users():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.frozen = {MAX_DISCHARGE: 1100}
        again.release({})
        for _ in range(plugin.SETTLE_S // 60 - 1):
            advance(60, by=again)
        server.frozen, server.registers[MAX_DISCHARGE] = {}, 0
        advance(61, by=again)
        assert server.registers[MAX_DISCHARGE] == 1100 and again.limits_held is True
        again.close()


@pytest.mark.parametrize('kept', [None, 0, 1101])
def test_a_remembered_value_that_is_no_limit_is_not_written_back(kept):
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        again = restarted(driver)
        again.held_settings = {'max_charge_power': kept, 'max_discharge_power': 770}
        again.release({})
        assert (server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]) == (1000, 770)
        again.close()


def test_the_time_without_an_answer_starts_again_after_one():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[0x3644] = 4
        advance(60)
        server.errors.clear()
        advance(30)
        server.errors[0x3644] = 4
        for _ in range(plugin.UNREAD_S // 30):
            advance(30)
            assert driver.telemetry_status == []


def test_the_limits_are_unknown_while_the_battery_reports_no_voltage():
    with controlled({0x4069: 0}) as (driver, *_):
        with pytest.raises(DeviceReadError):
            driver.power_limits({})


@pytest.mark.parametrize('before', [0, 40])
def test_settings_that_cannot_be_read_back_after_the_release_are_reported(before):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[0x3644] = 4
        for _ in range(before):
            advance(60)
        driver.release({})
        for minute in range(1, 60):
            advance(60)
            assert len(driver.telemetry_status) == (60 * minute > plugin.UNREAD_S)
        assert driver.telemetry_status[0]['details']['reason'] == 'settings_unconfirmed'
        assert driver.read_diagnostics['failure'] is None
        server.errors.clear()
        advance(60)
        assert driver.telemetry_status == [] and driver.limits_held is False


def test_a_limit_from_before_a_restart_shown_for_long_is_not_taken_for_the_users():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 8
        driver.apply(HOLD, {})
        advance(60)
        driver.apply(BatteryCommand('limits', 10000, 1000), {})
        advance(5)
        again = restarted(driver)
        again.release({})
        advance(4, by=again)
        server.frozen = {MAX_DISCHARGE: server.shown(MAX_DISCHARGE)}
        assert server.shown(MAX_DISCHARGE) not in (0, server.registers[MAX_DISCHARGE])
        advance(2 * plugin.SETTLE_S, by=again)
        assert again.limits_held is True
        server.frozen.clear()
        advance(2 * plugin.SETTLE_S, by=again)
        assert again.limits_held is False
        again.close()


@pytest.mark.parametrize('register,count', [
    (0x4000, 1), (0x4004, 1), (0x4069, 1), (0x4069, 2), (0x40A0, 1), (0x3604, 1), (0x3644, 1), (0x3644, 2)])
def test_answers_of_zeros_do_not_end_the_control(register, count):
    with controlled(solar=0) as (driver, server, _):
        for command in (HOLD, CHARGE, HOLD):
            driver.connection.sample = driver.connection.identified = None
            server.stale[register] = count
            try:
                driver.apply(command, {})
            except DeviceReadError as error:
                assert brief_device_failure(error)
                server.stale.clear()
                driver.apply(command, {})
            assert server.battery == (4000 if command is CHARGE else 0)
        driver.release({})
        assert {**settings(server), CHARGE_SLOTS: 0} == {**USERS, CHARGE_SLOTS: 0}


@pytest.mark.parametrize('command', [HOLD, CHARGE])
@pytest.mark.parametrize('changes', [{0x406F: 20000}, {0x406F: 20000, 0x40A6: 0}, {0x4069: 0}])
def test_a_missing_value_does_not_cost_the_others_while_the_battery_is_controlled(command, changes):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(command, {})
        server.registers.update(changes)
        value = driver.read({}, NOW)
        assert value.soc is None and watts(value)['solar'] == 0


def test_a_lost_repetition_does_not_cost_the_measurements_and_is_made_up_for():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        server.refused[MAX_DISCHARGE] = 'lost'
        advance(plugin.SETTLE_S)
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        assert driver.limits_held is True
        server.refused.clear()
        advance(plugin.SETTLE_S)
        assert server.registers[MAX_DISCHARGE] == 1100


def test_a_failed_read_after_the_release_does_not_cost_the_measurements():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(plugin.SETTLE_S, reads=False)
        server.errors[0x3644] = 'lost'
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        server.errors.clear()
        driver.read({}, NOW)
        assert driver.limits_held is False


@pytest.mark.parametrize('fault', ['lost', 'landed'])
@pytest.mark.parametrize('register', [MAX_CHARGE, MAX_DISCHARGE, END, SLOT, CHARGE_SLOTS, MODE])
@pytest.mark.parametrize('first,second,after', [
    (FREE, BatteryCommand('limits', 1000, 500), HOLD), (BatteryCommand('limits', 1000, 500), FREE, HOLD),
    (HOLD, CHARGE, HOLD), (CHARGE, HOLD, CHARGE), (CHARGE, BatteryCommand('grid_charge', 6000), CHARGE)])
def test_a_lost_answer_is_made_up_for_by_the_next_command(first, second, after, register, fault):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(first, {})
        server.refused[register] = fault
        try:
            driver.apply(second, {})
        except ModbusError as error:
            assert brief_device_failure(error)
        server.refused.clear()
        advance(5)
        driver.apply(after, {})
        assert server.battery == (4000 if after is CHARGE else 0)
        driver.release({})
        assert settings(server) == USERS


@pytest.mark.parametrize('seed', range(12))
def test_whatever_happens_the_battery_obeys_and_everything_is_given_back(seed):
    """Random commands, releases and restarts; late, empty, lost and refused answers; a display that stands still."""
    chance = Random(seed)
    commands = [FREE, HOLD, CHARGE, BatteryCommand('grid_charge', 6000), BatteryCommand('limits', 3000, 1000),
                BatteryCommand('limits', 0, 0), BatteryCommand('limits', 1000, 10000), None]
    users = {**USERS, MAX_CHARGE: 950, MAX_DISCHARGE: 850}
    with controlled(users, solar=0, house=4000) as (driver, server, advance):
        def attempt(action):
            try:
                action()
                return True
            except GridChargeUnavailable:
                return False
            except OSError as error:
                assert brief_device_failure(error) or server.refused, error
                return False
        for _ in range(60):
            server.lag = chance.choice((0, 0, 8, 60, 300))
            command = chance.choice(commands)
            step = (lambda: driver.apply(command, {})) if command else lambda: driver.release({})
            server.stale = {chance.choice((0x3604, 0x3644, 0x4000, 0x4069, 0x40A0)): 1} if chance.random() < .2 else {}
            server.refused = ({chance.choice((MAX_CHARGE, MAX_DISCHARGE, BEGIN, END, SLOT, CHARGE_SLOTS, MODE)):
                               chance.choice(('lost', 'landed', 65))} if chance.random() < .3 else {})
            server.frozen = {MAX_DISCHARGE: server.shown(MAX_DISCHARGE)} if chance.random() < .1 else {}
            attempt(step)
            server.stale, server.refused = {}, {}
            attempt(lambda: advance(chance.choice((1, 5, 20, 90, 200)), by=driver))
            if attempt(step):
                if command is None:
                    # Released means that the house gets its power from the battery.
                    assert server.battery == -4000
                elif command.mode == 'grid_charge':
                    assert server.battery == command.charge_w
                else:
                    assert -command.discharge_w <= server.battery <= command.charge_w
            if chance.random() < .1:
                driver = restarted(driver)
        server.lag, server.frozen = 0, {}
        for _ in range(40):
            attempt(lambda: driver.release({}))
            advance(30, by=driver)
        assert settings(server) == users and driver.limits_held is False
        driver.close()
