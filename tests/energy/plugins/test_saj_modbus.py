"""SAJ H2, HS2 and HS3: register profile, power limits and charge slots over a local Modbus TCP emulator."""
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from itertools import count
from random import Random
from unittest.mock import Mock, patch
from zlib import crc32

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import saj_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings, modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.kept_settings import (
    EFFECT_S, LATE_S, REPEAT_S, REPEATS, UNREAD_S,
)
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.saj_modbus import (
    BEGIN, BY_SLOTS, CHARGE_SLOTS, DISCHARGE_SLOTS, END, MAX_CHARGE, MAX_DISCHARGE, MODE, OUTSIDE, REGISTERS, SELF_USE,
    SERIAL, SETTINGS, SLOT, saj,
)
from helpers.storage_group import storage_group

FREE, HOLD = BatteryCommand('limits', 10000, 10000), BatteryCommand('block_discharge', 10000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
HS3, WEDNESDAY, THURSDAY = {0x8F00: 0x1610, 0xA03C: 1}, 4 << 8, 8 << 8
SETTLE, MAX_AGE, NAMES = (getattr(plugin.SajSettings, name) for name in ('SETTLE_S', 'MAX_AGE_S', 'SETTINGS'))
STARTED = [(MAX_DISCHARGE, 0), (OUTSIDE, 1), (BEGIN, 0x0C00), (END, 0x0C0F), (SLOT, WEDNESDAY | 40),
           (DISCHARGE_SLOTS, 0), (CHARGE_SLOTS, 64), (MODE, BY_SLOTS)]
SLOTS_BACK = [(OUTSIDE, 0), (BEGIN, 0x0200), (END, 0x0300), (SLOT, 0x7F14), (DISCHARGE_SLOTS, 1), (CHARGE_SLOTS, 1)]
STOPPED = [(MODE, SELF_USE), (MAX_DISCHARGE, 1100), *SLOTS_BACK]
USERS = {register: REGISTERS[register] for register in SETTINGS}
KEPT = {**{NAMES[register]: value for register, value in USERS.items()}, 'device': plugin.NUMBERED | crc32(SERIAL)}
UNUSABLE = [(None, {}), (True, {}), (True, {**KEPT, 'max_charge_power': 1101}),
            (True, {**KEPT, 'operating_mode': None})]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def settings(server):
    return {register: server.registers[register] for register in SETTINGS}



@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [100000.]
    clocks = [patch.object(module, 'monotonic', side_effect=lambda: now[0])
              for module in (plugin, kept_settings, modbus_device)]
    with clocks[0], clocks[1], clocks[2], \
            saj(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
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
    ({0x4069: 0xFFFF}, {'battery_soc', 'battery_charge', 'battery_discharge', 'house_total'}),
    ({0x4069: 200}, {'battery_soc', 'battery_charge', 'battery_discharge', 'house_total'}),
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
def test_while_the_state_is_empty_there_is_no_command(state):
    with controlled({0x4004: state}, solar=0) as (driver, server, advance):
        driver.read({}, NOW)
        server.stale = dict.fromkeys((0x4000, 0x4004), 9)
        advance(plugin.SAMPLE_MAX_AGE_S + 1)
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes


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
            server.registers[0x4004] = state
            app.tick(NOW, next(clock))
            return app.backup_paused
        yield paused, driver, server


def test_only_backup_pauses_the_control():
    with regulated() as (paused, _, _):
        assert [paused(state) for state in (1, 2, 5, 4, 8, 3, 1, 5, 2)] == [False] * 5 + [True] * 3 + [False]


@pytest.mark.parametrize('register', [0x4069, 0x40A0])
def test_backup_pauses_the_control_although_a_measurement_fails(register):
    with regulated() as (paused, driver, server):
        assert not paused(2)
        server.errors[register] = 4
        assert paused(3)
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', register)]
        # A state that does not tell is no new report: the reading fails like any other.
        server.registers[0x4004] = 5
        with pytest.raises(ModbusError):
            driver.read({}, NOW + timedelta(seconds=5))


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


@pytest.mark.parametrize('house,load,expected', [
    # The grid delivers 3000 or 200 W; with the other sign the house would take 6000 or 400 W less. The load may be off.
    (11800, 11800, True), (11800, 10400, True), (11800, 10200, None), (11800, 5900, None), (9000, 9000, None)])
def test_a_meter_is_only_proposed_if_the_reported_house_load_supports_it(house, load, expected):
    with saj(solar=0, house=house) as (driver, server):
        with patch.object(server, 'balance'):
            server.registers[0x40A0] = load
            assert driver.nameplate().grid_meter is expected


@pytest.mark.parametrize('house,expected', [(9000, True), (500, None)])
def test_the_house_load_of_an_hs3_does_not_count_for_the_meter(house, expected):
    with saj(HS3, solar=0, house=house) as (driver, server):
        with patch.object(server, 'balance'):
            server.registers[0x40A0] = 0
            assert driver.nameplate().grid_meter is expected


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
    ({}, (8800, 8800)), ({MAX_DISCHARGE: 500}, (8800, 5000)), ({0xA037: 0}, (0, 8800)), ({0xA036: 0}, (8800, 0)),
    ({0x4069: 4000}, (10000, 10000)), ({0xA036: 100}, (8800, 2200)), ({0x8F00: 0x55}, None), (HS3, None)])
def test_the_powers_follow_device_battery_and_own_limits(changes, expected):
    with controlled(changes) as (driver, _, advance):
        advance(0)
        assert driver.power_limits({}) == expected


@pytest.mark.parametrize('voltage', [0, 10, 0xFFFF])
def test_an_impossible_voltage_is_no_basis_for_a_limit(voltage):
    with controlled({0x4069: voltage}) as (driver, server, _):
        for action in (lambda: driver.apply(BatteryCommand('limits', 2000, 2000), {}), lambda: driver.power_limits({})):
            with pytest.raises(DeviceReadError):
                action()
        assert not server.writes


def test_a_battery_that_can_deliver_nothing_at_present_is_blocked_all_the_same():
    with controlled({0xA036: 0}, solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0 and driver.power_limits({}) == (8800, 0)


def test_what_flows_freely_anyway_is_not_limited():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        driver.release({})
        assert not server.writes


def test_a_limit_just_below_what_the_battery_can_do_is_only_set_where_there_is_one():
    with controlled() as (driver, server, _):
        nearly = BatteryCommand('limits', 10000, 7920)
        assert sent(server, driver, nearly) == []
        driver.apply(HOLD, {})
        assert sent(server, driver, nearly) == [(MAX_DISCHARGE, 790)]


def test_blocked_discharging_leaves_pv_charging_to_the_inverter():
    with controlled(solar=0) as (driver, server, _):
        assert sent(server, driver, HOLD) == [(MAX_DISCHARGE, 0)] and server.battery == 0
        server.solar = 3000
        server.balance()
        assert server.battery == 2500 and sent(server, driver, HOLD) == []


def test_limits_are_rounded_down_and_only_written_on_a_real_change():
    with controlled() as (driver, server, _):
        for charge, discharge, writes in ((2599, 0, [(MAX_DISCHARGE, 0), (MAX_CHARGE, 250)]), (2990, 0, []),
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
        assert driver.held_settings == {**KEPT, 'max_discharge_power': 900}
        server.writes.clear()
        for _ in range(3):
            driver.release({})
        assert server.writes == [(MAX_DISCHARGE, 900), (MAX_CHARGE, 1100)]
        # The mark ends when the device has shown them for a while.
        advance(5)
        assert driver.limits_held is True
        advance(SETTLE)
        assert driver.limits_held is False and not driver.held_settings


def test_a_limit_is_marked_as_held_before_it_is_sent():
    with controlled() as (driver, server, _):
        marks = []
        driver.held_listener = lambda held, kept: marks.append((held, dict(kept), list(server.writes)))
        for _ in range(3):
            driver.apply(HOLD, {})
        assert marks == [(True, KEPT, [])]


@pytest.mark.parametrize('enabled', [False, True])
def test_after_a_restart_the_former_limits_are_still_known(enabled):
    with controlled({MAX_CHARGE: 800, MAX_DISCHARGE: 700}) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=enabled)
        if enabled:
            # All are written once, as the device may show an old value; the full power is not given back first.
            assert sent(server, again, BatteryCommand('limits', 8800, 2000)) == [
                (MODE, SELF_USE), (MAX_DISCHARGE, 200), (MAX_CHARGE, 800), *SLOTS_BACK]
        server.writes.clear()
        again.release({})  # Also when control has been switched off in the options meanwhile.
        assert server.writes == ([(MAX_DISCHARGE, 700)] if enabled else [
            (MODE, SELF_USE), (MAX_DISCHARGE, 700), (MAX_CHARGE, 800), *SLOTS_BACK])
        again.close()


def test_after_a_restart_a_limit_above_the_remembered_one_is_the_users():
    with controlled({MAX_DISCHARGE: 400}, solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.registers[MAX_DISCHARGE] = 600
        advance(1, reads=False)
        again.release({})
        assert settings(server) == {**USERS, MAX_DISCHARGE: 600}
        again.close()


@pytest.mark.parametrize('charged', [False, True])
@pytest.mark.parametrize('changes', [
    {SLOT: 0x7F1E}, {CHARGE_SLOTS: 3}, {DISCHARGE_SLOTS: 3}, {MODE: 3}, {MODE: BY_SLOTS}, {SLOT: WEDNESDAY | 40},
    {BEGIN: 0x0100, END: 0x0500}, {OUTSIDE: 1}, {DISCHARGE_SLOTS: 0}])
def test_after_a_restart_without_a_charge_other_settings_are_the_users(changes, charged):
    with controlled(solar=0) as (driver, server, advance):
        for command in (CHARGE, HOLD) if charged else (HOLD,):
            driver.apply(command, {})
        for _ in range(SETTLE // 60 + 2):
            advance(60)
        again = restarted(driver)
        server.registers.update(changes)
        advance(1, reads=False)
        again.release({})
        assert settings(server) == {**USERS, **changes}
        again.close()


def test_slots_changed_during_a_restart_in_a_charge_lose_only_that_of_the_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        server.registers[CHARGE_SLOTS] |= 3
        advance(1, reads=False)
        again.release({})
        assert settings(server) == {**USERS, CHARGE_SLOTS: 3}
        again.close()


@pytest.mark.parametrize('minutes', [0, 8])
@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('changes', [{OUTSIDE: 0}, {DISCHARGE_SLOTS: 1}, {END: 0x1700}, {CHARGE_SLOTS: 65}])
def test_a_charge_is_ended_although_something_has_changed_a_setting_beside_its_power(changes, restart, minutes):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for _ in range(minutes):
            advance(60)
            driver.apply(CHARGE, {})
        if restart:
            driver = restarted(driver)
        server.registers.update(changes)
        advance(1, reads=False)
        driver.release({})
        assert server.registers[MODE] == SELF_USE and not server.registers[CHARGE_SLOTS] & 64
        driver.close()


def test_the_slot_of_a_charge_that_never_ran_is_not_taken_for_the_users_with_another_one():
    with controlled(solar=0) as (driver, server, advance):
        # The slot is set, but not shown in time for the mode.
        server.frozen = {CHARGE_SLOTS: 1}
        driver.apply(CHARGE, {})
        assert server.registers[CHARGE_SLOTS] == 64 and server.registers[MODE] == SELF_USE
        driver = restarted(driver)
        server.frozen = {}
        server.registers[CHARGE_SLOTS] |= 2
        advance(1, reads=False)
        driver.release({})
        assert settings(server) == {**USERS, CHARGE_SLOTS: 2}
        driver.close()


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
        advance(SETTLE)
        assert driver.limits_held is False
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[MAX_DISCHARGE] = former
        advance(SETTLE)
        assert server.registers[MAX_DISCHARGE] == former and driver.limits_held is False


def test_another_device_at_the_address_gets_no_release():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.client.close()
        server.registers[0x8F00] = 0x7777
        server.writes.clear()
        advance(1, reads=False)
        assert reason(lambda: driver.release({})) == 'device_identity'
        assert not server.writes and driver.limits_held is True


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
            advance(SETTLE, by=driver)
        assert not server.writes and driver.limits_held is True
        driver.close()


@pytest.mark.parametrize('changes,open_', [({0x8F03: 0x4132}, False), ({0x8F00: 0x50}, True), ({0x8F01: 0}, True)])
def test_a_release_is_not_repeated_on_another_device_and_ends_once_it_is_sure(changes, open_):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers.update({**changes, MAX_DISCHARGE: 0})
        server.writes.clear()
        advance(MAX_AGE + 1)
        # A single answer may be garbled.
        assert driver.limits_held is True
        for _ in range(UNREAD_S // 60 + 2):
            advance(60)
        assert not server.writes and driver.limits_held is open_ and len(driver.telemetry_status) == open_


@pytest.mark.parametrize('serial', [{}, {0x8F03: 65}])
def test_a_device_that_tells_no_serial_number_can_be_controlled(serial):
    with controlled(dict.fromkeys(range(0x8F03, 0x8F0D), 0), solar=0) as (driver, server, _):
        server.errors = serial
        driver.apply(HOLD, {})
        assert driver.held_settings['device'] == 0x5B
        driver.release({})
        assert settings(server) == USERS


@pytest.mark.parametrize('serial', [False, True])
def test_without_a_serial_number_another_model_is_another_device(serial):
    with controlled(dict.fromkeys(range(0x8F03, 0x8F0D), 0), solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver)
        server.registers.update({0x8F00: 0x5D, MAX_DISCHARGE: 500, **({0x8F03: 0x4131} if serial else {})})
        server.writes.clear()
        assert reason(lambda: again.release({})) == 'device_identity'
        assert not server.writes and again.limits_held is True
        again.close()


def test_a_serial_number_that_is_told_later_does_not_stop_the_release():
    with controlled(dict.fromkeys(range(0x8F03, 0x8F0D), 0), solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[0x8F03] = 0x4131
        advance(MAX_AGE + 1)
        driver.release({})
        assert settings(server) == USERS


def test_a_serial_number_that_is_missing_for_a_while_does_not_end_the_marks():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[0x8F03] = 65
        for _ in range(3):
            advance(SETTLE)
            assert reason(lambda: driver.apply(HOLD, {})) == 'invalid_response'
        server.errors.clear()
        advance(MAX_AGE + 1)
        driver.release({})
        assert settings(server) == USERS


@pytest.mark.parametrize('unnamed', [False, True])
def test_another_inverter_at_the_address_takes_over_nothing_from_the_former_one(unnamed):
    with controlled(solar=0) as (driver, server, advance):
        server.errors[0x3604] = 65
        driver.apply(FREE, {})
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)
        server.errors.clear()
        if unnamed:
            # In between the device does not tell its serial number.
            server.errors[0x8F03] = 65
            advance(MAX_AGE + 1, reads=False)
            driver.apply(FREE, {})
            server.errors.clear()
        server.registers.update({0x8F03: 0x4132, 0x4004: 1})
        advance(MAX_AGE + 1, reads=False)
        driver.apply(FREE, {})
        assert driver.read({}, NOW + timedelta(seconds=9)).power_supply is None
        server.registers[0x4004] = 2
        advance(1)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_an_inverter_that_does_not_tell_its_serial_number_for_a_while_is_still_the_same():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(FREE, {})
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)
        server.errors[0x8F03] = 2
        server.registers.update({0x4004: 1})
        advance(MAX_AGE + 1, reads=False)
        driver.apply(FREE, {})
        assert driver.read({}, NOW + timedelta(seconds=9)).power_supply is not None


def test_the_powers_of_an_exchanged_inverter_count_at_once():
    with controlled() as (driver, server, advance):
        for seconds in (1, MAX_AGE):
            advance(seconds)
        server.registers.update({0x8F03: 0x4132, 0x4069: 1100})
        advance(2, reads=False)
        driver.apply(FREE, {})
        assert driver.power_limits({}) == (4400, 4400)


def test_a_charge_goes_on_by_the_clock_of_an_exchanged_inverter():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # The new one is three hours behind, and has the settings of its maker.
        server.registers.update({**USERS, 0x8F03: 0x4132})
        server.passed -= 3 * 3600
        for _ in range(9):
            advance(MAX_AGE + 1)
            with suppress(ModbusError):
                driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_control_taken_back_right_after_a_release_is_released_again():
    with controlled() as (driver, server, advance):
        for command in (HOLD, FREE, HOLD):
            driver.apply(command, {})
            driver.release({})
        driver.apply(HOLD, {})
        for _ in range(SETTLE // 60 + 1):
            advance(60)
        assert driver.limits_held is True
        driver.release({})
        assert (server.registers[MAX_CHARGE], server.registers[MAX_DISCHARGE]) == (1100, 1100)


@pytest.mark.parametrize('noticed', [0, 60])
@pytest.mark.parametrize('restart', [False, True])
def test_the_release_leaves_a_limit_that_something_else_has_set(noticed, restart):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(SETTLE // 60 + 1):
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
            advance(SETTLE, by=driver)
        assert restart or not [limit for limit, _ in server.writes if limit == MAX_DISCHARGE]
        assert settings(server) == {**USERS, MAX_DISCHARGE: 400} and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_the_release_looks_for_changes_that_nothing_has_noticed_yet(limit):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        for _ in range(SETTLE // 60):
            advance(60)
        server.registers[limit] = 400
        advance(1, reads=False)
        driver.release({})
        assert settings(server) == {**USERS, limit: 400}


@pytest.mark.parametrize('first', [FREE, HOLD])
def test_a_limit_the_user_has_changed_just_before_a_command_is_the_one_given_back(first):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(first, {})
        advance(5)
        server.registers[MAX_CHARGE] = 400
        advance(5)
        assert sent(server, driver, BatteryCommand('limits', 1000, 0))[-1] == (MAX_CHARGE, 100)
        driver.release({})
        assert settings(server) == {**USERS, MAX_CHARGE: 400}


@pytest.mark.parametrize('again', [False, True])
def test_a_change_just_before_the_first_command_that_is_shown_late_is_given_back(again):
    with controlled(solar=0) as (driver, server, advance):
        if again:
            driver.apply(HOLD, {})
            driver.release({})
            advance(SETTLE)
        driver.apply(HOLD, {})
        for server.frozen in ({MAX_DISCHARGE: 400}, {}):
            advance(MAX_AGE + 1)
        assert reason(lambda: driver.apply(HOLD, {})) == 'forcible_foreign'
        driver.release({})
        assert server.registers[MAX_DISCHARGE] == 400


def test_the_mark_stays_until_the_last_limit_is_confirmed():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        server.refused[MAX_CHARGE] = 3
        with pytest.raises(ModbusError):
            driver.release({})
        server.refused.clear()
        advance(SETTLE - 20)
        driver.release({})
        for seconds, held in ((60, True), (SETTLE, False)):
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
        advance(2 * SETTLE, reads=False)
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
        advance(2 * SETTLE, reads=False)
        driver.apply(BatteryCommand('limits', 500, 8000), {})
        driver.release({})
        assert settings(server) == USERS
        driver.close()


def test_what_was_noted_under_the_limits_does_not_count_for_a_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 0, 8000), {})
        server.forced = 6000
        for seconds in (1, EFFECT_S - 10):
            advance(seconds)
        for _ in range(3):
            driver.apply(CHARGE, {})
            advance(10)


def test_a_limit_from_before_a_restart_is_given_back_also_by_a_late_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        again = restarted(driver)
        advance(2 * SETTLE, reads=False)
        again.apply(CHARGE, {})
        again.release({})
        assert settings(server) == USERS
        again.close()


def test_a_change_noticed_before_the_release_does_not_stop_the_next_control():
    with controlled() as (driver, server, advance):
        for _ in range(0, SETTLE + 1, MAX_AGE + 1):
            driver.apply(HOLD, {})
            advance(MAX_AGE + 1)
        server.registers[MAX_DISCHARGE] = 400
        advance(MAX_AGE + 1)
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


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_command_ends_when_its_own_reading_reports_backup_operation(command):
    with controlled(solar=0) as (driver, server, advance):
        read = driver.limits.read

        def slow(since):
            server.registers[0x4004] = 3
            advance(plugin.SAMPLE_MAX_AGE_S + 1, reads=False)
            return read(since)
        with patch.object(driver.limits, 'read', side_effect=slow), pytest.raises(DeviceReadError):
            driver.apply(command, {})
        assert not server.writes


def test_before_a_write_the_measurements_are_read_again():
    with controlled(solar=0) as (driver, server, advance):
        advance(1)
        advance(1, reads=False)
        server.registers[0x4004] = 3
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes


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
        for _ in range(0, SETTLE, MAX_AGE + 1):
            advance(MAX_AGE + 1)
            driver.apply(HOLD, {})
        server.registers[register] = value
        advance(MAX_AGE + 1)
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
            passed = 60 * (minute + 1) // SETTLE
            assert len(server.writes) == min(passed, REPEATS)
            assert len(driver.telemetry_status) == (passed > REPEATS)
        assert server.writes == [(MAX_DISCHARGE, 0)] * REPEATS
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and notice['details']['stage'] == 'readback'
        advance(LATE_S)
        driver.apply(HOLD, {})
        assert len(server.writes) == REPEATS + 1
        server.frozen.clear()
        advance(SETTLE)
        assert driver.telemetry_status == [] and server.registers[MAX_DISCHARGE] == 0
        # The next one that is not taken is written again soon.
        driver.apply(BatteryCommand('limits', 10000, 4000), {})
        server.frozen, server.registers[MAX_DISCHARGE] = {MAX_DISCHARGE: 0}, 0
        advance(SETTLE)
        driver.apply(BatteryCommand('limits', 10000, 4000), {})
        assert server.registers[MAX_DISCHARGE] == 400


def test_a_setting_shown_after_five_and_a_half_minutes_is_not_written_again():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 330
        advance(1)
        driver.apply(HOLD, {})
        server.writes.clear()
        for _ in range(8):
            advance(62)
            driver.apply(HOLD, {})
        assert not server.writes and driver.telemetry_status == []


def test_a_release_the_device_acknowledges_but_does_not_carry_out_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(1)
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        advance(SETTLE)
        assert server.registers[MAX_DISCHARGE] == 1100 and server.battery == -500 and driver.limits_held is True
        advance(SETTLE)
        assert driver.limits_held is False


@pytest.mark.parametrize('before', [0, REPEATS])
def test_after_the_release_a_setting_is_not_written_again_forever(before):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        # Repetitions during the control do not count.
        server.frozen = {MAX_DISCHARGE: 1100} if before else {}
        for _ in range(before):
            advance(SETTLE)
        driver.release({})
        server.frozen = {MAX_DISCHARGE: 0}
        server.writes.clear()
        for _ in range(5 * LATE_S // 3600):
            advance(3600)
            driver.release({})
        assert server.writes == [(MAX_DISCHARGE, 1100)] * REPEATS
        assert len(driver.telemetry_status) == 1 and driver.limits_held is True
        server.frozen.clear()
        advance(MAX_AGE + 1)
        assert driver.telemetry_status == [] and driver.limits_held is False


def test_a_limit_the_user_sets_after_the_release_stays():
    with controlled() as (driver, server, advance):
        advance(SETTLE)
        driver.apply(HOLD, {})
        driver.release({})
        advance(5)
        server.registers[MAX_DISCHARGE] = 600
        for _ in range(0, 2 * SETTLE, 60):
            advance(60)
        assert server.registers[MAX_DISCHARGE] == 600 and driver.limits_held is False


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_a_limit_of_the_user_of_zero_is_left_alone_and_named(limit):
    with controlled({limit: 0}, solar=0) as (driver, server, _):
        for command in (HOLD, FREE, CHARGE):
            assert reason(lambda: driver.apply(command, {})) == 'battery_limits_invalid'
            assert driver.read_diagnostics['failure']['address'] == limit
        driver.release({})
        assert not server.writes and driver.limits_held is False


@pytest.mark.parametrize('command,forced,limit', [
    (HOLD, -3000, (MAX_DISCHARGE, 0)), (BatteryCommand('limits', 0, 10000), 3000, (MAX_CHARGE, 0))])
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


@pytest.mark.parametrize('command,writes', [(FREE, 0), (BatteryCommand('limits', 1000, 10000), 1)])
def test_a_battery_beyond_the_limits_of_the_user_is_not_the_matter_of_the_control(command, writes):
    with controlled({MAX_DISCHARGE: 200}, solar=0, house=3000) as (driver, server, advance):
        server.forced = -3000
        for _ in range(0, 2 * EFFECT_S, 10):
            driver.apply(command, {})
            advance(10)
        assert len(server.writes) == writes


@pytest.mark.parametrize('soc,failure', [(2900, False), (3100, True)])
def test_the_inverter_may_charge_a_nearly_empty_battery_on_its_own(soc, failure):
    with controlled({0x406F: soc}) as (driver, server, advance):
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


@pytest.mark.parametrize('code', [65, 'lost'])
def test_a_refused_return_stays_open_and_does_not_hold_up_the_other_one(code):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 500), {})
        server.refused[MAX_DISCHARGE] = code
        for action, charge in ((lambda: driver.apply(FREE, {}), 100), (lambda: driver.release({}), 1100)):
            with pytest.raises(ModbusError):
                action()
            assert settings(server) == {**USERS, MAX_DISCHARGE: 50, MAX_CHARGE: charge} and driver.limits_held is True
        server.refused.clear()
        driver.release({})
        assert settings(server) == USERS


def test_discharging_is_blocked_although_the_device_refuses_the_charge_limit():
    with controlled(solar=0) as (driver, server, _):
        server.refused[MAX_CHARGE] = 65
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 1000, 0), {})
        assert settings(server) == {**USERS, MAX_DISCHARGE: 0}


def test_a_refused_reduction_is_a_failure():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 10000, 2000), {})
        server.refused[MAX_DISCHARGE] = 65
        assert reason(lambda: driver.apply(HOLD, {})) == 'rejected' and server.registers[MAX_DISCHARGE] == 200


# Charging from the grid

def test_a_grid_charge_starts_follows_the_command_and_ends():
    with controlled(solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == STARTED and server.battery == 4000
        assert driver.held_settings == {**KEPT, 'charge': 1}
        advance(5)
        assert sent(server, driver, CHARGE) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4490)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 5000)) == [(SLOT, WEDNESDAY | 50)]
        assert sent(server, driver, FREE) == STOPPED and server.battery == -500
        # What was given back is forgotten when the device has shown it.
        advance(SETTLE)
        assert sent(server, driver, FREE) == [] and settings(server) == USERS and driver.limits_held is False


def test_a_charge_is_remembered_before_its_first_setting_is_sent_until_the_device_shows_the_former_ones():
    with controlled(solar=0) as (driver, server, advance):
        known, send = [], driver.connection.send

        def watched(address, *values):
            known.append((address, 'charge' in driver.held_settings))
            send(address, *values)
        with patch.object(driver.connection, 'send', side_effect=watched):
            driver.apply(HOLD, {})
            assert [charge for _, charge in known] == [False]
            driver.apply(CHARGE, {})
        assert all(charge for address, charge in known[1:] if address not in (MAX_CHARGE, MAX_DISCHARGE))
        driver.apply(HOLD, {})
        advance(SETTLE - 5)
        assert 'charge' in driver.held_settings
        advance(MAX_AGE)
        assert driver.held_settings == KEPT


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
        assert server.writes == STOPPED and settings(server) == USERS
        advance(SETTLE)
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
def test_a_charge_from_before_a_restart_ends_also_late(command, elapsed):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        advance(elapsed, reads=False)
        if command is None:
            again.release({})
        else:
            again.apply(command, {})
        assert server.battery == (-500 if command is None else 0)
        again.release({})
        assert settings(server) == USERS
        for _ in range(2):
            advance(SETTLE, by=again)
        assert again.limits_held is False
        again.close()


@pytest.mark.parametrize('changes', [{MAX_CHARGE: 0}, {MAX_DISCHARGE: 0}, {MODE: BY_SLOTS}])
@pytest.mark.parametrize('held,kept', UNUSABLE)
def test_without_the_remembered_settings_a_block_or_a_charge_is_left_alone_and_named(held, kept, changes):
    """The charge may be that of another energy manager; one of this plugin ends with its slot."""
    with controlled(changes, solar=0) as (driver, server, _):
        driver.limits_held, driver.held_settings = held, kept
        for action in (lambda: driver.apply(HOLD, {}), lambda: driver.release({})):
            assert reason(action) == 'battery_limits_invalid' and driver.limits_held is held
        assert not server.writes


@pytest.mark.parametrize('minutes', [0, 5])
def test_a_clock_that_stands_still_ends_the_charge_until_it_runs_again(minutes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(minutes):
            driver.apply(CHARGE, {})
            advance(60)
        server.clock_runs = False
        # Without a look at the start of the charge only its extension would show it.
        with pytest.raises(GridChargeUnavailable):
            for _ in range(8 if minutes else 3):
                driver.apply(CHARGE, {})
                advance(60)
        assert server.registers[MODE] == SELF_USE and settings(server) == {**USERS, MAX_DISCHARGE: 0}
        # Without its clock the device would not end a slot either: so none is set to find out.
        server.writes.clear()
        for hours in 6, 12:
            advance(6 * 3600 - 60)
            assert not driver.grid_charge_available
            advance(60)
            assert driver.grid_charge_available
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert not server.writes
        server.clock_runs = True
        advance(6 * 3600)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_the_last_start_of_a_day_does_not_shorten_the_pause_for_a_clock_that_stands_still():
    with controlled(solar=0) as (driver, server, advance):
        # The first of them is a day ago in half an hour.
        driver.limits.starts.extend([100000 - plugin.DAY_S + 1800] * (plugin.STARTS_PER_DAY - 1))
        server.clock_runs = False
        with pytest.raises(GridChargeUnavailable):
            for _ in range(3):
                driver.apply(CHARGE, {})
                advance(60)
        advance(3600)
        assert not driver.grid_charge_available


def test_a_charge_a_week_after_the_last_one_gets_a_slot_of_its_own():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.release({})
        advance(7 * plugin.DAY_S - 5 * 3600, reads=False)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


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
        advance(driver.limits.starts[0] + plugin.DAY_S - plugin.monotonic() - 1)
        assert not driver.grid_charge_available
        advance(1)
        assert charged()


@pytest.mark.parametrize('setup,elapsed', [
    ({'follows': False}, plugin.START_S), ({'forced': 6000}, EFFECT_S), ({'forced': 0}, plugin.START_S)])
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
        for _ in range(SETTLE // 60 + 2):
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
        for _ in range(SETTLE // 60 + 1):
            driver.apply(BatteryCommand('grid_charge', 500), {})
            advance(60)
        server.frozen, server.forced = {SLOT: server.registers[SLOT]}, 500
        server.writes.clear()
        for _ in range(0, (REPEATS + 2) * SETTLE, 60):
            driver.apply(BatteryCommand('grid_charge', 300), {})
            advance(60)
        assert [write for write in server.writes if write[0] == SLOT] == [(SLOT, WEDNESDAY | 3)] * (REPEATS + 1)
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
        for _ in range(0, EFFECT_S, 5):
            advance(5)
            driver.apply(FREE, {})
        advance(5)
        assert reason(lambda: driver.apply(FREE, {})) == 'readback_mismatch'
        # Once more: all that the device may not have taken yet.
        assert server.writes == STOPPED


def test_a_battery_that_takes_the_surplus_of_another_pv_system_after_a_charge_is_no_failure():
    with controlled(solar=0, house=-3000) as (driver, server, advance):
        for command in (CHARGE, *[FREE] * 60):
            driver.apply(command, {})
            advance(5)
        assert server.battery == 3000 and [write[0] for write in server.writes].count(MODE) == 2


def test_power_from_pv_on_top_of_the_slot_is_no_failure():
    with controlled(solar=4000) as (driver, server, advance):
        for _ in range(0, 2 * EFFECT_S, 10):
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
        advance(SETTLE)
        assert settings(server) == USERS and driver.limits_held is False


@pytest.mark.parametrize('changes', [{MODE: 0}, {MODE: 3}, {CHARGE_SLOTS: 0}, {END: 0x1700}])
def test_another_control_is_noticed_while_the_battery_is_charged(changes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(0, SETTLE, 60):
            driver.apply(CHARGE, {})
            advance(60)
        driver.apply(CHARGE, {})
        server.registers.update(changes)
        advance(MAX_AGE + 1)
        assert reason(lambda: driver.apply(CHARGE, {})) == 'forcible_foreign'
        server.writes.clear()
        driver.release({})
        # What is not from this plugin stays.
        assert settings(server) == {**USERS, MODE: SELF_USE, **changes}
        assert not any(register in changes and word != USERS[register] for register, word in server.writes)


def test_the_release_leaves_a_mode_of_another_control_also_when_it_is_by_slots():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(SETTLE // 60 + 2):
            driver.apply(CHARGE, {})
            advance(60)
        server.registers[MODE] = 3
        advance(MAX_AGE + 1)
        assert reason(lambda: driver.apply(CHARGE, {})) == 'forcible_foreign'
        server.registers[MODE] = BY_SLOTS
        advance(1, reads=False)
        driver.release({})
        assert settings(server) == {**USERS, MODE: BY_SLOTS}


@pytest.mark.parametrize('changes', [{CHARGE_SLOTS: 0b1000010}, {CHARGE_SLOTS: 0b1000001, SLOT: 0x7F14}, {OUTSIDE: 0}])
def test_slots_that_the_user_sets_during_a_charge_stay_but_that_of_the_charge_does_not(changes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(0, SETTLE + 60, 60):
            driver.apply(CHARGE, {})
            advance(60)
        server.registers.update(changes)
        driver.release({})
        assert settings(server) == {**USERS, **changes, CHARGE_SLOTS: changes.get(CHARGE_SLOTS, 1) & 63}


def test_without_a_charge_the_last_slot_is_the_users_like_the_others():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(MAX_AGE + 1)
        server.registers[CHARGE_SLOTS] = 0b1000001
        advance(MAX_AGE + 1)
        driver.release({})
        assert settings(server) == {**USERS, CHARGE_SLOTS: 0b1000001}


@pytest.mark.parametrize('command', [CHARGE, HOLD])
@pytest.mark.parametrize('mode,expected', [(3, 'forcible_foreign'), (2, 'storage_mode')])
def test_another_mode_is_noticed_at_once_also_during_and_right_after_a_charge(command, mode, expected):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(60)
        driver.apply(command, {})
        server.registers[MODE] = mode
        advance(MAX_AGE + 1)
        expected = 'forcible_foreign' if command is CHARGE else expected
        assert reason(lambda: driver.apply(command, {})) == expected
        server.writes.clear()
        assert reason(lambda: driver.apply(command, {})) == expected and not server.writes
        driver.release({})
        for _ in range(2):
            advance(SETTLE)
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
        for _ in range(REPEATS):
            advance(SETTLE)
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


def test_a_battery_that_takes_no_charge_at_present_does_not_end_the_charging_from_the_grid():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # Cold or full: it would give power, but takes none.
        server.registers[0xA037] = 0
        for _ in range(0, plugin.ATTEMPTS * (plugin.RETRY_S + 900), 60):
            advance(1, reads=False)
            driver.apply(CHARGE, {})
            advance(60)
        assert server.battery == 0
        server.registers[0xA037] = 400
        for _ in range(2):
            advance(60)
            driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_no_charge_is_started_while_the_battery_takes_none():
    with controlled(solar=0) as (driver, server, advance):
        # Cold or full: it would give power, but takes none.
        server.registers[0xA037] = 0
        for _ in range(2 * plugin.ATTEMPTS):
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert driver.grid_charge_available and not server.writes
            advance(60)
        server.registers[0xA037] = 400
        advance(60)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_after_three_attempts_without_effect_there_is_one_every_six_hours_until_the_battery_charges():
    with controlled(solar=0) as (driver, server, advance):
        def attempt():
            """Seconds until the next attempt is allowed."""
            with pytest.raises(GridChargeUnavailable):
                for _ in range(20):
                    driver.apply(CHARGE, {})
                    advance(60)
            driver.apply(HOLD, {})
            for waited in range(0, 7 * 3600, 300):
                if driver.grid_charge_available:
                    return waited
                advance(300)
        server.follows = False
        assert [attempt() for _ in range(plugin.ATTEMPTS + 2)] == [900, 900] + [6 * 3600] * 3
        server.follows = True
        driver.apply(CHARGE, {})
        advance(1)
        assert server.battery == 4000
        server.follows = False
        assert attempt() == 900


@pytest.mark.parametrize('command', [HOLD, CHARGE])
@pytest.mark.parametrize('registers', [
    (0x8F00,), (0x8F03,), (0x4000,), (0x4069,), (0x3644,), (0x3604,), tuple(range(0x10000))])
def test_only_zeros_for_long_pause_the_control_like_a_busy_device(registers, command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        advance(1)
        server.stale = dict.fromkeys(registers, 10**6)
        advance(1000, reads=False)
        for _ in range(3):
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(command, {})
            assert pauses_control(failure.value)
            advance(400, reads=False)
        server.stale = {}
        driver.release({})
        assert settings(server) == USERS


def test_a_battery_that_is_not_ready_pauses_the_control_instead_of_only_the_charging_from_the_grid():
    with controlled({0xA037: 0, plugin.STATE: plugin.NOT_READY[-1]}, solar=0) as (driver, server, _):
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(CHARGE, {})
        assert pauses_control(failure.value) and not server.writes


def test_a_clock_of_zeros_is_an_empty_answer_and_not_a_clock_that_nobody_has_set():
    with controlled(solar=0) as (driver, server, _):
        driver.read({}, NOW)
        server.stale = {plugin.CLOCK: 1}
        with pytest.raises(DeviceReadError) as failure:
            driver.apply(CHARGE, {})
        assert pauses_control(failure.value)


def test_a_charge_without_effect_ends_although_the_battery_tells_no_currents():
    with controlled({0xA036: 0, 0xA037: 0}, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        assert server.writes
        with pytest.raises(GridChargeUnavailable):
            for _ in range(20):
                driver.apply(CHARGE, {})
                advance(60)


@pytest.mark.parametrize('before', [HOLD, CHARGE])
@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_an_empty_answer_after_a_restart_does_not_replace_the_settings_of_the_user(before, command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(before, {})
        again = restarted(driver)
        server.stale[0x3604] = 2
        with pytest.raises(DeviceReadError):
            again.apply(command, {})
        again.apply(HOLD, {})
        again.release({})
        assert settings(server) == USERS
        again.close()


@pytest.mark.parametrize('shown', [SELF_USE, BY_SLOTS])
def test_a_charge_from_before_a_restart_is_ended_whatever_the_device_shows(shown):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.frozen = {MODE: shown}
        again = restarted(driver)
        advance(SETTLE + 60, by=again)
        again.apply(HOLD, {})
        assert server.registers[MODE] == SELF_USE
        again.close()


def test_a_mode_that_does_not_end_after_a_restart_is_reported_as_well():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver)
        server.frozen = {MODE: BY_SLOTS}
        for _ in range(REPEATS + 1):
            again.apply(HOLD, {})
            advance(SETTLE, by=again)
        assert server.writes.count((MODE, SELF_USE)) == REPEATS + 1
        assert reason(lambda: again.apply(HOLD, {})) == 'readback_mismatch'
        again.close()


def test_a_start_that_is_refused_after_one_without_an_answer_is_ended():
    with controlled(solar=0) as (driver, server, advance):
        server.refused[MODE] = 'landed'
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        assert server.registers[MODE] == BY_SLOTS
        server.refused[MODE] = 65
        advance(5, reads=False)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        server.refused.clear()
        driver.apply(HOLD, {})
        assert server.registers[MODE] == SELF_USE and server.battery == 0


def test_a_charge_starts_although_a_limit_had_no_effect_before():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        for _ in range(2):
            advance(EFFECT_S)
        server.forced = None
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_charge_that_was_too_strong_can_be_ended_at_once():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 9000
        for _ in range(2):
            advance(EFFECT_S)
        server.forced = None
        driver.apply(HOLD, {})
        assert server.battery == 0


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
SLOW = pytest.mark.parametrize('before,command,start,rest', [
    (FREE, BatteryCommand('limits', 1000, 1000), 5000, 1000), (FREE, BatteryCommand('limits', 1000, 1000), -5000, 1000),
    (BatteryCommand('grid_charge', 5000), BatteryCommand('grid_charge', 1000), 5000, 1000),
    (BatteryCommand('grid_charge', 5000), HOLD, 5000, 0)],
    ids=['charge_limit', 'discharge_limit', 'lower_grid_charge', 'end_of_grid_charge'])


@SLOW
def test_a_battery_that_comes_down_slowly_follows_the_command(before, command, start, rest):
    with controlled(solar=0) as (driver, server, advance):
        for order in (before, command):
            driver.apply(order, {})
        for seconds in range(0, 900, 10):
            server.forced = max(5000 - 8 * seconds, rest) * (1 if start > 0 else -1)
            advance(10)
            driver.apply(command, {})


@SLOW
@pytest.mark.parametrize('slow', [-5, 0, 1])
def test_a_battery_that_hardly_comes_down_ignores_the_command(before, command, start, rest, slow):
    with controlled(solar=0) as (driver, server, advance):
        for order in (before, command):
            driver.apply(order, {})
        with pytest.raises((ModbusError, GridChargeUnavailable)) as failure:
            for seconds in range(0, 900, 10):
                # Up and down by more than it falls.
                watts = 5000 - slow * seconds + (200 if seconds % 20 else -200)
                server.forced = watts if start > 0 else -watts
                advance(10)
                driver.apply(command, {})
        # Control goes on without a charge that the battery does not follow.
        assert isinstance(failure.value, GridChargeUnavailable) == (command.mode == 'grid_charge')
        assert command.mode == 'grid_charge' or failure.value.reason == 'readback_mismatch'
        assert seconds <= EFFECT_S + 20


def test_a_missing_reading_does_not_start_the_time_beyond_a_limit_anew():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(1)
        volts = server.registers[0x4069]
        for server.registers[0x4069] in (volts, 0, volts):
            advance(EFFECT_S // 3)
        assert reason(lambda: driver.apply(HOLD, {})) == 'readback_mismatch'


def test_for_a_charge_that_is_too_strong_only_the_powers_are_sent_again():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 9000
        advance(1)
        server.writes.clear()
        advance(REPEAT_S)
        driver.apply(CHARGE, {})
        assert {address for address, _ in server.writes} == {SLOT, MAX_DISCHARGE}


@pytest.mark.parametrize('mode,expected', [(3, 'forcible_foreign'), (BY_SLOTS, 'storage_mode')])
def test_the_mode_is_read_again_right_before_a_charge(mode, expected):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        server.registers[MODE] = mode
        server.writes.clear()
        assert reason(lambda: driver.apply(CHARGE, {})) == expected and not server.writes


@pytest.mark.parametrize('changes,minutes', [({MODE: 3}, 1), ({MODE: SELF_USE}, 8), ({SLOT: 0x7F1E}, 8)])
def test_no_power_is_written_over_that_of_another_control(changes, minutes):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(minutes):
            driver.apply(CHARGE, {})
            advance(60)
        driver.apply(CHARGE, {})
        server.registers.update(changes)
        server.writes.clear()
        advance(1, reads=False)
        assert reason(lambda: driver.apply(BatteryCommand('grid_charge', 6000), {})) == 'forcible_foreign'
        assert not server.writes


def test_less_power_is_set_at_once_and_more_only_from_5_percent():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        for wanted, percent in ((3990, 39), (3950, None), (4390, None), (4400, 44)):
            assert sent(server, driver, BatteryCommand('grid_charge', wanted)) == (
                [(SLOT, WEDNESDAY | percent)] if percent else [])


def test_a_charge_whose_limit_the_device_refuses_is_given_up():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.refused[MAX_CHARGE] = 65
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert settings(server) == {**USERS, MAX_CHARGE: 100, MAX_DISCHARGE: 0}
        server.refused.clear()
        advance(plugin.RETRY_S)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_charge_the_device_acknowledges_but_does_not_take_is_repeated():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.registers[MODE] = SELF_USE
        advance(SETTLE)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('commands', [True, False])
def test_a_mode_that_the_user_sets_after_a_charge_is_not_changed_back(commands):
    with controlled(solar=0) as (driver, server, advance):
        for command in (CHARGE, HOLD):
            driver.apply(command, {})
        server.registers[MODE] = 2
        for _ in range(SETTLE // 60 + 2):
            advance(MAX_AGE + 1)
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
        advance(SETTLE)
        driver.apply(HOLD, {})
        assert server.registers[MODE] == SELF_USE
        for _ in range(REPEATS - 1):
            advance(SETTLE)
            driver.apply(HOLD, {})
        advance(SETTLE)
        assert reason(lambda: driver.apply(HOLD, {})) == 'readback_mismatch'


def test_a_charge_too_small_for_the_device_only_blocks_discharging():
    with controlled(solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', plugin.STEP_W - 1)) == [
            (MAX_DISCHARGE, 0), (MAX_CHARGE, 0)]


def test_without_permission_a_grid_charge_is_declined():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and driver.features.grid_charge


# Late, empty and lost answers

@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_a_value_the_device_has_refused_does_not_count_as_an_own_one(limit):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(SETTLE // 60 + 1):
            driver.apply(FREE, {})
            driver.apply(BatteryCommand('limits', 1000, 1000), {})
            advance(60)
        server.refused[limit] = 65
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', *((400, 1000) if limit == MAX_CHARGE else (1000, 400))), {})
        server.refused.clear()
        server.registers[limit] = 40
        advance(1, reads=False)
        assert reason(lambda: driver.apply(HOLD if limit == MAX_DISCHARGE else BatteryCommand('limits', 0, 1000), {})
                      ) == 'forcible_foreign'


def test_a_repetition_after_the_release_that_is_refused_is_made_up_for():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        server.refused[MAX_DISCHARGE] = 65
        advance(SETTLE)
        assert driver.limits_held is True
        server.refused.clear()
        for _ in range(2):
            advance(SETTLE)
        assert settings(server) == USERS and driver.limits_held is False


@pytest.mark.parametrize('limit', [MAX_CHARGE, MAX_DISCHARGE])
def test_an_impossible_limit_is_no_change_by_another_control(limit):
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(SETTLE // 60 + 1):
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
        for _ in range(SETTLE // 60 - 1):
            advance(60, by=again)
        server.frozen, server.registers[MAX_DISCHARGE] = {}, 0
        advance(61, by=again)
        assert server.registers[MAX_DISCHARGE] == 1100 and again.limits_held is True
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
        for _ in range(UNREAD_S // 30):
            advance(30)
            assert driver.telemetry_status == []


def test_the_limits_are_unknown_while_the_battery_reports_no_voltage():
    with controlled({0x4069: 0}) as (driver, *_):
        with pytest.raises(DeviceReadError):
            driver.power_limits({})


def test_settings_that_cannot_be_read_back_after_the_release_are_reported():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[0x3644] = 4
        for minute in range(60):
            advance(60)
            # The first look at the settings comes a minute after the last one.
            assert len(driver.telemetry_status) == (60 * (minute - 1) >= UNREAD_S)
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
        advance(2 * SETTLE, by=again)
        assert again.limits_held is True
        server.frozen.clear()
        advance(2 * SETTLE, by=again)
        assert again.limits_held is False
        again.close()


@pytest.mark.parametrize('register,count', [
    (0x4000, 1), (0x4004, 1), (0x4069, 1), (0x4069, 2), (0x40A0, 1), (0x3604, 1), (0x3644, 1), (0x3644, 2)])
def test_answers_of_zeros_do_not_end_the_control(register, count):
    with controlled(solar=0) as (driver, server, advance):
        for command in (HOLD, CHARGE, HOLD):
            advance(1, reads=False)
            driver.connection.sample = driver.connection.identified = None
            server.stale[register] = count
            try:
                driver.apply(command, {})
            except DeviceReadError as error:
                assert brief_device_failure(error)
                server.stale.clear()
                driver.apply(command, {})
            assert server.battery == (4000 if command is CHARGE else 0)
        advance(1, reads=False)
        driver.release({})
        assert settings(server) == USERS


def test_empty_slots_during_a_charge_are_no_change_by_another_control():
    with controlled(solar=0) as (driver, server, advance):
        for step in range(8):
            driver.apply(CHARGE, {})
            server.stale[0x3604] = 2 * (step == 4)
            advance(MAX_AGE + 1)
        assert server.battery == 4000 and driver.held_settings == {**KEPT, 'charge': 1}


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
        advance(SETTLE)
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        assert driver.limits_held is True
        server.refused.clear()
        advance(SETTLE)
        assert server.registers[MAX_DISCHARGE] == 1100


def test_a_failed_read_after_the_release_does_not_cost_the_measurements():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(SETTLE, reads=False)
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


# Who may write, and when

@pytest.mark.parametrize('changes', [{}, {0x4004: 5}, {0x4004: 6}, {0x4004: 3}, {0x4069: 0}, {MODE: 3}])
def test_reading_never_repeats_a_limit_the_device_has_not_taken(changes):
    with controlled(solar=0, house=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers.update({MAX_DISCHARGE: 1100, **changes})
        server.writes.clear()
        for _ in range(3):
            advance(SETTLE)
        assert not server.writes
        # The next command does, after its checks.
        if changes:
            with pytest.raises((ModbusError, DeviceReadError)):
                driver.apply(HOLD, {})
        else:
            driver.apply(HOLD, {})
        assert server.writes == ([] if changes else [(MAX_DISCHARGE, 0)])


def test_the_return_is_repeated_although_a_measurement_fails():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        # Acknowledged, but not taken.
        driver.release({})
        server.registers[MAX_DISCHARGE] = 0
        server.errors[0x40A0] = 4
        for _ in range(SETTLE // MAX_AGE + 2):
            advance(MAX_AGE, reads=False)
            with pytest.raises(ModbusError):
                driver.read({}, NOW)
        assert settings(server) == USERS and driver.read_diagnostics['failure']['address'] == 0x40A0


def test_a_block_that_gets_no_answer_does_not_stop_the_comparison_of_the_settings():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        read = driver.client.read

        def silent(address, count, **options):
            if address != 0x40A0:
                return read(address, count, **options)
            # What the client does without an answer: it opens a new connection and tries again.
            driver.client.close()
            read(0x8F00, 1)
            driver.client.close()
            raise TimeoutError
        with patch.object(driver.client, 'read', side_effect=silent):
            advance(SETTLE + 1, reads=False)
            with pytest.raises(TimeoutError):
                driver.read({}, NOW)
        assert driver.limits_held is False


def test_without_a_connection_a_reading_tries_only_once():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(MAX_AGE + 1, reads=False)
        driver.client.close()
        with patch.object(driver.client, 'read', side_effect=ModbusError('No connection')) as asked:
            with pytest.raises(ModbusError, match='No connection') as failure:
                driver.read({}, NOW)
        assert asked.call_count == 1 and failure.value.reason != 'invalid_response'


@pytest.mark.parametrize('changes', [{0x4004: 3}, {0x4069: 0}, {MAX_CHARGE: 500}])
def test_reading_never_repeats_the_mode_of_a_charge(changes):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.registers.update({MODE: SELF_USE, **changes})
        server.writes.clear()
        for _ in range(3):
            advance(SETTLE)
        assert not server.writes


def test_a_release_that_has_failed_does_not_start_the_charge_again():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.frozen = {SLOT: 0x7F14}
        server.refused[MODE] = 'lost'
        with pytest.raises(ModbusError):
            driver.release({})
        server.refused.clear()
        server.writes.clear()
        for _ in range(3):
            advance(SETTLE)
        assert not server.writes
        driver.release({})
        assert settings(server) == USERS


@pytest.mark.parametrize('command', [CHARGE, HOLD, BatteryCommand('limits', 10000, 1000)])
@pytest.mark.parametrize('held,kept', UNUSABLE)
def test_with_unreadable_marks_the_limits_of_the_device_count_as_the_users(command, held, kept):
    with controlled({MAX_CHARGE: 300, MAX_DISCHARGE: 300}, solar=0) as (driver, server, _):
        driver.limits_held, driver.held_settings = held, kept
        assert reason(lambda: driver.release({})) == 'battery_limits_invalid' and not server.writes
        driver.apply(command, {})
        assert server.registers[MAX_CHARGE] == 300 and server.registers[MAX_DISCHARGE] <= 300
        driver.release({})
        assert settings(server) == {**USERS, MAX_CHARGE: 300, MAX_DISCHARGE: 300}


def test_a_limit_the_user_has_changed_just_before_the_first_command_is_the_one_given_back():
    with controlled(solar=0) as (driver, server, advance):
        driver.power_limits({})
        server.registers[MAX_DISCHARGE] = 200
        advance(5, reads=False)
        driver.apply(BatteryCommand('limits', 10000, 4000), {})
        assert server.registers[MAX_DISCHARGE] == 200
        driver.apply(HOLD, {})
        driver.release({})
        assert server.registers[MAX_DISCHARGE] == 200


def test_a_limit_of_this_plugin_from_before_is_the_users_when_it_comes_back():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 10000, 1000), {})
        for _ in range(SETTLE // 60 + 1):
            driver.apply(HOLD, {})
            advance(60)
        server.registers[MAX_DISCHARGE] = 100
        driver.release({})
        assert server.registers[MAX_DISCHARGE] == 100


@pytest.mark.parametrize('mode,expected', [(3, 'forcible_foreign'), (BY_SLOTS, 'storage_mode')])
def test_the_mode_is_read_again_before_a_limit_is_changed(mode, expected):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.registers[MODE] = mode
        server.writes.clear()
        advance(5, reads=False)
        assert reason(lambda: driver.apply(BatteryCommand('limits', 1000, 1000), {})) == expected
        assert not server.writes


@pytest.mark.parametrize('state', [3, 5])
@pytest.mark.parametrize('command', [CHARGE, HOLD])
def test_a_device_whose_state_is_unknown_gets_no_command(command, state):
    with controlled({0x4004: state}, solar=0) as (driver, server, _):
        server.stale = {0x4000: 1, 0x4004: 9}
        for _ in range(2):
            with pytest.raises(DeviceReadError):
                driver.apply(command, {})
        assert not server.writes


@pytest.mark.parametrize('before', [[], [HOLD]])
def test_a_charge_the_device_has_no_settings_for_only_blocks_discharging(before):
    with controlled(solar=0) as (driver, server, _):
        server.errors[0x3604] = 65
        for command in before:
            driver.apply(command, {})
        server.writes.clear()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and not driver.grid_charge_available
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0


def test_settings_the_device_does_not_have_are_not_written_after_a_restart_either():
    with controlled(solar=0) as (driver, server, _):
        server.errors[0x3604], server.refused = 65, dict.fromkeys((BEGIN, END, SLOT, DISCHARGE_SLOTS, CHARGE_SLOTS), 65)
        driver.apply(HOLD, {})
        again = restarted(driver)
        again.apply(HOLD, {})
        assert settings(server) == {**USERS, MAX_DISCHARGE: 0}
        again.release({})
        assert settings(server) == USERS
        again.close()


@pytest.mark.parametrize('restart', [False, True])
def test_settings_that_are_refused_for_once_do_not_replace_what_a_charge_has_to_give_back(restart):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver, kept = restarted(driver) if restart else driver, dict(driver.held_settings)
        server.errors[0x3604] = 65
        advance(MAX_AGE + 1, by=driver)
        with pytest.raises(DeviceReadError):
            driver.release({})
        server.errors.clear()
        assert driver.held_settings == kept
        driver.release({})
        assert server.battery == -500 and settings(server) == USERS
        driver.close()


def test_settings_for_a_charge_that_are_refused_later_do_not_stop_the_limits():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(SETTLE)
        assert driver.limits_held is False
        server.errors[0x3604] = 65
        advance(MAX_AGE + 1)
        driver.apply(HOLD, {})
        assert server.battery == 0


def test_limits_that_cannot_be_read_for_long_are_reported_also_during_the_control():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[0x3644] = 4
        for _ in range(UNREAD_S // 60 + 2):
            advance(60)
        (notice,) = driver.telemetry_status
        assert notice['details']['reason'] == 'settings_unconfirmed' and driver.read({}, NOW).soc == 50
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        server.errors.clear()
        advance(60)
        driver.apply(HOLD, {})
        assert driver.telemetry_status == []


def test_starts_whose_answer_is_lost_count_for_the_day_as_well():
    with controlled(solar=0) as (driver, server, advance):
        server.refused[MODE] = 'lost'
        modes_sent = []
        driver.write_listener = lambda setting, value: setting == 'operating_mode' and modes_sent.append(value)
        for _ in range(plugin.STARTS_PER_DAY + 3):
            with pytest.raises((ModbusError, GridChargeUnavailable)):
                driver.apply(CHARGE, {})
            advance(SETTLE // REPEATS + 10)
        # The transport may have sent each of them twice.
        assert 2 * modes_sent.count(BY_SLOTS) <= plugin.STARTS_PER_DAY + 1 and not driver.grid_charge_available


def test_repetitions_of_the_mode_for_a_charge_count_for_the_day_as_well():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.STARTS_PER_DAY - 1):
            for command in (CHARGE, HOLD):
                driver.apply(command, {})
            advance(5)
        driver.apply(CHARGE, {})
        server.frozen = {MODE: SELF_USE}
        advance(SETTLE)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.writes.count((MODE, BY_SLOTS)) == plugin.STARTS_PER_DAY
        assert not driver.grid_charge_available


def test_repetitions_of_a_limit_do_not_count_for_the_mode():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.frozen = {MAX_DISCHARGE: 1100}
        for _ in range(REPEATS + 1):
            advance(SETTLE)
            driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        server.frozen[MODE] = BY_SLOTS
        for _ in range(2):
            driver.apply(HOLD, {})
            advance(5)


@pytest.mark.parametrize('command,battery', [(HOLD, 0), (BatteryCommand('grid_charge', 50), 0),
                                             (BatteryCommand('grid_charge', 1000), 1000), (CHARGE, 4000)])
def test_a_charge_is_ended_or_lowered_whatever_the_state_but_not_raised(command, battery):
    with controlled(solar=0, house=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.registers[0x4004] = 5
        advance(1)
        with pytest.raises(DeviceReadError):
            driver.apply(command, {})
        assert server.battery == battery
        with pytest.raises(DeviceReadError):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert server.battery == battery


@pytest.mark.parametrize('register', [END, SLOT, CHARGE_SLOTS])
def test_the_mode_for_a_charge_is_only_set_once_the_device_shows_the_slot(register):
    with controlled(solar=0) as (driver, server, advance):
        # Acknowledged, but not taken: the slot would be that of the user.
        server.frozen, kept = {register: USERS[register]}, server.registers[register]
        for _ in range(3):
            driver.apply(CHARGE, {})
            server.registers[register] = kept
            advance(10)
        assert server.registers[MODE] == SELF_USE and server.registers[MAX_DISCHARGE] == 0 and server.battery == 0
        server.frozen = {}
        for _ in range(SETTLE // 60 + 1):
            driver.apply(CHARGE, {})
            advance(60)
        assert server.registers[MODE] == BY_SLOTS and server.battery == 4000


def test_more_power_waits_until_the_charge_runs():
    with controlled(solar=0) as (driver, server, advance):
        server.lag = 100
        advance(1)
        for power in (2000, 4000):
            driver.apply(BatteryCommand('grid_charge', power), {})
        assert [word & 255 for register, word in server.writes if register == SLOT] == [20]
        for _ in range(3):
            advance(60)
            driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_charge_whose_slot_is_never_shown_is_given_up():
    with controlled(solar=0) as (driver, server, advance):
        server.frozen = {END: USERS[END]}
        with pytest.raises(GridChargeUnavailable):
            for _ in range(plugin.START_S // 60 + 1):
                driver.apply(CHARGE, {})
                advance(60)
        assert settings(server) == {**USERS, MAX_DISCHARGE: 0} and not driver.grid_charge_available


def test_a_prolongation_that_gets_lost_is_made_up_for():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for second in range(0, 1800, 10):
            server.refused = {END: 'lost'} if 600 <= second < 660 else {}
            try:
                driver.apply(CHARGE, {})
            except ModbusError:
                assert server.refused
            advance(10)
            assert server.battery == 4000


def test_a_limit_the_user_sets_after_the_release_is_the_one_the_next_control_gives_back():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        for _ in range(SETTLE // 60 + 1):
            advance(60)
        driver.release({})
        server.registers[MAX_DISCHARGE] = 300
        advance(5)
        driver.apply(HOLD, {})
        assert server.registers[MAX_DISCHARGE] == 0
        driver.release({})
        assert server.registers[MAX_DISCHARGE] == 300


# Several storages, a car, and parts that fail for a while

PARTS = [{plugin.VOLTAGE: 0}, {plugin.SOC: 0xFFFF}, *({plugin.STATE: state} for state in plugin.NOT_READY)]
BLOCKS = [0x8F00, 0x8F03, plugin.BATTERY[0], plugin.POWERS[0], plugin.MODES[0]]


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
                assert limit * driver.connection.rated / 1000 == pytest.approx(watts, abs=50)


def test_what_a_device_has_never_told_and_refuses_does_not_only_pause_the_control():
    with controlled(solar=0) as (driver, server, _):
        server.errors[plugin.BATTERY[0]] = 2
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert not pauses_control(failure.value)


@pytest.mark.parametrize('load,writes', [
    (lambda cycle: (1100, 0), 6), (lambda cycle: (250 + 20 * cycle, 0), 6), (lambda cycle: (5000, 0), 6),
    (lambda cycle: (300, 1100), 6), (lambda cycle: (500, 6000), 6), (lambda cycle: (500, 500 + 20 * cycle), 30)])
def test_two_equal_storages_leave_no_more_to_the_grid_than_without_control(tmp_path, load, writes):
    with storage_group(tmp_path, saj, plugin, grid_charge_supported=True) as site:
        site.app.set_armed(True)
        grid = [site.step(*load(cycle)) for cycle in range(240)]
        # First it finds out whether to charge or to discharge.
        assert site.app.armed and max(map(abs, grid[4:])) <= 40
        assert sum(len(server.writes) for server in site.servers) <= writes


@pytest.mark.parametrize('storages', [1, 2])
@pytest.mark.parametrize('unsteady', [0, 1])
def test_a_car_that_the_battery_supports_goes_on_charging(tmp_path, unsteady, storages):
    with storage_group(tmp_path, saj, plugin, storages, grid_charge_supported=True) as site:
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


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
@pytest.mark.parametrize('before,registers,expected', [
    (CHARGE, {}, 'battery_limits_invalid'), (HOLD, {}, 'battery_limits_invalid'),
    (CHARGE, {MODE: BY_SLOTS, CHARGE_SLOTS: 65}, 'storage_mode')])
def test_what_a_charge_or_a_block_leaves_is_not_the_users_without_the_mark(before, registers, expected, command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(before, {})
        # E.g. the device has another address now.
        driver = restarted(driver)
        driver.limits_held, driver.held_settings = False, {}
        server.registers.update(registers)
        server.writes.clear()
        advance(60, by=driver)
        assert reason(lambda: driver.apply(command, {})) == expected
        driver.release({})
        assert not server.writes and driver.limits_held is False
        driver.close()


@pytest.mark.parametrize('seed', range(12))
def test_whatever_happens_the_battery_obeys_and_everything_is_given_back(seed):
    """Random commands, releases and restarts; late, empty, lost and refused answers; a display that stands still.

    The battery is full, empty or cold at times, and parts of the device fail.
    """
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
                # Nothing but a refusal or a battery that does not follow may switch control off.
                assert pauses_control(error) or server.refused or error.reason == 'readback_mismatch', error
                return False
        for _ in range(60):
            percent, charge, discharge = chance.choice(
                [(50, 400, 400)] * 7 + [(100, 0, 400), (10, 400, 0), (50, 0, 400)])
            server.registers.update({0x406F: percent * 100, 0xA037: charge, 0xA036: discharge})
            server.lag = chance.choice((0, 0, 8, 60, 300))
            command = chance.choice(commands)
            step = (lambda: driver.apply(command, {})) if command else lambda: driver.release({})
            # Without a mark, slots that are empty twice count as those of a user without any.
            blocks = (0x3604, 0x3644, 0x4000, 0x4069, 0x40A0, 0x8F00, 0x8F03)
            empty = chance.choice([blocks, *((block,) for block in blocks)])
            times = chance.choice((1, 2, 9)) if driver.limits_held else 1
            server.stale = dict.fromkeys(empty, times) if chance.random() < .2 else {}
            server.refused = ({chance.choice((MAX_CHARGE, MAX_DISCHARGE, BEGIN, END, SLOT, CHARGE_SLOTS, MODE)):
                               chance.choice(('lost', 'landed', 65))} if chance.random() < .3 else {})
            if chance.random() < .2:
                # Maybe for many commands.
                register = chance.choice((MODE, SLOT, CHARGE_SLOTS, MAX_CHARGE, MAX_DISCHARGE))
                server.frozen = {register: server.shown(register)} if chance.random() < .5 else {}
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
            attempt(lambda: advance(chance.choice((1, 5, 20, 90, 200)), by=driver))
            if attempt(step):
                if command is None:
                    # Released means that the house gets its power from the battery.
                    assert server.battery == (-4000 if discharge else 0)
                elif command.mode == 'grid_charge':
                    # More power than at first follows once the charge runs.
                    if 0 < server.battery < command.charge_w:
                        attempt(step)
                    # Until the slot is shown the battery keeps its charge, or goes on with a former one.
                    assert server.battery == (command.charge_w if charge else 0) or (
                        0 <= server.battery < command.charge_w and (server.lag > plugin.CONFIRM_S or server.frozen))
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


@pytest.mark.parametrize('seed', range(12))
def test_whatever_is_changed_beside_its_power_a_charge_of_this_plugin_ends(seed):
    """Random charges, blocks and restarts and a late display, while something changes what a charge needs."""
    chance = Random(seed)
    with controlled(solar=0, house=1000) as (driver, server, advance):
        for _ in range(12):
            server.lag = chance.choice((0, 0, 60, 300))
            with suppress(OSError):
                driver.apply(chance.choice((CHARGE, CHARGE, BatteryCommand('grid_charge', 6000), HOLD)), {})
            if chance.random() < .3:
                driver = restarted(driver)
            if chance.random() < .2:
                other_slot = server.registers[CHARGE_SLOTS] ^ 2
                server.registers.update(chance.choice([
                    {OUTSIDE: 0}, {DISCHARGE_SLOTS: 1}, {END: 0x1700}, {CHARGE_SLOTS: other_slot}]))
            with suppress(OSError):
                advance(chance.choice((1, 60, 200, 400)), by=driver)
        server.lag = 0
        for _ in range(40):
            with suppress(OSError):
                driver.release({})
            with suppress(OSError):
                advance(30, by=driver)
        assert server.registers[MODE] == SELF_USE and not server.registers[CHARGE_SLOTS] & 64
        assert driver.limits_held is False
        driver.close()
