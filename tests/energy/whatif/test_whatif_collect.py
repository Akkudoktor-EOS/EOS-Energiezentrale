from datetime import date, datetime, timedelta, timezone
import math
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.whatif.collect import FLOWS, build_year, stand_ins
from custom_components.eos_energiezentrale.energy.whatif.inputs import missing

ZONE = ZoneInfo('Europe/Berlin')
NOW = datetime(2026, 5, 20, 12, 30, tzinfo=timezone.utc)
FIRST = datetime(2026, 1, 9, 23, tzinfo=timezone.utc)


def counters(days=130):
    hours = [FIRST + timedelta(hours=index) for index in range(days * 24 + 12)]
    sun = {hour: 2. if 9 <= hour.hour < 15 else 0. for hour in hours}
    charged = {hour: 1. if 9 <= hour.hour < 15 else 0. for hour in hours}
    discharged = {hour: 1. if 17 <= hour.hour < 22 else 0. for hour in hours}
    # The house always needs 1.2 kWh.
    bought = {hour: max(0., 1.2 - sun[hour] + charged[hour] - discharged[hour]) for hour in hours}
    sold = {hour: max(0., sun[hour] - charged[hour] - 1.2) for hour in hours}
    return {'imported': [bought], 'exported': [sold], 'solar': [sun], 'charged': [charged], 'discharged': [discharged]}


def test_consumption_is_the_balance_of_the_counters():
    year, facts = build_year(counters(), NOW, ZONE)
    assert facts == {'from': date(2026, 1, 10), 'to': date(2026, 5, 19), 'days': 130, 'measured': 130}
    assert len(year.load) == 130 * 24 - 1  # one hour less in the night of the clock change
    assert all(kwh == pytest.approx(1.2) for kwh in year.load)
    assert year.local[0] == ((2026, 1), 0) and year.local[-1] == ((2026, 5), 23)
    assert year.market is None and {key for key, _ in year.local} == {(2026, month) for month in range(1, 6)}


def test_a_short_gap_is_spread():
    flows = counters()
    solar = flows['solar'][0]
    noon = datetime(2026, 3, 3, 12, tzinfo=timezone.utc)
    solar[noon] += sum(solar.pop(noon - timedelta(hours=step)) for step in (1, 2))
    year, facts = build_year(flows, NOW, ZONE)
    assert facts['measured'] == 130
    assert max(year.load) == pytest.approx(1.2)


def test_a_gap_of_some_days_is_filled():
    flows = counters()
    charged = flows['charged'][0]
    gap = [hour for hour in charged if date(2026, 4, 1) <= hour.astimezone(ZONE).date() <= date(2026, 4, 6)]
    end = max(gap) + timedelta(hours=1)
    charged[end] += sum(charged.pop(hour) for hour in gap)
    year, facts = build_year(flows, NOW, ZONE)
    assert facts['days'] == 130 and facts['measured'] == 123
    assert len(year.load) == 130 * 24 - 1 and all(kwh == pytest.approx(1.2) for kwh in year.load)


def test_the_meters_without_a_storage_are_kept_apart_also_through_a_gap():
    flows = counters()
    assert build_year(flows, NOW, ZONE)[0].roof is None
    roof = flows['solar'][0]
    hybrid = {hour: .5 if hour.hour < 4 else 0. for hour in roof}
    flows['solar'], flows['roof'] = [roof, hybrid], [roof]
    gap = [hour for hour in roof if date(2026, 4, 1) <= hour.astimezone(ZONE).date() <= date(2026, 4, 6)]
    end = max(gap) + timedelta(hours=1)
    roof[end] += sum(roof.pop(hour) for hour in gap)
    year, facts = build_year(flows, NOW, ZONE)
    assert facts['measured'] < facts['days'] and len(year.roof) == len(year.solar)
    # The days that stand in bring both series along.
    assert set(year.roof) == {0., 2.}
    assert {total - part for total, part in zip(year.solar, year.roof)} == {0., .5}


def test_a_long_gap_is_filled_from_both_sides():
    # Every day has its own consumption, its number in hundredths of a kWh; 1 to 16 April are impossible.
    first = date(2026, 1, 10)
    hours = [FIRST + timedelta(hours=index) for index in range(130 * 24 + 12)]
    days = {hour: (hour.astimezone(ZONE).date() - first).days for hour in hours}
    lost = range((date(2026, 4, 1) - first).days, (date(2026, 4, 17) - first).days)
    imported = {hour: 900. if day in lost else day / 100 for hour, day in days.items()}
    year, facts = build_year({'imported': [imported]}, NOW, ZONE)
    assert facts['days'] == 130 and facts['measured'] == 114
    noon = [round(kwh * 100) for (_, clock), kwh in zip(year.local, year.load) if clock == 12]
    # The first eight repeat the days before backwards, the last eight the days after, each of them once.
    assert noon[lost.start:lost.stop] == [*range(lost.start - 1, lost.start - 9, -1), *range(lost.stop + 7, lost.stop - 1, -1)]
    assert noon[:lost.start] == list(range(lost.start)) and noon[lost.stop:] == list(range(lost.stop, 130))


@pytest.mark.parametrize('lost, taken', [
    ([5], [4]), ([5, 6], [4, 7]), ([5, 6, 7], [4, 3, 8]),
    # At an end of the year the days of the other side serve, the last one there again where none is left.
    ([8, 9], [7, 6]), ([1, 2, 3, 4], [0, 0, 6, 5])])
def test_which_day_takes_the_place_of_a_lost_one(lost, taken):
    rows = [None if day in lost else [day] for day in range(10)]
    assert [stand_ins(rows)[day] for day in lost] == taken


def house_meters(balcony=0., listed=True, days=130):
    """A house of 0.4 kWh an hour with 2.6 kWh of roof sun from 9 to 15 o'clock; ``balcony``: kWh an hour of a second
    system then, ``listed`` whether the dashboard has its meter."""
    hours = [FIRST + timedelta(hours=index) for index in range(days * 24 + 12)]
    sun = {hour: 2.6 if 9 <= hour.hour < 15 else 0. for hour in hours}
    small = {hour: balcony if 9 <= hour.hour < 15 else 0. for hour in hours}
    bought = {hour: max(0., .4 - sun[hour] - small[hour]) for hour in hours}
    sold = {hour: max(0., sun[hour] + small[hour] - .4) for hour in hours}
    return {'imported': [bought], 'exported': [sold], 'solar': [sun, small] if listed else [sun]}


def whole_kwh(flows):
    """The counters of meters that count whole kWh only."""
    result = {}
    for flow, counters_of_flow in flows.items():
        result[flow] = []
        for counter in counters_of_flow:
            total, counted, values = 0., 0, {}
            for hour in sorted(counter):
                total += counter[hour]
                values[hour] = math.floor(total) - counted
                counted += values[hour]
            result[flow].append(values)
    return result


def test_meters_that_count_whole_kwh_or_report_late_lose_no_day():
    year, facts = build_year(whole_kwh(house_meters()), NOW, ZONE)
    assert facts['measured'] == facts['days'] == 130 and min(year.load) >= 0
    assert sum(year.load) == pytest.approx(130 * 24 * .4, rel=.02)
    flows = house_meters()
    solar = flows['solar'][0]
    flows['solar'] = [{hour + timedelta(hours=1): kwh for hour, kwh in solar.items()}]
    assert build_year(flows, NOW, ZONE)[1]['measured'] == 130


def test_a_solar_system_that_the_dashboard_lacks_is_named():
    year, facts = build_year(house_meters(1., listed=False), NOW, ZONE)
    assert year is None and facts['mismatch']
    assert missing({**dict.fromkeys(FLOWS, ['meter']), 'charged': [], 'discharged': []}, True, False, False, facts,
                   NOW, ZONE) == {'code': 'mismatch'}
    assert build_year(house_meters(1.), NOW, ZONE)[1]['measured'] == 130
    # Days without values are a gap, not meters that do not fit.
    flows = house_meters()
    for hour in [hour for hour in flows['imported'][0] if hour.month in (2, 3)]:
        del flows['imported'][0][hour]
    year, facts = build_year(flows, NOW, ZONE)
    assert year is None and not facts['mismatch']


def test_a_battery_that_came_later_is_no_gap():
    flows = counters()
    after = datetime(2026, 4, 1, tzinfo=timezone.utc)
    for name in ('charged', 'discharged'):
        flows[name] = [{hour: kwh for hour, kwh in flows[name][0].items() if hour >= after}]
    _, facts = build_year(flows, NOW, ZONE)
    assert facts['days'] == 130


def test_impossible_hours_and_too_few_days():
    flows = counters()
    flows['imported'][0][datetime(2026, 2, 2, 8, tzinfo=timezone.utc)] = 900.
    assert build_year(flows, NOW, ZONE)[1]['measured'] == 129
    year, facts = build_year(counters(60), datetime(2026, 3, 11, 12, tzinfo=timezone.utc), ZONE)
    assert year is None and facts['days'] == 60


def test_the_night_of_the_clock_change_in_autumn():
    now = datetime(2026, 11, 10, 12, tzinfo=timezone.utc)
    hours = [datetime(2026, 7, 1, tzinfo=timezone.utc) + timedelta(hours=index) for index in range(24 * 140)]
    year, facts = build_year({'imported': [{hour: hour.hour / 10 for hour in hours}]}, now, ZONE)
    assert facts['measured'] == facts['days']
    assert [clock for _, clock in year.local].count(2) == facts['days'] + 1
    first = datetime(2026, 7, 1, 22, tzinfo=timezone.utc)
    last = datetime(2026, 11, 9, 23, tzinfo=timezone.utc)
    assert sum(year.load) == pytest.approx(sum(hour.hour / 10 for hour in hours if first <= hour < last))


def test_market_prices_need_nearly_every_hour():
    flows = counters()
    market = {hour: .1 for hour in flows['imported'][0]}
    assert set(build_year(flows, NOW, ZONE, market, .07)[0].market) == {.1}
    few = {hour: price for hour, price in market.items() if hour.hour != 3}
    few = {hour: price for hour, price in few.items() if hour.day > 3 or hour.hour > 12}
    assert build_year(flows, NOW, ZONE, few, .07)[0].market is None


def test_the_night_of_a_clock_change_at_midnight():
    # In Santiago the clock jumps from 0:00 to 1:00; a day before that takes the change day as its stand-in.
    zone = ZoneInfo('America/Santiago')
    hours = [datetime(2026, 7, 1, tzinfo=timezone.utc) + timedelta(hours=index) for index in range(24 * 140)]
    flows = {'imported': [{hour: 900. if hour.astimezone(zone).date() in (date(2026, 9, 4), date(2026, 9, 5)) else 1.
                           for hour in hours}]}
    year, facts = build_year(flows, datetime(2026, 11, 10, 12, tzinfo=timezone.utc), zone)
    assert facts['measured'] == facts['days'] - 2
    assert len(year.load) == facts['days'] * 24 - 1 and set(year.load) == {1.}


def test_the_curtailed_power_goes_to_its_hours():
    noon, night = datetime(2026, 3, 3, 12, tzinfo=timezone.utc), datetime(2026, 3, 3, 1, tzinfo=timezone.utc)
    year, _ = build_year(counters(), NOW, ZONE, lost={noon: 1.5})
    index = year.lost.index(1.5)
    assert sum(year.lost) == 1.5 and year.local[index] == ((2026, 3), noon.astimezone(ZONE).hour)
    assert year.solar[index] == 2. and year.available[index] == 3.5 and year.roof is None
    assert not any(build_year(counters(), NOW, ZONE)[0].lost)
    assert not any(build_year(counters(), NOW, ZONE, lost={night - timedelta(days=400): 1.})[0].lost)


def test_a_replaced_day_takes_the_curtailed_power_of_its_stand_in():
    flows = counters()
    charged = flows['charged'][0]
    gap = [hour for hour in charged if date(2026, 4, 1) <= hour.astimezone(ZONE).date() <= date(2026, 4, 6)]
    charged[max(gap) + timedelta(hours=1)] += sum(charged.pop(hour) for hour in gap)
    # Only the last day before the gap was curtailed; what was found inside the gap does not count.
    before = datetime(2026, 3, 31, 10, tzinfo=timezone.utc)
    year, _ = build_year(flows, NOW, ZONE, lost={before: 1., before + timedelta(days=2): 7.})
    assert set(year.lost) == {0., 1.} and sum(year.lost) == 2.
