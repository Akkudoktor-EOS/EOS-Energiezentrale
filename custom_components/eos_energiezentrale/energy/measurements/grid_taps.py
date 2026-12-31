"""Descriptive three-phase minute steps. These signatures do not identify a tap changer.

All comparisons use raw readings at the same meter. A candidate is a minute
with a large range on every phase. Its two neighbours estimate the levels
before and after the change, excluding the transition minute itself.
"""
from datetime import datetime, timezone
from statistics import fmean, median

MINUTE = 60
RANGE_V = 3.
PHASE_V = 1.
STEP_V = 2.
LIMIT_W = 200.
TOLERANCE_V = .002
SIDE_MINUTES = 10
MIN_VALID = SIDE_MINUTES // 2 + 1


def _triple(values, low, high):
    return (isinstance(values, (list, tuple)) and len(values) == 3 and
            all(type(x) in (float, int) and low <= x <= high for x in values))


def _readings(minutes, start, end):
    """Keep only unambiguous UTC slots. Missing fields are gaps, not min/max violations."""
    slots, seen = {}, set()
    invalid = set()
    for row in minutes:
        if not isinstance(row, dict):
            continue
        try:
            time = datetime.fromisoformat(row.get('time'))
            if time.tzinfo is None or time.microsecond:
                continue
            stamp = int(time.timestamp())
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        if stamp % MINUTE or not start <= stamp < end:
            continue
        if stamp in seen:
            slots.pop(stamp, None)
            invalid.discard(stamp)
            continue
        seen.add(stamp)
        volts, low, high = row.get('volts'), row.get('min_v'), row.get('max_v')
        if not (_triple(volts, 100, 300) and _triple(low, 0, 1.e7) and _triple(high, 0, 1.e7)):
            continue
        if any(lo > hi or v < lo - TOLERANCE_V or v > hi + TOLERANCE_V
               for v, lo, hi in zip(volts, low, high)):
            invalid.add(stamp)
            continue
        power = row.get('power')
        if type(power) in (float, int) and -1.e7 <= power <= 1.e7 and _triple(row.get('watts'), -1.e7, 1.e7):
            slots[stamp] = row
    return slots, len(invalid)


def _hold(slots, stamp, direction):
    """D10 uses separate phase medians, but the power median is taken after summation."""
    sides = []
    for sign in (-1, 1):
        times = (stamp + sign * i * MINUTE for i in range(1, SIDE_MINUTES + 1))
        rows = [slots[t] for t in times if t in slots]
        if len(rows) < MIN_VALID:
            return None, None, 'unknownHold'
        u = [median(r['volts'][j] for r in rows) for j in range(3)]
        sides.append((u, median(r['power'] for r in rows)))
    (ua, pa), (ub, pb) = sides
    dv = round(fmean(b - a for a, b in zip(ua, ub)), 9)
    dp = round(pb - pa, 9)
    if abs(dp) > LIMIT_W:
        return dv, dp, 'powerShift'
    return dv, dp, 'lasting' if direction * dv >= STEP_V else 'faded'


def _candidate(slots, stamp):
    center = slots[stamp]
    ranges = [round(hi - lo, 9) for lo, hi in zip(center['min_v'], center['max_v'])]
    if min(ranges) < RANGE_V:
        return None
    a, b = slots[stamp - MINUTE], slots[stamp + MINUTE]
    delta = [round(y - x, 9) for x, y in zip(a['volts'], b['volts'])]
    dv = round(fmean(delta), 9)
    direction = 1 if dv > 0 else -1
    if abs(dv) < STEP_V or any(x * direction < PHASE_V for x in delta):
        return None
    dp = round(b['power'] - a['power'], 9)
    delta_p = [round(y - x, 9) for x, y in zip(a['watts'], b['watts'])]
    if abs(dp) > LIMIT_W or any(abs(x) > LIMIT_W for x in delta_p):
        return None
    before = fmean(a['volts'])
    hold_v, hold_p, status = _hold(slots, stamp, direction)
    return {'time': datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
            'before': round(before, 9), 'after': round(fmean(b['volts']), 9),
            'dv': dv, 'dp': dp, 'pct': round(100 * dv / before, 9),
            'delta': delta, 'delta_p': delta_p, 'ranges': ranges,
            'hold_v': hold_v, 'hold_p': hold_p, 'status': status, 'merged': 1}


def scan_taps(minutes, start, end):
    """Find common steps in [start, end), with Unix seconds as time bounds.

    The denominator counts all complete, quality-checked triples. Consecutive
    triggers of the same sign share one entry, represented by the largest
    minimum phase range (first on a tie). 'merged' includes this entry.
    """
    slots, invalid = _readings(minutes, start, end)
    events = []
    previous = None
    pairs = 0
    for stamp in sorted(slots):
        if stamp - MINUTE not in slots or stamp + MINUTE not in slots:
            continue
        pairs += 1
        event = _candidate(slots, stamp)
        if event is None:
            continue
        if previous == stamp - MINUTE and events[-1]['dv'] * event['dv'] > 0:
            last = events[-1]
            if min(event['ranges']) > min(last['ranges']):
                event['merged'] = last['merged'] + 1
                events[-1] = event
            else:
                last['merged'] += 1
        else:
            events.append(event)
        previous = stamp
    return {'valid': len(slots), 'invalid': invalid, 'pairs': pairs, 'events': events}
