"""Invented plants through all checks at once: what a healthy plant, and one with something special, shows."""
from datetime import date, datetime, timedelta

from custom_components.eos_energiezentrale.energy.checks.producers import Plane
from custom_components.eos_energiezentrale.energy.checks.report import Data, evaluate, report

from helpers.plant_data import ZONE, nights, series, span, system, with_storage

FIRST, TODAY = date(2025, 11, 1), date(2026, 8, 20)
NOW = datetime(2026, 8, 20, 9, tzinfo=ZONE)
DARK = nights(FIRST, TODAY + timedelta(days=1))


def usual(day, at):
    return 300. if at < 5 else 700.


def plant(balcony, house=usual):
    values = series(date(2026, 5, 1), TODAY, house)
    grid = series(date(2026, 5, 1), TODAY, lambda day, at: 200. if at < 6 or at >= 20 else -500.)
    return Data(NOW, ZONE, producers=(system('Dach', 12., FIRST, TODAY), balcony),
                planes=(Plane('Dach', 2.2), Plane('Balkon', .9)), latitude=50., night_hours=DARK, house=values,
                total=values, grid=grid, price=.3,
                measurement={'status': 'ok', 'findings': [], 'checks': ['balance', 'night', 'consumption'],
                             'hours': 168})


def balcony():
    return system('Balkon', 3., FIRST, TODAY)


def findings(data):
    items, _ = evaluate(data)
    return [(item.check, item.code, item.severity) for item in items if item.state == 'finding']


def test_a_healthy_plant_has_nothing_to_report():
    assert findings(plant(balcony())) == []


def test_a_storage_that_charged_from_the_house_is_only_a_note():
    data = plant(with_storage(balcony(), span(date(2026, 4, 1), date(2026, 6, 16))))
    assert findings(data) == [('M2', 'storage_in_yield', 'info')]
    [roof, shed] = report(data).systems
    assert (roof['findings'], shed['findings']) == ([], ['storage:balkon'])


def test_a_storage_behind_the_modules_is_no_message():
    data = plant(with_storage(balcony(), span(date(2026, 4, 1), TODAY), charge=0., discharge=.12))
    assert findings(data) == []


def test_electric_heating_in_the_house_consumption_is_no_message():
    heated = plant(balcony(), lambda day, at: 200. + 150. * (day.toordinal() % 5) if at < 5 else 900.)
    items, tips = evaluate(heated)
    assert [item for item in items if item.state == 'finding'] == [] and tips == []
    assert ('G1', 'fluctuating') in [(item.check, item.code) for item in items]
    assert report(heated).potential == {'state': 'unknown', 'reason': 'fluctuating'}


def test_a_system_that_yields_far_less_is_found():
    weak = system('Balkon', 3., FIRST, TODAY, lambda day: .35 if day >= date(2026, 7, 1) else 1.)
    assert findings(plant(weak)) == [('S5', 'yield_drop', 'warning')]


def test_a_system_that_stopped_and_more_consumption_at_night_are_found():
    stopped = system('Balkon', 3., FIRST, TODAY, lambda day: 0. if day >= date(2026, 8, 12) else 1.)
    data = plant(stopped, lambda day, at: (450. if day >= date(2026, 8, 13) else 300.) if at < 5 else 700.)
    assert findings(data) == [('S1', 'no_yield', 'warning'), ('G1', 'baseload_up', 'info')]
