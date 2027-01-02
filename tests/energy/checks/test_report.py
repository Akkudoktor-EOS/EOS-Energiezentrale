from datetime import date, datetime

import pytest

from custom_components.eos_energiezentrale.energy.checks.producers import Plane
from custom_components.eos_energiezentrale.energy.checks.report import Data, evaluate

from helpers.plant_data import ZONE, hour, series, system

NOW = datetime(2026, 7, 1, 9, tzinfo=ZONE)
FIRST = date(2026, 3, 1)


def measurement(*findings, checks=('balance', 'night', 'consumption')):
    return {'status': 'finding' if findings else 'ok', 'findings': list(findings), 'checks': list(checks), 'hours': 168}


def found(code, *fields, severity='warning'):
    return {'code': code, 'fields': list(fields), 'severity': severity, 'numbers': {'share': .4}, 'suggestion': None}


def states(items):
    return {(item.check, item.code): item.state for item in items}


def test_without_any_data_every_check_says_why_and_none_is_in_order():
    items, tips = evaluate(Data(NOW, ZONE))
    assert [(item.check, item.code) for item in items] == [
        ('M1', 'not_checked_yet'), ('M2', 'not_checked_yet'), ('M5', 'no_sensors'), ('W2', 'no_sensors'),
        ('S1', 'no_producers'), ('S5', 'no_producers'), ('M9', 'no_producers'), ('D13', 'not_calculated'),
        ('G1', 'no_house'), ('A13', 'no_battery'), ('E1', 'meters_pending')]
    assert {item.state for item in items} == {'unknown'} and tips == []


def test_what_the_yearly_calculation_found_is_one_of_the_checks():
    items, _ = evaluate(Data(NOW, ZONE, curtailed={'state': 'none'}))
    assert states(items)[('D13', 'not_curtailed')] == 'ok'


def test_a_clean_measurement_check_counts_as_in_order():
    items, _ = evaluate(Data(NOW, ZONE, measurement=measurement()))
    [first, second] = items[:2]
    assert (first.check, first.code, first.numbers) == ('M1', 'measurements_ok', {'hours': 168})
    assert (second.check, second.code) == ('M2', 'night_ok')


@pytest.mark.parametrize('report, reason', (({'status': 'no_data', 'findings': [], 'checks': []}, 'no_data'),
                                            (measurement(checks=()), 'too_few_hours')))
def test_a_measurement_check_without_enough_data_is_not_in_order(report, reason):
    items, _ = evaluate(Data(NOW, ZONE, measurement=report))
    assert states(items)[('M1', reason)] == states(items)[('M2', reason)] == 'unknown'


def test_findings_of_the_measurement_check_are_shown_and_stop_the_night_checks():
    report = measurement(found('grid_sign', 'grid'), found('pv_at_night', 'solar'))
    items, tips = evaluate(Data(NOW, ZONE, measurement=report, house={NOW: 300.}))
    assert [(item.check, item.code, item.signature) for item in items[:2]] == [
        ('M1', 'grid_sign', 'measurement:grid_sign:grid'), ('M2', 'pv_at_night', 'measurement:pv_at_night:solar')]
    # The panel names the affected readings with these.
    assert items[0].numbers == {'share': .4, 'fields': ['grid']}
    assert states(items)[('G1', 'measurements')] == states(items)[('A13', 'measurements')] == 'unknown'
    assert tips == []


def shed():
    producer = system('Anbau', 2, FIRST, NOW.date())
    for day in (date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 14)):
        producer.hours[hour(day, 11)] = producer.hours[hour(day, 13)] = .4
        producer.hours[hour(day, 12)] = 1.2
    return producer


def test_the_finding_of_one_system_replaces_the_one_of_the_total():
    report = measurement(found('pv_peak_high', 'solar', severity='info'))
    items, _ = evaluate(Data(NOW, ZONE, measurement=report, producers=(shed(),),
                             planes=(Plane('Anbau', .4),)))
    assert ('M1', 'pv_peak_high') not in states(items) and states(items)[('M1', 'measurements_ok')] == 'ok'
    assert states(items)[('M9', 'peak_high')] == 'finding'


def test_a_drop_without_feed_in_is_a_warning_again_when_the_grid_sensor_is_broken():
    producers = (system('Dach', 45, FIRST, NOW.date(), lambda day: .3 if day >= date(2026, 6, 1) else 1.),
                 system('Balkon', 4, FIRST, NOW.date()))
    grid = series(FIRST, NOW.date(), lambda day, at: 200.)

    def drop(report):
        items, _ = evaluate(Data(NOW, ZONE, producers=producers, latitude=51., grid=grid, measurement=report))
        return next((item.severity, 'curtailed' in item.numbers) for item in items if item.code == 'yield_drop')

    assert drop(measurement()) == ('info', True)
    assert drop(measurement(found('grid_sign', 'grid'))) == ('warning', False)


def test_warnings_come_first_then_notes_then_what_is_in_order_then_the_rest():
    night = series(date(2026, 5, 1), NOW.date(), lambda day, at: 300.)
    report = measurement(found('house_annual', 'house', severity='info'))
    items, tips = evaluate(Data(NOW, ZONE, measurement=report, producers=(shed(),),
                                planes=(Plane('Anbau', .4),), house=night, price=.3))
    order = [(item.state, item.severity) for item in items]
    assert order == sorted(order, key=lambda one: (('finding', 'ok', 'unknown').index(one[0]), one[1] != 'warning'))
    assert order[0] == ('finding', 'warning') and order[1] == ('finding', 'info')
    assert [tip.code for tip in tips] == ['standby']
    assert all(item.to_dict().keys() == {'check', 'state', 'code', 'severity', 'subject', 'numbers', 'chart',
                                         'signature'} for item in items)
