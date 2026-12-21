"""A grid sensor that counts export as positive is turned where it is read; everything after sees import positive."""
from copy import deepcopy

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS, GROUPS
from custom_components.eos_energiezentrale.energy.measurements.sources import resolve_sources
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryReading, Measurement
from custom_components.eos_energiezentrale.energy.sdk.states import reading
from custom_components.eos_energiezentrale.flow.validation import validate_options

from helpers.common import NOW
from helpers.controller import state
from helpers.plugins import provider

OPTIONS = {**DEFAULTS, 'grid_entity': 'sensor.grid'}
TURNED = {**OPTIONS, 'grid_power_sign': 'export_positive'}


def grid(options, row, **more):
    _, rows, report = resolve_sources(options, {'sensor.grid': row, **more}, (), NOW)
    return rows['sensor.grid'], report


def test_existing_installations_and_the_default_keep_the_sensor_as_it_is():
    assert DEFAULTS['grid_power_sign'] == 'import_positive'
    for options in (OPTIONS, {k: v for k, v in OPTIONS.items() if k != 'grid_power_sign'},
                    {**OPTIONS, 'grid_power_sign': 'unknown'}):
        row, _ = grid(options, state(-1500))
        assert reading({'sensor.grid': row}, 'sensor.grid', NOW, 'power', 45) == -1500


@pytest.mark.parametrize('value, unit, expected', [(-1500, 'W', 1500), (1500, 'W', -1500), (0, 'W', 0),
                                                   (1.5, 'kW', -1500), (-0.25, 'kW', 250)])
def test_the_reading_has_import_positive_in_watts_whatever_the_sensor_unit(value, unit, expected):
    row, _ = grid(TURNED, state(value, unit))
    assert reading({'sensor.grid': row}, 'sensor.grid', NOW, 'power', 45) == pytest.approx(expected)
    # The unit is the sensor's own: the conversion to watts is the one it always was.
    assert row['attributes']['unit_of_measurement'] == unit


def test_time_stamps_availability_and_the_report_do_not_depend_on_the_sign():
    for row in (state(-1500), state('unavailable'), state('unknown'), {'state': None, 'attributes': {}}):
        turned, report_turned = grid(TURNED, deepcopy(row))
        plain, report_plain = grid(OPTIONS, deepcopy(row))
        assert report_turned == report_plain
        assert turned.get('last_reported') == plain.get('last_reported')
        assert turned.get('last_updated') == plain.get('last_updated')
    # A state that is no number stays as it is.
    assert grid(TURNED, state('unavailable'))[0]['state'] == 'unavailable'


def test_the_states_of_home_assistant_are_not_changed():
    states = {'sensor.grid': state(-1500)}
    before = deepcopy(states)
    _, rows, _ = resolve_sources(TURNED, states, (), NOW)
    assert states == before
    assert rows['sensor.grid']['state'] != before['sensor.grid']['state']


def test_a_row_is_turned_once_however_often_it_is_resolved():
    """A fleet hands the rows it has read to its vehicle controllers, which resolve them again."""
    _, first, _ = resolve_sources(TURNED, {'sensor.grid': state(-1500)}, (), NOW)
    _, second, _ = resolve_sources(TURNED, first, (), NOW)
    assert reading(second, 'sensor.grid', NOW, 'power', 45) == 1500
    # Also for a vehicle controller with neutral options: it just reads what it is given.
    _, third, _ = resolve_sources(OPTIONS, second, (), NOW)
    assert reading(third, 'sensor.grid', NOW, 'power', 45) == 1500


def test_only_the_grid_sensor_is_turned():
    _, rows, _ = resolve_sources({**TURNED, 'pv_entity': 'sensor.pv', 'house_entity': 'sensor.house'},
                                 {'sensor.grid': state(-1500), 'sensor.pv': state(2500), 'sensor.house': state(900)}, (), NOW)
    assert (rows['sensor.pv']['state'], rows['sensor.house']['state']) == ('2500', '900')


def test_a_device_plugin_reports_the_grid_with_import_positive_and_is_not_turned():
    sample = BatteryReading(50, 0, 0, measurements={'grid': Measurement(-1000, NOW)})
    options = {**TURNED, 'grid_entity': ''}
    _, rows, report = resolve_sources(options, {}, ((provider(), sample),), NOW)
    assert rows['@plugin:grid']['state'] == -1000
    assert report['sources']['grid']['source']['type'] == 'plugin'


def test_a_grid_sensor_that_is_missing_is_reported_as_before():
    _, rows, report = resolve_sources(TURNED, {}, (), NOW)
    assert report['sources']['grid']['available'] is False
    assert report['sources']['grid']['reason'] == 'state_unavailable'
    assert 'sensor.grid' not in rows


def test_the_option_is_one_of_the_two_signs_and_part_of_the_house_measurements():
    assert 'grid_power_sign' in GROUPS['house_sensors']
    for sign in ('import_positive', 'export_positive'):
        assert validate_options({**DEFAULTS, 'grid_power_sign': sign}) is None
    for invalid in ('positive', '', None, True, 1):
        with pytest.raises(ValueError, match='grid power sign'):
            validate_options({**DEFAULTS, 'grid_power_sign': invalid})
    assert validate_options({k: v for k, v in DEFAULTS.items() if k != 'grid_power_sign'}) is None
