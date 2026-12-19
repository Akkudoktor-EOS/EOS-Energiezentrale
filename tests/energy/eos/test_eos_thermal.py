"""EOS heat pump plan: room band and planned heat as forecast rows, and the fixed cause of a missing plan."""
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.eos_energiezentrale.energy.eos.thermal import (
    Thermal, cause, electric_series, merge, not_planned, plan_rows, strip,
)

NOW = datetime(2026, 12, 9, 17, 40, tzinfo=timezone.utc)
START = datetime(2026, 12, 9, 17, 30, tzinfo=timezone.utc)


def iso(moment):
    return moment.isoformat().replace('+00:00', 'Z')


def interval(index, target):
    begin = START + timedelta(minutes=15 * index)
    return {'start_datetime': iso(begin), 'end_datetime': iso(begin + timedelta(minutes=15)),
            'min_temperature_c': 20.0, 'target_temperature_c': target, 'max_temperature_c': 24.0, 'heating_allowed': True}


def plan(valid_until=NOW + timedelta(minutes=20), intervals=None):
    return [{'zone_id': 'zone1', 'valid_until': iso(valid_until),
             'intervals': intervals if intervals is not None else [interval(k, 21.0 + k / 10) for k in range(4)]}]


def solution(heat=(0.0, 7067.1, 7060.0, 0.0), start=START, warnings=()):
    return {'start_datetime': start.isoformat(), 'interval_seconds': 900, 'controls': {'heatpump1_heat_w': list(heat)},
            'warnings': list(warnings)}


def test_room_band_and_planned_heat_become_rows_from_now_on():
    rows = plan_rows(plan(), solution(), NOW)
    assert [row['time'] for row in rows] == [NOW.isoformat()] + [
        (START + timedelta(minutes=15 * k)).isoformat() for k in range(1, 4)]
    assert rows[0] == {'time': NOW.isoformat(), 'end': (START + timedelta(minutes=15)).isoformat(),
                       'room_min': 20.0, 'room_target': 21.0, 'room_max': 24.0, 'heat_planned': 0.0}
    assert rows[1]['heat_planned'] == 7067.1 and rows[1]['room_target'] == 21.1


def test_an_expired_plan_or_an_old_solution_shows_nothing():
    assert plan_rows(plan(valid_until=NOW - timedelta(seconds=1)), None, NOW) == []
    old = solution(start=NOW - timedelta(hours=1, seconds=1))
    assert plan_rows([], old, NOW) == []
    # The room band alone is still shown without a solution.
    assert {row['room_target'] for row in plan_rows(plan(), None, NOW)} == {21.0, 21.1, 21.2, 21.3}


@pytest.mark.parametrize('answer', [None, {}, [{'zone_id': 'zone2'}], [{'zone_id': 'zone1'}], 'x'])
def test_unexpected_plan_answers_give_no_rows(answer):
    assert plan_rows(answer, {'controls': {'heatpump1_heat_w': 'x'}}, NOW) == []


def test_implausible_values_are_left_out():
    rows = plan_rows(plan(intervals=[{**interval(1, 99.0), 'min_temperature_c': float('nan')}]),
                     solution(heat=(None, -5.0, True, 2000.0)), NOW)
    assert rows[0] == {'time': (START + timedelta(minutes=15)).isoformat(),
                       'end': (START + timedelta(minutes=30)).isoformat(),
                       'room_min': None, 'room_target': None, 'room_max': 24.0}
    assert [row.get('heat_planned') for row in rows] == [None, 2000.0]


@pytest.mark.parametrize(('message', 'expected'), [
    ("Thermal zone 'zone1' needs calibrated building parameters in thermal.zones.<zone>.model_parameters", 'thermal_model'),
    ('The delivered heat of heatpump1 cannot be inferred from its electric power (outside range)', 'thermal_heat_inference'),
    ("The thermal state of zone 'zone1' cannot be estimated: Insufficient contiguous room history", 'thermal_room_history'),
    ('The weather forecast lacks the outdoor temperature (weather_temp_air)', 'thermal_forecast'),
    ('The measurement of the room temperature of zone1 is unusable: stale.', 'thermal_measurement'),
    ('Something new 21.4 W', 'thermal_other'),
    (None, 'thermal_other'),
])
def test_eos_messages_map_to_fixed_causes(message, expected):
    assert cause(message) == expected


def test_only_a_warning_for_this_heat_pump_is_a_missing_plan():
    assert not_planned(solution()) is None
    other = {'code': 'thermal_not_planned', 'message': 'history', 'devices': ['heatpump2']}
    assert not_planned(solution(warnings=[other, {'code': 'appliance_not_planned', 'devices': ['heatpump1']}])) is None
    failure = not_planned(solution(warnings=[{**other, 'devices': ['heatpump1'], 'message': 'Delivered 812 W cannot be inferred'}]))
    assert failure.reason == 'thermal_heat_inference' and '812' not in str(failure)
    assert not_planned(None) is None and not_planned({'warnings': 'x'}) is None


def test_thermal_values_join_the_forecast_row_of_their_interval_and_are_replaced_each_time():
    forecast = [{'time': NOW.isoformat(), 'end': (START + timedelta(minutes=15)).isoformat(), 'price': 30.0},
                {'time': (START + timedelta(minutes=15)).isoformat(), 'end': (START + timedelta(minutes=30)).isoformat(),
                 'price': 31.0}]
    thermal = plan_rows(plan(), solution(), NOW)
    merged = merge(forecast, thermal)
    assert [row.get('price') for row in merged] == [30.0, 31.0, None, None]
    assert merged[1]['heat_planned'] == 7067.1 and merged[3]['room_target'] == 21.3
    assert strip(merged) == forecast


# The electrical plan of the same run ------------------------------------------------------------------
RUN = 'optimization-ohmrakel42@2026-12-09T17:30:00+00:00'


def general(values=(0.0, 812.5, 1450.0, 0.0), identity=RUN, column='heatpump1_planned_electric_w', frame=None):
    """The answer of ``/v1/energy-management/optimization/solution``: a datetime data frame per slot."""
    data = {iso(START + timedelta(minutes=15 * k)): {'date_time': iso(START + timedelta(minutes=15 * k)), column: value,
                                                        'weather_air_temp_celcius': 3.0}
            for k, value in enumerate(values)}
    return {'id': identity, 'prediction': frame if frame is not None else {'data': data, 'dtypes': {}, 'tz': 'UTC'}}


def with_run(**values):
    return {**solution(), 'optimization_solution_id': RUN, **values}


def test_the_electrical_series_is_taken_per_slot_start_from_the_solution_of_the_same_run():
    series = electric_series(with_run(), general())
    assert series == {START + timedelta(minutes=15 * k): value for k, value in enumerate((0.0, 812.5, 1450.0, 0.0))}


@pytest.mark.parametrize(('answer', 'frame'), [
    (with_run(), general(identity='optimization-ohmrakel42@another-run')),   # EOS planned in between: never mixed
    (with_run(), general(identity=None)),
    (with_run(optimization_solution_id=None), general()),
    (with_run(optimization_solution_id=7), general()),
    (solution(), general()),                                                # an EOS that names no general solution
    (None, general()),
    (with_run(), None), (with_run(), 'x'), (with_run(), {'id': RUN}),
    (with_run(), general(frame={'data': 'x'})), (with_run(), general(frame={'data': {}})),
    (with_run(), general(column='heatpump2_planned_electric_w')),           # no column for this heat pump
    (with_run(), general(values=(None, -5.0, 'lots', float('nan')))),       # nothing plausible
    (with_run(), general(frame={'data': {'yesterday': {'heatpump1_planned_electric_w': 5.0}, 'x': 'row'}})),
])
def test_without_the_electrical_column_of_the_same_run_there_is_no_series(answer, frame):
    assert electric_series(answer, frame) is None


def test_implausible_electrical_values_are_left_out_of_the_series():
    series = electric_series(with_run(), general(values=(None, -5.0, 900.0, True)))
    assert series == {START + timedelta(minutes=30): 900.0}


def test_rows_carry_the_electrical_power_of_their_slot_next_to_the_planned_heat():
    series = electric_series(with_run(), general())
    rows = plan_rows(plan(), solution(), NOW, series)
    assert [row.get('electric_planned') for row in rows] == [0.0, 812.5, 1450.0, 0.0]
    assert [row['heat_planned'] for row in rows] == [0.0, 7067.1, 7060.0, 0.0]
    # Without the series the rows are as before: heat only, nothing invented from it.
    assert all('electric_planned' not in row for row in plan_rows(plan(), solution(), NOW))
    assert all('electric_planned' not in row for row in plan_rows(plan(), solution(), NOW, {}))
    # A slot the series lacks has no electrical value.
    partial = plan_rows(plan(), solution(), NOW, {START + timedelta(minutes=30): 900.0})
    assert [row.get('electric_planned') for row in partial] == [None, None, 900.0, None]


def test_the_electrical_power_is_only_shown_with_a_current_solution_and_is_stripped_with_the_thermal_values():
    old = solution(start=NOW - timedelta(hours=1, seconds=1))
    assert plan_rows([], old, NOW, {NOW: 500.0}) == []
    rows = plan_rows(plan(), solution(), NOW, electric_series(with_run(), general()))
    forecast = [{'time': NOW.isoformat(), 'end': (START + timedelta(minutes=15)).isoformat(), 'price': 30.0}]
    merged = merge(forecast, rows)
    assert merged[0]['electric_planned'] == 0.0 and strip(merged) == forecast


def test_the_poll_result_is_still_a_pair_and_carries_the_electrical_series_beside_it():
    result = Thermal([], None)
    assert result == ([], None) and result.electric is None
    plan_, solution_ = Thermal(['plan'], {'a': 1}, {NOW: 5.0})
    assert (plan_, solution_) == (['plan'], {'a': 1})
    assert Thermal([], None, {NOW: 5.0}).electric == {NOW: 5.0}
