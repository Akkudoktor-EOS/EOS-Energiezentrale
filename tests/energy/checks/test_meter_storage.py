"""A storage on the meter of a solar system: yield in the dark, and whether its charging counts as yield."""
from datetime import date, datetime

import pytest

from custom_components.eos_energiezentrale.energy.checks.producers import Plane, check_jumps, check_peaks
from custom_components.eos_energiezentrale.energy.checks.report import Data, evaluate
from custom_components.eos_energiezentrale.energy.checks.storage import find_storage

from helpers.plant_data import ZONE, evenings, hour, nights, span, system, with_storage

FIRST, TODAY = date(2026, 3, 1), date(2026, 7, 1)
# The storage was used from April to the end of May.
USED = span(date(2026, 4, 1), date(2026, 6, 1))
DARK = nights(FIRST, TODAY)
ENTRY = [Plane('Balkon', 1.)]


def balcony(**kwargs):
    return with_storage(system('Balkon', 3, FIRST, TODAY), USED, **kwargs)


def find(producer, planes=ENTRY, today=TODAY):
    items, storages = find_storage([producer], planes, today, ZONE, DARK)
    return items, storages['balkon']


def test_a_storage_that_charges_from_the_house_is_reported_with_its_end():
    [item], storage = find(balcony())
    assert (item.check, item.state, item.code, item.severity, item.subject, item.signature) == (
        'M2', 'finding', 'storage_in_yield', 'info', 'Balkon', 'storage:balkon')
    assert item.numbers == {'days': 61, 'peak_kw': 2., 'rated_kw': 1., 'entered_kw': 1., 'until': '2026-05-31'}
    assert (storage.until, storage.running) == (date(2026, 5, 31), False)
    # Two weeks before and after the end, the yield in the light and in the dark.
    assert (item.chart['type'], item.chart['split'], len(item.chart['values'])) == ('days', '2026-06-01', 28)
    last_with, first_without = item.chart['values'][13], item.chart['values'][14]
    assert (last_with[0], first_without[0]) == ('2026-05-31', '2026-06-01')
    assert last_with[2] == .9 and first_without[2] == 0.


def test_a_storage_that_is_still_there_shows_the_last_four_weeks():
    [item], storage = find(with_storage(system('Balkon', 3, FIRST, TODAY), span(date(2026, 6, 1), TODAY)))
    assert (item.code, item.chart['split'], 'until' in item.numbers) == ('storage_on_meter', None, False)
    assert (len(item.chart['values']), item.chart['values'][0][0]) == (28, '2026-06-03')
    assert (storage.until, storage.running) == (date(2026, 6, 30), True)


def test_charging_a_few_days_after_the_last_dark_one_still_counts():
    producer = balcony()
    for day in (date(2026, 6, 1), date(2026, 6, 3), date(2026, 6, 12)):
        for at in (11, 12, 13):
            producer.hours[hour(day, at)] += 1.5
    _, storage = find(producer)
    # Up to a week after the last day with yield in the dark, no longer.
    assert storage.until == date(2026, 6, 3)


@pytest.mark.parametrize('kwargs', (
    # A storage behind the modules: yield in the dark, but never an hour above the entry.
    {'charge': 0.},
    # One dark hour with yield is not enough, the first one after sunset does not count.
    {'discharge_hours': (21, 22)},
    # Too little in the dark.
    {'discharge': .08},
))
def test_without_charging_above_the_entry_or_clear_yield_in_the_dark_nothing_is_reported(kwargs):
    items, storage = find(balcony(**kwargs))
    assert items == [] and storage.until is None


def test_single_evenings_with_yield_do_not_count():
    producer = system('Balkon', 3, FIRST, TODAY)
    for day in (date(2026, 4, 1), date(2026, 4, 20), date(2026, 5, 10), date(2026, 5, 30), date(2026, 6, 20)):
        with_storage(producer, [day])
    items, storage = find(producer)
    assert items == [] and storage.days == frozenset()


def test_without_an_entry_nothing_is_reported_but_the_dark_days_are_known():
    items, storage = find(balcony(), [Plane('Dach', 5.), Plane('Schuppen', 1.)])
    assert items == []
    assert len(storage.days) == 61


def pair(**kwargs):
    return [system('Dach', 12, FIRST, TODAY), balcony(**kwargs)]


def test_the_yields_with_a_storage_are_left_out_of_both_comparisons():
    producers = pair()
    _, storages = find_storage(producers, [Plane('Dach', 2.), *ENTRY], TODAY, ZONE, DARK)
    # Counted twice, the balcony looks like a drop and like more than entered.
    assert [item.code for item in check_jumps(producers, TODAY, ZONE, 51.)] == ['yield_drop']
    assert ('Balkon', 'peak_high') in [(item.subject, item.code)
                                      for item in check_peaks(producers, [Plane('Dach', 2.), *ENTRY], TODAY, ZONE, 51.)]
    [drop] = check_jumps(producers, TODAY, ZONE, 51., storages=storages)
    assert (drop.state, drop.code) == ('ok', 'no_drop')
    peaks = check_peaks(producers, [Plane('Dach', 2.), *ENTRY], TODAY, ZONE, 51., storages)
    assert 'peak_high' not in [item.code for item in peaks]


def test_a_system_with_nothing_left_without_the_storage_is_not_checkable():
    producers = [system('Dach', 12, FIRST, TODAY),
                 with_storage(system('Balkon', 3, FIRST, TODAY), span(date(2026, 4, 1), TODAY))]
    _, storages = find_storage(producers, [Plane('Dach', 2.), *ENTRY], TODAY, ZONE, DARK)
    assert [(item.code, item.subject) for item in check_jumps(producers, TODAY, ZONE, 51., storages=storages)] == [
        ('storage_days', 'Balkon')]
    peaks = check_peaks(producers, [Plane('Dach', 2.), *ENTRY], TODAY, ZONE, 51., storages)
    assert [(item.code, item.subject) for item in peaks if item.state == 'unknown'] == [('storage_days', 'Balkon')]


def test_a_drop_after_the_dark_yield_stopped_names_a_storage_that_may_be_gone():
    producers = [system('Dach', 12, FIRST, TODAY),
                 with_storage(system('Balkon', 3, FIRST, TODAY, lambda day: .3 if day >= date(2026, 6, 1) else 1.),
                              USED, charge=0.)]
    items, storages = find_storage(producers, [Plane('Dach', 2.), *ENTRY], TODAY, ZONE, DARK)
    assert items == []
    [drop] = check_jumps(producers, TODAY, ZONE, 51., storages=storages, night_hours=DARK)
    assert (drop.code, drop.numbers['storage_gone']) == ('yield_drop', True)


def test_the_finding_replaces_the_one_of_the_measurement_check_for_the_night():
    report = {'status': 'finding', 'checks': ['balance', 'night'], 'hours': 168,
              'findings': [{'code': 'pv_at_night', 'fields': ['solar'], 'severity': 'warning', 'numbers': {}}]}
    data = Data(datetime(2026, 7, 1, 9, tzinfo=ZONE), ZONE, producers=tuple(pair()),
                planes=(Plane('Dach', 2.), *ENTRY), latitude=51., night_hours=DARK, measurement=report)
    items, _ = evaluate(data)
    codes = [(item.check, item.code) for item in items]
    assert ('M2', 'storage_in_yield') in codes and ('M2', 'pv_at_night') not in codes and ('M2', 'night_ok') not in codes
    # Without the storage the general finding stays.
    items, _ = evaluate(Data(data.now, ZONE, producers=(system('Balkon', 3, FIRST, TODAY),), planes=tuple(ENTRY),
                             night_hours=DARK, measurement=report))
    assert ('M2', 'pv_at_night') in [(item.check, item.code) for item in items]


def test_evenings_of_the_helper_are_dark():
    assert hour(FIRST, 21) in DARK and hour(FIRST, 20) not in DARK and evenings() == (21, 22, 23)
