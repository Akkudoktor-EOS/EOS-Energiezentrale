"""Local, retrospective voltage ranks for the read-only plant check.

Input is a UTC grid of closed five-minute intervals, including empty slots. Power
is signed active grid power (W, import positive). The index describes unusual
voltage at this meter. It cannot identify a thermal overload or flow direction
at the transformer. No forecasts, limits for devices or control commands here.
"""
from datetime import timedelta, timezone
from itertools import pairwise
from statistics import fmean, median, quantiles

from ..sdk.values import instant, number

DAY = 24 * 12
QUARTERS_PER_DAY = DAY // 3
WEEK = 7 * DAY
STEP = timedelta(minutes=5)
MIN_V, MAX_V = 100., 300.  # Phase to neutral. Reject e.g. a line-to-line or battery voltage.
MIN_COVERAGE = .80
MIN_SPREAD_V = .20
MIN_STEP_KW = 2.
MIN_LEARN, MIN_TEST = 20, 10
MIN_IMPROVEMENT = .30
BAND_LOW, BAND_HIGH, OUTER_LOW = 207., 253., 195.5


def _bounded(value, low, high):
    value = number(value)
    return value if value is not None and low <= value <= high else None


def _mean(values):
    """Do not change the phase mix or average over holes within a quarter."""
    if not values or None in values:
        return None
    return round(fmean(values), 6)


def _sample(row, phases):
    volts = [_bounded(v, MIN_V, MAX_V) for v in row['volts']]
    # Frequency channels observe the same grid. Use only actual readings in this time bin.
    channels = row.get('frequencies', [row['frequency']] if 'frequency' in row else [])
    frequencies = [_bounded(v, 40., 70.) for v in channels]
    return {'time': row['time'], 'volts': volts, 'mean': _mean(volts) if len(volts) == phases else None,
            'power': _bounded(row.get('power'), -1.e7, 1.e7), 'corrected': None,
            'price': _bounded(row.get('price'), -1000., 1000.), 'pv_kw': _bounded(row.get('pv_kw'), 0., 1000.),
            'frequencies': frequencies,
            'frequency': _mean([v for v in frequencies if v is not None])}


def _steps(samples):
    """One event per run of consecutive large power changes, without bridging holes."""
    steps = []
    active = False
    for previous, current in pairwise(samples):
        if None in (previous['power'], current['power'], previous['mean'], current['mean']):
            active = False
            continue
        change = (current['power'] - previous['power']) / 1000
        if abs(change) > MIN_STEP_KW and not active:
            steps.append((change, current['mean'] - previous['mean']))
        active = abs(change) > MIN_STEP_KW
    return steps


def _coverage(samples):
    paired = sum(s['mean'] is not None and s['power'] is not None for s in samples)
    return paired / len(samples)


def _directions(events):
    up = sum(dp > 0 for dp, _ in events)
    return up, len(events) - up  # Every accepted event has a nonzero power change.


def _calibration(samples, phases, complete):
    """Fit on the earlier steps. Later steps only gate the retrospective estimate."""
    result = {'status': 'insufficient', 'slope': None, 'learn_count': 0, 'test_count': 0,
              'learn_up': 0, 'learn_down': 0, 'test_up': 0, 'test_down': 0,
              'candidate': None, 'q25': None, 'q75': None, 'example': None,
              'learn_coverage': None, 'test_coverage': None, 'learn_both': False, 'test_both': False,
              'before': None, 'after': None}
    if phases != 3:
        return dict(result, status='phases')
    if not any(s['power'] is not None for s in samples):
        return dict(result, status='power')
    if not complete:
        return result

    split = WEEK * 2 // 3
    learn, test = samples[:split], samples[split:]
    training, validation = _steps(learn), _steps(test)
    learn_up, learn_down = _directions(training)
    test_up, test_down = _directions(validation)
    result.update(learn_count=len(training), test_count=len(validation),
                  learn_up=learn_up, learn_down=learn_down, test_up=test_up, test_down=test_down,
                  learn_coverage=_coverage(learn), test_coverage=_coverage(test),
                  learn_both=learn_up > 0 and learn_down > 0, test_both=test_up > 0 and test_down > 0)
    if (result['learn_coverage'] < MIN_COVERAGE or result['test_coverage'] < MIN_COVERAGE
            or len(training) < MIN_LEARN or len(validation) < MIN_TEST
            or not result['learn_both'] or not result['test_both']):
        return result

    slopes = [-dv / dp for dp, dv in training]
    slope = median(slopes)
    q25, _, q75 = quantiles(slopes, n=4, method='inclusive')
    # Show a measured step, even when the median falls between two observations.
    nearest = min(range(len(slopes)), key=lambda i: abs(slopes[i] - slope))
    dp, dv = training[nearest]
    result.update(candidate=slope, q25=q25, q75=q75,
                  example={'delta_kw': dp, 'delta_v': dv, 'slope': slopes[nearest]})
    before = fmean(abs(dv) for _, dv in validation)
    after = fmean(abs(dv + slope * dp) for dp, dv in validation)
    result.update(before=before, after=after)
    if slope <= 0 or before == 0 or after > (1 - MIN_IMPROVEMENT) * before:
        return dict(result, status='unstable')
    return dict(result, status='ready', slope=slope)


def _rank(value, limits):
    if value is None or not limits:
        return None
    q1, q5, q95, q99 = limits
    if value < q5:
        return -2 if value < q1 else -1
    if value > q95:
        return 2 if value > q99 else 1
    return 0


def _history(samples, basis, complete):
    history = []
    for i in range(0, len(samples) - 2, 3):
        group = samples[i:i + 3]
        point = {key: _mean([s[key] for s in group])
                 for key in ('mean', 'corrected', 'power', 'frequency', 'pv_kw')}
        # The tariff is an effective price at the end of the quarter, never a mean of price changes.
        point['price_ct'] = group[-1]['price']
        readings = [{key: s[key] for key in ('volts', 'power', 'frequency', 'frequencies')} for s in group]
        history.append(dict(point, time=group[0]['time'], readings=readings))

    # A single basis and a single reference across the plot. A missing power
    # value in a corrected series must not silently switch it to raw voltage.
    key = 'corrected' if basis == 'corrected' else 'mean'
    reference = [p[key] for p in history[:-QUARTERS_PER_DAY] if p[key] is not None]
    limits = []
    if complete and len(reference) >= MIN_COVERAGE * (WEEK - DAY) / 3:
        percentiles = quantiles(reference, n=100, method='inclusive')
        if round(percentiles[94] - percentiles[4], 6) >= MIN_SPREAD_V:
            limits = [round(percentiles[i], 6) for i in (0, 4, 94, 98)]
    for point in history:
        point['index'] = _rank(point[key], limits)
    return {'basis': basis if limits else 'none', 'limits': limits,
            'reference_count': len(reference), 'history': history}


def _voltage_band(samples, stamps, phases):
    """Approximate each UTC ten-minute bin from two raw five-minute means per phase."""
    values = [[] for _ in range(phases)]
    expected = 0
    for i, (start, end) in enumerate(pairwise(stamps)):
        if start is None or end is None or end - start != STEP:
            continue
        utc = start.astimezone(timezone.utc)
        if utc.minute % 10 or utc.second or utc.microsecond:
            continue
        expected += 1
        for phase, left, right in zip(values, samples[i]['volts'], samples[i + 1]['volts']):
            if left is not None and right is not None:
                phase.append((left + right) / 2)
    return {'expected': expected, 'phases': [
        {'count': len(phase), 'min': min(phase, default=None), 'max': max(phase, default=None),
         'in_band': sum(BAND_LOW <= v <= BAND_HIGH for v in phase),
         'in_outer': sum(OUTER_LOW <= v <= BAND_HIGH for v in phase)} for phase in values]}


def analyse(rows):
    """Return seven days of quarter-hour ranks plus the latest day of raw observations."""
    rows = rows[-WEEK:]
    phases = max((len(row['volts']) for row in rows), default=0)
    samples = [_sample(row, phases) for row in rows]
    stamps = [instant(row['time']) for row in rows]
    complete = (len(rows) == WEEK and None not in stamps
                and stamps[0].minute % 15 == stamps[0].second == stamps[0].microsecond == 0
                and all(b - a == STEP for a, b in pairwise(stamps)))
    calibration = _calibration(samples, phases, complete)
    slope = calibration['slope']
    if slope is not None:
        for sample in samples:
            if sample['mean'] is not None and sample['power'] is not None:
                sample['corrected'] = sample['mean'] + slope * sample['power'] / 1000
    history = _history(samples, 'corrected' if slope is not None else 'raw', complete)
    latest = samples[-DAY:]
    return dict(history, calibration=calibration, samples=latest,
                voltage_band=_voltage_band(samples, stamps, phases),
                coverage=sum(s['mean'] is not None for s in latest))
