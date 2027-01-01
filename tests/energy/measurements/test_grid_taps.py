"""Synthetic phase and power readings for the independent, retrospective minute scan."""
from datetime import datetime, timezone

import pytest

from custom_components.eos_energiezentrale.energy.measurements.grid_taps import scan_taps


T = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())


def minute(i, volts=(230, 230, 230), watts=(0, 0, 0), span=1):
    return {'time': datetime.fromtimestamp(T + 60 * i, timezone.utc).isoformat(),
            'volts': list(volts), 'power': sum(watts), 'watts': list(watts),
            'min_v': [v - span / 2 for v in volts], 'max_v': [v + span / 2 for v in volts]}


def scan(rows):
    return scan_taps(rows, T - 600, T + 660)


def triplet():
    return [minute(-1), minute(0, (231, 231, 231), span=3), minute(1, (231, 232, 233), (200, 150, -150))]


def test_event_compares_both_sides_of_the_switch_minute_and_includes_exact_limits():
    rows = triplet()
    result = scan(rows[::-1])
    assert (result['valid'], result['invalid'], result['pairs']) == (3, 0, 1)
    event, = result['events']
    assert event == {'time': rows[1]['time'], 'before': 230, 'after': 232,
                     'delta': [1, 2, 3], 'dv': 2, 'pct': pytest.approx(200 / 230, abs=1.e-6),
                     'delta_p': [200, 150, -150], 'dp': 200, 'ranges': [3, 3, 3],
                     'hold_v': None, 'hold_p': None, 'status': 'unknownHold', 'merged': 1}
    rows[1] = minute(0, (225, 228, 235), (500, 300, 200), span=3)
    assert scan(rows) == result


@pytest.mark.parametrize(('volts', 'watts'), [
    ((229, 233, 235), (0, 0, 0)),  # One phase moves against the others.
    ((230.99, 233, 234), (0, 0, 0)),
    ((231, 232, 232.99), (0, 0, 0)),
    ((232, 232, 232), (201, -201, 0)),  # Net power hides a phase exchange.
    ((232, 232, 232), (100, 100, 1)),
])
def test_each_voltage_and_both_power_conditions_are_required(volts, watts):
    rows = triplet()
    rows[2] = minute(1, volts, watts)
    assert scan(rows)['events'] == []


def test_a_large_range_on_two_phases_is_not_enough():
    rows = triplet()
    rows[1]['max_v'][2] -= .001
    assert scan(rows)['pairs'] == 1
    assert scan(rows)['events'] == []


@pytest.mark.parametrize('bad_position', [0, 1, 2])
def test_min_max_violations_in_any_of_the_three_minutes_count_once_per_minute(bad_position):
    rows = triplet()
    row = rows[bad_position]
    row['min_v'][0] = row['volts'][0] + .003
    row['max_v'][1] = row['volts'][1] - .003
    assert scan(rows) == {'valid': 2, 'invalid': 1, 'pairs': 0, 'events': []}


def test_extrema_rounding_tolerance_and_missing_or_ambiguous_values():
    rows = triplet()
    rows[0]['min_v'][0] = 230.002
    rows[0]['max_v'][1] = 229.998
    assert scan(rows)['pairs'] == 1
    for changes in ({'min_v': None}, {'max_v': [None, 230, 232]}, {'volts': [230, 231]},
                    {'time': 'unknown'}, {'time': '2026-01-01T00:00:00'}, {'power': False},
                    {'watts': [0, float('inf'), 0]}, {'power': float('nan')}):
        assert scan([rows[0], {**rows[1], **changes}, rows[2]]) == {
            'valid': 2, 'invalid': 0, 'pairs': 0, 'events': []}
    assert scan(rows + [rows[1], rows[1]]) == {'valid': 2, 'invalid': 0, 'pairs': 0, 'events': []}


def test_only_in_window_consecutive_minutes_are_compared():
    rows = triplet()
    assert scan_taps(rows, T - 60, T + 60)['valid'] == 2  # right end excluded
    assert scan_taps(rows, T, T + 120)['valid'] == 2
    assert scan_taps(rows, T, T) == {'valid': 0, 'invalid': 0, 'pairs': 0, 'events': []}
    assert scan([rows[0], rows[1], minute(2, (233, 233, 233))])['pairs'] == 0
    assert scan([])['events'] == []


def test_hold_uses_medians_per_phase_and_a_separate_median_of_total_active_power():
    # The median of the row means would be 232 V, but each phase has median 233 V.
    rows = [minute(i) for i in range(-10, 0)] + [minute(0, span=4)]
    for i in range(1, 11):
        volts = [233, 233, 233]
        volts[i % 3] = 230
        rows.append(minute(i, (233, 233, 233) if i == 1 else volts, (40, -20, 10)))
    event, = scan(rows)['events']
    assert (event['status'], event['hold_v'], event['hold_p']) == ('lasting', 3, 30)
    for i in range(12, 21):
        rows[i] = minute(i - 10, (230, 230, 230))
    assert scan(rows)['events'][0]['status'] == 'faded'
    for i in range(12, 21):
        rows[i] = minute(i - 10, (233, 233, 233), (100, 100, 1))
    assert scan(rows)['events'][0]['status'] == 'powerShift'


def test_six_valid_minutes_per_side_are_needed_and_invalid_minutes_are_excluded():
    rows = [minute(i) for i in range(-6, 0)] + [minute(0, span=4)]
    rows += [minute(i, (228, 228, 228)) for i in range(1, 7)]
    event, = scan(rows)['events']
    assert event['pct'] < 0 and event['hold_v'] == -2 and event['status'] == 'lasting'
    rows[0]['min_v'][0] = 231
    event, = scan(rows)['events']
    assert (event['hold_v'], event['hold_p'], event['status']) == (None, None, 'unknownHold')


def test_adjacent_candidates_merge_by_direction_and_largest_common_range():
    rows = [minute(-1), minute(0, (230, 230, 230), span=3), minute(1, (233, 233, 233), span=5),
            minute(2, (233, 233, 233), span=4), minute(3), minute(4, span=4), minute(5, (234, 234, 234))]
    events = scan(rows)['events']
    assert [(e['time'], e['merged'], e['dv']) for e in events] == [
        (rows[2]['time'], 2, 3), (rows[3]['time'], 1, -3), (rows[5]['time'], 1, 4)]
