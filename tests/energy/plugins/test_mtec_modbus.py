"""M-TEC Energy Butler GEN3: register profile, current limits and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import mtec_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.mtec_modbus import BATTERY_CONTROL, GENERAL, mtec

FREE, HOLD = BatteryCommand('limits', 8000, 8000), BatteryCommand('block_discharge', 8000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
LIMITS = (52601, 52603)


def word(value):
    return value & 0xFFFF


def power(watts):
    """The settings of a charge with ``watts`` on a device rated at 10 kW."""
    return (50207, word(-watts // 10), 1000, word(-1000), 0)


STARTED = [power(4000), (50000, BATTERY_CONTROL), power(4000)]
STOPPED = [(50207, 0, 800, word(-800), 1), (50000, GENERAL)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, register):
    return sum(1 for function, start, _ in server.requests if function == 3 and start == register)


def limits(server):
    return tuple(server.registers[register] for register in LIMITS)


def modes(server):
    return [write for write in server.writes if write[0] == 50000]


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [100000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            mtec(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds, reads=True, by=driver):
            now[0] += seconds
            server.tick(seconds)
            if reads:
                by.read({}, NOW)
        with patch.object(plugin, 'sleep', side_effect=lambda seconds: advance(seconds, reads=False)):
            yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def restarted(driver, **options):
    """The driver after a restart of Home Assistant, with the marks that were kept."""
    again = BATTERY_DRIVERS['mtec_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True,
        **options})
    again.limits_held, again.held_settings = driver.limits_held, dict(driver.held_settings)
    # The network module serves one connection only.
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
    # 20 A at 400 V are the most the battery takes and gives.
    (9500, 500, (8000, 0), {'solar': 9500, 'inverter_ac': 1500, 'grid': -1000, 'house_total': 500}),
    (0, 9000, (0, 8000), {'solar': 0, 'inverter_ac': 8000, 'grid': 1000, 'house_total': 9000})])
def test_measurements_have_canonical_signs(solar, house, battery, expected):
    with mtec(solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert value.soc == 50 and (value.charge, value.discharge) == battery and watts(value) == expected
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


@pytest.mark.parametrize('changes,missing', [
    # The device has lost its meter, or its battery.
    ({18001: 1 << 2}, {'grid', 'house_total'}),
    ({18001: 1 << 3}, {'battery_soc', 'battery_charge', 'battery_discharge'}),
    ({30254: 0}, {'battery_soc', 'battery_charge', 'battery_discharge'}), ({33000: 0xFFFF}, {'battery_soc'}),
    ({11028: 0xFFFF}, {'solar'}), ({11016: 0x7FFF}, {'inverter_ac', 'house_total'}),
    ({30256: 0}, {'battery_charge', 'battery_discharge'})])
def test_a_value_that_is_missing_or_impossible_is_named(changes, missing):
    with mtec() as (driver, server):
        server.registers.update(changes)
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


@pytest.mark.parametrize('power,direction', [(2500, 1), (-2500, 0), (2500, 2), (-2500, 2)])
def test_a_direction_that_does_not_match_the_power_is_no_reading_but_a_small_one_is(power, direction):
    with mtec() as (driver, server):
        server.registers[30256] = direction
        server.set(30258, power)
        driver.read({}, NOW)
        assert driver._source_problems['battery_charge']['reason'] == 'sign_conflict'
        server.set(30258, -200)
        assert driver.read({}, NOW).charge == 200


@pytest.mark.parametrize('contained', [True, False])
@pytest.mark.parametrize('solar,house,backup', [(6000, 2000, 1500), (0, 1700, 1700), (0, 400, 200)])
def test_a_backup_output_that_the_ac_power_leaves_out_is_added(contained, solar, house, backup):
    with mtec(solar=solar, house=house) as (driver, server):
        server.backup = 0 if contained else backup
        server.balance()
        server.set(30230, backup)
        assert watts(driver.read({}, NOW))['house_total'] == house


@pytest.mark.parametrize('states,expected', [
    ([2], 'grid'), ([5], 'backup'),
    # Waiting (or an empty answer), checking or a fault do not say whether there is a grid.
    ([0], None), ([2, 3], 'grid'),
    ([5, 0], 'backup'), ([5, 1], 'backup'), ([5, 3], 'backup'), ([5, 1, 2], 'grid')])
def test_off_grid_operation_is_reported(states, expected):
    with mtec() as (driver, server):
        for state in states:
            server.registers[10105] = state
            supply = driver.read({}, NOW).power_supply
        assert supply == (expected and PowerSupplyReading(expected, NOW))


@pytest.mark.parametrize('minutes', [1, 10])
@pytest.mark.parametrize('before,state,renewed', [
    (2, 0, True), (2, 1, False), (2, 3, False), (2, 4, False), (5, 0, False)])
def test_only_waiting_renews_the_last_report_that_there_is_a_grid(before, state, renewed, minutes):
    with mtec() as (driver, server):
        server.registers[10105] = before
        driver.read({}, NOW)
        driver.client.close()
        server.registers[10105] = state
        later = NOW + timedelta(minutes=minutes)
        # Without a new report the last one counts for two minutes.
        assert driver.read({}, later).power_supply == (
            PowerSupplyReading('grid', later) if renewed else PowerSupplyReading('unknown', None) if minutes > 2 else
            PowerSupplyReading('backup' if before == 5 else 'grid', NOW))


def test_the_supply_told_last_goes_on_to_count_after_an_interruption():
    with mtec() as (driver, server):
        driver.read({}, NOW)
        server.registers[10105] = 0
        driver.client.close()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


@pytest.mark.parametrize('refused', [False, True])
def test_an_empty_state_does_not_renew_the_supply_told_last(refused):
    with mtec() as (driver, server):
        if refused:
            server.errors[10100] = 2
        driver.read({}, NOW)
        later = NOW + timedelta(seconds=60)
        server.stale = dict.fromkeys((10100, 10105), 9)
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
        for clock, state in enumerate((0, 2, 1, 3, 0, 5, 1, 3, 2), 1):
            server.registers[10105] = state
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 5 + [True] * 3 + [False]


def test_the_grid_meter_can_be_left_to_another_device():
    with mtec(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('code,accepted', [
    (0x1E00, True), (0x1F09, True), (0x2004, True), (0x2005, True), (0x2C01, True), (0x1E0A, False), (0x0301, False)])
def test_only_the_known_series_are_accepted(code, accepted):
    with mtec({10008: code}) as (driver, server):
        if accepted:
            assert driver.read({}, NOW).soc == 50
        else:
            assert reason(lambda: driver.read({}, NOW)) == 'device_identity' and asked(server, 11000) == 0


@pytest.mark.parametrize('unit,accepted', [
    (1, True), (252, True), (255, True), (0, False), (256, False), (254.5, False)])
def test_the_addresses_of_the_network_module_are_accepted(unit, accepted):
    if not accepted:
        with pytest.raises(PluginParameterError):
            with mtec(unit_id=unit):
                pass
        return
    with mtec(unit_id=unit) as (driver, server):
        server.unit = unit
        assert driver.read({}, NOW).soc == 50 and driver.device_key.endswith(f':{unit}')


# Setup

@pytest.mark.parametrize('changes,expected', [
    ({}, (10240, 8000, 8000)),
    # A cold battery takes little for the moment, a full one nothing.
    ({33021: 10}, (10240, 8000, 8000)), ({33021: 10, 33023: 100}, (10240, None, None)),
    ({33021: 0, 33023: 0}, (10240, None, None)),
    ({33021: 400, 30254: 2000}, (10240, 5000, 5000)), ({32008: 0}, (None, 8000, 8000)),
    ({10008: 0x2C01}, (10240, None, None)), ({30254: 0}, (10240, None, None))])
def test_the_setup_takes_size_and_powers_from_the_device(changes, expected):
    with mtec(changes, solar=500) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(*expected, hybrid=True, grid_meter=None)
        assert not server.writes and not driver.client.connected


def test_a_meter_whose_values_make_no_sense_is_not_proposed():
    with mtec(solar=0, house=-9000) as (driver, _):
        assert driver.nameplate().grid_meter is None


def test_the_setup_does_without_the_size_and_notices_a_meter():
    with mtec(solar=0, house=9000) as (driver, server):
        server.errors[32007] = 2
        assert driver.nameplate() == BatteryNameplate(None, 8000, 8000, hybrid=True, grid_meter=True)


# Limits

def test_without_consent_nothing_is_written():
    with mtec() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('changes,expected', [
    ({}, (8000, 8000)), ({52603: 100}, (8000, 4000)), ({33021: 0}, (10000, 8000)), ({33021: 900}, (10000, 8000)),
    ({30254: 6000}, (10000, 10000)), ({30254: 2000, 33023: 900}, (4000, 5000)), ({10008: 0x2C01}, None)])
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
    with controlled(solar=0, house=1000) as (driver, server, advance):
        assert sent(server, driver, HOLD) == [(52603, 0)] and server.battery == 0
        server.solar = 4000
        advance(5)
        assert server.battery == 3000
        assert sent(server, driver, HOLD) == []


def test_limits_are_rounded_down_and_only_written_on_a_real_change():
    with controlled() as (driver, server, _):
        # 2039 W at 400 V.
        assert sent(server, driver, BatteryCommand('limits', 8000, 2039)) == [(52603, 50)]
        assert sent(server, driver, BatteryCommand('limits', 8000, 2090)) == []
        assert sent(server, driver, BatteryCommand('limits', 1500, 2160)) == [(52601, 37), (52603, 54)]
        # Blocking and the own limit are never a small change.
        assert sent(server, driver, BatteryCommand('limits', 1500, 60)) == [(52603, 1)]
        assert sent(server, driver, BatteryCommand('limits', 1500, 0)) == [(52603, 0)]
        assert sent(server, driver, FREE) == [(52601, 2000), (52603, 2000)]


def test_a_voltage_that_moves_with_the_load_costs_no_writes_but_a_real_drift_does():
    with controlled() as (driver, server, advance):
        command = BatteryCommand('limits', 10000, 5000)
        assert sent(server, driver, command) == [(52603, 125)]
        written = []
        for step in range(300):
            server.registers[30254] = 4000 + 60 * (step % 6)
            advance(15)
            written += sent(server, driver, command)
        assert not written
        server.registers[30254] = 5000
        advance(15)
        assert sent(server, driver, command) == [(52603, 100)]


@pytest.mark.parametrize('command,count', [(FREE, 0), (BatteryCommand('limits', 8000, 2000), 1)])
def test_a_battery_limit_that_changes_all_the_time_is_not_followed_by_writes(command, count):
    with controlled() as (driver, server, advance):
        for step in range(60):
            server.registers.update({33021: 150 + step % 40, 33023: 150 + step % 40})
            advance(60)
            charge, discharge = driver.power_limits({})
            limited = BatteryCommand('limits', min(command.charge_w, charge), min(command.discharge_w, discharge))
            driver.apply(limited, {})
        assert len(server.writes) == count


def test_a_block_holds_whatever_discharge_power_comes_with_it():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('block_discharge', 8000, 8000), {})
        assert server.registers[52603] == server.battery == 0


def test_the_release_writes_the_former_limits_back_and_only_once():
    with controlled({52601: 150, 52603: 180}) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        assert dict(driver.held_settings) == {'max_charge_current': 150, 'max_discharge_current': 180}
        server.writes.clear()
        for _ in range(2):
            driver.release({})
        assert server.writes == [(52601, 150), (52603, 180)]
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
        assert marks == [(True, {'max_charge_current': 2000, 'max_discharge_current': 2000}, [])]


@pytest.mark.parametrize('enabled', [False, True])
def test_after_a_restart_the_former_limits_are_still_known(enabled):
    with controlled({52601: 150, 52603: 180}) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=enabled)
        if enabled:
            # Both are written once, as the device may show an old value; the full power is not given back first.
            assert sent(server, again, BatteryCommand('limits', 8000, 2000)) == [(52601, 150), (52603, 50)]
        server.writes.clear()
        again.release({})  # Also when control has been switched off in the options meanwhile.
        assert server.writes == [(52601, 150), (52603, 180)][enabled:] and limits(server) == (150, 180)
        again.close()


def test_a_limit_from_before_a_restart_is_given_back_also_by_a_late_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        again = restarted(driver)
        advance(2 * plugin.SETTLE_S, reads=False)
        again.apply(CHARGE, {})
        again.release({})
        assert limits(server) == (2000, 2000)
        again.close()


def test_a_battery_left_blocked_gets_the_factory_limit_back():
    with controlled({52603: 0}) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 8000), {})
        driver.release({})
        assert limits(server) == (2000, 2000)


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
        former = server.registers[52603]
        driver.release({})
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[52603] = former
        advance(plugin.SETTLE_S)
        assert server.registers[52603] == former and driver.limits_held is False


def test_another_device_at_the_address_gets_no_release():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.client.close()
        server.registers[10008] = 0x7777
        server.writes.clear()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            assert reason(lambda: driver.release({})) == 'device_identity'
        assert not server.writes


@pytest.mark.parametrize('changes', [{10008: 0x2005}, {10008: 0x2C01}, {50010: 1}])
@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_device_that_must_not_be_controlled_gets_no_release_either(command, changes):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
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
        server.registers.update({50010: 1, 52603: 0})
        server.writes.clear()
        for _ in range(2):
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
        assert limits(server) == (2000, 2000)


@pytest.mark.parametrize('noticed', [0, 60])
@pytest.mark.parametrize('restart', [False, True])
def test_the_release_leaves_a_limit_that_something_else_has_set(noticed, restart):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(BatteryCommand('limits', 1000, 0), {})
            advance(60)
        server.registers[52603] = 120
        server.writes.clear()
        advance(noticed, reads=bool(noticed))
        for command in (FREE, HOLD):
            assert reason(lambda: driver.apply(command, {})) == 'forcible_foreign'
        if restart:
            driver = restarted(driver)
        server.writes.clear()
        driver.release({})
        for _ in range(2):
            advance(plugin.SETTLE_S, by=driver)
        assert restart or not [limit for limit, _ in server.writes if limit == 52603]
        assert limits(server) == (2000, 120) and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('limit', [52601, 52603])
def test_the_release_looks_for_changes_that_nothing_has_noticed_yet(limit):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        for _ in range(plugin.SETTLE_S // 60):
            advance(60)
        server.registers[limit] = 120
        driver.release({})
        assert limits(server) == ((120, 2000) if limit == 52601 else (2000, 120))


def test_a_limit_that_was_never_written_is_looked_at_before_the_first_write():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(HOLD, {})
            advance(60)
        server.registers[52601] = 120
        advance(plugin.SAMPLE_MAX_AGE_S + 1, reads=False)
        assert reason(lambda: driver.apply(BatteryCommand('limits', 1000, 0), {})) == 'forcible_foreign'
        assert server.registers[52601] == 120


@pytest.mark.parametrize('again', [False, True])
def test_a_change_just_before_the_first_command_may_be_shown_late(again):
    with controlled(solar=0) as (driver, server, advance):
        if again:
            driver.apply(HOLD, {})
            driver.release({})
        for _ in range(2 * plugin.SETTLE_S // 60):
            advance(60)
        driver.apply(HOLD, {})
        for server.frozen in ({52603: 120}, {}):
            advance(60)
        driver.apply(HOLD, {})
        assert server.registers[52603] == 0


def test_the_mark_stays_until_the_last_limit_is_confirmed():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        server.refused[52601] = 3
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
        server.refused[52603] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.refused.clear()
        advance(2 * plugin.SETTLE_S, reads=False)
        driver.apply(HOLD, {})
        assert server.registers[52603] == 0
        driver.release({})
        assert limits(server) == (2000, 2000)
        driver.close()


def test_a_limit_from_before_a_restart_is_an_own_one_also_when_the_first_command_fails():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        driver = restarted(driver)
        server.refused[52601] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 500, 8000), {})
        server.refused.clear()
        advance(2 * plugin.SETTLE_S, reads=False)
        driver.apply(BatteryCommand('limits', 500, 8000), {})
        driver.release({})
        assert limits(server) == (2000, 2000)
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


def test_a_change_noticed_before_the_release_does_not_stop_the_next_control():
    with controlled() as (driver, server, advance):
        for _ in range(0, plugin.SETTLE_S + 1, plugin.SETTINGS_MAX_AGE_S):
            driver.apply(HOLD, {})
            advance(plugin.SETTINGS_MAX_AGE_S)
        server.registers[52603] = 120
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.release({})
        driver.apply(HOLD, {})
        assert server.registers[52603] == 0


def test_a_release_without_a_command_before_needs_no_device():
    with controlled() as (driver, server, _):
        driver.release({})
        assert not server.requests


@pytest.mark.parametrize('changes,expected', [
    ({50000: 0x0102}, 'storage_mode'), ({50000: BATTERY_CONTROL}, 'forcible_foreign'),
    ({50010: 2}, 'remote_control_unsupported'), ({10008: 0x2C01}, 'control_unsupported')])
def test_an_inverter_that_must_not_be_commanded_is_left_alone(changes, expected):
    with controlled(changes) as (driver, server, _):
        for command in (HOLD, CHARGE, FREE):
            assert reason(lambda: driver.apply(command, {})) == expected
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('state', [3, 4])
def test_a_device_with_a_fault_gets_no_new_command_but_the_release(state):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[10105] = state
        advance(60)
        server.writes.clear()
        for server.stale[10100] in (0, 1):
            with pytest.raises(DeviceReadError):
                driver.apply(FREE, {})
            advance(60)
        assert not server.writes
        driver.release({})
        assert limits(server) == (2000, 2000)


def test_a_parallel_system_is_not_forgotten_over_an_empty_answer():
    with controlled({50010: 1}) as (driver, server, advance):
        for server.stale[50010] in (1, 0, 1, 1):
            with pytest.raises((ModbusError, DeviceReadError)):
                driver.apply(HOLD, {})
            advance(plugin.SETTINGS_MAX_AGE_S)
        assert not server.writes


@pytest.mark.parametrize('changes', [{33002: 1}, {33000: 0xFFFF}, {30256: 2, 30258: 0, 30259: 1000}])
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
    (50000, BATTERY_CONTROL, 'forcible_foreign'), (50000, 0x0102, 'storage_mode'), (52603, 120, 'forcible_foreign')])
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
        assert limits(server) == (2000, 120 if register == 52603 else 2000) and not modes(server)


def test_a_setting_that_is_not_taken_is_written_again_a_few_times_and_then_reported_once():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.frozen, server.registers[52603] = {52603: 2000}, 2000
        server.writes.clear()
        for minute in range(60):
            advance(60)
            driver.apply(HOLD, {})
            passed = 60 * (minute + 1) // plugin.SETTLE_S
            assert len(server.writes) == min(passed, plugin.REPEATS)
            assert len(driver.telemetry_status) == (passed > plugin.REPEATS)
        assert server.writes == [(52603, 0)] * plugin.REPEATS
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and notice['details']['stage'] == 'readback'
        advance(plugin.LATE_S)
        assert len(server.writes) == plugin.REPEATS + 1
        server.frozen.clear()
        advance(plugin.SETTLE_S)
        assert driver.telemetry_status == [] and limits(server) == (2000, 0)
        # The next one that is not taken is written again soon.
        driver.apply(BatteryCommand('limits', 8000, 4000), {})
        server.frozen, server.registers[52603] = {52603: 0}, 0
        advance(plugin.SETTLE_S)
        assert limits(server) == (2000, 100)


def test_a_release_the_device_acknowledges_but_does_not_carry_out_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(1)
        driver.release({})
        server.registers[52603] = 0
        advance(plugin.SETTLE_S)
        assert limits(server) == (2000, 2000) and server.battery == -500 and driver.limits_held is True
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False


@pytest.mark.parametrize('before', [0, plugin.REPEATS])
def test_after_the_release_a_setting_is_not_written_again_forever(before):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        # Repetitions during the control do not count.
        server.frozen = {52603: 2000} if before else {}
        for _ in range(before):
            advance(plugin.SETTLE_S)
        driver.release({})
        server.frozen = {52603: 0}
        server.writes.clear()
        for _ in range(5 * plugin.LATE_S // 3600):
            advance(3600)
            driver.release({})
        assert server.writes == [(52603, 2000)] * plugin.REPEATS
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
        server.registers[52603] = 120
        for _ in range(0, 2 * plugin.SETTLE_S, 60):
            advance(60)
        assert limits(server) == (2000, 120) and driver.limits_held is False


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_battery_found_blocked_is_free_after_the_release(command):
    with controlled({52603: 0}, solar=0) as (driver, server, _):
        driver.apply(command, {})
        driver.release({})
        assert limits(server) == (2000, 2000) and server.battery == -500


@pytest.mark.parametrize('command,forced,limit', [
    (HOLD, -3000, (52603, 0)), (BatteryCommand('limits', 0, 8000), 3000, (52601, 0))])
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


@pytest.mark.parametrize('command,writes', [(FREE, 0), (BatteryCommand('limits', 1000, 8000), 1)])
def test_a_battery_beyond_the_limits_of_the_user_is_not_the_matter_of_the_control(command, writes):
    with controlled({52603: 50}, solar=0, house=3000) as (driver, server, advance):
        server.forced = -3000
        for _ in range(0, 2 * plugin.EFFECT_S, 10):
            driver.apply(command, {})
            advance(10)
        assert len(server.writes) == writes


@pytest.mark.parametrize('soc,failure', [(1900, False), (2100, True)])
def test_the_inverter_may_charge_a_nearly_empty_battery_on_its_own(soc, failure):
    with controlled({33000: soc}) as (driver, server, advance):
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
        server.refused[52601] = 3
        assert sent(server, driver, FREE) == [(52603, 2000)]
        with pytest.raises(ModbusError):
            driver.release({})
        assert driver.limits_held is True
        # A lost answer is no refusal.
        advance(plugin.REFUSED_S)
        server.refused[52601] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.release({})
        assert brief_device_failure(failure.value)


def test_a_refused_raise_is_tried_again_soon_and_then_less_often():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused[52603], tried = 3, []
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
        assert sent(server, driver, FREE) == [(52603, 2000)] and server.battery == -500


def test_where_the_former_limit_is_refused_the_battery_gets_what_it_can_use():
    with controlled({33023: 100}, solar=0, house=12000) as (driver, server, advance):
        driver.apply(HOLD, {})
        # What the battery takes now counts, not what it took at the last look.
        server.registers[33023] = 200
        server.highest[52603], full = 250, BatteryCommand('limits', 10000, 10000)
        for wait, writes in ((0, [(52603, 200)]), (0, []), (plugin.REFUSED_S, []), (0, [])):
            advance(wait, reads=wait > 0)
            assert sent(server, driver, full) == writes and server.battery == -8000
        # The refusal is not remembered where the limit in effect slows the battery down, now that it can take more.
        server.registers[33023] = 230
        advance(5)
        assert sent(server, driver, full) == [(52603, 230)] and server.battery == -9200
        assert sent(server, driver, HOLD) == [(52603, 0)]
        server.highest.clear()
        assert sent(server, driver, full) == [(52603, 2000)]


def test_a_refused_smaller_raise_keeps_the_control_running_and_the_next_one_is_tried_again_soon():
    with controlled(solar=0, house=4000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 10000, 1000), {})
        server.refused[52603] = 3
        for _ in range(4):
            driver.apply(BatteryCommand('limits', 10000, 2000), {})
            assert server.battery == -1000
            advance(60)
        server.refused.clear()
        driver.apply(BatteryCommand('limits', 10000, 2000), {})
        assert server.battery == -2000
        server.refused[52603] = 3
        driver.apply(BatteryCommand('limits', 10000, 3000), {})
        server.refused.clear()
        driver.apply(BatteryCommand('limits', 10000, 3000), {})
        assert server.battery == -3000


def test_a_refusal_from_before_a_reduction_does_not_delay_the_next_raise():
    with controlled(solar=0, house=4000) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10000, 1000), {})
        server.refused[52603] = 3
        for _ in range(3):
            driver.apply(BatteryCommand('limits', 10000, 2000), {})
        server.refused.clear()
        for command, battery in ((HOLD, 0), (FREE, -4000)):
            driver.apply(command, {})
            assert server.battery == battery


def test_a_raise_that_makes_no_difference_at_present_is_made_all_the_same():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 10000, 2000), {})
        server.registers[33023] = 12
        advance(plugin.SETTINGS_MAX_AGE_S)
        # Refused it can wait longer than one that slows the battery down.
        server.refused[52603] = 3
        assert sent(server, driver, FREE) == []
        server.refused.clear()
        advance(plugin.REFUSED_S - 1)
        assert sent(server, driver, FREE) == []
        advance(1)
        assert sent(server, driver, FREE) == [(52603, 2000)]


def test_a_refused_reduction_is_a_failure():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 8000, 2000), {})
        server.refused[52603] = 3
        assert reason(lambda: driver.apply(HOLD, {})) == 'rejected' and limits(server) == (2000, 50)


# Charging from the grid

def test_a_grid_charge_starts_follows_the_command_and_ends():
    with controlled(solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == STARTED and server.battery == 4000
        assert dict(driver.held_settings) == {
            'max_charge_current': 2000, 'max_discharge_current': 2000, 'max_output_power': 800,
            'max_input_power': word(-800), 'battery_priority': 1}
        for _ in range(40):
            advance(5)
            assert sent(server, driver, CHARGE) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4050)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 5000)) == [power(5000)]
        assert sent(server, driver, FREE) == STOPPED and server.battery == -500
        assert 'max_output_power' in driver.held_settings
        # By now the device cannot show the settings of the charge any more.
        advance(plugin.SETTLE_S)
        assert sent(server, driver, FREE) == []
        assert set(driver.held_settings) == {'max_charge_current', 'max_discharge_current'}


def test_settings_of_the_last_charge_shown_late_are_not_taken_for_the_users():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.lag = 60
        advance(60)
        for command in (HOLD, CHARGE, HOLD):
            driver.apply(command, {})
            advance(5)
        driver.release({})
        assert [server.registers[register] for register in range(50207, 50211)] == [0, 800, word(-800), 1]


def test_a_charge_needs_the_own_charge_limit_and_the_hold_is_set_again_after_it():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        assert sent(server, driver, CHARGE) == [(52601, 2000), *STARTED] and server.battery == 4000
        assert sent(server, driver, HOLD) == STOPPED and limits(server) == (2000, 0)


def test_the_own_charge_limit_also_holds_for_a_charge():
    with controlled({52601: 50}, solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        assert server.battery == 2000 and power(2000) in server.writes


def test_the_release_ends_a_charge_and_gives_everything_back():
    with controlled(solar=0) as (driver, server, advance):
        before = dict(server.registers)
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        driver.release({})
        advance(plugin.SETTLE_S)
        assert {key: server.registers[key] for key in (50000, 50208, 50209, 50210, *LIMITS)} == {
            key: before[key] for key in (50000, 50208, 50209, 50210, *LIMITS)}
        assert server.registers[50207] == 0 and driver.limits_held is False


@pytest.mark.parametrize('command,written', [
    (CHARGE, [(52601, 2000), *STARTED]), (FREE, [*STOPPED, (52601, 2000), (52603, 2000)]),
    (None, [*STOPPED, (52601, 2000), (52603, 2000)])])
def test_a_charge_from_before_a_restart_goes_on_or_is_ended(command, written):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        server.writes.clear()
        if command is None:
            again.release({})
        else:
            again.apply(command, {})
        assert server.writes == written and server.battery == (4000 if command is CHARGE else -500)
        again.close()


@pytest.mark.parametrize('elapsed', [0, 600])
@pytest.mark.parametrize('command', [HOLD, None])
@pytest.mark.parametrize('settings', [True, False])
def test_a_charge_from_before_a_restart_ends_also_late_and_without_the_remembered_settings(command, settings, elapsed):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        again.held_settings = again.held_settings if settings else {}
        advance(elapsed, reads=False)
        if command is None:
            again.release({})
        else:
            again.apply(command, {})
        assert server.registers[50000] == GENERAL and server.battery == (-500 if command is None else 0)
        again.release({})
        for _ in range(2):
            advance(plugin.SETTLE_S, by=again)
        assert limits(server) == (2000, 2000) and again.limits_held is False
        again.close()


def test_without_the_remembered_settings_another_control_is_left_alone():
    with controlled({50000: BATTERY_CONTROL, 50207: word(-600)}, solar=0) as (driver, server, _):
        driver.limits_held = True
        assert reason(lambda: driver.apply(HOLD, {})) == 'forcible_foreign' and not server.writes
        driver.release({})
        assert not modes(server) and server.registers[50207] == word(-600)


def test_with_unreadable_marks_nothing_is_guessed():
    """The charge may be that of another energy manager."""
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        again.limits_held, again.held_settings = None, {}
        server.writes.clear()
        assert reason(lambda: again.release({})) == 'power_limits_invalid' and again.limits_held is None
        assert reason(lambda: again.apply(HOLD, {})) == 'forcible_foreign' and not server.writes
        again.close()


def test_the_stored_mode_is_only_changed_a_few_times_a_day():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.STARTS_PER_DAY):
            driver.apply(CHARGE, {})
            driver.apply(HOLD, {})
            advance(600)
        for _ in range(3):
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert not driver.grid_charge_available
            driver.apply(HOLD, {})
            advance(600)
        assert len(modes(server)) == 2 * plugin.STARTS_PER_DAY
        advance(plugin.DAY_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('setup,elapsed,tries', [
    (lambda server: setattr(server, 'follows', False), plugin.START_S, 3),
    (lambda server: setattr(server, 'forced', 7000), plugin.EFFECT_S, 2)], ids=['idle', 'too much'])
def test_a_charge_without_the_wanted_effect_is_given_up(setup, elapsed, tries):
    with controlled(solar=0) as (driver, server, advance):
        setup(server)
        for attempt in range(plugin.ATTEMPTS):
            assert driver.grid_charge_available
            driver.apply(CHARGE, {})
            for _ in range(0, elapsed, 5):
                advance(5)
                driver.apply(CHARGE, {})
            advance(5)
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert server.registers[50000] == GENERAL and not driver.grid_charge_available
            assert server.writes.count(power(4000)) == tries * (attempt + 1)
            driver.apply(HOLD, {})
            advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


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
        assert all(server.registers[key] == before[key] for key in (50000, 50208, 50209, 50210, *LIMITS))


@pytest.mark.parametrize('soc,wanted,power,given_up', [
    (9600, 4000, 0, False), (5000, 100, 60, False), (5000, 250, 0, True),
    (9600, 4000, -500, True), (9600, 250, -500, True)])
def test_only_a_nearly_full_battery_may_take_nothing_and_none_may_be_discharged(soc, wanted, power, given_up):
    with controlled({33000: soc}, solar=0) as (driver, server, advance):
        server.forced, failed = power, False
        for second in range(0, 2 * plugin.START_S, 10):
            if driver.grid_charge_available:
                try:
                    driver.apply(BatteryCommand('grid_charge', wanted), {})
                except GridChargeUnavailable:
                    failed = True
            # A reading without a battery power now and then does not start the time again.
            server.registers[18001] = 8 if second % 50 == 0 else 0
            advance(5)
            server.registers[18001] = 0
            advance(5)
        assert failed is given_up and (server.registers[50000] == GENERAL) is given_up


@pytest.mark.parametrize('reduced', [3500, 300])
def test_a_reduction_that_is_not_carried_out_is_written_again_and_then_reported(reduced):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(BatteryCommand('grid_charge', reduced + 200), {})
            advance(60)
        server.frozen, server.forced = {50207: word(-(reduced + 200) // 10)}, reduced + 200
        server.writes.clear()
        for _ in range(0, (plugin.REPEATS + 2) * plugin.SETTLE_S, 60):
            driver.apply(BatteryCommand('grid_charge', reduced), {})
            advance(60)
        assert server.writes == [power(reduced)] * (plugin.REPEATS + 1)
        assert len(driver.telemetry_status) == 1


@pytest.mark.parametrize('register,mode_writes', [(50207, 0), (50000, 0)])
def test_a_refused_step_of_a_charge_does_not_end_the_control(register, mode_writes):
    with controlled(solar=0) as (driver, server, advance):
        server.refused[register] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        assert server.registers[50000] == GENERAL and len(modes(server)) == mode_writes
        assert limits(server) == (2000, 0)
        driver.release({})
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False


def test_a_refused_change_of_the_power_ends_the_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.refused[50207] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert server.registers[50000] == GENERAL and server.battery == -500


@pytest.mark.parametrize('changes,kept', [
    ({50207: word(-600)}, BATTERY_CONTROL), ({50000: GENERAL}, GENERAL), ({50000: 0x0103}, 0x0103)])
def test_another_control_is_noticed_while_the_battery_is_charged(changes, kept):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(0, plugin.SETTLE_S, 60):
            driver.apply(CHARGE, {})
            advance(60)
        driver.apply(CHARGE, {})
        server.registers.update(changes)
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert reason(lambda: driver.apply(CHARGE, {})) == 'forcible_foreign'
        driver.release({})
        # The mode stays as the other control has set it, and so does its power.
        assert server.registers[50000] == kept and server.registers[50207] == changes.get(50207, 0)
        assert limits(server) == (2000, 2000)


@pytest.mark.parametrize('command', [CHARGE, HOLD, None])
@pytest.mark.parametrize('changes,expected', [
    ({50000: 0x0102}, 'storage_mode'), ({50000: BATTERY_CONTROL, 50207: word(-600)}, 'forcible_foreign')])
def test_another_control_is_noticed_at_once_also_during_and_right_after_a_charge(command, changes, expected):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        if command is None:
            driver, command = restarted(driver), HOLD
            driver.apply(HOLD, {})
        driver.apply(command, {})
        server.registers.update(changes)
        advance(plugin.SETTINGS_MAX_AGE_S if command is CHARGE else 5, by=driver)
        expected = 'forcible_foreign' if command is CHARGE else expected
        assert reason(lambda: driver.apply(command, {})) == expected
        server.writes.clear()
        assert reason(lambda: driver.apply(command, {})) == expected and not server.writes
        driver.release({})
        for _ in range(2):
            advance(plugin.SETTLE_S, by=driver)
        assert {key: server.registers[key] for key in changes} == changes and limits(server) == (2000, 2000)
        assert driver.limits_held is False
        driver.client.close()


def test_a_charge_that_another_control_took_over_and_ended_is_not_started_again():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        server.registers[50207] = word(-600)
        advance(60)
        assert reason(lambda: driver.apply(CHARGE, {})) == 'forcible_foreign'
        server.writes.clear()
        server.registers[50000] = GENERAL
        for _ in range(0, 2 * plugin.SETTLE_S, 60):
            advance(60)
        assert not server.writes


def test_the_release_leaves_the_power_of_another_control_that_has_ended_the_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        server.registers[50207] = word(-600)
        advance(60)
        assert reason(lambda: driver.apply(CHARGE, {})) == 'forcible_foreign'
        server.registers[50000] = GENERAL
        server.writes.clear()
        driver.release({})
        assert {register for register, *_ in server.writes} <= set(LIMITS) and server.registers[50207] == word(-600)


def test_another_control_that_takes_over_while_the_end_of_a_charge_is_not_shown_is_left_alone():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        server.frozen = {register: server.registers[register] for register in (50000, *range(50207, 50211))}
        driver.apply(HOLD, {})
        # The charge goes on: the mode is sent once more, later than the power.
        server.forced = 3000
        for seconds in (1, plugin.REPEAT_S):
            advance(seconds)
        driver.apply(HOLD, {})
        server.forced = None
        advance(plugin.SETTLE_S - plugin.REPEAT_S)
        server.writes.clear()
        server.frozen[50207] = word(-600)
        advance(plugin.REPEAT_S + 1)
        assert not server.writes


def test_a_release_leaves_the_settings_of_another_control_also_when_it_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        server.registers[50207] = word(-600)
        server.refused[52603] = 3
        assert reason(lambda: driver.release({})) == 'rejected'
        server.registers[50000] = GENERAL
        server.refused.clear()
        server.writes.clear()
        advance(5)
        driver.release({})
        assert server.writes == [(52603, 2000)]


def test_settings_of_a_charge_that_the_device_refuses_to_take_back_are_given_back_by_the_next_release():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.refused[50207] = 3
        assert reason(lambda: driver.release({})) == 'rejected' and server.registers[50000] == GENERAL
        server.refused.clear()
        assert server.registers[50208] == 1000
        driver.release({})
        assert server.registers[50208] == 800


@pytest.mark.parametrize('lag,waited', [(0, 0), (3, 3), (1000, plugin.CONFIRM_S)])
def test_the_power_is_written_again_once_the_mode_is_shown(lag, waited):
    with controlled(solar=0) as (driver, server, advance):
        advance(10)
        server.lag = lag
        assert sent(server, driver, CHARGE) == STARTED
        assert waited <= server.now - 10 <= waited + plugin.CONFIRM_STEP_S


def test_the_charge_limit_that_is_not_taken_is_raised_again_during_a_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 8000), {})
        driver.apply(CHARGE, {})
        server.registers[52601] = 25
        advance(plugin.SETTLE_S)
        assert server.battery == 1000
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_charge_ends_also_when_other_settings_are_not_shown():
    with controlled(solar=0) as (driver, server, advance):
        server.frozen = {52603: 2000}
        driver.apply(HOLD, {})
        for _ in range(plugin.REPEATS):
            advance(plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        server.refused[50000] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.refused.clear()
        driver.apply(HOLD, {})
        assert server.registers[50000] == GENERAL and server.battery == 0


def test_a_lost_answer_does_not_give_up_a_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.refused[52601] = 'lost'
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


def test_the_release_leaves_a_charge_that_another_control_has_just_taken_over():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        server.registers[50207] = word(-600)
        server.writes.clear()
        driver.release({})
        assert server.registers[50000] == BATTERY_CONTROL
        server.registers[50000] = GENERAL
        for _ in range(0, 2 * plugin.SETTLE_S, 60):
            advance(60)
        assert not {register for register, *_ in server.writes} & {50000, 50207} and driver.limits_held is False


@pytest.mark.parametrize('mode,setpoint,expected', [
    (BATTERY_CONTROL, word(-600), 'forcible_foreign'), (0x0102, 0, 'storage_mode')])
def test_the_mode_is_read_again_right_before_a_charge(mode, setpoint, expected):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.registers.update({50000: mode, 50207: setpoint})
        server.writes.clear()
        assert reason(lambda: driver.apply(CHARGE, {})) == expected and not server.writes


@pytest.mark.parametrize('changes,minutes', [({50207: word(-600)}, 1), ({50000: 0x0102}, 1), ({50000: GENERAL}, 8)])
def test_no_power_is_written_over_that_of_another_control(changes, minutes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(minutes):
            driver.apply(CHARGE, {})
            advance(60)
        server.registers.update(changes)
        server.writes.clear()
        assert reason(lambda: driver.apply(BatteryCommand('grid_charge', 6000), {})) == 'forcible_foreign'
        assert not server.writes


def test_less_power_is_set_at_once_and_more_only_from_100_w():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        for wanted, writes in ((3990, [power(3990)]), (3985, [power(3980)]), (4080, []), (4090, [power(4090)])):
            assert sent(server, driver, BatteryCommand('grid_charge', wanted)) == writes


def test_a_charge_limit_that_is_refused_at_first_is_raised_later_during_the_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.refused[52601] = 3
        driver.apply(CHARGE, {})
        assert server.battery == 1000
        server.refused.clear()
        advance(plugin.REFUSED_MOST_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_charge_the_device_acknowledges_but_does_not_take_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.registers[50000] = GENERAL
        advance(plugin.SETTLE_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('below', [0, 99])
def test_a_charge_too_small_for_the_device_only_blocks_discharging(below):
    with controlled(solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', below)) == [(52601, below // 40), (52603, 0)]


def test_without_permission_a_grid_charge_is_declined():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes


@pytest.mark.parametrize('limit', [52601, 52603])
def test_a_value_the_device_has_refused_does_not_count_as_an_own_one(limit):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(FREE, {})
            driver.apply(BatteryCommand('limits', 1000, 1000), {})
            advance(60)
        server.refused[limit] = 3
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', *((500, 1000) if limit == 52601 else (1000, 500))), {})
        server.refused.clear()
        server.registers[limit] = 12
        assert reason(lambda: driver.apply(HOLD if limit == 52603 else BatteryCommand('limits', 0, 1000), {})
                      ) == 'forcible_foreign'


# A network module that shows written values late, answers with zeros or loses an answer

@pytest.mark.parametrize('lag', [0, 8, 60, 300])
def test_a_value_shown_late_is_never_taken_for_the_users_own(lag):
    with controlled({52601: 150, 52603: 180}, solar=0) as (driver, server, advance):
        server.lag = lag
        for command in (HOLD, FREE, BatteryCommand('limits', 1000, 500), HOLD, FREE, HOLD):
            driver.apply(command, {})
            advance(5)
        driver.release({})
        advance(5)
        driver.apply(HOLD, {})
        again = restarted(driver)
        again.release({})
        assert limits(server) == (150, 180)
        for _ in range(3):
            advance(plugin.SETTLE_S, by=again)
        assert again.limits_held is False
        again.close()


def test_a_block_from_before_a_restart_that_is_only_shown_later_is_not_taken_for_the_users():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.frozen = {52603: 2000}
        again.release({})
        for _ in range(plugin.SETTLE_S // 60 - 1):
            advance(60, by=again)
        server.frozen, server.registers[52603] = {}, 0
        advance(61, by=again)
        assert server.registers[52603] == 2000 and again.limits_held is True
        again.close()


@pytest.mark.parametrize('kept', [None, 0, 0xFFFF])
def test_a_remembered_value_that_is_no_limit_is_not_written_back(kept):
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        again = restarted(driver)
        again.held_settings = {'max_charge_current': kept, 'max_discharge_current': 1400}
        again.release({})
        assert (server.registers[52601], server.registers[52603]) == (2000, 1400)
        again.close()


def test_the_time_without_an_answer_starts_again_after_one():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[52600] = 4
        advance(60)
        server.errors.clear()
        advance(30)
        server.errors[52600] = 4
        for _ in range(plugin.UNREAD_S // 30):
            advance(30)
            assert driver.telemetry_status == []


def test_the_limits_are_unknown_while_the_battery_reports_no_voltage():
    with controlled({30254: 0}) as (driver, *_):
        with pytest.raises(DeviceReadError):
            driver.power_limits({})


@pytest.mark.parametrize('before', [0, 40])
def test_settings_that_cannot_be_read_back_after_the_release_are_reported(before):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[52600] = 4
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
        driver.apply(BatteryCommand('limits', 8000, 1000), {})
        advance(5)
        again = restarted(driver)
        again.release({})
        advance(4, by=again)
        server.frozen = {52603: server.shown(52603)}
        assert server.shown(52603) not in (0, server.registers[52603])
        advance(2 * plugin.SETTLE_S, by=again)
        assert again.limits_held is True
        server.frozen.clear()
        advance(2 * plugin.SETTLE_S, by=again)
        assert again.limits_held is False
        again.close()


@pytest.mark.parametrize('lag', [0, 8, 60, 300])
@pytest.mark.parametrize('seconds', [5, 45, 200])
def test_a_charge_runs_and_ends_although_the_mode_is_shown_late(lag, seconds):
    with controlled(solar=0) as (driver, server, advance):
        server.lag = lag
        for _ in range(0, seconds, 5):
            driver.apply(CHARGE, {})
            advance(5)
            assert server.battery == 4000
        for _ in range(0, 2 * plugin.SETTLE_S, 5):
            driver.apply(FREE, {})
            assert server.battery == -500
            advance(5)
        assert modes(server) == [(50000, BATTERY_CONTROL), (50000, GENERAL)]
        driver.apply(CHARGE, {})
        driver.release({})
        for _ in range(4):
            advance(plugin.SETTLE_S)
        assert driver.limits_held is False and len(modes(server)) == 4


@pytest.mark.parametrize('mode', [{}, {50000: GENERAL}])
def test_a_running_charge_costs_no_writes_when_the_device_never_shows_its_settings(mode):
    with controlled(solar=0) as (driver, server, advance):
        server.frozen = {register: server.registers[register] for register in range(50207, 50211)} | mode
        for _ in range(60):
            driver.apply(CHARGE, {})
            advance(60)
            assert server.battery == 4000
        assert server.writes == STARTED


def test_a_mode_that_the_user_sets_after_a_charge_is_not_changed_back():
    with controlled(solar=0) as (driver, server, advance):
        for command in (CHARGE, HOLD):
            driver.apply(command, {})
        server.registers[50000] = 0x0102
        for _ in range(plugin.SETTLE_S // 60 + 2):
            advance(60)
        assert server.registers[50000] == 0x0102


def test_a_charge_that_goes_on_after_its_end_is_ended_again_and_then_ends_the_control():
    with controlled(solar=0) as (driver, server, advance):
        for command in (CHARGE, FREE):
            driver.apply(command, {})
        server.forced = 4000
        server.writes.clear()
        for _ in range(0, plugin.EFFECT_S + 5, 5):
            advance(5)
            if driver.deviation and plugin.monotonic() - driver.deviation[1] >= plugin.EFFECT_S:
                assert reason(lambda: driver.apply(FREE, {})) == 'readback_mismatch'
            else:
                driver.apply(FREE, {})
        assert modes(server) == [(50000, GENERAL)]


def test_a_battery_that_takes_the_surplus_of_another_pv_system_after_a_charge_is_no_failure():
    with controlled(solar=0, house=-3000) as (driver, server, advance):
        for command in (CHARGE, *[FREE] * 60):
            driver.apply(command, {})
            advance(5)
        assert server.battery == 3000 and len(modes(server)) == 2


def test_a_mode_that_does_not_end_is_written_again_and_then_ends_the_control():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        driver.apply(HOLD, {})
        server.writes.clear()
        server.frozen = {50000: BATTERY_CONTROL}
        for _ in range(plugin.REPEATS):
            driver.apply(HOLD, {})
            advance(plugin.SETTLE_S)
        assert modes(server) == [(50000, GENERAL)] * plugin.REPEATS
        assert reason(lambda: driver.apply(HOLD, {})) == 'readback_mismatch'
        driver.release({})
        assert limits(server) == (2000, 2000) and driver.limits_held is True


@pytest.mark.parametrize('register', [10008, 11000, 30230, 33000, 50000, 50010, 52503, 52600])
def test_a_single_answer_of_zeros_does_not_end_the_control(register):
    with controlled(solar=0) as (driver, server, advance):
        for command in (HOLD, CHARGE, HOLD):
            driver.connection.settings.clear()
            driver.connection.sample = driver.connection.identified = None
            server.stale[register] = 1
            try:
                driver.apply(command, {})
            except DeviceReadError as error:
                assert brief_device_failure(error)
                driver.apply(command, {})
            assert server.battery == (4000 if command is CHARGE else 0)
        driver.release({})
        assert limits(server) == (2000, 2000) and server.registers[50000] == GENERAL


def test_zeros_instead_of_the_setpoint_are_no_other_control():
    with controlled(solar=0) as (driver, server, advance):
        for step in range(8):
            driver.apply(CHARGE, {})
            server.stale[50207] = 2 * (step == 4)
            advance(60)
        assert server.writes == STARTED and server.battery == 4000


def test_zeros_do_not_replace_what_a_charge_has_to_give_back():
    with controlled(solar=0) as (driver, server, _):
        server.stale[50207] = 1
        driver.apply(CHARGE, {})
        assert driver.held_settings['max_output_power'] == 800


@pytest.mark.parametrize('command', [HOLD, CHARGE])
@pytest.mark.parametrize('changes', [{33000: 0xFFFF, 30256: 0}, {30256: 1}])
def test_a_missing_value_does_not_cost_the_others_while_the_battery_is_controlled(command, changes):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(command, {})
        server.registers.update(changes)
        server.set(30258, 1000)
        value = driver.read({}, NOW)
        assert (value.soc is None) != (value.charge is None) and watts(value)['solar'] == 0


def test_a_lost_repetition_does_not_cost_the_measurements_and_is_made_up_for():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[52603] = 0
        server.refused[52603] = 'lost'
        advance(plugin.SETTLE_S)
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        assert driver.limits_held is True
        server.refused.clear()
        advance(plugin.SETTLE_S)
        assert limits(server) == (2000, 2000)


def test_a_failed_read_of_the_limits_after_the_release_does_not_cost_the_measurements():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(plugin.SETTLE_S, reads=False)
        server.stale[52600] = 1
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        assert driver.limits_held is True
        driver.read({}, NOW)
        assert driver.limits_held is False


def test_a_repetition_after_the_release_that_is_refused_is_reported_at_once():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[52603] = 0
        server.refused[52603] = 3
        advance(plugin.SETTLE_S)
        assert len(driver.telemetry_status) == 1 and driver.limits_held is True
        server.refused.clear()
        for _ in range(2):
            advance(plugin.SETTLE_S)
        assert driver.telemetry_status == [] and driver.limits_held is False


@pytest.mark.parametrize('empty', [{52601: 0xFFFF}, {52603: 0xFFFF}])
def test_an_impossible_limit_is_no_change_by_another_control(empty):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(HOLD, {})
            advance(60)
        server.frozen = empty
        advance(60)
        server.frozen = {}
        advance(60)
        driver.apply(HOLD, {})
        assert limits(server) == (2000, 0)


@pytest.mark.parametrize('fault', ['lost', 'landed'])
@pytest.mark.parametrize('register', [52601, 52603, 50207, 50000])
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
        assert limits(server) == (2000, 2000) and server.registers[50000] == GENERAL


@pytest.mark.parametrize('seed', range(12))
def test_whatever_happens_the_battery_obeys_and_everything_is_given_back(seed):
    """Random commands, releases and restarts; late, empty, lost and refused answers; a display that stands still."""
    chance = Random(seed)
    commands = [FREE, HOLD, CHARGE, BatteryCommand('grid_charge', 6000), BatteryCommand('limits', 3000, 1000),
                BatteryCommand('limits', 0, 0), BatteryCommand('limits', 1000, 8000), None]
    settings = (50000, 50207, 52601, 52603)
    with controlled({52601: 190, 52603: 170}, solar=0, house=4000) as (driver, server, advance):
        users = {register: server.registers[register] for register in (50000, *range(50207, 50211), *LIMITS)}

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
            empty = chance.choice((11000, 30230, 33000, 50000, 52600, 50207))
            server.stale = {empty: 1} if chance.random() < .2 else {}
            server.refused = ({chance.choice(settings): chance.choice(('lost', 'landed', 3))}
                              if chance.random() < .3 else {})
            server.frozen = {52603: server.shown(52603)} if chance.random() < .1 else {}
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
        assert {register: server.registers[register] for register in users} == users
        assert driver.limits_held is False
        driver.close()
