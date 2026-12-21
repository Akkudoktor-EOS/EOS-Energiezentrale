"""A SolarAssistant inverter is found by the ``unique_id`` of its entities and offered with what its control lacks."""
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import REGISTRIES
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS, WALLBOX_DRIVERS
from custom_components.eos_energiezentrale.flow import subentry_flows
from custom_components.eos_energiezentrale.flow.detect import (
    ASSISTANT_CURRENTS, ASSISTANT_SETTINGS, ASSISTANT_TARGETS, HIGH, LOW, STORAGE, DeviceRecord, EntityRecord, _assistant_settings,
    detect,
)
from custom_components.eos_energiezentrale.flow.device_pages import PLUGIN_TOPOLOGY
from custom_components.eos_energiezentrale.flow.plugin_choice import MAKERS
from custom_components.eos_energiezentrale.energy.plugins import solarassistant

PLUGINS = {'battery': REGISTRIES['battery'], 'wallbox': WALLBOX_DRIVERS}
SWITCHES = [f'grid_charge_point_{number}' for number in range(1, 7)]
UNITS = {'max_charge_current': 'A', 'max_discharge_current': 'A', 'max_grid_charge_current': 'A'}


def discovery(*, kind='voltage', skip=(), off=(), numbers=(1,), name='Test Hybrid', prefix='testbox'):
    """An invented device of the SolarAssistant discovery: three sensors and the settings of its inverters.

    ``skip`` leaves settings out, ``off`` has them disabled in the registry. The ids end in ``_inverter_<n>_<setting>``
    as the discovery makes them; the device name and the entity ids say nothing about SolarAssistant."""
    other = 'capacity' if kind == 'voltage' else 'voltage'
    devices = [DeviceRecord('hybrid', name, 'Test', 'Hybrid 5K')]
    entities = [
        EntityRecord('sensor.test_hybrid_battery_state_of_charge', 'hybrid', 'mqtt', 'battery', '%',
                     'Test Hybrid Battery state of charge', unique_id=f'{prefix}_battery_state_of_charge'),
        EntityRecord('sensor.test_hybrid_battery_power', 'hybrid', 'mqtt', 'power', 'W', 'Test Hybrid Battery power',
                     unique_id=f'{prefix}_battery_power'),
        EntityRecord('sensor.test_hybrid_battery_voltage', 'hybrid', 'mqtt', 'voltage', 'V', 'Test Hybrid Battery voltage',
                     unique_id=f'{prefix}_battery_voltage'),
    ]
    for number in numbers:
        for setting, domain in ASSISTANT_SETTINGS.items():
            if setting in skip or setting.startswith(ASSISTANT_TARGETS[other]):
                continue
            entities.append(EntityRecord(
                f'{domain}.test_hybrid_{setting}' + ('' if number == 1 else f'_{number}'), 'hybrid', 'mqtt', None,
                UNITS.get(setting), f'Test Hybrid {setting}', category='config', disabled=setting in off,
                unique_id=f'{prefix}_inverter_{number}_{setting}'))
    return devices, entities


def candidate(**options):
    (found,) = detect(*discovery(**options), registries=PLUGINS)[STORAGE]
    return found


def test_a_complete_discovery_is_one_storage_with_all_settings_and_the_control_on():
    found = candidate()
    assert (found.plugin, found.confidence, found.missing, found.disabled) == ('solarassistant', HIGH, (), ())
    assert found.values['soc'] == 'sensor.test_hybrid_battery_state_of_charge'
    assert found.values['battery_power'] == 'sensor.test_hybrid_battery_power'
    assert found.values['battery_voltage'] == 'sensor.test_hybrid_battery_voltage'
    assert found.values['control_enabled'] is True and found.values['target_control'] == 'voltage'
    entities = found.values['setting_entities']
    assert entities['max_charge_current'] == 'number.test_hybrid_max_charge_current'
    assert entities['grid_charge'] == 'select.test_hybrid_grid_charge'
    assert entities['grid_charge_point_4'] == 'switch.test_hybrid_grid_charge_point_4'
    assert entities['voltage_point_6'] == 'number.test_hybrid_voltage_point_6'
    assert not any(key.startswith('capacity_point') for key in entities)


def test_the_plugin_accepts_what_the_detection_fills_in():
    values = candidate().values
    driver = BATTERY_DRIVERS['solarassistant'](Mock(), values)
    assert driver.features.charge_limit and driver.features.grid_charge
    assert driver.ids['setting_voltage_point_1'] == values['setting_entities']['voltage_point_1']


def test_the_device_is_known_by_the_unique_id_not_by_its_name_or_the_entity_ids():
    found = candidate(name='Another name', prefix='x7')
    assert found.plugin == 'solarassistant' and found.values['control_enabled'] is True


@pytest.mark.parametrize('unique_id', [
    'testbox_register_max_charge_current',          # not the ending of the discovery
    'testbox_inverter_x_max_charge_current',        # no number of the inverter
    'testbox_inverter_1_max_charge_current_limit',  # another setting
    'local:host_inverter_1/max_charge_current',  # the official integration: slash instead of underscore
])
def test_only_the_ending_of_the_discovery_makes_a_setting(unique_id):
    row = EntityRecord('number.test_hybrid_max_charge_current', 'hybrid', 'mqtt', unique_id=unique_id)
    assert _assistant_settings([row]) is None
    assert _assistant_settings([EntityRecord(row.entity_id, 'hybrid', 'mqtt', unique_id='a_inverter_2_max_charge_current')]) == {
        'enabled': {'max_charge_current': row.entity_id}, 'disabled': set()}


@pytest.mark.parametrize('skip', [('max_discharge_current',), ('voltage_point_3', 'voltage_point_4'), ASSISTANT_CURRENTS])
def test_a_missing_required_setting_is_named_and_the_control_stays_off(skip):
    found = candidate(skip=skip)
    assert found.plugin == 'solarassistant' and found.confidence == LOW
    assert found.values['control_enabled'] is False
    assert set(found.missing) == set(skip)
    assert found.disabled == ()
    assert not set(skip) & set(found.values['setting_entities'])


def test_a_setting_turned_off_in_home_assistant_is_said_apart_from_a_missing_one():
    found = candidate(off=('max_charge_current', 'voltage_point_2'), skip=('max_grid_charge_current',))
    assert found.values['control_enabled'] is False
    assert set(found.disabled) == {'max_charge_current', 'voltage_point_2'}
    assert found.missing == ('max_grid_charge_current',)
    # A disabled entity has no state: it is no entity of the storage.
    assert 'max_charge_current' not in found.values['setting_entities']


def test_the_six_window_switches_come_all_or_not_at_all():
    found = candidate(skip=('grid_charge_point_2',))
    assert found.missing == ('grid_charge_point_2',) and found.values['control_enabled'] is False
    assert not any(key.startswith('grid_charge_point') for key in found.values['setting_entities'])
    # Without any switch the control works, but not the grid charge of the windows.
    found = candidate(skip=SWITCHES)
    assert found.missing == () and found.values['control_enabled'] is True
    driver = BATTERY_DRIVERS['solarassistant'](Mock(), found.values)
    assert driver.features.grid_charge  # through the select of the whole grid charge


def test_the_capacity_of_the_windows_is_taken_when_there_are_no_voltage_points():
    found = candidate(kind='capacity')
    assert found.values['target_control'] == 'capacity' and found.values['control_enabled'] is True
    assert 'capacity_point_1' in found.values['setting_entities'] and 'voltage_point_1' not in found.values['setting_entities']


def test_the_inverter_with_the_lowest_number_is_taken():
    found = candidate(numbers=(2, 1))
    assert found.values['setting_entities']['max_charge_current'] == 'number.test_hybrid_max_charge_current'
    found = candidate(numbers=(3, 2))
    assert found.values['setting_entities']['max_charge_current'] == 'number.test_hybrid_max_charge_current_2'


def test_a_setting_with_another_domain_is_no_setting():
    devices, entities = discovery()
    entities = [EntityRecord(row.entity_id.replace('number.', 'sensor.'), *(
        getattr(row, name) for name in ('device_id', 'platform', 'device_class', 'unit', 'name', 'key', 'category', 'disabled',
                                         'unique_id'))) if row.entity_id == 'number.test_hybrid_max_charge_current' else row
                for row in entities]
    (found,) = detect(devices, entities, registries=PLUGINS)[STORAGE]
    assert found.missing == ('max_charge_current',) and found.values['control_enabled'] is False


def test_without_the_plugin_in_the_registry_the_device_is_a_plain_storage():
    registry = {key: factory for key, factory in REGISTRIES['battery'].items() if key != 'solarassistant'}
    (storage,) = detect(*discovery(), registries={'battery': registry, 'wallbox': WALLBOX_DRIVERS})[STORAGE]
    assert storage.plugin == 'generic'


def test_the_settings_of_the_detection_are_those_of_the_plugin():
    assert ASSISTANT_SETTINGS == solarassistant.SETTING_DOMAINS
    assert ASSISTANT_CURRENTS == solarassistant.CURRENTS
    assert ASSISTANT_TARGETS == {kind: row[0] for kind, row in solarassistant.TARGETS.items()}


def test_the_maker_deye_offers_the_plugin_and_it_knows_its_topology():
    assert 'solarassistant' in MAKERS['deye'] and MAKERS['deye'][-1] == 'deye_modbus'
    assert PLUGIN_TOPOLOGY['solarassistant'] == 'hybrid'


def test_the_list_says_what_the_control_still_lacks(monkeypatch):
    monkeypatch.setattr('homeassistant.helpers.device_registry.async_get',
                        lambda hass: Mock(async_get=lambda device_id: None))
    texts = {'controls_incomplete': 'control incomplete: {parts}', 'controls_missing': 'not found: {settings}',
             'controls_disabled': 'turned off in Home Assistant: {settings}', STORAGE: 'Battery'}
    found = candidate(off=('max_charge_current',), skip=('max_discharge_current', 'voltage_point_1', 'voltage_point_2',
                                                          'voltage_point_3', 'voltage_point_4', 'voltage_point_5'))
    label = subentry_flows.found_label(None, found, texts)
    assert label.endswith('control incomplete: not found: max_discharge_current, voltage_point_1, voltage_point_2, '
                          'voltage_point_3 (+2); turned off in Home Assistant: max_charge_current)')
    assert subentry_flows.found_label(None, candidate(), texts).count('control incomplete') == 0
