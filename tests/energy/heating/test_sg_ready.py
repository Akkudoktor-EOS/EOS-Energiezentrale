"""SG-Ready recommendation from the EOS heat plan: plan first, protection always wins."""
from datetime import timedelta
import logging

import pytest

from custom_components.eos_energiezentrale.energy.heating.sg_ready import (
    BLOCK, HOLD_S, NORMAL, RAISE, Inputs, SgReady, block_request, plan_heat, validate_sg_options,
)
from helpers.common import NOW

SHADOW = {'sg_mode': 'shadow'}
BAND = {'room_min': 20.0, 'room_target': 21.0, 'room_max': 23.0}


def plan(now_w, rest_w=2000.0, start=NOW, hours=24, band=BAND):
    """Rows like ``thermal.plan_rows``: the current 15 minutes, then ``rest_w`` for the remaining hours."""
    rows = [{'time': start.isoformat(), 'end': (start + timedelta(minutes=15)).isoformat(),
             'heat_planned': now_w, **band}]
    for index in range(1, hours * 4):
        begin = start + timedelta(minutes=15 * index)
        rows.append({'time': begin.isoformat(), 'end': (begin + timedelta(minutes=15)).isoformat(),
                     'heat_planned': rest_w, **band})
    return tuple(rows)


def inputs(now_w, *, now=NOW, room=21.0, outdoor=5.0, dhw=50.0, request=None, rows=None):
    return Inputs(now=now, plan=rows if rows is not None else plan(now_w, start=now), room_c=room,
                  outdoor_c=outdoor, dhw_c=dhw, request=request)


def recommend(now_w, options=SHADOW, advisor=None, **values):
    view = (advisor or SgReady()).update(options, inputs(now_w, **values))
    return view['state'], view['reason']


def test_switched_off_gives_no_recommendation():
    advisor = SgReady()
    assert advisor.update({}, inputs(0.0)) is None
    assert advisor.update({'sg_mode': 'off'}, inputs(0.0)) is None


@pytest.mark.parametrize(('heat_w', 'expected'), [
    (6000.0, (RAISE, 'plan_raise')),
    (2900.0, (NORMAL, 'plan_normal')),  # below 1.5 times the mean: not clearly more
    (2000.0, (NORMAL, 'plan_normal')),
    (300.0, (NORMAL, 'plan_normal')),   # still more than a tenth of the mean
    (0.0, (BLOCK, 'plan_block')),
])
def test_the_planned_heat_against_its_24_hour_mean_chooses_the_state(heat_w, expected):
    assert recommend(heat_w) == expected


def test_a_raise_needs_a_clear_absolute_surplus_at_a_small_mean():
    # 1.5 x 400 W is 600 W, but less than 500 W more heat is no preheating.
    assert recommend(800.0, rows=plan(800.0, rest_w=400.0)) == (NORMAL, 'plan_normal')
    assert recommend(950.0, rows=plan(950.0, rest_w=400.0)) == (RAISE, 'plan_raise')


def test_without_heating_demand_the_heat_pump_stays_normal():
    assert recommend(0.0, rows=plan(0.0, rest_w=100.0)) == (NORMAL, 'no_heating_demand')


@pytest.mark.parametrize('rows', [
    (),
    plan(0.0, hours=5),  # less than six hours of plan
    plan(0.0, start=NOW + timedelta(minutes=30)),  # nothing planned for now
    tuple({**row, 'heat_planned': None} for row in plan(0.0)),
])
def test_a_missing_or_too_short_plan_gives_normal(rows):
    assert recommend(0.0, rows=rows) == (NORMAL, 'no_plan')


@pytest.mark.parametrize(('values', 'reason'), [
    ({'outdoor': None}, 'outdoor_unknown'),
    ({'room': None}, 'room_unknown'),
])
def test_unknown_temperatures_give_normal(values, reason):
    assert recommend(0.0, **values) == (NORMAL, reason)
    assert recommend(6000.0, **values) == (NORMAL, reason)


@pytest.mark.parametrize(('values', 'reason'), [
    ({'room': 20.2}, 'room_low'),        # within 0.3 K of the lower edge of the band
    ({'outdoor': -12.0}, 'too_cold_block'),
    ({'dhw': 40.0}, 'dhw_low'),
    ({'dhw': None}, 'dhw_unknown'),       # a block also stops hot water: never without its temperature
])
def test_protection_prevents_a_block(values, reason):
    assert recommend(0.0, **values) == (NORMAL, reason)


def test_without_a_room_band_there_is_no_block_or_raise():
    rows = plan(0.0, band={})
    assert recommend(0.0, rows=rows) == (NORMAL, 'room_low')
    assert recommend(6000.0, rows=plan(6000.0, band={})) == (NORMAL, 'room_high')


@pytest.mark.parametrize(('values', 'reason'), [
    ({'room': 22.8}, 'room_high'),
    ({'outdoor': -6.0}, 'too_cold_raise'),
])
def test_protection_prevents_a_raise(values, reason):
    assert recommend(6000.0, **values) == (NORMAL, reason)


def test_configured_limits_are_used():
    options = {**SHADOW, 'sg_dhw_min_c': 38.0, 'sg_raise_min_outdoor_c': -10.0, 'sg_block_min_outdoor_c': -15.0}
    assert recommend(0.0, options, dhw=40.0, outdoor=-12.0) == (BLOCK, 'plan_block')
    assert recommend(6000.0, options, outdoor=-8.0) == (RAISE, 'plan_raise')


def test_the_external_request_blocks_regardless_of_plan_and_limits():
    assert recommend(6000.0, request=True) == (BLOCK, 'external_request')
    assert recommend(2000.0, request=True, rows=(), room=None, outdoor=None, dhw=None) == (BLOCK, 'external_request')
    assert recommend(2000.0, request=False) == (NORMAL, 'plan_normal')


def test_hot_water_below_its_minimum_overrides_the_external_request():
    assert recommend(0.0, request=True, dhw=40.0) == (NORMAL, 'dhw_low')


def test_a_plan_state_holds_for_one_block_but_protection_acts_at_once():
    advisor = SgReady()
    assert recommend(6000.0, advisor=advisor) == (RAISE, 'plan_raise')
    later = NOW + timedelta(seconds=HOLD_S - 60)
    view = advisor.update(SHADOW, inputs(2000.0, now=later))
    assert (view['state'], view['reason'], view['held']) == (RAISE, 'plan_raise', True)
    assert recommend(2000.0, advisor=advisor, now=NOW + timedelta(seconds=HOLD_S)) == (NORMAL, 'plan_normal')
    advisor = SgReady()
    recommend(6000.0, advisor=advisor)
    assert recommend(6000.0, advisor=advisor, now=NOW + timedelta(minutes=5), room=22.9) == (NORMAL, 'room_high')


def test_after_protection_the_plan_waits_one_block_and_after_a_request_it_does_not():
    advisor = SgReady()
    assert recommend(0.0, advisor=advisor, room=20.1) == (NORMAL, 'room_low')
    assert recommend(0.0, advisor=advisor, now=NOW + timedelta(minutes=10)) == (NORMAL, 'room_low')
    assert recommend(0.0, advisor=advisor, now=NOW + timedelta(minutes=30)) == (BLOCK, 'plan_block')
    advisor = SgReady()
    recommend(2000.0, advisor=advisor, request=True)
    assert recommend(6000.0, advisor=advisor, now=NOW + timedelta(minutes=5)) == (RAISE, 'plan_raise')


def run(advisor, minutes, heat_w=0.0, step=15, options=SHADOW, start=NOW):
    """Recommendations every ``step`` minutes over ``minutes`` with the same plan shape."""
    result = []
    for offset in range(0, minutes, step):
        now = start + timedelta(minutes=offset)
        view = advisor.update(options, inputs(heat_w, now=now))
        result.append((offset, view['state'], view['reason']))
    return result


def test_a_block_ends_after_its_maximum_duration_and_pauses_before_the_next():
    advisor = SgReady()
    rows = run(advisor, 240)
    assert [row for row in rows if row[2] != 'plan_block'][0] == (120, NORMAL, 'block_max_duration')
    assert (165, NORMAL, 'block_pause') in rows
    assert (180, BLOCK, 'plan_block') in rows


def test_at_most_the_configured_number_of_blocks_start_per_day():
    advisor = SgReady()
    options = {**SHADOW, 'sg_block_max_min': 30, 'sg_block_pause_min': 30, 'sg_blocks_per_day': 2}
    rows = run(advisor, 300, options=options)
    starts = [offset for (offset, state, reason), previous in zip(rows, [(None, None, None)] + rows)
              if reason == 'plan_block' and previous[2] != 'plan_block']
    assert starts == [0, 60]
    assert rows[-1][2] == 'block_daily_limit'
    # A day after the first block, a new one may start.
    assert recommend(0.0, options, advisor, now=NOW + timedelta(hours=24)) == (BLOCK, 'plan_block')


def test_external_blocks_do_not_count_against_the_limits():
    advisor = SgReady()
    options = {**SHADOW, 'sg_blocks_per_day': 1}
    for minutes in range(0, 600, 15):
        advisor.update(options, inputs(0.0, now=NOW + timedelta(minutes=minutes), request=True))
    assert recommend(0.0, options, advisor, now=NOW + timedelta(minutes=600)) == (BLOCK, 'plan_block')


def test_each_change_is_logged_once_without_values(caplog):
    advisor = SgReady()
    with caplog.at_level(logging.INFO, logger='custom_components.eos_energiezentrale.energy.heating.sg_ready'):
        recommend(0.0, advisor=advisor, dhw=51.3)
        recommend(0.0, advisor=advisor, now=NOW + timedelta(minutes=1), dhw=51.2)
        recommend(0.0, advisor=advisor, now=NOW + timedelta(minutes=2), dhw=40.0)
        advisor.update({}, inputs(0.0))
    assert [record.getMessage() for record in caplog.records] == [
        'Heat pump SG-Ready recommendation: state=1 reason=plan_block mode=shadow',
        'Heat pump SG-Ready recommendation: state=2 reason=dhw_low mode=shadow',
        'Heat pump SG-Ready recommendation: state=off']
    messages = ' '.join(record.getMessage() for record in caplog.records)
    assert '51' not in messages and '40' not in messages


def test_the_view_carries_the_planned_heat_and_its_mean():
    view = SgReady().update(SHADOW, inputs(0.0))
    assert view['mode'] == 'shadow' and view['since'] == NOW.isoformat()
    assert view['planned_w'] == 0 and view['baseline_w'] == round((2000 * (24 * 3600 - 900)) / (24 * 3600))


def test_plan_heat_ignores_invalid_rows_and_the_past():
    rows = ({'time': 'x', 'end': NOW.isoformat(), 'heat_planned': 9e9},
            {'time': (NOW - timedelta(hours=1)).isoformat(), 'end': NOW.isoformat(), 'heat_planned': 9e9},
            {'time': NOW.isoformat(), 'end': (NOW + timedelta(hours=8)).isoformat(), 'heat_planned': -5.0},
            *plan(1000.0, rest_w=1000.0, hours=8))
    assert plan_heat(rows, NOW) == (1000.0, 1000.0, 20.0, 23.0)


@pytest.mark.parametrize(('state', 'expected'), [('on', True), ('off', False), ('unavailable', None), (None, None)])
def test_the_block_request_reads_the_configured_state(state, expected):
    options = {'sg_block_request_entity': 'input_boolean.stove'}
    assert block_request({'input_boolean.stove': {'state': state}}, options) is expected
    assert block_request({}, {}) is None


def test_valid_options_pass():
    validate_sg_options({})
    validate_sg_options({'sg_mode': 'shadow', 'sg_block_request_entity': 'binary_sensor.stove',
                         'sg_block_request_state': 'Sperre', 'sg_dhw_temperature_entity': 'sensor.dhw',
                         'sg_dhw_min_c': 40.0, 'sg_block_max_min': 90, 'sg_blocks_per_day': 4})


@pytest.mark.parametrize('options', [
    {'sg_mode': 'control'},
    {'sg_block_request_entity': 'switch.relay'},
    {'sg_block_request_entity': 'Sensor.X'},
    {'sg_block_request_state': ''},
    {'sg_block_request_state': ' on'},
    {'sg_block_request_state': 'unavailable'},
    {'sg_dhw_temperature_entity': 'binary_sensor.dhw'},
    {'sg_dhw_min_c': 10.0},
    {'sg_dhw_min_c': True},
    {'sg_block_max_min': 600},
    {'sg_block_pause_min': 'x'},
    {'sg_blocks_per_day': 0},
    {'sg_raise_min_outdoor_c': 25.0},
    {'sg_block_min_outdoor_c': -40.0},
])
def test_invalid_options_are_refused(options):
    with pytest.raises(ValueError):
        validate_sg_options(options)


def test_the_module_defaults_match_the_integration_defaults():
    from custom_components.eos_energiezentrale.const import DEFAULTS as INTEGRATION, GROUPS
    from custom_components.eos_energiezentrale.energy.heating.sg_ready import DEFAULTS
    from custom_components.eos_energiezentrale.energy.heating.twin import DEFAULTS as TWIN
    assert {key: INTEGRATION[key] for key in DEFAULTS} == DEFAULTS
    assert {key: INTEGRATION[key] for key in TWIN} == TWIN
    assert set(GROUPS['sg_ready']) == set(DEFAULTS) | set(TWIN)


def test_input_rows_show_each_configured_input_with_the_value_control_uses():
    from custom_components.eos_energiezentrale.energy.heating.sg_ready import input_rows
    stamp = lambda hours: (NOW - timedelta(hours=hours)).isoformat()
    options = {'heat_dhw_entity': 'sensor.valve', 'heat_dhw_state': 'warmwasser',
               'sg_block_request_entity': 'input_boolean.stove', 'sg_dhw_temperature_entity': 'sensor.dhw'}
    states = {'sensor.valve': {'state': 'warmwasser', 'last_reported': stamp(1)},
              'input_boolean.stove': {'state': 'off', 'last_updated': stamp(30)},
              'sensor.dhw': {'state': '48.04', 'attributes': {'unit_of_measurement': '°C'}, 'last_reported': stamp(0)}}
    rows = {row['key']: row for row in input_rows(states, options, NOW)}
    assert (rows['heat_dhw']['state'], rows['heat_dhw']['available']) == (True, True)
    # A helper switch reports on change only; its state counts however old it is.
    assert (rows['sg_block_request']['state'], rows['sg_block_request']['available']) == (False, True)
    assert (rows['sg_dhw_temperature']['value'], rows['sg_dhw_temperature']['unit']) == (48.0, '°C')
    assert 'warmwasser' not in str(rows)  # only the meaning, never the raw state text
    stale = {**states, 'sensor.valve': {'state': 'warmwasser', 'last_reported': stamp(4)},
             'input_boolean.stove': {'state': 'unavailable'},
             'sensor.dhw': {'state': '48', 'attributes': {'unit_of_measurement': 'bar'}, 'last_reported': stamp(0)}}
    rows = {row['key']: row['reason'] for row in input_rows(stale, options, NOW)}
    assert rows == {'heat_dhw': 'stale', 'sg_block_request': 'state_unavailable', 'sg_dhw_temperature': 'unit_invalid'}
    assert input_rows(states, {}, NOW) == []
