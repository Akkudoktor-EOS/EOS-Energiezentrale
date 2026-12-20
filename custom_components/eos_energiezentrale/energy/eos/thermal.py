"""EOS heat pump plan (EOS 0.4.0rc4): room band and planned heat per interval, and why it is missing.

EOS writes the room band of each zone to ``/v1/energy-management/thermal-plan`` and the planned
delivered heat of each heat source to the ``controls`` of the OHMRAKEL42 solution
(``<device>_heat_w``). It plans heat, not electrical input; the panel shows it as such. The
electrical input the plan implies is a column of the *general* solution of the same run
(``prediction``: ``<device>_planned_electric_w``, W per slot), which EOS 0.4.1 publishes together
with the OHMRAKEL42 solution and names in its ``optimization_solution_id``. A heat source EOS cannot
plan is listed in the solution's ``warnings`` (``thermal_not_planned``) with a free text that may
contain measured values; only a fixed cause derived from it is kept.
"""
from datetime import timedelta
from math import isfinite

from ..sdk.failures import BackendError
from ..sdk.values import instant, number
from .measurements import HEAT_SOURCE, HEAT_ZONE

HEAT_KEY = f'{HEAT_SOURCE}_heat_w'
ELECTRIC_KEY = f'{HEAT_SOURCE}_planned_electric_w'
HORIZON_H = 72
# Fixed causes in the order they are recognised in EOS's message.
CAUSES = (
    ('thermal_model', ('model_parameters',)),
    ('thermal_heat_inference', ('cannot be inferred',)),
    ('thermal_room_history', ('history',)),
    ('thermal_forecast', ('forecast',)),
    ('thermal_measurement', ('measurement',)),
)


class Thermal(tuple):
    """``(plan, solution)`` of the heat pump poll; ``electric`` holds the planned electrical input of the same run.

    A tuple, so everything that unpacks or compares the pair keeps working; ``electric`` is a
    mapping of slot start to W or None when EOS does not deliver the series.
    """

    def __new__(cls, plan, solution, electric=None):
        result = super().__new__(cls, (plan, solution))
        result.electric = electric
        return result


def electric_series(solution, general):
    """Slot start -> planned electrical input in W of the run ``solution`` belongs to, or None.

    ``general`` is the answer of ``/v1/energy-management/optimization/solution``. A solution of
    another run (EOS planned in between) or one without the column gives nothing: the two
    answers are fetched one after the other and must not be mixed.
    """
    identity = solution.get('optimization_solution_id') if isinstance(solution, dict) else None
    if not isinstance(identity, str) or not isinstance(general, dict) or general.get('id') != identity:
        return None
    frame = general.get('prediction')
    data = frame.get('data') if isinstance(frame, dict) else None
    series = {}
    for moment, row in data.items() if isinstance(data, dict) else ():
        start = instant(moment)
        watts = _value(row.get(ELECTRIC_KEY), 0, 1e6) if isinstance(row, dict) else None
        if start is not None and watts is not None:
            series[start] = watts
    return series or None


def cause(message):
    """Fixed cause of an EOS ``thermal_not_planned`` message; never the message itself."""
    text = message.lower() if isinstance(message, str) else ''
    return next((reason for reason, words in CAUSES if any(word in text for word in words)), 'thermal_other')


def not_planned(solution):
    """BackendError with the fixed cause when EOS did not plan the heat pump, else None."""
    warnings = solution.get('warnings') if isinstance(solution, dict) else None
    for warning in warnings if isinstance(warnings, list) else ():
        if (isinstance(warning, dict) and warning.get('code') == 'thermal_not_planned'
                and HEAT_SOURCE in (warning.get('devices') or ())):
            return BackendError('EOS did not plan the heat pump', reason=cause(warning.get('message')))
    return None


def _value(value, low, high):
    value = number(value)
    return value if value is not None and isfinite(value) and low <= value <= high else None


def plan_rows(plan, solution, now, electric=None):
    """Rows ``time``/``end`` with ``heat_planned`` (W heat), ``electric_planned`` (W electrical input, when
    ``electric`` has the slot) and ``room_min``/``room_target``/``room_max`` (°C).

    Only a current plan counts: an expired thermal plan or a solution older than one hour shows nothing.
    """
    rows = {}
    end_of_view = now + timedelta(hours=HORIZON_H)
    zone = next((row for row in plan if isinstance(row, dict) and row.get('zone_id') == HEAT_ZONE), None) \
        if isinstance(plan, list) else None
    valid = instant(zone.get('valid_until')) if zone else None
    if valid is not None and valid > now:
        for interval in zone.get('intervals') or ():
            if not isinstance(interval, dict):
                continue
            start, end = instant(interval.get('start_datetime')), instant(interval.get('end_datetime'))
            if start is None or end is None or not start < end or end <= now or start > end_of_view:
                continue
            band = {key: _value(interval.get(field), -20, 50) for key, field in (
                ('room_min', 'min_temperature_c'), ('room_target', 'target_temperature_c'), ('room_max', 'max_temperature_c'))}
            rows.setdefault((start, end), {}).update(band)
    controls = solution.get('controls') if isinstance(solution, dict) else None
    heat = controls.get(HEAT_KEY) if isinstance(controls, dict) else None
    start = instant(solution.get('start_datetime')) if isinstance(solution, dict) else None
    step = number(solution.get('interval_seconds')) if isinstance(solution, dict) else None
    if isinstance(heat, list) and start is not None and step and 60 <= step <= 3600 \
            and 0 <= (now - start).total_seconds() < 3600:
        for index, watts in enumerate(heat):
            begin = start + timedelta(seconds=step * index)
            end = begin + timedelta(seconds=step)
            if end <= now or begin > end_of_view:
                continue
            value = _value(watts, 0, 1e6)
            if value is not None:
                rows.setdefault((begin, end), {})['heat_planned'] = value
                if electric and begin in electric:
                    rows[(begin, end)]['electric_planned'] = electric[begin]
    return [{'time': max(now, begin).isoformat(), 'end': end.isoformat(), **values}
            for (begin, end), values in sorted(rows.items()) if any(v is not None for v in values.values())]


THERMAL_KEYS = ('heat_planned', 'electric_planned', 'room_min', 'room_target', 'room_max')


def strip(forecast):
    """Forecast rows without thermal values; rows that only carried them are dropped."""
    result = []
    for row in forecast:
        rest = {key: value for key, value in row.items() if key not in THERMAL_KEYS}
        if any(value is not None for key, value in rest.items() if key not in ('time', 'end')):
            result.append(rest)
    return result


def merge(forecast, thermal):
    """Forecast rows with the thermal values of the interval containing each row's end.

    Thermal intervals no forecast row covers are added as their own rows, in time order.
    """
    result = [dict(row) for row in forecast]
    used = set()
    for row in result:
        end = instant(row.get('end'))
        for index, item in enumerate(thermal):
            if index not in used and end is not None and instant(item['time']) < end <= instant(item['end']):
                row.update({key: value for key, value in item.items() if key not in ('time', 'end')})
                used.add(index)
                break
    result += [dict(item) for index, item in enumerate(thermal) if index not in used]
    return sorted(result, key=lambda row: instant(row['time']))
