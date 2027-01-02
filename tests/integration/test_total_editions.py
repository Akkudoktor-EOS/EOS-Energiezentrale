"""Which changes of the configuration keep a total the same meter, through the options a flow really stores."""
import json
from types import SimpleNamespace

import pytest

from custom_components.eos_energiezentrale.bridge.configuration import options_from
from custom_components.eos_energiezentrale.bridge.energy_slices import plugin_defaults, site_scopes
from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.devices import battery_driver, device_rows
from custom_components.eos_energiezentrale.energy.control.fleet import vehicle_options
from custom_components.eos_energiezentrale.energy.eos.meters import meter_keys
from custom_components.eos_energiezentrale.energy.measurements.scopes import Editions, scopes

HOUSE = {'pv_entity': 'sensor.pv', 'grid_entity': 'sensor.grid', 'heat_entity': 'sensor.heat'}


def subentry(kind, data):
    return SimpleNamespace(subentry_type=kind, data=data)


def changed(before, after):
    first, second = site_scopes(before), site_scopes(after)
    return sorted(name for name in first if first[name] != second.get(name))


def test_a_legacy_storage_saved_again_unchanged_stays_the_same_meter():
    """The default installation: battery_type 'fronius' with '{}' parameters (const.DEFAULTS). Opening
    "Reconfigure" turns it into a listed device (StorageFlow.loaded) with every default filled in."""
    legacy = {'battery_type': 'fronius', 'battery_parameters': '{}'}
    car = {'id': 'vehicle1', 'single': True, 'wallbox_type': 'generic', 'wallbox_parameters': {'power': 'sensor.box'}}
    before = options_from(HOUSE, {'a': subentry('storage', {'id': 'primary', 'name': '', 'legacy': legacy}),
                                  'b': subentry('vehicle', car)})
    # What StorageFlow.loaded makes of it before anything is changed on the page.
    row = {**device_rows({**DEFAULTS, **legacy, 'devices': 'null'})[0], 'id': 'primary', 'name': 'Speicher'}
    after = options_from(HOUSE, {'a': subentry('storage', row), 'b': subentry('vehicle', car)})
    assert changed(before, after) == []


def test_a_stored_default_entity_says_the_same_as_a_missing_one():
    """scopes._measured: "A stored default says the same as a missing one, as saving a form fills it in"."""
    car = lambda parameters: {**HOUSE, 'battery_type': 'none', 'wallbox_type': 'nrgkick',
                              'wallbox_parameters': json.dumps(parameters)}
    filled = {'power': 'sensor.nrgkick_id_4_gesamt_wirkleistung', 'status': 'sensor.nrgkick_id_4_status',
              'enable': 'switch.nrgkick_id_4_laden_aktiviert', 'current': 'number.nrgkick_id_4_ladestromstarke',
              'phases': 'number.nrgkick_id_4_phasenanzahl'}
    assert changed(car({}), car(filled)) == []


def test_entering_the_control_of_a_wallbox_is_no_other_meter():
    """The power sensor stays; only the entity the current is set with is entered later (control wanted)."""
    car = lambda **parameters: {**HOUSE, 'battery_type': 'none', 'vehicles': json.dumps([
        {'id': 'first', 'wallbox_type': 'generic', 'wallbox_parameters': {'power': 'sensor.box', **parameters}}])}
    assert changed(car(), car(current='number.box_current', enable='switch.box')) == []


def test_another_limit_entity_of_a_storage_is_no_other_meter():
    device = lambda **parameters: {**HOUSE, 'wallbox_type': 'none', 'devices': json.dumps([
        {'id': 'b', 'name': 'b', 'kind': 'battery', 'plugin': 'generic', 'grid_source': False,
         'parameters': {'soc': 'sensor.soc', 'battery_power': 'sensor.battery', **parameters}}])}
    assert changed(device(charge_limit='number.limit_a'), device(charge_limit='number.limit_b')) == []


def test_a_second_vehicle_without_a_wallbox_leaves_the_load_the_same_meter():
    """VehicleFlow.save_vehicle removes 'single' from the first vehicle when a second one is added."""
    first = {'id': 'vehicle1', 'single': True, 'name': 'E-Auto', 'wallbox_type': 'generic',
             'wallbox_parameters': {'power': 'sensor.box'}}
    second = {'id': 'second', 'name': 'Zweitwagen', 'wallbox_type': 'none'}
    before = options_from({**HOUSE, 'battery_type': 'none'}, {'a': subentry('vehicle', first)})
    after = options_from({**HOUSE, 'battery_type': 'none'}, {
        'a': subentry('vehicle', {key: value for key, value in first.items() if key != 'single'}),
        'b': subentry('vehicle', second)})
    assert changed(before, after) == []


HOME = {'pv_entity': 'sensor.pv', 'grid_entity': 'sensor.grid', 'battery_type': 'none', 'wallbox_type': 'none', 'heat_entity': ''}


def test_the_first_power_sensor_of_the_heat_pump_makes_the_first_house_total():
    editions = Editions()
    assert editions.follow(scopes(HOME, plugin_defaults), {}) == []
    # Without the power of the heat pump there is no 'house' total at all (EnergyTotals.add, meter_keys).
    assert 'house' not in meter_keys(lambda name: editions.numbers()[name], heat_measured=False)
    changed = editions.follow(scopes({**HOME, 'heat_entity': 'sensor.heat_pump_power'}, plugin_defaults), {})
    keys = meter_keys(lambda name: editions.numbers()[name], heat_measured=True)
    assert (changed, editions.numbers()['house'], keys['house']) == ([], 1, 'energiezentrale-house-emr')


@pytest.mark.parametrize('plugin, parameters', [
    ('huawei_modbus', {'host': '192.0.2.10'}), ('deye_modbus', {'host': '192.0.2.10'}),
    ('generic', {'soc': 'sensor.soc', 'battery_power': 'sensor.battery', 'grid': 'sensor.meter', 'solar': 'sensor.pv'})])
def test_a_legacy_storage_that_is_the_grid_meter_stays_the_same_meter_as_the_grid_meter_of_the_house(plugin, parameters):
    """Nothing else measures the grid. After its form was saved, the storage goes on doing so only with "grid
    meter of the house" ticked; without it the grid is no longer measured, which is another meter."""
    house = {'pv_entity': '', 'grid_entity': '', 'heat_entity': '', 'wallbox_type': 'none'}
    legacy = {'battery_type': plugin, 'battery_parameters': json.dumps(parameters)}
    before = options_from(house, {'a': subentry('storage', {'id': 'primary', 'name': '', 'legacy': legacy})})
    assert 'grid' in battery_driver(before, None).measurement_keys
    row = {**device_rows({**DEFAULTS, **legacy, 'devices': 'null'})[0], 'id': 'primary', 'name': 'Speicher'}
    ticked = options_from(house, {'a': subentry('storage', {**row, 'grid_source': True})})
    assert 'grid' in battery_driver(ticked, None).measurement_keys
    assert changed(before, ticked) == []
    assert {'grid_import', 'grid_export', 'load'} <= set(changed(before, options_from(house, {'a': subentry('storage', row)})))


def test_a_legacy_storage_that_does_not_measure_the_grid_is_told_as_no_grid_meter():
    house = {'pv_entity': '', 'grid_entity': '', 'heat_entity': '', 'wallbox_type': 'none'}
    legacy = {'battery_type': 'generic', 'battery_parameters': json.dumps({'soc': 'sensor.soc', 'battery_power': 'sensor.battery'})}
    before = options_from(house, {'a': subentry('storage', {'id': 'primary', 'name': '', 'legacy': legacy})})
    assert 'grid' not in battery_driver(before, None).measurement_keys
    row = {**device_rows({**DEFAULTS, **legacy, 'devices': 'null'})[0], 'id': 'primary', 'name': 'Speicher'}
    assert changed(before, options_from(house, {'a': subentry('storage', row)})) == []


def test_the_first_inverter_of_a_site_without_storage_leaves_the_load_the_same_meter():
    """PV and grid come from sensors of the house. Without a device the options still name the default storage
    plugin, which no one reads: an empty device list is a site without storage."""
    house = {'pv_entity': 'sensor.pv', 'grid_entity': 'sensor.grid', 'heat_entity': '', 'wallbox_type': 'none'}
    before = options_from(house, {})
    assert (before['devices'], before['battery_type']) == ('[]', 'fronius')
    inverter = {'id': 'roof', 'name': 'Roof', 'kind': 'inverter', 'plugin': 'generic', 'grid_source': False,
                'parameters': {'solar': 'sensor.roof', 'inverter_ac': 'sensor.roof_ac'}}
    assert changed(before, options_from(house, {'a': subentry('inverter', inverter)})) == []


def test_a_wallbox_of_an_old_vehicle_list_without_its_type_is_a_source_of_the_load():
    """``fleet.vehicle_options`` reads a vehicle row without 'wallbox_type' as an NRGkick."""
    def site(power):
        rows = [{'id': 'first', 'name': 'A', 'resource': 'ev1', 'wallbox_parameters': {'power': power}},
                {'id': 'second', 'name': 'B', 'resource': 'ev2', 'wallbox_type': 'generic',
                 'wallbox_parameters': {'power': 'sensor.b', 'status': 'sensor.b_status'}}]
        return options_from({'pv_entity': 'sensor.pv', 'grid_entity': 'sensor.grid', 'battery_type': 'none'},
                            {'a': subentry('vehicle', rows[0]), 'b': subentry('vehicle', rows[1])})
    assert [values['wallbox_type'] for _, values in vehicle_options(site('sensor.a'))] == ['nrgkick', 'generic']
    assert changed(site('sensor.a'), site('sensor.other')) == ['load']

