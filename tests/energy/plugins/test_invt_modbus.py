"""INVT hybrid inverters: register profile and power limits over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import invt_modbus as plugin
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
from helpers.invt_modbus import MAX_CHARGE, MAX_DISCHARGE, invt

FREE, HOLD = BatteryCommand('limits', 5000, 5000), BatteryCommand('block_discharge', 5000, 0)
CHARGE = BatteryCommand('grid_charge', 3000)


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, register):
    return sum(1 for function, start, _ in server.requests if function == 3 and start == register)


def limits(server):
    return server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [100000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            invt(*args, **{'remote_control': True, **options}) as (driver, server):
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
    again = BATTERY_DRIVERS['invt_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, **options})
    again.limits_held, again.held_settings = driver.limits_held, dict(driver.held_settings)
    driver.client.close()
    return again


def reason(action):
    with pytest.raises(ModbusError) as failure:
        action()
    return failure.value.reason


# Reading

@pytest.mark.parametrize('solar,house,battery,expected', [
    (3000, 500, (2500, 0), {'solar': 3000, 'inverter_ac': 500, 'grid': 0, 'house_total': 500}),
    (0, 1700, (0, 1700), {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}),
    # 40 A at 100 V are the most the battery takes and gives.
    (6000, 500, (4000, 0), {'solar': 6000, 'inverter_ac': 2000, 'grid': -1500, 'house_total': 500}),
    (0, 5500, (0, 4000), {'solar': 0, 'inverter_ac': 4000, 'grid': 1500, 'house_total': 5500})])
def test_measurements_have_canonical_signs(solar, house, battery, expected):
    with invt(solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert value.soc == 50 and (value.charge, value.discharge) == battery and watts(value) == expected
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


@pytest.mark.parametrize('changes,missing', [
    ({0x390A: 0}, {'battery_soc', 'battery_charge', 'battery_discharge'}), ({0x393B: 101}, {'battery_soc'}),
    # The connection to a lithium battery is lost.
    ({0x394C: 0}, {'battery_soc'}), ({0x394C: 0, 0x3139: 0}, set()),
    # The direction of the battery does not match its power.
    ({0x3924: 2}, {'battery_charge', 'battery_discharge'}), ({0x3924: 0}, {'battery_charge', 'battery_discharge'}),
    ({0x381D: 0x7FFF}, {'inverter_ac', 'house_total'}), ({0x3827: 0x7FFF}, {'grid', 'house_total'})])
def test_a_value_that_is_missing_or_impossible_is_named(changes, missing):
    with invt() as (driver, server):
        server.registers.update(changes)
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_a_small_power_may_contradict_the_direction():
    with invt(solar=700) as (driver, server):
        server.registers[0x3924] = 2
        assert driver.read({}, NOW).charge == 200


@pytest.mark.parametrize('contained', [False, True])
@pytest.mark.parametrize('solar', [0, 6000])
def test_the_backup_output_counts_for_the_house_once(solar, contained):
    with invt(solar=solar, house=1500) as (driver, server):
        server.backup, server.contained = 600, contained
        server.balance()
        value = watts(driver.read({}, NOW))
        assert value['house_total'] == 1500 and value['inverter_ac'] == solar - server.battery


@pytest.mark.parametrize('states,expected', [
    ([2], 'grid'), ([5], 'backup'),
    # Waiting, a bypass or a fault do not say whether there is a grid.
    ([1], None), ([2, 3], 'grid'), ([6], None), ([5, 1], 'backup'), ([5, 3], 'backup'), ([5, 3, 2], 'grid')])
def test_off_grid_operation_is_reported(states, expected):
    with invt(solar=0, house=1700) as (driver, server):
        for state in states:
            server.registers[0x3806] = state
            server.balance()
            value = driver.read({}, NOW)
        assert value.power_supply == (expected and PowerSupplyReading(expected, NOW))
        assert watts(value) == {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}


@pytest.mark.parametrize('minutes', [1, 10])
@pytest.mark.parametrize('before,state,renewed', [
    (2, 1, True), (2, 0, False), (2, 3, False), (2, 4, False), (2, 6, False), (5, 1, False)])
def test_only_waiting_renews_the_last_report_that_there_is_a_grid(before, state, renewed, minutes):
    with invt() as (driver, server):
        server.registers[0x3806] = before
        driver.read({}, NOW)
        driver.client.close()
        server.registers[0x3806] = state
        later = NOW + timedelta(minutes=minutes)
        # Without a new report the last one counts for two minutes.
        assert driver.read({}, later).power_supply == (
            PowerSupplyReading('grid', later) if renewed else PowerSupplyReading('unknown', None) if minutes > 2 else
            PowerSupplyReading('backup' if before == 5 else 'grid', NOW))


def test_the_supply_told_last_goes_on_to_count_after_an_interruption():
    with invt() as (driver, server):
        driver.read({}, NOW)
        server.registers[0x3806] = 1
        driver.client.close()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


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
        for clock, state in enumerate((1, 2, 3, 6, 1, 5, 1, 6, 2), 1):
            server.registers[0x3806] = state
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 5 + [True] * 3 + [False]


def test_the_grid_meter_can_be_left_to_another_device():
    with invt(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('kind,rated,serial,accepted', [
    (1, 50, 'XD5K123456', True), (1, 100, 'XD10K12345', True), (2, 50, 'XG5K123456', False), (3, 50, 'BD5K', False),
    (1, 5000, 'XD5K123456', False), (1, 0, 'XD5K123456', False), (1, 50, '', False), (1, 50, '\x01\x02', False)])
def test_only_a_hybrid_inverter_with_a_plausible_power_and_a_serial_number_is_accepted(kind, rated, serial, accepted):
    with invt({0x3068: kind, 0x3000: rated}, serial=serial) as (driver, server):
        if accepted:
            assert driver.read({}, NOW).soc == 50
        else:
            assert reason(lambda: driver.read({}, NOW)) == 'device_identity' and asked(server, 0x3800) == 0


# Setup

@pytest.mark.parametrize('changes,expected', [
    ({}, 4000), ({0x3939: 50}, 4000), ({0x3939: 900}, 5000), ({0x3000: 100, 0x393A: 900}, 9000),
    # A cold, full or empty battery allows little at the moment.
    ({0x3939: 200, 0x393A: 0}, None), ({0x3939: 0, 0x393A: 0}, None), ({0x390A: 0}, None)])
def test_the_setup_takes_the_powers_from_the_device_but_not_the_size(changes, expected):
    with invt(changes, solar=500) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(None, expected, expected, hybrid=True, grid_meter=None)
        assert not server.writes and not driver.client.connected


@pytest.mark.parametrize('kind,solar,house', [(0, 0, -9000), (0, 6000, 500), (9, 0, 9000)])
def test_a_meter_that_nothing_proves_is_not_proposed(kind, solar, house):
    with invt({0x306B: kind}, solar=solar, house=house) as (driver, _):
        assert driver.nameplate().grid_meter is None


def test_a_house_below_zero_does_not_prove_a_meter():
    with invt(solar=0, house=-2000) as (driver, server):
        server.forced = 3000
        server.balance()
        assert driver.nameplate().grid_meter is None


def test_the_setup_notices_a_meter():
    with invt(solar=0, house=9000) as (driver, _):
        assert driver.nameplate().grid_meter is True


# Limits

def test_without_consent_nothing_is_written():
    with invt() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('changes,expected', [
    ({}, (4000, 4000)), ({MAX_DISCHARGE: 200}, (4000, 2000)), ({0x3939: 0}, (5000, 4000)),
    ({0x3939: 900}, (5000, 4000)), ({0x3000: 100}, None)])
def test_the_powers_follow_device_battery_and_own_limits(changes, expected):
    with controlled(changes) as (driver, _, _):
        assert driver.power_limits({}) == expected


def test_what_flows_freely_anyway_is_not_limited():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        driver.release({})
        assert not server.writes


def test_blocked_discharging_leaves_pv_charging_to_the_inverter():
    with controlled(solar=0, house=1000) as (driver, server, advance):
        assert sent(server, driver, HOLD) == [(MAX_DISCHARGE, 0)] and server.battery == 0
        server.solar = 4000
        advance(5)
        assert server.battery == 3000 and sent(server, driver, HOLD) == []


def test_limits_are_rounded_down_and_only_written_on_a_real_change():
    with controlled() as (driver, server, _):
        # 0.1 A are 10 W.
        assert sent(server, driver, BatteryCommand('limits', 5000, 2049)) == [(MAX_DISCHARGE, 204)]
        assert sent(server, driver, BatteryCommand('limits', 5000, 2130)) == []
        assert sent(server, driver, BatteryCommand('limits', 1500, 2250)) == [(MAX_CHARGE, 150), (MAX_DISCHARGE, 225)]
        # Blocking and the own limit are never a small change.
        assert sent(server, driver, BatteryCommand('limits', 1500, 50)) == [(MAX_DISCHARGE, 5)]
        assert sent(server, driver, BatteryCommand('limits', 1500, 0)) == [(MAX_DISCHARGE, 0)]
        assert sent(server, driver, FREE) == [(MAX_CHARGE, 1000), (MAX_DISCHARGE, 1000)]


@pytest.mark.parametrize('volts,writes', [(1000, []), (1080, []), (1200, [(MAX_DISCHARGE, 166)])])
def test_a_limit_follows_the_voltage_only_when_the_power_is_clearly_off(volts, writes):
    with controlled() as (driver, server, advance):
        command = BatteryCommand('limits', 5000, 2000)
        assert sent(server, driver, command) == [(MAX_DISCHARGE, 200)]
        server.registers[0x390A] = volts
        advance(20)
        assert sent(server, driver, command) == writes


@pytest.mark.parametrize('command,count', [(FREE, 0), (BatteryCommand('limits', 5000, 1000), 1)])
def test_a_battery_limit_that_changes_all_the_time_is_not_followed_by_writes(command, count):
    with controlled() as (driver, server, advance):
        for step in range(60):
            server.registers.update({0x3939: 300 + 5 * (step % 20), 0x393A: 300 + 5 * (step % 20)})
            advance(60)
            charge, discharge = driver.power_limits({})
            limited = BatteryCommand('limits', min(command.charge_w, charge), min(command.discharge_w, discharge))
            driver.apply(limited, {})
        assert len(server.writes) == count


def test_a_block_holds_whatever_discharge_power_comes_with_it():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('block_discharge', 5000, 5000), {})
        assert server.registers[MAX_DISCHARGE] == server.battery == 0


def test_the_release_writes_the_former_limits_back_and_only_once():
    with controlled({MAX_DISCHARGE: 700}) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        assert dict(driver.held_settings) == {'max_charge_current': 1000, 'max_discharge_current': 700}
        server.writes.clear()
        for _ in range(3):
            driver.release({})
        assert server.writes == [(MAX_CHARGE, 1000), (MAX_DISCHARGE, 700)]
        # The mark ends when the device has shown them for a while.
        advance(5)
        assert driver.limits_held is True
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False and not driver.held_settings


def test_a_limit_is_marked_as_held_before_it_is_sent():
    with controlled() as (driver, server, _):
        marks = []
        driver.held_listener = lambda held, settings: marks.append((held, dict(settings), list(server.writes)))
        for _ in range(3):
            driver.apply(HOLD, {})
        assert marks == [(True, {'max_charge_current': 1000, 'max_discharge_current': 1000}, [])]


@pytest.mark.parametrize('enabled', [False, True])
def test_after_a_restart_the_former_limits_are_still_known(enabled):
    with controlled({MAX_CHARGE: 900, MAX_DISCHARGE: 700}) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=enabled)
        if enabled:
            # Both are written once, as the device may show an old value; the full power is not given back first.
            limited = BatteryCommand('limits', 5000, 2000)
            assert sent(server, again, limited) == [(MAX_CHARGE, 900), (MAX_DISCHARGE, 200)]
        again.release({})  # Also when control has been switched off in the options meanwhile.
        assert limits(server) == (900, 700)
        again.close()


def test_with_unreadable_marks_nothing_is_guessed():
    with controlled({MAX_DISCHARGE: 0}) as (driver, server, _):
        driver.limits_held = None
        assert reason(lambda: driver.release({})) == 'power_limits_invalid' and driver.limits_held is None
        assert not server.writes


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('limits', 1000, 5000)])
def test_a_battery_found_blocked_is_free_after_the_release(command):
    with controlled({MAX_DISCHARGE: 0}, solar=0) as (driver, server, _):
        driver.apply(command, {})
        driver.release({})
        assert limits(server) == (1000, 1000) and server.battery == -500


def test_a_release_writes_nothing_that_was_given_back_already():
    with controlled(solar=0) as (driver, server, _):
        for command in (HOLD, FREE):
            driver.apply(command, {})
        server.writes.clear()
        driver.release({})
        assert not server.writes


def test_a_value_of_an_earlier_control_counts_as_the_users_later():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 5000, 1000), {})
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
        server.registers[0x3068] = 0x7777
        server.writes.clear()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            assert reason(lambda: driver.release({})) == 'device_identity'
        assert not server.writes


@pytest.mark.parametrize('changes', [{0x3000: 100}, {0x3139: 0}])
def test_a_device_that_must_not_be_controlled_gets_no_release_either(changes):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver = restarted(driver)
        server.registers.update(changes)
        server.writes.clear()
        for _ in range(2):
            assert reason(lambda: driver.release({})) in ('control_unsupported', 'remote_control_unsupported')
            advance(plugin.SETTLE_S, by=driver)
        assert not server.writes and driver.limits_held is True
        driver.close()


def test_a_release_is_not_repeated_on_another_device_and_stays_visibly_open():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers.update({0x3139: 0, MAX_DISCHARGE: 0})
        server.writes.clear()
        for _ in range(2):
            advance(plugin.SETTLE_S)
        assert not server.writes and driver.limits_held is True and len(driver.telemetry_status) == 1


def test_a_repetition_after_the_release_that_is_refused_is_reported_at_once():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        server.refused[MAX_DISCHARGE] = 3
        advance(plugin.SETTLE_S)
        assert len(driver.telemetry_status) == 1 and driver.limits_held is True
        server.refused.clear()
        for _ in range(2):
            advance(plugin.SETTLE_S)
        assert driver.telemetry_status == [] and driver.limits_held is False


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
        assert limits(server) == (1000, 1000)


@pytest.mark.parametrize('noticed', [0, 60])
@pytest.mark.parametrize('restart', [False, True])
def test_the_release_leaves_a_limit_that_something_else_has_set(noticed, restart):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(BatteryCommand('limits', 1000, 0), {})
            advance(60)
        server.registers[MAX_DISCHARGE] = 400
        advance(noticed or plugin.SAMPLE_MAX_AGE_S + 1, reads=bool(noticed))
        for command in (FREE, HOLD):
            assert reason(lambda: driver.apply(command, {})) == 'forcible_foreign'
        if restart:
            driver = restarted(driver)
        server.writes.clear()
        driver.release({})
        for _ in range(2):
            advance(plugin.SETTLE_S, by=driver)
        assert restart or not [limit for limit, _ in server.writes if limit == MAX_DISCHARGE]
        assert limits(server) == (1000, 400) and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_the_release_looks_for_changes_that_nothing_has_noticed_yet(limit):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        for _ in range(plugin.SETTLE_S // 60):
            advance(60)
        server.registers[limit] = 400
        driver.release({})
        assert limits(server) == ((400, 1000) if limit == MAX_CHARGE else (1000, 400))


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_the_release_does_not_wait_for_a_limit_the_device_does_not_show(limit):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        server.frozen = {limit: 0xFFFF}
        driver.release({})
        assert limits(server) == (1000, 1000) and driver.read_diagnostics['failure'] is None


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
        assert limits(server) == (1000, 0)


def test_a_limit_from_before_a_restart_is_given_back_also_by_a_late_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        again = restarted(driver)
        advance(2 * plugin.SETTLE_S, reads=False)
        again.apply(BatteryCommand('limits', 500, 5000), {})
        again.release({})
        assert limits(server) == (1000, 1000)
        again.close()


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
        assert limits(server) == (1000, 1000)
        driver.close()


def test_a_limit_from_before_a_restart_is_an_own_one_also_when_the_first_command_fails():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        driver = restarted(driver)
        server.refused[MAX_CHARGE] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 500, 5000), {})
        server.refused.clear()
        advance(2 * plugin.SETTLE_S, reads=False)
        driver.apply(BatteryCommand('limits', 500, 5000), {})
        driver.release({})
        assert limits(server) == (1000, 1000)
        driver.close()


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


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_a_value_the_device_has_refused_does_not_count_as_an_own_one(limit):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(FREE, {})
            driver.apply(BatteryCommand('limits', 1000, 1000), {})
            advance(60)
        server.refused[limit] = 3
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', *((400, 1000) if limit == MAX_CHARGE else (1000, 400))), {})
        server.refused.clear()
        server.registers[limit] = 40
        advance(60)
        assert reason(lambda: driver.apply(HOLD, {})) == 'forcible_foreign'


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
    ({0x3111: 1}, 'storage_mode'), ({0x314A: 1}, 'forcible_foreign'), ({0x3140: 1}, 'forcible_foreign'),
    ({0x3000: 100}, 'control_unsupported'), ({0x3139: 0}, 'control_unsupported')])
def test_an_inverter_that_must_not_be_commanded_is_left_alone(changes, expected):
    with controlled(changes) as (driver, server, _):
        for command in (HOLD, FREE):
            assert reason(lambda: driver.apply(command, {})) == expected
        driver.release({})
        assert not server.writes


def test_another_control_is_not_forgotten_over_an_empty_or_refused_answer():
    with controlled({0x314A: 1}) as (driver, server, advance):
        for server.stale[0x313F], error in ((1, None), (0, None), (0, 2), (0, 2)):
            server.errors = {0x313F: error} if error else {}
            assert reason(lambda: driver.apply(HOLD, {})) == 'forcible_foreign'
            advance(plugin.SETTINGS_MAX_AGE_S)
        assert not server.writes


def test_what_another_device_has_told_does_not_count():
    with controlled({0x314A: 1}) as (driver, server, advance):
        assert reason(lambda: driver.apply(HOLD, {})) == 'forcible_foreign'
        server.registers[0x3001] += 1
        server.errors[0x313F] = 2
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S)
        driver.apply(HOLD, {})
        assert limits(server) == (1000, 0)


def test_older_firmware_without_remote_control_can_be_limited():
    with controlled() as (driver, server, advance):
        server.errors[0x313F] = 2
        for _ in range(3):
            driver.apply(HOLD, {})
            advance(plugin.SETTINGS_MAX_AGE_S)
        assert server.writes == [(MAX_DISCHARGE, 0)] and asked(server, 0x313F) == 1


def test_a_charge_from_the_grid_is_declined():
    with controlled() as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and driver.features.grid_charge and not driver.grid_charge_available


@pytest.mark.parametrize('state', [3, 4])
def test_a_device_with_a_fault_gets_no_new_command_but_the_release(state):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[0x3806] = state
        advance(5)
        server.writes.clear()
        with pytest.raises(DeviceReadError):
            driver.apply(FREE, {})
        assert not server.writes
        driver.release({})
        assert limits(server) == (1000, 1000)


@pytest.mark.parametrize('changes', [{0x393B: 101}, {0x3924: 1}, {0x394C: 0}])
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
    (0x3111, 1, 'storage_mode'), (0x3140, 1, 'forcible_foreign'), (MAX_DISCHARGE, 400, 'forcible_foreign')])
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
        assert limits(server) == (1000, 400 if register == MAX_DISCHARGE else 1000)


def test_a_limit_that_is_not_taken_is_written_again_a_few_times_and_then_reported_once():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.frozen, server.registers[MAX_DISCHARGE] = {MAX_DISCHARGE: 1000}, 1000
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
        driver.apply(BatteryCommand('limits', 5000, 2000), {})
        server.frozen, server.registers[MAX_DISCHARGE] = {MAX_DISCHARGE: 0}, 0
        advance(plugin.SETTLE_S)
        assert server.registers[MAX_DISCHARGE] == 200


def test_a_release_the_device_acknowledges_but_does_not_carry_out_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(1)
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        advance(plugin.SETTLE_S)
        assert server.registers[MAX_DISCHARGE] == 1000 and server.battery == -500 and driver.limits_held is True
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False


@pytest.mark.parametrize('before', [0, plugin.REPEATS])
def test_after_the_release_a_setting_is_not_written_again_forever(before):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        # Repetitions during the control do not count.
        server.frozen = {MAX_DISCHARGE: 1000} if before else {}
        for _ in range(before):
            advance(plugin.SETTLE_S)
        driver.release({})
        server.frozen = {MAX_DISCHARGE: 0}
        server.writes.clear()
        for _ in range(5 * plugin.LATE_S // 3600):
            advance(3600)
            driver.release({})
        assert server.writes == [(MAX_DISCHARGE, 1000)] * plugin.REPEATS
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


def test_a_missing_reading_does_not_start_the_time_beyond_a_limit_anew():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(1)
        volts = server.registers[0x390A]
        for server.registers[0x390A] in (volts, 0, volts):
            advance(plugin.EFFECT_S // 3)
        assert reason(lambda: driver.apply(HOLD, {})) == 'readback_mismatch'


@pytest.mark.parametrize('command,forced,limit', [
    (HOLD, -3000, (MAX_DISCHARGE, 0)), (BatteryCommand('limits', 0, 5000), 3000, (MAX_CHARGE, 0))])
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


@pytest.mark.parametrize('command,writes', [(FREE, 0), (BatteryCommand('limits', 1000, 5000), 1)])
def test_a_battery_beyond_the_limits_of_the_user_is_not_the_matter_of_the_control(command, writes):
    with controlled({MAX_DISCHARGE: 200}, solar=0, house=3000) as (driver, server, advance):
        server.forced = -3000
        for _ in range(0, 2 * plugin.EFFECT_S, 10):
            driver.apply(command, {})
            advance(10)
        assert len(server.writes) == writes


@pytest.mark.parametrize('soc,failure', [(19, False), (21, True)])
def test_the_inverter_may_charge_a_nearly_empty_battery_on_its_own(soc, failure):
    with controlled({0x393B: soc}) as (driver, server, advance):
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
        server.refused[MAX_CHARGE] = 0x0B
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1000)]
        with pytest.raises(ModbusError):
            driver.release({})
        assert driver.limits_held is True
        # A lost answer is no refusal.
        advance(plugin.REFUSED_S)
        server.refused[MAX_CHARGE] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.release({})
        assert brief_device_failure(failure.value)


# The second code is also the one of a gateway that got no answer: then the limit may be another one now.
@pytest.mark.parametrize('code,unknown', [(3, False), (0x0B, True)])
def test_a_refused_raise_is_tried_again_soon_and_then_less_often(code, unknown):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused[MAX_DISCHARGE], tried = code, []
        for second in range(0, 300, 5):
            server.requests.clear()
            driver.apply(FREE, {})
            if any(function == 6 for function, *_ in server.requests):
                tried.append(second)
            advance(5)
        assert tried == [0, 5, 15, 35, 65, 105, 155, 215, 275]
        server.refused.clear()
        assert sent(server, driver, BatteryCommand('limits', 10000, 0)) == [(MAX_DISCHARGE, 0)] * unknown
        advance(plugin.REFUSED_MOST_S)
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1000)] and server.battery == -500


@pytest.mark.parametrize('code,unknown', [(3, False), (0x0B, True)])
def test_where_the_former_limit_is_refused_the_battery_gets_what_it_can_use(code, unknown):
    with controlled({0x393A: 200}, solar=0, house=6000) as (driver, server, advance):
        driver.apply(HOLD, {})
        # What the battery takes now counts, not what it took at the last look.
        server.registers[0x393A] = 400
        server.highest[MAX_DISCHARGE], server.illegal = 950, code
        lowered = [(MAX_DISCHARGE, 400)]
        for wait, writes in ((0, lowered), (0, []), (plugin.REFUSED_S, lowered * unknown), (0, [])):
            advance(wait, reads=wait > 0)
            assert sent(server, driver, FREE) == writes and server.battery == -4000
        # The refusal is not remembered where the limit in effect slows the battery down, now that it can take more.
        server.registers[0x393A] = 450
        advance(5)
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 450)] and server.battery == -4500
        assert sent(server, driver, HOLD) == [(MAX_DISCHARGE, 0)]
        server.highest.clear()
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1000)]


def test_a_refused_smaller_raise_keeps_the_control_running_and_the_next_one_is_tried_again_soon():
    with controlled(solar=0, house=4000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 5000, 1000), {})
        server.refused[MAX_DISCHARGE] = 3
        for _ in range(4):
            driver.apply(BatteryCommand('limits', 5000, 2000), {})
            assert server.battery == -1000
            advance(60)
        server.refused.clear()
        driver.apply(BatteryCommand('limits', 5000, 2000), {})
        assert server.battery == -2000
        server.refused[MAX_DISCHARGE] = 3
        driver.apply(BatteryCommand('limits', 5000, 3000), {})
        server.refused.clear()
        driver.apply(BatteryCommand('limits', 5000, 3000), {})
        assert server.battery == -3000


def test_a_refusal_from_before_a_reduction_does_not_delay_the_next_raise():
    with controlled(solar=0, house=4000) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 5000, 1000), {})
        server.refused[MAX_DISCHARGE] = 3
        for _ in range(3):
            driver.apply(BatteryCommand('limits', 5000, 2000), {})
        server.refused.clear()
        for command, battery in ((HOLD, 0), (FREE, -4000)):
            driver.apply(command, {})
            assert server.battery == battery


def test_a_raise_that_makes_no_difference_at_present_is_made_all_the_same():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 5000, 2000), {})
        server.registers[0x393A] = 50
        advance(plugin.SETTINGS_MAX_AGE_S)
        # Refused it can wait longer than one that slows the battery down.
        server.refused[MAX_DISCHARGE] = 3
        assert sent(server, driver, FREE) == []
        server.refused.clear()
        advance(plugin.REFUSED_S - 1)
        assert sent(server, driver, FREE) == []
        advance(1)
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 1000)]


@pytest.mark.parametrize('code', [3, 0x0B])
def test_a_refused_reduction_is_a_failure(code):
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 5000, 2000), {})
        server.refused[MAX_DISCHARGE] = code
        assert reason(lambda: driver.apply(HOLD, {})) == 'rejected' and server.registers[MAX_DISCHARGE] == 200


# Late, empty and lost answers

@pytest.mark.parametrize('lag', [8, 60])
def test_a_value_shown_late_is_never_taken_for_the_users_own(lag):
    with controlled({MAX_CHARGE: 900, MAX_DISCHARGE: 700}, solar=0) as (driver, server, advance):
        server.lag = lag
        for command in (HOLD, FREE, BatteryCommand('limits', 1000, 500), FREE):
            driver.apply(command, {})
            advance(5)
        driver.release({})
        advance(5)
        driver.apply(HOLD, {})
        again = restarted(driver)
        again.release({})
        assert limits(server) == (900, 700)
        for _ in range(3):
            advance(plugin.SETTLE_S, by=again)
        assert again.limits_held is False and limits(server) == (900, 700)
        again.close()


def test_a_block_from_before_a_restart_that_is_only_shown_later_is_not_taken_for_the_users():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.frozen = {MAX_DISCHARGE: 1000}
        again.release({})
        for _ in range(plugin.SETTLE_S // 60 - 1):
            advance(60, by=again)
        server.frozen, server.registers[MAX_DISCHARGE] = {}, 0
        advance(61, by=again)
        assert server.registers[MAX_DISCHARGE] == 1000 and again.limits_held is True
        again.close()


@pytest.mark.parametrize('kept', [None, 0, 1001])
def test_a_remembered_value_that_is_no_limit_is_not_written_back(kept):
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        again = restarted(driver)
        again.held_settings = {'max_charge_current': kept, 'max_discharge_current': 700}
        again.release({})
        assert (server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]) == (1000, 700)
        again.close()


def test_the_time_without_an_answer_starts_again_after_one():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[0x3111] = 4
        advance(60)
        server.errors.clear()
        advance(30)
        server.errors[0x3111] = 4
        for _ in range(plugin.UNREAD_S // 30):
            advance(30)
            assert driver.telemetry_status == []


def test_the_limits_are_unknown_while_the_battery_reports_no_voltage():
    with controlled({0x390A: 0}) as (driver, *_):
        with pytest.raises(DeviceReadError):
            driver.power_limits({})


@pytest.mark.parametrize('before', [0, 40])
def test_settings_that_cannot_be_read_back_after_the_release_are_reported(before):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[0x3111] = 4
        for _ in range(before):
            advance(60)
        server.errors.clear()
        driver.release({})
        server.errors[0x3111] = 4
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
        driver.apply(BatteryCommand('limits', 5000, 1000), {})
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
    (0x3068, 1), (0x3001, 1), (0x3800, 1), (0x3800, 2), (0x3908, 1), (0x3908, 2), (0x3111, 1), (0x3111, 2),
    (0x313F, 1)])
def test_answers_of_zeros_do_not_end_the_control(register, count):
    with controlled(solar=0) as (driver, server, _):
        for command in (HOLD, FREE, HOLD):
            driver.connection.sample = None
            driver.connection.settings.clear()
            server.stale[register] = count
            try:
                driver.apply(command, {})
            except DeviceReadError as error:
                assert brief_device_failure(error)
                server.stale.clear()
                driver.apply(command, {})
            assert server.battery == (-500 if command is FREE else 0)
        driver.release({})
        assert limits(server) == (1000, 1000)


@pytest.mark.parametrize('fault', ['lost', 'landed'])
@pytest.mark.parametrize('register', [MAX_CHARGE, MAX_DISCHARGE])
@pytest.mark.parametrize('first,second,after', [
    (FREE, BatteryCommand('limits', 1000, 500), HOLD), (BatteryCommand('limits', 1000, 500), FREE, HOLD),
    (HOLD, FREE, FREE)])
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
        assert server.battery == (-500 if after is FREE else 0)
        driver.release({})
        assert limits(server) == (1000, 1000)


@pytest.mark.parametrize('changes', [{0x393B: 101, 0x3924: 2}, {0x3924: 1}])
def test_a_missing_value_does_not_cost_the_others_while_limits_are_in_effect(changes):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.registers.update(changes)
        server.put(0x3908, -1000)
        value = driver.read({}, NOW)
        assert (value.soc is None) != (value.charge is None) and watts(value)['solar'] == 0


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
        assert server.registers[MAX_DISCHARGE] == 1000


@pytest.mark.parametrize('seed', range(12))
def test_whatever_happens_the_battery_obeys_and_everything_is_given_back(seed):
    """Random commands, releases and restarts; late, empty, lost and refused answers; a display that stands still."""
    chance = Random(seed)
    commands = [FREE, HOLD, BatteryCommand('limits', 3000, 1000), BatteryCommand('limits', 0, 0),
                BatteryCommand('limits', 1000, 5000), None]
    with controlled({MAX_CHARGE: 950, MAX_DISCHARGE: 850}, solar=0, house=3000) as (driver, server, advance):
        def attempt(action):
            try:
                action()
                return True
            except OSError as error:
                assert brief_device_failure(error) or server.refused, error
                return False
        for _ in range(60):
            server.lag = chance.choice((0, 0, 8, 60))
            server.solar = chance.choice((0, 6000))
            command = chance.choice(commands)
            step = (lambda: driver.apply(command, {})) if command else lambda: driver.release({})
            server.stale = {chance.choice((0x3800, 0x3908, 0x3111, 0x313F)): 1} if chance.random() < .2 else {}
            server.refused = ({chance.choice((MAX_CHARGE, MAX_DISCHARGE)): chance.choice(('lost', 'landed', 0x0B))}
                              if chance.random() < .3 else {})
            server.frozen = {MAX_DISCHARGE: server.shown(MAX_DISCHARGE)} if chance.random() < .1 else {}
            attempt(step)
            server.stale, server.refused = {}, {}
            attempt(lambda: advance(chance.choice((1, 5, 20, 90, 200)), by=driver))
            if attempt(step):
                if command is None:
                    # Released means that the house gets its power from the battery.
                    assert server.battery == (3000 if server.solar else -3000)
                else:
                    assert -command.discharge_w <= server.battery <= command.charge_w
            if chance.random() < .1:
                driver = restarted(driver)
        server.lag, server.frozen = 0, {}
        for _ in range(40):
            attempt(lambda: driver.release({}))
            advance(30, by=driver)
        assert limits(server) == (950, 850) and driver.limits_held is False
        driver.close()
