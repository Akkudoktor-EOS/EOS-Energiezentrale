"""Limits set on a storage are remembered across a restart, so that an open release is completed."""
from contextlib import contextmanager
import json
import logging
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.fleet import FleetController, create_controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.views.status import view_state
from helpers.common import DEFAULTS, NOW, temporary_project_directory
from helpers.controller import definitions
from helpers.victron_modbus import command, gx, target

NATIVE = {2705: 60, 2704: 450}


@pytest.fixture
def plant():
    """A simulated GX and the data directory of an installation that is started again and again."""
    with temporary_project_directory() as directory, gx() as (_driver, server, params):
        def start(**options):
            values = {**DEFAULTS, 'battery_type': 'victron_modbus', 'battery_parameters': json.dumps(params), **options}
            return create_controller(Mock(), values, directory)
        yield SimpleNamespace(start=start, server=server, params=params, file=directory / 'held_limits.json')


@contextmanager
def without_ess_service(driver):
    original = driver.client.read

    def read(address, count):
        if address == 2716:
            raise ModbusError('rejected', exception_code=10, reason='rejected')
        return original(address, count)
    with patch.object(driver.client, 'read', side_effect=read):
        yield


def limits(server):
    return {address: server.registers[address] for address in NATIVE}


def interrupted(plant, **options):
    """Limits were set, then Home Assistant ended without a release (power cut)."""
    driver = plant.start(**options).control_battery_driver()
    driver.apply(command('grid_charge', 2000, 0), {})
    assert limits(plant.server) != NATIVE
    driver.close()


def test_after_a_power_cut_the_limits_are_restored_even_with_control_off_and_without_the_ess_service(plant):
    interrupted(plant)
    app = plant.start()
    driver = app.config.battery
    assert not app.armed and app.owned
    with without_ess_service(driver):
        app.retry_release({}, NOW)
        assert limits(plant.server) == NATIVE
        # The setpoint is still unknown: visible as unconfirmed and tried again.
        assert app.owned and app.error_details['release']['reason'] == 'ess_service_missing'
    app.retry_release({}, NOW)
    assert not app.owned and 'release' not in app.errors
    assert target(plant.server) == plant.params.get('release_setpoint', 50)
    assert not plant.start().owned


def test_an_open_release_is_completed_after_control_was_disabled_in_the_plugin_options(plant):
    interrupted(plant)
    plant.params['control_enabled'] = False
    app = plant.start()
    with without_ess_service(app.config.battery):
        app.retry_release({}, NOW)
        assert app.owned and 'release' in app.errors
    app.retry_release({}, NOW)
    assert limits(plant.server) == NATIVE
    assert not app.owned and 'release' not in app.errors
    assert json.loads(plant.file.read_text(encoding='utf-8')) == {'devices': []}
    writes = len(plant.server.writes)
    plant.start().config.battery.release({})  # Nothing is held any more: the GX is left alone.
    assert len(plant.server.writes) == writes


@pytest.mark.parametrize('missing', ['release_charge_current', 'release_discharge_power'])
def test_an_open_release_without_release_values_stays_unconfirmed_and_writes_nothing(plant, missing):
    interrupted(plant)
    value = plant.params.pop(missing)
    plant.params['control_enabled'] = False
    writes = len(plant.server.writes)
    app = plant.start()
    app.retry_release({}, NOW)
    assert app.owned and 'release' in app.errors
    assert len(plant.server.writes) == writes
    assert len(json.loads(plant.file.read_text(encoding='utf-8'))['devices']) == 1
    plant.params[missing] = value
    app = plant.start()
    app.retry_release({}, NOW)
    assert limits(plant.server) == NATIVE and not app.owned


def test_a_gx_that_never_got_limits_is_not_touched_after_a_restart(plant):
    driver = plant.start().config.battery
    with without_ess_service(driver), pytest.raises(ModbusError):
        driver.apply(command('grid_charge', 2000, 0), {})
    assert not plant.file.exists()
    driver = plant.start().config.battery
    with without_ess_service(driver):
        driver.release({})
    assert not plant.server.writes


def test_the_mark_is_on_the_medium_before_the_first_command_and_not_written_again(plant):
    synced = []
    with patch.object(os, 'fsync', side_effect=lambda _: synced.append(len(plant.server.writes))):
        driver = plant.start().config.battery
        for watts in (2000, 2500, 3000):
            driver.apply(command('grid_charge', watts, 0), {})
        assert synced and set(synced) == {0}
        assert json.loads(plant.file.read_text(encoding='utf-8')) == {'devices': [driver.device_key]}
        held = len(synced)
        driver.release({})
        driver.release({})
    assert len(synced) == 2 * held  # Stored once more, after the last register was restored.
    assert set(synced[held:]) == {len(plant.server.writes)}
    assert json.loads(plant.file.read_text(encoding='utf-8')) == {'devices': []}


@pytest.mark.parametrize('content', ['', '{"devices": [1]}', '[]', '{}'])
def test_an_unreadable_file_leaves_the_release_unconfirmed_without_writing(plant, content, caplog):
    plant.file.write_text(content, encoding='utf-8')
    with caplog.at_level(logging.WARNING):
        app = plant.start()
    assert 'held_limits unreadable' in caplog.text and plant.params['host'] not in caplog.text
    driver = app.config.battery
    with without_ess_service(driver), pytest.raises(ModbusError):
        driver.release({})
    assert not plant.server.writes
    errors = app.visible_errors(NOW)
    assert 'notice.held_limits' in [row['message'] for row in view_state({'errors': errors}, NOW)['notices']]
    driver.release({})  # Complete with the service: the file is valid again.
    assert json.loads(plant.file.read_text(encoding='utf-8')) == {'devices': []}
    assert 'held_limits' not in app.visible_errors(NOW)


def test_a_full_or_read_only_medium_does_not_stop_control_and_is_tried_again(plant, caplog):
    app = plant.start()
    driver = app.config.battery
    with patch.object(os, 'fsync', side_effect=OSError(28, 'No space left on device')), caplog.at_level(logging.WARNING):
        for watts in (2000, 2500):
            driver.apply(command('grid_charge', watts, 0), {})
    assert limits(plant.server) != NATIVE
    assert caplog.text.count('held_limits not_stored') == 1
    assert 'held_limits' in app.visible_errors(NOW)
    with without_ess_service(driver):
        for _ in range(2):  # The first one finds the service gone, the repetition restores the limits.
            with pytest.raises(ModbusError):
                driver.release({})
    assert limits(plant.server) == NATIVE  # Known in this run even without the file.
    driver.apply(command('grid_charge', 2000, 0), {})
    assert 'held_limits' not in app.visible_errors(NOW)
    assert json.loads(plant.file.read_text(encoding='utf-8')) == {'devices': [driver.device_key]}


def test_every_storage_of_a_group_has_its_own_mark(plant):
    with gx() as (_driver, other, params):
        rows = [{'id': name, 'name': name, 'kind': 'battery', 'plugin': 'victron_modbus', 'parameters': values,
                 'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 3000, 'grid_source': index == 0}
                for index, (name, values) in enumerate((('one', plant.params), ('two', params)))]
        members = [driver for _, driver in plant.start(devices=json.dumps(rows)).config.battery.batteries]
        members[1].hold_limits(True)
        app = plant.start(devices=json.dumps(rows))
        assert [driver.limits_held for _, driver in app.config.battery.batteries] == [False, True]
        assert app.owned
        app.retry_release({}, NOW)
        assert not app.owned and json.loads(plant.file.read_text(encoding='utf-8')) == {'devices': []}


def test_a_site_with_several_vehicles_completes_the_open_release_too(plant):
    vehicles = json.dumps(definitions())
    interrupted(plant, vehicles=vehicles)
    app = plant.start(vehicles=vehicles)
    assert isinstance(app, FleetController) and not app.armed and app.owned
    app.retry_release({}, NOW)
    assert limits(plant.server) == NATIVE and not app.owned


def test_a_configuration_without_the_mark_starts_as_before():
    with temporary_project_directory() as directory:
        app = Controller(Mock(), Configuration(dict(DEFAULTS), Mock(), directory))
        assert not app.owned and 'held_limits' not in app.visible_errors(NOW)
        assert not (directory / 'held_limits.json').exists()


def test_the_settings_a_device_had_before_come_back_after_a_restart_until_the_release(plant):
    driver = plant.start().config.battery
    driver.hold_limits(True, {'max_charge_power': 1060})
    driver.hold_limits(True)  # Repeated without settings: the known ones stay.
    assert json.loads(plant.file.read_text(encoding='utf-8')) == {
        'devices': [driver.device_key], 'settings': {driver.device_key: {'max_charge_power': 1060}}}
    again = plant.start().config.battery
    assert again.limits_held and dict(again.held_settings) == {'max_charge_power': 1060}
    again.hold_limits(False)
    assert not again.held_settings and json.loads(plant.file.read_text(encoding='utf-8')) == {'devices': []}


@pytest.mark.parametrize('settings', ['[]', '{"KEY": []}', '{"KEY": {"max_charge_power": "1060"}}',
                                      '{"KEY": {"max_charge_power": true}}'])
def test_unusable_settings_are_dropped_and_the_mark_stays(plant, settings):
    key = plant.start().config.battery.device_key
    plant.file.write_text(f'{{"devices": ["{key}"], "settings": {settings.replace("KEY", key)}}}', encoding='utf-8')
    driver = plant.start().config.battery
    assert driver.limits_held is True and not driver.held_settings
