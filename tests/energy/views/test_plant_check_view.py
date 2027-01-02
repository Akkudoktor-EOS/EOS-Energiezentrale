"""The page of the plant check from one result: ring, cards, largest potential and the short summary."""
import pytest

from custom_components.eos_energiezentrale.energy.checks.items import INFO, WARNING, Tip, fine, finding, unknown
from custom_components.eos_energiezentrale.energy.views.plant_check import plant_check_summary, plant_check_view

MONTHS = [['2026-05-01', 120], ['2026-06-01', None], ['2026-07-01', 100]]
SILENT = finding('W2', 'sensor_silent', 'silent:grid', WARNING, 'Stromzähler')
DROP = finding('S5', 'yield_drop', 'jump:carport', INFO, 'Carport')
TIPS = [Tip('standby', {'kwh': 438, 'eur_low': 30, 'eur_high': 55}), Tip('battery_import', {'kwh': 90, 'eur_high': 80})]


def result(items, cards=(), tips=TIPS):
    return {'checked_at': '2026-07-01T10:00:00+00:00', 'duration_s': 1.0, 'problems': [],
            'items': [item.to_dict() for item in items], 'tips': [tip.to_dict() for tip in tips],
            'potential': {'state': 'little', 'base_w': 90}, 'systems': list(cards)}


def card(name, findings=(), judged=True):
    return {'name': name, 'months': MONTHS, 'findings': list(findings), 'judged': judged}


ITEMS = [SILENT, DROP, fine('M1', 'measurements_ok'), fine('M2', 'night_ok'), fine('M5', 'no_gap'),
         fine('S1', 'yielding'), fine('M9', 'peak_ok'), unknown('M9', 'no_entry', 'Schuppen'), fine('D13', 'not_curtailed'),
         fine('G1', 'baseload_ok'), fine('A13', 'no_import'), fine('E1', 'meters_ok')]


def states(view):
    return {entry['check']: entry['state'] for entry in view['ring']}


def test_the_ring_has_one_part_per_check_with_its_worst_state():
    view = plant_check_view(result(ITEMS), {}, False)
    assert states(view) == {'M1': 'ok', 'M2': 'ok', 'M5': 'ok', 'W2': 'warning', 'S1': 'ok', 'S5': 'info', 'M9': 'unknown',
                            'D13': 'ok', 'G1': 'ok', 'A13': 'ok', 'E1': 'ok'}
    assert [entry['check'] for entry in view['ring']] == ['M1', 'M2', 'M5', 'W2', 'S1', 'S5', 'M9', 'D13', 'G1', 'A13', 'E1']
    assert (view['counts'], view['warnings'], view['checked']) == (
        {'ok': 8, 'warning': 1, 'info': 1, 'unknown': 1}, 1, True)


def test_a_dismissed_finding_counts_as_in_order_and_takes_its_money_tip_along():
    drain = finding('A13', 'battery_drain', 'drain', INFO)
    view = plant_check_view(result([*ITEMS, drain]), {'silent:grid': 'W2', 'drain': 'A13'}, False)
    assert states(view)['W2'] == 'ok' and view['hidden'] == 2 and view['warnings'] == 0
    assert [tip['code'] for tip in view['tips']] == ['standby']
    assert view['largest']['code'] == 'standby'


def test_the_largest_potential_is_the_one_with_the_most_money():
    assert plant_check_view(result(ITEMS), {}, False)['largest']['code'] == 'battery_import'
    energy = [Tip('standby', {'kwh': 438}), Tip('battery_import', {'kwh': 500})]
    assert plant_check_view(result(ITEMS, tips=energy), {}, False)['largest']['code'] == 'battery_import'
    assert plant_check_view(result(ITEMS, tips=[]), {}, False)['largest'] is None


@pytest.mark.parametrize('card_, state', (
    (card('Dach'), 'ok'),
    (card('Dach', judged=False), 'unknown'),
    (card('Carport', ['jump:carport']), 'info'),
    (card('Carport', ['silent:grid', 'jump:carport']), 'warning'),
))
def test_each_system_card_shows_the_worst_of_its_findings(card_, state):
    [system] = plant_check_view(result(ITEMS, [card_]), {}, False)['systems']
    assert (system['state'], system['total_kwh'], system['months']) == (state, 220, MONTHS)


def test_a_system_with_only_dismissed_findings_was_looked_at():
    cards = [card('Carport', ['jump:carport'], judged=False)]
    [system] = plant_check_view(result(ITEMS, cards), {'jump:carport': 'S5'}, False)['systems']
    assert (system['state'], system['findings']) == ('ok', [])


def test_a_system_without_any_month_has_no_total():
    empty = {'name': 'Dach', 'months': [['2026-07-01', None]], 'findings': [], 'judged': False}
    assert plant_check_view(result(ITEMS, [empty]), {}, False)['systems'][0]['total_kwh'] is None


def test_nothing_looked_at_is_not_the_same_as_nothing_found():
    view = plant_check_view(result([unknown('M5', 'no_data')], tips=[]), {}, False)
    assert (view['checked'], view['warnings'], view['counts']) == (
        False, 0, {'ok': 0, 'warning': 0, 'info': 0, 'unknown': 11})


def test_the_summary_names_only_the_warnings_and_the_largest_potential():
    summary = plant_check_summary(result(ITEMS), {})
    assert summary['warnings'] == [{'check': 'W2', 'code': 'sensor_silent', 'subject': 'Stromzähler'}]
    assert (summary['largest']['code'], summary['counts']['warning'], summary['checked']) == ('battery_import', 1, True)
    assert set(summary) == {'checked_at', 'ring', 'counts', 'checked', 'warnings', 'largest'}
    assert plant_check_summary(None, {}) is None
    hidden = plant_check_summary(result(ITEMS), {'silent:grid': 'W2'})
    assert hidden['warnings'] == []


def test_before_the_first_run_the_page_is_collecting():
    view = plant_check_view(None, None, True)
    assert (view['status'], view['checking'], view['ring'], view['systems'], view['potential']) == (
        'collecting', True, [], [], None)


def test_what_always_runs_comes_as_energy_of_a_year():
    assert plant_check_view(result(ITEMS), {}, False)['potential'] == {'state': 'little', 'base_w': 90, 'base_kwh': 800}
    unknown_base = {**result(ITEMS), 'potential': {'state': 'unknown', 'reason': 'no_house'}}
    assert plant_check_view(unknown_base, {}, False)['potential'] == {'state': 'unknown', 'reason': 'no_house'}
