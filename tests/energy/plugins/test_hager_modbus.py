"""Hager flow: measurements over a local emulator of the energy manager; nothing is ever written."""
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, BatteryNameplate, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.failures import DeviceReadError
from custom_components.eos_energiezentrale.energy.sdk.power_supply import supply_view

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.hager_modbus import BACKUP, BATTERY, GRID, HOUSE, PV, SOC, hager, words


def powers(reading):
    return {key: item.value for key, item in reading.measurements.items()}


def test_a_reading_has_the_signs_of_the_energiezentrale():
    with hager() as (driver, server):
        reading = driver.read({}, NOW)
        assert (reading.soc, reading.charge, reading.discharge) == (55, 2000, 0)
        assert powers(reading) == {'solar': 3000, 'grid': -400, 'house_total': 600}
        assert {reading.soc_sample, reading.charge_sample, reading.discharge_sample} == {NOW}
        assert driver.provides_site_consumption and driver.device_key.endswith(':0')
        server.values.update({BATTERY: words(-1500), GRID: words(900)})
        reading = driver.read({}, NOW)
        assert (reading.charge, reading.discharge, powers(reading)['grid']) == (0, 1500, 900)
        # Address 0 throughout, not for the user to change, and reading only.
        assert 'unit_id' not in {field.key for field in driver.configuration}
        assert {request[:2] for request in server.requests} == {(0, 3)}


@pytest.mark.parametrize('house', [words(600), None])
def test_without_the_grid_meter_grid_and_house_are_left_to_others(house):
    with hager(grid_meter_enabled=False) as (driver, server):
        assert powers(driver.read({}, NOW)) == {'solar': 3000} and not driver.provides_site_consumption
        assert not {GRID, HOUSE} & {request[2] for request in server.requests}
        # Only an empty battery at night needs the house, to tell it from an empty answer.
        server.values.update({SOC: [0], BATTERY: words(0), PV: words(0), HOUSE: house})
        assert driver.read({}, NOW).soc == 0
        server.values[HOUSE] = words(0)
        driver.connection.absent.clear()
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        for values in {SOC: [40]}, {SOC: [0], BATTERY: words(-90)}:
            server.values.update(values)
            driver.read({}, NOW)


@pytest.mark.parametrize('register, value, missing', [
    (SOC, [0xFFFF], {'battery_soc'}), (BATTERY, [0x8000, 0], {'battery_charge', 'battery_discharge'}),
    (PV, [0xFFFF, 0xFFFF], {'solar'}), (HOUSE, words(-1), {'house_total'}), (GRID, [0x7FFF, 0xFFFF], {'grid'}),
])
def test_an_implausible_value_is_missing_and_says_where(register, value, missing):
    with hager() as (driver, server):
        usual, server.values[register] = server.values[register], value
        reading = driver.read({}, NOW)
        values = {'battery_soc': reading.soc, 'battery_charge': reading.charge, 'battery_discharge': reading.discharge,
                  **powers(reading)}
        assert {key for key, number in values.items() if number is None} == missing
        assert set(driver.connection.problems) == missing
        assert {(problem['address'], problem['max_age_s']) for problem in driver.connection.problems.values()} == {
            (register, 45 if register in (PV, GRID) else 120)}
        server.values[register] = usual
        driver.read({}, NOW)
        assert driver.connection.problems == {}


@pytest.mark.parametrize('grid, house, options, meter', [
    (-400, 600, {}, True), (900, 600, {}, True), (0, 600, {}, None), (-400, 0, {}, None), (-400, -1, {}, None),
    (-400, 600, {'grid_meter_enabled': False}, None),
])
def test_the_device_says_whether_it_measures_the_house(grid, house, options, meter):
    with hager(**options) as (driver, server):
        server.values.update({GRID: words(grid), HOUSE: words(house)})
        assert driver.nameplate() == BatteryNameplate(grid_meter=meter)
        assert not driver.connection.client.connected
        server.values[0] = [1] * 32
        driver.connection.identified_at = None
        with pytest.raises(ModbusError):
            type(driver)(None, {'host': '127.0.0.1', 'port': server.server_address[1]}).nameplate()


@pytest.mark.parametrize('values', [
    {0: [0] * 32}, {SOC: [0], **dict.fromkeys((BATTERY, PV, GRID, HOUSE), [0, 0])},
    {SOC: [0], **dict.fromkeys((BATTERY, PV, GRID), [0, 0]), HOUSE: words(-1)}])
def test_an_answer_of_only_zeros_is_a_brief_failure(values):
    with hager() as (driver, server):
        before = dict(server.values)
        server.values.update(values)
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        server.values = before
        assert driver.read({}, NOW).soc == 55


@pytest.mark.parametrize('house, value', [(words(300), 300), (words(-1), None)])
def test_an_empty_battery_at_night_is_a_reading(house, value):
    with hager() as (driver, server):
        server.values.update({SOC: [0], BATTERY: words(0), PV: words(0), HOUSE: house, GRID: words(300)})
        reading = driver.read({}, NOW)
        assert (reading.soc, powers(reading)) == (0, {'solar': 0, 'grid': 300, 'house_total': value})


@pytest.mark.parametrize('names', [{'model': 'XEM800'}, {'maker': 'E3/DC'}])
def test_other_devices_are_not_taken_for_a_hager_flow(names):
    with hager(**names) as (driver, _), pytest.raises(ModbusError) as caught:
        driver.read({}, NOW)
    assert caught.value.reason == 'device_identity'


@contextmanager
def controlled():
    """``look`` after some seconds: whether the control pauses, and the state of the grid it knows."""
    with temporary_project_directory() as directory, hager() as (driver, server):
        ha, clock = Mock(), [0]
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # A reading passes the site and its checks on the way to control.
        config.battery = site = DeviceSite(None, [{
            'id': 'storage', 'name': 'Storage', 'kind': 'battery', 'plugin': 'hager_modbus', 'grid_source': True,
            'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 3000, 'parameters': {'host': '192.0.2.4'}}])
        site.devices = site.batteries = [(site.devices[0][0], driver)]
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()

        def look(seconds=5):
            clock[0] += seconds
            now = NOW + timedelta(seconds=clock[0])
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, clock[0])
            return app.backup_paused, supply_view(app.power_supply, now)['state']
        yield look, server


def test_control_pauses_until_the_device_reports_grid_operation_again():
    with controlled() as (look, server):
        seen = []
        for state in 0, 3, 2, 1, 0, 3, 2, 4, 3, 2:
            server.values[BACKUP] = [state]
            seen.append(look(60))
        assert seen == [
            *[(False, 'unsupported')]*2, (False, 'grid'), *[(True, 'backup')]*2, (True, 'unknown'), (False, 'grid'),
            *[(True, 'unknown')]*2, (False, 'grid')]


@pytest.mark.parametrize('state', [0, 3, 9])
def test_a_state_without_a_word_about_the_grid_bridges_two_minutes_and_ends_no_pause(state):
    with controlled() as (look, server):
        look()
        server.values[BACKUP] = [state]
        assert [look(seconds) for seconds in (60, 55, 5, 60)] == [*[(False, 'grid')]*2, *[(True, 'unknown')]*2]
        server.values[BACKUP] = [2]
        assert look() == (False, 'grid')


@pytest.mark.parametrize('state, seen', [(1, (True, 'backup')), (4, (True, 'unknown')), (2, (False, 'grid'))])
def test_the_state_of_the_grid_arrives_although_a_measurement_fails(state, seen):
    with controlled() as (look, server):
        look()
        server.values[BACKUP], server.errors[SOC] = [state], 4
        assert look() == seen


def test_a_measurement_that_fails_is_reported_as_such_during_backup_as_well():
    with hager() as (driver, server):
        server.values[BACKUP], server.errors[SOC] = [0], 4
        with pytest.raises(ModbusError):
            driver.read({}, NOW)
        server.values[BACKUP] = [1]
        for seconds in 5, 60:
            assert driver.read({}, NOW+timedelta(seconds=seconds)).power_supply.mode == 'backup'
        assert [(row['code'], row['details']['address']) for row in driver.telemetry_status] == [
            ('plugin_read_failed', SOC)]


@pytest.mark.parametrize('code', [2, 3])
def test_a_backup_state_that_is_refused_later_gets_no_new_time_and_is_asked_again(code):
    with hager() as (driver, server):
        driver.read({}, NOW)
        server.errors[BACKUP] = code
        later = NOW+timedelta(seconds=60)
        for _ in range(2):
            supply = driver.read({}, later).power_supply
            assert (supply.mode, supply.sample) == ('grid', NOW)
        server.errors.clear()
        assert driver.read({}, later).power_supply.sample == later


@pytest.mark.parametrize('code', [1, 2, 3])
def test_a_device_without_the_backup_register_is_asked_once(code):
    with hager() as (driver, server):
        server.errors[BACKUP] = code
        for _ in range(3):
            reading = driver.read({}, NOW)
            assert (reading.soc, reading.power_supply, driver.connection.diagnostics['failure']) == (55, None, None)
        assert [request[2] for request in server.requests].count(BACKUP) == 1


@pytest.mark.parametrize('code', [4, 6])
def test_a_device_with_a_failure_is_asked_for_the_backup_state_again(code):
    with hager() as (driver, server):
        server.errors[BACKUP] = code
        with pytest.raises(ModbusError):
            driver.read({}, NOW)
        server.errors.clear()
        assert driver.read({}, NOW).power_supply.mode == 'grid'


def test_there_is_no_control():
    with hager() as (driver, server):
        for command in (BatteryCommand('limits', 1000, 0), BatteryCommand('grid_charge', 1000)):
            with pytest.raises(UnsupportedFeature):
                driver.apply(command, {})
        driver.release({})
        assert server.requests == []
