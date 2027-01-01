"""What the season alone does to a solar surface: the power it can give at a time of the year, by its direction and tilt.

A roof to the north gets almost no direct sun in autumn, a wall to the south gets more of it than in summer. Without
that the checks would take the season for a defect. A plain model is enough for it: direct sun through the air mass,
an even diffuse sky, no shade and no temperature."""
from functools import lru_cache
from math import asin, atan2, cos, pi, radians, sin

# Half hours of a day in solar time.
STEPS = 48
# Direct sun above the atmosphere (kW/m²), what is left of it through one air mass, and the diffuse share of a clear sky.
SOLAR, CLEAR_AIR, DIFFUSE = 1.361, .7, .12
# Weather as (share of the direct sun of a clear day, diffuse share): usual and mostly clear days.
USUAL, SUNNY = (.45, .22), (.8, .16)


@lru_cache(maxsize=1024)
def _path(day_of_year, latitude):
    """``[(sine of the height, azimuth from north)]`` of the sun while it is up."""
    declination, place, result = radians(23.44 * sin(2 * pi * (284 + day_of_year) / 365)), radians(latitude), []
    for step in range(STEPS):
        angle = 2 * pi * ((step + .5) / STEPS - .5)
        height = sin(place) * sin(declination) + cos(place) * cos(declination) * cos(angle)
        if height > .02:
            azimuth = atan2(sin(angle), cos(angle) * sin(place) - sin(declination) / cos(declination) * cos(place)) + pi
            result.append((height, azimuth))
    return tuple(result)


def _power(tilt, azimuth, height, sun, direct, diffuse):
    tilt, light = radians(tilt), SOLAR * CLEAR_AIR ** (height ** -.678)
    facing = height * cos(tilt) + cos(asin(height)) * sin(tilt) * cos(sun - radians(azimuth))
    return direct * light * max(0., facing) + diffuse * SOLAR * height ** .5 * .7 * (1 + cos(tilt)) / 2


@lru_cache(maxsize=4096)
def day_yield(tilt, azimuth, day_of_year, latitude, weather=USUAL):
    """The yield of a day in this weather in kWh per kWp."""
    return sum(_power(tilt, azimuth, height, sun, *weather)
               for height, sun in _path(day_of_year, latitude)) * 24 / STEPS


def clear_peak(planes, day_of_year, latitude):
    """The highest power of surfaces ``[(kW, tilt, azimuth)]`` together on a clear day, in kW."""
    return max((sum(kw * _power(tilt, azimuth, height, sun, 1., DIFFUSE) for kw, tilt, azimuth in planes)
                for height, sun in _path(day_of_year, latitude)), default=0.)
