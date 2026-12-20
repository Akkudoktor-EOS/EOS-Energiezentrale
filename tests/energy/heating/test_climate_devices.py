"""Climate device settings: every rejection names its field; discovery offers heating-capable entities."""
import pytest

from custom_components.eos_energiezentrale.energy.heating.climate_devices import (
    DEFAULTS, MAX_DEVICES, candidates, levels, suggested_fans, validate_device, validate_devices,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError

BASE = {'entity': 'climate.living', 'room_entity': 'sensor.room'}


def rejection(row):
    with pytest.raises(BackendError) as caught:
        validate_device(row) if not isinstance(row, list) else validate_devices(row)
    return caught.value.reason, tuple(caught.value.fields)


@pytest.mark.parametrize(('row', 'expected'), [
    ('climate.living', ('unknown_fields', ('devices',))),
    ({**BASE, 'colour': 'red'}, ('unknown_fields', ('devices',))),
    ({'room_entity': 'sensor.room'}, ('invalid_type', ('entity',))),
    ({**BASE, 'entity': 'switch.living'}, ('invalid_type', ('entity',))),
    ({**BASE, 'entity': 'climate.Living'}, ('invalid_type', ('entity',))),
    ({'entity': 'climate.living'}, ('invalid_type', ('room_entity',))),
    ({**BASE, 'room_entity': 'binary_sensor.room'}, ('invalid_type', ('room_entity',))),
    ({**BASE, 'occupancy_entity': 'sensor.occupancy'}, ('invalid_type', ('occupancy_entity',))),
    ({**BASE, 'nominal_w': 100}, ('out_of_range', ('nominal_w',))),
    ({**BASE, 'nominal_w': True}, ('out_of_range', ('nominal_w',))),
    ({**BASE, 'nominal_w': 'big'}, ('out_of_range', ('nominal_w',))),
    ({**BASE, 'nominal_w': float('nan')}, ('out_of_range', ('nominal_w',))),
    ({**BASE, 'sensor_offset_k': 12}, ('out_of_range', ('sensor_offset_k',))),
    ({**BASE, 'hold_c': 40}, ('out_of_range', ('hold_c',))),
    ({**BASE, 'manual_c': 2}, ('out_of_range', ('manual_c',))),
    ({**BASE, 'gap_boost_k': -1}, ('out_of_range', ('gap_boost_k',))),
    ({**BASE, 'plan_max_age_min': 1}, ('out_of_range', ('plan_max_age_min',))),
    ({**BASE, 'manual_pause_min': 1000}, ('out_of_range', ('manual_pause_min',))),
    ({**BASE, 'reheat_w': 0}, ('out_of_range', ('reheat_w',))),
    ({**BASE, 'reheat_w': 1500.0, 'boost_w': 900.0}, ('out_of_range', ('boost_w', 'reheat_w'))),
    # The derived boost power (1400 W) must not undercut a chosen reheat power.
    ({**BASE, 'reheat_w': 1500.0}, ('out_of_range', ('boost_w', 'reheat_w'))),
    ({**BASE, 'repeat_min': 3}, ('out_of_range', ('repeat_min',))),
    ({**BASE, 'repeat_min': 300}, ('out_of_range', ('repeat_min',))),
    ({**BASE, 'repeat_min': True}, ('out_of_range', ('repeat_min',))),
    ({**BASE, 'hvac_mode': 'Heat Cool'}, ('invalid_type', ('hvac_mode',))),
    ({**BASE, 'fan_high': 'Max\n'}, ('invalid_type', ('fan_high',))),
    ({**BASE, 'fan_quiet': 7}, ('invalid_type', ('fan_quiet',))),
    ([BASE, BASE], ('duplicate_device', ('entity',))),
    ([{'entity': f'climate.unit{index}', 'room_entity': 'sensor.room'} for index in range(MAX_DEVICES + 1)],
     ('too_many_devices', ('devices',))),
])
def test_every_rejection_names_its_field_and_reason(row, expected):
    assert rejection(row) == expected


def test_the_devices_are_a_list():
    with pytest.raises(BackendError) as caught:
        validate_devices({'entity': 'climate.living'})
    assert (caught.value.reason, caught.value.fields) == ('invalid_type', ['devices'])


def test_a_device_keeps_every_setting_after_validation():
    device = validate_device(BASE)
    assert device.keys() == DEFAULTS.keys()
    assert validate_device(device) == device
    assert validate_devices([device, {'entity': 'climate.bedroom', 'room_entity': 'sensor.room'}])[1]['entity'] == 'climate.bedroom'


def test_the_thresholds_follow_the_rated_power_unless_set():
    assert levels(validate_device(BASE)) == (800.0, 1400.0)
    assert levels(validate_device({**BASE, 'nominal_w': 3500})) == (1400.0, 2450.0)
    assert levels(validate_device({**BASE, 'reheat_w': 600, 'boost_w': 1000})) == (600.0, 1000.0)


@pytest.mark.parametrize(('modes', 'expected'), [
    (['Auto', 'Min', 'Medium', 'Max'], ('Max', 'Min')),
    (['auto', 'low', 'medium', 'high'], ('high', 'low')),
    (['Auto', 'Quiet', 'Strong'], ('Strong', 'Quiet')),
    (['1', '2', '3'], ('', '')),
    ([], ('', '')),
    (None, ('', '')),
])
def test_fan_suggestions_only_name_unambiguous_modes(modes, expected):
    assert suggested_fans(modes or []) == expected


def climate(modes, **attributes):
    return {'state': 'heat', 'attributes': {'hvac_modes': modes, 'friendly_name': 'Unit', **attributes}}


def test_discovery_offers_climate_entities_with_a_heating_mode_only():
    states = {
        'climate.split': climate(['off', 'heat', 'cool'], fan_modes=['Auto', 'Max'], min_temp=16, max_temp=30,
                                 target_temp_step=1, supported_features=1 | 8, assumed_state=True),
        'climate.cooler': climate(['off', 'cool']),
        'climate.gone': {'state': 'unavailable', 'attributes': {}},
        'climate.broken': {'state': 'heat', 'attributes': {'hvac_modes': 'heat'}},
        'sensor.room': {'state': '20', 'attributes': {'device_class': 'temperature', 'unit_of_measurement': '°C'}},
        'sensor.power': {'state': '5', 'attributes': {'device_class': 'power'}},
        'binary_sensor.occupancy': {'state': 'on', 'attributes': {'device_class': 'occupancy', 'friendly_name': 'Occupancy'}},
        'binary_sensor.door': {'state': 'off', 'attributes': {'device_class': 'door'}},
        'input_boolean.home': {'state': 'on', 'attributes': {}},
    }
    found = candidates(states, configured=['climate.split'])
    assert [row['entity'] for row in found['climate']] == ['climate.split']
    split = found['climate'][0]
    assert (split['configured'], split['assumed_state'], split['setpoint'], split['minimum_c'], split['step']) == (True, True, True, 16.0, 1.0)
    assert (split['suggested_fan_high'], split['suggested_fan_quiet']) == ('Max', '')
    assert [row['entity'] for row in found['temperature']] == ['sensor.room']
    assert [row['entity'] for row in found['occupancy']] == ['binary_sensor.occupancy', 'input_boolean.home']


def test_a_unit_that_only_sets_a_temperature_range_is_marked_as_not_controllable():
    found = candidates({'climate.range': climate(['heat'], supported_features=2)})
    assert found['climate'][0]['setpoint'] is False
