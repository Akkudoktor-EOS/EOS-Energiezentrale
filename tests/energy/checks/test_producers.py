from datetime import date, timedelta

import pytest

from custom_components.eos_energiezentrale.energy.checks import sun
from custom_components.eos_energiezentrale.energy.checks.items import dismissed_finding
from custom_components.eos_energiezentrale.energy.checks.producers import (Plane, Producer, assign_planes,
                                                                            check_jumps, check_peaks)

from helpers.plant_data import ZONE, hour, span, system

FIRST = date(2026, 3, 1)
TODAY = date(2026, 7, 1)
BROKEN = date(2026, 6, 1)


def third_from(broken):
    return lambda day: .3 if day >= broken else 1.


def plant(carport=lambda day: 1.):
    return [system('Dach', 12, FIRST, TODAY), system('Anbau', 5, FIRST, TODAY),
            system('Carport', 6, FIRST, TODAY, carport)]


def test_a_system_that_fell_to_a_third_is_reported_with_the_day_of_the_change():
    [item] = check_jumps(plant(third_from(BROKEN)), TODAY, ZONE, 51.)
    assert (item.check, item.state, item.code, item.subject, item.severity) == (
        'S5', 'finding', 'yield_drop', 'Carport', 'warning')
    assert item.numbers['since'] == BROKEN.isoformat() and item.numbers['share'] == .3
    assert item.numbers['after_kwh'] < item.numbers['before_kwh'] / 2 and item.numbers['partner'] == 'Dach'
    assert item.chart['split'] == BROKEN.isoformat() and len(item.chart['values']) == 28
    assert item.signature == f'jump:carport:{BROKEN.isoformat()}'


def test_a_second_drop_is_reported_on_its_own_and_hiding_the_first_keeps_it_visible():
    later = date(2026, 9, 1)

    def steps(day):
        return .1 if day >= later else .3 if day >= BROKEN else 1.

    def at(today):
        producers = [system('Dach', 12, FIRST, today), system('Anbau', 5, FIRST, today),
                     system('Carport', 6, FIRST, today, steps)]
        return check_jumps(producers, today, ZONE, 51.)

    [first] = at(date(2026, 8, 20))
    found = at(later + timedelta(days=10))
    assert [item.numbers['since'] for item in found] == [BROKEN.isoformat(), later.isoformat()]
    # The second one is compared with the level the first one left.
    assert found[1].numbers['before_kwh'] < found[0].numbers['before_kwh'] / 2
    assert [dismissed_finding(item.signature, {first.signature}) for item in found] == [True, False]


@pytest.mark.parametrize('signature, hidden', (
    ('jump:carport:2026-06-01', True), ('jump:carport:2026-06-22', True), ('jump:carport:2026-06-23', False),
    ('jump:dach:2026-06-01', False), ('jump:carport', False), ('peak:carport:high:0.40', False)))
def test_a_drop_stays_hidden_while_its_day_is_estimated_anew(signature, hidden):
    assert dismissed_finding(signature, {'jump:carport:2026-06-01': 'S5'}) is hidden
    assert dismissed_finding('peak:carport:high:0.40', {'peak:carport:high:0.40': 'M9'})


def test_the_weather_alone_is_no_change():
    [item] = check_jumps(plant(), TODAY, ZONE, 51.)
    assert (item.state, item.code, item.numbers) == ('ok', 'no_drop', {'producers': 3})


def test_a_system_that_came_back_is_not_reported():
    def gone(day):
        return .1 if date(2026, 5, 1) <= day < date(2026, 5, 20) else 1.

    [item] = check_jumps(plant(gone), TODAY, ZONE, 51.)
    assert item.state == 'ok'


def test_with_two_systems_a_broken_one_is_found():
    producers = [system('Dach', 10, FIRST, TODAY), system('Carport', 6, FIRST, TODAY, third_from(BROKEN))]
    [item] = check_jumps(producers, TODAY, ZONE, 51.)
    assert (item.subject, item.numbers['partner']) == ('Carport', 'Dach')


def test_with_two_systems_one_that_grows_does_not_make_the_other_suspicious():
    def grown(day):
        return 3. if day >= BROKEN else 1.

    producers = [system('Dach', 10, FIRST, TODAY), system('Anbau', 4, FIRST, TODAY, grown)]
    [item] = check_jumps(producers, TODAY, ZONE, 51.)
    assert item.state == 'ok'


def test_in_the_winter_months_the_systems_are_not_compared():
    first, today = date(2025, 10, 20), date(2025, 12, 20)
    producers = [system('Dach', 12, first, today), system('Carport', 6, first, today, third_from(date(2025, 12, 1)))]
    [item] = check_jumps(producers, today, ZONE, 51.)
    assert (item.state, item.code) == ('unknown', 'winter')
    # Without a location the season is left out.
    [item] = check_jumps(producers, today, ZONE)
    assert (item.state, item.subject) == ('finding', 'Carport')


def test_a_change_of_the_summer_stays_reported_in_winter():
    first, today = date(2026, 6, 1), date(2026, 12, 1)
    producers = [system('Dach', 12, first, today), system('Carport', 6, first, today, third_from(date(2026, 9, 1)))]
    [item] = check_jumps(producers, today, ZONE, 51.)
    assert (item.state, item.subject, item.numbers['since']) == ('finding', 'Carport', '2026-09-01')


@pytest.mark.parametrize('count, reason', ((0, 'no_producers'), (1, 'one_producer')))
def test_without_two_systems_there_is_nothing_to_compare(count, reason):
    [item] = check_jumps(plant()[:count], TODAY, ZONE, 51.)
    assert (item.state, item.code) == ('unknown', reason)


def test_a_short_history_is_not_checkable():
    producers = [system('Dach', 12, TODAY - timedelta(days=5), TODAY), system('Carport', 6, FIRST, TODAY)]
    [item] = check_jumps(producers, TODAY, ZONE, 51.)
    assert (item.state, item.code) == ('unknown', 'too_few_days')


def with_peaks(producer, value, *days):
    for day in days:
        producer.hours[hour(day, 12)] = value
        # A real peak has sun before and after it.
        producer.hours[hour(day, 11)] = producer.hours[hour(day, 13)] = .3 * value
    return producer


def test_more_than_the_entry_on_several_days_is_reported_with_the_measured_peak():
    shed = with_peaks(system('Anbau', 2, FIRST, TODAY), 1.2,
                      date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 14))
    [item] = check_peaks([shed], [Plane('Anbau', .4)], TODAY, ZONE)
    assert (item.check, item.code, item.severity) == ('M9', 'peak_high', 'warning')
    assert item.numbers == {'rated_kw': .4, 'peak_kw': 1.2, 'since': '2026-06-10'}
    # The best hour of each of the last 26 weeks, without values before the recording started.
    assert (item.chart['type'], item.chart['entered'], len(item.chart['values'])) == ('weeks', .4, 26)
    weeks = dict(item.chart['values'])
    assert (weeks['2026-06-08'], weeks['2026-01-05']) == (1.2, None)
    assert item.system == 'anbau' and 'system' not in item.to_dict()


def capped(system_, value, since):
    """From ``since`` on the system never gives more than ``value`` an hour."""
    for start, kwh in system_.hours.items():
        if start.astimezone(ZONE).date() >= since:
            system_.hours[start] = min(kwh, value)
    return system_


def test_a_drop_to_a_fixed_value_is_called_a_limit_instead_of_shade():
    producers = [system('Dach', 12, FIRST, TODAY), capped(system('Balkon', 6, FIRST, TODAY), .3, BROKEN)]
    [item] = check_jumps(producers, TODAY, ZONE, 51.)
    assert (item.subject, item.numbers['limited'], item.numbers['limit_kw']) == ('Balkon', True, .3)
    assert 'causes' not in item.numbers


def test_a_drop_without_a_fixed_value_keeps_the_usual_reasons():
    producers = [system('Dach', 12, FIRST, TODAY), system('Carport', 6, FIRST, TODAY, third_from(BROKEN))]
    [item] = check_jumps(producers, TODAY, ZONE, 51.)
    assert item.numbers['causes'] is True and 'limited' not in item.numbers


def test_a_counter_in_whole_kilowatt_hours_is_no_limit():
    carport = whole_counter(system('Carport', 20, FIRST, TODAY, third_from(BROKEN)))
    [item] = check_jumps([system('Dach', 12, FIRST, TODAY), carport], TODAY, ZONE, 51.)
    assert item.code == 'yield_drop' and 'limited' not in item.numbers


@pytest.mark.parametrize('latitude, reason', ((51., 'winter'), (-34., 'ok')))
def test_south_of_the_equator_the_other_half_year_is_summer(latitude, reason):
    # Three months of values up to the end of February: summer in the south, winter in the north.
    first, today = date(2025, 12, 1), date(2026, 3, 1)
    [item] = check_peaks([system('Dach', 12, first, today)], [Plane('Dach', 2.)], today, ZONE, latitude)
    assert (item.code if item.state == 'unknown' else item.state) == reason


def test_a_single_high_hour_is_no_finding():
    shed = with_peaks(system('Anbau', 2, FIRST, TODAY), 1.2, date(2026, 6, 10))
    [item] = check_peaks([shed], [Plane('Anbau', .4)], TODAY, ZONE)
    assert (item.state, item.code) == ('ok', 'peak_ok')


def test_a_system_that_never_reaches_its_entry_in_summer_is_a_note():
    [item] = check_peaks([system('Dach', 6, FIRST, TODAY)], [Plane('Dach', 5.)], TODAY, ZONE)
    assert (item.code, item.severity) == ('peak_low', 'info')
    # No limit of an inverter is entered, so the note says that it can be.
    assert item.numbers == {'rated_kw': 5., 'peak_kw': 1., 'inverter_hint': True}


@pytest.mark.parametrize('limit, hint', ((None, True), (4.9, True), (4., False)))
def test_the_inverter_hint_is_left_out_when_a_smaller_limit_is_entered(limit, hint):
    # A limit at the size of the modules, as the guided setup of EOS writes it, limits nothing.
    [item] = check_peaks([system('Dach', 6, FIRST, TODAY)], [Plane('Dach', 5., limit)], TODAY, ZONE)
    assert (item.code, item.numbers.get('inverter_hint', False)) == ('peak_low', hint)


def test_a_small_inverter_on_large_modules_is_not_too_small_for_its_entry():
    # 2.5 kWp on an inverter of 0.8 kW: at most 0.8 kW, which is far above what 40 percent of that limit ask for.
    balcony = Producer('balkon', 'Balkon', {hour(day, at): min(.8, 2.5 * .6 * (1 - abs(at - 13) / 6))
                                            for day in span(date(2026, 5, 1), TODAY) for at in range(9, 18)})
    assert check_peaks([balcony], [Plane('Balkon', 2.5)], TODAY, ZONE)[0].code == 'peak_low'
    assert check_peaks([balcony], [Plane('Balkon', 2.5, .8)], TODAY, ZONE)[0].code == 'peak_ok'


@pytest.mark.parametrize('name, hours, entry', (
    # A portal that books the yield of a whole day in one hour; every other hour has a row with 0.
    ('portal', lambda day: {hour(day, at): 3.5 if at == 20 else 0. for at in range(24)}, .8),
    # A counter in whole kilowatt-hours ticks a few times a day.
    ('counter', lambda day: {hour(day, at): 1. if at in (12, 15) else 0. for at in range(8, 20)}, .6),
))
def test_a_yield_that_comes_late_or_in_whole_steps_is_not_checkable(name, hours, entry):
    values = {}
    for day in span(date(2026, 4, 1), TODAY):
        values.update(hours(day))
    [item] = check_peaks([Producer(name, name, values)], [Plane(name, entry)], TODAY, ZONE)
    assert (item.state, item.code, item.subject) == ('unknown', 'coarse_yield', name)


def whole_counter(producer):
    """The same system behind a counter that only shows whole kilowatt-hours."""
    total, shown, hours = 0., 0, {}
    for start, value in sorted(producer.hours.items()):
        total += value
        hours[start] = float(int(total) - shown)
        shown = int(total)
    return Producer(producer.key, producer.name, hours)


@pytest.mark.parametrize('kwh, entry, code', ((6.4, 1.2, 'peak_ok'), (12.7, 2.4, 'peak_ok'), (30., 2., 'peak_high')))
def test_a_counter_in_whole_kilowatt_hours_may_show_one_too_many(kwh, entry, code):
    # Up to 1.06 kWh an hour from 1.2 kWp are shown as 0, 1 or 2; five an hour from an entry of 2 kWp are too much anyway.
    [item] = check_peaks([whole_counter(system('Dach', kwh, FIRST, TODAY))], [Plane('Dach', entry)], TODAY, ZONE)
    assert item.code == code


def test_a_system_without_any_yield_is_judged_as_before():
    values = {hour(day, at): 0. for day in span(date(2026, 4, 1), TODAY) for at in range(24)}
    [item] = check_peaks([Producer('anbau', 'Anbau', values)], [Plane('Anbau', .4)], TODAY, ZONE)
    assert (item.state, item.code) == ('finding', 'peak_low')


def test_a_coarse_system_does_not_keep_the_others_from_being_judged():
    values = {hour(day, at): 3.5 if at == 20 else 0. for day in span(date(2026, 4, 1), TODAY) for at in range(24)}
    producers = [system('Dach', 12, FIRST, TODAY), Producer('portal', 'Portal', values)]
    items = check_peaks(producers, [Plane('Dach', 2.), Plane('Portal', .8)], TODAY, ZONE)
    assert [(item.state, item.code, item.subject) for item in items] == [
        ('unknown', 'coarse_yield', 'Portal'), ('ok', 'peak_ok', '')]
    assert items[-1].numbers == {'producers': 1}


def test_a_peak_needs_a_quarter_of_it_in_the_hours_around_it():
    days = (date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 14))
    shed = with_peaks(system('Anbau', 2, FIRST, TODAY), 1.2, *days)
    for day in days:
        shed.hours[hour(day, 13)] = .29
    [item] = check_peaks([shed], [Plane('Anbau', .4)], TODAY, ZONE)
    assert item.code == 'peak_ok'


def throttled(feed_in, days=span(FIRST, TODAY)):
    """Hourly grid values: drawing at night, ``feed_in`` W at noon."""
    return {hour(day, at): -feed_in if 10 <= at < 16 else 200. for day in days for at in range(24)}


def test_a_drop_while_nothing_is_fed_in_is_only_a_note():
    # A full battery and zero export: the large system is throttled, the small one is not.
    producers = [system('Dach', 45, FIRST, TODAY, third_from(BROKEN)), system('Balkon', 4, FIRST, TODAY)]
    [item] = check_jumps(producers, TODAY, ZONE, 51., throttled(0.))
    assert (item.code, item.severity, item.numbers['curtailed']) == ('yield_drop', 'info', True)
    assert item.signature.startswith('jump:dach:')


@pytest.mark.parametrize('grid', (
    None,
    {},
    # Fed in: more than a fiftieth of the yield of about 30 kWh a day.
    throttled(500.),
    # Grid values for too few of the compared days.
    throttled(0., span(date(2026, 6, 20), TODAY)),
), ids=('no grid', 'no values', 'feeding in', 'too few days'))
def test_without_grid_values_or_with_feed_in_a_drop_stays_a_warning(grid):
    producers = [system('Dach', 45, FIRST, TODAY, third_from(BROKEN)), system('Balkon', 4, FIRST, TODAY)]
    [item] = check_jumps(producers, TODAY, ZONE, 51., grid)
    assert (item.code, item.severity) == ('yield_drop', 'warning') and 'curtailed' not in item.numbers


@pytest.mark.parametrize('grid, state, code', (
    # Held back to what the house takes: its power says nothing about its size.
    (throttled(0.), 'unknown', 'held_back'), (throttled(500.), 'finding', 'peak_low'), (None, 'finding', 'peak_low'),
), ids=('nothing fed in', 'feeding in', 'no grid'))
def test_a_low_peak_says_nothing_about_the_size_while_nothing_is_fed_in(grid, state, code):
    judged = set()
    [item] = check_peaks([system('Dach', 6, FIRST, TODAY)], [Plane('Dach', 5.)], TODAY, ZONE, judged=judged, grid=grid)
    assert (item.state, item.code, item.subject) == (state, code, 'Dach')
    assert judged == ({'dach'} if state == 'finding' else set())


def test_a_peak_that_fits_the_entry_is_in_order_without_feed_in_too():
    [item] = check_peaks([system('Dach', 12, FIRST, TODAY)], [Plane('Dach', 2.)], TODAY, ZONE, grid=throttled(0.))
    assert item.code == 'peak_ok'


def test_the_winter_sun_does_not_make_an_entry_look_too_large():
    first, today = date(2025, 11, 1), date(2026, 1, 1)
    [item] = check_peaks([system('Dach', 1, first, today)], [Plane('Dach', 5.)], today, ZONE)
    assert (item.state, item.code) == ('unknown', 'winter')


@pytest.mark.parametrize('first, today, reason', (
    # Ten days of December: the sun is too low to say whether an entry is too large.
    (date(2026, 12, 1), date(2026, 12, 11), 'winter'),
    # Eight months of values, but not one summer day among the last 90.
    (date(2026, 6, 1), date(2027, 2, 1), 'winter'),
    # Ten days of June: too few to say so.
    (date(2026, 6, 1), date(2026, 6, 11), 'too_few_days'),
))
def test_an_entry_is_only_in_order_once_it_was_looked_at_from_below(first, today, reason):
    [item] = check_peaks([system('Dach', 12, first, today)], [Plane('Dach', 2.)], today, ZONE)
    assert (item.state, item.code) == ('unknown', reason)


def test_more_than_the_entry_is_reported_in_winter_too():
    first, today = date(2026, 12, 1), date(2026, 12, 11)
    shed = with_peaks(system('Anbau', 2, first, today), 1.2,
                      date(2026, 12, 3), date(2026, 12, 5), date(2026, 12, 7))
    [item] = check_peaks([shed], [Plane('Anbau', .4)], today, ZONE)
    assert (item.code, item.subject) == ('peak_high', 'Anbau')


@pytest.mark.parametrize('planes, reason', ((None, 'planes_unreadable'), ((), 'no_planes')))
def test_without_an_entry_the_peaks_are_not_checkable(planes, reason):
    [item] = check_peaks(plant(), planes, TODAY, ZONE)
    assert (item.state, item.code) == ('unknown', reason)


def test_a_system_without_an_entry_is_not_checkable_and_unmatched_entries_only_raise_the_limit():
    producers = [system('Dach', 12, FIRST, TODAY), system('Carport', 6, FIRST, TODAY), system('Anbau', 5, FIRST, TODAY)]
    items = check_peaks(producers, [Plane('Dach', 2.), Plane('Schuppen', 1.)], TODAY, ZONE)
    assert [(item.code, item.subject) for item in items] == [
        ('entry_unknown', 'Carport'), ('entry_unknown', 'Anbau'), ('peak_ok', '')]


def test_entries_are_matched_to_the_systems_by_their_names():
    producers = [Producer('a', 'PV Dach Ost Ertrag', {}), Producer('b', 'Carport Solar Energie', {})]
    planes = [Plane('Carport', .8), Plane('Dach Ost', 4.), Plane('Schuppen', 1.)]
    assigned, spare, rest = assign_planes(producers, planes)
    assert [plane.name for plane in assigned['a']] == ['Dach Ost']
    assert [plane.name for plane in assigned['b']] == ['Carport']
    assert [plane.name for plane in spare] == ['Schuppen'] and rest is None


def test_the_words_every_system_shares_match_nothing_in_spanish_either():
    producers = [Producer('a', 'Producción de energía solar tejado', {}), Producer('b', 'Generación del inversor garaje', {})]
    assigned, spare, rest = assign_planes(producers, [Plane('Garaje', .8), Plane('Tejado', 4.)])
    assert [plane.name for plane in assigned['a']] == ['Tejado']
    assert [plane.name for plane in assigned['b']] == ['Garaje']
    assert spare == [] and rest is None


def test_a_single_system_owns_every_entry():
    assigned, spare, rest = assign_planes([Producer('a', 'Solar', {})], [Plane('Ost', 2.), Plane('West', 2.)])
    assert len(assigned['a']) == 2 and spare == [] and rest is None


def test_the_entries_left_over_belong_to_the_only_system_without_one():
    # Two strings on one inverter: one sensor in the energy dashboard, two entries with names of their own.
    producers = [system('Wechselrichter', 12, FIRST, TODAY), system('Balkon', 4, FIRST, TODAY)]
    planes = [Plane('Sued', 10.), Plane('Balkon', .8), Plane('Nord', 8.)]
    assigned, _, rest = assign_planes(producers, planes)
    assert [plane.name for plane in assigned['wechselrichter']] == ['Sued', 'Nord'] and rest == 'wechselrichter'
    # One of them may belong to a system the dashboard does not show: yielding less than them says nothing, and the
    # inverter therefore does not count as judged.
    [item] = check_peaks(producers, planes, TODAY, ZONE)
    assert (item.state, item.code, item.numbers) == ('ok', 'peak_ok', {'producers': 1})


def test_the_entries_left_for_a_system_are_its_upper_bound():
    days = (date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 14))
    producers = [with_peaks(system('Wechselrichter', 12, FIRST, TODAY), 6., *days), system('Balkon', 4, FIRST, TODAY)]
    [item] = check_peaks(producers, [Plane('Sued', 2.), Plane('Nord', 2.), Plane('Balkon', .8)], TODAY, ZONE)
    assert (item.code, item.subject, item.numbers['rated_kw']) == ('peak_high', 'Wechselrichter', 4.)


@pytest.mark.parametrize('peak, found', (
    (1.2, [('peak_high', 'Anbau', .4, .4, 'peak:anbau:high:0.40')]),
    # Up to twice the own entry may still be a string the name has missed.
    (.75, []),
))
def test_a_small_system_does_not_hide_behind_the_entries_left_for_another_one(peak, found):
    days = (date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 14))
    producers = [system('Wechselrichter', 12, FIRST, TODAY), with_peaks(system('Anbau', 1, FIRST, TODAY), peak, *days)]
    items = check_peaks(producers, [Plane('Sued', 4.), Plane('Nord', 4.), Plane('Anbau', .4)], TODAY, ZONE)
    assert [(item.code, item.subject, item.numbers['rated_kw'], item.chart['entered'], item.signature)
            for item in items if item.state == 'finding'] == found


def test_the_entries_left_over_still_count_above_the_systems_found_by_name():
    # The name may have missed a string of the roof: that must not make the roof look larger than entered.
    days = (date(2026, 6, 10), date(2026, 6, 12), date(2026, 6, 14))
    producers = [with_peaks(system('Dach', 12, FIRST, TODAY), 3.2, *days), system('Garage', 4, FIRST, TODAY)]
    [item] = check_peaks(producers, [Plane('Dach', 2.), Plane('Gaube', 1.)], TODAY, ZONE)
    assert (item.code, item.numbers) == ('peak_ok', {'producers': 1})


def roof(name, kwp, tilt, azimuth, first, today, factor=lambda day: 1.):
    """A roof that yields what its direction gives in usual weather at 50 degrees north."""
    return system(name, kwp, first, today, lambda day: factor(day) * sun.day_yield(
        tilt, azimuth, day.timetuple().tm_yday, 50., sun.USUAL))


def entries(*planes):
    """The entered roofs ``(name, kWp, tilt, azimuth)``, without their direction as well."""
    return ([Plane(name, kwp, tilt=tilt, azimuth=azimuth) for name, kwp, tilt, azimuth in planes],
            [Plane(name, kwp) for name, kwp, _, _ in planes])


AUTUMN = date(2026, 11, 1)


def test_what_the_season_does_to_the_roofs_is_no_drop():
    south, north = ('Wand', 6., 90., 180.), ('Nord', 4., 35., 0.)
    producers = [roof(*south, date(2026, 6, 4), AUTUMN), roof(*north, date(2026, 6, 4), AUTUMN)]
    directed, plain = entries(south, north)
    assert [item.subject for item in check_jumps(producers, AUTUMN, ZONE, 50., planes=plain)] == ['Nord']
    [item] = check_jumps(producers, AUTUMN, ZONE, 50., planes=directed)
    # Nothing left to say: in November the low sun is no time to look for a drop.
    assert (item.state, item.code) == ('unknown', 'winter')
    broken = [producers[0], roof(*north, date(2026, 6, 4), AUTUMN, third_from(date(2026, 9, 1)))]
    [item] = check_jumps(broken, AUTUMN, ZONE, 50., planes=directed)
    assert (item.state, item.subject, item.numbers['since']) == ('finding', 'Nord', '2026-09-01')


def test_a_steep_north_roof_is_not_entered_too_large_in_autumn():
    south, north = ('Sued', 6., 35., 180.), ('Nord', 4., 60., 0.)
    producers = [roof(*south, date(2026, 6, 1), AUTUMN), roof(*north, date(2026, 6, 1), AUTUMN)]
    directed, plain = entries(south, north)
    [item] = check_peaks(producers, plain, AUTUMN, ZONE, 50.)
    assert (item.code, item.subject) == ('peak_low', 'Nord')
    [item] = check_peaks(producers, directed, AUTUMN, ZONE, 50.)
    assert item.code == 'peak_ok'
