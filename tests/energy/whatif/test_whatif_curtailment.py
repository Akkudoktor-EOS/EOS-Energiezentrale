"""Solar power that nothing took, found in the hourly counters of an invented house."""
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import math
import random
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.whatif import curtailment
from custom_components.eos_energiezentrale.energy.whatif.curtailment import Curtailed

UTC, BERLIN = timezone.utc, ZoneInfo('Europe/Berlin')
FIRST = datetime(2026, 4, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
FLOWS = ('solar', 'imported', 'exported', 'charged', 'discharged')


def at(day, hour):
    return FIRST + timedelta(days=day, hours=hour)


def noons(*days, hours=range(9, 15)):
    return frozenset(at(day, hour) for day in days for hour in hours)


WEEK = noons(*range(40, 47))


@lru_cache(maxsize=None)
def house(days=70, systems=(6.,), capacity=8., throttled=frozenset(), which=None, feeds_in=True, dark=(),
          idle=frozenset(), left=0.):
    """``(flows, sun, lost)``: the counters, the sun of the country and the true loss per hour.

    In the ``throttled`` hours the storage rests, nothing goes into the grid and the systems ``which`` (all of them
    without) give only what the house still takes. A house that does not ``feeds_in`` throttles whatever its storage
    cannot take, its export counter only shows a trace. ``dark``: days with that little sun. In the ``idle`` hours only
    this share of the last system is ``left``, whatever the house needs."""
    rng = random.Random(3)
    meters = [{} for _ in systems]
    flows = {flow: {} for flow in FLOWS[1:]}
    sun, lost, level = {}, {}, 0.
    which = range(len(systems)) if which is None else which
    for day in range(days):
        clouds = rng.uniform(.55, 1.)
        if day in dark:
            clouds = .45
        for clock in range(24):
            hour = at(day, clock)
            shine = max(0., math.sin(math.pi * (clock - 5) / 14)) * clouds * rng.uniform(.95, 1.05)
            load = rng.uniform(.35, .45)
            # A kWp gives 950 kWh in a year in which the shares add up to 1.
            sun[hour] = shine / 950
            made = [size * shine for size in systems]
            if hour in idle:
                made[-1] *= left
            charged = discharged = imported = exported = 0.
            if hour in throttled:
                held = sum(made[index] for index in which)
                taken = min(held, max(0., load - (sum(made) - held)))
                lost[hour] = held - taken
                for index in which:
                    made[index] *= taken / held if held else 0.
            rest = sum(made) - load
            if hour in throttled:
                imported, exported = max(0., -rest), max(0., rest)
            elif rest > 0:
                charged = min(rest, capacity - level, 3.)
                exported = rest - charged
                if not feeds_in and exported > 0:
                    lost[hour] = exported
                    made = [value * (sum(made) - exported) / sum(made) for value in made]
                    exported = .001
            else:
                discharged = min(-rest, level, 3.)
                imported = -rest - discharged
            level += charged - discharged
            for meter, value in zip(meters, made):
                meter[hour] = value
            for flow, value in zip(FLOWS[1:], (imported, exported, charged, discharged)):
                flows[flow][hour] = value
    result = {'solar': meters, **{flow: [counter] for flow, counter in flows.items()}}
    if not capacity:
        result['charged'] = result['discharged'] = []
    return result, sun, lost


def total(hours):
    return sum(hours.values())


@pytest.mark.parametrize('country', (True, False))
def test_a_year_that_was_never_curtailed_shows_nothing(country):
    flows, sun, _ = house()
    assert curtailment.find(flows, UTC, sun if country else None) == Curtailed({})


@pytest.mark.parametrize('country', (True, False))
def test_a_curtailed_week_is_found_with_about_the_right_amount(country):
    flows, sun, lost = house(throttled=WEEK)
    found = curtailment.find(flows, UTC, sun if country else None)
    assert set(found.lost) <= set(lost) and not found.blind
    assert total(found.lost) == pytest.approx(total(lost), rel=.15 if country else .25)


def test_another_system_of_the_house_tells_what_was_possible():
    flows, _, lost = house(systems=(5., 3.), capacity=0, throttled=WEEK, which=(0,))
    found = curtailment.find(flows, UTC)
    assert set(found.lost) <= set(lost) and total(found.lost) == pytest.approx(total(lost), rel=.1)


@pytest.mark.parametrize('systems, judged', (((5., 3.), True), ((8., 1.), False)))
def test_a_system_of_less_than_a_quarter_is_not_judged_beside_others(systems, judged):
    flows, _, _ = house(systems=systems, capacity=0, throttled=WEEK, which=(1,))
    assert bool(curtailment.find(flows, UTC).lost) == judged


@pytest.mark.parametrize('idle, left', (
    (noons(*range(40, 52), hours=range(24)), 0.), (noons(*range(40, 52), hours=range(24)), .03),
    (noons(*range(40), hours=range(24)), 0.), (noons(*range(60, 70), hours=range(24)), 0.),
), ids=('failed for twelve days', 'under snow', 'not there yet', 'failed until now'))
def test_a_system_that_is_off_is_not_curtailed_while_another_one_feeds_in(idle, left):
    flows, _, _ = house(systems=(5., 3.), capacity=0, idle=idle, left=left)
    assert curtailment.find(flows, UTC).lost == {}


def test_a_system_that_gives_nothing_at_noon_only_is_curtailed_while_another_one_feeds_in():
    flows, _, _ = house(systems=(5., 3.), capacity=0, idle=WEEK)
    assert set(curtailment.find(flows, UTC).lost) == set(WEEK)


def with_second(flows, second):
    """The counters with another yield of the second system: the grid takes or gives the difference."""
    first, before = flows['solar']
    net = {hour: flows['imported'][0][hour] - flows['exported'][0][hour] + kwh - second[hour]
           for hour, kwh in before.items()}
    return {**flows, 'solar': [first, second], 'imported': [{hour: max(0., kwh) for hour, kwh in net.items()}],
            'exported': [{hour: max(0., -kwh) for hour, kwh in net.items()}]}


@pytest.mark.parametrize('left, found', ((.4, True), (.2, False)))
def test_a_curtailed_system_still_gives_a_part_in_the_morning_and_evening(left, found):
    flows, _, _ = house(systems=(5., 3.), capacity=0)
    week = {hour: kwh * (0. if hour in WEEK else left if at(40, 0) <= hour < at(47, 0) else 1.)
            for hour, kwh in flows['solar'][1].items()}
    assert bool(curtailment.find(with_second(flows, week), UTC).lost) == found


def with_storage_behind(flows, days, gives_back=True):
    """The second system charges a storage behind its modules on the mornings of ``days`` and gives it back at night."""
    second = dict(flows['solar'][1])
    for day in days:
        second.update(dict.fromkeys((at(day, clock) for clock in range(8, 12)), 0.))
        if gives_back:
            second.update({at(day, clock): second[at(day, clock)] + .35 for clock in range(20, 24)})
    return with_second(flows, second)


@pytest.mark.parametrize('gives_back', (True, False))
def test_a_system_with_a_storage_behind_its_modules_is_not_compared_with_the_others(gives_back):
    flows, _, _ = house(systems=(5., 3.), capacity=0)
    found = curtailment.find(with_storage_behind(flows, range(1, 70, 2), gives_back), UTC).lost
    # The same mornings without anything at night pass for curtailed.
    assert bool(found) != gives_back


@pytest.mark.parametrize('systems, reason', (((5., 3.), 'own_storage'), ((9., 1.5), None)))
def test_a_large_storage_behind_the_modules_makes_the_counters_say_nothing(systems, reason):
    flows, _, _ = house(systems=systems, capacity=0)
    assert curtailment.unusable(with_storage_behind(flows, range(1, 70, 2)), False, UTC) == reason


def with_heating_rod(flows):
    """A heating rod takes all that would go into the grid."""
    return {**flows, 'exported': [dict.fromkeys(flows['exported'][0], 0.)]}


@pytest.mark.parametrize('kwp, capacity, country', (
    (6., 8., True), (6., 0., True), (2., 0., True), (6., 8., False), (6., 0., False)))
@pytest.mark.parametrize('much, found', ((curtailment.MUCH, False), (math.inf, True)))
def test_a_heating_rod_that_takes_the_surplus_is_no_curtailing(monkeypatch, kwp, capacity, country, much, found):
    flows, sun, _ = house(systems=(kwp,), capacity=capacity, dark=tuple(range(40, 47)))
    # In the dark week of this house the sun of the country shines as usual.
    sun = {hour: share * (1.7 if at(40, 0) <= hour < at(47, 0) else 1.) for hour, share in sun.items()}
    # Without this limit it passes for curtailing: nothing is left over there either.
    monkeypatch.setattr(curtailment, 'MUCH', much)
    result = curtailment.find(with_heating_rod(flows), UTC, sun if country else None, kwp)
    assert (result != Curtailed({})) == found and bool(result.lost) == (found and country)


def test_curtailing_is_found_although_a_heating_rod_takes_the_surplus_of_the_morning():
    flows, sun, lost = house(capacity=2., feeds_in=False)
    morning = {hour: kwh for hour, kwh in lost.items() if hour.hour < 9}
    made = {hour: kwh + morning.get(hour, 0.) for hour, kwh in flows['solar'][0].items()}
    found = curtailment.find({**flows, 'solar': [made]}, UTC, sun, 6.)
    assert .5 < total(found.lost) / (total(lost) - total(morning)) < 1.1


def stopped(counter, first, last, catches_up):
    """The counter stands still from ``first`` on; in the hour ``last`` it catches up at once or goes on."""
    hours = {hour: kwh for hour, kwh in counter.items() if first <= hour <= last}
    return {**counter, **dict.fromkeys(hours, 0.), last: total(hours) if catches_up else 0.}


@pytest.mark.parametrize('catches_up', (True, False))
@pytest.mark.parametrize('first, last', ((at(40, 8), at(40, 15)), (at(40, 9), at(43, 9))), ids=('a day', 'three days'))
@pytest.mark.parametrize('systems', ((6.,), (5., 3.)), ids=('one system', 'two systems'))
def test_counters_that_stood_still_are_not_taken_for_curtailing(systems, first, last, catches_up):
    flows, sun, _ = house(systems=systems, capacity=0)
    flows = {flow: [stopped(counter, first, last, catches_up) for counter in counters] for flow, counters in flows.items()}
    assert curtailment.find(flows, UTC, sun).lost == {}


def test_counters_that_stood_still_are_not_taken_for_curtailing_while_another_one_goes_on():
    flows, sun, _ = house(systems=(6., 1.), capacity=0)
    still = {flow: [stopped(counter, at(40, 9), at(43, 9), True) for counter in counters]
             for flow, counters in flows.items()}
    assert curtailment.find({**still, 'solar': [still['solar'][0], flows['solar'][1]]}, UTC, sun).lost == {}


def test_a_single_short_curtailment_is_left_out():
    flows, sun, _ = house(throttled=noons(40, hours=range(10, 12)))
    assert curtailment.find(flows, UTC, sun).lost == {}


@pytest.mark.parametrize('hours, found', ((range(10, 13), False), (range(8, 16), True)))
def test_a_day_with_very_little_is_left_out(hours, found):
    flows, sun, _ = house(systems=(1.5,), throttled=noons(40, hours=hours), dark=(40,))
    assert bool(curtailment.find(flows, UTC, sun).lost) == found


@pytest.mark.parametrize('kwp, amount', ((6., True), (None, False)))
def test_a_house_that_never_feeds_in_needs_the_entered_power_for_an_amount(kwp, amount):
    flows, sun, lost = house(capacity=2., feeds_in=False)
    found = curtailment.find(flows, UTC, sun, kwp)
    if amount:
        assert total(found.lost) == pytest.approx(total(lost), rel=.25)
    else:
        assert found.blind and total(found.lost) < .1 * total(lost)


def test_without_the_sun_of_the_country_the_entered_power_says_nothing():
    flows, _, _ = house(capacity=2., feeds_in=False)
    assert curtailment.find(flows, UTC, kwp=6.) == curtailment.find(flows, UTC)


@pytest.mark.parametrize('flow', FLOWS[1:])
def test_missing_hours_of_a_counter_are_not_taken_for_curtailing(flow):
    flows, sun, _ = house(throttled=WEEK)
    gap = {hour: kwh for hour, kwh in flows[flow][0].items() if hour not in WEEK}
    assert curtailment.find({**flows, flow: [gap]}, UTC, sun).lost == {}


def test_a_house_without_yield_has_nothing_to_find():
    flows, _, _ = house()
    assert curtailment.find({**flows, 'solar': [dict.fromkeys(flows['solar'][0], 0.)]}, UTC) == Curtailed({})


def test_others_may_calculate_in_between_and_stop_it():
    flows, sun, _ = house(throttled=WEEK)
    pauses = []
    curtailment.find(flows, UTC, sun, pause=lambda: pauses.append(1))
    assert pauses

    class Stopped(Exception):
        pass

    def stop():
        raise Stopped

    with pytest.raises(Stopped):
        curtailment.find(flows, UTC, sun, pause=stop)


@pytest.mark.parametrize('changed, storage, reason', (
    ({}, True, None), ({'solar': []}, True, 'no_producers'), ({'imported': [{}]}, True, 'no_grid'),
    ({'exported': []}, True, 'no_export'), ({'charged': []}, True, 'no_battery'),
    ({'discharged': [{}]}, True, 'no_battery'), ({'charged': [], 'discharged': []}, False, None),
    ({'imported': [{FIRST: 1., FIRST + HOUR: 2.}]}, True, 'whole_kwh')))
def test_when_the_counters_cannot_tell(changed, storage, reason):
    flows, _, _ = house()
    assert curtailment.unusable({**flows, **changed}, storage, UTC) == reason


# What the pages say about it. 100 days up to the day before NOW, 30 kWh of sun a day.
NOW = datetime(2026, 7, 10, 12, tzinfo=UTC)
START = date(2026, 4, 1)


def counted(exported=10., storage=True, days=100):
    hours = [at(day, 12) for day in range(days)]
    flows = {flow: [dict.fromkeys(hours, kwh)] for flow, kwh in zip(FLOWS, (30., 1., exported, 5., 4.))}
    return flows if storage else {**flows, 'charged': [], 'discharged': []}


def lost_on(*days, kwh=20., hour=12):
    return {at(day, hour): kwh for day in days}


def describe(lost, flows=None, blind=(), zone=UTC, **values):
    return curtailment.describe(Curtailed(lost, frozenset(blind)), flows or counted(), NOW, zone, **values)


@pytest.mark.parametrize('lost, exported, blind, price, state', (
    ({}, 10., 0, .1, 'none'),
    (lost_on(10, kwh=2.), 10., 0, .1, 'none'),
    (lost_on(10, 11, 12), 10., 0, .1, 'unwanted'),
    (lost_on(10, 11, 12), 10., 0, 0., 'wanted'),
    (lost_on(97, 98, 99, kwh=35.), 10., 0, .1, 'recent'),
    (lost_on(98, 99, kwh=50.), 10., 0, .1, 'unwanted'),
    (lost_on(97, 98, 99, kwh=35.), 10., 0, 0., 'wanted'),
    (lost_on(10, 11, 12), 0., 0, .1, 'limited'),
    (lost_on(10, kwh=40.), 0., 11, .1, 'uncounted'),
    (lost_on(10, kwh=40.), 0., 10, .1, 'limited'),
    ({}, 10., 11, .1, 'unclear'),
    ({}, 10., 10, .1, 'none'),
    ({}, 0., 0, .1, 'unclear'),
))
def test_the_state_of_what_was_found(lost, exported, blind, price, state):
    blind_hours = [at(day, 11) for day in range(blind)]
    assert describe(lost, counted(exported), blind_hours, prices=dict.fromkeys(lost, price))['state'] == state


@pytest.mark.parametrize('lost, exported, blind, sun, state, needs', (
    (lost_on(10, kwh=40.), 0., 11, False, 'uncounted', 'sun'), (lost_on(10, kwh=40.), 0., 11, True, 'uncounted', 'size'),
    (lost_on(10, kwh=40.), 0., 10, False, 'limited', None),
    ({}, 10., 11, False, 'unclear', 'sun'), ({}, 10., 11, True, 'unclear', 'size'),
    # Without the sun of the country a house that never feeds in is never said to lose nothing.
    ({}, 0., 0, False, 'unclear', 'sun'), ({}, 0., 0, True, 'none', None),
))
def test_without_an_amount_no_number_is_given_but_what_is_missing(lost, exported, blind, sun, state, needs):
    result = describe(lost, counted(exported), [at(day, 11) for day in range(blind)], sun=sun)
    assert (result['state'], result['needs']) == (state, needs)
    amounts = [result[name] for name in ('kwh', 'recent_kwh', 'unwanted_kwh', 'eur')]
    assert all(value is None for value in amounts) if needs else None not in amounts


def test_the_numbers_of_what_was_found():
    result = describe({**lost_on(10, 11), **lost_on(95, kwh=5.)}, blind=[at(3, 11), at(3, 12), at(4, 11)], feed_in=.1)
    assert (result['days'], result['recent_days'], result['blind_days']) == (3, 1, 2)
    assert (result['kwh'], result['recent_kwh'], result['unwanted_kwh'], result['eur']) == (45., 5., 45., 4.5)
    assert (result['unwanted_since'], result['recent_since']) == ('2026-04-11', '2026-07-05')
    assert (result['from'], result['whole_year'], result['storage'], result['no_feed_in']) == (
        '2026-04-01', False, True, False)


def test_a_year_of_yield_is_a_whole_one():
    assert describe({}, counted(days=335), zone=UTC)['from'] == '2026-04-01'
    later = curtailment.describe(Curtailed({}), counted(days=335), NOW + timedelta(days=235), UTC)
    assert later['whole_year']


@pytest.mark.parametrize('why, storage, exported, soc, price, missing', (
    ('silent', True, 10., 100., .1, True),
    ('blocked', True, 10., 40., .1, False),
    ('limit', True, 0., 100., -.1, False),
    ('price', True, 10., 100., 0., False),
    ('full', True, 10., 95., .1, False),
    ('idle', True, 10., None, .1, False),
    ('open', False, 10., None, .1, False),
))
def test_why_nothing_took_the_power(why, storage, exported, soc, price, missing):
    flows, hour = counted(exported, storage), at(10, 12)
    if missing:
        del flows['charged'][0][hour]
    levels = {} if soc is None else {**{at(day, 20): 100. for day in range(5)}, hour: soc}
    result = describe({hour: 50.}, flows, soc=levels, prices={hour: price})
    # A house that never feeds in names only the times that were not meant to be.
    if why == 'limit':
        assert (result['unwanted_kwh'], result['periods'], result['state']) == (0., [], 'limited')
    else:
        assert [period['why'] for period in result['periods']] == [why]
        assert result['unwanted_kwh'] == (0. if why == 'price' else 50.)


@pytest.mark.parametrize('selling, price, eur', ((False, .2, 1.6), (True, .2, 4.), (True, -.1, 0.), (False, -.1, 0.)))
def test_the_money_that_feeding_in_would_have_brought(selling, price, eur):
    lost = lost_on(10)
    assert describe(lost, prices=dict.fromkeys(lost, price), feed_in=.08, selling=selling)['eur'] == eur


def test_the_price_of_the_exchange_never_takes_money_away():
    lost = lost_on(10)
    # Silent counts as not meant to be, also while the exchange price is below zero.
    flows = counted()
    del flows['charged'][0][at(10, 12)]
    assert describe(lost, flows, prices=dict.fromkeys(lost, -.1), selling=True)['eur'] == 0.


def test_the_weeks_run_from_the_first_to_today_and_add_up():
    lost = {**lost_on(10, 11, 12), **lost_on(50, kwh=7.)}
    result = describe(lost, prices={at(50, 12): 0.})
    mondays = [date.fromisoformat(week[0]) for week in result['weeks']]
    assert (mondays[0], mondays[-1]) == (date(2026, 3, 30), date(2026, 7, 6))
    assert all(later - earlier == timedelta(days=7) for earlier, later in zip(mondays, mondays[1:]))
    assert sum(week[1] for week in result['weeks']) == 60. and sum(week[2] for week in result['weeks']) == 7.
    assert sum(week[1] + week[2] for week in result['weeks']) == result['kwh']


def test_days_close_together_are_one_time():
    result = describe(lost_on(10, 12, 15))
    assert result['periods'] == [{'from': '2026-04-11', 'to': '2026-04-13', 'kwh': 40., 'why': 'idle'},
                                 {'from': '2026-04-16', 'to': '2026-04-16', 'kwh': 20., 'why': 'idle'}]


def test_the_five_largest_times_are_named_first():
    lost = {at(10 * index, 12): kwh for index, kwh in enumerate((3., 9., 5., 8., 4., 7., 6.))}
    result = describe(lost)
    assert [period['kwh'] for period in result['periods']] == [9., 8., 7., 6., 5.]
    assert result['unwanted_since'] == '2026-04-11' and result['recent_since'] == '2026-05-31'


@pytest.mark.parametrize('exported, state, worth', ((0., 'limited', True), (10., 'unwanted', False)))
def test_the_surplus_is_worth_nothing_while_the_house_may_not_feed_in(exported, state, worth):
    result = describe(lost_on(10, 11), counted(exported))
    assert (result['state'], curtailment.worthless(result)) == (state, worth)


@pytest.mark.parametrize('described', ({'state': 'unknown'}, {'state': 'none', 'no_feed_in': True}))
def test_nothing_found_says_nothing_about_the_worth(described):
    assert not curtailment.worthless(described)


@pytest.mark.parametrize('zone, day', ((UTC, '2026-04-11'), (BERLIN, '2026-04-12')))
def test_the_days_are_those_of_the_time_zone(zone, day):
    [period] = describe(lost_on(10, hour=23), zone=zone)['periods']
    assert (period['from'], period['to']) == (day, day)


def flat(noon_solar=1., noon_exported=0., charged=0.):
    """A house taking 1 kW all day, its roof giving up to 1 kW around noon; the export meter shows a trace once."""
    hours = [at(day, clock) for day in range(70) for clock in range(24)]
    sunny = lambda hour: 9 <= hour.hour < 15
    solar = {hour: noon_solar if sunny(hour) else 0. for hour in hours}
    exported = {hour: noon_exported if sunny(hour) else 0. for hour in hours}
    exported[at(0, 0)] = .001
    taken = {hour: charged if sunny(hour) else 0. for hour in hours}
    return {'solar': [solar], 'imported': [{hour: max(0., 1. - solar[hour]) for hour in hours}],
            'exported': [exported], 'charged': [taken],
            'discharged': [{**dict.fromkeys(hours, 0.), at(0, 20): 1.}]}


@pytest.mark.parametrize('sun', (False, True))
def test_a_roof_that_just_covers_the_house_is_never_said_to_lose_nothing_without_a_comparison(sun):
    flows = flat()
    shares = {hour: (9 <= hour.hour < 15) / (6 * 365) for hour in flows['solar'][0]} if sun else None
    found = curtailment.find(flows, UTC, shares, 6. if sun else None)
    result = describe(found.lost, flows, found.blind, sun=sun)
    if sun:
        assert result['state'] == 'limited' and result['kwh'] > 100
    else:
        assert (result['state'], result['kwh'], result['eur'], result['needs']) == ('uncounted', None, None, 'sun')


def test_a_storage_charging_at_full_power_is_no_curtailing_although_there_is_room():
    # 3 kW charge and 1 kW taken by the house: whatever the roof could have given besides stays unsaid.
    flows = flat(noon_solar=4., charged=3.)
    assert curtailment.find(flows, UTC) == Curtailed({})


@pytest.mark.parametrize('top, level, why', ((80., 80., 'full'), (80., 40., 'blocked')))
def test_a_storage_that_only_charges_to_80_percent_is_full_there(top, level, why):
    levels = {**{at(day, 20): top for day in range(5)}, at(10, 12): level}
    assert [period['why'] for period in describe({at(10, 12): 50.}, soc=levels)['periods']] == [why]


def test_curtailing_at_noon_is_found_although_the_storage_sells_in_the_evening():
    flows, sun, lost = house(throttled=WEEK)
    for day in range(40, 47):
        for flow in ('exported', 'discharged'):
            flows[flow][0][at(day, 20)] += 1.
    found = curtailment.find(flows, UTC, sun)
    assert set(found.lost) <= set(lost) and total(found.lost) == pytest.approx(total(lost), rel=.15)


def test_a_throttled_roof_is_found_while_the_balcony_feeds_in():
    flows, _, lost = house(systems=(6., .8), capacity=0, throttled=WEEK, which=(0,))
    assert any(flows['exported'][0][hour] > .1 for hour in WEEK)
    found = curtailment.find(flows, UTC)
    assert set(found.lost) <= set(lost) and total(found.lost) == pytest.approx(total(lost), rel=.15)


@pytest.mark.parametrize('hours, unclear', ((range(10, 12), False), (range(9, 15), True)))
def test_short_stretches_that_say_nothing_alone_make_no_house_unclear(hours, unclear):
    # Throttled every day, so that no day around says what is usual, and nothing else to compare with.
    flows, _, _ = house(throttled=noons(*range(70), hours=hours))
    found = curtailment.find(flows, UTC)
    assert bool(found.blind) == unclear
    assert (describe(found.lost, flows, found.blind)['state'] == 'unclear') == unclear
