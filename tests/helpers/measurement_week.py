"""A week of hourly means of a correctly measured house, for the check of the house measurements; no tests."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import pi, sin

from custom_components.eos_energiezentrale.energy.measurements.plausibility import Frame, Hour

START = datetime(2026, 11, 2, tzinfo=timezone.utc)
CLOUDS = (1., .4, .8, .2, 1., .6, .9)
FRAME = Frame(pv_peak_w=8000, annual_kwh=4500, grid_limit_w=17250, battery=False)


def week(battery=False, extra_pv=0., pv_offset=0., start=START):
    """A week of hourly means of a house that is measured correctly: 8 kWp, base load of 400 W,
    grid = house + battery charge - PV. ``extra_pv`` is a second unmeasured plant, ``pv_offset`` a PV sensor
    that never reads zero; ``start`` is midnight UTC of the first day."""
    hours = []
    for day, cloud in enumerate(CLOUDS):
        for hour in range(24):
            bell = sin(pi * (hour + .5 - 6) / 12) if 6 <= hour < 18 else 0.
            pv = 8000 * .85 * bell * cloud
            house = 400 + 250 * (7 <= hour < 9) + 500 * (18 <= hour < 22) + 60 * sin(hour * (day + 1))
            stored = max(-2500., min(3000., pv - house)) if battery else 0.
            hours.append(Hour(start + timedelta(days=day, hours=hour), solar=pv + pv_offset,
                              grid=house + stored - pv - extra_pv * bell, house=house,
                              battery=stored if battery else None, night=hour < 6 or hour >= 19))
    return hours


def scaled(hours, **factors):
    return [replace(hour, **{key: getattr(hour, key) * factor for key, factor in factors.items()
                             if getattr(hour, key) is not None}) for hour in hours]
