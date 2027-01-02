import json
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.eos_energiezentrale.energy.measurements import slices
from custom_components.eos_energiezentrale.energy.measurements.slices import EnergySlices, EnergyTotals, HourTotals, balance

T0 = datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)
START = int(T0.timestamp())


def at(seconds):
    return T0 + timedelta(seconds=seconds)


class Site:
    """A home polled every 5 s whose sources report their power at their own interval."""

    def __init__(self, recorder=None, **intervals):
        self.recorder = recorder or EnergySlices()
        self.intervals = intervals
        self.reports = {}
        self.settled = []

    def run(self, start, end, power, counters=None, expected=None):
        """Poll from ``start`` to ``end`` (s after T0); ``power(key, second)`` is the true power, None while unavailable."""
        for second in range(start, end + 1, 5):
            for key, interval in self.intervals.items():
                if second % interval == 0 or key not in self.reports:
                    value = power(key, second)
                    self.reports[key] = None if value is None else (value, at(second))
            self.settled += self.recorder.observe(at(second), dict(self.reports), counters(second) if counters else None,
                                                  self.intervals if expected is None else expected)
        return self

    def slice(self, minute):
        return next(row for row in self.settled if row['start'] == START + 60 * minute)

    def total(self, name, part='final'):
        return sum(row[part].get(name, 0.) for row in self.settled)


def constant(**watts):
    return lambda key, second: watts[key]


def test_a_slice_is_final_only_after_every_source_reported_beyond_its_end():
    site = Site(solar=5, grid=5, heat=60)
    site.run(0, 115, constant(solar=0, grid=1200, heat=600))
    # The heat pump reported at 0 and 60 s: nothing tells yet what it did up to 120 s.
    assert [row['start'] for row in site.settled] == [START]
    site.run(120, 125, constant(solar=0, grid=1200, heat=600))
    assert [row['start'] for row in site.settled] == [START, START + 60]
    assert site.slice(1)['final'] == pytest.approx({'solar': 0, 'grid_import': 20, 'grid_export': 0, 'heat': 10})


def test_a_load_step_between_two_reports_of_a_slow_wallbox_stays_with_the_car():
    def power(key, second):
        charging = second >= 70
        return {'solar': 0, 'grid': 500 + 6000 * charging, 'car': 6000 * charging}[key]
    site = Site(solar=5, grid=5, car=30).run(0, 185, power)
    result = balance(site.slice(1))
    # 50 s of 6 kW are 83 Wh. The wallbox said 0 W at 60 s and 6 kW at 90 s; the last value alone
    # would give the car 50 Wh and the house the rest.
    assert result['car_wh'] == pytest.approx(75) and result['house_wh'] == pytest.approx(500 / 60 + 6000 * 50 / 3600 - 75, abs=5)
    assert result['fitted_wh'] == 0 and result['complete'] is True and result['estimated'] is False
    assert balance(site.slice(2))['house_wh'] == pytest.approx(500 / 60)


def test_a_final_slice_is_handed_on_only_once():
    """PV rests at 0 W since before the start (a sensor that reports on change), the grid reports with every poll,
    and the wallbox is away for a few minutes: coming back, it must not open a slice again that is final."""
    recorder, hours, totals, starts, measured = EnergySlices(), HourTotals(), EnergyTotals(), [], {}
    for second in range(0, 400, 5):
        readings = {'solar': (0., at(-100)), 'grid': (600., at(second)), 'car': None if 40 <= second <= 245 else (900., at(second))}
        for row in recorder.observe(at(second), readings, None, ('solar', 'grid', 'car')):
            hours.add(row)
            totals.add(row)
            starts.append(row['start'] - START)
        measured[second] = totals.measured
    assert starts == sorted(set(starts)) and starts[-3:] == [0, 60, 120]
    assert hours.hours[START]['slices'] == 3
    # The totals stay measured from one final slice to the next.
    assert all(measured[second] for second in range(250, 400, 5))


def test_a_value_after_a_long_silence_does_not_reach_back():
    reports = {0: 0, 300: 3000, 305: 3000, 370: 3000}
    recorder, settled = EnergySlices(), []
    for second in range(0, 375, 5):
        stamp = max(key for key in reports if key <= second)
        settled += recorder.observe(at(second), {'heat': (reports[stamp], at(stamp)), 'grid': (100, at(second))},
                                    expected=('grid',))
    # The sensor was quiet for five minutes at 0 W and then reported 3 kW: no ramp before the report.
    assert sum(row['final']['heat'] for row in settled if row['start'] < START + 300) == 0
    assert next(row for row in settled if row['start'] == START + 300)['final']['heat'] == pytest.approx(50)


def test_a_slow_source_that_stays_quiet_is_held_after_the_waiting_time():
    site = Site(grid=5, solar=5, heat=5)
    site.intervals['heat'] = 10 ** 6
    site.run(0, 235, constant(grid=600, solar=0, heat=300))
    assert site.settled == []
    site.run(240, 240, constant(grid=600, solar=0, heat=300))
    assert site.slice(0)['final']['heat'] == pytest.approx(5) and site.slice(0)['covered']['heat'] == 60


def test_import_and_export_within_one_slice_are_counted_separately():
    site = Site(solar=5, grid=5).run(0, 125, lambda key, second: {'solar': 2000, 'grid': 1800 if second % 60 < 30 else -1800}[key])
    row = site.slice(1)
    # Half a minute each way; the changes of direction take 5 s each between two reports.
    assert row['final']['grid_import'] == pytest.approx(13.75) and row['final']['grid_export'] == pytest.approx(13.75)
    assert balance(row)['total_wh'] == pytest.approx(2000 / 60)


def test_a_missing_source_leaves_the_slice_incomplete_instead_of_counting_zero():
    site = Site(solar=5, grid=5).run(0, 300, lambda key, second: None if key == 'solar' else 800)
    assert site.settled and all(balance(row) == {'complete': False} for row in site.settled)
    assert all('solar' not in row['final'] for row in site.settled)


def test_a_short_gap_of_a_source_is_joined_as_an_estimate_and_a_long_one_stays_open():
    def power(key, second):
        if key == 'heat' and (70 <= second < 130 or 400 <= second < 1300):
            return None
        return {'solar': 0, 'grid': 1000, 'heat': 600}[key]
    site = Site(solar=5, grid=5, heat=5).run(0, 1500, power)
    joined = site.slice(1)
    assert joined['final']['heat'] == pytest.approx(10) and joined['estimated']['heat'] == pytest.approx(55)
    assert balance(joined)['estimated'] is True and balance(site.slice(0))['estimated'] is False
    lost = site.slice(10)
    assert 'heat' not in lost['covered'] and balance(lost)['heat_wh'] is None and balance(lost)['house_wh'] == pytest.approx(1000 / 60)


def test_consumers_above_the_total_are_fitted_once_per_slice():
    row = {'start': START, 'expected': ['solar', 'grid', 'car', 'heat'], 'covered': dict.fromkeys(('solar', 'grid', 'car', 'heat'), 60.),
           'estimated': {}, 'anchored': {}, 'wh': {}, 'final': {'solar': 0, 'grid_import': 90, 'grid_export': 0, 'car': 80, 'heat': 20}}
    assert balance(row) == pytest.approx({'complete': True, 'total_wh': 90, 'house_wh': 0, 'car_wh': 72, 'heat_wh': 18,
                                          'fitted_wh': 10, 'estimated': False})


def test_a_sum_that_changes_under_the_same_report_time_holds_from_the_poll():
    recorder, settled = EnergySlices(), []
    for second in range(0, 125, 5):
        # Two wallboxes, one of them silent: the oldest report time stays, the sum changes at 30 s.
        settled += recorder.observe(at(second), {'car': (3000 if second < 30 else 9000, at(0)), 'grid': (9500, at(second))},
                                    expected=('grid',))
    assert settled[0]['final']['car'] == pytest.approx((3000 * 30 + 9000 * 30) / 3600)


def test_a_clock_set_back_starts_again_instead_of_waiting_for_the_old_time():
    site = Site(solar=5, grid=5).run(7200, 7290, constant(solar=0, grid=600))
    assert site.run(7285, 7285, constant(solar=0, grid=600)).recorder.slices
    # Two hours back (a corrected clock): the open minutes of the wrong time are given up.
    site.reports.clear()
    site.settled.clear()
    site.run(0, 125, constant(solar=0, grid=600))
    assert [row['start'] - START for row in site.settled] == [0, 60]
    assert site.slice(1)['final']['grid_import'] == pytest.approx(10)


# Restart ------------------------------------------------------------------------------------

def test_open_slices_survive_a_restart_and_the_pause_is_joined():
    power = constant(solar=0, grid=1200, heat=600)
    whole = Site(solar=5, grid=5, heat=5).run(0, 400, power)
    first = Site(solar=5, grid=5, heat=5).run(0, 85, power)
    saved = json.loads(json.dumps(first.recorder.state()))
    second = Site(EnergySlices(saved), solar=5, grid=5, heat=5).run(160, 400, power)
    second.settled = first.settled + second.settled
    # 75 s without the integration: the minute that was open at the stop keeps its energy.
    assert [row['start'] for row in second.settled] == [row['start'] for row in whole.settled]
    for name in ('grid_import', 'heat'):
        assert second.total(name) == pytest.approx(whole.total(name))
    assert second.slice(1)['estimated']['grid'] == pytest.approx(35) and second.slice(2)['estimated']['grid'] == pytest.approx(40)
    assert 'grid' not in second.slice(3)['estimated']


def test_a_long_pause_stays_uncovered_without_a_counter():
    power = constant(solar=0, grid=1200)
    first = Site(solar=5, grid=5).run(0, 85, power)
    second = Site(EnergySlices(json.loads(json.dumps(first.recorder.state()))), solar=5, grid=5).run(3600, 3900, power)
    rows = first.settled + second.settled
    assert [row['start'] - START for row in rows][:3] == [0, 60, 3600]
    # The open minute is kept with what was measured of it; nothing is invented for the hour without readings.
    assert rows[1]['final']['grid_import'] == pytest.approx(1200 * 25 / 3600) and balance(rows[1]) == {'complete': False}


@pytest.mark.parametrize('damage', [
    lambda state: state.update(version=0),
    lambda state: state['traces']['grid'].update(w='1200'),
    lambda state: state['traces'].update(other=state['traces']['grid']),
    lambda state: state['slices'].update({'61': next(iter(state['slices'].values()))}),
    lambda state: next(iter(state['slices'].values()))['wh'].update(grid_import=-1),
    lambda state: next(iter(state['slices'].values())).pop('closed'),
    lambda state: state['counters']['solar'].update(rejected='anything'),
    lambda state: state.pop('polled'),
])
def test_a_damaged_saved_state_is_rejected_as_a_whole(damage):
    site = Site(solar=5, grid=5).run(0, 30, constant(solar=500, grid=100),
                                     counters=lambda second: {'solar': (1 + second / 1000, at(second))})
    state = json.loads(json.dumps(site.recorder.state()))
    EnergySlices(state)
    damage(state)
    with pytest.raises(ValueError):
        EnergySlices(state)


@pytest.mark.parametrize('state', ['{}', 0, [], {}])
def test_anything_but_a_saved_state_is_rejected(state):
    with pytest.raises(ValueError):
        EnergySlices(state)


# Counters -----------------------------------------------------------------------------------

def counted(watts, name='solar', step_wh=1):
    """A counter of ``watts`` constant power that reports whole steps of ``step_wh``."""
    return lambda second: {name: (round((5000000 + watts * second / 3600) // step_wh * step_wh / 1000, 6), at(second))}


def test_the_energy_of_the_slices_follows_the_counter_between_two_of_its_changes():
    # The power sensor reads 10 % low; the counter counts the true 3 kW.
    site = Site(solar=5, grid=5).run(0, 1500, constant(solar=2700, grid=-2000), counters=counted(3000))
    anchored = [row for row in site.settled if row['anchored'].get('solar') == 60]
    assert len(anchored) >= 10
    assert all(row['final']['solar'] == pytest.approx(50, rel=0.02) and row['wh']['solar'] == pytest.approx(45)
               for row in anchored)
    view = site.recorder.counter_view()['solar']
    assert view['ratio'] == pytest.approx(1 / 0.9, rel=0.02) and view['rejected'] is None and view['spans'] >= 2
    assert balance(anchored[0])['total_wh'] == pytest.approx(50 - 2000 / 60, rel=0.05)


def test_a_coarse_counter_is_compared_between_its_steps():
    # 100 Wh steps at 3 kW: one step every two minutes, compared over at least five.
    site = Site(solar=5, grid=5).run(0, 2400, constant(solar=2700, grid=-2000), counters=counted(3000, step_wh=100))
    anchored = [row for row in site.settled if row['anchored'].get('solar') == 60]
    assert len(anchored) >= 10 and all(row['final']['solar'] == pytest.approx(50, rel=0.03) for row in anchored)


def test_slices_do_not_wait_for_a_counter_that_stands_still():
    site = Site(solar=5, grid=5).run(0, 130, constant(solar=0, grid=400), counters=lambda second: {'solar': (12.5, at(second))})
    assert [row['start'] - START for row in site.settled] == [0, 60]


def test_energy_counted_during_a_pause_fills_the_pause():
    power, counters = constant(solar=0, grid=1800), counted(1800, 'grid_import')
    first = Site(solar=5, grid=5).run(0, 925, power, counters)
    saved = json.loads(json.dumps(first.recorder.state()))
    second = Site(EnergySlices(saved), solar=5, grid=5).run(2700, 4200, power, counters)
    rows = first.settled + second.settled
    # Half an hour without the integration: the counter went on, so the hour is complete.
    starts = [row['start'] - START for row in rows]
    assert starts == list(range(0, starts[-1] + 60, 60)) and starts[-1] >= 3600
    assert sum(row['final'].get('grid_import', 0) for row in rows if row['start'] < START + 3600) == pytest.approx(1800, rel=0.01)
    gap = next(row for row in rows if row['start'] == START + 1800)
    assert gap['final'] == {'grid_import': pytest.approx(30, rel=0.02)} and gap['covered'] == {} and gap['anchored']['grid_import'] == 60
    # Only the grid import is known in the pause: no balance without PV.
    assert balance(gap) == {'complete': False}


@pytest.mark.parametrize('counter_w', [9000, 300])
def test_a_counter_that_does_not_match_the_power_corrects_nothing_and_is_named(counter_w):
    site = Site(solar=5, grid=5).run(0, 1500, constant(solar=3000, grid=-2000), counters=counted(counter_w))
    assert site.recorder.counter_view()['solar']['rejected'] == 'counter_mismatch'
    assert all(row['final']['solar'] == pytest.approx(50) and not row['anchored'] for row in site.settled)


def test_a_counter_that_starts_again_is_not_compared_across_the_reset():
    def counters(second):
        return {'solar': (round((5000 if second < 600 else 0) + 3000 * second / 3600000, 6), at(second))}
    site = Site(solar=5, grid=5).run(0, 700, constant(solar=3000, grid=-2000), counters=counters)
    assert site.recorder.counter_view()['solar'] == {'ratio': pytest.approx(1, rel=0.02), 'spans': 1,
                                                     'rejected': 'counter_reset', 'marked': True}
    site.run(705, 2000, constant(solar=3000, grid=-2000), counters=counters)
    assert site.recorder.counter_view()['solar']['rejected'] is None
    assert all(row['final']['solar'] == pytest.approx(50, rel=0.02) for row in site.settled)


def test_a_removed_counter_no_longer_holds_slices_back():
    site = Site(solar=5, grid=5).run(0, 300, constant(solar=3000, grid=-2000), counters=counted(3000))
    held = len(site.settled)
    site.run(305, 310, constant(solar=3000, grid=-2000))
    assert held < 4 and len(site.settled) == 5 and site.recorder.counter_view() == {}


# Hours --------------------------------------------------------------------------------------

def test_hours_sum_the_final_slices_and_keep_three_days():
    site = Site(solar=5, grid=5, car=5).run(0, 3700, constant(solar=1200, grid=600, car=900))
    hours = HourTotals()
    for row in site.settled:
        hours.add(row)
    first = hours.hours[START]
    assert first['slices'] == first['complete'] == 60 and first['estimated'] == 0
    assert first['wh'] == pytest.approx({'solar': 1200, 'grid_import': 600, 'grid_export': 0, 'car': 900})
    assert (first['total_wh'], first['house_wh'], first['car_wh'], first['fitted_wh']) == pytest.approx((1800, 900, 900, 0))
    assert HourTotals(json.loads(json.dumps(hours.state()))).hours == hours.hours
    for hour in range(1, slices.HOURS_KEPT + 5):
        hours.add({**site.settled[0], 'start': START + 3600 * hour})
    assert len(hours.hours) == slices.HOURS_KEPT and START not in hours.hours
    with pytest.raises(ValueError):
        HourTotals({str(START): {**first, 'wh': {'unknown': 1}}})
    with pytest.raises(ValueError):
        HourTotals({str(START + 1): first})


WATTS = {'solar': 0, 'grid': 3000, 'battery_charge': 0, 'battery_discharge': 0, 'car': 1000}


def totals(site):
    """[(slice start in minutes, values)] as the service adds the slices up."""
    result, seen = EnergyTotals(), []
    for row in site.settled:
        result.add(row)
        seen.append(((row['start'] - START) // 60, result.values()))
    return result, seen


def test_a_total_starts_again_at_zero_after_a_gap_instead_of_passing_it_off_as_no_consumption():
    site = Site(**dict.fromkeys(WATTS, 5))
    site.run(0, 1200, constant(**WATTS)).run(1205, 3600, lambda key, second: None).run(3605, 4800, constant(**WATTS))
    _, seen = totals(site)
    values = [kwh['load'] for _, kwh in seen if 'load' in kwh]
    drop = next(index for index in range(1, len(values)) if values[index] < values[index - 1])
    assert values[drop] == 0 and values[drop + 1] == pytest.approx(2 / 60, abs=.002)
    assert values[:drop] == sorted(values[:drop]) and values[drop:] == sorted(values[drop:])


def test_a_car_without_a_reading_is_never_counted_as_house_consumption():
    site = Site(**dict.fromkeys(WATTS, 5))
    site.run(0, 1800, lambda key, second: None if key == 'car' else WATTS[key])
    result, _ = totals(site)
    assert result.measured == {'solar', 'grid_import', 'grid_export'} and result.kwh['load'] == 0


def test_a_total_that_starts_again_with_other_sources_counts_only_the_slices_from_then_on():
    site = Site(**dict.fromkeys(WATTS, 5))
    site.run(0, 1200, constant(**WATTS))
    result, seen = EnergyTotals(), []
    for row in site.settled:
        if row['start'] == START + 300:
            # The sources of the load changed in the minute before 10 minutes; slices up to there are still open.
            result.restart(['load', 'car'], START + 600)
            result = EnergyTotals(result.state(), result.until, result.since)
        result.add(row)
        seen.append(((row['start'] - START) // 60, result.values()))
    load = {minute: values.get('load') for minute, values in seen}
    assert load[4] == pytest.approx(4 * 2 / 60, abs=.002)
    assert [load[minute] for minute in range(5, 10)] == [None] * 5 and load[10] == 0
    assert load[12] == pytest.approx(2 * 2 / 60, abs=.002)
    # Grid import is the same meter all the time.
    assert [values['grid_import'] for _, values in seen] == sorted(values['grid_import'] for _, values in seen)
    assert seen[-1][1]['grid_import'] == pytest.approx(seen[-1][0] * 3 / 60, abs=.002)


@pytest.mark.parametrize('state, until, since', [
    ({'load': -1}, None, None), ({'load': 1}, {'load': 'now'}, None), ({}, {'car': 5}, None), ([], None, None), ({}, [1], None),
    ({}, None, {'load': 'now'}), ({}, None, {'car': 5}), ({}, None, [1])])
def test_damaged_totals_are_rejected(state, until, since):
    with pytest.raises(ValueError):
        EnergyTotals(state, until, since)
