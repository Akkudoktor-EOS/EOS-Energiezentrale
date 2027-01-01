"""Invented data of a house with several solar systems, for the checks of the plant."""
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from custom_components.eos_energiezentrale.energy.checks.gaps import SLOT, Sensor
from custom_components.eos_energiezentrale.energy.checks.producers import Plane, Producer
from custom_components.eos_energiezentrale.energy.checks.report import Data

ZONE = ZoneInfo('Europe/Berlin')


def weather(day):
    """A share of sunshine between 0.5 and 1 that changes from day to day."""
    return .5 + (day.toordinal() * 7 % 11) / 20


def hour(day, at):
    """The UTC start of a local hour."""
    return datetime.combine(day, time(at), ZONE).astimezone(timezone.utc)


def span(first, last):
    """The days from ``first`` up to but without ``last``."""
    return [first + timedelta(days=index) for index in range((last - first).days)]


def system(name, kwh, first, last, factor=lambda day: 1.):
    """A system that yields ``kwh`` on a clear day, spread over the six hours around noon."""
    hours = {}
    for day in span(first, last):
        for at in range(10, 16):
            hours[hour(day, at)] = kwh * weather(day) * factor(day) / 6
    return Producer(name.lower(), name, hours)


def nights(first, last):
    """The dark hours of the days: from 21 to 5 o'clock local time."""
    return frozenset(hour(day, at) for day in span(first, last) for at in (*range(5), *evenings()))


def evenings():
    return 21, 22, 23


def with_storage(producer, days, charge=1.5, discharge=.3, discharge_hours=(21, 22, 23)):
    """On these days the meter of the system also counts a storage: ``charge`` kWh an hour around noon and ``discharge``
    an hour in the evening."""
    for day in days:
        for at in (11, 12, 13):
            producer.hours[hour(day, at)] += charge
        for at in discharge_hours:
            producer.hours[hour(day, at)] = discharge
    return producer


def series(first, last, value):
    """``{UTC hour start: value(day, local hour)}`` for every hour of the days."""
    return {hour(day, at): value(day, at) for day in span(first, last) for at in range(24)}


def _slots(now, missing=lambda local: False):
    """The 5-minute slots of the last eight days without those ``missing`` says."""
    start = now - timedelta(days=8)
    slots = (start + SLOT * index for index in range(int(timedelta(days=8) / SLOT)))
    return frozenset(slot for slot in slots if not missing(slot.astimezone(ZONE)))


def example():
    """An invented house in August with several things to report: a silent meter at night, a system that yields far
    less since the start of the month, another one that does not fit its entry, a higher consumption at night and grid
    draw despite a charged battery. One system has no entry in EOS."""
    today, first = date(2026, 8, 20), date(2025, 11, 1)
    now = datetime(2026, 8, 20, 9, tzinfo=ZONE).astimezone(timezone.utc)
    producers = (
        system('Dach', 30., first, today),
        system('Carport', 7.2, first, today, lambda day: .35 if day >= date(2026, 8, 2) else 1.),
        system('Anbau', 7.2, date(2026, 7, 1), today),
        system('Werkstatt', 3., first, today),
    )
    nights = date(2026, 5, 1)
    recent = today - timedelta(days=7)

    def house(day, at):
        if at < 5:
            return 420. if day > recent else 310.
        return 650.

    def grid(day, at):
        if at >= 22 or at < 6:
            return 90.
        return 450. if at < 9 or at >= 17 else -900.

    def battery(day, at):
        if at >= 22 or at < 6:
            return -180.
        return 900. if 10 <= at < 16 else -50.

    return Data(
        now, ZONE, slot_end=now - timedelta(minutes=10),
        sensors=(Sensor('grid', 'Stromzähler', _slots(now, lambda local: local.hour == 2 and local.minute < 25)),
                 Sensor('house', 'Hausverbrauch', _slots(now))),
        night_hours=frozenset(),
        producers=producers,
        planes=(Plane('Dach Süd', 6.), Plane('Carport', 1.6), Plane('Anbau', .4)),
        latitude=50.,
        house=series(nights, today, house),
        total=series(nights, today, lambda day, at: house(day, at) + 150.),
        grid=series(nights, today, grid),
        battery=series(nights, today, battery),
        soc=series(nights, today, lambda day, at: 60.),
        min_soc=10., max_discharge_w=5000.,
        measurement={'status': 'ok', 'findings': [], 'checks': ['balance', 'night', 'consumption'], 'hours': 168},
        price=.32,
    )
