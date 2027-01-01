"""Plausibility check of the house measurements on hourly means; no Home Assistant, never changes anything.

The same sensor mistakes show up again and again at the setup: the grid sign is the wrong way round, a sensor
reports kW as W, the PV sensor is not zero at night, or the house consumption is missing. EOS then plans with
wrong values without saying so. The check takes hourly means of the last days (power in W: PV, grid with
import positive, the measured house consumption, battery with charging positive) and the frame data of the
installation, and returns findings with codes and numbers. A fix is only suggested when exactly one of a few
alternatives (grid reversed, battery reversed, a factor of 1000, grid and house swapped) makes the data fit.

Without a house sensor the consumption follows from the balance (``consumption.py``); the check then only
looks at whether that result stays plausible. Which checks had enough data is part of the report.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import sqrt
from statistics import mean

from ..model.domain import energy_balance

# The balance needs this many hours with every value; the night and the grid direction need their own.
MIN_HOURS = 24
MIN_GROUP_HOURS = 6
# Share of the hours in which PV + grid + discharge - charge matches the house consumption.
MATCH_SHARE = .85
NIGHT_PV_W = 20.
# A reading above the nominal power of the PV system is not a measurement of it (hourly means), a very low one
# hints at a part of the system that is not measured. In winter a low peak is normal, so it is only a note.
PV_PEAK_HIGH = 1.2
PV_PEAK_LOW = .1
GRID_LIMIT_MARGIN = 1.1
# The mean consumption of the days, extrapolated to a year, against the yearly consumption of the setup.
ANNUAL_RATIO = 3.
SCALE = 1000.
# Share of the hours in which the computed consumption may be negative without a house sensor.
NEGATIVE_SHARE = .15
NEGATIVE_FIXED_SHARE = .05
NEGATIVE_TOLERANCE_W = 300.
# Grid direction: with plenty of PV the grid must be lower than at night, and PV and grid must not rise together.
HIGH_PV_W = 300.
HIGH_PV_SHARE = .25
TREND_MARGIN_W = 300.
TREND_PV_SHARE = .15
TREND_CORRELATION = .3

WARNING, INFO = 'warning', 'info'
SEVERITY = {'grid_sign': WARNING, 'battery_sign': WARNING, 'unit_scale': WARNING, 'swapped': WARNING,
            'pv_at_night': WARNING, 'house_negative': WARNING, 'grid_over_limit': WARNING,
            'balance_mismatch': INFO, 'pv_peak_high': INFO, 'pv_peak_low': INFO, 'house_annual': INFO}
FIELDS = ('solar', 'grid', 'house', 'battery')


@dataclass(frozen=True)
class Hour:
    """Hourly means in W. ``None``: not measured or not available in this hour."""
    start: datetime
    solar: float | None = None
    grid: float | None = None
    house: float | None = None
    battery: float | None = None
    night: bool = False


@dataclass(frozen=True)
class Frame:
    """What the setup says about the installation."""
    pv_peak_w: float | None = None
    annual_kwh: float | None = None
    grid_limit_w: float | None = None
    # The hours carry a battery power; without it the battery is taken as not present.
    battery: bool = False


@dataclass(frozen=True)
class Finding:
    code: str
    fields: tuple
    numbers: dict
    # {'kind': 'invert_grid' | 'invert_battery' | 'swap_grid_house'} or {'kind': 'scale', 'field', 'factor'}.
    suggestion: dict | None = None

    @property
    def severity(self):
        return SEVERITY[self.code]

    def to_dict(self):
        return {'code': self.code, 'severity': self.severity, 'fields': list(self.fields),
                'numbers': dict(self.numbers), 'suggestion': dict(self.suggestion) if self.suggestion else None}


@dataclass(frozen=True)
class Report:
    # 'ok' nothing found, 'finding' at least one warning, 'note' only calm notes, 'no_data' nothing to check.
    status: str
    findings: tuple
    # The checks that had enough data: 'balance', 'night', 'grid_direction', 'consumption', 'magnitude'.
    checks: tuple
    hours: int
    # 'measured', 'computed' (from the balance) or 'none'.
    house: str

    @property
    def clear(self):
        """Whether a finding is clear enough to be named when the control is switched on."""
        return any(finding.severity == WARNING for finding in self.findings)

    def to_dict(self):
        return {'status': self.status, 'findings': [finding.to_dict() for finding in self.findings],
                'checks': list(self.checks), 'hours': self.hours, 'house': self.house}


def _positive(value):
    return max(0., value)


def _split(hour, frame, battery=1.):
    """``(discharge, charge)`` of an hour, or None when the battery value is missing."""
    if not frame.battery:
        return 0., 0.
    if hour.battery is None:
        return None
    value = hour.battery * battery
    return _positive(-value), _positive(value)


def _balance_hours(hours, frame, solar=1., grid=1., battery=1., house=1., swap=False):
    """``(matching, total)`` hours of the AC balance with the readings changed by the given factors."""
    matching = total = 0
    for hour in hours:
        if hour.solar is None or hour.grid is None or hour.house is None:
            continue
        split = _split(hour, frame, battery)
        if split is None:
            continue
        net, load = (hour.house, hour.grid) if swap else (hour.grid * grid, hour.house * house)
        result = energy_balance(_positive(hour.solar * solar), net, split[0], split[1], _positive(load))
        total += 1
        matching += result['balanced']
    return matching, total


def _negative_hours(hours, frame, solar=1., grid=1., battery=1.):
    """``(negative, total)`` hours in which the consumption computed from the sources is clearly below zero."""
    negative = total = 0
    for hour in hours:
        if hour.solar is None or hour.grid is None:
            continue
        split = _split(hour, frame, battery)
        if split is None:
            continue
        computed = _positive(hour.solar * solar) + hour.grid * grid + split[0] - split[1]
        total += 1
        negative += computed < -NEGATIVE_TOLERANCE_W
    return negative, total


def _charges_from_grid(hour, frame):
    """Whether the battery charges with more than the PV delivers, by day: the grid then rises with a correct sign too.

    The night stays: with a reversed battery sign its discharge looks like such a charge."""
    split = _split(hour, frame)
    return not hour.night and hour.solar >= NIGHT_PV_W and split is not None and split[1] > hour.solar


def _trend(hours, frame):
    """The grid with much PV against the grid at night, and the correlation of PV and grid; None without data."""
    pairs = [(hour.solar, hour.grid, hour.night) for hour in hours
             if hour.solar is not None and hour.grid is not None and not _charges_from_grid(hour, frame)]
    peak = max((solar for solar, _, _ in pairs), default=0.)
    limit = max(HIGH_PV_W, HIGH_PV_SHARE * peak)
    high = [grid for solar, grid, night in pairs if solar >= limit and not night]
    low = [grid for solar, grid, night in pairs if night or solar < NIGHT_PV_W]
    if len(high) < MIN_GROUP_HOURS or len(low) < MIN_GROUP_HOURS:
        return None
    solar_mean, grid_mean = mean(solar for solar, _, _ in pairs), mean(grid for _, grid, _ in pairs)
    spread = (sqrt(sum((solar - solar_mean) ** 2 for solar, _, _ in pairs))
              * sqrt(sum((grid - grid_mean) ** 2 for _, grid, _ in pairs)))
    correlation = (sum((solar - solar_mean) * (grid - grid_mean) for solar, grid, _ in pairs) / spread) if spread else 0.
    rise = mean(high) - mean(low)
    pv_high = mean(solar for solar, _, night in pairs if solar >= limit and not night)
    return {'rise_w': rise, 'correlation': correlation,
            'wrong': rise > max(TREND_MARGIN_W, TREND_PV_SHARE * pv_high) and correlation > TREND_CORRELATION}


def _alternatives(hours, frame):
    """The few ways the readings could be mixed up, as ``(suggestion, code, fields, balance keywords)``."""
    result = [({'kind': 'invert_grid'}, 'grid_sign', ('grid',), {'grid': -1.})]
    if frame.battery and any(hour.battery for hour in hours):
        result.append(({'kind': 'invert_battery'}, 'battery_sign', ('battery',), {'battery': -1.}))
    for field in ('solar', 'house'):
        for factor in (SCALE, 1 / SCALE):
            result.append(({'kind': 'scale', 'field': field, 'factor': factor}, 'unit_scale', (field,), {field: factor}))
    result.append(({'kind': 'swap_grid_house'}, 'swapped', ('grid', 'house'), {'swap': True}))
    return result


def _rounded(**values):
    return {key: round(value, 3) for key, value in values.items()}


def _add(findings, finding):
    # One finding per cause: the first, usually the more specific one, stays.
    if not any(found.code == finding.code and found.fields == finding.fields for found in findings):
        findings.append(finding)


def _scale_fit(ratio, low, high):
    """The factor of 1000 that moves ``ratio`` into ``low..high``, else None."""
    for factor in (1 / SCALE, SCALE):
        if low <= ratio * factor <= high:
            return factor
    return None


def check(hours, frame):
    """Check hourly means; returns a ``Report``. ``hours`` is a sequence of ``Hour``."""
    hours = [hour for hour in hours if any(getattr(hour, key) is not None for key in FIELDS)]
    if not hours:
        return Report('no_data', (), (), 0, 'none')
    findings, checks = [], []
    solar = [hour.solar for hour in hours if hour.solar is not None]
    has_house = any(hour.house is not None for hour in hours)
    house = ('measured' if has_house else 'computed'
             if solar and any(hour.grid is not None for hour in hours) else 'none')

    night = [_positive(hour.solar) for hour in hours if hour.night and hour.solar is not None]
    if len(night) >= MIN_GROUP_HOURS:
        checks.append('night')
        if mean(night) >= NIGHT_PV_W:
            _add(findings, Finding('pv_at_night', ('solar',), _rounded(mean_w=mean(night), hours=len(night))))

    balance_failed = None
    if has_house:
        matching, total = _balance_hours(hours, frame)
        if total >= MIN_HOURS:
            checks.append('balance')
            share = matching / total
            if share < MATCH_SHARE:
                balance_failed = share
                fits = [(suggestion, code, fields, matched / seen) for suggestion, code, fields, keys in _alternatives(hours, frame)
                        for matched, seen in [_balance_hours(hours, frame, **keys)]
                        if seen and matched / seen >= MATCH_SHARE]
                if len(fits) == 1:
                    suggestion, code, fields, fitted = fits[0]
                    _add(findings, Finding(code, fields, _rounded(share=share, fitted_share=fitted, hours=total), suggestion))
    else:
        negative, total = _negative_hours(hours, frame)
        if total >= MIN_HOURS:
            checks.append('consumption')
            if negative / total > NEGATIVE_SHARE:
                # A factor of 1000 would hide any negative result, so only the signs are tried; the sizes are
                # judged against the nominal power in ``_magnitude``.
                fits = [(suggestion, code, fields) for suggestion, code, fields, keys in _alternatives(hours, frame)
                        if code in ('grid_sign', 'battery_sign')
                        for count, seen in [_negative_hours(hours, frame, **keys)]
                        if seen and count / seen <= NEGATIVE_FIXED_SHARE]
                numbers = _rounded(negative_share=negative / total, hours=total)
                if len(fits) == 1:
                    suggestion, code, fields = fits[0]
                    _add(findings, Finding(code, fields, numbers, suggestion))
                else:
                    _add(findings, Finding('house_negative', (), numbers))

    # The direction of the grid: a clear sign mistake that the balance alone cannot place, or no balance at all.
    trend = _trend(hours, frame) if balance_failed is not None or not has_house else None
    if trend is not None:
        checks.append('grid_direction')
        if trend['wrong'] and not any(finding.code in ('grid_sign', 'battery_sign', 'unit_scale', 'swapped')
                                      for finding in findings):
            inverted = [replace(hour, grid=-hour.grid if hour.grid is not None else None) for hour in hours]
            fixed = _trend(inverted, frame)
            fits = fixed is not None and not fixed['wrong']
            numbers = _rounded(rise_w=trend['rise_w'], correlation=trend['correlation'])
            if fits and has_house:
                matching, total = _balance_hours(inverted, frame)
                fits = total and matching / total >= MATCH_SHARE
            elif fits:
                negative, total = _negative_hours(inverted, frame)
                fits = total and negative / total <= NEGATIVE_FIXED_SHARE
            findings[:] = [finding for finding in findings if finding.code != 'house_negative']
            _add(findings, Finding('grid_sign', ('grid',), numbers, {'kind': 'invert_grid'} if fits else None))
    if balance_failed is not None and not any(finding.severity == WARNING for finding in findings):
        _add(findings, Finding('balance_mismatch', (), _rounded(share=balance_failed)))

    _magnitude(hours, frame, solar, findings, checks)
    findings.sort(key=lambda finding: (finding.severity != WARNING, finding.code))
    status = 'finding' if any(finding.severity == WARNING for finding in findings) else 'note' if findings else 'ok'
    return Report(status, tuple(findings), tuple(dict.fromkeys(checks)), len(hours), house)


def _magnitude(hours, frame, solar, findings, checks):
    """Peaks and sums against the frame data; a factor of 1000 is almost always kW as W or the other way round."""
    if solar and frame.pv_peak_w:
        checks.append('magnitude')
        ratio = max(solar) / frame.pv_peak_w
        factor = _scale_fit(ratio, .05, PV_PEAK_HIGH) if ratio > PV_PEAK_HIGH or 0 < ratio < PV_PEAK_LOW else None
        if factor:
            _add(findings, Finding('unit_scale', ('solar',), _rounded(peak_w=max(solar), ratio=ratio),
                                   {'kind': 'scale', 'field': 'solar', 'factor': factor}))
        elif ratio > PV_PEAK_HIGH:
            _add(findings, Finding('pv_peak_high', ('solar',), _rounded(peak_w=max(solar), ratio=ratio)))
        elif ratio < PV_PEAK_LOW and len(solar) >= MIN_HOURS:
            _add(findings, Finding('pv_peak_low', ('solar',), _rounded(peak_w=max(solar), ratio=ratio)))
    grid = [abs(hour.grid) for hour in hours if hour.grid is not None]
    if grid and frame.grid_limit_w and max(grid) > frame.grid_limit_w * GRID_LIMIT_MARGIN:
        checks.append('magnitude')
        ratio = max(grid) / frame.grid_limit_w
        factor = _scale_fit(ratio, .001, 1.)
        _add(findings, Finding('grid_over_limit', ('grid',), _rounded(peak_w=max(grid), limit_w=frame.grid_limit_w),
                               {'kind': 'scale', 'field': 'grid', 'factor': factor} if factor == 1 / SCALE else None))
    load = [hour.house for hour in hours if hour.house is not None]
    if load and frame.annual_kwh and len(load) >= MIN_HOURS:
        checks.append('magnitude')
        ratio = mean(_positive(value) for value in load) * 8.76 / frame.annual_kwh
        if ratio > ANNUAL_RATIO or ratio < 1 / ANNUAL_RATIO:
            factor = _scale_fit(ratio, 1 / ANNUAL_RATIO, ANNUAL_RATIO)
            numbers = _rounded(ratio=ratio, mean_w=mean(_positive(value) for value in load))
            if factor:
                _add(findings, Finding('unit_scale', ('house',), numbers, {'kind': 'scale', 'field': 'house', 'factor': factor}))
            else:
                _add(findings, Finding('house_annual', ('house',), numbers))


# The direction of a battery power sensor, read from what the state of charge did meanwhile.
DIRECTION_SOC_PERCENT = 2.
DIRECTION_POWER_W = 100.
DIRECTION_HOURS = 5
DIRECTION_SHARE = .9


def battery_direction(soc, power):
    """1 when positive values of ``power`` charge the battery, -1 when they discharge it, None when unclear.

    Both are hourly means ``{hour start: value}`` in % and W. Between the means of two hours the state of charge
    moves with the power of both; only clear steps count, and nearly all of them have to agree."""
    votes = []
    for start, level in soc.items():
        later = start + timedelta(hours=1)
        if later not in soc or start not in power or later not in power:
            continue
        step, mean = soc[later] - level, (power[start] + power[later]) / 2
        if abs(step) >= DIRECTION_SOC_PERCENT and abs(mean) >= DIRECTION_POWER_W:
            votes.append(step * mean > 0)
    if len(votes) < DIRECTION_HOURS:
        return None
    share = sum(votes) / len(votes)
    return 1 if share >= DIRECTION_SHARE else -1 if share <= 1 - DIRECTION_SHARE else None
