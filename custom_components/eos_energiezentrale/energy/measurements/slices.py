"""Energy of every source on common one-minute slices; never an input for device control.

Sources report at different rates. Their last values belong to different moments, so a balance
of last values mixes times. Here every source is integrated between its own reports, and the
balance is made on the energies of one closed slice:

- A reading describes the power from its report time on. Two reports at most ``LINEAR_MAX_S``
  apart are joined by a straight line; over a longer silence the earlier value holds.
- A slice closes once every expected source has reported beyond its end, at the latest
  ``CLOSE_WAIT_S`` after it. Until then a slow source cannot be mistaken for a slow change.
- A gap (source unavailable, restart) up to ``BRIDGE_S`` is joined by a straight line and marked
  as estimated; a longer one stays uncovered. Missing readings never become zero energy.
- An optional energy counter (kWh) is the sum that the power can only approximate: between two
  changes of the counter at least ``SPAN_MIN_S`` apart, the energy of the slices is scaled to the
  counter, and energy the counter saw during a gap is spread over the gap. That needs slices which are not
  handed on yet: across a restart all of them are, while polls go on they wait ``SETTLE_WAIT_S`` after the last
  change of the counter at most.

The state is plain data (``state``), so open slices survive a restart. Times are epoch seconds.
"""
from math import floor, isfinite

VERSION = 1
SLICE_S = 60
# A closed slice needs a report of every expected source after its end; it waits this long for one.
CLOSE_WAIT_S = 180
LINEAR_MAX_S = 120
# A first reading describes the power at most this long before the poll that found it.
RESUME_S = 120
BRIDGE_S = 600
# Without a poll for this long the last values no longer hold (restart, blocked executor).
POLL_GAP_S = 30
# A counter is compared between two of its changes at least this far apart: the time of a
# change is known only to one report interval, which has to be small against the span.
SPAN_MIN_S = 300
SPAN_MAX_S = 6 * 3600
# A closed slice waits this long for a counter that changed recently.
SETTLE_WAIT_S = 600
# A source counts for the balance of a slice when it covers this share of it.
COVER_MIN = 0.9
# Counter energy outside this range of the measured power is no correction but a wrong counter.
FACTOR_RANGE = (0.5, 2.0)
# Uncovered time above this share of a counter span is filled from the counter instead of scaling.
GAP_SHARE = 0.05
# No source of a home delivers more on average (W); a larger counter step is a replaced meter.
MAX_W = 1000000
HOURS_KEPT = 72

# Power readings and the energy they count, for positive and for negative power.
POWER = {'solar': ('solar', None), 'grid': ('grid_import', 'grid_export'),
         'battery_charge': ('battery_charge', None), 'battery_discharge': ('battery_discharge', None),
         'car': ('car', None), 'heat': ('heat', None), 'house_total': ('house_total', None)}
QUANTITIES = tuple(name for pair in POWER.values() for name in pair if name)
KEY_OF = {name: key for key, pair in POWER.items() for name in pair if name}
COUNTERS = ('solar', 'grid_import', 'grid_export', 'battery_charge', 'battery_discharge', 'car', 'heat')
SOURCE_KEYS = ('solar', 'grid', 'battery_charge', 'battery_discharge')
REJECTIONS = ('counter_reset', 'counter_jump', 'counter_mismatch', 'span_too_long')


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _areas(first, second, seconds):
    """Positive and negative energy (Wh) of a power that moves linearly from ``first`` to ``second``."""
    if first >= 0 and second >= 0:
        return (first + second) / 2 * seconds / 3600, 0.
    if first <= 0 and second <= 0:
        return 0., -(first + second) / 2 * seconds / 3600
    crossing = first / (first - second)
    head, tail = abs(first) * crossing * seconds / 7200, abs(second) * (1 - crossing) * seconds / 7200
    return (head, tail) if first > 0 else (tail, head)


def _empty(closed=False):
    return {'wh': {}, 'covered': {}, 'estimated': {}, 'counter': {}, 'anchored': {}, 'closed': closed, 'expected': None}


def _stamp(value):
    """Epoch seconds of an aware datetime, None for anything else."""
    try:
        return value.timestamp() if value.utcoffset() is not None else None
    except AttributeError:
        return None


class EnergySlices:
    def __init__(self, state=None):
        self._clear()
        if state is not None:
            self._restore(state)

    def _clear(self):
        self.traces = {}
        self.counters = {}
        self.slices = {}
        self.polled = None
        # Keys the slices waited for in the last poll; a slice filled from a counter alone takes them over.
        self.expected = []
        self.closed_until = 0.
        self.settled_until = 0.

    # State ---------------------------------------------------------------------------------
    def state(self):
        return {'version': VERSION, 'polled': self.polled, 'closed_until': self.closed_until,
                'settled_until': self.settled_until,
                'traces': {key: dict(trace) for key, trace in self.traces.items()},
                'counters': {name: {**counter, 'ticks': [list(tick) for tick in counter['ticks']]}
                             for name, counter in self.counters.items()},
                'slices': {str(start): {**row, **{part: dict(row[part]) for part in
                                                  ('wh', 'covered', 'estimated', 'counter', 'anchored')}}
                           for start, row in self.slices.items()}}

    def _restore(self, state):
        """Take a saved state; anything else than a state of this version is rejected as a whole."""
        def numbers(value, names):
            if not isinstance(value, dict) or value.keys() - set(names) or not all(
                    _finite(item) and item >= 0 for item in value.values()):
                raise ValueError('Invalid energy slice state')
            return {key: float(item) for key, item in value.items()}

        def time(value, optional=True):
            if value is None and optional:
                return None
            if not _finite(value) or value < 0:
                raise ValueError('Invalid energy slice state')
            return float(value)

        if not isinstance(state, dict) or state.get('version') != VERSION:
            raise ValueError('Invalid energy slice state')
        try:
            self.polled = time(state['polled'])
            self.closed_until, self.settled_until = time(state['closed_until'], False), time(state['settled_until'], False)
            for key, trace in state['traces'].items():
                if key not in POWER or trace.keys() != {'t', 'w', 'booked', 'fresh', 'last'}:
                    raise ValueError('Invalid energy slice state')
                for name in ('w', 'last'):
                    if trace[name] is not None and not _finite(trace[name]):
                        raise ValueError('Invalid energy slice state')
                if trace['t'] is not None and (trace['w'] is None or trace['booked'] is None or trace['fresh'] is None):
                    raise ValueError('Invalid energy slice state')
                self.traces[key] = {'t': time(trace['t']), 'w': trace['w'], 'booked': time(trace['booked']),
                                    'fresh': time(trace['fresh']), 'last': trace['last']}
            for name, counter in state['counters'].items():
                if name not in COUNTERS or counter.keys() != {'t', 'kwh', 'seen', 'changed', 'ticks', 'ratio', 'spans', 'rejected'}:
                    raise ValueError('Invalid energy slice state')
                if counter['rejected'] not in (None, *REJECTIONS) or type(counter['spans']) is not int:
                    raise ValueError('Invalid energy slice state')
                if (counter['t'] is None) != (counter['kwh'] is None) or (
                        counter['t'] is not None and counter['changed'] is None):
                    raise ValueError('Invalid energy slice state')
                self.counters[name] = {
                    't': time(counter['t']), 'kwh': time(counter['kwh']), 'seen': time(counter['seen']),
                    'changed': time(counter['changed']), 'ratio': time(counter['ratio']), 'spans': counter['spans'],
                    'rejected': counter['rejected'],
                    'ticks': [[time(at, False), time(kwh, False)] for at, kwh in counter['ticks']]}
            for start, row in state['slices'].items():
                index = int(start)
                if index % SLICE_S or index < 0 or type(row['closed']) is not bool:
                    raise ValueError('Invalid energy slice state')
                expected = row['expected']
                if expected is not None and (not isinstance(expected, list) or set(expected) - POWER.keys()):
                    raise ValueError('Invalid energy slice state')
                self.slices[index] = {'wh': numbers(row['wh'], QUANTITIES), 'covered': numbers(row['covered'], POWER),
                                      'estimated': numbers(row['estimated'], POWER),
                                      'counter': {key: float(value) for key, value in row['counter'].items()
                                                  if key in COUNTERS and _finite(value)},
                                      'anchored': numbers(row['anchored'], COUNTERS),
                                      'closed': row['closed'], 'expected': expected}
                if len(self.slices[index]['counter']) != len(row['counter']):
                    raise ValueError('Invalid energy slice state')
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError('Invalid energy slice state') from error

    # Power ---------------------------------------------------------------------------------
    def _book(self, key, start, end, first, second, estimated=False):
        """Add the energy of ``key`` from ``start`` to ``end``, its power moving from ``first`` to ``second``."""
        if end <= start:
            return
        positive, negative = POWER[key]
        cursor = max(start, self.closed_until)
        while cursor < end:
            index = floor(cursor / SLICE_S) * SLICE_S
            stop = min(end, index + SLICE_S)
            if stop <= cursor:
                # Rounding at a slice border: the remainder is below the resolution of the clock.
                break
            left = first + (second - first) * (cursor - start) / (end - start)
            right = first + (second - first) * (stop - start) / (end - start)
            up, down = _areas(left, right, stop - cursor)
            row = self.slices.setdefault(index, _empty())
            row['wh'][positive] = row['wh'].get(positive, 0.) + up
            if negative:
                row['wh'][negative] = row['wh'].get(negative, 0.) + down
            row['covered'][key] = row['covered'].get(key, 0.) + stop - cursor
            if estimated:
                row['estimated'][key] = row['estimated'].get(key, 0.) + stop - cursor
            cursor = stop

    def _hold(self, key, until):
        """Book the last value of ``key`` up to ``until``, at most to the last poll that found it valid."""
        trace = self.traces[key]
        until = min(until, trace['fresh'])
        if trace['t'] is not None and until > trace['booked']:
            self._book(key, trace['booked'], until, trace['w'], trace['w'])
            trace['booked'] = until

    def _release(self, key):
        """The reading of ``key`` ended: its last value holds up to the last poll that found it valid."""
        trace = self.traces.get(key)
        if trace is None or trace['t'] is None:
            return
        self._hold(key, trace['fresh'])
        trace.update(t=None, last=trace['w'], w=None)

    def _trace(self, key, reading, now):
        watts, at = (reading[0], _stamp(reading[1])) if reading is not None else (None, None)
        if not _finite(watts) or at is None:
            self._release(key)
            return
        trace = self.traces.setdefault(key, {'t': None, 'w': None, 'booked': None, 'fresh': None, 'last': None})
        at = min(at, now)
        if trace['t'] is None:
            start = max(at, now - RESUME_S)
            booked = trace['booked']
            if booked is not None and booked < start and trace['last'] is not None and start - booked <= BRIDGE_S:
                self._book(key, booked, start, trace['last'], watts, estimated=True)
            start = start if booked is None else max(start, booked)
            trace.update(t=start, w=watts, booked=start)
        elif at > trace['t']:
            if at > trace['booked']:
                joined = trace['booked'] <= trace['t'] and at - trace['t'] <= LINEAR_MAX_S
                self._book(key, trace['booked'], at, trace['w'], watts if joined else trace['w'])
                trace['booked'] = at
            trace.update(t=at, w=watts)
        elif watts != trace['w']:
            # The value changed under the same report time (a sum of several devices): it holds from now on.
            trace['fresh'] = now
            self._hold(key, now)
            trace.update(t=now, w=watts, booked=max(trace['booked'], now))
        trace['fresh'] = now

    def _close(self, now, expected):
        for start in sorted(self.slices):
            row = self.slices[start]
            if row['closed']:
                continue
            end = start + SLICE_S
            if end > now:
                break
            late = [key for key in expected if (self.traces.get(key, {}).get('booked') or 0.) < end]
            if late and now < end + CLOSE_WAIT_S:
                break
            for key in self.traces:
                self._hold(key, end)
            row.update(closed=True, expected=sorted(expected))
            # Never back: holding a value that rests since before the start makes earlier slices, which close later.
            self.closed_until = max(self.closed_until, float(end))

    # Counters ------------------------------------------------------------------------------
    def _count(self, name, reading, now):
        kwh, at = (reading[0], _stamp(reading[1])) if reading is not None else (None, None)
        if not _finite(kwh) or kwh < 0 or at is None:
            return
        at = min(at, now)
        counter = self.counters.setdefault(name, {'t': None, 'kwh': None, 'seen': None, 'changed': None, 'ticks': [],
                                                  'ratio': None, 'spans': 0, 'rejected': None})
        seen = counter['seen']
        counter['seen'] = float(kwh)
        if seen is None or kwh == seen:
            # The first reading is no mark: the counter may have reached this value long ago.
            return
        counter['changed'] = now
        if kwh < seen:
            # Reset or replaced meter: the comparison starts again with the next change.
            counter.update(t=None, kwh=None, ticks=[], rejected='counter_reset')
            return
        if counter['t'] is None:
            counter.update(t=at, kwh=float(kwh))
            return
        last = counter['ticks'][-1][0] if counter['ticks'] else counter['t']
        if at - last >= SPAN_MIN_S:
            counter['ticks'].append([at, float(kwh)])

    def _anchor(self, now):
        for name, counter in self.counters.items():
            while counter['ticks'] and (counter['ticks'][0][0] <= self.closed_until
                                        or now >= counter['ticks'][0][0] + SLICE_S + CLOSE_WAIT_S):
                at, kwh = counter['ticks'].pop(0)
                start, before = counter['t'], counter['kwh']
                counter.update(t=at, kwh=kwh)
                self._span(name, counter, start, at, (kwh - before) * 1000)

    def _span(self, name, counter, start, end, energy):
        """Bring the slices between two changes of a counter to the energy it counted."""
        if start < self.settled_until:
            # Slices of this span are already handed on, so its energy cannot be distributed any more.
            return
        duration = end - start
        if duration > SPAN_MAX_S:
            counter['rejected'] = 'span_too_long'
            return
        if energy > MAX_W * duration / 3600:
            counter['rejected'] = 'counter_jump'
            return
        key = KEY_OF[name]
        parts, integral, uncovered = [], 0., 0.
        for index in range(floor(start / SLICE_S) * SLICE_S, int(end) + 1, SLICE_S):
            overlap = min(end, index + SLICE_S) - max(start, index)
            if overlap <= 0:
                continue
            row = self.slices.get(index)
            share = min(1., row['covered'].get(key, 0.) / SLICE_S) if row else 0.
            measured = row['wh'].get(name, 0.) * overlap / SLICE_S if row else 0.
            parts.append((index, overlap, measured, overlap * (1 - share)))
            integral += measured
            uncovered += overlap * (1 - share)
        if uncovered > GAP_SHARE * duration:
            missing = energy - integral
            if missing < 0:
                # Less than the power showed around the gap: nothing to fill, and no scale to learn.
                return
            for index, overlap, _, gap in parts:
                row = self.slices.get(index)
                if row is None:
                    # No reading at all in this slice (outage): it only holds what counters saw.
                    row = self.slices[index] = {**_empty(closed=True), 'expected': list(self.expected)}
                    self.closed_until = max(self.closed_until, float(index + SLICE_S))
                row['counter'][name] = row['counter'].get(name, 0.) + missing * gap / uncovered
                row['anchored'][name] = row['anchored'].get(name, 0.) + overlap
        else:
            factor = counter['ratio'] = energy / integral if integral > 0 else None
            if factor is None and energy > 0 or factor is not None and not FACTOR_RANGE[0] <= factor <= FACTOR_RANGE[1]:
                counter['rejected'] = 'counter_mismatch'
                return
            for index, overlap, measured, _ in parts:
                row = self.slices.get(index)
                if row is None:
                    continue
                row['counter'][name] = row['counter'].get(name, 0.) + measured * ((factor or 1.) - 1)
                row['anchored'][name] = row['anchored'].get(name, 0.) + overlap
        counter.update(spans=counter['spans'] + 1, rejected=None)

    def _waits(self, counter, end, now):
        """Whether a closed slice ending at ``end`` still waits for this counter."""
        if counter['t'] is None or end <= counter['t']:
            return False
        if any(at >= end for at, _ in counter['ticks']):
            return True
        return (end <= counter['t'] + SPAN_MAX_S and now - counter['changed'] <= SETTLE_WAIT_S
                and now < end + SETTLE_WAIT_S)

    def _settle(self, now):
        settled = []
        for start in sorted(self.slices):
            row = self.slices[start]
            end = start + SLICE_S
            if not row['closed'] or any(self._waits(counter, end, now) for counter in self.counters.values()):
                break
            final = {name: max(0., row['wh'].get(name, 0.) + row['counter'].get(name, 0.))
                     for name in row['wh'].keys() | row['counter'].keys()}
            settled.append({'start': start, 'wh': dict(row['wh']), 'final': final, 'anchored': dict(row['anchored']),
                            'covered': dict(row['covered']), 'estimated': dict(row['estimated']),
                            'expected': list(row['expected'] or ())})
            del self.slices[start]
            self.settled_until = float(end)
        return settled

    # Entry ---------------------------------------------------------------------------------
    def observe(self, now, readings, counters=None, expected=()):
        """Take the readings of one poll and return the slices that are final now, oldest first.

        ``readings`` maps the keys of ``POWER`` to (W, report time) or None, ``counters`` the
        configured ones of ``COUNTERS`` to (kWh, report time) or None while a counter is
        unavailable. ``expected`` names the keys a slice waits for.
        """
        now = _stamp(now)
        if now is None:
            return []
        if self.polled is not None and now < self.polled - POLL_GAP_S:
            # The clock was set back: what is open lies in a future that no reading will reach.
            self._clear()
        if self.polled is not None and now <= self.polled:
            return []
        counters = counters or {}
        expected = self.expected = [key for key in POWER if key in set(expected)]
        if self.polled is not None and now - self.polled > POLL_GAP_S:
            for key in self.traces:
                self._release(key)
        for name in [name for name in self.counters if name not in counters]:
            del self.counters[name]
        for name in COUNTERS:
            if name in counters:
                self._count(name, counters[name], now)
        for key in POWER:
            self._trace(key, readings.get(key), now)
        self.polled = now
        self._close(now, expected)
        self._anchor(now)
        return self._settle(now)

    def forget_source(self, key):
        """Something else measures ``key`` from now on: the last value of the former source holds up to the last
        poll that found it, nothing is joined across to the new one, and its counters start again."""
        self._release(key)
        if key in self.traces:
            self.traces[key]['last'] = None
        for name in POWER[key]:
            self.counters.pop(name, None)

    def forget_counter(self, name):
        """The counter now comes from elsewhere: its earlier value says nothing about the new one."""
        self.counters.pop(name, None)

    def counter_view(self):
        """Per counter: how its energy compared with the measured power in the last span."""
        return {name: {'ratio': counter['ratio'], 'spans': counter['spans'], 'rejected': counter['rejected'],
                       'marked': counter['t'] is not None} for name, counter in self.counters.items()}


def _known(row, key):
    """Whether a final slice has the energy of an expected source, from its power or its counter."""
    if row['covered'].get(key, 0.) >= COVER_MIN * SLICE_S:
        return True
    return all(row['anchored'].get(name, 0.) >= COVER_MIN * SLICE_S for name in POWER[key] if name)


def balance(row):
    """AC balance of one final slice in Wh; ``complete`` is False while a source of it is missing.

    Total = PV + import - export + discharge - charge; the house is what the measured consumers
    leave of it. ``fitted_wh`` is the energy that did not fit and was taken from the consumers.
    """
    expected, final = set(row['expected']), row['final']

    def known(key):
        return key not in expected or _known(row, key)

    def energy(name):
        return final.get(name, 0.) if KEY_OF[name] in expected else 0.

    if not all(known(key) for key in SOURCE_KEYS):
        return {'complete': False}
    total = (energy('solar') + energy('grid_import') - energy('grid_export')
             + energy('battery_discharge') - energy('battery_charge'))
    fitted = max(0., -total)
    total = max(0., total)
    consumers = {key: energy(key) if known(key) else None for key in ('car', 'heat')}
    measured = sum(value or 0. for value in consumers.values())
    house = total - measured
    if house < 0:
        fitted -= house
        consumers = {key: value * total / measured if value is not None else None for key, value in consumers.items()}
        house = 0.
    estimated = (any(row['estimated'].get(key, 0.) > 0 for key in expected)
                 or any(value is None for value in consumers.values()))
    result = {'complete': True, 'total_wh': total, 'house_wh': house, 'car_wh': consumers['car'],
              'heat_wh': consumers['heat'], 'fitted_wh': fitted, 'estimated': estimated}
    if 'house_total' in expected and known('house_total'):
        result['house_total_wh'] = final.get('house_total', 0.)
    return result


class EnergyTotals:
    """Running totals (kWh) of the final slices, like meters: PV, grid import and export, and the load.

    The load is what the site uses without the car, which EOS plans on its own; a heat pump belongs to it. The
    house is the load without the heat pump, for an EOS that plans that one too; it needs the heat pump's power.
    ``values`` leaves out a total whose last slice had no measurement: standing still would say that no energy
    flowed. After slices without a measurement it starts again at zero: EOS leaves out the hour in which a meter
    falls, while a meter that goes on would pass the missing energy off as little consumption. ``until`` is the end
    of the last slice each total has counted, ``since`` the start of the first one a total counts after its sources
    changed: earlier slices still hold what the former sources measured."""
    NAMES = ('solar', 'grid_import', 'grid_export', 'load', 'house')

    def __init__(self, state=None, until=None, since=None):
        state, until, since = ({} if values is None else values for values in (state, until, since))
        for values in (state, until, since):
            if not isinstance(values, dict) or values.keys() - set(self.NAMES) or not all(
                    _finite(value) and value >= 0 for value in values.values()):
                raise ValueError('Invalid energy totals')
        self.kwh = {name: float(state.get(name, 0.)) for name in self.NAMES}
        self.until = dict(until)
        self.since = dict(since)
        self.measured = frozenset()

    def add(self, row):
        found = {name: row['final'].get(name, 0.) for name in self.NAMES[:3]
                 if KEY_OF[name] in row['expected'] and _known(row, KEY_OF[name])}
        result = balance(row)
        if result['complete'] and ('car' not in row['expected'] or result['car_wh'] is not None):
            # A car without a reading may be charging, and would be in the load.
            found['load'] = (result['house_wh'] or 0.) + (result['heat_wh'] or 0.)
            if 'heat' in row['expected'] and result['heat_wh'] is not None:
                found['house'] = result['house_wh']
        found = {name: energy for name, energy in found.items() if row['start'] >= self.since.get(name, 0.)}
        for name, energy in found.items():
            # The first slice after a gap is where the total begins: its own energy is not in it yet.
            self.kwh[name] = self.kwh[name] + energy / 1000 if self.until.get(name) == row['start'] else 0.
            self.until[name] = row['start'] + SLICE_S
        self.measured = frozenset(found)

    def restart(self, names, since=0.):
        """Begin again at zero: the sources of these totals changed, so they are other meters now. They count the
        slices that start at ``since`` or later."""
        for name in self.kwh.keys() & set(names):
            self.kwh[name] = 0.
            self.until.pop(name, None)
            self.since[name] = float(since)

    def values(self):
        return {name: round(self.kwh[name], 3) for name in self.NAMES if name in self.measured}

    def state(self):
        return dict(self.kwh)


class HourTotals:
    """Sums of the final slices per hour, for the comparison with the ledger."""

    def __init__(self, state=None):
        self.hours = {}
        if state is None:
            return
        try:
            for hour, row in state.items():
                index = int(hour)
                if index % 3600 or row.keys() != self.empty().keys():
                    raise ValueError('Invalid energy slice hours')
                for name, value in row.items():
                    values = value.values() if name in ('wh', 'measured_wh', 'anchored_s') else [value]
                    if (isinstance(value, dict) and value.keys() - set(QUANTITIES)
                            or not all(_finite(item) and item >= 0 for item in values)):
                        raise ValueError('Invalid energy slice hours')
                self.hours[index] = {name: dict(value) if isinstance(value, dict) else value for name, value in row.items()}
        except (AttributeError, TypeError) as error:
            raise ValueError('Invalid energy slice hours') from error

    @staticmethod
    def empty():
        return {'slices': 0, 'complete': 0, 'estimated': 0, 'wh': {}, 'measured_wh': {}, 'anchored_s': {},
                'total_wh': 0., 'house_wh': 0., 'car_wh': 0., 'heat_wh': 0., 'fitted_wh': 0.}

    def add(self, row):
        hour = row['start'] // 3600 * 3600
        total = self.hours.setdefault(hour, self.empty())
        total['slices'] += 1
        for target, source in (('wh', 'final'), ('measured_wh', 'wh'), ('anchored_s', 'anchored')):
            for name, value in row[source].items():
                total[target][name] = total[target].get(name, 0.) + value
        result = balance(row)
        if result['complete']:
            total['complete'] += 1
            total['estimated'] += bool(result['estimated'])
            for name in ('total_wh', 'house_wh', 'car_wh', 'heat_wh', 'fitted_wh'):
                total[name] += result[name] or 0.
        for old in sorted(self.hours)[:-HOURS_KEPT]:
            del self.hours[old]

    def state(self):
        return {str(hour): {name: dict(value) if isinstance(value, dict) else value for name, value in row.items()}
                for hour, row in self.hours.items()}
