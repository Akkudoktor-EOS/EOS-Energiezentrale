"""Set point of a climate device from the planned heat, the room temperature and the device's habits.

The device's own sensor often reads several kelvin warmer than the room, so its set point is a
manipulated variable with an offset, not the room temperature. From the EOS plan only the power of
the current interval and the room band count. The power is the electrical input EOS plans
(``electric_planned``), which is what the user knows of the unit; without that series it is the
planned heat (``heat_planned``) and the plan says so (``Plan.basis``):

- no power planned: a low hold set point, the unit stays in heating mode instead of switching off
  and on;
- some heat, or the room already at its target: the rounded-down room value plus a small gap;
- at least the reheat power while the room is below its target: room plus the reheat gap;
- at least the boost power while the room is below its target: room plus the boost gap.

Comfort protection: when the room falls below the plan's minimum by more than the margin, the unit
heats at least with the reheat gap whatever the planned power, until the room is above the minimum
again. The margin is the hysteresis: protection starts below minimum - margin and ends above the
minimum, so a room hovering at the limit does not toggle it.

In the heating plan the set point never falls below the rounded room value (plus the offset) and
by at most one kelvin per step interval; it rises at once. Without a usable plan, or without a
valid room value for a planned power, the user's manual set point holds. Nothing here talks to a
device; ``climate_devices`` validates the settings.
"""
from dataclasses import dataclass
from datetime import datetime
from math import floor

from ..sdk.values import instant, number
from .climate_devices import levels

# Planned power up to this is no heat demand (compressor standby).
NEGLIGIBLE_W = 50.0
# A planned set point falls by at most MAX_DROP_K per DOWN_STEP_S; it rises at once.
DOWN_STEP_S = 900
MAX_DROP_K = 1.0
HOLD, PLAN, MANUAL = 'hold', 'plan', 'manual'
ELECTRIC, HEAT = 'electric', 'heat'


@dataclass(frozen=True)
class Plan:
    """The current plan interval of one device: power in W (electrical input or, as a fallback, heat), the room
    target and minimum in °C (None if unknown) and the interval end."""
    power_w: float
    target_c: float | None
    ends: datetime
    min_c: float | None = None
    basis: str = HEAT


@dataclass(frozen=True)
class Limits:
    """What the entity accepts as set point (its own attributes, with cautious fallbacks)."""
    minimum_c: float = 7.0
    maximum_c: float = 35.0
    step: float = 1.0


@dataclass(frozen=True)
class Previous:
    """The set point last chosen (commanded, or recorded in shadow operation) and when it last changed."""
    setpoint_c: float
    kind: str
    changed_at: datetime
    # Comfort protection was active in this decision.
    protect: bool = False


@dataclass(frozen=True)
class Decision:
    setpoint_c: float
    kind: str
    reason: str
    # Heat is planned and wanted: a unit that is off may be switched on.
    heat: bool = False
    # Comfort protection is active: the room is below the plan's minimum (with hysteresis).
    protect: bool = False


def limits_of(attributes):
    """Set point limits from a climate entity's attributes."""
    minimum, maximum, step = (number(attributes.get(key)) for key in ('min_temp', 'max_temp', 'target_temp_step'))
    if minimum is None or maximum is None or not minimum < maximum:
        minimum, maximum = Limits.minimum_c, Limits.maximum_c
    return Limits(minimum, maximum, step if step is not None and 0.1 <= step <= 5 else Limits.step)


def current_plan(rows, now, share=1.0):
    """The plan interval containing ``now`` with this device's share of the power, or None.

    The electrical input is preferred; the heat is the fallback for an interval without it.
    """
    for row in rows if isinstance(rows, (list, tuple)) else ():
        start, end = instant(row.get('time')), instant(row.get('end'))
        if start is None or end is None or not start <= now < end:
            continue
        power, basis = number(row.get('electric_planned')), ELECTRIC
        if power is None or power < 0:
            power, basis = number(row.get('heat_planned')), HEAT
        if power is None or power < 0:
            return None
        return Plan(power * share, number(row.get('room_target')), end, number(row.get('room_min')), basis)
    return None


def snap(value, limits):
    """Value rounded to the entity's step and kept inside its limits."""
    rounded = floor(value / limits.step + 0.5) * limits.step
    return round(min(limits.maximum_c, max(limits.minimum_c, rounded)), 2)


def decide(device, limits, plan, room_c, previous, now):
    """The set point of one device now; ``previous`` is the set point chosen before, or None."""
    if plan is None:
        return Decision(snap(device['manual_c'], limits), MANUAL, 'no_plan')
    # Comfort protection with hysteresis; it carries over an unknown room value and ends with the minimum.
    carried = previous is not None and previous.protect and plan.min_c is not None
    protect = carried
    if room_c is not None and plan.min_c is not None:
        protect = room_c < plan.min_c - device['comfort_margin_k'] or (carried and room_c <= plan.min_c)
    if room_c is None:
        if plan.power_w <= NEGLIGIBLE_W:
            return Decision(snap(device['hold_c'], limits), HOLD, 'no_heat_planned', protect=carried)
        return Decision(snap(device['manual_c'], limits), MANUAL, 'room_unknown', protect=carried)
    if plan.power_w <= NEGLIGIBLE_W and not protect:
        return Decision(snap(device['hold_c'], limits), HOLD, 'no_heat_planned')
    reheat, boost = levels(device)
    # An unknown room target does not hold heat back: the plan asks for heat.
    below = plan.target_c is None or room_c < plan.target_c
    if plan.power_w >= boost and below:
        gap, reason = device['gap_boost_k'], 'plan_boost'
    elif plan.power_w >= reheat and below:
        gap, reason = device['gap_reheat_k'], 'plan_reheat'
    else:
        gap, reason = device['gap_hold_k'], 'plan_hold'
    if protect and gap < device['gap_reheat_k']:
        gap, reason = device['gap_reheat_k'], 'comfort_protection'
    offset = device['sensor_offset_k']
    wanted = floor(room_c) + gap + offset
    if previous is not None and previous.kind == PLAN and wanted < previous.setpoint_c:
        if (now - previous.changed_at).total_seconds() < DOWN_STEP_S:
            wanted, reason = previous.setpoint_c, 'plan_down_wait'
        else:
            lowered = max(wanted, previous.setpoint_c - MAX_DROP_K)
            wanted, reason = lowered, ('plan_down_step' if lowered > wanted else reason)
    # Never below the rounded room value: the unit would stop although heat is planned.
    wanted = max(wanted, floor(room_c + 0.5) + offset)
    return Decision(snap(wanted, limits), PLAN, reason, heat=True, protect=protect)


def wanted_fan(device, modes, occupied):
    """``(fan mode or None, warning or None)``: high for air mixing, the quiet one while the room is occupied."""
    if not device['fan_high']:
        return None, None
    choice = device['fan_quiet'] if occupied is True and device['fan_quiet'] else device['fan_high']
    if choice not in modes:
        return None, 'fan_mode_unavailable'
    return choice, None
