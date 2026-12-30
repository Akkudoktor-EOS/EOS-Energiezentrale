"""Readings, report times and energy counters of one poll, as plain data for the energy slices."""
from datetime import datetime

from ..sdk.measurements import COUNTER_OPTIONS
from ..sdk.states import reading, report_time
from ..sdk.values import number

POWER_KEYS = ('solar', 'grid', 'battery_charge', 'battery_discharge', 'car', 'heat')


def _time(value):
    return value.isoformat() if isinstance(value, datetime) and value.utcoffset() is not None else None


def oldest(times):
    """The earliest of several report times; None unless every one of them is a time."""
    times = list(times)
    return min(times) if times and all(_time(value) for value in times) else None


def slice_inputs(live, times, states, options, now, samples=None, plugin_counters=None):
    """``time`` of the poll, ``readings`` (key -> [W, report time] or None), ``counters`` (name ->
    [kWh, report time] or None while unavailable; only configured ones) and the ``expected`` keys.

    ``times`` are the report times of the sensors; ``samples`` those a device plugin named
    itself, which win. A reading without a report time is no reading. A configured counter sensor
    wins over the counter of a device (``plugin_counters``: name -> (source, Measurement or None)),
    also while it is unavailable. ``counter_sources`` names where each counter comes from.
    """
    car, heat = options.get('wallbox_type') != 'none', bool(options.get('heat_entity'))
    stamps = {**times, **{key: value for key, value in (samples or {}).items() if value is not None}}
    values = {key: number(live.get(key)) for key in POWER_KEYS}
    values['house_total'] = number(live.get('house_total_measured'))
    if not car:
        values['car'] = None
    if not heat:
        values['heat'] = None
    readings = {key: [value, _time(stamps.get(key))] if value is not None and _time(stamps.get(key)) else None
                for key, value in values.items()}
    counters, sources = {}, {}
    pv = options.get('pv_entity') or ''
    for name, (source, item) in (plugin_counters or {}).items():
        if name == 'solar' and pv and not pv.startswith('@'):
            # The PV power is a sensor of the house, which the devices may only be a part of.
            continue
        sources[name] = source if source.startswith('sensor:') else 'plugin:' + source
        counters[name] = [item.value, _time(item.sample)] if item is not None and _time(item.sample) else None
    for name, option in COUNTER_OPTIONS.items():
        if name == 'load':
            continue  # No source of the balance: only handed on to EOS.
        entity = options.get(option)
        if not isinstance(entity, str) or not entity:
            continue
        value, stamp = reading(states, entity, now, 'energy'), report_time(states, entity)
        sources[name] = 'sensor:' + entity
        counters[name] = [value, _time(stamp)] if value is not None and _time(stamp) else None
    expected = ['solar', 'grid', 'battery_charge', 'battery_discharge'] + ['car'] * car + ['heat'] * heat
    if options.get('house_entity'):
        expected.append('house_total')
    return {'time': now.isoformat(), 'readings': readings, 'counters': counters,
            'counter_sources': sources, 'expected': expected}
