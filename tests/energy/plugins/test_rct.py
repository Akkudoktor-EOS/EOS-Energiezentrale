"""RCT Power Storage: measurements, current limits and grid charging over a local emulator."""
from contextlib import contextmanager
from datetime import timedelta
from random import Random
from unittest.mock import DEFAULT, Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import rct as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_charge, kept_settings, rct_tcp
from custom_components.eos_energiezentrale.energy.plugins._transport.rct_tcp import RctError, U8
from custom_components.eos_energiezentrale.energy.plugins.rct import (
    CHARGE_CURRENT, DISCHARGE_CURRENT, EXTERNAL, GRID_POWER, NETWORK, SETPOINT, STRATEGY,
)
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.rct import CONTROL, rct
from helpers.storage_group import storage_group

FREE, HOLD = BatteryCommand('limits', 8000, 9000), BatteryCommand('block_discharge', 8000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
BLOCKED = [(DISCHARGE_CURRENT, .5)]
STARTED = [(SETPOINT, -3999.75), (GRID_POWER, 1), (STRATEGY, EXTERNAL)]
STOPPED = [(SETPOINT, 0), (STRATEGY, 4), (GRID_POWER, 0)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with rct(*args, **{**CONTROL, **options}) as (driver, server):
        def advance(seconds):
            now[0] += seconds
            server.tick(seconds)
            driver.read({}, NOW)

        def clock():
            # Never twice the same, as in a real one: what was read before is older.
            now[0] += 1e-6
            return now[0]
        with patch.object(plugin, 'monotonic', clock), patch.object(kept_settings, 'monotonic', clock), \
                patch.object(kept_charge, 'monotonic', clock):
            driver.read({}, NOW)
            yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def released(server, driver):
    server.writes.clear()
    driver.release({})
    return list(server.writes)


def release_fails(driver, reason):
    with pytest.raises(RctError) as failure:
        driver.release({})
    assert failure.value.reason == reason


def given_back(driver, advance):
    """Release and let time pass until the device has shown its own settings; returns the seconds."""
    seconds = 0
    while driver.limits_held:
        try:
            driver.release({})
        except RctError as error:
            assert brief_device_failure(error)
        advance(5)
        seconds += 5
        assert seconds < 3600
    return seconds


def orders(driver, order):
    """One cycle of control: a command, or the return that control asks for again when it fails."""
    try:
        driver.apply(order, {}) if order else driver.release({})
    except (RctError, GridChargeUnavailable):
        pass


def charged(server):
    """Power up to which the battery may be charged from the grid (W)."""
    values = server.values
    return min(-values[SETPOINT], values[CHARGE_CURRENT] * values[plugin.VOLTAGE]) \
        if values[STRATEGY] == EXTERNAL and values[GRID_POWER] else 0


def fails(driver, command, reason):
    with pytest.raises(RctError) as failure:
        driver.apply(command, {})
    assert failure.value.reason == reason


def restarted(driver):
    """What a new driver knows of the device after a restart of Home Assistant."""
    held, remembered, port = driver.limits_held, dict(driver.held_settings), driver.client.port
    driver.client.close()
    driver.__init__(None, {'host': '127.0.0.1', 'port': port, **CONTROL})
    driver.limits_held, driver.held_settings = held, remembered
    driver.read({}, NOW)


# Reading

@pytest.mark.parametrize('solar,house,external,battery,grid', [
    (3000, 500, 0, 2500, 0), (0, 1700, 0, -1700, 0), (14000, 500, 0, 10000, -3500), (0, 12000, 0, -10000, 2000),
    (0, 1700, 1000, -1700, -1000)])
def test_every_power_keeps_its_canonical_sign(solar, house, external, battery, grid):
    with rct({plugin.EXTERNAL_POWER: external}, solar=solar, house=house) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge - value.discharge, value.power_supply.mode) == (50, battery, 'grid')
        assert watts(value) == {'solar': solar, 'inverter_ac': solar - battery, 'grid': grid, 'house_total': house}
        assert value.soc_sample == value.charge_sample == NOW and not driver._source_problems and not server.writes


def test_without_the_common_meter_only_the_values_of_the_inverter_are_offered():
    with rct(grid_meter_enabled=False) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 3000, 'inverter_ac': 500}


def test_a_storage_without_pv_inputs_is_not_asked_for_them():
    with rct(solar=0, family='AC') as (driver, server):
        assert watts(driver.read({}, NOW))['solar'] == 0 and not set(plugin.PV) & set(server.requests)
        assert driver.nameplate().hybrid is False


@pytest.mark.parametrize('item,missing', [
    (plugin.PV[1], {'solar'}), (plugin.BATTERY, {'battery_charge', 'battery_discharge'}),
    (plugin.GRID, {'inverter_ac', 'grid'}), (plugin.LOAD, {'inverter_ac', 'house_total'}),
    (plugin.EXTERNAL_POWER, {'house_total'})])
@pytest.mark.parametrize('answer', [None, 1e9])
def test_a_value_the_device_does_not_give_is_missing_and_named(item, missing, answer):
    with rct({item: answer}) as (driver, server):
        server.values[plugin.EXTERNAL_POWER] = 0
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, found in reported.items() if found is None} == missing == set(driver._source_problems)


@pytest.mark.parametrize('values,mode', [
    ({}, 'grid'), ({plugin.ISLAND: 2}, 'grid'), ({plugin.ISLAND: 1}, 'backup'), ({plugin.STATE: 11}, 'backup'),
    ({plugin.STATE: 9}, 'grid'), ({plugin.STATE: 11, plugin.ISLAND: None}, 'backup'),
    ({plugin.STATE: None, plugin.ISLAND: 1}, 'backup')])
def test_the_inverter_tells_backup_operation(values, mode):
    with rct(values) as (driver, _):
        assert driver.read({}, NOW).power_supply.mode == mode


def test_the_last_grid_state_the_device_told_goes_on_until_it_tells_another():
    with controlled({plugin.STATE: 2}) as (driver, server, advance):
        # Standby and the check before a start tell nothing about the grid.
        for state, expected in ((2, None), (13, 'grid'), (6, 'grid'), (0, 'grid'), (11, 'backup'), (5, 'backup'),
                                (13, 'grid')):
            server.shown[plugin.STATE] = state
            supply = driver.read({}, NOW).power_supply
            assert (supply and supply.mode) == expected and (supply is None or supply.sample == NOW)
        # Identified again after an interruption.
        server.shown[plugin.STATE] = 2
        server.disconnect()
        advance(plugin.IDENTITY_RECHECK_S)
        assert driver.read({}, NOW).power_supply.mode == 'grid'


@pytest.mark.parametrize('item', [plugin.STATE, plugin.ISLAND])
def test_a_grid_state_the_device_stops_telling_grows_old(item):
    with rct() as (driver, server):
        driver.read({}, NOW)
        server.shown[item] = None
        supply = driver.read({}, NOW + timedelta(seconds=30)).power_supply
        assert supply.mode == 'grid' and supply.sample == NOW
    with rct({item: None}) as (driver, _):
        assert driver.read({}, NOW).power_supply is None


def test_backup_of_one_inverter_in_a_group_pauses_at_once_through_the_whole_way():
    with controlled() as (one, server, _), rct() as (two, _), temporary_project_directory() as directory:
        site = DeviceSite(None, [
            {'id': f'inverter{number}', 'name': f'Inverter {number}', 'kind': 'battery', 'plugin': 'rct',
             'capacity_wh': 10000, 'charge_w': 8000, 'discharge_w': 9000,
             'parameters': {'host': '127.0.0.1', 'port': driver.client.port, **CONTROL}}
            for number, driver in enumerate((one, two))])
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = site
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        assert site.read({}, NOW).power_supply.mode == 'grid'
        app.tick(NOW, 1)
        paused = [app.backup_paused]
        server.shown[plugin.STATE] = 11
        app.tick(NOW, 2)
        assert [*paused, app.backup_paused] == [False, True]
        site.close()


@contextmanager
def regulated():
    """The whole control with one storage; ``paused(state, seconds)`` reads it in this state after that time."""
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # The whole way of the reading: through the group and the check of its values.
        config.battery = DeviceSite(None, [{
            'id': 'one', 'name': 'Storage', 'kind': 'battery', 'plugin': 'rct', 'capacity_wh': 10000, 'charge_w': 8000,
            'discharge_w': 9000, 'parameters': {'host': '127.0.0.1', 'port': driver.client.port, **CONTROL}}])
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        now, ticks = [NOW], [0]

        def paused(state, seconds=10):
            now[0], ticks[0] = now[0] + timedelta(seconds=seconds), ticks[0] + 1
            ha.states.return_value = ControllerCase.states(when=now[0])
            server.shown[plugin.STATE] = state
            app.tick(now[0], ticks[0])
            return app.backup_paused
        try:
            yield paused, config.battery.batteries[0][1], server
        finally:
            config.battery.close()


def test_only_backup_pauses_the_control_not_standby():
    with regulated() as (paused, _, _):
        assert [paused(state) for state in (2, 13, 2, 6, 9, 11, 5, 13)] == [False] * 5 + [True, True, False]


def test_backup_pauses_the_control_although_a_measurement_fails():
    with regulated() as (paused, driver, server):
        assert not paused(13)
        server.shown[plugin.SOC] = None
        assert paused(11)
        assert [row['code'] for row in driver.telemetry_status] == ['plugin_read_failed']
        server.shown[plugin.SOC] = .5
        assert not paused(13)
        # On the grid a reading that fails is bridged as before, and what tells nothing is no new report.
        server.shown[plugin.SOC] = None
        assert not paused(13)
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW + timedelta(hours=1))


def test_standby_keeps_a_grid_report_alive_but_does_not_bring_an_expired_one_back():
    with rct() as (driver, server):
        def sample(state, seconds):
            server.shown[plugin.STATE] = state
            driver.read({}, NOW + timedelta(seconds=seconds))
            return driver.supply.mode, (driver.supply.sample - NOW).total_seconds()
        assert sample(13, 0) == ('grid', 0)
        # A whole night in standby, with a short gap.
        assert [sample(state, seconds) for state, seconds in ((6, 60), (2, 170), (0, 180))] == [
            ('grid', 60), ('grid', 170), ('grid', 180)]
        # After a longer one nobody knows what has happened meanwhile.
        assert sample(6, 300) == ('grid', 180) and sample(6, 310) == ('grid', 180)
        assert sample(9, 320) == ('grid', 320)
        # Checks and the way into another state tell nothing at all.
        for state in (1, 3, 4, 5, 7, 8, 10, 12, 99):
            assert sample(state, 330) == ('grid', 320)
        # Nor does standby without an answer to the flag for backup.
        server.shown[plugin.ISLAND] = None
        assert sample(6, 330) == ('grid', 320)
        server.shown[plugin.ISLAND] = 0
        assert sample(11, 340) == ('backup', 340) and sample(6, 350) == ('backup', 350)


@pytest.mark.parametrize('values', [{plugin.SOC: None}, {plugin.SOC: 0, plugin.VOLTAGE: 0}])
def test_an_empty_answer_is_a_brief_failure_and_no_measurement(values):
    with rct(values) as (driver, _), pytest.raises(DeviceReadError) as failure:
        driver.read({}, NOW)
    assert brief_device_failure(failure.value)


def test_a_single_zero_is_asked_again():
    with rct() as (driver, server):
        server.empty.update({plugin.SOC: 1, plugin.BATTERIES: 1})
        assert driver.read({}, NOW).soc == 50


# Setup

@pytest.mark.parametrize('values,family', [
    ({}, 'inverter'), ({plugin.BATTERIES: 0}, 'DC'), ({plugin.BATTERIES: 2}, 'DC'), ({plugin.NETWORK: 1}, 'DC'),
    ({plugin.NETWORK: 2}, 'DC')])
def test_an_inverter_without_exactly_one_battery_of_its_own_is_refused(values, family):
    with rct(values, family=family) as (driver, _):
        with pytest.raises(RctError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and driver.read_diagnostics['failure']['reason']


def test_the_device_is_identified_again_only_on_a_new_connection_and_after_a_while():
    with controlled() as (driver, server, advance):
        advance(10**4)
        for wait, asked in ((5, 1), (5, 2), (5, 2), (5, 2), (plugin.IDENTITY_RECHECK_S, 3)):
            server.disconnect()
            advance(wait)
            assert server.requests.count(plugin.SERIAL) == asked


@pytest.mark.parametrize('solar,grid_meter', [(0, True), (3000, None)])
def test_the_nameplate_names_the_kind_of_storage_and_closes_the_connection(solar, grid_meter):
    with rct(solar=solar, house=12000 if grid_meter else 500) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(hybrid=True, grid_meter=grid_meter)
        assert not driver.client.connected and not server.writes


def test_the_driver_asks_the_port_of_the_maker_and_only_reads_by_default():
    driver = BATTERY_DRIVERS['rct'](None, {'host': '192.0.2.10'})
    assert driver.client.port == 8899 and driver.device_key == 'rct:192.0.2.10:8899'
    assert driver.features.charge_limit is driver.features.discharge_limit is driver.features.grid_charge is False
    assert driver.power_limits({}) is None
    with rct() as (driver, server):
        with pytest.raises(UnsupportedFeature):
            driver.apply(FREE, {})
        driver.release({})
        assert not server.requests


@pytest.mark.parametrize('key,value', [
    ('battery_max_charge_w', None), ('battery_max_discharge_w', None), ('battery_max_discharge_w', ''),
    ('battery_max_charge_w', 499), ('battery_max_discharge_w', 20001), ('port', 0), ('port', 1.5), ('host', 'a b')])
def test_control_needs_powers_the_user_has_entered(key, value):
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['rct'](None, {'host': '192.0.2.10', **CONTROL, key: value})
    assert failure.value.parameter == key


def test_the_powers_entered_by_the_user_are_the_limits_of_the_battery():
    assert BATTERY_DRIVERS['rct'](None, {'host': '192.0.2.10', **CONTROL}).power_limits({}) == (8000, 9000)


# Control

def test_full_power_leaves_an_untouched_inverter_alone():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        assert released(server, driver) == []


@pytest.mark.parametrize('command,item,current,battery', [
    (HOLD, DISCHARGE_CURRENT, .5, -200), (BatteryCommand('limits', 8000, 1500), DISCHARGE_CURRENT, 3.7, -1480),
    (BatteryCommand('limits', 100, 9000), CHARGE_CURRENT, .5, -3000)])
def test_limits_become_currents_and_the_operating_mode_stays(command, item, current, battery):
    with controlled(solar=0, house=3000) as (driver, server, _):
        # Only what changes.
        assert sent(server, driver, command) == [(item, pytest.approx(current))]
        assert server.battery == pytest.approx(battery) and server.values[STRATEGY] == 4 and driver.limits_held is True


def test_a_limit_is_never_above_the_own_one_of_the_device():
    with controlled({CHARGE_CURRENT: 10}) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 7000, 0), {})
        assert server.writes == [(DISCHARGE_CURRENT, .5)] and server.values[CHARGE_CURRENT] == 10


def test_small_changes_and_a_wandering_voltage_are_not_written_but_a_block_is():
    with controlled() as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 8000, 2000), {})
        for wish, voltage in ((2050, 400), (1950, 405), (2090, 395), (2000, 402)) * 5:
            server.shown[plugin.VOLTAGE] = voltage
            advance(5)
            assert sent(server, driver, BatteryCommand('limits', 8000, wish)) == []
        assert sent(server, driver, BatteryCommand('limits', 8000, 2200)) == [(DISCHARGE_CURRENT, pytest.approx(5.4))]
        assert sent(server, driver, BatteryCommand('limits', 8000, 300)) == [(DISCHARGE_CURRENT, pytest.approx(.7))]
        assert sent(server, driver, HOLD) == [(DISCHARGE_CURRENT, .5)]


def test_other_settings_of_the_user_are_given_back_exactly():
    own = {CHARGE_CURRENT: 23.456, DISCHARGE_CURRENT: 17.1}
    with controlled(own) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        assert dict(driver.held_settings) == {
            'max_charge_current': 23456, 'max_discharge_current': 17100, 'operating_mode': 4, 'power_setpoint': 0,
            'grid_charging': 0, 'device': driver.device}
        restarted(driver)
        driver.release({})
        assert server.values[CHARGE_CURRENT] == CHARGE_CURRENT.kind.unpack(CHARGE_CURRENT.kind.pack(23.456))
        assert server.values[DISCHARGE_CURRENT] == pytest.approx(17.1)


def test_a_limit_beyond_what_this_plugin_writes_is_given_back_as_its_greatest_one():
    with controlled({DISCHARGE_CURRENT: 101}) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.release({})
        assert server.values[DISCHARGE_CURRENT] == 100


@pytest.mark.parametrize('before', [FREE, HOLD])
def test_another_control_that_began_since_the_last_look_is_left_alone(before):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(before, {})
        advance(5)
        server.write(SETPOINT, -9000)
        server.write(STRATEGY, EXTERNAL)
        server.writes.clear()
        for command in (CHARGE, FREE, HOLD):
            fails(driver, command, 'forcible_foreign')
        assert not server.writes


def test_a_battery_driven_by_another_control_is_not_commanded():
    with controlled({STRATEGY: EXTERNAL}) as (driver, server, _):
        for command in (HOLD, CHARGE, FREE):
            fails(driver, command, 'forcible_foreign')
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('command,power', [(HOLD, -3000), (BatteryCommand('limits', 0, 9000), 3000)])
def test_limits_without_effect_are_sent_once_more_and_then_reported(command, power):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        expected = sent(server, driver, command)
        restarted(driver)
        # What is in effect after a restart is not known.
        assert set(sent(server, driver, command)) >= set(expected)
        server.forced, repeated = power, []
        advance(1)
        for second in range(0, kept_settings.EFFECT_S, 5):
            repeated += [second] * bool(items := sent(server, driver, command))
            assert not items or set(items) >= set(expected)
            advance(5)
        assert repeated == [kept_settings.REPEAT_S]
        fails(driver, command, 'readback_mismatch')
        server.forced = None
        advance(5)
        assert sent(server, driver, command) == []


def test_a_brief_excess_is_no_failure():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        for second in range(0, 600, 5):
            server.forced = -450 if second % 60 else -3000
            advance(5)
            assert sent(server, driver, HOLD) == []


def test_a_new_limit_right_after_the_release_stays():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        driver.apply(HOLD, {})
        for _ in range(3):
            advance(plugin.SETTLE_S)
            assert sent(server, driver, HOLD) == [] and server.battery == -200 and driver.limits_held is True


def test_a_charge_right_after_the_release_goes_on():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        driver.apply(CHARGE, {})
        for _ in range(3):
            advance(plugin.SETTLE_S)
            assert sent(server, driver, CHARGE) == [] and server.battery == 3999.75


def test_full_power_after_the_release_does_not_take_the_battery_over_again():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        # The device falls back to the block.
        server.values[DISCHARGE_CURRENT] = server.shown[DISCHARGE_CURRENT] = .5
        driver.apply(FREE, {})
        for _ in range(2):
            advance(plugin.SETTLE_S)
        assert server.battery == -3000 and driver.limits_held is False


def test_a_power_beyond_the_limits_is_forgotten_with_the_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -5000
        for _ in range(2):
            advance(kept_settings.EFFECT_S)
        fails(driver, HOLD, 'readback_mismatch')
        driver.release({})
        driver.apply(FREE, {})


def test_after_the_release_the_former_limits_are_no_longer_expected():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        for item in plugin.LIMITS:
            server.write(item, 50)
        server.forced = -15000
        # Neither before nor after the end of the release is confirmed.
        for _ in range(6):
            advance(kept_settings.EFFECT_S)
            assert sent(server, driver, FREE) == []
        assert driver.limits_held is False


def test_after_a_restart_of_the_inverter_the_limits_are_sent_again():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.disconnect()
        advance(5)
        assert sent(server, driver, HOLD) == []
        server.restart()
        advance(5)
        assert sent(server, driver, HOLD) == [(DISCHARGE_CURRENT, .5)] and server.battery == -200


def test_an_inverter_that_restarts_again_and_again_gets_its_limits_every_time():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(6):
            driver.apply(HOLD, {})
            assert server.values[DISCHARGE_CURRENT] == .5
            advance(plugin.SETTLE_S + 60)
            driver.apply(HOLD, {})
            server.restart()
            advance(60)


def test_a_raise_the_device_swallows_is_sent_with_every_command_until_it_works():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        for limit in (HOLD, BatteryCommand('limits', 8000, 2000)):
            driver.apply(limit, {})
            advance(5)
            server.swallow[DISCHARGE_CURRENT] = 6 * 3
            for wish in (BatteryCommand('limits', 8000, 4000), FREE) * 3:
                server.writes.clear()
                fails(driver, wish, 'readback_mismatch')
                assert len(server.writes) == 3
                advance(5)
            driver.apply(FREE, {})
            assert server.battery == -3000


@pytest.mark.parametrize('held', [False, None])
@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
@pytest.mark.parametrize('own', [{DISCHARGE_CURRENT: .5}, {DISCHARGE_CURRENT: 1}, {CHARGE_CURRENT: 0}])
def test_a_block_nobody_remembers_is_neither_lifted_nor_taken_for_the_one_of_the_user(own, command, held):
    with controlled(own, solar=0, house=3000) as (driver, server, advance):
        driver.limits_held = held
        for _ in range(2):
            fails(driver, command, 'battery_limits_invalid')
        assert not server.writes and driver.limits_held is held and not driver.held_settings
        # The user sets it at the device.
        server.write(next(iter(own)), 25)
        server.writes.clear()
        advance(plugin.RctSettings.MAX_AGE_S)
        driver.apply(command, {})
        given_back(driver, advance)
        assert server.battery == -3000 and server.values[CHARGE_CURRENT] == server.values[DISCHARGE_CURRENT] == 25


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_after_a_new_address_nothing_of_the_former_control_becomes_a_value_of_the_user(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        restarted(driver)
        driver.limits_held, driver.held_settings = False, {}
        server.writes.clear()
        for wish in (FREE, HOLD, CHARGE):
            fails(driver, wish, 'battery_limits_invalid')
        driver.release({})
        assert not server.writes and not driver.held_settings


def test_a_block_that_came_since_the_last_look_does_not_end_unreadable_marks():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(FREE, {})
        driver.limits_held = None
        server.write(DISCHARGE_CURRENT, .5)
        fails(driver, FREE, 'battery_limits_invalid')
        assert driver.limits_held is None


@pytest.mark.parametrize('reconnect', [False, True])
def test_a_block_another_control_leaves_later_is_found_after_a_release_or_a_reconnect(reconnect):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(FREE if reconnect else HOLD, {})
        given_back(driver, advance)
        server.write(DISCHARGE_CURRENT, .5)
        if reconnect:
            server.disconnect()
        advance(plugin.RctSettings.MAX_AGE_S)
        fails(driver, FREE, 'battery_limits_invalid')


def test_a_block_another_control_leaves_beside_a_limit_does_not_become_the_value_of_the_user():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 2000, 9000), {})
        advance(plugin.SETTLE_S)
        server.write(DISCHARGE_CURRENT, .5)
        advance(60)
        given_back(driver, advance)
        assert server.values == server.stored


def test_an_untouched_inverter_is_looked_at_for_a_block_once_a_minute():
    with controlled() as (driver, server, advance):
        for _ in range(60):
            driver.apply(FREE, {})
            advance(10)
        assert 10 <= server.requests.count(DISCHARGE_CURRENT) <= 11 and not server.writes


def test_a_limit_the_device_does_not_lower_is_a_failure_but_the_discharge_is_blocked():
    with controlled() as (driver, server, _):
        server.swallow[CHARGE_CURRENT] = 3
        fails(driver, BatteryCommand('limits', 1000, 0), 'readback_mismatch')
        assert server.values[DISCHARGE_CURRENT] == .5


@pytest.mark.parametrize('command', [FREE, None])
@pytest.mark.parametrize('restart', [False, True])
def test_a_command_confirmed_only_by_what_the_device_showed_before_is_sent_again(restart, command):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        if restart:
            restarted(driver)
        # The device still shows full power from before and swallows the command to go back to it.
        server.shown[DISCHARGE_CURRENT] = 25
        server.pending.append((server.clock + 30, DISCHARGE_CURRENT, .5))
        server.swallow[DISCHARGE_CURRENT] = 1
        driver.apply(command, {}) if command else driver.release({})
        assert server.battery == -200
        for _ in range(0, plugin.SETTLE_S, 5):
            advance(5)
            driver.apply(command, {}) if command else driver.release({})
        assert server.battery == -3000


def test_the_mark_stays_while_another_control_drives_the_battery():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        restarted(driver)
        driver.release({})
        server.write(SETPOINT, -2000)
        server.write(STRATEGY, EXTERNAL)
        server.writes.clear()
        for _ in range(3):
            advance(plugin.SETTLE_S)
        assert driver.limits_held is True and server.values[STRATEGY] == EXTERNAL and not server.writes
        server.write(STRATEGY, 4)
        advance(plugin.RctSettings.MAX_AGE_S)
        assert driver.limits_held is False


def test_a_limit_that_falls_back_to_the_one_of_the_user_is_written_again():
    with controlled(solar=0, house=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.values[DISCHARGE_CURRENT] = server.shown[DISCHARGE_CURRENT] = 25
        advance(plugin.SETTLE_S)
        assert sent(server, driver, HOLD) == [(DISCHARGE_CURRENT, .5)]


def test_a_release_is_confirmed_although_a_measurement_fails():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.shown[plugin.SOC] = None
        for _ in range(plugin.SETTLE_S // 60 + 1):
            with pytest.raises(DeviceReadError):
                advance(60)
        assert driver.limits_held is False


def test_later_only_the_serial_number_tells_the_device_so_that_a_release_does_not_fail_for_its_battery():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.shown[plugin.BATTERIES] = 0
        driver.release({})
        assert server.values == server.stored


def test_settings_that_cannot_be_read_after_the_release_are_reported():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.silent[CHARGE_CURRENT] = 10**6
        with patch.object(kept_settings, 'report_plugin_read') as report:
            advance(plugin.SETTLE_S)
            advance(kept_settings.UNREAD_S - 5)
            assert not report.called
            # Half an hour after the first look without an answer.
            advance(5)
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed' and driver.limits_held is True
            server.silent.clear()
            advance(5)
            assert report.call_args.kwargs['error'] is None and driver.limits_held is False


@pytest.mark.parametrize('held', [
    {'max_discharge_current': 0}, {'max_discharge_current': 100001}, {'operating_mode': EXTERNAL},
    {'operating_mode': 77}, {'grid_charging': None}])
def test_remembered_settings_the_device_cannot_have_had_are_not_given_back(held):
    with controlled({DISCHARGE_CURRENT: .5}, solar=0, house=3000) as (driver, server, advance):
        driver.limits_held, driver.held_settings = True, {
            'max_charge_current': 12500, 'max_discharge_current': 25000, 'operating_mode': 4, 'power_setpoint': 0,
            'grid_charging': 0, **held}
        release_fails(driver, 'battery_limits_invalid')
        assert not server.writes and driver.limits_held is True
        # The next command takes what the device shows, but no block.
        fails(driver, FREE, 'battery_limits_invalid')
        assert driver.limits_held is True
        server.write(DISCHARGE_CURRENT, 22.5)
        driver.apply(FREE, {})
        given_back(driver, advance)
        assert (server.values[CHARGE_CURRENT], server.values[DISCHARGE_CURRENT]) == (25, 22.5)


def test_a_limit_somebody_else_changes_while_control_is_on_is_left_alone():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(DISCHARGE_CURRENT, 7)
        advance(plugin.SETTLE_S)
        server.writes.clear()
        fails(driver, HOLD, 'forcible_foreign')
        assert not server.writes
        # Control ends with that, and the value stays.
        given_back(driver, advance)
        assert server.values[DISCHARGE_CURRENT] == 7


def test_a_charging_power_the_device_swallowed_is_not_taken_for_another_control():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', 5000), {})
        driver.apply(CHARGE, {})
        # Shown late, and the way back to it is swallowed.
        server.shown[SETPOINT] = -4999.75
        server.pending.append((server.clock + 5, SETPOINT, -3999.75))
        server.swallow[SETPOINT] = 1
        driver.apply(BatteryCommand('grid_charge', 5000), {})
        advance(5)
        assert server.battery == 3999.75
        assert sent(server, driver, BatteryCommand('grid_charge', 5000)) == [(SETPOINT, -4999.75)]
        assert server.battery == 4999.75


def test_a_lost_answer_is_followed_by_sending_the_limit_again():
    with controlled() as (driver, server, advance):
        server.lost = DISCHARGE_CURRENT
        server.shown[DISCHARGE_CURRENT] = 25
        server.delay = 10
        with pytest.raises(RctError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        server.lost, server.delay = None, 0
        # It has arrived, but was never confirmed.
        advance(10)
        assert sent(server, driver, HOLD) == [(DISCHARGE_CURRENT, .5)] and sent(server, driver, HOLD) == []


def test_without_a_battery_voltage_nothing_is_limited():
    with controlled() as (driver, server, advance):
        server.shown[plugin.VOLTAGE] = 0
        advance(5)
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes


# Release

def test_the_release_gives_back_everything_and_a_second_one_does_nothing():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        assert released(server, driver) == [(DISCHARGE_CURRENT, 25)] and server.values == server.stored
        # The mark stays until the device has shown its own settings for long enough; until then nothing is asked.
        server.requests.clear()
        for _ in range(3):
            assert driver.limits_held is True and released(server, driver) == []
        assert not server.requests and sent(server, driver, FREE) == []
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False and not driver.held_settings
        assert released(server, driver) == [] and sent(server, driver, FREE) == []


def test_a_new_command_after_the_release_keeps_the_settings_of_the_user():
    with controlled({DISCHARGE_CURRENT: 17}) as (driver, server, advance):
        for command in (HOLD, CHARGE):
            driver.apply(command, {})
            driver.release({})
            advance(5)
            driver.apply(command, {})
            advance(plugin.SETTLE_S)
            driver.apply(command, {})
            assert driver.limits_held is True and driver.held_settings['max_discharge_current'] == 17000
            given_back(driver, advance)
            assert server.values == server.stored


def test_a_limit_the_user_sets_after_the_release_is_theirs():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.write(DISCHARGE_CURRENT, 12)
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False and server.values[DISCHARGE_CURRENT] == 12


def test_a_charge_another_control_begins_after_the_release_is_left_alone():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.release({})
        server.write(SETPOINT, -9000)
        server.write(STRATEGY, EXTERNAL)
        for _ in range(3):
            advance(plugin.SETTLE_S)
        assert server.values[SETPOINT] == -9000 and server.values[STRATEGY] == EXTERNAL
        server.write(STRATEGY, 4)
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False and server.values == {**server.stored, SETPOINT: -9000}


def test_a_release_the_device_never_shows_is_repeated_three_times_and_then_only_reported():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        write = server.write

        def fall_back(item, value):
            write(item, value)
            server.pending.append((server.clock + 30, item, .5))
        server.write = fall_back
        server.values[DISCHARGE_CURRENT] = server.shown[DISCHARGE_CURRENT] = .5
        server.writes.clear()
        with patch.object(kept_settings, 'report_plugin_read') as report:
            for writes in (1, 2, 3):
                assert not report.called or report.call_args.kwargs['error'] is None
                advance(plugin.SETTLE_S)
                assert server.writes.count((DISCHARGE_CURRENT, 25)) == writes
            for _ in range(0, 6 * 3600, 60):
                driver.release({})
                advance(60)
            # The user may have set the value meanwhile, so it is not written for ever.
            assert server.writes.count((DISCHARGE_CURRENT, 25)) == 3
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed' and driver.limits_held is True
            server.write = write
            server.write(DISCHARGE_CURRENT, 25)
            advance(plugin.SETTLE_S)
            assert report.call_args.kwargs['error'] is None and driver.limits_held is False


@pytest.mark.parametrize('lost', [False, True])
def test_a_look_that_fails_does_not_end_the_measurements(lost):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        if lost:
            server.broken = CHARGE_CURRENT
        else:
            server.silent[CHARGE_CURRENT] = 2
        connect = Mock(wraps=rct_tcp.socket.create_connection, side_effect=[ConnectionRefusedError, *[DEFAULT] * 9])
        with patch.object(rct_tcp.socket, 'create_connection', connect):
            advance(plugin.SETTLE_S)
        assert driver.limits_held is True and driver.read_diagnostics['failure'] is None
        advance(5)
        assert driver.limits_held is False


def test_after_a_restart_the_limits_are_given_back_whatever_the_device_shows():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        restarted(driver)
        server.shown.update({CHARGE_CURRENT: 25, DISCHARGE_CURRENT: 25})
        assert released(server, driver) == [(DISCHARGE_CURRENT, 25), (CHARGE_CURRENT, 25)]


def test_without_the_remembered_values_the_limits_shown_are_not_taken_for_those_of_the_user():
    with controlled({CHARGE_CURRENT: 7, DISCHARGE_CURRENT: .5}) as (driver, server, _):
        driver.limits_held = None
        # They may be those of the user as well.
        release_fails(driver, 'battery_limits_invalid')
        assert not server.writes and driver.limits_held is None
        # For a command what it shows counts, but no block.
        fails(driver, FREE, 'battery_limits_invalid')
        assert not server.writes and driver.limits_held is None


@pytest.mark.parametrize('held', [True, None])
def test_a_release_without_remembered_values_and_powers_writes_nothing(held):
    with rct() as (driver, server):
        driver.limits_held = held
        release_fails(driver, 'battery_limits_invalid')
        assert not server.writes and driver.limits_held is held


@pytest.mark.parametrize('delay', [0, 8, 60, 300])
@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_values_that_show_late_are_never_taken_for_those_of_the_user(command, delay):
    with controlled(solar=0) as (driver, server, advance):
        server.delay = delay
        for step in range(100):
            # Released half of the time, as by a user who switches control off and on again.
            try:
                driver.apply(command, {}) if step // 4 % 2 else driver.release({})
            except (RctError, GridChargeUnavailable) as error:
                assert isinstance(error, GridChargeUnavailable) or brief_device_failure(error)
            assert driver.held_settings.get('max_discharge_current', 25000) == 25000
            assert driver.held_settings.get('operating_mode', 4) == 4
            advance(5)
        given_back(driver, advance)
        assert server.values == server.stored == server.shown


def test_a_limit_that_shows_only_after_the_release_is_not_taken_for_the_one_of_the_user():
    with controlled() as (driver, server, advance):
        server.delay = 30
        with pytest.raises(RctError):
            driver.apply(HOLD, {})
        advance(10)
        driver.release({})
        advance(21)
        assert server.shown[DISCHARGE_CURRENT] == .5
        server.delay = 0
        driver.apply(HOLD, {})
        assert driver.held_settings['max_discharge_current'] == 25000


@pytest.mark.parametrize('item', [CHARGE_CURRENT, DISCHARGE_CURRENT])
def test_a_swallowed_release_still_gives_back_the_rest_and_is_repeated(item):
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        server.swallow[item] = 3
        with pytest.raises(RctError):
            driver.release({})
        assert driver.limits_held is True
        assert {key for key in plugin.LIMITS if server.values[key] == .5} == {item}
        assert released(server, driver) == [(item, 25)] and server.values == server.stored


def test_a_setting_that_falls_back_during_the_release_is_written_again():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        write = server.write

        def fall_back(item, value):
            write(item, value)
            if item == DISCHARGE_CURRENT:
                server.values[CHARGE_CURRENT] = server.shown[CHARGE_CURRENT] = .5
        server.write = fall_back
        driver.release({})
        assert driver.limits_held is True and server.values == server.stored


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('command,item', [(HOLD, DISCHARGE_CURRENT), (CHARGE, STRATEGY)])
def test_a_release_is_not_confirmed_by_what_the_device_showed_before_the_command(command, item, restart):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(command, {})
        # The command was carried out, its end is not; the device still shows the state before both.
        server.pending.append((server.clock + 200, item, server.values[item]))
        server.shown[item] = server.stored[item]
        advance(5)
        if restart:
            restarted(driver)
        server.swallow[item] = 1
        given_back(driver, advance)
        assert server.battery == -3000 and server.values == server.stored


@pytest.mark.parametrize('seed', range(12))
def test_after_any_sequence_of_commands_and_faults_the_release_lets_the_battery_discharge(seed):
    random = Random(seed)
    own = random.choice([{}, {CHARGE_CURRENT: 12.5, DISCHARGE_CURRENT: 17.1}, {STRATEGY: 1, GRID_POWER: 1}])
    items = [CHARGE_CURRENT, DISCHARGE_CURRENT, SETPOINT, GRID_POWER, STRATEGY]
    with controlled(own, solar=0, house=3000) as (driver, server, advance):
        for _ in range(40):
            event = random.randrange(10)
            if event == 0:
                server.delay = random.choice([0, 3, 8, 60, 300])
            elif event == 1:
                server.swallow[random.choice(items)] = random.randrange(8)
            elif event == 2:
                server.lost = random.choice([None, *items])
            elif event == 3:
                server.disconnect() if random.random() < .5 else server.restart()
            elif event == 4:
                # Also in the middle of a charge. What is shown minutes later is believed then, so it has to be true.
                server.stuck = set()
                restarted(driver)
            elif event == 5:
                # Full, empty, cold, or as always; a value the device goes on showing as before.
                server.forced, server.shown[plugin.SOC] = random.choice([(None, .5), (0, .97), (0, .05), (0, .5)])
                server.stuck = {random.choice([None, None, *items])}
            command = random.choice([FREE, HOLD, CHARGE, BatteryCommand('grid_charge', random.randrange(1000, 8000)),
                                     BatteryCommand('limits', *random.sample(range(9000), 2))])
            for _ in range(random.randrange(1, 6)):
                running, order = charged(server), None if random.random() < .1 else command
                orders(driver, order)
                # Never more from the grid than asked for, whatever the device has taken of it.
                assert charged(server) <= max(running, order.charge_w if order and order.mode == 'grid_charge' else 0)
                advance(random.choice([2.6, 5, 11, 30, 120]))
        server.lost, server.stuck, server.forced = None, set(), None
        # Full power really frees the battery, and the release gives back what the user had.
        for _ in range(200):
            try:
                driver.apply(FREE, {})
            except (RctError, GridChargeUnavailable):
                pass
            advance(10)
        assert server.battery == -3000 and server.values[STRATEGY] == server.stored[STRATEGY]
        given_back(driver, advance)
        assert server.battery == -3000 and server.values == pytest.approx(server.stored)


# The dangerous places of the device

@pytest.mark.parametrize('item,value', [
    *((plugin.Item('com_service', 0x8FC89B10, U8), value) for value in (0, 5, 6, 11, 13, 18)),
    (plugin.Item('period', 0x9C8FE559), 0), (plugin.Item('soc_min', 0xCE266F0F), .5), (plugin.SOC_MAX, 1),
    (plugin.Item('grid_limit', 0xF2405AC6), 0), (plugin.Item('compensation', 0x85886E2E), 0),
    (plugin.Item('battery_to_grid', 0x54829753), 1000), (plugin.Item('power_reduction', 0xFE1AA500), 0),
    (plugin.NETWORK, 0), (CHARGE_CURRENT, 0), (DISCHARGE_CURRENT, .4), (CHARGE_CURRENT, 101), (SETPOINT, 1),
    (SETPOINT, -20001), (STRATEGY, 6), (GRID_POWER, 2), (DISCHARGE_CURRENT, float('nan'))])
def test_objects_and_values_that_can_do_harm_are_never_written(item, value):
    with controlled() as (driver, server, _):
        with pytest.raises(ValueError):
            driver.command(item, value)
        assert not server.writes


# Charging from the grid

def test_a_grid_charge_starts_follows_and_ends():
    with controlled(solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == STARTED and server.battery == 3999.75
        for _ in range(60):
            advance(10)
            assert sent(server, driver, CHARGE) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4099)) == []
        # The import limit may ask for less: that counts at once.
        assert sent(server, driver, BatteryCommand('grid_charge', 3990)) == [(SETPOINT, -3989.75)]
        assert sent(server, driver, BatteryCommand('grid_charge', 5000)) == [(SETPOINT, -4999.75)]
        assert sent(server, driver, HOLD) == [*STOPPED, BLOCKED[0]] and server.battery == -200
        advance(plugin.SETTLE_S)
        advance(5)
        assert sent(server, driver, HOLD) == [] and kept_charge.CHARGE not in driver.held_settings


def test_the_end_of_a_second_charge_is_repeated_until_it_shows():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        server.swallow[STRATEGY] = 3
        with pytest.raises(RctError):
            driver.apply(HOLD, {})
        driver.apply(HOLD, {})
        assert server.values[STRATEGY] == 4 and server.battery == -200


def test_a_charge_right_after_another_one_remembers_what_the_user_had_set():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        # The device falls back to what the charge had set.
        server.values[GRID_POWER] = server.shown[GRID_POWER] = 1
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        assert server.values[GRID_POWER] == 0


def test_the_release_ends_a_grid_charge_and_gives_back_the_settings_of_the_user():
    with controlled({STRATEGY: 1, GRID_POWER: 1}, solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        assert (STRATEGY, 1) in released(server, driver) and server.values == server.stored


@pytest.mark.parametrize('mode', ['grid_charge', 'block_discharge'])
def test_a_charge_below_the_smallest_step_holds_instead(mode):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand(mode, 99, 9000), {})
        assert server.values[DISCHARGE_CURRENT] == .5 and server.values[STRATEGY] == 4


@pytest.mark.parametrize('values,options', [
    ({}, {'grid_charge_supported': False}), ({plugin.STATE: 6}, {}), ({plugin.STATE: 2}, {}),
    ({plugin.STATE: None}, {}), ({plugin.BATTERY_STATUS: 8}, {})])
def test_a_grid_charge_that_is_not_allowed_or_cannot_work_writes_nothing(values, options):
    with controlled(values, **options) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not server.writes and driver.limits_held is False
        assert driver.grid_charge_available is (values.get(plugin.STATE, 13) is None or plugin.BATTERY_STATUS in values)


@pytest.mark.parametrize('command,expected', [
    (HOLD, [*STOPPED, *BLOCKED]), (CHARGE, [*STARTED[:2], (CHARGE_CURRENT, 25), STARTED[2]])])
def test_a_charge_from_before_a_restart_is_ended_first_unless_it_shall_go_on(command, expected):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        restarted(driver)
        assert sent(server, driver, command) == expected and driver.held_settings.get('operating_mode', 4) == 4
        restarted(driver)
        # What the device shows after a restart is no proof that a charge has ended.
        assert STOPPED[0] in (released(server, driver) if command is CHARGE else server.writes)
        given_back(driver, advance)
        assert server.values == server.stored


@pytest.mark.parametrize('item,value', STARTED)
def test_a_step_the_device_swallows_ends_the_attempt_but_not_control(item, value):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 9000), {})
        server.swallow[item] = 3
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.battery == -500 and not driver.grid_charge_available
        # The limit from before has been lifted for the charge.
        driver.apply(HOLD, {})
        assert server.battery == -200 and server.values[STRATEGY] == 4 and server.values[CHARGE_CURRENT] == 25
        advance(plugin.RETRY_S)
        assert driver.grid_charge_available


@pytest.mark.parametrize('item', [SETPOINT, STRATEGY, GRID_POWER])
def test_an_end_the_device_swallows_is_repeated_until_it_works(item):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.swallow[item] = 6
        for _ in range(2):
            with pytest.raises(RctError) as failure:
                driver.release({})
            assert brief_device_failure(failure.value) and driver.held_settings['operating_mode'] == 4
        driver.release({})
        assert server.values == server.stored


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_another_control_is_noticed_at_once_while_the_end_of_a_charge_is_awaited(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        advance(5)
        server.write(SETPOINT, -9000)
        server.write(STRATEGY, EXTERNAL)
        server.writes.clear()
        fails(driver, command, 'forcible_foreign')
        assert not server.writes
        # Nor does the release touch what the other control has set; the mark stays until that has ended.
        release_fails(driver, 'forcible_foreign')
        assert not server.writes and server.values[STRATEGY] == EXTERNAL and driver.limits_held is True
        server.write(STRATEGY, 4)
        given_back(driver, advance)
        assert (DISCHARGE_CURRENT, 25) in server.writes


@pytest.mark.parametrize('order', [HOLD, None])
@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('item', [SETPOINT, GRID_POWER, STRATEGY])
def test_what_a_failed_start_has_left_in_the_device_is_taken_back(item, restart, order):
    with controlled(solar=0) as (driver, server, advance):
        # The device takes it, but the connection breaks and it goes on showing the value from before.
        server.delay, server.lost = 300, item
        with pytest.raises((OSError, GridChargeUnavailable)):
            driver.apply(CHARGE, {})
        server.lost = None
        if restart:
            restarted(driver)
        for _ in range(0, 3 * plugin.SETTLE_S, 10):
            orders(driver, order)
            advance(10)
        assert {key: server.values[key] for key in plugin.OF_A_CHARGE} == {SETPOINT: 0, GRID_POWER: 0, STRATEGY: 4}
        assert kept_charge.CHARGE not in driver.held_settings


def test_a_mode_that_falls_back_to_external_soon_after_is_corrected_and_later_reported():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        server.write(STRATEGY, EXTERNAL)
        assert sent(server, driver, HOLD) == [(STRATEGY, 4)]
        for wait in (plugin.SETTLE_S, 5):
            advance(wait)
        server.write(STRATEGY, EXTERNAL)
        fails(driver, HOLD, 'forcible_foreign')


@pytest.mark.parametrize('item', [SETPOINT, GRID_POWER, STRATEGY])
def test_a_connection_lost_while_starting_or_ending_is_followed_by_the_rest(item):
    with controlled(solar=0) as (driver, server, _):
        for action, battery in ((lambda: driver.apply(CHARGE, {}), 3999.75), (lambda: driver.release({}), -500)):
            server.lost = item
            with patch.object(rct_tcp.socket, 'create_connection', side_effect=ConnectionRefusedError):
                with pytest.raises(ConnectionRefusedError) as failure:
                    action()
                assert brief_device_failure(failure.value) and driver.limits_held is True
            server.lost = None
            action()
            assert server.battery == battery
        assert server.values == server.stored


def test_a_change_of_the_charge_whose_connection_breaks_is_sent_again():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.lost = SETPOINT
        with patch.object(rct_tcp.socket, 'create_connection', side_effect=ConnectionRefusedError):
            with pytest.raises(ConnectionRefusedError):
                driver.apply(BatteryCommand('grid_charge', 5000), {})
        server.lost = None
        driver.apply(BatteryCommand('grid_charge', 5000), {})
        assert server.battery == driver.charging - .25 == 4999.75


def test_a_charge_without_effect_is_given_up_and_tried_again_ever_less_often():
    with controlled(solar=0) as (driver, server, advance):
        for attempt in range(plugin.ATTEMPTS):
            driver.apply(CHARGE, {})
            server.forced = 0
            advance(1)
            assert sent(server, driver, CHARGE) == []
            advance(plugin.START_S)
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert server.writes == STOPPED
            driver.apply(HOLD, {})
            advance(plugin.RETRY_S)
            assert driver.grid_charge_available is (attempt < plugin.ATTEMPTS - 1)
        # An empty battery in standby does not charge, one that is awake later does.
        advance(kept_settings.LATE_S)
        server.forced = None
        driver.apply(CHARGE, {})
        assert server.battery == 3999.75


def test_a_charge_that_works_again_clears_the_failed_attempts():
    with controlled(solar=0) as (driver, _, advance):
        driver.failures = plugin.ATTEMPTS - 1
        driver.apply(CHARGE, {})
        advance(5)
        assert driver.failures == 0


@pytest.mark.parametrize('power,soc,highest', [(1500, .5, .97), (0, .93, .97), (0, .76, .8)])
def test_a_cold_or_nearly_full_battery_may_take_less(power, soc, highest):
    with controlled({plugin.SOC: soc, plugin.SOC_MAX: highest}, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = power
        for _ in range(100):
            advance(10)
            assert sent(server, driver, CHARGE) == []
        assert server.requests.count(plugin.SOC_MAX) <= 6


def test_a_battery_that_takes_far_more_than_commanded_is_stopped():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 8000
        advance(1)
        advance(kept_settings.EFFECT_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.values[STRATEGY] == 4


def test_a_charge_ends_when_the_inverter_leaves_the_state_in_which_it_works():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.values[plugin.STATE] = server.shown[plugin.STATE] = 6
        advance(5)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.writes[-3:] == STOPPED


def test_a_charge_ended_at_the_device_is_not_started_again_at_once():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.write(STRATEGY, 0)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not driver.grid_charge_available
        # Until then another control is still named as such.
        server.write(STRATEGY, EXTERNAL)
        server.write(SETPOINT, -9000)
        fails(driver, CHARGE, 'forcible_foreign')


@pytest.mark.parametrize('command', [CHARGE, HOLD])
def test_another_control_that_takes_over_a_charge_is_reported_and_left_alone(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.write(SETPOINT, -9000)
        fails(driver, command, 'forcible_foreign')
        server.writes.clear()
        release_fails(driver, 'forcible_foreign')
        assert not server.writes and server.values[STRATEGY] == EXTERNAL and server.values[SETPOINT] == -9000


# One place knows what was asked for, what of it is proven and since when: for commands, release and restart.

def lost_memory(driver, held=True):
    """A restart after which only the mark is left of what was remembered."""
    restarted(driver)
    driver.limits_held, driver.held_settings = held, {}


@pytest.mark.parametrize('held', [None, True])
def test_a_charge_nobody_remembers_is_neither_ended_nor_called_foreign(held):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        lost_memory(driver, held)
        server.writes.clear()
        for command in (HOLD, CHARGE):
            fails(driver, command, 'battery_limits_invalid')
        release_fails(driver, 'battery_limits_invalid')
        assert not server.writes and driver.limits_held is held


def test_the_release_leaves_a_charge_alone_that_another_control_runs_by_now():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.write(SETPOINT, -9000)
        server.writes.clear()
        release_fails(driver, 'forcible_foreign')
        restarted(driver)
        release_fails(driver, 'forcible_foreign')
        assert not server.writes and driver.limits_held is True


def test_unreadable_marks_end_when_nothing_limits_the_battery():
    with controlled({CHARGE_CURRENT: 25, DISCHARGE_CURRENT: 25}) as (driver, server, _):
        driver.limits_held = None
        assert released(server, driver) == [] and driver.limits_held is False


def test_unreadable_marks_stay_while_another_control_drives_the_battery():
    with controlled({STRATEGY: EXTERNAL}) as (driver, server, _):
        driver.limits_held = None
        release_fails(driver, 'battery_limits_invalid')
        assert not server.writes and driver.limits_held is None


@pytest.mark.parametrize('item', [NETWORK, None])
def test_a_network_of_devices_stays_known_over_empty_answers(item):
    with rct({plugin.NETWORK: 1}, **CONTROL) as (driver, server):
        with pytest.raises(RctError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'
        if item:
            server.silent[NETWORK] = 100
        else:
            server.empty[NETWORK] = 1
        for call in (lambda: driver.read({}, NOW), lambda: driver.apply(HOLD, {})):
            with pytest.raises(RctError) as failure:
                call()
            assert failure.value.reason == 'device_identity' and not server.writes


def test_without_an_answer_about_a_network_the_device_is_read_but_not_commanded():
    with rct({plugin.NETWORK: None}, **CONTROL) as (driver, server):
        assert driver.read({}, NOW).soc == 50
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        driver.limits_held = True
        with pytest.raises(DeviceReadError):
            driver.release({})
        assert not server.writes and driver.limits_held is True


def test_a_reduction_without_effect_is_reported_also_while_the_commands_go_on_changing():
    with controlled(solar=0, house=6000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 8000, 7000), {})
        write = server.write

        def pretend(item, value):
            # Shown for a moment, but the device goes on with the former value.
            before = server.values[item]
            write(item, value)
            if item == DISCHARGE_CURRENT:
                server.values[item] = before
                server.pending.append((server.clock + 5, item, before))
        server.write = pretend
        seconds = 0
        with pytest.raises(RctError) as failure:
            for step in range(500):
                driver.apply(BatteryCommand('limits', 8000, 4000 - step % 7 * 400), {})
                advance(11)
                seconds += 11
        assert failure.value.reason == 'readback_mismatch' and seconds <= kept_settings.EFFECT_S + 22


@pytest.mark.parametrize('command', [HOLD, None])
def test_a_permission_to_charge_from_the_grid_that_was_not_taken_back_is_found(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # The device still shows the state before the charge and swallows the end of the permission.
        server.shown[GRID_POWER] = 0
        server.pending.append((server.clock + 60, GRID_POWER, 1))
        server.swallow[GRID_POWER] = 1
        driver.apply(command, {}) if command else driver.release({})
        assert server.values[GRID_POWER] == 1
        for _ in range(3):
            advance(plugin.SETTLE_S)
            driver.apply(command, {}) if command else driver.release({})
        assert server.values[GRID_POWER] == 0


@pytest.mark.parametrize('before,state', [(HOLD, 6), (CHARGE, 6), (CHARGE, None)])
def test_a_charge_is_neither_started_nor_raised_by_an_old_state(before, state):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(before, {})
        server.writes.clear()
        server.shown[plugin.STATE] = state
        with pytest.raises((GridChargeUnavailable, DeviceReadError)):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert (SETPOINT, -6000) not in server.writes


@pytest.mark.parametrize('field', plugin.FAULTS)
def test_a_device_with_an_error_takes_no_new_command_but_is_given_back(field):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.shown[field] = 1 << 31
        advance(5)
        server.writes.clear()
        for answers in ({}, {field: 1}):
            # An empty answer is no proof that the error is over, and none at all neither.
            server.empty.update(answers)
            for command in (FREE, CHARGE):
                with pytest.raises(RctError) as failure:
                    driver.apply(command, {})
                assert failure.value.reason == 'storage_fault' and pauses_control(failure.value)
        server.shown[field] = None
        fails(driver, FREE, 'storage_fault')
        driver.apply(HOLD, {})
        assert not server.writes and driver.charging is None
        given_back(driver, advance)
        assert server.values[DISCHARGE_CURRENT] == 25
        server.shown[field] = 0
        assert sent(server, driver, HOLD) == BLOCKED


def test_a_running_charge_is_not_raised_while_the_device_reports_an_error():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.shown[plugin.FAULTS[0]] = 1
        driver.apply(CHARGE, {})
        server.writes.clear()
        fails(driver, BatteryCommand('grid_charge', 6000), 'storage_fault')
        assert not server.writes


def test_the_errors_are_only_asked_for_before_something_is_sent():
    with controlled() as (driver, server, advance):
        for _ in range(5):
            driver.apply(HOLD, {})
            advance(11)
        # A zero counts only when it is given twice.
        assert server.requests.count(plugin.FAULTS[0]) == 2


def test_a_device_that_does_not_know_the_error_fields_is_controlled():
    with controlled(dict.fromkeys(plugin.FAULTS)) as (driver, server, _):
        assert sent(server, driver, HOLD) == BLOCKED


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
SLOW = pytest.mark.parametrize('before,command,start,rest', [
    (FREE, BatteryCommand('limits', 1000, 1000), 5000, 1000), (FREE, BatteryCommand('limits', 1000, 1000), -5000, 1000),
    (BatteryCommand('grid_charge', 5000), BatteryCommand('grid_charge', 1000), 5000, 1000),
    (BatteryCommand('grid_charge', 5000), BatteryCommand('limits', 1000, 1000), 5000, 1000)],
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
        with pytest.raises((RctError, GridChargeUnavailable)) as failure:
            for seconds in range(0, 900, 10):
                # Up and down by more than it falls.
                watts = 5000 - slow * seconds + (200 if seconds % 20 else -200)
                server.forced = watts if start > 0 else -watts
                advance(10)
                driver.apply(command, {})
        # Control goes on without a charge that the battery does not follow.
        assert isinstance(failure.value, GridChargeUnavailable) == (command.mode == 'grid_charge')
        assert command.mode == 'grid_charge' or failure.value.reason == 'readback_mismatch'
        assert seconds <= kept_settings.EFFECT_S + 20


@pytest.mark.parametrize('item', [plugin.BATTERY, plugin.VOLTAGE])
def test_a_missing_value_neither_clears_nor_confirms_an_excess(item):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(5)
        for step in range(20):
            server.silent[item] = 2 * (step % 2)
            advance(11)
            if step < 12:
                driver.apply(HOLD, {})
        fails(driver, HOLD, 'readback_mismatch')


@pytest.mark.parametrize('soc', [.5, .96])
def test_a_battery_that_discharges_despite_a_charge_is_noticed_also_when_nearly_full(soc):
    with controlled({plugin.SOC: soc}, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = -2000
        advance(5)
        advance(plugin.START_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.values[STRATEGY] == 4


def test_a_missing_upper_limit_of_the_state_of_charge_does_not_stop_the_check():
    with controlled({plugin.SOC_MAX: None}, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 0
        advance(5)
        advance(plugin.START_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})


def test_a_former_setpoint_that_shows_again_is_not_taken_for_another_control():
    with controlled({SETPOINT: -1234}, solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.values[SETPOINT] = server.shown[SETPOINT] = -1234
        driver.apply(CHARGE, {})
        assert server.battery == 3999.75


def test_a_grid_power_without_a_consumption_is_no_proof_of_a_meter_at_the_house_connection():
    with rct({plugin.LOAD: 0}, solar=0, house=12000) as (driver, _):
        assert driver.nameplate().grid_meter is None


@pytest.mark.parametrize('cycle', [2.6, 11])
def test_every_deadline_holds_with_the_cycles_of_a_real_home_assistant(cycle):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        for _ in range(int(600 / cycle)):
            driver.apply(CHARGE, {})
            advance(cycle)
        server.forced = 0
        seconds = 0
        with pytest.raises(GridChargeUnavailable):
            while True:
                driver.apply(CHARGE, {})
                advance(cycle)
                seconds += cycle
        assert plugin.START_S <= seconds <= plugin.START_S + 2 * cycle
        server.forced = None
        driver.apply(HOLD, {})
        driver.release({})
        waited = 0
        while driver.limits_held:
            advance(cycle)
            waited += cycle
        assert plugin.SETTLE_S <= waited <= plugin.SETTLE_S + 2 * cycle


def test_nothing_is_sent_again_after_the_release_while_something_else_drives_the_battery():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        write = server.write

        def pretend(item, value):
            # Shown for a moment, but the device goes on with the former value.
            before = server.values[item]
            write(item, value)
            if item == DISCHARGE_CURRENT:
                server.values[item] = before
                server.pending.append((server.clock + 5, item, before))
        server.write = pretend
        driver.release({})
        server.write = write
        server.write(SETPOINT, -9000)
        server.write(STRATEGY, EXTERNAL)
        server.writes.clear()
        for _ in range(4):
            advance(plugin.SETTLE_S)
        assert not server.writes and driver.limits_held is True
        # Its end is what the limits of the user have waited for.
        server.write(STRATEGY, 4)
        given_back(driver, advance)
        assert server.values[DISCHARGE_CURRENT] == 25


def test_a_charge_the_user_ends_at_the_device_just_before_the_settings_are_compared_does_not_start_again():
    with controlled(solar=0) as (driver, server, advance):
        # The mode of the user is an earlier value of this plugin by now.
        for command in (CHARGE, HOLD, CHARGE):
            driver.apply(command, {})
            advance(plugin.SETTLE_S - 5)
            driver.apply(command, {})
            if command is HOLD:
                advance(plugin.SETTLE_S)
        server.write(STRATEGY, 4)
        advance(5)
        server.writes.clear()
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert (STRATEGY, EXTERNAL) not in server.writes


@pytest.mark.parametrize('swallowed', [False, True])
def test_a_setting_given_up_after_the_release_stays_given_up_whenever_the_settings_are_compared(swallowed):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        write = server.write

        def pretend(item, value):
            # Shown for a moment, but the device goes on with the former value.
            before = server.values[item]
            write(item, value)
            if item == DISCHARGE_CURRENT:
                server.values[item] = before
                server.pending.append((server.clock + 5, item, before))
        server.write = pretend
        driver.release({})
        if swallowed:
            # From now on it does not even seem to take the value.
            server.write, server.swallow[DISCHARGE_CURRENT] = write, 1000
        for _ in range(plugin.ATTEMPTS + 3):
            advance(plugin.SETTLE_S)
        server.writes.clear()
        for _ in range(5):
            # Another setting may be due earlier.
            driver.compare_at = 0
            advance(5)
        assert not server.writes and driver.limits_held is True


def test_a_limit_another_control_has_changed_is_given_back_once_that_has_ended():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(DISCHARGE_CURRENT, 10)
        server.write(STRATEGY, EXTERNAL)
        advance(5)
        fails(driver, HOLD, 'forcible_foreign')
        server.write(STRATEGY, 4)
        # Control has ended with that; taken up again, the limit is written as always.
        assert released(server, driver) == [(DISCHARGE_CURRENT, 25)]
        assert (DISCHARGE_CURRENT, .5) in sent(server, driver, HOLD)


def test_a_senseless_state_of_charge_does_not_pass_for_a_full_battery():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 0
        # Far above 100 %.
        server.shown[plugin.SOC] = 7
        advance(5)
        advance(plugin.START_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})


# One check before every series of writes, a complete end of every charge, and nothing taken over without a proof.

REFUSED = {'side_effect': ConnectionRefusedError}


def interrupted(driver, server, item, command, swallowed=0):
    """The connection breaks for good while this object is written."""
    server.lost, server.swallow[item] = item, swallowed
    with patch.object(rct_tcp.socket, 'create_connection', **REFUSED):
        with pytest.raises(ConnectionRefusedError):
            driver.apply(command, {})
    server.lost, server.swallow = None, {}


@pytest.mark.parametrize('swallowed', [0, 1])
@pytest.mark.parametrize('item', [SETPOINT, STRATEGY, GRID_POWER])
@pytest.mark.parametrize('command', [HOLD, None])
def test_an_interrupted_end_of_a_charge_is_sent_completely(item, swallowed, command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        interrupted(driver, server, item, HOLD, swallowed)
        server.writes.clear()
        driver.apply(command, {}) if command else driver.release({})
        assert server.battery == (-200 if command else -500) and (STRATEGY, EXTERNAL) not in server.writes
        assert [server.values[item] for item in (SETPOINT, STRATEGY, GRID_POWER)] == [0, 4, 0]


@pytest.mark.parametrize('read_before', [True, False])
@pytest.mark.parametrize('end,battery_status', [
    (lambda server: server.write(STRATEGY, 4), 0), (lambda server: server.write(STRATEGY, 5), 0),
    (lambda server: server.restart(), 0), (lambda server: server.restart(), 8)])
def test_a_charge_that_ended_while_the_connection_was_away_is_not_started_again(end, battery_status, read_before):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.disconnect()
        end(server)
        chosen = server.values[STRATEGY]
        server.shown[plugin.BATTERY_STATUS] = battery_status
        server.writes.clear()
        if read_before:
            advance(5)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert (STRATEGY, EXTERNAL) not in server.writes and server.values[STRATEGY] == chosen
        assert server.battery == -500
        # Later all is checked as for any other charge.
        advance(plugin.RETRY_S)
        if battery_status:
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
        else:
            driver.apply(CHARGE, {})
        assert (server.battery > 0) == (not battery_status)
        given_back(driver, advance)
        assert server.values[STRATEGY] == chosen


def test_a_setpoint_left_by_an_earlier_charge_is_not_the_one_of_the_user():
    with controlled({SETPOINT: -3999.75}, solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('grid_charge', 5000), {})
        server.swallow[STRATEGY] = 3
        with pytest.raises(RctError):
            driver.apply(HOLD, {})
        assert server.values[SETPOINT] == 0 and server.battery <= 0


def test_after_a_restart_only_a_charge_with_the_mark_of_this_plugin_is_an_own_one():
    for setpoint, own in ((-9000, False), (-4000, False), (-3999.6, False), (-3999.75, True), (-1234.75, True),
                          (0, True)):
        with controlled(solar=0) as (driver, server, advance):
            driver.apply(CHARGE, {})
            server.write(SETPOINT, setpoint)
            restarted(driver)
            server.writes.clear()
            if own:
                driver.release({})
                assert server.values[STRATEGY] == 4
            else:
                for command in (HOLD, CHARGE):
                    fails(driver, command, 'forcible_foreign')
                release_fails(driver, 'forcible_foreign')
                assert not server.writes and server.values[STRATEGY] == EXTERNAL


def test_another_power_under_a_running_charge_is_noticed_with_the_next_command():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.write(SETPOINT, -1000)
        fails(driver, CHARGE, 'forcible_foreign')


@pytest.mark.parametrize('command,item,value', [
    (BatteryCommand('limits', 2000, 9000), CHARGE_CURRENT, 30), (CHARGE, STRATEGY, 1)])
def test_what_the_user_has_changed_during_a_restart_stays(command, item, value):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        server.write(item, value)
        restarted(driver)
        given_back(driver, advance)
        assert server.values == {**server.stored, item: value}


def test_a_charge_ended_with_another_mode_of_the_user_is_not_started_again():
    with controlled(solar=0) as (driver, server, advance):
        for _ in range(plugin.SETTLE_S // 60 + 1):
            driver.apply(CHARGE, {})
            advance(60)
        server.write(STRATEGY, 1)
        server.writes.clear()
        for _ in range(3):
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            advance(5)
            assert server.values[STRATEGY] == 1
        given_back(driver, advance)
        assert server.values == {**server.stored, STRATEGY: 1}


def test_a_charge_is_ended_although_the_voltage_for_the_limits_is_missing():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.silent[plugin.VOLTAGE] = 10**6
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert server.battery <= 0 and server.values[STRATEGY] == 4


def test_a_charge_that_fell_back_is_not_raised_again_without_the_check():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('grid_charge', 2000), {})
        driver.apply(CHARGE, {})
        server.values[SETPOINT] = server.shown[SETPOINT] = -1999.75
        server.shown[plugin.FAULTS[2]] = 1
        server.writes.clear()
        fails(driver, CHARGE, 'storage_fault')
        assert not server.writes


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_no_answer_and_one_empty_answer_do_not_end_a_fault_or_a_network(command):
    with controlled(solar=0) as (driver, server, _):
        server.shown[plugin.FAULTS[1]] = 1
        fails(driver, command, 'storage_fault')
        server.silent[plugin.FAULTS[1]], server.empty[plugin.FAULTS[1]] = 2, 1
        fails(driver, command, 'storage_fault')
        assert not server.writes
    with rct({NETWORK: 1}, **CONTROL) as (driver, server):
        for _ in range(2):
            with pytest.raises(RctError) as failure:
                driver.read({}, NOW)
            assert failure.value.reason == 'device_identity'
            server.silent[NETWORK], server.empty[NETWORK] = 2, 1


@pytest.mark.parametrize('command', [HOLD, CHARGE, BatteryCommand('limits', 3000, 3000)])
@pytest.mark.parametrize('values,error', [
    ({plugin.FAULTS[3]: 1}, RctError), ({plugin.SOC: None}, DeviceReadError), ({plugin.BATTERY: None}, DeviceReadError),
    ({plugin.STATE: 11}, DeviceReadError), ({plugin.ISLAND: 1}, DeviceReadError)])
def test_a_device_that_was_never_commanded_is_not_marked_nor_written_to_when_the_check_fails(command, values, error):
    with controlled(solar=0) as (driver, server, _):
        for item, value in values.items():
            (server.values if item == plugin.BATTERY else server.shown)[item] = value
        with pytest.raises(error):
            driver.apply(command, {})
        assert driver.limits_held is False
        driver.release({})
        assert not server.writes


@pytest.mark.parametrize('item', [SETPOINT, GRID_POWER, plugin.BATTERY_STATUS])
def test_a_charge_marks_the_device_only_after_everything_is_read(item):
    with controlled(solar=0) as (driver, server, _):
        server.shown[item] = None
        with pytest.raises(DeviceReadError):
            driver.apply(CHARGE, {})
        assert driver.limits_held is False and not server.writes


@pytest.mark.parametrize('item', [SETPOINT, STRATEGY, GRID_POWER, CHARGE_CURRENT])
def test_a_part_of_the_release_that_fails_does_not_keep_the_battery_from_discharging(item):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.apply(BatteryCommand('limits', 1000, 0) if item == CHARGE_CURRENT else CHARGE, {})
        server.swallow[item] = 10**6
        for _ in range(3):
            release_fails(driver, 'readback_mismatch')
            assert server.values[DISCHARGE_CURRENT] == 25 and driver.limits_held is True
        server.swallow.clear()
        driver.release({})
        assert server.values == server.stored


def test_a_network_that_answers_later_is_asked_again_on_the_same_connection():
    with rct(**CONTROL) as (driver, server):
        server.silent[NETWORK] = 4
        assert driver.read({}, NOW).soc == 50
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert not server.writes
        driver.apply(HOLD, {})
        assert server.writes == BLOCKED and driver.client.opened == 1


@pytest.mark.parametrize('metered', [True, False])
def test_a_generator_at_the_s0_input_counts_for_the_house_of_the_whole_site(metered):
    with rct({plugin.EXTERNAL_POWER: 1000}, solar=0, house=1700) as (driver, _):
        site = DeviceSite(None, [{
            'id': 'one', 'name': 'Storage', 'kind': 'battery', 'plugin': 'rct', 'capacity_wh': 10000, 'charge_w': 8000,
            'discharge_w': 9000, 'grid_source': metered,
            'parameters': {'host': '127.0.0.1', 'port': driver.client.port, 'grid_meter_enabled': metered}}])
        assert watts(site.read({}, NOW)).get('house_total') == (1700 if metered else None)
        site.close()


@pytest.mark.parametrize('remembered', [{'operating_mode': 4}, {'operating_mode': 1, 'max_charge_current': 25000}])
def test_a_charge_with_incomplete_remembered_values_starts_all_the_same(remembered):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(BatteryCommand('limits', 9000, 2000), {})
        restarted(driver)
        driver.held_settings = remembered
        driver.apply(CHARGE, {})
        assert server.battery == 3999.75
        given_back(driver, advance)
        assert server.values[STRATEGY] == 4 and server.values[GRID_POWER] == 0
        assert server.values[DISCHARGE_CURRENT] == 5


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_the_settings_are_only_given_back_to_the_device_they_are_from(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        server.writes.clear()
        serial, server.serial = server.serial, None
        with pytest.raises(DeviceReadError):
            driver.release({})
        server.serial = b'0065A4000002\0\0\0\0'
        release_fails(driver, 'device_identity')
        assert not server.writes and driver.limits_held is True
        server.serial = serial
        given_back(driver, advance)
        assert server.values == server.stored


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_device_that_took_over_the_address_is_controlled_from_scratch(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(command, {})
        # As it was delivered, with its own limits.
        server.values.update({SETPOINT: 0, STRATEGY: 4, GRID_POWER: 0})
        server.shown.update({SETPOINT: 0, STRATEGY: 4, GRID_POWER: 0})
        server.serial = b'0065A4000002\0\0\0\0'
        for item, value in {CHARGE_CURRENT: 20, DISCHARGE_CURRENT: 18}.items():
            server.values[item] = server.shown[item] = server.stored[item] = value
        server.disconnect()
        advance(plugin.IDENTITY_RECHECK_S)
        server.writes.clear()
        fails(driver, command, 'device_identity')
        release_fails(driver, 'device_identity')
        # A single answer may be garbled: only the second one some minutes later counts.
        assert not server.writes and driver.limits_held is True
        advance(plugin.SETTLE_S)
        driver.apply(command, {})
        assert server.battery == (-200 if command == HOLD else 3999.75)
        given_back(driver, advance)
        assert server.values == server.stored


@pytest.mark.parametrize('own,power', [(3, 1199.75), (25, 3999.75)])
def test_a_charge_from_the_grid_keeps_to_the_limit_of_the_user(own, power):
    with controlled({CHARGE_CURRENT: own}, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        assert server.values[SETPOINT] == -power
        server.writes.clear()
        for voltage in (401, 399, 402, 398, 400):
            server.values[plugin.VOLTAGE] = server.shown[plugin.VOLTAGE] = voltage
            advance(5)
            driver.apply(CHARGE, {})
        assert not server.writes


@pytest.mark.parametrize('ended', [False, True])
def test_a_mode_the_user_chooses_during_or_after_a_charge_is_the_one_given_back(ended):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        if ended:
            driver.apply(HOLD, {})
        advance(5)
        server.write(STRATEGY, 1)
        advance(5)
        for _ in range(3):
            try:
                driver.apply(CHARGE, {})
            except GridChargeUnavailable:
                pass
            advance(plugin.RETRY_S)
        given_back(driver, advance)
        assert server.values[STRATEGY] == 1


@pytest.mark.parametrize('power,battery,works', [(250, 0, False), (250, 250, True), (100, 0, False), (100, 95, True),
                                                 (300, 90, False), (4000, 95, False)])
def test_a_small_charge_without_effect_is_noticed_too(power, battery, works):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', power), {})
        server.forced = battery
        advance(5)
        advance(plugin.START_S)
        if works:
            driver.apply(BatteryCommand('grid_charge', power), {})
            assert server.values[STRATEGY] == EXTERNAL
        else:
            with pytest.raises(GridChargeUnavailable):
                driver.apply(BatteryCommand('grid_charge', power), {})


def test_a_release_another_control_holds_up_is_reported_and_leaves_its_settings():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.write(SETPOINT, -9000)
        server.write(STRATEGY, EXTERNAL)
        server.values[DISCHARGE_CURRENT] = server.shown[DISCHARGE_CURRENT] = .5
        server.writes.clear()
        with patch.object(kept_settings, 'report_plugin_read') as report:
            for _ in range(0, 1790, 5):
                advance(5)
            assert all(call.kwargs['error'] is None for call in report.call_args_list)
            for _ in range(0, 3600, 5):
                advance(5)
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed' and not server.writes
            server.write(STRATEGY, 4)
            given_back(driver, advance)
            assert report.call_args.kwargs['error'] is None and server.values[DISCHARGE_CURRENT] == 25


@pytest.mark.parametrize('item', [plugin.SOC, plugin.BATTERY])
def test_senseless_measurements_raise_nothing_but_let_a_charge_be_lowered_and_ended(item):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        (server.values if item == plugin.BATTERY else server.shown)[item] = None
        server.writes.clear()
        with pytest.raises(DeviceReadError):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert not server.writes
        # Less is sent although the command fails.
        with pytest.raises(DeviceReadError):
            driver.apply(BatteryCommand('grid_charge', 2000), {})
        assert server.writes == [(SETPOINT, -1999.75)]
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert server.values[STRATEGY] == 4


@pytest.mark.parametrize('change,error', [
    (lambda server: server.shown.update({plugin.FAULTS[0]: 1}), RctError),
    (lambda server: server.shown.update({plugin.BATTERY_STATUS: 8}), GridChargeUnavailable),
    (lambda server: server.shown.update({plugin.STATE: 6}), GridChargeUnavailable),
    (lambda server: server.shown.update({plugin.SOC: None}), DeviceReadError)])
def test_an_interrupted_start_is_only_finished_after_the_same_check(change, error):
    with controlled(solar=0) as (driver, server, _):
        interrupted(driver, server, GRID_POWER, CHARGE)
        change(server)
        server.writes.clear()
        with pytest.raises(error):
            driver.apply(CHARGE, {})
        assert (STRATEGY, EXTERNAL) not in server.writes


def test_a_command_that_meets_backup_gives_the_limits_back():
    with controlled(solar=0, house=3000) as (driver, server, _):
        driver.apply(HOLD, {})
        server.shown[plugin.STATE] = 11
        driver.read({}, NOW)
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert server.values[DISCHARGE_CURRENT] == 25


@pytest.mark.parametrize('enabled', [True, False])
def test_a_grid_meter_the_user_has_switched_off_is_not_offered(enabled):
    with rct(solar=0, house=12000, grid_meter_enabled=enabled) as (driver, _):
        assert driver.nameplate().grid_meter is (True if enabled else None)


def test_after_the_release_a_setting_the_device_goes_on_swallowing_is_given_up():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.values[DISCHARGE_CURRENT] = server.shown[DISCHARGE_CURRENT] = .5
        server.swallow[DISCHARGE_CURRENT] = 10**6
        server.writes.clear()
        for _ in range(20):
            advance(plugin.SETTLE_S)
        # Three times, and each of them three times by the connection itself.
        assert server.writes == [(DISCHARGE_CURRENT, 25)] * 9 and driver.limits_held is True


def test_a_control_that_took_over_a_charge_is_left_alone_also_while_it_lets_the_battery_rest():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.write(SETPOINT, -9000)
        fails(driver, HOLD, 'forcible_foreign')
        server.write(SETPOINT, 0)
        server.writes.clear()
        fails(driver, HOLD, 'forcible_foreign')
        assert not server.writes and server.values[STRATEGY] == EXTERNAL


def test_a_running_charge_goes_on_but_is_not_raised_while_the_state_is_missing():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.shown[plugin.STATE] = None
        server.writes.clear()
        with pytest.raises(DeviceReadError):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert not server.writes and server.battery == 3999.75


def test_whether_the_battery_is_ready_is_only_asked_before_a_charge_starts():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        # A calibration that begins meanwhile is the business of the battery.
        server.shown[plugin.BATTERY_STATUS] = 8
        server.requests.clear()
        driver.apply(CHARGE, {})
        driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert plugin.BATTERY_STATUS not in server.requests and server.battery == 5999.75


def test_a_raise_that_finds_the_inverter_in_another_state_ends_the_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.shown[plugin.STATE] = 6
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert server.values[STRATEGY] == 4 and not driver.grid_charge_available


# The return has values of its own, nothing is sent without the one check, and what is not known is asked for.

def test_the_release_ends_a_charge_the_device_has_fallen_back_into():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        # Every setting of it was shown as taken back.
        for item, value in STARTED:
            server.write(item, value)
        assert server.battery == 3999.75
        driver.release({})
        assert server.values == server.stored


def test_a_return_is_not_repeated_in_another_device():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        # The new inverter has the same limit of its own that the former one had from this plugin.
        server.serial = b'0065A4000002\0\0\0\0'
        server.write(DISCHARGE_CURRENT, .5)
        server.writes.clear()
        for _ in range(0, 3 * plugin.SETTLE_S, 5):
            advance(5)
        assert not server.writes and driver.limits_held is False


def test_a_lower_limit_never_waits_for_a_raise_that_shows_late():
    with controlled(solar=0, house=500) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 8000, 1000), {})
        advance(5)
        server.delay = 30
        for power in (6000, 2000, 1000):
            orders(driver, BatteryCommand('limits', 8000, power))
            server.house = 6000
            assert -server.battery <= power
            advance(2)


@pytest.mark.parametrize('change,error', [
    ({plugin.FAULTS[0]: 1}, RctError), ({plugin.STATE: plugin.OFF_GRID}, DeviceReadError),
    ({plugin.VOLTAGE: None}, DeviceReadError), ({plugin.SOC: None}, DeviceReadError)])
def test_a_limit_without_effect_is_only_sent_once_more_after_the_check(change, error):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        for _ in range(0, kept_settings.REPEAT_S - 5, 5):
            advance(5)
            driver.apply(HOLD, {})
        server.writes.clear()
        advance(10)
        server.shown.update(change)
        with pytest.raises(error):
            driver.apply(HOLD, {})
        assert not server.writes


@pytest.mark.parametrize('broken', [plugin.ISLAND, plugin.SOC])
def test_backup_is_told_although_the_connection_breaks_right_after_it(broken):
    with rct() as (driver, server):
        assert driver.read({}, NOW).power_supply.mode == 'grid'
        server.shown[plugin.STATE], server.broken = plugin.OFF_GRID, broken
        with patch.object(rct_tcp.socket, 'create_connection', side_effect=ConnectionRefusedError):
            assert driver.read({}, NOW + timedelta(seconds=5)).power_supply.mode == 'backup'


def test_nothing_is_charged_from_a_grid_the_device_does_not_tell_of():
    with controlled({plugin.ISLAND: None}, solar=0) as (driver, server, advance):
        assert driver.read({}, NOW).power_supply is None
        for _ in range(3):
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            advance(5)
        assert not server.writes
        # Told from now on.
        server.shown[plugin.ISLAND] = 0
        driver.apply(CHARGE, {})
        assert server.battery == 3999.75
        # A running charge is lowered without it, but not raised.
        server.shown[plugin.ISLAND] = None
        with pytest.raises(DeviceReadError):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert server.battery == 3999.75
        with pytest.raises(DeviceReadError):
            driver.apply(BatteryCommand('grid_charge', 2000), {})
        assert server.battery == 1999.75


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_another_device_has_to_tell_itself_that_it_is_on_its_own(command):
    with controlled(solar=0) as (driver, server, advance):
        server.serial, server.shown[NETWORK] = b'0065A4000002\0\0\0\0', None
        server.disconnect()
        advance(5)
        with pytest.raises(DeviceReadError):
            driver.apply(command, {})
        assert not server.writes
        server.shown[NETWORK] = 0
        advance(5)
        driver.apply(command, {})
        assert server.writes


def test_powers_become_currents_with_the_voltage_right_before_they_are_sent():
    with controlled() as (driver, server, _):
        server.shown[plugin.VOLTAGE] = server.values[plugin.VOLTAGE] = 450
        assert sent(server, driver, BatteryCommand('limits', 4000, 9000)) == [
            (CHARGE_CURRENT, pytest.approx(8.8)), (DISCHARGE_CURRENT, pytest.approx(20))][:1]
        server.shown[plugin.VOLTAGE] = None
        with pytest.raises(DeviceReadError):
            driver.apply(BatteryCommand('limits', 6000, 9000), {})
        assert server.values[CHARGE_CURRENT] == pytest.approx(8.8)


def test_a_failure_names_the_object_it_belongs_to_although_others_were_asked_for_after_it():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.swallow[DISCHARGE_CURRENT] = 100
        with patch.object(plugin, 'plugin_operation'), pytest.raises(RctError) as failure:
            driver.release({})
        # The other limit was given back after it.
        assert server.values[CHARGE_CURRENT] == 25
        assert failure.value._plugin_failure_context['stage'] == DISCHARGE_CURRENT.name


# Lessons from other storages

@pytest.mark.parametrize('allowed,starts', [((0, 25), False), ((0, 0), True), ((25, 0), True), ((None, None), True)])
def test_no_charge_begins_while_the_battery_takes_nothing(allowed, starts):
    with controlled(solar=0) as (driver, server, advance):
        server.shown.update(zip(plugin.ALLOWED, allowed))
        for _ in range(2 * plugin.ATTEMPTS):
            if starts:
                driver.apply(CHARGE, {})
            else:
                with pytest.raises(GridChargeUnavailable):
                    driver.apply(CHARGE, {})
            advance(5)
        assert driver.failures == 0 and driver.grid_charge_available and (server.battery == 3999.75) is starts
        # A running one goes on.
        server.shown.update(zip(plugin.ALLOWED, (0, 25)))
        if starts:
            driver.apply(BatteryCommand('grid_charge', 2000), {})
            assert server.battery == 1999.75


@pytest.mark.parametrize('command', [HOLD, None])
def test_only_empty_answers_are_neither_another_device_nor_new_settings(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.silent = {plugin.SERIAL: 4}
        server.disconnect()
        server.empty = dict.fromkeys(plugin.WRITABLE, 10**6)
        server.writes.clear()
        for _ in range(3):
            with pytest.raises(DeviceReadError) as failure:
                driver.apply(FREE, {}) if command else driver.release({})
            assert failure.value.reason == 'invalid_response'
        for _ in range(2 * plugin.SETTLE_S // 60):
            advance(60)
        assert not server.writes and driver.limits_held is True
        server.empty.clear()
        given_back(driver, advance)
        assert server.values == server.stored


@pytest.mark.parametrize('order', [HOLD, None])
@pytest.mark.parametrize('restart', [False, True])
def test_an_end_that_failed_is_sent_again_until_the_device_has_confirmed_it(restart, order):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.swallow = dict.fromkeys(plugin.OF_A_CHARGE, 3)
        with pytest.raises(RctError):
            driver.apply(order, {}) if order else driver.release({})
        assert server.values[STRATEGY] == EXTERNAL and driver.limits_held is True
        server.swallow.clear()
        if restart:
            restarted(driver)
        orders(driver, order)
        assert {item: server.values[item] for item in plugin.OF_A_CHARGE} == {SETPOINT: 0, STRATEGY: 4, GRID_POWER: 0}


@pytest.mark.parametrize('order', [HOLD, None])
def test_after_a_restart_the_end_of_an_own_charge_is_sent_whatever_the_device_shows(order):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # The device shows the state from before the charge, for good.
        server.stuck = {*plugin.OF_A_CHARGE}
        server.shown.update({SETPOINT: 0, STRATEGY: 4, GRID_POWER: 0})
        restarted(driver)
        server.writes.clear()
        orders(driver, order)
        assert {*STOPPED} <= {*server.writes} and server.battery <= 0


@pytest.mark.parametrize('order', [HOLD, None])
def test_a_second_start_that_fails_ends_the_first_one_whose_answer_was_lost(order):
    with controlled(solar=0) as (driver, server, advance):
        # The device takes it, but nobody learns of that.
        server.lost = STRATEGY
        with patch.object(rct_tcp.socket, 'create_connection', side_effect=ConnectionRefusedError), \
                pytest.raises(ConnectionRefusedError):
            driver.apply(CHARGE, {})
        assert server.battery == 3999.75
        server.lost, server.swallow[SETPOINT] = None, 3
        orders(driver, BatteryCommand('grid_charge', 5000))
        orders(driver, order)
        assert server.battery <= 0


@pytest.mark.parametrize('soc,command', [(.97, CHARGE), (.97, FREE), (.05, HOLD), (.05, FREE), (.5, CHARGE)])
def test_a_battery_that_takes_or_gives_nothing_does_not_end_control(soc, command):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        server.forced, server.shown[plugin.SOC] = 0, soc
        for _ in range(60):
            try:
                driver.apply(command, {})
            except GridChargeUnavailable:
                assert command == CHARGE and soc == .5
            advance(10)
        given_back(driver, advance)
        assert server.values == server.stored


# Several storages at one meter

def share(charge, discharge, need):
    """What a storage of a group is told while the whole group has to deliver or, if negative, to take ``need`` W."""
    return BatteryCommand('limits', charge, discharge, net_demand_w=need)


@contextmanager
def group(directory, count=2):
    with storage_group(directory, rct, plugin, count, grid_charge_supported=True, battery_max_charge_w=5000,
                       battery_max_discharge_w=5000) as site, \
            patch.object(kept_charge, 'monotonic', side_effect=lambda: site.monotonic):
        yield site


@pytest.mark.parametrize('commands,charge,discharge', [
    # The share covers what this storage has to deliver or to take: no limit.
    ([share(0, 1000, 1000)], 0, None), ([share(1000, 0, -1000)], None, 0),
    # The plan allows less, or nothing.
    ([share(0, 1000, 3000)], 0, 1000), ([share(1000, 1000, 3000)], 1000, 1000),
    ([share(1000, 0, None)], 1000, 0), ([share(0, 0, -3000)], 0, 0), ([share(0, 0, 0)], 0, 0),
    # A storage on its own keeps the limits of the plan, whatever the house needs at the moment.
    ([share(3000, 2000, 1500)], 3000, 2000), ([share(3000, 2000, 2000)], 3000, 2000),
    ([share(2000, 3000, -6000)], 2000, 3000), ([share(2000, 3000, -2000)], 2000, 3000),
    ([share(0, 3000, 2900)], 0, 3000), ([share(2000, 0, -1900)], 2000, 0), ([share(1000, 0, 500)], 1000, 0),
    # A share of the surplus has some room, and as long as it fits in nothing is written.
    ([share(500, 0, -3000)], 700, 0), ([share(2000, 0, -6000)], 2400, 0),
    ([share(2000, 0, -6000), share(1800, 0, -5000)], 2400, 0),
    ([share(2000, 0, -6000), share(1000, 0, -3000)], 1200, 0),
    ([share(500, 0, -3000), share(750, 0, -3000)], 950, 0),
    # The block of the charge is no limit to stay at.
    ([share(0, 1000, 1000), share(500, 0, -3000)], 700, 0)])
def test_a_share_of_what_a_group_has_to_do_limits_a_storage_only_where_it_has_to(commands, charge, discharge):
    with controlled(solar=0) as (driver, server, advance):
        for command in commands:
            driver.apply(command, {})
            advance(5)
        for item, watts in ((CHARGE_CURRENT, charge), (DISCHARGE_CURRENT, discharge)):
            # The smallest current this plugin sets is half an ampere at 400 V.
            assert server.values[item] * 400 == pytest.approx(
                server.stored[item] * 400 if watts is None else watts or 200, abs=50)


def test_a_need_that_is_told_does_not_lift_a_block_of_the_discharge():
    with controlled(solar=0, house=3000) as (driver, server, _):
        driver.apply(BatteryCommand('block_discharge', 8000, 9000, net_demand_w=3000), {})
        assert server.battery == -200


@pytest.mark.parametrize('load', [
    lambda cycle: (1100, 0), lambda cycle: (250 + 20 * cycle, 0), lambda cycle: (5000, 0),
    lambda cycle: ((250, 5000, 800, 3000)[cycle // 20 % 4], 0),
    lambda cycle: (300, 1100), lambda cycle: (500, 6000), lambda cycle: (500, 500 + 20 * cycle)])
def test_two_equal_storages_leave_no_more_to_the_grid_than_without_control(tmp_path, load):
    with group(tmp_path) as site:
        site.app.set_armed(True)
        grid = [site.step(*load(cycle)) for cycle in range(240)]
        # First it finds out whether to charge or to discharge.
        assert site.app.armed and max(map(abs, grid[4:])) <= 40
        assert sum(len(server.writes) for server in site.servers) <= 30


@pytest.mark.parametrize('storages', [1, 2])
@pytest.mark.parametrize('unsteady', [0, 1])
def test_a_car_that_the_battery_supports_goes_on_charging(tmp_path, unsteady, storages):
    with group(tmp_path, storages) as site:
        site.site.settings(pv=True, phase_auto=False, battery_pv_start=True, battery_pv_support=True,
                           battery_pv_min_soc=30, battery_pv_wait_s=20)
        site.app.set_armed(True)
        car = []
        for cycle in range(240):
            site.step(300 + unsteady * 30 * (cycle % 7), 1100 + unsteady * 40 * (cycle % 5))
            car.append(site.car)
        assert car[6:] == [1380] * 234


# A part that is away for a while

def pauses(driver, command=HOLD):
    with pytest.raises(DeviceReadError) as failure:
        driver.apply(command, {})
    assert pauses_control(failure.value)


@pytest.mark.parametrize('batteries', [0, None])
def test_a_battery_that_is_away_for_a_while_pauses_the_control(batteries):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.shown[plugin.BATTERIES] = batteries
        # On a new connection the device is identified again, once that was long ago.
        server.disconnect()
        advance(plugin.IDENTITY_RECHECK_S)
        for _ in range(3):
            with pytest.raises(DeviceReadError):
                advance(400)
            pauses(driver)
        server.shown[plugin.BATTERIES] = 1
        driver.apply(HOLD, {})


@pytest.mark.parametrize('batteries', [0, 2])
def test_a_storage_without_a_battery_or_with_two_does_not_only_pause_the_control(batteries):
    with rct({plugin.BATTERIES: batteries}, **CONTROL) as (driver, server):
        with pytest.raises(RctError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'device_identity' and not pauses_control(failure.value)


@pytest.mark.parametrize('item', [
    plugin.SERIAL, plugin.SOC, plugin.BATTERY, plugin.VOLTAGE, CHARGE_CURRENT, DISCHARGE_CURRENT, STRATEGY])
def test_a_field_without_an_answer_for_a_while_pauses_the_control_at_most(item):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.silent[item] = 10**6
        for _ in range(3):
            server.disconnect()
            try:
                advance(plugin.IDENTITY_RECHECK_S)
                driver.apply(BatteryCommand('limits', 8000, 1000), {})
            except RctError as error:
                assert pauses_control(error)
        server.silent.clear()
        advance(1000)
        driver.apply(HOLD, {})
