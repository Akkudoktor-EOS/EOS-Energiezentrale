"""Which changes of the configuration keep a total the same meter, through the options a flow really stores."""
import json
from types import SimpleNamespace

from custom_components.eos_energiezentrale.bridge.configuration import options_from
from custom_components.eos_energiezentrale.bridge.energy_slices import plugin_defaults, site_scopes
from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.devices import device_rows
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
