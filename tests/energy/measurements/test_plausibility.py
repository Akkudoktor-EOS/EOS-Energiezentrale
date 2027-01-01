from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.eos_energiezentrale.energy.measurements.plausibility import Frame, Hour, battery_direction, check

from helpers.measurement_week import FRAME, START, scaled, week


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


def charged_from_grid(days, **missing):
    """The week with the battery charged with 10 kW from 11 to 15 o'clock on the first ``days``."""
    return [replace(hour, battery=10000., grid=hour.house + 10000. - hour.solar, **missing)
            if 11 <= hour.start.hour < 15 and hour.start < START + timedelta(days=days) else replace(hour, **missing)
            for hour in week(True)]


def test_a_battery_charged_from_the_grid_at_noon_is_no_reversed_grid_sign():
    report = check(charged_from_grid(7, house=None), replace(FRAME, battery=True))
    assert report.findings == () and 'grid_direction' in report.checks


@pytest.mark.parametrize('days', [3, 7])
def test_a_reversed_grid_sign_is_found_although_the_battery_charges_from_the_grid(days):
    hours = [replace(hour, grid=-hour.grid) for hour in charged_from_grid(days, house=None)]
    assert codes(check(hours, replace(FRAME, battery=True)))['grid_sign'].suggestion == {'kind': 'invert_grid'}


def test_a_reversed_grid_sign_is_found_although_the_battery_sign_is_reversed_too():
    # The discharge at night looks like a charge without PV; these hours have to stay.
    hours = [replace(hour, grid=-hour.grid, battery=-hour.battery) for hour in week(True)]
    assert codes(check(hours, replace(FRAME, battery=True))).keys() == {'grid_sign'}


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


def charged(hours, capacity_wh=10000):
    """The state of charge [%] of a battery in the middle of each hour of the week."""
    result, energy = {}, 0.
    for hour in hours:
        result[hour.start] = (energy + hour.battery / 2) / capacity_wh * 100
        energy += hour.battery
    return result


@pytest.mark.parametrize('sign', (1, -1))
def test_the_state_of_charge_tells_the_sign_of_the_battery_power(sign):
    hours = week(battery=True)
    assert battery_direction(charged(hours), {hour.start: sign * hour.battery for hour in hours}) == sign


def test_an_unclear_or_short_history_tells_no_sign():
    hours = week(battery=True)
    soc, power = charged(hours), {hour.start: hour.battery for hour in hours}
    assert battery_direction({}, power) is None and battery_direction(soc, {}) is None
    # A few hours are no proof, a gap between two hours is no step, and a battery at rest says nothing.
    assert battery_direction(dict(list(soc.items())[:4]), power) is None
    assert battery_direction({start: level for start, level in soc.items() if start.hour % 2}, power) is None
    assert battery_direction(soc, dict.fromkeys(power, 20.)) is None
    # The power of something else, for example of the house: always positive.
    assert battery_direction(soc, dict.fromkeys(power, 800.)) is None
    # Half of the days the other way round.
    mixed = {start: value * (1 if start < START + timedelta(days=3, hours=12) else -1) for start, value in power.items()}
    assert battery_direction(soc, mixed) is None
