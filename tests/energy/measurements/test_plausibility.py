from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import pi, sin

import pytest

from custom_components.eos_energiezentrale.energy.measurements.plausibility import Frame, Hour, check

START = datetime(2026, 11, 2, tzinfo=timezone.utc)
CLOUDS = (1., .4, .8, .2, 1., .6, .9)
FRAME = Frame(pv_peak_w=8000, annual_kwh=4500, grid_limit_w=17250, battery=False)


def week(battery=False, extra_pv=0., pv_offset=0.):
    """A week of hourly means of a house that is measured correctly: 8 kWp, base load of 400 W,
    grid = house + battery charge - PV. ``extra_pv`` is a second unmeasured plant, ``pv_offset`` a PV sensor
    that never reads zero."""
    hours = []
    for day, cloud in enumerate(CLOUDS):
        for hour in range(24):
            bell = sin(pi * (hour + .5 - 6) / 12) if 6 <= hour < 18 else 0.
            pv = 8000 * .85 * bell * cloud
            house = 400 + 250 * (7 <= hour < 9) + 500 * (18 <= hour < 22) + 60 * sin(hour * (day + 1))
            stored = max(-2500., min(3000., pv - house)) if battery else 0.
            hours.append(Hour(START + timedelta(days=day, hours=hour), solar=pv + pv_offset,
                              grid=house + stored - pv - extra_pv * bell, house=house,
                              battery=stored if battery else None, night=hour < 6 or hour >= 19))
    return hours


def scaled(hours, **factors):
    return [replace(hour, **{key: getattr(hour, key) * factor for key, factor in factors.items()
                             if getattr(hour, key) is not None}) for hour in hours]


def codes(report):
    return {finding.code: finding for finding in report.findings}


@pytest.mark.parametrize('battery', (False, True))
def test_a_correct_week_has_no_finding(battery):
    report = check(week(battery), replace(FRAME, battery=battery))
    assert report.status == 'ok' and report.findings == () and not report.clear
    assert report.house == 'measured'
    assert {'balance', 'night', 'magnitude'} <= set(report.checks)


@pytest.mark.parametrize('battery', (False, True))
def test_a_reversed_grid_sign_is_found_and_reversing_it_is_suggested(battery):
    report = check(scaled(week(battery), grid=-1), replace(FRAME, battery=battery))
    finding = codes(report)['grid_sign']
    assert finding.suggestion == {'kind': 'invert_grid'} and finding.fields == ('grid',)
    assert report.status == 'finding' and report.clear


def test_a_reversed_battery_sign_is_found():
    report = check(scaled(week(True), battery=-1), replace(FRAME, battery=True))
    assert codes(report)['battery_sign'].suggestion == {'kind': 'invert_battery'}


@pytest.mark.parametrize('field, factor', (('solar', 1000.), ('house', 1000.)))
def test_kilowatt_values_read_as_watts_are_found_with_the_factor(field, factor):
    report = check(scaled(week(), **{field: 1 / 1000}), FRAME)
    finding = codes(report)['unit_scale']
    assert finding.fields == (field,) and finding.suggestion == {'kind': 'scale', 'field': field, 'factor': factor}


def test_watts_read_as_kilowatts_are_found_with_the_reverse_factor():
    report = check(scaled(week(), solar=1000), FRAME)
    assert codes(report)['unit_scale'].suggestion == {'kind': 'scale', 'field': 'solar', 'factor': .001}


def test_pv_at_night_is_found():
    report = check(week(pv_offset=150.), FRAME)
    finding = codes(report)['pv_at_night']
    assert finding.numbers['mean_w'] == pytest.approx(150, abs=1) and finding.suggestion is None
    assert report.status == 'finding'


def test_a_negative_pv_power_at_night_is_no_finding():
    report = check(week(pv_offset=-8.), FRAME)
    assert 'pv_at_night' not in codes(report)


def test_an_unmeasured_source_is_a_calm_note_without_a_suggestion():
    # A second plant (e.g. a balcony system) makes the house consume more than the measured sources supply.
    report = check(week(extra_pv=1500.), FRAME)
    assert codes(report).keys() == {'balance_mismatch'}
    assert report.findings[0].suggestion is None and report.status == 'note' and not report.clear


def test_without_a_house_sensor_the_balance_is_computed_and_correct_data_is_fine():
    report = check([replace(hour, house=None) for hour in week(True)], replace(FRAME, battery=True))
    assert report.house == 'computed' and report.findings == ()
    assert 'consumption' in report.checks and 'balance' not in report.checks


def test_without_a_house_sensor_a_reversed_grid_gives_a_negative_consumption_and_the_fix():
    hours = [replace(hour, house=None, grid=-hour.grid) for hour in week()]
    report = check(hours, FRAME)
    assert report.house == 'computed'
    assert codes(report)['grid_sign'].suggestion == {'kind': 'invert_grid'}


def test_without_a_battery_the_check_still_runs_on_pv_grid_and_house():
    report = check(week(), replace(FRAME, battery=False))
    assert report.status == 'ok' and 'balance' in report.checks


def test_a_grid_above_the_connection_limit_is_found():
    report = check(scaled(week(), grid=1000), FRAME)
    assert codes(report)['grid_over_limit'].suggestion == {'kind': 'scale', 'field': 'grid', 'factor': .001}


def test_a_pv_peak_above_the_nominal_power_without_a_unit_cause_is_a_note():
    report = check(week(), replace(FRAME, pv_peak_w=4000))
    assert codes(report)['pv_peak_high'].suggestion is None and not report.clear


def test_a_very_low_pv_peak_is_a_note():
    report = check(week(), replace(FRAME, pv_peak_w=80000))
    assert codes(report)['pv_peak_low'].fields == ('solar',) and not report.clear


def test_a_house_far_from_the_yearly_consumption_is_a_note():
    report = check(week(), replace(FRAME, annual_kwh=40000))
    assert 'house_annual' in codes(report) and not report.clear


@pytest.mark.parametrize('hours', ([], [Hour(START)]))
def test_no_values_means_no_data(hours):
    report = check(hours, FRAME)
    assert (report.status, report.findings, report.checks, report.hours) == ('no_data', (), (), 0)


def test_a_short_series_only_runs_the_checks_it_has_data_for():
    report = check(week()[:10], FRAME)
    assert report.status == 'ok' and 'balance' not in report.checks and 'grid_direction' not in report.checks


def test_the_report_can_be_stored_as_plain_data():
    data = check(scaled(week(), grid=-1), FRAME).to_dict()
    assert data['status'] == 'finding' and data['findings'][0]['code'] == 'grid_sign'
    assert data['findings'][0]['severity'] == 'warning' and isinstance(data['checks'], list)
