"""A new installation starts without preset sensor entities."""
import pytest

from custom_components.eos_energiezentrale.config_flow import schema_for
from custom_components.eos_energiezentrale.const import DEFAULTS, GROUPS
from custom_components.eos_energiezentrale.flow.validation import validate_options


def test_new_installations_start_without_preset_sensor_entities():
    entities = [key for key in GROUPS['house_sensors'] if key.endswith('_entity')]
    assert entities and all(DEFAULTS[key] == '' for key in entities)
    # The sensor step therefore suggests nothing; the user picks the own entities.
    fields = {str(key): key for key in schema_for('house_sensors', DEFAULTS).schema}
    assert all(not (fields[key].description or {}).get('suggested_value') for key in entities)


def test_the_house_energy_meter_is_an_optional_sensor_that_can_be_cleared():
    chosen = {**DEFAULTS, 'house_energy_entity': 'sensor.house_energy'}
    assert validate_options(chosen) is None
    assert validate_options({key: value for key, value in DEFAULTS.items() if key != 'house_energy_entity'}) is None
    # A cleared field is missing in the answer; the form must not put the old meter back.
    assert 'house_energy_entity' not in schema_for('house_sensors', chosen)({key: value for key, value in DEFAULTS.items()
        if key in ('grid_power_sign', 'heat_load_scale', 'backup_active_state', 'backup_inactive_state')})
    for invalid in ('switch.house', 'sensor', None, 5):
        with pytest.raises(ValueError, match='house energy meter'):
            validate_options({**DEFAULTS, 'house_energy_entity': invalid})
