"""A system that yields nothing any more, on invented systems."""
from datetime import date, datetime, time, timedelta, timezone

import pytest

from custom_components.eos_energiezentrale.energy.checks.items import dismissed_finding
from custom_components.eos_energiezentrale.energy.checks.outage import check_outages
from custom_components.eos_energiezentrale.energy.checks.producers import (BEFORE_DAYS, HISTORY_DAYS, Plane,
                                                                           Producer)
from custom_components.eos_energiezentrale.energy.checks.report import Data, evaluate

from helpers.plant_data import ZONE, series, span, system

FIRST = date(2026, 3, 1)
BROKEN = date(2026, 6, 1)


def stopping(day):
    return lambda other: 0. if other >= day else 1.


def carport(today, factor=stopping(BROKEN)):
    return system('Carport', 6, FIRST, today, factor)


def found(producers, today, latitude=51., **more):
    return check_outages(producers, today, ZONE, latitude, **more)


def read(today, name='Carport', kwh=6, factor=stopping(BROKEN)):
    """The system with the values the service reads: the last days only."""
    return system(name, kwh, today - timedelta(days=HISTORY_DAYS + BEFORE_DAYS), today, factor)


def test_a_single_system_that_stopped_is_reported_after_three_days():
    [item] = found([carport(BROKEN + timedelta(days=2))], BROKEN + timedelta(days=2))
    assert (item.state, item.code) == ('ok', 'yielding')
    [item] = found([carport(BROKEN + timedelta(days=3))], BROKEN + timedelta(days=3))
    assert (item.check, item.code, item.severity, item.subject) == ('S1', 'no_yield', 'warning', 'Carport')
    assert item.numbers['since'] == BROKEN.isoformat() and 4. < item.numbers['before_kwh'] < 6.
    assert item.signature == f'stopped:carport:{BROKEN.isoformat()}'
    assert item.chart['split'] == BROKEN.isoformat() and item.chart['values'][-1][1:] == [0., 0.]


def test_it_stays_reported_after_months():
    today = BROKEN + timedelta(days=150)
    [item] = found([carport(today)], today)
    assert item.numbers['since'] == BROKEN.isoformat() and item.numbers['before_kwh'] > 4.


@pytest.mark.parametrize('latitude, broken, days', ((51., date(2026, 11, 10), 10), (-34., date(2026, 6, 1), 10),
                                                    (-34., date(2026, 11, 10), 3)))
def test_in_the_months_with_snow_it_takes_ten_days(latitude, broken, days):
    today = broken + timedelta(days=days - 1)
    [item] = found([carport(today, stopping(broken))], today, latitude)
    assert item.state == 'ok'
    today += timedelta(days=1)
    [item] = found([carport(today, stopping(broken))], today, latitude)
    assert item.state == 'finding' and item.numbers.get('snow', False) is (days == 10)


def test_days_without_any_value_count_only_when_something_else_was_recorded():
    today = BROKEN + timedelta(days=5)
    gone = system('Carport', 6, FIRST, BROKEN)
    [item] = found([gone], today)
    assert (item.state, item.code) == ('unknown', 'too_few_days')
    [item] = found([gone], today, recorded=frozenset(span(FIRST, today)))
    assert (item.code, item.numbers['silent'], item.numbers['since']) == ('no_yield', True, BROKEN.isoformat())


def test_a_day_without_any_recording_says_nothing_either_way():
    today, lost = BROKEN + timedelta(days=5), BROKEN + timedelta(days=2)
    stopped = carport(today)
    hours = {at: value for at, value in stopped.hours.items() if at.astimezone(ZONE).date() != lost}
    [item] = found([Producer(stopped.key, stopped.name, hours)], today)
    assert (item.code, item.numbers['since']) == ('no_yield', BROKEN.isoformat())
    # Three days of nothing are needed, the unrecorded one is none of them.
    today = BROKEN + timedelta(days=3)
    hours = {at: value for at, value in hours.items() if at.astimezone(ZONE).date() < today}
    [item] = found([Producer(stopped.key, stopped.name, hours)], today)
    assert item.state == 'ok'


def test_a_system_that_gives_again_is_not_reported():
    today = BROKEN + timedelta(days=5)
    running = carport(today + timedelta(days=1), lambda day: 0. if BROKEN <= day < today else 1.)
    [item] = found([running], today)
    assert item.state == 'ok'


@pytest.mark.parametrize('broken, curtailed', ((BROKEN, True), (date(2026, 12, 1), False)))
def test_without_feed_in_it_stays_a_warning_and_names_throttling_only_outside_winter(broken, curtailed):
    today = broken + timedelta(days=12)
    producers = [carport(today, stopping(broken)), system('Dach', 10, FIRST, today)]
    grid = series(FIRST, today, lambda day, at: 200.)
    [item] = found(producers, today, grid=grid)
    assert (item.severity, item.numbers.get('curtailed', False)) == ('warning', curtailed)


def test_after_months_it_keeps_its_day_and_stays_hidden():
    def at(days):
        today = BROKEN + timedelta(days=days)
        [item] = found([read(today)], today)
        return item

    hidden = {at(30).signature}
    for days in (200, 230):
        item = at(days)
        assert item.numbers['since'] == BROKEN.isoformat() and dismissed_finding(item.signature, hidden)


@pytest.mark.parametrize('days', (250, 260, 400))
def test_without_earlier_values_to_compare_with_it_is_never_in_order(days):
    today = BROKEN + timedelta(days=days)
    for producers in ([read(today)], [read(today), read(today, 'Dach', 12, lambda day: 1.)]):
        [item] = found(producers, today)
        assert (item.state, item.code, item.subject) == ('unknown', 'long_silent', 'Carport')


def test_such_a_system_is_neither_compared_nor_judged_by_its_size():
    broken, today = date(2025, 9, 1), date(2026, 6, 28)
    producers = (read(today, 'Dach', 12, lambda day: 1.), read(today, 'Anbau', 5, lambda day: 1.),
                 read(today, factor=stopping(broken)))
    now = datetime.combine(today, time(9), ZONE).astimezone(timezone.utc)
    items, _ = evaluate(Data(now, ZONE, producers=producers, latitude=51.,
                             planes=(Plane('Dach', 2.), Plane('Anbau', .85), Plane('Carport', 1.))))
    checked = {(item.check, item.state, item.code, item.subject) for item in items
               if item.check in ('S1', 'S5', 'M9')}
    assert checked == {('S1', 'unknown', 'long_silent', 'Carport'), ('S5', 'ok', 'no_drop', ''),
                       ('M9', 'ok', 'peak_ok', '')}


def test_the_month_in_which_it_began_decides_how_many_days_it_takes():
    broken = date(2026, 10, 28)
    for today in (date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 5)):
        [item] = found([carport(today, stopping(broken))], today)
        assert (item.code, item.numbers['since']) == ('no_yield', broken.isoformat())


def test_the_comparison_leaves_the_stopped_system_to_this_check():
    today = BROKEN + timedelta(days=20)
    producers = (system('Dach', 12, FIRST, today), system('Anbau', 5, FIRST, today), carport(today))
    now = datetime.combine(today, time(9), ZONE).astimezone(timezone.utc)
    items, _ = evaluate(Data(now, ZONE, producers=producers, latitude=51.))
    checks = {(item.check, item.state, item.code, item.subject) for item in items if item.check in ('S1', 'S5')}
    assert checks == {('S1', 'finding', 'no_yield', 'Carport'), ('S5', 'ok', 'no_drop', '')}
    # With only one system left there is nothing to compare it with.
    items, _ = evaluate(Data(now, ZONE, producers=producers[1:], latitude=51.))
    assert [(item.state, item.code) for item in items if item.check == 'S5'] == [('unknown', 'no_partner')]


@pytest.mark.parametrize('count, reason', ((0, 'no_producers'), (1, 'too_few_days')))
def test_without_values_it_says_why(count, reason):
    [item] = found([carport(FIRST + timedelta(days=10))][:count], FIRST + timedelta(days=10))
    assert (item.state, item.code) == ('unknown', reason)
