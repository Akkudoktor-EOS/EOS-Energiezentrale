"""Which changes of the configuration make another meter of an energy total, and which do not."""
import json

import pytest

from custom_components.eos_energiezentrale.energy.measurements.scopes import GRID_METER, SCHEME, Editions, scopes

ALL = {'solar', 'grid_import', 'grid_export', 'load', 'house', GRID_METER}


def device(identity, plugin='fronius_modbus', kind='battery', grid=False, **parameters):
    return {'id': identity, 'name': identity, 'kind': kind, 'plugin': plugin, 'grid_source': grid, 'parameters': parameters}


def car(identity, **parameters):
    return {'id': identity, 'wallbox_type': 'generic', 'wallbox_parameters': parameters}


HOME = {'devices': [device('primary', grid=True, host='192.0.2.1', unit_id=1)], 'vehicles': [car('first', power='sensor.box')],
        'heat_entity': 'sensor.heat'}


def changed(**options):
    before, after = scopes(HOME, defaults), scopes({**HOME, **options}, defaults)
    assert before.keys() == after.keys() == ALL
    return {name for name in ALL if before[name] != after[name]}


def defaults(plugin):
    return {'grid_meter_unit_id': 200, 'grid_meter_invert': False, 'unit_id': 1} if plugin == 'fronius_modbus' else {}


@pytest.mark.parametrize('options, names', [
    # Another PV inverter: the PV and everything the balance derives from it.
    ({'devices': [*HOME['devices'], device('roof', 'generic', 'inverter', solar='sensor.roof')]}, {'solar', 'load', 'house'}),
    ({'pv_entity': 'sensor.pv'}, {'solar', 'load', 'house'}),
    ({'vehicles': [*HOME['vehicles'], car('second', power='sensor.box_2')]}, {'load', 'house'}),
    ({'vehicles': []}, {'load', 'house'}),
    ({'heat_entity': 'sensor.other_heat'}, {'house'}),
    ({'grid_entity': 'sensor.grid'}, {'grid_import', 'grid_export', 'load', 'house'}),
    ({'devices': [device('primary', grid=True, host='192.0.2.1', unit_id=1, grid_meter_invert=True)]}, ALL)])
def test_other_sources_are_another_meter(options, names):
    assert changed(**options) == names


@pytest.mark.parametrize('options', [
    # The same device under another address, renamed, or saved again with its defaults.
    {'devices': [device('primary', grid=True, host='192.0.2.99', port=1502, unit_id=1.0)]},
    {'devices': [{**HOME['devices'][0], 'name': 'Battery', 'capacity_wh': 5000}]},
    {'devices': [device('primary', grid=True, host='192.0.2.1', unit_id=1, grid_meter_unit_id=200.0, grid_meter_invert=False)]},
    {'devices': json.dumps(HOME['devices'])},
    {'vehicles': [car('first', power='sensor.box', password='changed', status='sensor.other_status')]},
    # A counter makes the same energy more accurate.
    {'grid_import_energy_entity': 'sensor.import_total', 'load_energy_entity': 'sensor.house_only'},
    {'house_entity': 'sensor.house', 'price_entity': 'sensor.price'}])
def test_the_same_sources_stay_the_same_meter(options):
    assert changed(**options) == set()


def test_the_unit_of_a_victron_meter_names_its_counters_not_the_measured_power():
    def site(**parameters):
        return scopes({**HOME, 'devices': [device('primary', 'victron_modbus', grid=True, host='192.0.2.1', **parameters)]})
    without, first, second = site(), site(grid_meter_unit_id=30), site(grid_meter_unit_id=31)
    assert {name for name in ALL if first[name] != second[name]} == {GRID_METER}
    # Without the unit there is no counter at all, and the power is the same.
    assert GRID_METER not in without and all(without[name] == first[name] for name in without)


def test_pv_a_device_reads_in_addition_is_another_meter():
    def site(**parameters):
        return scopes({**HOME, 'devices': [device('primary', 'victron_modbus', grid=True, host='192.0.2.1', **parameters)]},
                      lambda plugin: {'dc_pv_enabled': True, 'ac_pv_output_enabled': False, 'control_enabled': False})
    plain = site()
    # A stored default and what only controls the device say nothing new.
    assert site(dc_pv_enabled=True, ac_pv_output_enabled=False, control_enabled=True) == plain
    for more in ({'ac_pv_output_enabled': True}, {'dc_pv_enabled': False}):
        other = site(**more)
        # The device is the grid meter as well, and a device is told apart as a whole.
        assert {name for name in plain if plain[name] != other[name]} == ALL - {GRID_METER}


@pytest.mark.parametrize('before, after', [
    # A default a saved form fills in, also where it names a sensor.
    ({}, {'power': 'sensor.default_power', 'current': 'number.default_current'}),
    # What a wallbox is controlled with, and what it reports back about that.
    ({'power': 'sensor.box'}, {'power': 'sensor.box', 'enable': 'switch.box', 'current': 'input_number.box_current',
                               'phases': 'sensor.box_phases', 'plugged': 'binary_sensor.box_plugged'}),
    ({'power': 'sensor.box', 'current': 'number.one'}, {'power': 'sensor.box', 'current': 'number.other'})])
def test_what_controls_a_wallbox_or_is_filled_in_by_a_form_is_no_other_meter(before, after):
    def site(parameters):
        return scopes({**HOME, 'vehicles': [car('first', **parameters)]},
                      lambda plugin: {'power': 'sensor.default_power', 'current': 'number.default_current'})
    assert site(before) == site(after)
    assert site(before) != site({**before, 'power': 'sensor.another_box'})


def test_the_names_of_the_devices_in_the_configuration_say_nothing_about_the_sources():
    # The single wallbox of an older installation gets a name of its own with a second vehicle without a wallbox.
    single = {**HOME, 'vehicles': '[]', 'wallbox_type': 'generic', 'wallbox_parameters': json.dumps({'power': 'sensor.box'})}
    assert scopes(single) == scopes({**HOME, 'vehicles': [car('vehicle1', power='sensor.box'), {'id': 'second', 'wallbox_type': 'none'}]})
    renamed = [{**HOME['devices'][0], 'id': 'other'}]
    assert scopes(HOME) == scopes({**HOME, 'devices': renamed})
    # Two wallboxes that measure the same way are still two.
    assert scopes({**HOME, 'vehicles': [car('a', power='sensor.box'), car('b', power='sensor.box')]}) != scopes(HOME)


def test_the_first_counter_of_a_grid_meter_has_no_number():
    def site(**parameters):
        return scopes({**HOME, 'devices': [device('primary', 'victron_modbus', grid=True, host='192.0.2.1', **parameters)]})
    editions = Editions()
    assert editions.follow(site(), {}) == [] and GRID_METER not in editions.numbers()
    # An existing installation names the unit of its meter: its first counters, not other ones.
    assert editions.follow(site(grid_meter_unit_id=30), {}) == [] and editions.numbers()[GRID_METER] == 1
    assert editions.follow(site(grid_meter_unit_id=31), {}) == [GRID_METER] and editions.numbers()[GRID_METER] == 2
    # A meter that was taken out continues when the same one comes back; another one is another meter.
    restored = Editions(editions.state())
    assert restored.follow(site(), {}) == [] and restored.numbers()[GRID_METER] == 2
    assert Editions(restored.state()).follow(site(grid_meter_unit_id=31), {}) == []
    assert Editions(restored.state()).follow(site(grid_meter_unit_id=32), {}) == [GRID_METER]


def test_the_first_power_of_the_heat_pump_makes_the_first_house_total():
    home = {key: value for key, value in HOME.items() if key != 'heat_entity'}
    editions = Editions()
    assert editions.follow(scopes(home), {}) == [] and 'house' not in editions.numbers()
    assert editions.follow(scopes(HOME), {}) == [] and editions.numbers()['house'] == 1
    assert editions.follow(scopes({**HOME, 'heat_entity': 'sensor.other_heat'}), {}) == ['house']


@pytest.mark.parametrize('fingerprint', ['0123456789abcdef', '2:0123456789abcdef'])
def test_fingerprints_made_in_a_former_way_are_taken_over_without_a_new_meter(fingerprint):
    assert not fingerprint.startswith(SCHEME)
    former = {name: [fingerprint, 2] for name in scopes(HOME)}
    editions = Editions(former)
    assert editions.follow(scopes(HOME), {}) == []
    assert set(editions.numbers().values()) == {2}
    # From then on a change counts again.
    assert editions.follow(scopes({**HOME, 'heat_entity': 'sensor.other_heat'}), {}) == ['house']


def test_a_single_device_and_wallbox_of_the_plain_options_count_too():
    plain = {'battery_type': 'generic', 'battery_parameters': json.dumps({'grid': 'sensor.grid'}), 'wallbox_type': 'generic',
             'wallbox_parameters': json.dumps({'power': 'sensor.box'})}
    first = scopes(plain)
    assert scopes({**plain, 'wallbox_type': 'none'})['load'] != first['load']
    assert scopes({**plain, 'battery_parameters': json.dumps({'grid': 'sensor.other'})})[GRID_METER] != first[GRID_METER]


def test_an_edition_rises_with_each_change_and_never_falls_behind_the_known_sensors():
    editions = Editions()
    # The first run and a lost state change nothing, but take over the number Home Assistant knows.
    assert editions.follow({'solar': SCHEME + 'a', 'load': SCHEME + 'x'}, {'solar': 3}) == []
    assert editions.numbers() == {'solar': 3, 'load': 1}
    editions = Editions(json.loads(json.dumps(editions.state())))
    assert editions.follow({'solar': SCHEME + 'b', 'load': SCHEME + 'x'}, {'solar': 3}) == ['solar']
    assert editions.follow({'solar': SCHEME + 'b', 'load': SCHEME + 'x'}, {'solar': 4}) == []
    assert editions.numbers() == {'solar': 4, 'load': 1}


@pytest.mark.parametrize('state', [{'solar': ['a', 0]}, {'solar': ['a', True]}, {'solar': [1, 1]}, {'solar': 'a'}])
def test_a_damaged_edition_is_rejected(state):
    with pytest.raises((ValueError, TypeError)):
        Editions(state)
