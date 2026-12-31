"""Synthetic, synchronous five-minute measurements of a three-phase connection."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from custom_components.eos_energiezentrale.energy.measurements.grid_observation import analyse


DAY = 24 * 12


def week():
    """The house alternates between import and export. The final third has a different voltage response."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    for i in range(7 * DAY):
        power = 3000 if i % 24 < 12 else -1000
        voltage = 232 - power / 1000 * (.2 if i < 7 * DAY * 2 // 3 else .25)
        rows.append({'time': (start + timedelta(minutes=5 * i)).isoformat(),
                     'volts': [voltage - 2, voltage, voltage + 2], 'power': power,
                     'price': -2.5, 'frequency': 49.98})
    return rows


def test_only_the_last_day_is_shown_with_the_slope_learned_before_validation():
    source = week()
    result = analyse(source)
    calibration = result['calibration']
    assert calibration['status'] == 'ready'
    assert calibration['learn_coverage'] == calibration['test_coverage'] == 1.
    assert calibration['learn_both'] is calibration['test_both'] is True
    assert (calibration['learn_up'], calibration['learn_down']) == (55, 56)
    assert (calibration['test_up'], calibration['test_down']) == (27, 28)
    assert calibration['slope'] == pytest.approx(.2)
    assert calibration['before'] == pytest.approx(1)
    assert calibration['after'] == pytest.approx(.2)
    assert result['coverage'] == len(result['samples']) == DAY
    first, last = result['samples'][0], result['samples'][-1]
    assert first['time'] == source[-DAY]['time']
    assert first['mean'] == pytest.approx(231.25)
    assert first['corrected'] == pytest.approx(231.85)
    assert last['corrected'] == pytest.approx(232.05)
    assert last['price'] == -2.5 and last['frequency'] == 49.98
    assert last['volts'] == source[-1]['volts'] and 'corrected' not in source[-1]


def test_quartiles_and_representative_step_describe_only_the_learning_period():
    rows = week()
    # 22 steps at five-hour intervals. The median lies between two observed slopes.
    slopes = [.125] * 6 + [.25] * 5 + [.375] * 5 + [.5] * 6
    voltage = 232.
    for i, row in enumerate(rows[:len(rows) * 2 // 3]):
        step = i // 60
        if i and i % 60 == 0:
            voltage -= (4 if step % 2 else -4) * slopes[step - 1]
        row.update(power=4000 if step % 2 else 0, volts=[voltage] * 3)

    calibration = analyse(rows)['calibration']
    assert calibration['candidate'] == calibration['slope'] == .3125
    assert (calibration['q25'], calibration['q75']) == (.15625, .46875)
    assert calibration['example'] == {'delta_kw': 4., 'delta_v': -1., 'slope': .25}


def test_missing_power_keeps_raw_voltage_and_missing_phase_breaks_the_mean():
    source = week()
    source[-1]['power'] = None
    source[-2]['volts'][0] = None
    source[-3].update(volts=[float('nan'), 0, 400], power=float('inf'), price=float('nan'), frequency=False)
    result = analyse(source)
    json.dumps(result, allow_nan=False)
    bad, gap, unpaired = result['samples'][-3:]
    assert result['calibration']['status'] == 'ready' and result['coverage'] == DAY - 2
    assert result['calibration']['learn_coverage'] == 1.
    assert result['calibration']['test_coverage'] == pytest.approx((672 - 3) / 672)
    assert result['history'][-1]['readings'] == [
        {'volts': [None] * 3, 'power': None, 'frequency': None, 'frequencies': [None]},
        {'volts': source[-2]['volts'], 'power': -1000., 'frequency': 49.98, 'frequencies': [49.98]},
        {'volts': source[-1]['volts'], 'power': None, 'frequency': 49.98, 'frequencies': [49.98]},
    ]
    assert bad['volts'] == [None] * 3 and bad['frequency'] is None
    assert gap['volts'][1] is not None and gap['mean'] is gap['corrected'] is None
    assert unpaired['mean'] is not None and unpaired['corrected'] is None


@pytest.mark.parametrize('phases', [1, 2])
def test_fewer_than_three_phases_can_still_be_viewed(phases):
    source = week()
    for row in source:
        row['volts'] = row['volts'][:phases]
    result = analyse(source)
    assert result['calibration']['status'] == 'phases'
    assert result['calibration']['learn_coverage'] is result['calibration']['test_coverage'] is None
    assert result['calibration']['learn_both'] is result['calibration']['test_both'] is False
    for key in ('learn_up', 'learn_down', 'test_up', 'test_down'):
        assert result['calibration'][key] == 0
    for key in ('candidate', 'q25', 'q75', 'example'):
        assert result['calibration'][key] is None
    assert result['coverage'] == DAY and result['samples'][0]['mean'] == pytest.approx(230.25 if phases == 2 else 229.25)
    assert all(row['corrected'] is None for row in result['samples'])


def test_missing_power_or_history_never_implies_a_zero_slope():
    assert analyse([])['coverage'] == 0
    rows = week()
    assert analyse(rows[:2 * DAY])['calibration']['status'] == 'insufficient'
    result = analyse([{**row, 'power': None} for row in rows])
    assert result['calibration']['status'] == 'power'
    assert result['calibration']['slope'] is None and result['coverage'] == DAY


@pytest.mark.parametrize('failure', ['exactly_two_kw', 'gaps_at_switches', 'low_test_coverage', 'one_direction'])
def test_weak_or_incomplete_events_do_not_calibrate(failure):
    rows = week()
    for i, row in enumerate(rows):
        if failure == 'exactly_two_kw':
            row['power'] /= 2
        elif failure == 'gaps_at_switches' and i % 12 == 0:
            row['volts'][1] = None
        elif failure == 'low_test_coverage' and i >= 6 * DAY:
            row['power'] = None
        elif failure == 'one_direction' and i % 24 == 12:
            row['power'] = None
    result = analyse(rows)
    assert result['calibration']['status'] == 'insufficient'
    assert all(row['corrected'] is None for row in result['samples'])


def test_adjacent_jumps_of_the_same_event_do_not_count_twice():
    rows = week()
    for i, row in enumerate(rows):
        row['power'] = 3000 if i % 24 == 3 else 0
    calibration = analyse(rows)['calibration']
    assert (calibration['learn_count'], calibration['test_count']) == (56, 28)
    assert calibration['learn_both'] is calibration['test_both'] is False


def test_coverage_and_directions_are_shown_separately_for_learning_and_validation():
    rows = week()
    split = len(rows) * 2 // 3
    for i, row in enumerate(rows[:split]):
        if i % 24 == 12:
            row['power'] = None
    result = analyse(rows)['calibration']
    assert result['status'] == 'insufficient'
    assert result['learn_coverage'] == pytest.approx(23 / 24)
    assert result['test_coverage'] == 1.
    assert result['learn_both'] is False and result['test_both'] is True
    assert (result['learn_up'], result['learn_down']) == (55, 0)
    assert (result['test_up'], result['test_down']) == (27, 28)
    assert result['candidate'] is result['q25'] is result['q75'] is result['example'] is None


@pytest.mark.parametrize('fault', ['reversed', 'weaker_response', 'no_response'])
def test_failed_validation_shows_the_candidate_but_never_applies_it(fault):
    rows = week()
    for i, row in enumerate(rows):
        if fault == 'reversed':
            row['power'] *= -1
        elif i >= len(rows) * 2 // 3:
            voltage = 232 - row['power'] / 1000 * (.1 if fault == 'weaker_response' else 0)
            row['volts'] = [voltage] * 3
    result = analyse(rows)
    assert result['calibration']['status'] == 'unstable'
    assert result['calibration']['slope'] is None
    candidate = -.2 if fault == 'reversed' else .2
    for key in ('candidate', 'q25', 'q75'):
        assert result['calibration'][key] == pytest.approx(candidate)
    assert result['calibration']['example']['slope'] == pytest.approx(candidate)
    assert all(row['corrected'] is None for row in result['samples'])


def uncorrected_week():
    """A single phase drifting by exactly 0.01 V per quarter over the reference days."""
    rows = week()
    for i, row in enumerate(rows):
        row['volts'] = [227 + (i // 3) / 100]
    return rows


def test_rank_is_relative_to_the_first_six_days_with_positive_high_voltage():
    rows = uncorrected_week()
    for i, row in enumerate(rows[-15:]):
        row['volts'] = [(220, 227.1, 230, 232.6, 235)[i // 3]]
    report = analyse(rows)
    assert report['basis'] == 'raw'
    assert report['reference_count'] == 576
    assert report['limits'] == pytest.approx([227.0575, 227.2875, 232.4625, 232.6925])
    assert len(report['history']) == 672
    assert [point['index'] for point in report['history'][-5:]] == [-2, -1, 0, 1, 2]
    assert report['history'][-1] == {'time': rows[-3]['time'], 'mean': 235., 'power': -1000.,
                                     'corrected': None, 'index': 2, 'frequency': 49.98,
                                     'price_ct': -2.5, 'pv_kw': None,
                                     'readings': [{'volts': [235.], 'power': -1000., 'frequency': 49.98,
                                                   'frequencies': [49.98]}] * 3}


def test_an_incomplete_quarter_stays_a_gap_even_when_its_other_readings_are_valid():
    rows = uncorrected_week()
    rows[-2]['volts'] = [None]
    result = analyse(rows)
    assert result['basis'] == 'raw'
    assert result['history'][-1]['index'] is result['history'][-1]['mean'] is None
    assert result['history'][-2]['index'] == 2


def test_correction_is_used_for_reference_and_history_without_switching_basis_across_gaps():
    rows = week()
    for i, row in enumerate(rows):
        # A common variation in the supply, constant across each power step.
        ambient = (i + 6) // 12 % 12 / 5
        row['volts'] = [value + ambient for value in row['volts']]
    rows[-1]['power'] = None
    result = analyse(rows)
    assert result['basis'] == 'corrected'
    # The corrected reference has a plateau at 232 V even across power steps.
    assert result['limits'][0] == pytest.approx(232)
    last = result['history'][-1]
    assert last['mean'] == pytest.approx(232.25)
    assert last['power'] is last['corrected'] is last['index'] is None
    assert result['history'][0]['corrected'] == pytest.approx(232)
    assert result['history'][0]['index'] == 0


def test_missing_power_keeps_raw_ranks_on_three_phases_and_preserves_no_power_as_null():
    rows = uncorrected_week()
    for row in rows:
        row['volts'] *= 3
        row['power'] = None
    result = analyse(rows)
    assert result['basis'] == 'raw'
    assert result['history'][-1]['index'] == 2
    assert result['history'][-1]['power'] is None


@pytest.mark.parametrize('fault', ['duplicate', 'shifted'])
def test_a_malformed_time_grid_cannot_supply_a_reference_or_a_slope(fault):
    rows = week()
    if fault == 'duplicate':
        rows[7]['time'] = rows[6]['time']
    else:
        for row in rows:
            row['time'] = (datetime.fromisoformat(row['time']) + timedelta(minutes=5)).isoformat()
    result = analyse(rows)
    assert result['basis'] == 'none'
    assert result['calibration']['status'] == 'insufficient'
    assert all(point['index'] is None for point in result['history'])


def test_a_reference_at_the_minimum_spread_accepts_461_complete_quarters_and_respects_ties():
    rows = uncorrected_week()
    for i, row in enumerate(rows):
        row['volts'] = [None if i < 115 * 3 else 230 + (i // 3 % 2) * .2]
    result = analyse(rows)
    assert result['basis'] == 'raw'
    assert result['reference_count'] == 461
    assert result['limits'] == pytest.approx([230, 230, 230.2, 230.2])
    assert all(point['index'] == 0 for point in result['history'][115:])


@pytest.mark.parametrize('case', ['short', 'sparse', 'flat', 'missing'])
def test_without_a_representative_reference_no_value_is_marked_neutral_or_extreme(case):
    rows = uncorrected_week()
    if case == 'short':
        rows = rows[:2 * DAY]
    elif case == 'sparse':
        for row in rows[:116 * 3]:
            row['volts'] = [None]
    else:
        for row in rows:
            row['volts'] = [230 if case == 'flat' else None]
    result = analyse(rows)
    assert result['basis'] == 'none' and result['limits'] == []
    assert all(point['index'] is None for point in result['history'])


def test_voltage_bands_use_raw_phase_pairs_and_include_limits_even_when_correction_succeeds():
    rows = week()
    for i, sample in enumerate(rows[:8]):
        sample['volts'] = [[204., 210., 195.5, 195.5, 253., 253., 191., 199.][i],
                           None if i == 2 else 254., 228.]
    result = analyse(rows)
    assert result['calibration']['status'] == 'ready'
    band = result['voltage_band']
    assert band['expected'] == 1008
    first, second, third = band['phases']
    assert first == dict(count=1008, min=195., max=253., in_band=1006, in_outer=1007)
    assert second['count'] == 1007 and second['max'] == 254.
    assert second['in_band'] == second['in_outer'] == 1004
    assert third['count'] == third['in_band'] == third['in_outer'] == 1008


def test_ten_minute_pairs_are_aligned_with_utc_not_the_start_of_the_display_or_quarter():
    rows = uncorrected_week()
    for row in rows:
        row['time'] = (datetime.fromisoformat(row['time']) + timedelta(minutes=15)).isoformat()
        row['volts'] = [None]
    for index, value in [(0, 280.), (1, 220.), (2, 222.), (3, 240.), (4, 242.), (-1, 173.)]:
        rows[index]['volts'] = [value]
    assert analyse(rows)['voltage_band'] == {
        'expected': 1007, 'phases': [dict(count=2, min=221., max=241., in_band=2, in_outer=2)]}


def test_missing_values_are_not_replaced_by_a_neighbour_even_across_a_quarter_boundary():
    rows = uncorrected_week()
    for row in rows:
        row['volts'] = [None]
    rows[1]['volts'] = [220.]
    rows[2]['volts'] = [248.]
    assert analyse(rows)['voltage_band']['phases'] == [
        dict(count=0, min=None, max=None, in_band=0, in_outer=0)]


def test_frequency_is_independent_from_voltage_power_and_correction_and_needs_three_time_bins():
    rows = week()
    rows[-6]['volts'][0] = None
    original = analyse(rows)
    for row in rows:
        row.pop('frequency')
        row['frequencies'] = []
    rows[-6]['frequencies'] = [49.98, 50.02, None]
    rows[-5]['frequencies'] = [50.03, None, None]
    rows[-4]['frequencies'] = [0, 50., 99.]
    rows[-3]['frequencies'] = [49.99]
    rows[-2]['frequencies'] = [float('nan'), None]
    rows[-1]['frequencies'] = [50.01]
    result = analyse(rows)
    full, gap = result['history'][-2:]
    assert full['mean'] is None and full['frequency'] == 50.01
    assert full['readings'][2]['frequencies'] == [None, 50., None]
    assert gap['frequency'] is None and gap['readings'][1]['frequency'] is None
    assert [p['index'] for p in result['history']] == [p['index'] for p in original['history']]
    for key in ('basis', 'limits', 'calibration', 'voltage_band'):
        assert result[key] == original[key]


def test_optional_pv_and_price_series_do_not_affect_voltage_and_use_independent_coverage():
    rows = week()
    before = analyse(rows)
    for row in rows:
        row['pv_kw'] = 1.25
    rows[-6]['pv_kw'] = -1.
    rows[-3]['pv_kw'] = 0.
    rows[-2]['pv_kw'] = 1.
    rows[-1]['pv_kw'] = 2.
    rows[-1]['price'] = None
    after = analyse(rows)
    assert after['history'][-2]['pv_kw'] is None
    assert after['history'][-2]['price_ct'] == -2.5
    assert after['history'][-1]['pv_kw'] == 1.
    assert after['history'][-1]['price_ct'] is None
    assert before['calibration'] == after['calibration']
    assert [row['index'] for row in before['history']] == [row['index'] for row in after['history']]
