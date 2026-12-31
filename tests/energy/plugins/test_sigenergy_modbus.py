"""Sigenergy plants: register profile, limits and grid charging over a local Modbus TCP emulator."""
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
from custom_components.eos_energiezentrale.energy.plugins import sigenergy_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import command_record, modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, brief_device_failure, pauses_control,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.sigenergy_modbus import RATED, sigenergy

FREE, HOLD = BatteryCommand('limits', 8000, 9000), BatteryCommand('block_discharge', 8000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
BLOCKED = [(40032, 8000), (40034, 0), (40162, 1)]
STARTED = [(40032, 4000), (40031, 4), (40029, 1)]
STOPPED = [(40031, 2), (40029, 0)]
GIVEN_BACK = [(40034, 9000), (40162, 0)]


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def settings(server):
    return {**{register: server.limit(register) for register in RATED}, 40162: server.holdings[40162]}


@contextmanager
def controlled(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    with sigenergy(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        def advance(seconds):
            now[0] += seconds
            server.tick(seconds)
            driver.read({}, NOW)
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]):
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
    with pytest.raises(ModbusError) as failure:
        driver.release({})
    assert failure.value.reason == reason


def given_back(driver, advance):
    """Release and let time pass until the device has shown its own settings; returns the seconds."""
    seconds = 0
    while driver.limits_held:
        driver.release({})
        advance(5)
        seconds += 5
        assert seconds < 8 * 3600
    return seconds


def fails(driver, command, reason):
    with pytest.raises(ModbusError) as failure:
        driver.apply(command, {})
    assert failure.value.reason == reason


def restarted(driver):
    """What a new driver knows of the device after a restart of Home Assistant."""
    held, remembered = driver.limits_held, dict(driver.held_settings)
    options = {'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True, 'grid_charge_supported': True}
    driver.client.close()
    driver.__init__(None, options)
    driver.client.pause = 0
    driver.limits_held, driver.held_settings = held, remembered


# Reading

def test_a_plant_reports_battery_pv_grid_ac_and_house_in_one_request():
    with sigenergy(solar=0, house=1700) as (driver, server):
        driver.read({}, NOW)
        server.requests.clear()
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, 0, 1700)
        assert watts(value) == {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert server.requests == [(4, 30003, 36)] and not driver._source_problems and not server.writes


@pytest.mark.parametrize('solar,house,battery,grid', [(12000, 500, 8000, -3500), (0, 10000, -9000, 1000)])
def test_charging_import_and_export_keep_canonical_signs(solar, house, battery, grid):
    with sigenergy(solar=solar, house=house) as (driver, _):
        value = driver.read({}, NOW)
        assert value.charge - value.discharge == battery
        assert watts(value) == {'solar': solar, 'inverter_ac': solar - battery, 'grid': grid, 'house_total': house}


def test_without_a_grid_sensor_grid_and_house_stay_unknown():
    with sigenergy({30004: 0}) as (driver, _):
        value = driver.read({}, NOW)
        assert (watts(value)['grid'], watts(value)['house_total'], value.charge) == (None, None, 2500)
        assert set(driver._source_problems) == {'grid', 'house_total'}


def test_without_the_common_meter_only_the_values_of_the_plant_are_offered():
    with sigenergy(grid_meter_enabled=False) as (driver, _):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}


@pytest.mark.parametrize('register,missing', [
    (30014, {'battery_soc'}), (30035, {'solar'}), (30037, {'battery_charge', 'battery_discharge'}),
    (30031, {'inverter_ac', 'house_total'}), (30005, {'grid', 'house_total'})])
def test_an_impossible_value_is_missing_and_named(register, missing):
    with sigenergy() as (driver, server):
        server.set(register, 0x7FFFFFFF)
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                    'battery_discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_a_grid_state_that_disappears_grows_old_instead_of_being_told_again():
    with sigenergy() as (driver, server):
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)
        server.inputs[30009] = 0xFFFF
        later = NOW + timedelta(seconds=60)
        assert driver.read({}, later).power_supply == PowerSupplyReading('grid', NOW)
        server.inputs[30009] = 1
        assert driver.read({}, later).power_supply == PowerSupplyReading('backup', later)


def test_backup_of_one_plant_in_a_group_pauses_at_once_through_the_whole_way():
    with controlled() as (one, server, _), sigenergy() as (two, _), temporary_project_directory() as directory:
        rows = [{'id': f'plant{number}', 'name': f'Plant {number}', 'kind': 'battery', 'plugin': 'sigenergy_modbus',
                 'capacity_wh': 16000, 'charge_w': 8000, 'discharge_w': 9000, 'parameters': {
                     'host': '127.0.0.1', 'port': driver.client.port, 'remote_control': True}}
                for number, driver in enumerate((one, two))]
        site = DeviceSite(None, rows)
        for _, driver in site.batteries:
            driver.client.pause = 0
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
        server.inputs[30009] = 1
        app.tick(NOW, 2)
        assert [*paused, app.backup_paused] == [False, True]
        site.close()


def test_the_last_grid_state_the_device_told_goes_on_until_it_tells_another():
    with controlled() as (driver, server, advance):
        for state, expected in ((9, None), (0, 'grid'), (9, 'grid'), (1, 'backup'), (9, 'backup'), (0, 'grid')):
            server.inputs[30009] = state
            supply = driver.read({}, NOW).power_supply
            assert (supply and supply.mode) == expected and (supply is None or supply.sample == NOW)
        # Identified again after an interruption.
        server.inputs[30009] = 9
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S)
        assert driver.read({}, NOW).power_supply.mode == 'grid'


def test_only_backup_pauses_the_control():
    with temporary_project_directory() as directory, controlled() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # The whole way of the reading: through the group and the check of its values.
        config.battery = DeviceSite(None, [{
            'id': 'one', 'name': 'Storage', 'kind': 'battery', 'plugin': 'sigenergy_modbus', 'capacity_wh': 10000,
            'charge_w': 8000, 'discharge_w': 9000, 'parameters': {'host': '127.0.0.1', 'port': driver.client.port,
                                                 'remote_control': True}}])
        config.battery.batteries[0][1].client.pause = 0
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        paused = []
        for clock, state in enumerate((9, 0, 9, 1, 9, 0), 1):
            server.inputs[30009] = state
            app.tick(NOW, clock)
            paused.append(app.backup_paused)
        assert paused == [False] * 3 + [True, True, False]


@pytest.mark.parametrize('state,mode', [(0, 'grid'), (1, 'backup'), (2, 'backup')])
def test_the_grid_state_tells_backup_operation(state, mode):
    with sigenergy({30009: state}) as (driver, _):
        assert driver.read({}, NOW).power_supply.mode == mode


def test_an_empty_answer_is_a_brief_failure_and_no_measurement():
    with controlled() as (driver, server, _):
        driver.read({}, NOW)
        server.empty[30003] = 1
        with pytest.raises(DeviceReadError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)
        assert driver.read({}, NOW).soc == 50


# Setup

@pytest.mark.parametrize('inputs,options', [
    ({30084: 0}, {}), ({30083: 0xFFFF, 30084: 0xFFFF}, {}), ({}, {'unit_id': 1})])
def test_a_plant_without_a_battery_or_another_address_is_refused(inputs, options):
    with sigenergy(inputs, **options) as (driver, _):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


def test_a_single_empty_answer_does_not_make_it_another_device():
    with sigenergy() as (driver, server):
        server.empty.update({30083: 1, 30068: 1})
        assert driver.read({}, NOW).soc == 50 and driver.connection.rated == (8000, 9000)


@pytest.mark.parametrize('sensor,grid_meter', [(1, True), (0, None)])
def test_the_nameplate_gives_the_key_data_and_closes_the_connection(sensor, grid_meter):
    with sigenergy({30004: sensor}) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(16000, 8000, 9000, hybrid=True, grid_meter=grid_meter)
        assert not driver.client.connected and not server.writes


def test_the_whole_plant_is_asked_with_the_pause_the_device_needs():
    driver = BATTERY_DRIVERS['sigenergy_modbus'](None, {'host': '192.0.2.10'})
    assert (driver.client.unit, driver.client.port, driver.client.pause) == (247, 502, 1)
    assert driver.device_key == 'modbus:192.0.2.10:502:247'
    assert driver.features.charge_limit is driver.features.discharge_limit is driver.features.grid_charge is False


def test_control_is_off_by_default():
    with sigenergy() as (driver, server):
        with pytest.raises(UnsupportedFeature):
            driver.apply(FREE, {})
        driver.release({})
        assert not server.writes and not server.requests


# Control

def test_full_power_leaves_an_untouched_plant_alone():
    with controlled() as (driver, server, _):
        assert sent(server, driver, FREE) == [] and driver.limits_held is False
        assert released(server, driver) == []


@pytest.mark.parametrize('command,expected,battery', [
    (HOLD, BLOCKED, 0), (BatteryCommand('limits', 8000, 1500), [(40032, 8000), (40034, 1500), (40162, 1)], -1500),
    (BatteryCommand('limits', 99999, 99.9), [(40032, 8000), (40034, 99), (40162, 1)], -99)])
def test_limits_act_in_the_operating_mode_of_the_user(command, expected, battery):
    for mode in plugin.USER_MODES:
        with controlled({30003: mode}, solar=0, house=3000) as (driver, server, _):
            assert sent(server, driver, command) == expected and server.battery == battery
            assert driver.limits_held is True and server.inputs[30003] == mode


def test_a_charge_limit_holds_back_pv():
    with controlled(solar=6000) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 9000), {})
        assert server.battery == 1000


def test_small_changes_are_not_written_but_a_block_always_is():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 8000, 2000), {})
        for wish in (2050, 1950, 2099, 1901) * 5:
            assert sent(server, driver, BatteryCommand('limits', 7950, wish)) == []
        assert sent(server, driver, BatteryCommand('limits', 8000, 1900)) == [(40034, 1900)]
        assert sent(server, driver, BatteryCommand('limits', 8000, 50)) == [(40034, 50)]
        assert sent(server, driver, HOLD) == [(40034, 0)]


def test_a_limit_the_user_has_active_is_kept_and_given_back():
    own = {40033: 5000, 40035: 6000, 40162: 1}
    with controlled(holdings=own) as (driver, server, _):
        assert driver.power_limits({}) == (5000, 6000)
        assert sent(server, driver, FREE) == []
        assert sent(server, driver, HOLD) == [(40032, 5000), (40034, 0), (40162, 1)]
        assert driver.power_limits({}) == (5000, 6000)
        assert released(server, driver) == [(40034, 6000)]
        assert settings(server) == {40032: 5000, 40034: 6000, 40162: 1}


def test_a_limit_that_is_stored_but_not_active_does_not_count_and_is_given_back():
    with controlled(holdings={40033: 5000}) as (driver, server, _):
        assert driver.power_limits({}) == (8000, 9000)
        assert sent(server, driver, HOLD) == BLOCKED
        driver.release({})
        assert settings(server) == {40032: 5000, 40034: 9000, 40162: 0}


def test_a_limit_the_user_changed_since_the_last_look_is_the_one_given_back():
    with controlled(holdings={40033: 5000}) as (driver, server, _):
        driver.power_limits({})
        server.write(40032, [0, 6000])
        driver.apply(HOLD, {})
        assert driver.held_settings['max_charge_power'] == 6000


@pytest.mark.parametrize('high,low', [(0xFFFF, 0xFFFF), (0, 0), (0, 99), (0, 9001)])
def test_a_limit_not_set_or_left_blocked_is_given_back_as_the_rated_power(high, low):
    with controlled(holdings={40034: high, 40035: low}) as (driver, server, _):
        driver.apply(HOLD, {})
        driver.release({})
        assert settings(server)[40034] == 9000


@pytest.mark.parametrize('active', [None, 0xFFFF])
def test_firmware_without_limits_in_every_mode_is_read_but_not_controlled(active):
    with controlled(holdings={40162: active}) as (driver, server, _):
        assert driver.read({}, NOW).soc == 50
        for command in (FREE, HOLD, CHARGE):
            fails(driver, command, 'limits_unsupported')
        # Also with a mark from before a restart: the address may lead to another plant by now.
        for held in (None, True):
            driver.limits_held = held
            fails(driver, HOLD, 'limits_unsupported')
            release_fails(driver, 'limits_unsupported')
            assert not server.writes and driver.limits_held is held


def test_a_battery_without_rated_powers_is_read_but_not_controlled():
    with controlled({30071: 0}) as (driver, server, _):
        assert driver.read({}, NOW).soc == 50
        fails(driver, HOLD, 'power_limits_invalid')
        assert not server.writes


@pytest.mark.parametrize('mode,reason', [(5, 'storage_mode'), (7, 'forcible_foreign'), (9, 'storage_mode')])
def test_a_battery_driven_by_something_else_is_not_commanded(mode, reason):
    with controlled({30003: mode}) as (driver, server, _):
        for command in (HOLD, CHARGE, FREE):
            fails(driver, command, reason)
        driver.release({})
        assert not server.writes


def test_another_control_is_noticed_while_limits_are_in_effect_and_is_not_switched_off():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.write(40029, [1])
        advance(5)
        fails(driver, HOLD, 'forcible_foreign')
        server.writes.clear()
        release_fails(driver, 'forcible_foreign')
        assert not server.writes and driver.limits_held is True
        server.write(40029, [0])
        # It may have changed all of them.
        assert released(server, driver) == [(40032, 8000), *GIVEN_BACK]


@pytest.mark.parametrize('command,power', [(HOLD, -3000), (BatteryCommand('limits', 0, 9000), 3000)])
def test_limits_without_effect_are_sent_once_more_and_then_reported(command, power):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        expected = sent(server, driver, command)
        restarted(driver)
        assert sent(server, driver, command) == expected
        server.forced, repeated = power, []
        advance(1)
        for second in range(0, plugin.EFFECT_S, 5):
            repeated += [second] * bool(items := sent(server, driver, command))
            assert items in ([], expected)
            advance(5)
        assert repeated == [plugin.REPEAT_S]
        fails(driver, command, 'readback_mismatch')
        server.forced = None
        advance(5)
        assert sent(server, driver, command) == []


def test_a_battery_power_within_the_margin_or_a_brief_excess_is_no_failure():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        for second in range(0, 600, 5):
            server.forced = -250 if second % 60 else -3000
            advance(5)
            assert sent(server, driver, HOLD) == []


def test_a_limit_the_device_does_not_raise_stays_and_is_tried_again_later():
    with controlled() as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 1000, 1000), {})
        server.set(30047, 1000)
        server.refused[40032] = 4
        assert sent(server, driver, BatteryCommand('limits', 3000, 9000)) == [(40034, 9000)]
        assert sent(server, driver, BatteryCommand('limits', 3000, 9000)) == []
        server.refused.clear()
        advance(5)
        assert sent(server, driver, FREE) == []
        assert sent(server, driver, BatteryCommand('limits', 500, 9000)) == [(40032, 500)]
        advance(plugin.SETTLE_S)
        assert sent(server, driver, FREE) == [(40032, 8000)]


def test_a_refusal_does_not_leave_the_battery_blocked():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        # A cold battery: the device takes no more than it allows at the moment, 5000 W; then it warms up.
        server.set(30049, 5000)
        server.refused[40034, 9000] = 4
        driver.apply(HOLD, {})
        assert sent(server, driver, FREE) == [(40034, 5000)] and server.battery == -3000
        advance(5)
        assert sent(server, driver, FREE) == []
        driver.apply(HOLD, {})
        server.set(30049, 6000)
        assert sent(server, driver, FREE) == [(40034, 6000)] and server.battery == -3000
        assert sent(server, driver, BatteryCommand('limits', 8000, 7000)) == [(40034, 7000)]


def test_a_refused_raise_without_a_way_out_is_tried_less_and_less_often():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused[40034] = 4
        server.set(30049, 0)
        server.requests.clear()
        tries = []
        for second in range(0, 600, 5):
            driver.apply(FREE, {})
            tries += [second] * (server.requests.count((16, 40034, 2)) - len(tries))
            advance(5)
        assert tries[:6] == [0, 5, 15, 35, 65, 105] and tries[-1] - tries[-2] == 60
        # A lower limit in between is raised again at once.
        server.refused.clear()
        assert sent(server, driver, BatteryCommand('limits', 8000, 4000)) == [(40034, 4000)]
        # Refused again, that counts from the beginning.
        server.refused[40034] = 4
        server.requests.clear()
        for _ in range(2):
            driver.apply(FREE, {})
        assert server.requests.count((16, 40034, 2)) == 2


def test_a_refused_raise_never_lowers_the_limit_in_effect():
    with controlled(solar=0, house=5000) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 8000, 4000), {})
        server.refused[40034, 9000] = 4
        server.set(30049, 3000)
        assert sent(server, driver, FREE) == [] and server.battery == -4000


def test_a_refused_raise_that_does_not_hold_the_battery_back_waits_five_minutes():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 8000, 4000), {})
        server.refused[40034, 9000] = 4
        server.set(30049, 3500)
        server.requests.clear()
        tries = []
        for second in range(0, 700, 5):
            driver.apply(FREE, {})
            tries += [second] * (server.requests.count((16, 40034, 2)) - len(tries))
            advance(5)
        assert tries == [0, 300, 600]


def test_a_refused_substitute_is_tried_again_soon_while_the_battery_is_blocked():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        for available in (0, 5000):
            server.set(30049, available)
            server.refused[40034] = 4
            assert sent(server, driver, FREE) == [] and driver.record.sent[40034] == 0
        server.refused.clear()
        advance(plugin.REFUSED_STEP_S)
        assert sent(server, driver, FREE) == [(40034, 9000)]


def test_a_device_that_does_not_say_what_the_battery_takes_is_asked_again_at_once():
    with controlled(solar=0, house=3000) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[40034, 9000] = 4
        server.errors[30047] = 2
        assert sent(server, driver, FREE) == []
        server.refused.clear()
        assert sent(server, driver, FREE) == [(40034, 9000)]


@pytest.mark.parametrize('own,command', [
    ({40035: 0, 40162: 1}, FREE), ({40033: 50, 40162: 1}, FREE), ({40035: 0, 40162: 1}, HOLD)])
def test_a_block_found_in_the_device_is_lifted(own, command):
    with controlled(holdings=own, solar=0, house=3000) as (driver, server, advance):
        assert driver.power_limits({}) == (8000, 9000)
        driver.apply(command, {})
        assert driver.limits_held is True
        assert server.battery == (0 if command is HOLD else -3000)
        advance(plugin.SETTLE_S)
        given_back(driver, advance)
        assert settings(server) == {40032: 8000, 40034: 9000, 40162: 1}


def test_a_first_limit_that_was_not_carried_out_is_written_again():
    with controlled(solar=0, house=0) as (driver, server, advance):
        server.ignored.update({40034: 1})
        driver.apply(HOLD, {})
        assert settings(server)[40034] == 9000
        advance(plugin.SETTLE_S)
        assert sent(server, driver, HOLD) == [(40034, 0)]


def test_settings_that_cannot_be_read_after_the_release_are_reported():
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.errors[40162] = 4
        with patch.object(command_record, 'report_plugin_read') as report:
            advance(plugin.SETTLE_S)
            advance(1795 - plugin.SETTLE_S)
            assert not report.called
            # Half an hour after the release.
            advance(5)
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed' and driver.limits_held is True
            server.errors.clear()
            advance(5)
            assert report.call_args.kwargs['error'] is None and driver.limits_held is False


@pytest.mark.parametrize('held', [0, 99, 9001, 0xFFFFFFFF])
def test_a_remembered_limit_the_device_cannot_have_had_is_replaced_by_the_rated_power(held):
    with controlled(holdings={40035: 0}) as (driver, server, _):
        driver.limits_held, driver.held_settings = True, {
            'max_charge_power': 5000, 'max_discharge_power': held, 'limits_active': 1}
        driver.release({})
        assert settings(server) == {40032: 5000, 40034: 9000, 40162: 1}


def test_what_happens_to_the_settings_after_a_release_is_seen():
    with controlled(holdings={40162: 1}, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        given_back(driver, advance)
        # The user switches the limits off: a block has to switch them on again.
        server.write(40162, [0])
        advance(plugin.SETTINGS_MAX_AGE_S)
        assert sent(server, driver, HOLD) == BLOCKED and server.battery == 0
        given_back(driver, advance)
        assert settings(server)[40162] == 0
        # Another control leaves a block behind.
        server.write(40034, [0, 0])
        server.write(40162, [1])
        advance(plugin.SETTINGS_MAX_AGE_S)
        driver.apply(FREE, {})
        assert server.battery == -3000


def test_a_limit_that_does_not_act_or_is_not_set_is_no_block():
    for own in ({40035: 0}, {40034: 0xFFFF, 40035: 0xFFFF, 40162: 1}):
        with controlled(holdings=own) as (driver, server, _):
            assert sent(server, driver, FREE) == [] and driver.limits_held is False


@pytest.mark.parametrize('first,register,command', [
    (HOLD, 40034, FREE), (BatteryCommand('limits', 1000, 0), 40032, FREE), (FREE, 40034, HOLD), (FREE, 40162, HOLD)])
def test_a_limit_acknowledged_but_not_carried_out_is_written_again(first, register, command):
    with controlled(solar=0, house=200) as (driver, server, advance):
        driver.apply(first, {})
        advance(plugin.SETTLE_S)
        server.ignored[register] = 2
        for _ in range(3):
            driver.apply(command, {})
            advance(plugin.SETTLE_S)
        driver.apply(command, {})
        expected = {40032: 8000, 40034: 0 if command is HOLD else 9000, 40162: 1}
        assert settings(server) == expected and not driver.record.tries and sent(server, driver, command) == []


def test_a_limit_that_never_shows_is_written_three_times_then_reported_and_rarely_repeated():
    with controlled(solar=0, house=200) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.ignored[40034] = 100
        server.writes.clear()
        with patch.object(command_record, 'report_plugin_read') as report:
            for writes in (2, 3, 4):
                assert not report.called or report.call_args.kwargs['error'] is None
                driver.apply(FREE, {})
                advance(plugin.SETTLE_S)
                driver.apply(FREE, {})
                assert server.writes == [(40034, 9000)] * writes
            server.requests.clear()
            for _ in range(0, 5 * 3600, 30):
                driver.apply(FREE, {})
                advance(30)
            assert server.writes == [(40034, 9000)] * 4
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed'
            assert server.requests.count((3, 40162, 1)) <= 5 * 3600 / plugin.SETTLE_S
            for _ in range(0, 2 * 3600, 30):
                driver.apply(FREE, {})
                advance(30)
            assert server.writes == [(40034, 9000)] * 5
            server.ignored.clear()
            for _ in range(0, plugin.SigenergyModbus.LATE_S, 30):
                driver.apply(FREE, {})
                advance(30)
            assert settings(server)[40034] == 9000 and report.call_args.kwargs['error'] is None


def test_a_limit_set_by_the_user_meanwhile_is_not_written_over():
    with controlled(solar=0, house=200) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 8000, 2000), {})
        server.write(40034, [0, 4321])
        for _ in range(3):
            advance(plugin.SETTLE_S)
            assert sent(server, driver, BatteryCommand('limits', 8000, 2000)) == []


def test_confirmed_limits_are_not_read_again_and_a_failed_look_does_not_end_the_measurements():
    with controlled(solar=0, house=200) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.errors[40029] = 4
        advance(plugin.SETTLE_S)
        assert driver.read({}, NOW).soc == 50 and driver.read_diagnostics['failure'] is None
        server.errors.clear()
        advance(5)
        server.requests.clear()
        for _ in range(20):
            advance(60)
            driver.apply(HOLD, {})
        assert not any(function == 3 for function, *_ in server.requests)


def test_a_limit_the_device_does_not_lower_is_a_failure():
    with controlled() as (driver, server, _):
        server.refused[40034] = 4
        fails(driver, HOLD, 'rejected')


def test_a_lost_answer_is_followed_by_sending_the_limit_again():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[40034] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.apply(BatteryCommand('limits', 8000, 2000), {})
        assert brief_device_failure(failure.value)
        server.refused.clear()
        assert sent(server, driver, HOLD) == [(40034, 0)]


# Release

def test_the_release_gives_back_everything_and_a_second_one_does_nothing():
    with controlled() as (driver, server, advance):
        before = settings(server)
        driver.apply(HOLD, {})
        assert released(server, driver) == GIVEN_BACK and settings(server) == before
        # The mark stays until the device has shown its own settings; meanwhile nothing is written or asked.
        server.requests.clear()
        for _ in range(3):
            assert driver.limits_held is True and released(server, driver) == []
        assert not server.requests and sent(server, driver, FREE) == []
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False and not driver.held_settings
        assert released(server, driver) == [] and sent(server, driver, FREE) == []


def test_a_second_release_does_not_need_the_device():
    with controlled() as (driver, server, _):
        driver.apply(HOLD, {})
        driver.release({})
        driver.close()
        server.requests.clear()
        assert released(server, driver) == [] and not server.requests


def test_full_power_right_after_the_release_writes_nothing_while_the_block_still_shows():
    with controlled(holdings={40162: 1}) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTINGS_MAX_AGE_S)
        server.delay = 300
        driver.release({})
        for _ in range(4):
            advance(plugin.SETTINGS_MAX_AGE_S)
            assert sent(server, driver, FREE) == []
        advance(plugin.SETTLE_S)
        assert settings(server)[40034] == 9000 and driver.limits_held is False


def test_a_charge_that_starts_right_after_the_release_goes_on():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        driver.apply(CHARGE, {})
        for _ in range(3):
            advance(plugin.SETTLE_S)
            assert sent(server, driver, CHARGE) == [] and server.battery == 4000


def test_a_limit_from_before_a_charge_that_shows_again_is_still_known():
    with controlled(solar=0, house=5000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 8000, 4000), {})
        driver.apply(CHARGE, {})
        server.ignored[40034] = 1
        driver.apply(FREE, {})
        assert server.battery == -4000
        advance(plugin.SETTLE_S)
        assert (40034, 9000) in sent(server, driver, FREE) and server.battery == -5000


def test_a_new_command_after_the_release_keeps_the_settings_of_the_user():
    with controlled(holdings={40033: 5000}) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(5)
        assert sent(server, driver, HOLD) == BLOCKED
        advance(plugin.SETTLE_S)
        assert driver.limits_held is True and driver.held_settings['max_charge_power'] == 5000
        given_back(driver, advance)
        assert settings(server) == {40032: 5000, 40034: 9000, 40162: 0}


def test_a_limit_the_user_sets_after_the_release_is_theirs():
    with controlled(holdings={40162: 1}) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.write(40034, [0, 4321])
        advance(plugin.SETTLE_S)
        assert driver.limits_held is False and server.limit(40034) == 4321
        assert driver.power_limits({}) == (8000, 4321)


def test_after_the_release_the_former_limits_are_no_longer_expected():
    with controlled(holdings={40162: 1, 40035: 4000}) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.write(40034, [0, 9000])
        server.forced = -9000
        for _ in range(2):
            advance(plugin.EFFECT_S)
            assert sent(server, driver, FREE) == []


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('lost', [False, True])
def test_a_release_is_not_confirmed_by_what_the_device_showed_before_the_command(restart, lost):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        server.delay = 300
        if lost:
            server.refused[40034] = 'lost'
            with pytest.raises(ModbusError):
                driver.apply(HOLD, {})
            server.refused.clear()
        else:
            driver.apply(HOLD, {})
        advance(5)
        if restart:
            restarted(driver)
        assert server.shown[40035] == 9000
        server.ignored[40034] = 1
        given_back(driver, advance)
        assert server.battery == -3000 and settings(server) == {40032: 8000, 40034: 9000, 40162: 0}


@pytest.mark.parametrize('seed', range(20))
def test_after_any_sequence_of_commands_and_faults_the_release_lets_the_battery_discharge(seed):
    random = Random(seed)
    own = random.choice([{}, {40033: 5000, 40035: 6000, 40162: 1}, {40033: 1000, 40162: 0}])
    with controlled(holdings=own, solar=0, house=3000) as (driver, server, advance):
        before = settings(server)
        for _ in range(40):
            event = random.randrange(10)
            if event == 0:
                server.delay = random.choice([0, 0, 3, 8, 60, 300])
                server.mode_delay = random.choice([0, 5, 60, 300])
            elif event == 1:
                server.ignored[random.choice([40029, 40031, 40032, 40034, 40162])] = random.randrange(3)
            elif event == 2:
                server.refused = {random.choice([40029, 40031, 40032, 40034, 40162]): random.choice([4, 'lost'])}
            elif event == 3:
                server.refused = {}
            elif event == 4 and random.random() < .5:
                advance(plugin.SETTLE_S)
                restarted(driver)
            command = random.choice([FREE, HOLD, CHARGE, BatteryCommand('limits', *random.sample(range(9000), 2))])
            for _ in range(random.randrange(1, 6)):
                try:
                    driver.release({}) if random.random() < .1 else driver.apply(command, {})
                except (ModbusError, GridChargeUnavailable):
                    pass
                # Never more from the grid than asked for, whatever the device has taken of it.
                assert server.holdings[40029] == 0 or server.limit(40032) <= 4000
                advance(random.choice([2.6, 5, 11, 30, 120]))
        server.refused = {}
        server.ignored = {register: min(count, 1) for register, count in server.ignored.items()}
        # Full power really frees the battery, and the release gives back what the user had.
        for _ in range(200):
            try:
                driver.apply(FREE, {})
            except (ModbusError, GridChargeUnavailable):
                pass
            advance(10)
        assert server.battery == -3000 and server.holdings[40029] == 0
        given_back(driver, advance)
        assert settings(server) == before and server.battery == -3000 and server.holdings[40029] == 0


def test_after_a_restart_the_limits_are_given_back_whatever_the_device_shows():
    with controlled(holdings={40033: 5000}) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        restarted(driver)
        server.shown.update({40033: 5000, 40035: 9000, 40162: 0})
        assert released(server, driver) == [(40032, 5000), (40034, 9000), (40162, 0)]


def test_without_the_remembered_values_the_limits_shown_are_not_taken_for_those_of_the_user():
    with controlled(holdings={40033: 1000, 40035: 0, 40162: 1}) as (driver, server, _):
        driver.limits_held = None
        # They may be those of the user as well.
        release_fails(driver, 'power_limits_invalid')
        assert not server.writes and driver.limits_held is None
        assert sent(server, driver, FREE) == [(40032, 8000), (40034, 9000), (40162, 1)]
        assert released(server, driver) == [(40162, 0)]


@pytest.mark.parametrize('delay,rounds', [(0, 1), (60, 1), (300, 1), (400, 2), (1000, 3)])
def test_the_mark_stays_until_the_device_shows_its_own_settings(delay, rounds):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.delay = delay
        assert given_back(driver, advance) == rounds * plugin.SETTLE_S and not driver.held_settings
        assert settings(server) == {40032: 8000, 40034: 9000, 40162: 0}


@pytest.mark.parametrize('fault', ['ignored', 'refused'])
def test_a_release_that_is_not_carried_out_is_repeated_three_times_and_then_only_reported(fault):
    with controlled() as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(5)
        if fault == 'ignored':
            server.ignored[40034] = 100
        else:
            driver.release({})
            server.holdings[40035] = server.shown[40035] = 0
            server.refused[40034] = 4
        writes, write = [], server.write
        server.write = lambda register, words: writes.append(register) or write(register, words)
        with patch.object(command_record, 'report_plugin_read') as report:
            for _ in range(0, 24 * 3600, 60):
                driver.release({})
                advance(60)
            # The user may have set the value meanwhile, so it is not written for ever.
            assert writes.count(40034) == (4 if fault == 'ignored' else 3)
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed' and driver.limits_held is True
            write(40034, [0, 5555])
            server.holdings[40035] = server.shown[40035] = 5555
            advance(plugin.SETTLE_S)
            assert driver.limits_held is False and report.call_args.kwargs['error'] is None


def test_a_value_of_this_plugin_that_shows_late_is_not_taken_for_one_of_the_user():
    with controlled() as (driver, server, advance):
        server.delay = 30
        driver.apply(BatteryCommand('limits', 500, 500), {})
        advance(10)
        driver.release({})
        advance(21)
        assert server.shown[40035] == 500
        driver.apply(HOLD, {})
        assert driver.held_settings == {'max_charge_power': 8000, 'max_discharge_power': 9000, 'limits_active': 0}


def test_a_refused_release_still_gives_back_the_rest_and_is_repeated():
    with controlled() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        server.refused[40032] = 4
        with pytest.raises(ModbusError):
            driver.release({})
        assert settings(server) == {40032: 1000, 40034: 9000, 40162: 0} and driver.limits_held is True
        server.refused.clear()
        assert released(server, driver) == [(40032, 8000)]


def test_an_empty_answer_is_not_taken_for_the_settings_of_the_user():
    with controlled(holdings={40033: 5000, 40162: 1}) as (driver, server, _):
        server.empty.update({40029: 1, 40162: 1})
        driver.apply(HOLD, {})
        assert driver.held_settings == {'max_charge_power': 5000, 'max_discharge_power': 9000, 'limits_active': 1}


# The dangerous places of the device

@pytest.mark.parametrize('register,value', [
    (40046, 500), (40047, 500), (40048, 500), (40000, 0), (40500, 0), (40001, 0), (40030, 1), (40042, 0), (40044, 0),
    (40051, 0), (40068, 0), (40031, 0), (40031, 1), (40031, 3), (40031, 5), (40031, 6), (40032, 8001), (40034, -1),
    (40034, 0xFFFFFFFF)])
def test_registers_and_modes_that_can_do_harm_are_never_written(register, value):
    with controlled() as (driver, server, _):
        driver.read({}, NOW)
        with pytest.raises(ValueError):
            driver.connection.command(register, value)
        assert not server.writes


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_in_backup_operation_everything_is_given_back_and_nothing_commanded(command):
    with controlled() as (driver, server, advance):
        driver.apply(command, {})
        server.inputs[30009] = 1
        advance(5)
        fails(driver, command, 'backup_operation')
        assert settings(server) == {40032: 8000, 40034: 9000, 40162: 0} and server.holdings[40029] == 0
        server.writes.clear()
        fails(driver, command, 'backup_operation')
        assert not server.writes


def test_in_backup_operation_nothing_is_written_without_a_command_before():
    with controlled() as (driver, server, _):
        server.inputs[30009] = 1
        fails(driver, HOLD, 'backup_operation')
        assert not server.writes and driver.limits_held is False


def test_a_block_gives_way_to_a_peak_in_the_same_cycle():
    with controlled(solar=0, house=9000) as (driver, server, _):
        driver.apply(HOLD, {})
        assert sent(server, driver, BatteryCommand('limits', 0, 4000)) == [(40032, 0), (40034, 4000)]
        assert server.battery == -4000


# Charging from the grid

def test_a_grid_charge_starts_follows_and_ends():
    with controlled(solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == STARTED and server.battery == 4000
        for _ in range(60):
            advance(10)
            assert sent(server, driver, CHARGE) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4050)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 5000)) == [(40032, 5000)]
        assert sent(server, driver, HOLD) == [*STOPPED, *BLOCKED] and server.battery == 0
        advance(plugin.SETTLE_S)
        assert sent(server, driver, HOLD) == [] and 'remote_mode' not in driver.held_settings


def test_the_release_ends_a_grid_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        assert released(server, driver) == [*STOPPED, (40032, 8000), (40034, 9000), (40162, 0)]
        assert server.battery == -500


def test_the_release_of_a_grid_charge_is_repeated_until_its_end_shows():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.ignored[40029] = 1
        driver.release({})
        advance(5)
        assert server.holdings[40029] == 1 and driver.limits_held is True
        assert given_back(driver, advance) == 2 * plugin.SETTLE_S - 5
        assert server.holdings[40029] == 0 and server.battery == -500


def test_the_release_does_not_end_a_charge_another_control_has_begun_since():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.release({})
        server.write(40031, [3])
        server.write(40029, [1])
        given_back(driver, advance)
        assert server.holdings[40029] == 1


@pytest.mark.parametrize('register', [40032, 40031, 40029])
def test_a_charge_is_only_switched_on_once_the_device_shows_its_power_and_mode(register):
    with controlled({}, {40031: 6}, solar=0) as (driver, server, advance):
        server.ignored[register] = 1
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 1000), {})
        # Else it would charge with the 8 kW, or in the mode, of before.
        assert server.holdings[40029] == 0 and ((40029, 1) in server.writes) == (register == 40029)
        driver.apply(HOLD, {})
        # What shows after an ignored switch may be from before it: only then the limit waits.
        assert settings(server) == {40032: 1000 if register == 40029 else 8000, 40034: 0, 40162: 1}
        given_back(driver, advance)
        assert settings(server) == {40032: 8000, 40034: 9000, 40162: 0}


def test_a_device_that_shows_its_settings_late_is_not_charged_from_the_grid():
    with controlled(solar=0) as (driver, server, advance):
        server.delay = 60
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert (40029, 1) not in server.writes and server.battery == -500 and not driver.grid_charge_available
        # Control holds the charge instead.
        driver.apply(HOLD, {})
        assert server.battery == 0
        given_back(driver, advance)
        assert settings(server) == {40032: 8000, 40034: 9000, 40162: 0}


@pytest.mark.parametrize('mode', ['grid_charge', 'block_discharge'])
def test_a_charge_below_the_smallest_step_holds_instead(mode):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand(mode, 99, 9000), {})
        assert server.battery == 0 and server.holdings[40029] == 0


def test_grid_charging_is_off_by_default():
    with controlled(grid_charge_supported=False) as (driver, server, _):
        assert not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable) as failure:
            driver.apply(CHARGE, {})
        assert failure.value.reason == 'grid_charge_disabled' and not server.writes


@pytest.mark.parametrize('mode', [1, 2])
def test_a_grid_charge_never_ends_the_operating_mode_of_the_user(mode):
    with controlled({30003: mode}) as (driver, server, _):
        with pytest.raises(GridChargeUnavailable) as failure:
            driver.apply(CHARGE, {})
        assert failure.value.reason == 'grid_charge_mode' and not driver.grid_charge_available
        assert sent(server, driver, HOLD) == BLOCKED and server.user_mode == mode


@pytest.mark.parametrize('command,expected', [(HOLD, [*STOPPED, *BLOCKED]), (CHARGE, STARTED)])
def test_a_charge_from_before_a_restart_is_ended_first_unless_it_shall_go_on(command, expected):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        restarted(driver)
        assert sent(server, driver, command) == expected
        restarted(driver)
        driver.release({})
        assert server.holdings[40029] == 0


@pytest.mark.parametrize('command', [HOLD, None])
def test_after_a_restart_another_control_that_took_over_is_left_alone(command):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        restarted(driver)
        server.write(40031, [5])
        if command:
            fails(driver, command, 'forcible_foreign')
            restarted(driver)
        server.writes.clear()
        release_fails(driver, 'forcible_foreign')
        assert not server.writes and driver.limits_held is True
        # That is still known when the other control has ended.
        server.write(40029, [0])
        assert released(server, driver) == [(40032, 8000), (40034, 9000), (40162, 0)]


@pytest.mark.parametrize('delay', [0, 8, 60, 300])
def test_a_mode_that_shows_late_is_not_taken_for_another_control(delay):
    with controlled(solar=0) as (driver, server, advance):
        server.mode_delay = delay
        for _ in range(3):
            driver.apply(CHARGE, {})
            advance(5)
            for _ in range(80):
                driver.apply(HOLD, {})
                advance(5)


@pytest.mark.parametrize('mode', [3, 4])
@pytest.mark.parametrize('before', [FREE, HOLD])
def test_another_control_that_began_since_the_last_look_is_left_alone_by_a_charge(before, mode):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(before, {})
        advance(5)
        server.write(40032, [0, 2000])
        server.write(40031, [mode])
        server.write(40029, [1])
        server.writes.clear()
        fails(driver, CHARGE, 'forcible_foreign')
        assert not server.writes


@pytest.mark.parametrize('mode', [0, 4])
def test_another_control_whose_mode_shows_late_is_noticed_by_its_switch(mode):
    with controlled(solar=0) as (driver, server, _):
        server.write(40031, [mode])
        server.write(40029, [1])
        server.inputs[30003] = 0
        server.writes.clear()
        fails(driver, CHARGE, 'forcible_foreign')
        assert not server.writes


def test_an_operating_mode_the_user_has_chosen_since_the_last_look_is_kept():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(FREE, {})
        advance(5)
        server.inputs[30003] = 1
        with pytest.raises(GridChargeUnavailable) as failure:
            driver.apply(CHARGE, {})
        assert failure.value.reason == 'grid_charge_mode' and not server.writes


def test_after_another_control_has_taken_over_a_charge_the_limit_of_the_user_comes_back():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', 8000), {})
        advance(5)
        server.write(40032, [0, 2000])
        fails(driver, CHARGE, 'forcible_foreign')
        release_fails(driver, 'forcible_foreign')
        assert server.limit(40032) == 2000 and server.holdings[40029] == 1
        server.write(40029, [0])
        driver.release({})
        assert server.limit(40032) == 8000


@pytest.mark.parametrize('register,value', [(40031, 3), (40032, 2000)])
def test_another_control_during_a_charge_keeps_its_power(register, value):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.write(register, [value] if register == 40031 else [0, value])
        server.writes.clear()
        fails(driver, BatteryCommand('grid_charge', 6000), 'forcible_foreign')
        release_fails(driver, 'forcible_foreign')
        assert not server.writes and server.holdings[40029] == 1


def test_a_charge_follows_a_lower_power_at_once_and_a_higher_one_from_a_real_change():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        # The import limit may ask for less.
        assert sent(server, driver, BatteryCommand('grid_charge', 3990)) == [(40032, 3990)]
        assert sent(server, driver, BatteryCommand('grid_charge', 4089)) == []
        assert sent(server, driver, BatteryCommand('grid_charge', 4090)) == [(40032, 4090)]


@pytest.mark.parametrize('restart', [False, True])
def test_another_control_is_noticed_at_once_while_the_end_of_a_charge_is_awaited(restart):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        advance(5)
        if restart:
            restarted(driver)
            driver.apply(HOLD, {})
        server.write(40031, [3])
        server.write(40029, [1])
        advance(5)
        server.writes.clear()
        fails(driver, HOLD, 'forcible_foreign')
        assert not server.writes and server.holdings[40029] == 1


def test_a_charge_whose_settings_show_late_goes_on():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.delay = 300
        server.forced = 1500
        for _ in range(80):
            advance(5)
            assert sent(server, driver, CHARGE) == []


def test_an_end_of_the_charge_that_does_not_show_is_sent_again_and_then_reported():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        server.delay = 10**6
        server.inputs[30003] = 7
        for _ in range(plugin.ATTEMPTS - 1):
            advance(plugin.SETTLE_S)
            server.inputs[30003] = 7
            driver.read({}, NOW)
            assert sent(server, driver, HOLD) == [(40029, 0)]
        advance(plugin.SETTLE_S)
        fails(driver, HOLD, 'readback_mismatch')


def test_a_lost_answer_does_not_use_up_the_attempts_to_end_a_charge():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        # The connection sends an unanswered command twice.
        server.ignored[40029] = 11
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.refused[40029] = 'lost'
        for _ in range(5):
            with pytest.raises(ModbusError) as failure:
                driver.apply(HOLD, {})
            assert brief_device_failure(failure.value)
            advance(5)
        server.refused.clear()
        assert sent(server, driver, HOLD)[0] == (40029, 0) and server.holdings[40029] == 0


@pytest.mark.parametrize('step', STARTED)
def test_a_refused_step_ends_the_attempt_but_not_control(step):
    with controlled(solar=0) as (driver, server, advance):
        server.refused[step] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.writes[-2:] == STOPPED and not driver.grid_charge_available
        advance(plugin.RETRY_S)
        assert driver.grid_charge_available


def test_a_lost_answer_while_starting_is_followed_by_the_rest():
    with controlled(solar=0) as (driver, server, _):
        server.refused[40029] = 'lost'
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value) and server.battery == 4000
        server.refused.clear()
        assert sent(server, driver, HOLD) == [*STOPPED, *BLOCKED]


def test_a_charge_without_effect_is_given_up_and_tried_only_a_few_times():
    with controlled(solar=0) as (driver, server, advance):
        for attempt in range(plugin.ATTEMPTS):
            driver.apply(CHARGE, {})
            server.forced = 0
            advance(1)
            advance(plugin.START_S)
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert server.writes == STOPPED
            driver.apply(HOLD, {})
            advance(plugin.RETRY_S)
            assert driver.grid_charge_available is (attempt < plugin.ATTEMPTS - 1)


def test_a_charge_that_works_again_clears_the_failed_attempts():
    with controlled(solar=0) as (driver, server, advance):
        driver.failures = plugin.ATTEMPTS - 1
        driver.apply(CHARGE, {})
        advance(5)
        assert driver.failures == 0


@pytest.mark.parametrize('power,soc,highest', [(1500, 500, 1000), (0, 960, 1000), (0, 760, 800)])
def test_a_cold_or_nearly_full_battery_may_take_less(power, soc, highest):
    with controlled({30014: soc, 30085: highest}, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = power
        for _ in range(100):
            advance(10)
            assert sent(server, driver, CHARGE) == []
        # Each command asks once whether another control has taken over; the reason only every few minutes.
        asked = [request[:2] for request in server.requests]
        assert asked.count((3, 40029)) <= 105 and asked.count((4, 30085)) <= 7


@pytest.mark.parametrize('register', [40032, 40031, 40029])
@pytest.mark.parametrize('before', [HOLD, CHARGE])
def test_a_charging_step_that_is_not_carried_out_is_not_taken_for_another_control(register, before):
    with controlled(holdings={40031: 0}, solar=0) as (driver, server, advance):
        for command in (before, HOLD):
            driver.apply(command, {})
            advance(plugin.SETTLE_S)
        server.ignored[register] = 100
        with pytest.raises(GridChargeUnavailable):
            for _ in range(100):
                driver.apply(BatteryCommand('grid_charge', 2000), {})
                advance(5)
        server.ignored.clear()
        for _ in range(3):
            driver.apply(HOLD, {})
            advance(plugin.SETTLE_S)
        assert server.holdings[40029] == 0 and server.battery == 0


def test_a_charging_power_acknowledged_but_not_carried_out_is_written_again():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.ignored[40032] = 1
        for _ in range(80):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
            advance(5)
        assert server.battery == 6000 and driver.charging == 6000


def test_a_battery_that_takes_far_more_than_commanded_is_stopped():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 7000
        advance(1)
        advance(plugin.START_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.holdings[40029] == 0


@pytest.mark.parametrize('register,words', [(40031, [5]), (40032, [0, 1000])])
def test_another_control_that_takes_over_a_charge_is_reported_and_left_alone(register, words):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.write(register, words)
        advance(1)
        advance(plugin.START_S)
        fails(driver, CHARGE, 'forcible_foreign')
        release_fails(driver, 'forcible_foreign')
        assert server.holdings[40029] == 1


@pytest.mark.parametrize('solar', [0, 3000])
def test_a_charge_ended_at_the_device_is_not_started_again_at_once(solar):
    with controlled(solar=solar) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.write(40029, [0])
        advance(1)
        advance(plugin.SETTLE_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert not driver.grid_charge_available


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
            fails(driver, command, 'power_limits_invalid')
        release_fails(driver, 'power_limits_invalid')
        assert not server.writes and driver.limits_held is held


def test_a_charge_nobody_remembers_is_also_told_by_the_operating_mode():
    with controlled(solar=0) as (driver, server, advance):
        lost_memory(driver)
        driver.apply(HOLD, {})
        driver.held_settings = {}
        server.inputs[30003] = 7
        advance(5)
        fails(driver, HOLD, 'power_limits_invalid')


def test_unreadable_marks_end_when_the_device_has_nothing_in_effect():
    with controlled() as (driver, server, _):
        driver.limits_held = None
        assert released(server, driver) == [] and driver.limits_held is False


def test_remembered_values_that_are_incomplete_do_not_stop_the_release():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.write(40029, [0])
        advance(5)
        restarted(driver)
        driver.held_settings = {'remote_mode': 0}
        driver.apply(HOLD, {})
        given_back(driver, advance)
        assert server.limit(40032) == 8000 and server.limit(40034) == 9000 and server.holdings[40162] == 0


@pytest.mark.parametrize('register', [40034, 40032])
def test_a_reduction_that_is_never_carried_out_is_reported_also_while_the_commands_go_on_changing(register):
    with controlled(solar=0, house=100) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 5000, 5000), {})
        server.ignored[register] = 10**6
        with patch.object(command_record, 'report_plugin_read') as report:
            for step in range(500):
                watts = 4000 - step % 7 * 200
                driver.apply(BatteryCommand('limits', *((watts, 5000) if register == 40032 else (5000, watts))), {})
                advance(11)
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed'
            # The battery follows again: the notice ends.
            server.ignored.clear()
            for _ in range(80):
                driver.apply(BatteryCommand('limits', 3000, 3000), {})
                advance(11)
            assert report.call_args.kwargs['error'] is None and server.limit(register) == 3000


def test_commands_that_change_all_the_time_behind_a_late_display_are_no_failure():
    with controlled(solar=0, house=100) as (driver, server, advance):
        server.delay = 300
        with patch.object(command_record, 'report_plugin_read') as report:
            for step in range(400):
                driver.apply(BatteryCommand('limits', 8000, 4000 - step % 7 * 200), {})
                advance(11)
            assert all(call.kwargs['error'] is None for call in report.call_args_list)
        assert [value for register, value in server.writes if register == 40162] == [1]


def test_a_power_the_device_refused_is_not_taken_for_an_own_one():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.refused[40032, 6000] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        server.refused.clear()
        for register, words in ((40032, [0, 6000]), (40031, [4]), (40029, [1])):
            server.write(register, words)
        advance(5)
        server.writes.clear()
        fails(driver, HOLD, 'forcible_foreign')
        assert not server.writes and server.battery == 6000


@pytest.mark.parametrize('before', [HOLD, CHARGE])
def test_a_charge_is_neither_started_nor_raised_by_old_measurements(before):
    with controlled(solar=0) as (driver, server, _):
        driver.apply(before, {})
        server.writes.clear()
        server.errors[30003] = 6
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('grid_charge', 6000), {})
        assert not server.writes
        if before is CHARGE:
            # The running one goes on, and may be lowered.
            driver.apply(CHARGE, {})
            assert sent(server, driver, BatteryCommand('grid_charge', 3000)) == [(40032, 3000)]


@pytest.mark.parametrize('state', [2, 3, 7])
def test_a_plant_with_a_fault_takes_no_new_command_but_is_given_back(state):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.inputs[30051] = state
        advance(5)
        server.writes.clear()
        # An empty answer is no proof that the fault is over.
        server.empty[30051] = 1
        for command in (FREE, CHARGE, BatteryCommand('grid_charge', 8000)):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {})
            assert failure.value.reason == 'storage_fault' and pauses_control(failure.value)
        driver.apply(HOLD, {})
        assert not server.writes
        assert released(server, driver) == GIVEN_BACK


def test_a_plant_that_does_not_tell_its_state_is_controlled():
    with controlled() as (driver, server, _):
        server.errors[30051] = 2
        assert sent(server, driver, HOLD) == BLOCKED


def test_a_plant_that_cannot_tell_its_state_right_now_gets_no_new_command_but_keeps_the_charge():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.writes.clear()
        server.errors[30051] = 4
        fails(driver, BatteryCommand('grid_charge', 6000), 'rejected')
        assert not server.writes and server.battery == 4000


def test_the_state_of_the_plant_is_only_asked_for_before_something_is_sent():
    with controlled() as (driver, server, advance):
        for _ in range(5):
            driver.apply(HOLD, {})
            advance(11)
        assert server.requests.count((4, 30051, 1)) == 1


def test_a_missing_battery_power_neither_clears_nor_confirms_an_excess():
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(5)
        for step in range(20):
            server.forced = -0x80000000 if step % 2 else -3000
            advance(11)
            if step < 12:
                driver.apply(HOLD, {})
        fails(driver, HOLD, 'readback_mismatch')


@pytest.mark.parametrize('values', [{30014: 0xFFFF}, {30085: 0xFFFF}, {30085: 0xFFFF, 30014: 960}])
def test_a_missing_state_of_charge_or_upper_limit_does_not_end_every_check(values):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.inputs.update(values)
        server.forced = 0
        advance(5)
        advance(plugin.START_S)
        if values.get(30014) == 960:
            # Nearly full: little power is normal.
            driver.apply(CHARGE, {})
            assert server.holdings[40029] == 1
        else:
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})


def test_a_charge_is_not_judged_without_a_battery_power():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.forced = 0
        advance(5)
        server.forced = -0x80000000
        advance(plugin.START_S)
        driver.apply(CHARGE, {})
        assert server.holdings[40029] == 1


@pytest.mark.parametrize('soc', [500, 990])
def test_a_battery_that_discharges_despite_a_charge_is_noticed_also_when_nearly_full(soc):
    with controlled(solar=0) as (driver, server, advance):
        server.inputs[30014] = soc
        driver.apply(CHARGE, {})
        server.forced = -2000
        advance(5)
        advance(plugin.START_S)
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.holdings[40029] == 0


def test_an_end_of_the_charge_the_device_refuses_leaves_the_command_unconfirmed():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.refused[40029, 0] = 4
        for _ in range(3):
            fails(driver, HOLD, 'rejected')
        release_fails(driver, 'rejected')
        server.refused.clear()
        assert sent(server, driver, HOLD)[:1] == [(40029, 0)] and server.battery <= 0


@pytest.mark.parametrize('cycle', [2.6, 11])
def test_every_deadline_holds_with_the_cycles_of_a_real_home_assistant(cycle):
    with controlled(solar=0, house=3000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for _ in range(int(600 / cycle)):
            driver.apply(CHARGE, {})
            advance(cycle)
        server.writes.clear()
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


@pytest.mark.parametrize('remembered', [True, False])
def test_nothing_is_sent_again_after_the_release_while_something_else_drives_the_battery(remembered):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        if not remembered:
            driver.held_settings = {}
        server.ignored[40034] = 1
        driver.release({})
        server.write(40031, [5])
        server.write(40029, [1])
        server.writes.clear()
        for _ in range(4):
            advance(plugin.SETTLE_S)
        assert not server.writes and driver.limits_held is True
        # Its end is what the limits of the user have waited for.
        server.write(40029, [0])
        given_back(driver, advance)
        assert server.limit(40034) == 9000


def test_a_repetition_after_the_release_whose_answer_gets_lost_is_sent_again_and_does_not_count():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.ignored[40034] = 1
        driver.release({})
        server.refused[40034] = 'lost'
        server.ignored[40034] = 100
        for _ in range(3000):
            advance(5)
        # Every six minutes, not with every look; the connection sends an unanswered command twice.
        assert 80 < server.writes.count((40034, 9000)) < 90 and not driver.record.tries[40034]
        server.refused.clear()
        server.ignored.clear()
        given_back(driver, advance)
        assert server.limit(40034) == 9000


def test_a_limit_the_user_raises_after_the_release_is_not_measured_against_the_former_one():
    with controlled(holdings={40162: 1, 40035: 2000}, solar=0, house=5000) as (driver, server, advance):
        driver.apply(HOLD, {})
        given_back(driver, advance)
        assert server.limit(40034) == 2000
        server.write(40034, [0, 9000])
        for _ in range(40):
            advance(5)
        driver.apply(FREE, {})
        assert driver.deviation is None


def test_a_fault_also_stops_what_is_left_of_a_command():
    with controlled(solar=0) as (driver, server, _):
        server.refused[40162, 1] = 4
        fails(driver, HOLD, 'rejected')
        server.refused.clear()
        server.writes.clear()
        server.inputs[30051] = 2
        fails(driver, HOLD, 'storage_fault')
        assert not server.writes


def test_another_control_that_takes_over_while_the_end_of_a_charge_is_missing_is_left_alone():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.ignored[40029] = 1
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        assert 40029 not in driver.record.sent
        server.write(40031, [5])
        server.writes.clear()
        fails(driver, HOLD, 'forcible_foreign')
        assert not server.writes and server.holdings[40029] == 1


# One check before every series of writes, one order of them, and the limits of the user also for a charge.

@pytest.mark.parametrize('ignored', [[40029], [40029, 40031]])
def test_the_charging_limit_is_not_raised_before_the_end_of_a_charge_shows(ignored):
    for end in (lambda driver: driver.apply(HOLD, {}), lambda driver: driver.apply(FREE, {}),
                lambda driver: driver.release({})):
        with controlled(solar=0) as (driver, server, advance):
            driver.apply(CHARGE, {})
            server.ignored.update(dict.fromkeys(ignored, 2))
            for _ in range(200):
                end(driver)
                assert server.holdings[40029] == 0 or server.limit(40032) == 4000
                advance(5)
            assert server.holdings[40029] == 0
            # Then the rest follows, also after a release.
            assert server.limit(40032) == 8000
            given_back(driver, advance)
            assert settings(server) == {40032: 8000, 40034: 9000, 40162: 0}


def test_the_charging_limit_is_raised_at_once_when_the_end_of_a_charge_shows():
    for end in (HOLD, None):
        with controlled(solar=0) as (driver, server, advance):
            driver.apply(CHARGE, {})
            advance(5)
            driver.apply(end, {}) if end else driver.release({})
            assert server.limit(40032) == 8000 and server.holdings[40029] == 0


@pytest.mark.parametrize('active,power', [(1, 1200), (0, 4000)])
def test_a_charge_from_the_grid_keeps_to_the_limit_of_the_user(active, power):
    with controlled(holdings={40033: 1200, 40162: active}, solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        assert server.battery == power
        advance(5)
        driver.apply(BatteryCommand('grid_charge', 8000), {})
        assert server.battery == (power if active else 8000)


@pytest.mark.parametrize('change,reason', [
    (lambda server: server.inputs.update({30051: 2}), 'storage_fault'),
    (lambda server: server.inputs.update({30014: 0xFFFF}), 'invalid_response'),
    (lambda server: server.set(30037, 0x7FFFFFFF), 'invalid_response'),
    (lambda server: server.inputs.update({30009: 1}), 'backup_operation'),
    (lambda server: server.write(40031, [5]), 'forcible_foreign'),
])
def test_an_interrupted_start_is_only_finished_after_the_same_check(change, reason):
    with controlled(solar=0) as (driver, server, _):
        server.refused[40029] = 6
        with pytest.raises(ModbusError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        if reason == 'forcible_foreign':
            server.write(40029, [1])
        change(server)
        server.writes.clear()
        fails(driver, CHARGE, reason)
        assert not server.writes


@pytest.mark.parametrize('command', [HOLD, CHARGE, BatteryCommand('limits', 3000, 3000)])
@pytest.mark.parametrize('values,reason', [
    ({30051: 2}, 'storage_fault'), ({30014: 0xFFFF}, 'invalid_response'), ({30009: 1}, 'backup_operation')])
def test_a_plant_that_was_never_commanded_is_not_marked_nor_written_to_when_the_check_fails(command, values, reason):
    with controlled(holdings={40035: 0, 40162: 1}, solar=0) as (driver, server, _):
        server.inputs.update(values)
        fails(driver, command, reason)
        assert driver.limits_held is False
        driver.release({})
        # Not even the limit another control has left behind.
        assert not server.writes and server.limit(40034) == 0


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('limits', 3000, 3000), BatteryCommand('grid_charge', 2000)])
def test_a_control_that_has_taken_over_a_running_charge_is_not_switched_off_by_any_command(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.write(40031, [5])
        server.writes.clear()
        fails(driver, command, 'forcible_foreign')
        assert not server.writes and server.holdings[40029] == 1


def test_another_control_is_noticed_before_a_limit_is_written_although_the_mode_shows_late():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.mode_delay = 60
        server.write(40031, [5])
        server.write(40029, [1])
        advance(5)
        assert server.inputs[30003] == 0
        server.writes.clear()
        fails(driver, FREE, 'forcible_foreign')
        assert not server.writes


@pytest.mark.parametrize('spoil', [lambda server: server.inputs.update({30014: 0xFFFF}),
                                   lambda server: setattr(server, 'forced', 0x7FFFFFFF)])
def test_senseless_measurements_start_and_raise_nothing_but_let_a_charge_be_lowered_and_ended(spoil):
    with controlled(solar=0) as (driver, server, _):
        spoil(server)
        server.balance()
        fails(driver, CHARGE, 'invalid_response')
        assert not server.writes and driver.limits_held is False
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        spoil(server)
        server.balance()
        server.writes.clear()
        fails(driver, BatteryCommand('grid_charge', 6000), 'invalid_response')
        assert not server.writes
        assert sent(server, driver, BatteryCommand('grid_charge', 2000)) == [(40032, 2000)]
        with pytest.raises(DeviceReadError):
            driver.apply(HOLD, {})
        assert server.holdings[40029] == 0


@pytest.mark.parametrize('mode', [1, 2])
def test_a_mode_the_user_chooses_right_after_a_charge_is_not_ended_by_the_next_one(mode):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        advance(5)
        server.inputs[30003] = mode
        advance(5)
        server.writes.clear()
        assert not driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable) as failure:
            driver.apply(CHARGE, {})
        assert failure.value.reason == 'grid_charge_mode' and not server.writes


def test_a_power_nobody_here_has_sent_is_foreign_also_after_a_restart_once_the_own_one_is_proven():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        restarted(driver)
        driver.apply(CHARGE, {})
        for _ in range(80):
            advance(5)
            driver.apply(CHARGE, {})
        server.write(40032, [0, 2222])
        server.writes.clear()
        fails(driver, CHARGE, 'forcible_foreign')
        assert not server.writes


def test_a_lower_limit_does_not_wait_because_the_device_refused_a_raise_before():
    with controlled(solar=0, house=5000) as (driver, server, advance):
        # The battery gives no more at the moment, so the raise has time.
        server.set(30049, 500)
        driver.apply(BatteryCommand('limits', 8000, 1000), {})
        server.refused[40034] = 4
        driver.apply(BatteryCommand('limits', 8000, 3000), {})
        server.refused.clear()
        driver.release({})
        assert server.limit(40034) == 9000
        driver.apply(BatteryCommand('limits', 8000, 3000), {})
        assert server.limit(40034) == 3000


@pytest.mark.parametrize('power,battery,works', [(250, 0, False), (250, 250, True), (100, 0, False), (100, 95, True),
                                                 (300, 60, False), (4000, 95, False)])
def test_a_small_charge_without_effect_is_noticed_too(power, battery, works):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('grid_charge', power), {})
        server.forced = battery
        advance(5)
        advance(plugin.START_S)
        if works:
            driver.apply(BatteryCommand('grid_charge', power), {})
            assert server.holdings[40029] == 1
        else:
            with pytest.raises(GridChargeUnavailable):
                driver.apply(BatteryCommand('grid_charge', power), {})


def test_a_value_that_shows_is_not_written_again_because_its_answer_was_lost():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(plugin.SETTLE_S)
        server.refused.update(dict.fromkeys((40032, 40034, 40162), 'lost'))
        server.writes.clear()
        for _ in range(400):
            try:
                driver.release({})
            except ModbusError:
                pass
            advance(5)
        # Once each, twice by the connection itself.
        assert server.writes == [(40034, 9000)] * 2 + [(40162, 0)] * 2 and driver.limits_held is False


def test_a_release_another_control_holds_up_is_reported_and_leaves_its_settings():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.ignored[40034] = 1
        driver.release({})
        server.write(40031, [5])
        server.write(40029, [1])
        server.writes.clear()
        with patch.object(command_record, 'report_plugin_read') as report:
            for _ in range(0, 1790, 5):
                advance(5)
            assert all(call.kwargs['error'] is None for call in report.call_args_list)
            for _ in range(0, 3600, 5):
                advance(5)
            assert report.call_args.kwargs['error'].reason == 'settings_unconfirmed' and not server.writes
            server.write(40029, [0])
            given_back(driver, advance)
            assert report.call_args.kwargs['error'] is None and server.limit(40034) == 9000


@pytest.mark.parametrize('ignored,writes', [(10**6, 60), (1, 4)])
def test_a_notice_does_not_come_and_go_and_few_writes_follow_while_every_answer_gets_lost(ignored, writes):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.ignored[40034] = ignored
        driver.release({})
        server.refused[40034] = 'lost'
        server.writes.clear()
        with patch.object(command_record, 'report_plugin_read') as report:
            for _ in range(0, 3 * 3600, 5):
                advance(5)
        states = [call.kwargs['error'] is not None for call in report.call_args_list]
        assert states == sorted(states) and states[-1] == (ignored > 1) == driver.limits_held
        assert len(server.writes) <= writes


@pytest.mark.parametrize('command', [HOLD, None])
def test_the_charging_limit_follows_soon_when_the_end_of_a_charge_shows_a_little_late(command):
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.delay = 8
        for _ in range(4):
            driver.apply(command, {}) if command else driver.release({})
            advance(5)
        assert server.limit(40032) == 8000 and server.holdings[40029] == 0


def test_the_power_and_mode_may_show_a_moment_after_they_were_written():
    with controlled(solar=0) as (driver, server, _):
        server.delay, answer = 3, driver.connection.holdings

        def slowly(*request):
            server.tick(1)
            return answer(*request)
        with patch.object(driver.connection, 'holdings', slowly):
            driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('mode,reason', [(7, 'forcible_foreign'), (9, 'storage_mode')])
def test_a_mode_that_began_since_the_last_look_is_noticed_before_a_limit_is_written(mode, reason):
    with controlled(solar=0) as (driver, server, advance):
        advance(5)
        server.inputs[30003] = mode
        fails(driver, BatteryCommand('limits', 3000, 3000), reason)
        assert not server.writes and driver.limits_held is False


def test_after_a_restart_a_limit_is_no_lower_one_as_long_as_nobody_knows_the_present_one():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        restarted(driver)
        server.inputs[30051] = 2
        server.writes.clear()
        fails(driver, BatteryCommand('limits', 3000, 3000), 'storage_fault')
        assert not server.writes


def test_a_raise_does_not_wait_when_another_control_may_have_changed_the_limit():
    with controlled(solar=0, house=5000) as (driver, server, _):
        server.set(30049, 500)
        driver.apply(BatteryCommand('limits', 8000, 1000), {})
        server.refused[40034] = 4
        driver.apply(BatteryCommand('limits', 8000, 3000), {})
        server.refused.clear()
        server.write(40031, [5])
        server.write(40029, [1])
        fails(driver, HOLD, 'forcible_foreign')
        server.write(40029, [0])
        server.write(40034, [0, 0])
        driver.apply(BatteryCommand('limits', 8000, 3000), {})
        assert server.limit(40034) == 3000


def test_the_end_of_a_charge_is_not_sent_again_when_only_its_mode_was_refused():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.refused[40031] = 4
        driver.apply(HOLD, {})
        assert server.holdings[40029] == 0
        with patch.object(driver.connection, 'command', wraps=driver.connection.command) as command:
            for _ in range(3):
                driver.apply(HOLD, {})
        assert not command.called


def test_after_a_restart_the_power_of_a_charge_that_does_not_end_is_left_as_it_is():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        restarted(driver)
        server.ignored[40029] = 1
        assert (40032, 0) not in sent(server, driver, HOLD) and server.limit(40032) == 4000


def test_a_power_beyond_the_limits_that_another_control_wants_is_left_alone():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.mode_delay = 10**6
        server.write(40031, [5])
        server.write(40029, [1])
        server.forced = -3000
        advance(5)
        advance(plugin.REPEAT_S)
        server.writes.clear()
        fails(driver, HOLD, 'forcible_foreign')
        assert not server.writes


@pytest.mark.parametrize('own', [{}, {40162: 1}])
def test_a_block_is_not_set_again_during_backup(own):
    with controlled(holdings=own, solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.inputs[30009] = 1
        advance(5)
        for _ in range(3):
            fails(driver, HOLD, 'backup_operation')
            assert server.limit(40034) == 9000
            advance(5)


def test_a_charging_limit_the_device_refuses_after_a_charge_is_not_sent_with_every_look():
    with controlled(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.delay, server.refused[40032] = 8, 4
        driver.release({})
        with patch.object(driver.connection, 'command', wraps=driver.connection.command) as command:
            for _ in range(0, 1800, 5):
                advance(5)
        assert 1 <= sum(call.args[0] == 40032 for call in command.call_args_list) <= 6 and driver.limits_held is True
        server.refused.clear()
        given_back(driver, advance)
        assert server.limit(40032) == 8000


def test_a_limit_whose_answer_was_lost_is_no_lower_one():
    with controlled(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[40034] = 'lost'
        with pytest.raises(ModbusError):
            driver.apply(BatteryCommand('limits', 8000, 3000), {})
        server.refused.clear()
        server.inputs[30051] = 2
        fails(driver, BatteryCommand('limits', 8000, 3000), 'storage_fault')


@pytest.mark.parametrize('enabled', [True, False])
def test_a_grid_meter_the_user_has_switched_off_is_not_offered(enabled):
    with sigenergy(grid_meter_enabled=enabled) as (driver, _):
        assert driver.nameplate().grid_meter is (True if enabled else None)
