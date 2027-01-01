from datetime import datetime, timedelta, timezone

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.sdk import Measurement
from custom_components.eos_energiezentrale.energy.measurements.slice_inputs import oldest, slice_inputs

NOW = datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)
EARLIER = NOW - timedelta(seconds=20)
LIVE = {'solar': 1200, 'grid': -300, 'battery_charge': 400, 'battery_discharge': 0, 'car': 0, 'heat': 500,
        'house_total': 900, 'house_total_measured': 880}
TIMES = dict.fromkeys(('solar', 'grid', 'house_total', 'heat', 'car', 'battery_charge', 'battery_discharge'), EARLIER)


def counter(value, unit='kWh', stamp=EARLIER):
    return {'state': value, 'attributes': {'unit_of_measurement': unit}, 'last_reported': stamp.isoformat()}


def test_every_reading_carries_the_report_time_of_its_source_and_a_plugin_time_wins():
    options = {**DEFAULTS, 'heat_entity': 'sensor.heat', 'house_entity': 'sensor.house'}
    result = slice_inputs(LIVE, TIMES, {}, options, NOW, {'battery_charge': NOW, 'car': None})
    assert result['time'] == NOW.isoformat() and result['counters'] == {}
    assert result['readings'] == {'solar': [1200, EARLIER.isoformat()], 'grid': [-300, EARLIER.isoformat()],
                                  'battery_charge': [400, NOW.isoformat()], 'battery_discharge': [0, EARLIER.isoformat()],
                                  'car': [0, EARLIER.isoformat()], 'heat': [500, EARLIER.isoformat()],
                                  # The measured total, not the one the balance replaced it with.
                                  'house_total': [880, EARLIER.isoformat()]}
    assert result['expected'] == ['solar', 'grid', 'battery_charge', 'battery_discharge', 'car', 'heat', 'house_total']


def test_a_site_without_wallbox_heat_pump_and_house_sensor_expects_only_its_sources():
    result = slice_inputs(LIVE, TIMES, {}, {**DEFAULTS, 'wallbox_type': 'none'}, NOW)
    assert result['expected'] == ['solar', 'grid', 'battery_charge', 'battery_discharge']
    assert result['readings']['car'] is None and result['readings']['heat'] is None


def test_a_reading_without_a_value_or_without_a_report_time_is_no_reading():
    result = slice_inputs({**LIVE, 'solar': None}, {**TIMES, 'grid': None, 'heat': 'yesterday'}, {},
                          {**DEFAULTS, 'heat_entity': 'sensor.heat'}, NOW)
    assert (result['readings']['solar'], result['readings']['grid'], result['readings']['heat']) == (None, None, None)


def test_a_configured_counter_sensor_wins_over_the_device_also_while_it_is_unavailable():
    devices = {'grid_import': ('meter', Measurement(8453.5, EARLIER)), 'car': ('box', None),
               'solar': ('inverter', Measurement(100., NOW))}
    result = slice_inputs(LIVE, TIMES, {}, {**DEFAULTS, 'pv_energy_entity': 'sensor.pv_total'}, NOW, None, devices)
    assert result['counters'] == {'grid_import': [8453.5, EARLIER.isoformat()], 'car': None, 'solar': None}
    assert result['counter_sources'] == {'grid_import': 'plugin:meter', 'car': 'plugin:box', 'solar': 'sensor:sensor.pv_total'}


def test_the_oldest_report_time_needs_every_time_to_be_known():
    assert oldest([NOW, EARLIER]) == EARLIER
    for times in ([NOW, None], [], [NOW, NOW.replace(tzinfo=None)], [NOW, 'now']):
        assert oldest(times) is None


def test_only_configured_counters_are_read_in_kwh_and_an_unavailable_one_stays_named():
    options = {**DEFAULTS, 'pv_energy_entity': 'sensor.pv_total', 'grid_import_energy_entity': 'sensor.import',
               'grid_export_energy_entity': 'sensor.export', 'car_energy_entity': 'sensor.wallbox_total',
               'heat_energy_entity': 'sensor.gone', 'load_energy_entity': 'sensor.house_only'}
    states = {'sensor.pv_total': counter('12345600', 'Wh'), 'sensor.import': counter('8.5', 'MWh', NOW),
              'sensor.export': counter('unavailable'), 'sensor.wallbox_total': counter('420.5', 'km')}
    assert slice_inputs(LIVE, TIMES, states, options, NOW)['counters'] == {
        'solar': [12345.6, EARLIER.isoformat()], 'grid_import': [8500, NOW.isoformat()],
        # Unavailable, a wrong unit, no state at all: the counter is configured but has no reading now.
        'grid_export': None, 'car': None, 'heat': None}


def test_a_wallbox_that_is_not_in_use_draws_nothing_and_a_silent_one_stays_unknown():
    live = {**LIVE, 'car': None}
    assert slice_inputs(live, {**TIMES, 'car': None}, {}, DEFAULTS, NOW)['readings']['car'] is None
    assert slice_inputs(live, {**TIMES, 'car': None}, {}, DEFAULTS, NOW, unread_car_w=0.)['readings']['car'] == [0, NOW.isoformat()]
    # The cars at the other wallboxes, as old as their reading.
    found = slice_inputs(live, TIMES, {}, DEFAULTS, NOW, {'car': EARLIER}, unread_car_w=3700.)
    assert found['readings']['car'] == [3700, EARLIER.isoformat()]
    assert slice_inputs(LIVE, TIMES, {}, DEFAULTS, NOW, unread_car_w=0.)['readings']['car'] == [0, EARLIER.isoformat()]
    # A socket that is switched off counts as 0 W and has nothing that reports it.
    off = slice_inputs({**LIVE, 'car': 0.}, {**TIMES, 'car': None}, {}, DEFAULTS, NOW, unread_car_w=0.)
    assert off['readings']['car'] == [0, NOW.isoformat()]


def test_the_load_meter_of_the_user_is_handed_on_but_no_source_of_the_balance():
    options = {**DEFAULTS, 'load_energy_entity': 'sensor.house_only'}
    found = slice_inputs(LIVE, TIMES, {'sensor.house_only': counter('5200000', 'Wh')}, options, NOW)
    assert (found['load_meter'], found['counters'], found['counter_sources']) == (5200, {}, {})
    assert slice_inputs(LIVE, TIMES, {'sensor.house_only': counter('unavailable')}, options, NOW)['load_meter'] is None
