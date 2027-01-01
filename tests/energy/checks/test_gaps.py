from datetime import datetime, timedelta, timezone

import pytest

from custom_components.eos_energiezentrale.energy.checks.gaps import Sensor, check_gaps

from helpers.plant_data import ZONE

END = datetime(2026, 6, 20, 12, tzinfo=timezone.utc)
SLOT = timedelta(minutes=5)


def slots(missing=(), days=10):
    """The 5-minute slots of the last days without the missing ones."""
    every = (END - SLOT * index for index in range(1, int(timedelta(days=days) / SLOT) + 1))
    return frozenset(moment for moment in every if moment not in missing)


def every_night(first, last):
    """All slots of the same hours on every day, given in local time."""
    every = (END - SLOT * index for index in range(1, int(timedelta(days=10) / SLOT) + 1))
    return frozenset(moment for moment in every if first <= moment.astimezone(ZONE).hour < last)


def dropouts(*ages):
    """Ten minutes each, a number of days and hours before the end."""
    return frozenset(END - timedelta(days=days, hours=hours) + SLOT * step
                     for days, hours in ages for step in range(2))


FIVE = dropouts((1, 2), (2, 3), (3, 1), (4, 4), (5, 0))


def check(*missing, night_hours=frozenset()):
    sensors = [Sensor(key, key.title(), slots(gone)) for key, gone in zip(('grid', 'solar', 'house'), missing)]
    return [(item.check, item.state, item.code, item.subject) for item in check_gaps(sensors, END, ZONE, night_hours)]


def test_a_value_missing_every_night_is_reported_with_its_times():
    sensors = [Sensor('grid', 'Netzbezug', slots(every_night(2, 4))), Sensor('solar', 'Solar', slots())]
    gap, drops = check_gaps(sensors, END, ZONE)
    assert (gap.check, gap.code, gap.subject, gap.signature) == ('M5', 'gap_daily', 'Netzbezug', 'gap:grid:02')
    assert gap.numbers == {'sensor': 'grid', 'start': '02:00', 'end': '04:00', 'minutes': 120, 'days': 7}
    assert gap.chart == {'type': 'gap', 'parts': [[120, 240]]}
    assert (drops.check, drops.state) == ('W2', 'ok')


def test_a_gap_over_midnight_is_drawn_in_two_parts():
    late = every_night(23, 24) | every_night(0, 1)
    sensors = [Sensor('grid', 'Netzbezug', slots(late)), Sensor('solar', 'Solar', slots())]
    gap, _ = check_gaps(sensors, END, ZONE)
    assert (gap.numbers['start'], gap.numbers['end']) == ('23:00', '01:00')
    assert gap.chart['parts'] == [[0, 60], [1380, 1440]]


def test_repeated_short_dropouts_during_the_day_are_reported():
    sensors = [Sensor('grid', 'Netzbezug', slots(FIVE)), Sensor('solar', 'Solar', slots())]
    daily, drops = check_gaps(sensors, END, ZONE)
    assert (daily.check, daily.state) == ('M5', 'ok')
    assert (drops.check, drops.code, drops.subject) == ('W2', 'drops', 'Netzbezug')
    assert drops.numbers == {'sensor': 'grid', 'count': 5, 'minutes': 50, 'longest': 10}


def test_a_time_all_sensors_miss_is_a_restart_and_no_dropout():
    assert check(FIVE, FIVE) == [('M5', 'ok', 'no_daily_gap', ''), ('W2', 'ok', 'no_drops', '')]


def test_dropouts_in_the_dark_do_not_count():
    night = frozenset(moment.replace(minute=0) for moment in FIVE)
    assert check(FIVE, (), night_hours=night) == [('M5', 'ok', 'no_daily_gap', ''), ('W2', 'ok', 'no_drops', '')]


def inverter_asleep(days=10):
    """The slots an inverter gives no value in: from a while before the night until well after it, never the same."""
    every = (END - SLOT * index for index in range(1, int(timedelta(days=days) / SLOT) + 1))
    gone = set()
    for moment in every:
        local = moment.astimezone(ZONE)
        minute, day = local.hour * 60 + local.minute, local.toordinal()
        if not 330 + 5 * (day % 6) <= minute < 1270 - 5 * (day % 5):
            gone.add(moment)
    return frozenset(gone)


def dark(days=10):
    """The full hours in which the sun is down: from 22 to 5 o'clock local time."""
    every = (END - timedelta(hours=index) for index in range(1, days * 24 + 1))
    return frozenset(hour for hour in every if not 5 <= hour.astimezone(ZONE).hour < 22)


def test_the_solar_sensor_of_a_sleeping_inverter_is_no_dropout():
    # Grid and house go on all night; only the solar sensor is silent from dusk to dawn.
    assert check((), inverter_asleep(), (), night_hours=dark()) == [('M5', 'ok', 'no_daily_gap', ''),
                                                                    ('W2', 'ok', 'no_drops', '')]


def test_dropouts_of_the_solar_sensor_at_noon_are_reported_although_it_sleeps_at_night():
    assert check((), inverter_asleep() | FIVE, (), night_hours=dark()) == [
        ('M5', 'ok', 'no_daily_gap', ''), ('W2', 'finding', 'drops', 'Solar')]


def test_the_same_gaps_of_the_meter_are_still_reported():
    assert [(check, state, code) for check, state, code, _ in check(inverter_asleep(), (), (), night_hours=dark())] == [
        ('M5', 'finding', 'gap_daily'), ('W2', 'finding', 'drops')]


def test_with_one_sensor_alone_dropouts_cannot_be_told_from_restarts():
    assert check(()) == [('M5', 'ok', 'no_daily_gap', ''), ('W2', 'unknown', 'single_sensor', '')]


@pytest.mark.parametrize('sensors, reason', (
    ((), 'no_sensors'),
    ((Sensor('grid', 'Netzbezug', frozenset()),), 'no_statistics'),
    ((Sensor('grid', 'Netzbezug', slots(days=3)),), 'too_few_days'),
))
def test_without_enough_values_nothing_counts_as_in_order(sensors, reason):
    items = check_gaps(sensors, END, ZONE)
    assert [(item.check, item.state, item.code) for item in items] == [('M5', 'unknown', reason),
                                                                       ('W2', 'unknown', reason)]
