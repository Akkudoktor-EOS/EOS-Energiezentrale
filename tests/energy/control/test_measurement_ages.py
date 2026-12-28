"""Adjustable maximum ages of power readings (options ``*_max_age_s``) for sources that report rarely."""
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS, GROUPS
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite, set_max_ages
from custom_components.eos_energiezentrale.energy.control.settings import Configuration, daily_settings
from custom_components.eos_energiezentrale.energy.measurements.sources import resolve_sources
from custom_components.eos_energiezentrale.energy.plugins.generic_battery import GenericBattery
from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryDriver
from custom_components.eos_energiezentrale.energy.sdk.measurements import MAX_AGE_OPTIONS, extended_ages
from custom_components.eos_energiezentrale.flow.validation import validate_options
from helpers.common import NOW, instruction
from helpers.controller import OPTIONS, FleetCase, case, reading  # noqa: F401 (fixture)
from helpers.plugins import storage

CLOUD = {'grid_max_age_s': 660, 'pv_max_age_s': 660, 'house_max_age_s': 660, 'battery_power_max_age_s': 660}
LATER = NOW + timedelta(seconds=300)


@pytest.mark.parametrize('option', MAX_AGE_OPTIONS)
def test_an_age_lies_between_its_default_and_15_minutes(option):
    default = MAX_AGE_OPTIONS[option][1]
    options = {**DEFAULTS, **OPTIONS, 'wallbox_type': 'none', 'car_soc_entity': ''}
    assert DEFAULTS[option] == default and option in GROUPS['regulation']
    for value in (default, 900):
        validate_options({**options, option: value})
    for value in (default - 1, 901, 'long', True):
        with pytest.raises(ValueError):
            validate_options({**options, option: value})
    # An entry from before the option keeps the default.
    options.pop(option)
    validate_options(options)
    assert extended_ages(options) == extended_ages(DEFAULTS) == {}


@pytest.mark.parametrize('changes, available', [({}, False), (CLOUD, True)])
def test_a_sensor_reading_five_minutes_old_counts_only_with_a_raised_age(case, changes, available):
    options = {**DEFAULTS, **OPTIONS, **changes}
    _, _, report = resolve_sources(options, case.states(), (), LATER)
    for key in ('solar', 'grid', 'house_total'):
        assert report['sources'][key]['available'] is available, key
    assert report['sources']['grid']['max_age_s'] == (660 if available else 45)
    # Not adjustable, unchanged.
    assert report['sources']['heat']['available'] is False
    _, _, report = resolve_sources(options, case.states(), (), NOW + timedelta(seconds=660))
    assert report['sources']['grid']['reason'] == 'stale'


def test_the_ages_reach_storage_readings_from_entities(tmp_path):
    row, ha = storage()
    driver = GenericBattery(ha, row['parameters'])
    value = driver.read(ha.rows, LATER)
    assert value.charge is None and value.measurements['solar'].value is None
    set_max_ages(driver, extended_ages(CLOUD))
    value = driver.read(ha.rows, LATER)
    assert (value.charge, value.discharge) == (0, 0)
    assert (value.measurements['solar'].value, value.measurements['inverter_ac'].value) == (1000, 900)
    assert driver.read(ha.rows, NOW + timedelta(seconds=660)).charge is None
    options = {**DEFAULTS, **OPTIONS, **CLOUD, 'wallbox_type': 'none', 'car_soc_entity': ''}
    assert Configuration(options, Mock(), tmp_path).battery.max_ages == extended_ages(CLOUD)


def test_a_site_of_devices_keeps_the_raised_ages():
    row, ha = storage()
    row['parameters']['grid'], row['grid_source'] = 'sensor.meter', True
    ha.rows['sensor.meter'] = {**ha.rows['sensor.pv'], 'state': '-400'}
    site = DeviceSite(ha, [row])
    assert site.read(ha.rows, LATER).charge is None
    set_max_ages(site, extended_ages(CLOUD))
    value = site.read(ha.rows, LATER)
    assert (value.charge, value.discharge) == (0, 0)
    assert {key: value.measurements[key].value for key in ('solar', 'grid', 'house_total')} == {
        'solar': 1000, 'grid': -400, 'house_total': 500}


def test_a_plugin_with_its_own_connection_keeps_the_default_ages():
    class Direct(GenericBattery):
        def _read(self, states, now):
            return BatteryReading(50, 100, 0, NOW, NOW, NOW)
    row, ha = storage()
    driver = Direct(ha, row['parameters'])
    set_max_ages(driver, extended_ages(CLOUD))
    assert isinstance(driver, BatteryDriver) and driver.read(ha.rows, LATER).charge is None


def cycle(case, seconds, grid=1000, measured=0):
    """A control cycle ``seconds`` after NOW; every power was reported ``measured`` seconds after NOW."""
    now, sample = NOW + timedelta(seconds=seconds), NOW + timedelta(seconds=measured)
    rows = case.states(grid=grid, when=sample)
    for key in ('sensor.soc', 'sensor.price'):
        rows[key] = case.states(when=now)[key]
    case.ha.states.return_value = rows
    case.battery.read.return_value = BatteryReading(50, 0, 0, now, sample, sample)
    case.box.read.return_value = reading(sample=now)
    case.battery.apply.reset_mock()
    case.box.charge.reset_mock()
    case.app.tick(now, seconds)
    return case.battery.apply.call_args.args[0] if case.battery.apply.called else None


def planned(case, **changes):
    case.config.options.update(changes)
    case.eos.plan.return_value = {'generated_at': NOW.isoformat(), 'instructions': [
        instruction(NOW - timedelta(minutes=5), 'FORCED_CHARGE')]}
    case.app.set_armed(True)
    assert cycle(case, 0).mode == 'grid_charge'


def test_a_planned_grid_charge_continues_between_rare_readings(case):
    planned(case, **CLOUD)
    for seconds in range(20, 300, 20):
        assert cycle(case, seconds).mode == 'grid_charge', seconds
    # A new reading above the limit still ends it.
    assert cycle(case, 300, grid=18000, measured=300).mode == 'limits'


def test_without_the_options_a_grid_charge_ends_with_the_reading(case):
    planned(case)
    assert cycle(case, 40).mode == 'grid_charge'
    assert cycle(case, 60).mode == 'limits'


def test_a_grid_charge_ends_once_the_raised_age_is_exceeded(case):
    planned(case, **CLOUD)
    assert cycle(case, 640).mode == 'grid_charge'
    assert cycle(case, 660).mode == 'limits'


def test_a_vehicle_never_starts_on_a_reading_older_than_the_default(case):
    case.config.options.update(CLOUD)
    case.config.daily = daily_settings({'fast': True, 'target_soc': 70}, 20)
    case.app.set_armed(True)
    cycle(case, 200)
    assert case.app.live['grid'] == 1000  # Shown and used for the storage.
    case.box.charge.assert_not_called()
    cycle(case, 220, measured=210)
    case.box.charge.assert_called()


def test_only_raised_readings_are_missing_for_the_vehicle(case):
    case.config.options.update(CLOUD)
    cycle(case, 100)
    fresh = case.app.vehicle_readings(case.app.live, NOW + timedelta(seconds=100))
    assert fresh['grid'] is None and fresh['solar'] is None
    # The storage power has the longer default of 120 seconds.
    assert fresh['battery_charge'] == 0
    fresh = case.app.vehicle_readings(case.app.live, NOW + timedelta(seconds=130))
    assert fresh['battery_charge'] is None
    # PV at night keeps its 12 hours.
    assert case.app.vehicle_readings({**case.app.live, 'solar': 0}, NOW + timedelta(seconds=130))['solar'] == 0


def test_several_wallboxes_share_the_raised_grid_reading_only_for_the_storage():
    harness = FleetCase()
    try:
        app, ha, opts, _ = harness.setup_fleet(**CLOUD)
        for entity, row in ha.rows.items():
            if entity not in (opts['grid_entity'], opts['pv_entity']):
                row['last_reported'] = row['last_updated'] = (NOW + timedelta(seconds=100)).isoformat()
        now = NOW + timedelta(seconds=100)
        app.tick(now, 100)
        assert app.live['grid'] == -6000
        assert all(child.vehicle_readings(child.live, now)['grid'] is None for _, child, _ in app.controllers)
    finally:
        harness.doCleanups()
