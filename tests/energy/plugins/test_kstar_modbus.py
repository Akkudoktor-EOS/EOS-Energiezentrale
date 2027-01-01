"""KSTAR hybrid inverters: register profile and power limits over a local Modbus TCP emulator."""
from contextlib import contextmanager
from datetime import timedelta
from itertools import count
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import kstar_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings, modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.kept_settings import EFFECT_S, REPEAT_S, REPEATS
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.kstar_modbus import MAX_CHARGE, MAX_DISCHARGE, SERIAL, SERIAL_REGISTER, kstar
from helpers.storage_group import storage_group

FREE, HOLD = BatteryCommand('limits', 5000, 5000), BatteryCommand('block_discharge', 5000, 0)
CHARGE = BatteryCommand('grid_charge', 3000)
THREE_PHASE = {3045: 32}
SETTLE, MAX_AGE = plugin.PowerLimits.SETTLE_S, plugin.PowerLimits.MAX_AGE_S


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, register):
    return sum(1 for function, start, _ in server.requests if function in (3, 4) and start == register)


def limits(server):
    return server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [100000.]
    clocks = [patch.object(module, 'monotonic', side_effect=lambda: now[0])
              for module in (plugin, kept_settings, modbus_device)]
    with clocks[0], clocks[1], clocks[2], kstar(*args, **{'remote_control': True, **options}) as (driver, server):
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
    again = BATTERY_DRIVERS['kstar_modbus'](None, {
        'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, **options})
    again.limits_held, again.held_settings = driver.limits_held, dict(driver.held_settings)
    driver.client.close()
    return again


def reason(action):
    with pytest.raises(ModbusError) as failure:
        action()
    return failure.value.reason


# Reading

@pytest.mark.parametrize('device', [{}, THREE_PHASE])
@pytest.mark.parametrize('solar,house,battery,expected', [
    (3000, 500, (2500, 0), {'solar': 3000, 'inverter_ac': 500, 'grid': 0, 'house_total': 500}),
    (0, 1700, (0, 1700), {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}),
    # 80 A at 50 V are the most the battery takes and gives.
    (6000, 500, (4000, 0), {'solar': 6000, 'inverter_ac': 2000, 'grid': -1500, 'house_total': 500}),
    (0, 5500, (0, 4000), {'solar': 0, 'inverter_ac': 4000, 'grid': 1500, 'house_total': 5500})])
def test_measurements_have_canonical_signs(device, solar, house, battery, expected):
    with kstar(device, solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert value.soc == 50 and (value.charge, value.discharge) == battery and watts(value) == expected
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


@pytest.mark.parametrize('changes,missing', [
    ({3063: 0}, {'battery_soc', 'battery_charge', 'battery_discharge', 'house_total'}),
    ({3063: 0xFFFF}, {'battery_soc', 'battery_charge', 'battery_discharge', 'house_total'}),
    ({3063: 200}, {'battery_soc', 'battery_charge', 'battery_discharge', 'house_total'}),
    ({3066: 1200}, {'battery_soc'}),
    # The direction of the battery does not match its power.
    ({3048: 3}, {'battery_charge', 'battery_discharge', 'house_total'}),
    ({3048: 0}, {'battery_charge', 'battery_discharge', 'house_total'})])
def test_a_value_that_is_missing_or_impossible_is_named(changes, missing):
    with kstar() as (driver, server):
        server.registers.update(changes)
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_a_small_power_may_contradict_the_direction():
    with kstar(solar=700) as (driver, server):
        server.registers[3048] = 3
        assert driver.read({}, NOW).charge == 200


@pytest.mark.parametrize('device', [{}, THREE_PHASE])
def test_a_grid_power_with_the_other_sign_is_no_reading(device):
    with kstar(device, solar=0, house=5500) as (driver, server):
        for register in (3100, 3104, 3108):
            server.registers[register] = -server.registers[register] & 0xFFFF
        value = driver.read({}, NOW)
        assert watts(value)['grid'] is None and watts(value)['house_total'] is None and value.discharge == 4000
        assert driver._source_problems['grid']['reason'] == 'sign_conflict'


def test_another_pv_inverter_in_the_house_is_no_turned_meter():
    with kstar(solar=0, house=1000) as (driver, server):
        # 3 kW from elsewhere: the house load of the inverter drops to 0, and 2 kW are fed in.
        server.forced = 0
        server.balance()
        server.registers.update({3100: 2000, 3144: 0})
        assert watts(driver.read({}, NOW))['grid'] == -2000


@pytest.mark.parametrize('states,expected', [
    ([2], 'grid'), ([4], 'grid'), ([6], 'grid'), ([3], 'backup'),
    # Standby or a fault do not say whether there is a grid.
    ([1], None), ([2, 7], 'grid'),
    ([3, 1], 'backup'), ([3, 7], 'backup'), ([3, 7, 2], 'grid')])
def test_off_grid_operation_is_reported(states, expected):
    with kstar(solar=0, house=1700) as (driver, server):
        for state in states:
            server.registers[3046] = state
            server.balance()
            value = driver.read({}, NOW)
        assert value.power_supply == (expected and PowerSupplyReading(expected, NOW))
        assert watts(value) == {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}


@pytest.mark.parametrize('minutes', [1, 10])
@pytest.mark.parametrize('before,state,renewed', [
    (2, 1, True), (4, 5, True), (6, 1, True), (2, 7, False), (2, 9, False), (2, 13, False),
    (3, 1, False), (3, 5, False)])
def test_only_waiting_renews_the_last_report_that_there_is_a_grid(before, state, renewed, minutes):
    with kstar() as (driver, server):
        server.registers[3046] = before
        driver.read({}, NOW)
        driver.client.close()
        server.registers[3046] = state
        later = NOW + timedelta(minutes=minutes)
        # Without a new report the last one counts for two minutes.
        assert driver.read({}, later).power_supply == (
            PowerSupplyReading('grid', later) if renewed else PowerSupplyReading('unknown', None) if minutes > 2 else
            PowerSupplyReading('backup' if before == 3 else 'grid', NOW))


def test_the_supply_told_last_goes_on_to_count_after_an_interruption():
    with kstar() as (driver, server):
        driver.read({}, NOW)
        server.registers[3046] = 1
        driver.client.close()
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0):
            assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


@contextmanager
def regulated():
    """The control with this driver, which is not armed: a cycle with the given state, and whether it is paused."""
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        clock = count(1)

        def paused(state):
            server.registers[3046] = state
            app.tick(NOW, next(clock))
            return app.backup_paused
        yield paused, driver, server


def test_only_backup_pauses_the_control():
    with regulated() as (paused, _, _):
        assert [paused(state) for state in (1, 2, 7, 4, 5, 3, 1, 7, 2)] == [False] * 5 + [True] * 3 + [False]


def test_backup_pauses_the_control_although_a_measurement_fails():
    with regulated() as (paused, driver, server):
        assert not paused(2)
        server.errors[3097] = 4
        assert paused(3)
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', 3097)]
        # A state that does not tell is no new report: the reading fails like any other.
        server.registers[3046] = 7
        with pytest.raises(ModbusError):
            driver.read({}, NOW + timedelta(seconds=5))


def test_nothing_is_read_while_the_inverter_starts():
    with kstar({3046: 0}) as (driver, _):
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)


def test_the_grid_meter_can_be_left_to_another_device():
    with kstar(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('code,battery,name,accepted', [
    (11, 6, 'BluE-S 5000D', True), (2, 1, 'KSE-3.6K-048S', True), (32, 6, 'E10KT', True), (20, 0, 'OEM', True),
    (48, 6, 'BluE-S 5000D', False), (11, 8, 'KSG-5K', False), (11, 6, '', False), (11, 6, '\x01\x02', False)])
def test_only_a_hybrid_inverter_with_a_model_code_and_a_name_is_accepted(code, battery, name, accepted):
    with kstar({3045: code, 3062: battery}, name=name) as (driver, server):
        if accepted:
            assert driver.read({}, NOW).soc == 50
        else:
            assert reason(lambda: driver.read({}, NOW)) == 'device_identity' and asked(server, 3097) == 0


def test_another_model_behind_the_gateway_is_measured_as_such_at_once():
    with kstar(solar=6000) as (driver, server):
        assert watts(driver.read({}, NOW))['inverter_ac'] == 2000
        server.registers.update(THREE_PHASE)
        server.balance()
        assert watts(driver.read({}, NOW)) == {'solar': 6000, 'inverter_ac': 2000, 'grid': -1500, 'house_total': 500}


def test_an_answer_with_another_model_that_the_device_does_not_repeat_is_no_reading():
    with kstar() as (driver, server):
        driver.read({}, NOW)
        server.registers[3045] = 12
        identify = driver.connection.identify

        def repeated():
            server.registers[3045] = 11
            identify()
        with patch.object(driver.connection, 'identify', side_effect=repeated), pytest.raises(DeviceReadError):
            driver.read({}, NOW)


# Setup

@pytest.mark.parametrize('changes,expected', [
    ({}, 4000), ({3070: 10}, 4000), ({3070: 200}, 5000), ({**THREE_PHASE, 3071: 200}, 10000),
    # A cold, full or empty battery allows little at the moment.
    ({3070: 40, 3071: 0}, None), ({3070: 0, 3071: 0}, None), ({3063: 0}, None),
    ({3045: 20}, None)])
def test_the_setup_takes_the_powers_from_the_device_but_not_the_size(changes, expected):
    with kstar(changes, solar=500) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(None, expected, expected, hybrid=True, grid_meter=None)
        assert not server.writes and not driver.client.connected


@pytest.mark.parametrize('house', [-9000, 4100])
def test_a_meter_that_nothing_proves_is_not_proposed(house):
    with kstar(solar=0, house=house) as (driver, server):
        assert driver.nameplate().grid_meter is None


def test_a_grid_power_the_reported_house_load_does_not_support_is_not_proposed():
    with kstar(solar=0, house=0) as (driver, server):
        server.registers[3100] = -3000 & 0xFFFF
        assert driver.nameplate().grid_meter is None


def test_a_house_below_zero_does_not_prove_a_meter():
    with kstar(solar=1000, house=-4000) as (driver, server):
        server.forced = 0
        server.balance()
        server.registers[3144] = 0
        assert driver.nameplate().grid_meter is None


def test_the_setup_notices_a_meter():
    with kstar(solar=0, house=5000) as (driver, _):
        assert driver.nameplate().grid_meter is True


# Limits

def test_without_consent_nothing_is_written():
    with kstar() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('changes,expected', [
    ({}, (4000, 4000)), ({MAX_DISCHARGE: 40}, (4000, 2000)), ({3070: 0}, (0, 4000)), ({3071: 0}, (4000, 0)),
    ({3070: 200}, (5000, 4000)),
    ({3045: 20}, None)])
def test_the_powers_follow_device_battery_and_own_limits(changes, expected):
    with controlled(changes) as (driver, _, _):
        assert driver.power_limits({}) == expected


@pytest.mark.parametrize('voltage', [0, 100, 0xFFFF])
def test_an_impossible_voltage_is_no_basis_for_a_limit(voltage):
    with controlled({3063: voltage}) as (driver, server, _):
        for action in (lambda: driver.apply(BatteryCommand('limits', 2000, 2000), {}), lambda: driver.power_limits({})):
            with pytest.raises(DeviceReadError):
                action()
        assert not server.writes


def test_a_battery_that_can_deliver_nothing_at_present_is_blocked_all_the_same():
    with controlled({3071: 0}, solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0 and driver.power_limits({}) == (4000, 0)


def test_the_powers_do_not_follow_the_limits_of_this_plugin():
    with controlled() as (driver, _, advance):
        driver.apply(HOLD, {})
        advance(MAX_AGE + 1)
        assert driver.power_limits({}) == (4000, 4000)


def test_a_limit_just_below_what_the_battery_can_do_is_only_set_where_there_is_one():
    with controlled() as (driver, server, _):
        nearly = BatteryCommand('limits', 5000, 3500)
        assert sent(server, driver, nearly) == []
        driver.apply(HOLD, {})
        assert sent(server, driver, nearly) == [(MAX_DISCHARGE, 70)]


def test_within_a_minute_the_same_command_asks_for_nothing():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(MAX_AGE + 1)
        driver.apply(HOLD, {})
        server.requests.clear()
        driver.apply(HOLD, {})
        assert not server.requests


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
        # 1 % are 50 W.
        assert sent(server, driver, BatteryCommand('limits', 5000, 2049)) == [(MAX_DISCHARGE, 40)]
        assert sent(server, driver, BatteryCommand('limits', 5000, 2200)) == []
        assert sent(server, driver, BatteryCommand('limits', 1500, 2250)) == [(MAX_DISCHARGE, 45), (MAX_CHARGE, 30)]
        # Blocking and the own limit are never a small change.
        assert sent(server, driver, BatteryCommand('limits', 1500, 50)) == [(MAX_DISCHARGE, 1)]
        assert sent(server, driver, BatteryCommand('limits', 1500, 0)) == [(MAX_DISCHARGE, 0)]
        assert sent(server, driver, FREE) == [(MAX_DISCHARGE, 100), (MAX_CHARGE, 100)]


@pytest.mark.parametrize('command,count', [(FREE, 0), (BatteryCommand('limits', 5000, 1000), 1)])
def test_a_battery_limit_that_changes_all_the_time_is_not_followed_by_writes(command, count):
    with controlled() as (driver, server, advance):
        for step in range(60):
            server.registers.update({3070: 60 + step % 20, 3071: 60 + step % 20})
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
    with controlled({MAX_DISCHARGE: 70}) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        assert driver.held_settings.items() >= {'max_charge_power': 100, 'max_discharge_power': 70}.items()
        server.writes.clear()
        for _ in range(3):
            driver.release({})
        assert server.writes == [(MAX_DISCHARGE, 70), (MAX_CHARGE, 100)]
        # The mark ends when the device has shown them for a while.
        advance(5)
        assert driver.limits_held is True
        advance(SETTLE)
        assert driver.limits_held is False and not driver.held_settings


def test_a_limit_is_marked_as_held_before_it_is_sent():
    with controlled() as (driver, server, _):
        marks = []
        driver.held_listener = lambda held, settings: marks.append((held, len(settings), list(server.writes)))
        for _ in range(3):
            driver.apply(HOLD, {})
        assert marks == [(True, 3, [])]


@pytest.mark.parametrize('enabled', [False, True])
def test_after_a_restart_the_former_limits_are_still_known(enabled):
    with controlled({MAX_CHARGE: 90, MAX_DISCHARGE: 70}) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=enabled)
        if enabled:
            # Both are written once, as the device may show an old value; the full power is not given back first.
            assert sent(server, again, BatteryCommand('limits', 5000, 2000)) == [(MAX_DISCHARGE, 40), (MAX_CHARGE, 90)]
        again.release({})  # Also when control has been switched off in the options meanwhile.
        assert limits(server) == (90, 70)
        again.close()


# Another model, a lead-acid battery, a group, an inverter of the same model, another device.
REPLACED = [({3045: 20}, 'control_unsupported'), ({3062: 1}, 'control_unsupported'),
            ({3274: 1}, 'remote_control_unsupported'), ({SERIAL_REGISTER: 0x4131}, 'device_identity'),
            ({3045: 0x7777}, 'device_identity')]


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('changes,expected', REPLACED)
def test_the_limits_of_one_inverter_are_never_written_to_another_one(changes, expected, restart):
    with controlled({MAX_DISCHARGE: 70}, solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        # Behind a gateway the connection stays.
        former = {register: server.registers[register] for register in changes}
        server.registers.update(changes)
        if restart:
            driver = restarted(driver)
        server.writes.clear()
        advance(5, reads=False)
        for action in (lambda: driver.apply(BatteryCommand('limits', 1000, 1000), {}), lambda: driver.release({})):
            assert reason(action) == expected
        assert not server.writes and driver.limits_held is True
        server.registers.update(former)
        advance(5, by=driver)
        driver.release({})
        assert limits(server) == (100, 70)
        driver.close()


@pytest.mark.parametrize('changes,open_', [({SERIAL_REGISTER: 0x4131}, False), ({3062: 1}, True)])
def test_a_release_is_not_repeated_on_another_inverter_and_ends_once_it_is_sure(changes, open_):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers.update({**changes, MAX_DISCHARGE: 0})
        server.writes.clear()
        advance(MAX_AGE + 1)
        # A single answer may be garbled.
        assert driver.limits_held is True
        for _ in range(kept_settings.UNREAD_S // 60 + 2):
            advance(60)
        assert not server.writes and driver.limits_held is open_ and len(driver.telemetry_status) == open_


def test_reading_never_repeats_a_limit_the_device_has_not_taken():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[MAX_DISCHARGE] = 100
        server.writes.clear()
        for server.registers[3046] in (2, 7):
            advance(SETTLE)
        assert not server.writes
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes
        server.registers[3046] = 2
        advance(5)
        assert sent(server, driver, HOLD) == [(MAX_DISCHARGE, 0)]


def test_the_return_is_repeated_although_a_measurement_fails():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        # Acknowledged, but not taken.
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        server.errors[3097] = 4
        for _ in range(SETTLE // MAX_AGE + 2):
            advance(MAX_AGE, reads=False)
            with pytest.raises(ModbusError):
                driver.read({}, NOW)
        assert limits(server) == (100, 100) and driver.read_diagnostics['failure']['address'] == 3097


def test_a_block_that_gets_no_answer_does_not_stop_the_comparison_of_the_limits():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        name = 'read_input'
        read = getattr(driver.client, name)

        def silent(address, count, **options):
            if address != 3097:
                return read(address, count, **options)
            # What the client does without an answer: it opens a new connection and tries again.
            driver.client.close()
            read(3024, 1)
            driver.client.close()
            raise TimeoutError
        with patch.object(driver.client, name, side_effect=silent):
            advance(SETTLE + 1, reads=False)
            with pytest.raises(TimeoutError):
                driver.read({}, NOW)
        assert driver.limits_held is False


def test_without_a_connection_a_reading_tries_only_once():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(MAX_AGE + 1, reads=False)
        driver.client.close()
        with patch.object(driver.client, 'read_input', side_effect=ModbusError('No connection')) as asked:
            with pytest.raises(ModbusError, match='No connection') as failure:
                driver.read({}, NOW)
        assert asked.call_count == 1 and failure.value.reason != 'invalid_response'


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_an_impossible_first_answer_is_neither_remembered_nor_written_over(limit):
    with controlled({MAX_CHARGE: 40, MAX_DISCHARGE: 40}) as (driver, server, advance):
        server.frozen = {limit: 0xFFFF}
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes and driver.limits_held is False
        server.frozen = {}
        advance(5)
        driver.apply(HOLD, {})
        driver.release({})
        assert limits(server) == (40, 40)


@pytest.mark.parametrize('register,value,expected', [
    (3044, 1, 'storage_mode'), (3062, 1, 'control_unsupported'), (3086, 1, 'forcible_foreign'),
    (3270, 1, 'forcible_foreign'), (3274, 1, 'remote_control_unsupported'), (3045, 20, 'control_unsupported')])
def test_nothing_is_written_on_an_old_look_at_the_mode(register, value, expected):
    with controlled() as (driver, server, advance):
        driver.apply(FREE, {})
        server.registers[register] = value
        advance(5)
        assert reason(lambda: driver.apply(HOLD, {})) == expected and not server.writes


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_a_limit_of_the_user_of_zero_is_left_alone_and_named(limit):
    with controlled({limit: 0}, solar=0) as (driver, server, _):
        for command in (HOLD, FREE):
            assert reason(lambda: driver.apply(command, {})) == 'battery_limits_invalid'
            assert driver.read_diagnostics['failure']['address'] == limit
        driver.release({})
        assert not server.writes and driver.limits_held is False


def test_a_limit_another_control_has_set_to_zero_stays_also_after_a_restart():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 5000, 1000), {})
        advance(SETTLE)
        server.registers[MAX_DISCHARGE] = 0
        advance(MAX_AGE + 1)
        driver.release({})
        again = restarted(driver)
        again.release({})
        assert server.registers[MAX_DISCHARGE] == 0
        again.close()


def test_after_a_restart_a_limit_above_the_remembered_one_is_the_users():
    with controlled({MAX_DISCHARGE: 40}, solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.registers[MAX_DISCHARGE] = 60
        advance(1, reads=False)
        again.release({})
        assert limits(server) == (100, 60)
        again.close()


def test_a_value_the_device_has_refused_does_not_count_as_one_of_this_plugin():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 5000, 1000), {})
        server.refused[MAX_DISCHARGE] = 3
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.registers[MAX_DISCHARGE] = 0
        server.refused.clear()
        advance(1, reads=False)
        driver.release({})
        assert limits(server) == (100, 0)


@pytest.mark.parametrize('register', [3044, 3086, 3270, 3274])
def test_an_impossible_setting_is_no_answer_and_no_other_control(register):
    with controlled({register: 0xFFFF}) as (driver, server, _):
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes


def test_a_new_inverter_is_not_judged_by_the_measurements_of_the_former_one():
    with controlled() as (driver, server, advance):
        advance(1)
        server.registers.update({SERIAL_REGISTER: 0x4131, 3046: 7})
        advance(1, reads=False)
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes


def test_a_value_used_before_is_the_users_once_a_later_one_is_confirmed():
    with controlled(solar=0) as (driver, server, advance):
        for command in (BatteryCommand('limits', 5000, 2000), HOLD):
            driver.apply(command, {})
            advance(SETTLE)
        server.registers[MAX_DISCHARGE] = 40
        advance(1, reads=False)
        driver.release({})
        assert limits(server) == (100, 40)


UNUSABLE = [(None, {}), (True, {'max_charge_power': -1, 'max_discharge_power': 70}),
            (True, {'max_discharge_power': 70})]


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
@pytest.mark.parametrize('held,kept', UNUSABLE)
def test_without_the_remembered_limits_one_of_zero_is_left_alone_and_named(held, kept, limit):
    with controlled({limit: 0}) as (driver, server, _):
        driver.limits_held, driver.held_settings = held, kept
        for action in (lambda: driver.apply(HOLD, {}), lambda: driver.release({})):
            assert reason(action) == 'battery_limits_invalid' and driver.limits_held is held
        assert not server.writes


@pytest.mark.parametrize('held,kept', UNUSABLE)
def test_without_the_remembered_limits_those_of_the_device_count_from_the_next_command_on(held, kept):
    with controlled({MAX_DISCHARGE: 70}, solar=0) as (driver, server, _):
        driver.limits_held, driver.held_settings = held, kept
        assert reason(lambda: driver.release({})) == 'battery_limits_invalid' and not server.writes
        driver.apply(HOLD, {})
        assert limits(server) == (100, 0)
        driver.release({})
        assert limits(server) == (100, 70)


@pytest.mark.parametrize('commands', [True, False])
def test_limits_that_cannot_be_read_for_long_are_reported(commands):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        if not commands:
            driver.release({})
        advance(SETTLE - 10)
        server.frozen = {MAX_DISCHARGE: 0xFFFF}
        noticed = []
        for _ in range(kept_settings.UNREAD_S // 60 + 3):
            advance(60)
            noticed.append(len(driver.telemetry_status))
        assert noticed[0] == 0 and noticed[-1] == 1 and driver.read_diagnostics['failure'] is None
        server.frozen = {}
        advance(MAX_AGE + 1)
        assert driver.telemetry_status == [] and driver.limits_held is commands


def test_each_limit_has_its_own_repetitions():
    with controlled(solar=0) as (driver, server, advance):
        def cycles(command, minutes):
            for _ in range(minutes):
                advance(60)
                driver.apply(command, {})
        driver.apply(HOLD, {})
        server.frozen = {MAX_DISCHARGE: 100}
        cycles(HOLD, 12)
        assert len(driver.telemetry_status) == 1
        server.frozen = {}
        server.writes.clear()
        driver.apply(BatteryCommand('limits', 2000, 0), {})
        server.registers[MAX_CHARGE] = 100
        cycles(BatteryCommand('limits', 2000, 0), 3)
        assert server.writes == [(MAX_CHARGE, 40)] * 2


@pytest.mark.parametrize('code', [3, 'lost'])
def test_a_refused_return_stays_open_and_does_not_hold_up_the_other_one(code):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        server.refused[MAX_DISCHARGE] = code
        for action, after in ((lambda: driver.apply(FREE, {}), (20, 10)), (lambda: driver.release({}), (100, 10))):
            with pytest.raises(ModbusError):
                action()
            assert limits(server) == after and driver.limits_held is True
        server.refused.clear()
        driver.release({})
        assert limits(server) == (100, 100)


def test_discharging_is_blocked_although_the_device_refuses_the_charge_limit():
    with controlled(solar=0) as (driver, server, _):
        server.refused[MAX_CHARGE] = 3
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 1000, 0), {})
        assert limits(server) == (100, 0)


def test_a_device_that_tells_no_serial_number_can_be_limited():
    with controlled(solar=0) as (driver, server, advance):
        server.errors[SERIAL_REGISTER] = 2
        driver.apply(HOLD, {})
        assert driver.held_settings['device'] == 11
        advance(5)
        driver.release({})
        assert limits(server) == (100, 100)


@pytest.mark.parametrize('serial', ['', 'BLUES6000D0000000002'])
def test_without_a_serial_number_another_model_is_another_device(serial):
    with controlled(solar=0) as (driver, server, _):
        server.name('')
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.name(serial)
        server.registers.update({3045: 12, MAX_DISCHARGE: 50})
        server.writes.clear()
        assert reason(lambda: again.release({})) == 'device_identity'
        assert not server.writes and again.limits_held is True
        again.close()


def test_a_serial_number_that_is_told_later_does_not_stop_the_release():
    with controlled(solar=0) as (driver, server, advance):
        server.name('')
        driver.apply(HOLD, {})
        server.name(SERIAL)
        advance(MAX_AGE + 1)
        driver.release({})
        assert limits(server) == (100, 100)


def test_a_serial_number_that_is_missing_for_a_while_does_not_end_the_marks():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[3228] = 2
        for _ in range(3):
            advance(SETTLE)
            assert reason(lambda: driver.apply(HOLD, {})) == 'invalid_response'
        server.errors.clear()
        advance(MAX_AGE + 1)
        driver.release({})
        assert limits(server) == (100, 100)


def test_an_unknown_power_does_not_cost_the_measurements_while_limits_are_in_effect():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[3045] = 20
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S)
        assert driver.read({}, NOW).soc == 50 and driver.limits_held is True


@pytest.mark.parametrize('restart', [False, True])
def test_what_the_user_sets_soon_after_the_release_stays(restart):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        advance(5)
        driver.release({})
        advance(5)
        server.registers[MAX_DISCHARGE] = 35
        advance(60)
        if restart:
            driver = restarted(driver)
            driver.release({})
        for _ in range(4):
            advance(60, by=driver)
        assert limits(server) == (100, 35) and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('noticed', [0, 60])
@pytest.mark.parametrize('restart', [False, True])
def test_the_release_leaves_a_limit_that_something_else_has_set(noticed, restart):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(SETTLE // 60 + 1):
            driver.apply(BatteryCommand('limits', 1000, 0), {})
            advance(60)
        server.registers[MAX_DISCHARGE] = 40
        advance(noticed or plugin.SAMPLE_MAX_AGE_S + 1, reads=bool(noticed))
        for command in (FREE, HOLD):
            assert reason(lambda: driver.apply(command, {})) == 'forcible_foreign'
        if restart:
            driver = restarted(driver)
        server.writes.clear()
        driver.release({})
        for _ in range(2):
            advance(SETTLE, by=driver)
        assert restart or not [limit for limit, _ in server.writes if limit == MAX_DISCHARGE]
        assert limits(server) == (100, 40) and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_the_release_looks_for_changes_that_nothing_has_noticed_yet(limit):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(SETTLE)
        server.registers[limit] = 40
        advance(1, reads=False)
        driver.release({})
        assert limits(server) == ((40, 100) if limit == MAX_CHARGE else (100, 40))


@pytest.mark.parametrize('first', [FREE, HOLD])
def test_a_limit_the_user_has_changed_just_before_a_command_is_the_one_given_back(first):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(first, {})
        advance(5)
        server.registers[MAX_CHARGE] = 40
        advance(5)
        assert sent(server, driver, BatteryCommand('limits', 1000, 0))[-1] == (MAX_CHARGE, 20)
        driver.release({})
        assert limits(server) == (40, 100)


@pytest.mark.parametrize('again', [False, True])
def test_a_change_just_before_the_first_command_may_be_shown_late(again):
    with controlled(solar=0) as (driver, server, advance):
        if again:
            driver.apply(HOLD, {})
            driver.release({})
        for _ in range(2 * SETTLE // 60):
            advance(60)
        driver.apply(HOLD, {})
        for server.frozen in ({MAX_DISCHARGE: 40}, {}):
            advance(60)
        driver.apply(HOLD, {})
        assert limits(server) == (100, 0)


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
        advance(2 * SETTLE, reads=False)
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0
        driver.release({})
        assert limits(server) == (100, 100)
        driver.close()


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_an_impossible_limit_is_no_change_by_another_control(limit):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(SETTLE // 60 + 1):
            driver.apply(HOLD, {})
            advance(60)
        for server.frozen in ({limit: 0xFFFF}, {}):
            advance(60)
        driver.apply(HOLD, {})
        assert server.battery == 0 and driver.limits_held is True


def test_a_release_without_a_command_before_needs_no_device():
    with controlled() as (driver, server, _):
        driver.release({})
        assert not server.requests


@pytest.mark.parametrize('changes,expected', [
    ({3044: 1}, 'storage_mode'), ({3086: 1}, 'forcible_foreign'), ({3270: 1}, 'forcible_foreign'),
    ({3274: 1}, 'remote_control_unsupported'), ({3045: 20}, 'control_unsupported'), ({3062: 1}, 'control_unsupported')])
def test_an_inverter_that_must_not_be_commanded_is_left_alone(changes, expected):
    with controlled(changes) as (driver, server, _):
        for command in (HOLD, FREE):
            assert reason(lambda: driver.apply(command, {})) == expected
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('register,block', [(3274, 3260), (3270, 3260), (3086, 3086)])
def test_a_control_or_a_group_is_not_forgotten_over_an_empty_or_refused_answer(register, block):
    with controlled({register: 1}) as (driver, server, advance):
        for server.stale[block], error in ((1, None), (0, None), (0, 2), (0, 2)):
            server.errors = {block: error} if error else {}
            with pytest.raises((ModbusError, DeviceReadError)):
                driver.apply(HOLD, {})
            advance(MAX_AGE)
        assert not server.writes


@pytest.mark.parametrize('changes', [THREE_PHASE, {SERIAL_REGISTER: 0x4131}])
def test_what_another_device_has_told_does_not_count(changes):
    with controlled({3274: 1}) as (driver, server, advance):
        assert reason(lambda: driver.apply(HOLD, {})) == 'remote_control_unsupported'
        server.registers.update(changes)
        server.errors[3260] = 2
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S)
        driver.apply(HOLD, {})
        assert limits(server) == (100, 0)


def test_older_firmware_without_remote_control_can_be_limited():
    with controlled() as (driver, server, advance):
        server.errors.update({3086: 2, 3260: 2})
        for _ in range(3):
            driver.apply(HOLD, {})
            advance(MAX_AGE)
        assert server.writes == [(MAX_DISCHARGE, 0)] and (asked(server, 3086), asked(server, 3260)) == (1, 1)


def test_a_charge_from_the_grid_is_declined():
    with controlled() as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and driver.features.grid_charge and not driver.grid_charge_available


@pytest.mark.parametrize('state', [7, 8, 13])
def test_a_device_with_a_fault_gets_no_new_command_but_the_release(state):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[3046] = state
        advance(5)
        server.writes.clear()
        with pytest.raises(DeviceReadError):
            driver.apply(FREE, {})
        assert not server.writes
        driver.release({})
        assert limits(server) == (100, 100)


def test_backup_operation_noticed_right_before_the_write_stops_the_command_but_not_the_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 1000), {})
        advance(1)
        advance(1, reads=False)
        server.registers[3046] = 3
        server.writes.clear()
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes
        driver.release({})
        assert limits(server) == (100, 100)


@pytest.mark.parametrize('unnamed', [False, True])
def test_another_inverter_at_the_address_takes_over_nothing_from_the_former_one(unnamed):
    with controlled(solar=0) as (driver, server, advance):
        server.errors[3260] = 2
        driver.apply(FREE, {})
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)
        server.errors.clear()
        if unnamed:
            # In between the device does not tell its serial number.
            server.errors[SERIAL_REGISTER] = 2
            advance(MAX_AGE + 1, reads=False)
            driver.apply(FREE, {})
            server.errors.clear()
        server.registers.update({**{3228: 0x4131}, 3046: 1, 3274: 1})
        advance(MAX_AGE + 1, reads=False)
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        assert driver.read({}, NOW + timedelta(seconds=9)).power_supply is None and not server.writes


def test_an_inverter_that_does_not_tell_its_serial_number_for_a_while_is_still_the_same():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(FREE, {})
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)
        server.errors[SERIAL_REGISTER] = 2
        server.registers.update({3046: 1})
        advance(MAX_AGE + 1, reads=False)
        driver.apply(FREE, {})
        assert driver.read({}, NOW + timedelta(seconds=9)).power_supply is not None


def test_the_powers_of_an_exchanged_inverter_count_at_once():
    with controlled() as (driver, server, advance):
        for seconds in (1, MAX_AGE):
            advance(seconds)
        server.registers.update({3228: 0x4131, 3063: 4000})
        advance(2, reads=False)
        driver.apply(FREE, {})
        assert driver.power_limits({}) == (3200, 3200)


@pytest.mark.parametrize('changes', [{3066: 1200}, {3048: 2}, {3046: 0}])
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
    (3044, 1, 'storage_mode'), (3270, 1, 'forcible_foreign'), (MAX_DISCHARGE, 40, 'forcible_foreign')])
def test_another_control_is_noticed_while_limits_are_in_effect(register, value, expected):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(SETTLE)
        driver.apply(HOLD, {})
        server.registers[register] = value
        advance(MAX_AGE + 1)
        assert reason(lambda: driver.apply(HOLD, {})) == expected
        driver.release({})
        assert limits(server) == (100, 40 if register == MAX_DISCHARGE else 100)


def test_a_release_the_device_acknowledges_but_does_not_carry_out_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(1)
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        advance(SETTLE)
        assert server.registers[MAX_DISCHARGE] == 100 and server.battery == -500 and driver.limits_held is True
        advance(SETTLE)
        assert driver.limits_held is False


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
@pytest.mark.parametrize('start', [5000, -5000], ids=['charge', 'discharge'])
def test_a_battery_that_comes_down_slowly_follows_the_limit(start):
    command = BatteryCommand('limits', 1000, 1000)
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        for seconds in range(0, 900, 10):
            server.forced = max(5000 - 8 * seconds, 1000) * (1 if start > 0 else -1)
            advance(10)
            driver.apply(command, {})


@pytest.mark.parametrize('start', [5000, -5000], ids=['charge', 'discharge'])
@pytest.mark.parametrize('slow', [-5, 0, 1])
def test_a_battery_that_hardly_comes_down_ignores_the_limit(start, slow):
    command = BatteryCommand('limits', 1000, 1000)
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        with pytest.raises(ModbusError) as failure:
            for seconds in range(0, 900, 10):
                # Up and down by more than it falls.
                watts = 5000 - slow * seconds + (200 if seconds % 20 else -200)
                server.forced = watts if start > 0 else -watts
                advance(10)
                driver.apply(command, {})
        assert failure.value.reason == 'readback_mismatch' and seconds <= EFFECT_S + 20


def test_a_missing_reading_does_not_start_the_time_beyond_a_limit_anew():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(1)
        volts = server.registers[3063]
        for server.registers[3063] in (volts, 0, volts):
            advance(EFFECT_S // 3)
        assert reason(lambda: driver.apply(HOLD, {})) == 'readback_mismatch'


@pytest.mark.parametrize('command,forced,limit', [
    (HOLD, -3000, (MAX_DISCHARGE, 0)), (BatteryCommand('limits', 0, 5000), 3000, (MAX_CHARGE, 0))])
def test_a_limit_without_effect_is_sent_once_more_and_then_reported(command, forced, limit):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        server.forced, repeated = forced, []
        advance(1)
        for second in range(0, EFFECT_S, 5):
            repeated += [(second, item) for item in sent(server, driver, command)]
            advance(5)
        assert repeated == [(REPEAT_S, limit)]
        assert reason(lambda: driver.apply(command, {})) == 'readback_mismatch'
        server.forced = None
        advance(5)
        driver.apply(command, {})


@pytest.mark.parametrize('command,writes', [(FREE, 0), (BatteryCommand('limits', 1000, 5000), 1)])
def test_a_battery_beyond_the_limits_of_the_user_is_not_the_matter_of_the_control(command, writes):
    with controlled({MAX_DISCHARGE: 40}, solar=0, house=3000) as (driver, server, advance):
        server.forced = -3000
        for _ in range(0, 2 * EFFECT_S, 10):
            driver.apply(command, {})
            advance(10)
        assert len(server.writes) == writes


@pytest.mark.parametrize('soc,failure', [(190, False), (210, True)])
def test_the_inverter_may_charge_a_nearly_empty_battery_on_its_own(soc, failure):
    with controlled({3066: soc}) as (driver, server, advance):
        command = BatteryCommand('limits', 0, 0)
        driver.apply(command, {})
        server.forced, failed = 2000, False
        for _ in range(0, 2 * EFFECT_S, 10):
            advance(10)
            try:
                driver.apply(command, {})
            except ModbusError:
                failed = True
        assert failed is failure


def test_a_refused_reduction_is_a_failure():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 5000, 2000), {})
        server.refused[MAX_DISCHARGE] = 3
        assert reason(lambda: driver.apply(HOLD, {})) == 'rejected' and server.registers[MAX_DISCHARGE] == 40


# Late, empty and lost answers

@pytest.mark.parametrize('lag', [8, 60])
def test_a_value_shown_late_is_never_taken_for_the_users_own(lag):
    with controlled({MAX_CHARGE: 90, MAX_DISCHARGE: 70}, solar=0) as (driver, server, advance):
        server.lag = lag
        for command in (HOLD, FREE, BatteryCommand('limits', 1000, 500), FREE):
            driver.apply(command, {})
            advance(5)
        driver.release({})
        advance(5)
        driver.apply(HOLD, {})
        again = restarted(driver)
        again.release({})
        assert limits(server) == (90, 70)
        for _ in range(3):
            advance(SETTLE, by=again)
        assert again.limits_held is False and limits(server) == (90, 70)
        again.close()


@pytest.mark.parametrize('register,count', [(3024, 1), (3024, 2), (3097, 1), (3097, 2), (3260, 1)])
def test_answers_of_zeros_do_not_end_the_control(register, count):
    with controlled(solar=0) as (driver, server, _):
        for command in (HOLD, FREE, HOLD):
            driver.connection.sample = driver.connection.identified = None
            server.stale[register] = count
            try:
                driver.apply(command, {})
            except DeviceReadError as error:
                assert brief_device_failure(error)
                server.stale.clear()
                driver.apply(command, {})
            assert server.battery == (-500 if command is FREE else 0)
        driver.release({})
        assert limits(server) == (100, 100)


@pytest.mark.parametrize('registers', [
    (3024,), (3097,), (3200,), (3228,), (3260,), tuple(range(0x10000))])
def test_only_zeros_for_long_pause_the_control_like_a_busy_device(registers):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(1)
        server.stale = dict.fromkeys(registers, 10**6)
        advance(1000, reads=False)
        for _ in range(3):
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(HOLD, {})
            assert pauses_control(failure.value)
            advance(400, reads=False)
        server.stale = {}
        driver.release({})
        assert limits(server) == (100, 100)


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
        assert limits(server) == (100, 100)


@pytest.mark.parametrize('changes', [{3066: 1200, 3048: 3}, {3048: 2}])
def test_a_missing_value_does_not_cost_the_others_while_limits_are_in_effect(changes):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.registers.update(changes)
        server.registers[3065] = 1000
        value = driver.read({}, NOW)
        assert (value.soc is None) != (value.charge is None) and watts(value)['solar'] == 0


def test_a_lost_repetition_does_not_cost_the_measurements_and_is_made_up_for():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        server.refused[MAX_DISCHARGE] = 'lost'
        advance(SETTLE)
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        assert driver.limits_held is True
        server.refused.clear()
        advance(SETTLE)
        assert server.registers[MAX_DISCHARGE] == 100


# Several storages, a car, and parts that fail for a while

PARTS = [{plugin.VOLTAGE: 0}, {plugin.SOC: 0xFFFF}, {plugin.STATE: plugin.STARTING},
         *({plugin.STATE: state} for state in plugin.NOT_READY)]
BLOCKS = [plugin.MAIN[0], plugin.SERIAL[0], plugin.PHASES[0]]


def share(charge, discharge, need):
    """What a storage of a group is told while the whole group has to deliver or, if negative, to take ``need`` W."""
    return BatteryCommand('limits', charge, discharge, net_demand_w=need)


@pytest.mark.parametrize('commands,charge,discharge', [
    # The share covers what this storage has to deliver or to take: no limit.
    ([share(0, 1000, 1000)], 0, None), ([share(1000, 0, -1000)], None, 0),
    # The plan allows less, or nothing.
    ([share(0, 1000, 3000)], 0, 1000), ([share(0, 0, -3000)], 0, 0),
    # A share of the surplus has some room, and as long as it fits in nothing is written.
    ([share(500, 0, -3000)], 700, 0), ([share(2000, 0, -6000)], 2400, 0),
    ([share(2000, 0, -6000), share(1800, 0, -5000)], 2400, 0),
    ([share(2000, 0, -6000), share(1000, 0, -3000)], 1200, 0),
    ([share(500, 0, -3000), share(750, 0, -3000)], 950, 0)])
def test_a_share_of_what_a_group_has_to_do_limits_a_storage_only_where_it_has_to(commands, charge, discharge):
    with controlled(solar=0) as (driver, server, advance):
        users = server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]
        for command in commands:
            driver.apply(command, {})
            advance(5)
        for register, own, watts in zip((MAX_CHARGE, MAX_DISCHARGE), users, (charge, discharge)):
            limit = server.registers[register]
            if watts is None:
                assert limit == own
            else:
                assert limit * driver.connection.rated / 100 == pytest.approx(watts, abs=50)


def test_what_a_device_has_never_told_and_refuses_does_not_only_pause_the_control():
    with controlled(solar=0) as (driver, server, _):
        server.errors[plugin.MAIN[0]] = 2
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert not pauses_control(failure.value)


@pytest.mark.parametrize('load,writes', [
    (lambda cycle: (1100, 0), 6), (lambda cycle: (250 + 20 * cycle, 0), 6), (lambda cycle: (5000, 0), 6),
    (lambda cycle: (300, 1100), 6), (lambda cycle: (500, 6000), 6), (lambda cycle: (500, 500 + 20 * cycle), 30)])
def test_two_equal_storages_leave_no_more_to_the_grid_than_without_control(tmp_path, load, writes):
    with storage_group(tmp_path, kstar, plugin) as site:
        site.app.set_armed(True)
        grid = [site.step(*load(cycle)) for cycle in range(240)]
        # First it finds out whether to charge or to discharge.
        assert site.app.armed and max(map(abs, grid[4:])) <= 40
        assert sum(len(server.writes) for server in site.servers) <= writes


@pytest.mark.parametrize('storages', [1, 2])
@pytest.mark.parametrize('unsteady', [0, 1])
def test_a_car_that_the_battery_supports_goes_on_charging(tmp_path, unsteady, storages):
    with storage_group(tmp_path, kstar, plugin, storages) as site:
        site.site.settings(pv=True, phase_auto=False, battery_pv_start=True, battery_pv_support=True,
                           battery_pv_min_soc=30, battery_pv_wait_s=20)
        site.app.set_armed(True)
        car = []
        for cycle in range(240):
            site.step(300 + unsteady * 30 * (cycle % 7), 1100 + unsteady * 40 * (cycle % 5))
            car.append(site.car)
        assert car[6:] == [1380] * 234


@pytest.mark.parametrize('registers', PARTS)
def test_a_part_that_fails_for_a_while_pauses_the_control(registers):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        former = {register: server.registers[register] for register in registers}
        server.registers.update(registers)
        for _ in range(3):
            advance(400, reads=False)
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(HOLD, {})
            assert pauses_control(failure.value)
        server.registers.update(former)
        driver.apply(HOLD, {})


@pytest.mark.parametrize('code', [2, 4, 6])
@pytest.mark.parametrize('register', BLOCKS)
def test_what_the_device_has_told_and_refuses_for_a_while_pauses_the_control(register, code):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(1)
        server.errors[register] = code
        for _ in range(3):
            advance(400, reads=False)
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(HOLD, {})
            assert pauses_control(failure.value)
        server.errors.clear()
        advance(MAX_AGE + 1, reads=False)
        driver.apply(HOLD, {})


@pytest.mark.parametrize('command', [FREE, HOLD])
def test_what_a_block_leaves_is_not_the_users_without_the_mark(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        # E.g. the gateway has another address now.
        driver = restarted(driver)
        driver.limits_held, driver.held_settings = False, {}
        server.writes.clear()
        advance(60, by=driver)
        assert reason(lambda: driver.apply(command, {})) == 'battery_limits_invalid'
        driver.release({})
        assert not server.writes and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('seed', range(12))
def test_whatever_happens_the_battery_obeys_and_everything_is_given_back(seed):
    """Random commands, releases and restarts; late, empty, lost and refused answers; a display that stands still.

    The battery is full, empty or cold at times, and parts of the device fail.
    """
    chance = Random(seed)
    commands = [FREE, HOLD, BatteryCommand('limits', 3000, 1000), BatteryCommand('limits', 0, 0),
                BatteryCommand('limits', 1000, 5000), None]
    with controlled({MAX_CHARGE: 95, MAX_DISCHARGE: 85}, solar=0, house=3000) as (driver, server, advance):
        def attempt(action):
            try:
                action()
                return True
            except OSError as error:
                assert pauses_control(error) or server.refused or error.reason == 'readback_mismatch', error
                return False
        for _ in range(60):
            percent, charge, discharge = chance.choice(
                [(50, 80, 80)] * 7 + [(100, 0, 80), (10, 80, 0), (50, 0, 80)])
            server.registers.update({3066: percent * 10, 3070: charge, 3071: discharge})
            server.lag = chance.choice((0, 0, 8, 60))
            server.solar = chance.choice((0, 6000))
            command = chance.choice(commands)
            step = (lambda: driver.apply(command, {})) if command else lambda: driver.release({})
            server.stale = {chance.choice((3024, 3097, 3260)): chance.choice((1, 2))} if chance.random() < .2 else {}
            server.refused = ({chance.choice((MAX_CHARGE, MAX_DISCHARGE)): chance.choice(('lost', 'landed', 3))}
                              if chance.random() < .3 else {})
            server.frozen = {MAX_DISCHARGE: server.shown(MAX_DISCHARGE)} if chance.random() < .1 else {}
            part, block = chance.choice(PARTS) if chance.random() < .1 else {}, chance.choice(BLOCKS)
            former = {register: server.registers[register] for register in part}
            server.registers.update(part)
            # What the device has never told it may refuse for good.
            if chance.random() < .1 and block in driver.connection.answered:
                server.errors[block] = chance.choice((2, 4, 6))
            attempt(step)
            if chance.random() < .1:
                driver = restarted(driver)
            server.stale, server.refused = {}, {}
            server.errors.clear()
            server.registers.update(former)
            # A display that stands still for longer than SETTLE cannot be told from the truth.
            attempt(lambda: advance(chance.choice((1, 5, 20, 90) if server.frozen else (1, 5, 20, 90, 200)), by=driver))
            if attempt(step):
                if command is None:
                    # Released means that the house gets its power from the battery.
                    assert server.battery == (3000 if server.solar else -3000) * bool(
                        charge if server.solar else discharge)
                else:
                    assert -command.discharge_w <= server.battery <= command.charge_w
            if chance.random() < .1:
                driver = restarted(driver)
        server.lag, server.frozen = 0, {}
        for _ in range(40):
            attempt(lambda: driver.release({}))
            advance(30, by=driver)
        assert limits(server) == (95, 85) and driver.limits_held is False
        driver.close()
