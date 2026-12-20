"""A SoC entity that reports only on change keeps its value (held); other plugin reads are untouched."""
from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite, set_soc_hold
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.sdk import BatteryDriver, BatteryFeatures, BatteryReading, PluginInfo
from custom_components.eos_energiezentrale.energy.sdk.contracts import SOC_HOLD_S
from custom_components.eos_energiezentrale.energy.sdk.issues import DEVICE_READ_GRACE_S
from custom_components.eos_energiezentrale.energy.sdk.sanitiser import battery_reading
from helpers.common import NOW
from helpers.plugins import storage


@pytest.fixture
def battery():
    definition, ha = storage()
    return BATTERY_DRIVERS['generic'](ha, definition['parameters']), ha, definition


def age(ha, seconds, now=NOW):
    ha.rows['sensor.soc']['last_reported'] = (now - timedelta(seconds=seconds)).isoformat()


def soc_problem(driver):
    return [item for status in driver.telemetry_status for item in status['source_problems']
            if item['measurement'] == 'battery_soc']


def test_a_fresh_soc_is_measured_and_the_default_hold_is_twelve_hours(battery):
    driver, ha, _ = battery
    value = driver.read(ha.rows, NOW)
    assert (value.soc, value.soc_source) == (80, 'measured')
    assert driver.soc_hold_s == SOC_HOLD_S == 12 * 3600


def test_a_silent_sensor_is_held_without_a_stale_problem(battery):
    driver, ha, _ = battery
    for seconds in (121, 3600, 8 * 3600):
        age(ha, seconds)
        value = driver.read(ha.rows, NOW)
        assert (value.soc, value.soc_source) == (80, 'held')
        assert value.soc_sample == NOW - timedelta(seconds=seconds)
        assert not soc_problem(driver)


def test_the_hold_ends_at_its_limit_and_reports_the_stale_soc(battery):
    driver, ha, _ = battery
    driver.soc_hold_s = 3600
    age(ha, 3599)
    assert driver.read(ha.rows, NOW).soc_source == 'held'
    age(ha, 3600)
    value = driver.read(ha.rows, NOW)
    assert (value.soc, value.soc_source) == (None, 'none')
    assert soc_problem(driver)[0]['reason'] == 'stale'
    age(ha, 5)
    assert driver.read(ha.rows, NOW).soc_source == 'measured'
    assert not soc_problem(driver)


def test_zero_disables_the_hold_for_a_silent_sensor(battery):
    driver, ha, _ = battery
    driver.soc_hold_s = 0
    age(ha, 300)
    value = driver.read(ha.rows, NOW)
    assert (value.soc, value.soc_source) == (None, 'none')
    assert soc_problem(driver)[0]['reason'] == 'stale'


@pytest.mark.parametrize('change', ['future', 'stamp', 'invalid_unit'])
def test_a_report_that_is_wrong_for_another_reason_is_never_held(battery, change):
    driver, ha, _ = battery
    if change == 'future':
        ha.rows['sensor.soc']['last_reported'] = (NOW + timedelta(seconds=5)).isoformat()
    elif change == 'stamp':
        del ha.rows['sensor.soc']['last_reported']
    else:
        age(ha, 3600)
        ha.rows['sensor.soc']['attributes']['unit_of_measurement'] = 'W'
    value = driver.read(ha.rows, NOW)
    assert (value.soc, value.soc_source) == (None, 'none')
    assert soc_problem(driver)


@pytest.mark.parametrize('gap', ['unavailable', 'unknown', 'missing', 'invalid'])
def test_a_brief_gap_is_bridged_with_the_last_value_and_then_reported(battery, gap):
    driver, ha, _ = battery
    assert driver.read(ha.rows, NOW).soc_source == 'measured'
    good = ha.rows['sensor.soc']
    if gap == 'missing':
        del ha.rows['sensor.soc']
    else:
        ha.rows['sensor.soc'] = {**good, 'state': gap if gap != 'invalid' else 'n/a'}
    for seconds in (5, DEVICE_READ_GRACE_S):
        later = NOW + timedelta(seconds=seconds)
        value = driver.read(ha.rows, later)
        assert (value.soc, value.soc_source) == (80, 'held')
        assert not soc_problem(driver)
    value = driver.read(ha.rows, NOW + timedelta(seconds=DEVICE_READ_GRACE_S + 1))
    assert (value.soc, value.soc_source) == (None, 'none')
    assert soc_problem(driver)
    ha.rows['sensor.soc'] = {**good, 'last_reported': (NOW + timedelta(seconds=60)).isoformat()}
    value = driver.read(ha.rows, NOW + timedelta(seconds=61))
    assert (value.soc, value.soc_source) == (80, 'measured')
    assert not soc_problem(driver)


def test_a_gap_without_any_earlier_valid_read_is_not_bridged(battery):
    driver, ha, _ = battery
    ha.rows['sensor.soc']['state'] = 'unavailable'
    assert driver.read(ha.rows, NOW).soc is None


def test_the_hold_works_also_while_the_sensor_is_disabled_for_gaps_longer_than_the_grace(battery):
    driver, ha, _ = battery
    driver.soc_hold_s = 0
    driver.read(ha.rows, NOW)
    ha.rows['sensor.soc']['state'] = 'unavailable'
    value = driver.read(ha.rows, NOW + timedelta(seconds=10))
    # Disabling the silent-sensor hold keeps the gap bridge.
    assert (value.soc, value.soc_source) == (80, 'held')


def test_a_held_value_is_scaled_by_the_plugin_like_a_fresh_one():
    definition, ha = storage()
    ha.rows['sensor.soc'] = {**ha.rows['sensor.soc'], 'state': '0.6', 'attributes': {}}
    driver = BATTERY_DRIVERS['generic'](ha, {**definition['parameters'], 'soc_scale': 'factor'})
    age(ha, 3600)
    value = driver.read(ha.rows, NOW)
    assert (value.soc, value.soc_source) == (pytest.approx(60), 'held')


def test_a_storage_group_with_a_held_child_keeps_its_combined_soc(battery):
    _, ha, definition = battery
    site = DeviceSite(ha, [definition])
    age(ha, 3600)
    value = site.read(ha.rows, NOW)
    assert (value.soc, value.soc_source) == (80, 'held')
    set_soc_hold(site, 0)
    value = site.read(ha.rows, NOW)
    assert (value.soc, value.soc_source) == (None, 'none')


def test_set_soc_hold_reaches_the_group_and_every_child(battery):
    _, ha, definition = battery
    site = DeviceSite(ha, [definition])
    set_soc_hold(site, 7200)
    assert site.soc_hold_s == 7200 and all(child.soc_hold_s == 7200 for _, child in site.batteries)


class OwnTransport(BatteryDriver):
    """A plugin that reads its own device and reports its own sample times, like a Modbus plugin."""
    info = PluginInfo('own', 'Own transport', 'battery')
    configuration = ()

    def __init__(self):
        self.features = BatteryFeatures(False, False, False, False)
        self.ids = {}

    def _read(self, states, now):
        stamp = now - timedelta(seconds=600)
        return BatteryReading(55, 0, 0, stamp, now, now)

    def _apply(self, command, states): pass
    def _release(self, states): pass


def test_a_plugin_with_its_own_sample_times_is_never_held():
    value = OwnTransport().read({}, NOW)
    assert (value.soc, value.soc_source) == (None, 'none')


def test_the_sanitiser_validates_the_hold_age_separately():
    raw = BatteryReading(50, 0, 0, NOW - timedelta(seconds=1000), NOW, NOW)
    assert battery_reading(raw, NOW).soc is None
    assert battery_reading(raw, NOW, soc_hold_s=3600).soc == 50
    assert battery_reading(raw, NOW, soc_hold_s=500).soc is None
    # A hold outside 1..172800 s is ignored: the normal age limit applies.
    assert battery_reading(raw, NOW, soc_hold_s=10**9).soc is None
    assert battery_reading(replace(raw, soc_sample=NOW - timedelta(seconds=100)), NOW).soc == 50
