"""Set point of a climate device: failures first, then the thresholds, the gaps and the one-kelvin step."""
from datetime import timedelta

import pytest

from custom_components.eos_energiezentrale.energy.heating.climate_devices import DEFAULTS, validate_device
from custom_components.eos_energiezentrale.energy.heating.climate_rules import (
    DOWN_STEP_S, HOLD, MANUAL, PLAN, Limits, Plan, Previous, current_plan, decide, limits_of, wanted_fan,
)
from helpers.common import NOW

LIMITS = Limits(16.0, 30.0, 1.0)
# The plant the thresholds were measured on: 2000 W rated, reheating from 800 W, boost from 1400 W.
DEVICE = validate_device({**DEFAULTS, 'entity': 'climate.living', 'room_entity': 'sensor.room'})


def plan(power_w, target_c=21.0):
    return Plan(power_w, target_c, NOW + timedelta(minutes=10))


def pick(power_w, room_c, *, target_c=21.0, previous=None, device=DEVICE, now=NOW):
    return decide(device, LIMITS, None if power_w is None else plan(power_w, target_c), room_c, previous, now)


def test_without_a_plan_the_manual_set_point_holds_and_never_switches_off():
    decision = pick(None, 20.4)
    assert (decision.setpoint_c, decision.kind, decision.reason, decision.heat) == (21.0, MANUAL, 'no_plan', False)


def test_planned_heat_without_a_valid_room_value_falls_back_to_the_manual_set_point():
    decision = pick(1500.0, None)
    assert (decision.setpoint_c, decision.kind, decision.reason, decision.heat) == (21.0, MANUAL, 'room_unknown', False)


def test_no_planned_heat_does_not_need_a_room_value_and_holds_low():
    decision = pick(0.0, None)
    assert (decision.setpoint_c, decision.kind, decision.reason, decision.heat) == (16.0, HOLD, 'no_heat_planned', False)


def test_compressor_standby_power_counts_as_no_heat():
    assert pick(40.0, 20.0).kind == HOLD


@pytest.mark.parametrize(('power_w', 'room_c', 'setpoint', 'reason'), [
    (300.0, 20.4, 21.0, 'plan_hold'),     # floor(20.4) + 1 K
    (799.0, 20.9, 21.0, 'plan_hold'),     # just under the reheat power
    (800.0, 20.4, 23.0, 'plan_reheat'),   # floor(20.4) + 3 K
    (1399.0, 20.4, 23.0, 'plan_reheat'),
    (1400.0, 20.4, 24.0, 'plan_boost'),   # floor(20.4) + 4 K
    (3000.0, 18.0, 22.0, 'plan_boost'),
    (1400.0, 21.0, 22.0, 'plan_hold'),    # the room is at its target: no reheating
    (1400.0, 21.6, 22.0, 'plan_hold'),
])
def test_the_planned_power_picks_the_gap_while_the_room_is_below_its_target(power_w, room_c, setpoint, reason):
    decision = pick(power_w, room_c)
    assert (decision.setpoint_c, decision.reason, decision.kind, decision.heat) == (setpoint, reason, PLAN, True)


def test_an_unknown_room_target_does_not_hold_planned_heat_back():
    assert pick(1500.0, 20.4, target_c=None).reason == 'plan_boost'


def test_the_plan_set_point_is_never_below_the_rounded_room_value():
    # floor(20.9) + 0 K would be 20, but the unit stops when its set point is below the room.
    device = validate_device({**DEVICE, 'gap_hold_k': 0.0})
    assert pick(300.0, 20.9, device=device).setpoint_c == 21.0


def test_the_sensor_offset_shifts_every_set_point_taken_from_the_room():
    device = validate_device({**DEVICE, 'sensor_offset_k': 2.0})
    assert pick(300.0, 20.4, device=device).setpoint_c == 23.0
    assert pick(1500.0, 20.4, device=device).setpoint_c == 26.0
    # The hold and the manual set points are the user's own device values.
    assert pick(0.0, 20.4, device=device).setpoint_c == 16.0
    assert pick(None, 20.4, device=device).setpoint_c == 21.0


def test_custom_thresholds_replace_the_ones_derived_from_the_rated_power():
    device = validate_device({**DEVICE, 'reheat_w': 500.0, 'boost_w': 900.0})
    assert pick(600.0, 20.4, device=device).reason == 'plan_reheat'
    assert pick(900.0, 20.4, device=device).reason == 'plan_boost'


def test_the_thresholds_follow_the_rated_power_of_a_bigger_unit():
    device = validate_device({**DEVICE, 'nominal_w': 5000.0})
    assert pick(1900.0, 20.4, device=device).reason == 'plan_hold'
    assert pick(2000.0, 20.4, device=device).reason == 'plan_reheat'
    assert pick(3500.0, 20.4, device=device).reason == 'plan_boost'


def previous(setpoint_c, age_s, kind=PLAN):
    return Previous(setpoint_c, kind, NOW - timedelta(seconds=age_s))


def test_a_planned_set_point_rises_at_once():
    assert pick(1500.0, 20.4, previous=previous(21.0, 5)).setpoint_c == 24.0


def test_a_planned_set_point_waits_for_the_step_interval_before_falling():
    decision = pick(300.0, 21.4, previous=previous(25.0, DOWN_STEP_S - 1))
    assert (decision.setpoint_c, decision.reason) == (25.0, 'plan_down_wait')


def test_a_planned_set_point_falls_by_one_kelvin_per_step():
    decision = pick(300.0, 21.4, previous=previous(25.0, DOWN_STEP_S))
    assert (decision.setpoint_c, decision.reason) == (24.0, 'plan_down_step')
    # The fall ends where the plan wants it (floor(21.4) + 1 K).
    assert pick(300.0, 21.4, previous=previous(22.6, DOWN_STEP_S)).setpoint_c == 22.0
    assert pick(300.0, 21.4, previous=previous(22.0, DOWN_STEP_S)).setpoint_c == 22.0


def test_the_fall_stops_at_the_rounded_room_value():
    # Wanted 21 (floor(21.6) + 0 K would be 21, the rounded room value is 22): no step below 22.
    device = validate_device({**DEVICE, 'gap_hold_k': 0.0})
    assert pick(300.0, 21.6, previous=previous(23.0, DOWN_STEP_S), device=device).setpoint_c == 22.0


@pytest.mark.parametrize('kind', [HOLD, MANUAL])
def test_only_a_planned_set_point_is_stepped_down(kind):
    # From the hold or manual value to the plan there is nothing to step down from.
    assert pick(300.0, 21.4, previous=previous(25.0, 1, kind)).setpoint_c == 22.0


def test_the_set_point_stays_within_the_entity_limits_and_its_step():
    narrow = Limits(18.0, 24.0, 0.5)
    assert decide(DEVICE, narrow, plan(3000.0, 23.0), 21.4, None, NOW).setpoint_c == 24.0  # 21 + 4 K, capped
    assert decide(DEVICE, narrow, plan(0.0), None, None, NOW).setpoint_c == 18.0
    odd = validate_device({**DEVICE, 'gap_hold_k': 0.3})
    assert decide(odd, Limits(16.0, 30.0, 0.5), plan(300.0), 20.0, None, NOW).setpoint_c == 20.5


def test_current_plan_takes_the_interval_of_now_and_the_devices_share_of_its_heat():
    rows = [{'time': (NOW - timedelta(minutes=5)).isoformat(), 'end': (NOW + timedelta(minutes=10)).isoformat(),
             'heat_planned': 1200.0, 'room_target': 21.0},
            {'time': (NOW + timedelta(minutes=10)).isoformat(), 'end': (NOW + timedelta(minutes=25)).isoformat(),
             'heat_planned': 0.0}]
    current = current_plan(rows, NOW, share=0.25)
    assert (current.power_w, current.target_c, current.ends) == (300.0, 21.0, NOW + timedelta(minutes=10))


@pytest.mark.parametrize('rows', [
    None, [], 'plan', [{'time': 'x', 'end': 'y', 'heat_planned': 100.0}],
    [{'time': (NOW + timedelta(minutes=1)).isoformat(), 'end': (NOW + timedelta(minutes=5)).isoformat(), 'heat_planned': 100.0}],
    [{'time': (NOW - timedelta(minutes=1)).isoformat(), 'end': (NOW + timedelta(minutes=5)).isoformat()}],
    [{'time': (NOW - timedelta(minutes=1)).isoformat(), 'end': (NOW + timedelta(minutes=5)).isoformat(), 'heat_planned': -5.0}],
    [{'time': (NOW - timedelta(minutes=1)).isoformat(), 'end': (NOW + timedelta(minutes=5)).isoformat(), 'heat_planned': 'many'}],
])
def test_without_a_current_heat_value_there_is_no_plan(rows):
    assert current_plan(rows, NOW) is None


def test_an_interval_without_a_room_target_still_gives_the_planned_heat():
    rows = [{'time': NOW.isoformat(), 'end': (NOW + timedelta(minutes=15)).isoformat(), 'heat_planned': 900.0}]
    assert current_plan(rows, NOW).target_c is None


def test_entity_limits_come_from_its_attributes_with_cautious_fallbacks():
    assert limits_of({'min_temp': 17, 'max_temp': 30, 'target_temp_step': 0.5}) == Limits(17.0, 30.0, 0.5)
    assert limits_of({}) == Limits()
    assert limits_of({'min_temp': 30, 'max_temp': 17}) == Limits()
    assert limits_of({'min_temp': 'cold', 'max_temp': 30}) == Limits()
    assert limits_of({'min_temp': 16, 'max_temp': 30, 'target_temp_step': 50}).step == 1.0


FANS = ['Auto', 'Min', 'Medium', 'Max']


@pytest.mark.parametrize(('high', 'quiet', 'occupied', 'modes', 'expected'), [
    ('Max', '', None, FANS, ('Max', None)),
    ('Max', 'Min', False, FANS, ('Max', None)),
    ('Max', 'Min', True, FANS, ('Min', None)),
    ('Max', '', True, FANS, ('Max', None)),
    ('Max', 'Min', None, FANS, ('Max', None)),  # an unknown occupancy keeps the air mixing
    ('', 'Min', True, FANS, (None, None)),      # no fan setting: the fan is left alone
    ('Turbo', '', None, FANS, (None, 'fan_mode_unavailable')),
    ('Max', 'Whisper', True, FANS, (None, 'fan_mode_unavailable')),
    ('Max', '', None, [], (None, 'fan_mode_unavailable')),
])
def test_the_fan_is_high_and_quiet_only_while_the_room_is_occupied(high, quiet, occupied, modes, expected):
    device = validate_device({**DEVICE, 'fan_high': high, 'fan_quiet': quiet})
    assert wanted_fan(device, modes, occupied) == expected


# The electrical plan power ------------------------------------------------------------------------
def row(minutes=(-5, 10), **values):
    return {'time': (NOW + timedelta(minutes=minutes[0])).isoformat(), 'end': (NOW + timedelta(minutes=minutes[1])).isoformat(),
            **values}


def test_the_electrical_plan_power_is_preferred_and_the_heat_only_the_fallback_for_the_interval():
    both = current_plan([row(heat_planned=2400.0, electric_planned=800.0, room_target=21.0)], NOW, share=0.5)
    assert (both.power_w, both.basis) == (400.0, 'electric')
    heat_only = current_plan([row(heat_planned=2400.0, room_target=21.0)], NOW)
    assert (heat_only.power_w, heat_only.basis) == (2400.0, 'heat')
    # An unusable electrical value does not hide the heat of the same interval.
    for broken in (-1.0, 'lots', None):
        assert current_plan([row(heat_planned=900.0, electric_planned=broken)], NOW).basis == 'heat'
    assert current_plan([row(electric_planned=-1.0, heat_planned=-1.0)], NOW) is None
    assert current_plan([row(electric_planned=700.0)], NOW).power_w == 700.0


def test_the_thresholds_are_measured_on_the_electrical_power_of_a_plant_with_2000_w():
    # The executor this follows compares the electrical plan power: reheat from 800 W (+3 K), boost from 1400 W (+4 K),
    # and +1 K below; the sensor offset is part of its +3/+4 K, so it stays 0 here.
    for power_w, setpoint in ((799.0, 21.0), (800.0, 23.0), (1399.0, 23.0), (1400.0, 24.0)):
        electric = Plan(power_w, 21.0, NOW + timedelta(minutes=10), basis='electric')
        assert decide(DEVICE, LIMITS, electric, 20.4, None, NOW).setpoint_c == setpoint
