"""The check for solar power that nothing took, from what the yearly calculation found."""
import pytest

from custom_components.eos_energiezentrale.energy.checks.curtailed import check_curtailed

WEEKS = [['2026-06-29', 12., 3.]]
PERIODS = [{'from': '2026-07-01', 'to': '2026-07-02', 'kwh': 15., 'why': 'full'}]
FOUND = {'state': 'unwanted', 'no_feed_in': False, 'storage': True, 'from': '2025-07-01', 'whole_year': True,
         'days': 6, 'recent_days': 2, 'blind_days': 0, 'kwh': 100., 'recent_kwh': 15., 'unwanted_kwh': 100.,
         'eur': 7.8, 'recent_since': '2026-07-01', 'unwanted_since': '2026-05-03', 'weeks': WEEKS, 'periods': PERIODS}


def check(**changed):
    return check_curtailed({**FOUND, **changed})


def hints(item):
    return {name for name, value in item.numbers.items() if name.startswith('curtailed_') and value}


@pytest.mark.parametrize('found, state, code', (
    (None, 'unknown', 'not_calculated'),
    ({'state': 'unknown', 'reason': 'no_export'}, 'unknown', 'no_export'),
    ({**FOUND, 'state': 'none'}, 'ok', 'not_curtailed'),
    ({**FOUND, 'state': 'unclear', 'needs': 'sun', 'kwh': None, 'eur': None}, 'unknown', 'curtailed_unclear'),
))
def test_without_a_finding_the_check_says_why(found, state, code):
    item = check_curtailed(found)
    assert (item.check, item.state, item.code) == ('D13', state, code)


@pytest.mark.parametrize('state, severity, mark, chart', (
    ('recent', 'warning', '2026-07-01', True),
    ('unwanted', 'info', '2026-05-03', True),
    ('wanted', 'info', 'price', True),
    ('limited', 'info', 'no_feed_in', True),
    ('uncounted', 'info', 'no_feed_in', False),
))
def test_each_finding_is_known_by_what_it_is(state, severity, mark, chart):
    item = check(state=state)
    assert (item.state, item.code, item.severity, item.signature) == (
        'finding', f'curtailed_{state}', severity, f'curtailed:{mark}')
    assert item.chart == ({'type': 'curtailed', 'values': WEEKS, 'periods': PERIODS} if chart else None)


def test_the_numbers_come_along():
    numbers = check().numbers
    assert {name: numbers[name] for name in ('kwh', 'eur', 'days', 'whole_year', 'from')} == {
        'kwh': 100., 'eur': 7.8, 'days': 6, 'whole_year': True, 'from': '2025-07-01'}
    assert 'periods' not in numbers and 'weeks' not in numbers


@pytest.mark.parametrize('changed, expected', (
    ({}, {'curtailed_whole', 'curtailed_money'}),
    ({'unwanted_kwh': 95.}, {'curtailed_whole', 'curtailed_money'}),
    ({'unwanted_kwh': 94.}, {'curtailed_part', 'curtailed_money'}),
    ({'eur': .9}, {'curtailed_whole'}),
    ({'storage': False}, {'curtailed_whole', 'curtailed_money', 'curtailed_storage'}),
    # The warning about the last days names no amount of money.
    ({'state': 'recent', 'storage': False}, {'curtailed_storage'}),
    ({'state': 'wanted', 'storage': False}, set()),
    ({'state': 'limited', 'storage': False}, set()),
    ({'state': 'uncounted', 'storage': False}, set()),
    ({'state': 'uncounted', 'kwh': None, 'unwanted_kwh': None, 'recent_kwh': None, 'eur': None}, set()),
))
def test_the_sentences_that_apply_besides(changed, expected):
    assert hints(check(**changed)) == expected
