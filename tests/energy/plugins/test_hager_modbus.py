"""Hager flow: measurements over a local emulator of the energy manager; nothing is ever written."""
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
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


def test_without_the_grid_meter_grid_and_house_are_left_to_others():
    with hager(grid_meter_enabled=False) as (driver, server):
        server.values[HOUSE] = [0x8000, 0]
        assert powers(driver.read({}, NOW)) == {'solar': 3000}
        assert not driver.provides_site_consumption and driver.connection.problems == {}
        assert GRID not in {request[2] for request in server.requests}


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
        assert {problem['address'] for problem in driver.connection.problems.values()} == {register}
        server.values[register] = usual
        driver.read({}, NOW)
        assert driver.connection.problems == {}


@pytest.mark.parametrize('registers', [(0,), (SOC, BATTERY, PV, HOUSE)])
def test_an_answer_of_only_zeros_is_a_brief_failure(registers):
    with hager() as (driver, server):
        before = dict(server.values)
        server.values.update({register: [0] * len(server.values[register]) for register in registers})
        with pytest.raises(DeviceReadError):
            driver.read({}, NOW)
        server.values = before
        assert driver.read({}, NOW).soc == 55


def test_an_empty_battery_at_night_is_a_reading():
    with hager() as (driver, server):
        server.values.update({SOC: [0], BATTERY: words(0), PV: words(0)})
        assert driver.read({}, NOW).soc == 0


@pytest.mark.parametrize('names', [{'model': 'XEM800'}, {'maker': 'E3/DC'}])
def test_other_devices_are_not_taken_for_a_hager_flow(names):
    with hager(**names) as (driver, _), pytest.raises(ModbusError) as caught:
        driver.read({}, NOW)
    assert caught.value.reason == 'device_identity'


def test_the_last_word_about_the_grid_stands_and_only_backup_pauses_the_control():
    with temporary_project_directory() as directory, hager() as (driver, server):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # A reading passes the site and its checks on the way to control.
        config.battery = site = DeviceSite(None, [{
            'id': 'storage', 'name': 'Storage', 'kind': 'battery', 'plugin': 'hager_modbus', 'grid_source': True,
            'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 3000, 'parameters': {'host': '192.0.2.4'}}])
        site.devices = site.batteries = [(site.devices[0][0], driver)]
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        seen = []
        # One look a minute: grid operation lasts, backup without a new word becomes unknown and goes on pausing.
        for minute, state in enumerate((0, 2, 0, 3, 4, 1, 4, 0, 3, 2, 9)):
            now = NOW + timedelta(minutes=minute)
            server.values[BACKUP] = [state]
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, minute*60)
            seen.append((app.backup_paused, supply_view(app.power_supply, now)['state']))
        assert seen == [(False, 'unsupported'), *[(False, 'grid')]*4, *[(True, 'backup')]*2, *[(True, 'unknown')]*2,
                        *[(False, 'grid')]*2]


def test_a_backup_state_that_is_refused_later_leaves_the_last_one():
    with hager() as (driver, server):
        driver.read({}, NOW)
        server.errors[BACKUP] = 2
        assert [driver.read({}, NOW).power_supply.mode for _ in range(2)] == ['grid']*2


@pytest.mark.parametrize('code', [1, 2, 3])
def test_a_device_without_the_backup_register_is_asked_once(code):
    with hager() as (driver, server):
        server.errors[BACKUP] = code
        for _ in range(3):
            reading = driver.read({}, NOW)
            assert (reading.soc, reading.power_supply, driver.connection.diagnostics['failure']) == (55, None, None)
        assert [request[2] for request in server.requests].count(BACKUP) == 1


def test_a_busy_device_is_asked_for_the_backup_state_again():
    with hager() as (driver, server):
        server.errors[BACKUP] = 6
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
