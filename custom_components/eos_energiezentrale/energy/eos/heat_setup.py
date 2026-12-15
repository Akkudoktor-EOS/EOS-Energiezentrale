"""Heat pump and heating zone of the EOS setup wizard (EOS 0.4.0rc4 and later).

EOS plans a heat pump from ``devices.heat_sources`` with a zone in ``thermal.zones``. Live
control is not implemented in EOS; the wizard therefore enables thermal planning in ``shadow``
mode only. The Energiezentrale sends room temperature, outdoor temperature and, if configured,
the electrical power of the heat pump as EOS measurements (see ``measurements.heat_samples``).
With a heat meter its delivered heat is sent as well and bound as ``thermal_power_measurement_key``;
EOS then reads the heat instead of inferring it from the electrical power.

Support is read from the EOS schema, not from its version. Device data come either from the
manufacturer documents in ``heating.presets`` (as ``custom_profile``) or from an EOS preset.
"""
from copy import deepcopy
from math import isfinite

from ..heating.curves import CURVE_TYPES, heating_curve
from ..heating.presets import MODELS, catalogue, profile
from ..heating.room_model import NAMES as ROOM_MODEL_FIELDS
from ..sdk.failures import BackendError
from .measurements import HEAT_POWER_KEY, HEAT_SOURCE, HEAT_THERMAL_KEY, HEAT_ZONE, OUTDOOR_KEY, ROOM_KEY

FIELDS = {'enabled', 'model', 'max_electric_w', 'min_electric_w', 'curve',
          'comfort_min_c', 'comfort_target_c', 'comfort_max_c', 'room_model', 'standby_w', 'block_s', 'polish_s',
          'startup_wh', 'warmup_s'}
# Electrical input with the compressor off (electronics, circulation pump); EOS counts no heat below it.
STANDBY_MAX_W = 500
# Run pattern of the thermal plan. EOS keeps the electrical power constant per block (default 30 min),
# so a planned run lasts at least one block; EOS calls it no actuator dwell time. A null block cannot be
# written (EOS drops null values when merging), so the choice starts at one slot.
BLOCKS = (900, 1800, 2700, 3600)
# Pattern polish runs inside the thermal planning budget (60 s by default); half of it stays for the plan.
POLISH_MAX_S = 30
PATTERN = {'block_s': 'electric_power_block_seconds', 'polish_s': 'pattern_polish_seconds'}
# Startup energy [Wh] and warm-up [s] per start, charged by EOS as extra electricity. EOS 0.4.0rc4
# then no longer infers the delivered heat from the electrical power, so they need a heat meter.
STARTUP = {'startup_wh': ('startup_energy_wh', 5000, 'heat_startup_wh'),
           'warmup_s': ('startup_warmup_seconds', 900, 'heat_warmup_s')}
CURVE_DEFAULTS = {
    # Factory settings of the Wolf BM-2 (Betriebsanleitung für die Fachkraft 3063305_201910).
    'wolf': {'heat_curve_type': 'wolf', 'heat_base_flow_c': 20, 'heat_start_c': 18, 'heat_norm_outdoor_c': -16,
             'heat_flow_at_norm_c': 55, 'heat_adjustment': 0, 'heat_room_c': 20},
    # Viessmann factory setting: slope 1.4, level 0.
    'viessmann': {'heat_curve_type': 'viessmann', 'heat_slope': 1.4, 'heat_level': 0, 'heat_room_c': 20,
                  'heat_norm_outdoor_c': -14, 'heat_limit_c': 16, 'heat_flow_min_c': 20, 'heat_flow_max_c': 55},
    'manual': {'heat_curve_type': 'manual', 'heat_norm_outdoor_c': -14, 'heat_limit_c': 16, 'heat_flow_min_c': 25,
               'heat_flow_max_c': 45, 'heat_room_c': 20, 'heat_gain': 1},
}
CURVE_FIELDS = {'heat_norm_outdoor_c': 'design_outdoor_temperature_c', 'heat_limit_c': 'heating_limit_outdoor_temperature_c',
                'heat_flow_min_c': 'min_flow_temperature_c', 'heat_flow_max_c': 'max_flow_temperature_c',
                'heat_room_c': 'reference_room_temperature_c', 'heat_gain': 'room_target_correction_gain'}
CHANNELS = {ROOM_KEY: {'quantity': 'temperature', 'unit': 'degC'},
            OUTDOOR_KEY: {'quantity': 'temperature', 'unit': 'degC'},
            # EOS integrates power channels; HA states hold their value until the next change.
            # Values are sent every minute, so a five-minute gap ends the integration.
            HEAT_POWER_KEY: {'quantity': 'power', 'unit': 'W', 'integration_method': 'hold', 'max_gap_seconds': 300},
            # Delivered heat; negative while defrosting.
            HEAT_THERMAL_KEY: {'quantity': 'power', 'unit': 'W', 'integration_method': 'hold', 'max_gap_seconds': 300}}
# The channels per sensor flag of the wizard; room and outdoor temperature are required.
CHANNEL_SENSORS = {HEAT_POWER_KEY: 'power', HEAT_THERMAL_KEY: 'thermal'}
# An enabled zone needs an opaque model identifier; EOS neither loads nor evaluates it.
MODEL_REFERENCE = 'energiezentrale'


def rejected(reason, *fields):
    raise BackendError('EOS setup rejected', reason=reason, fields=fields)


def _resolve(schema, api):
    if '$ref' in schema:
        return api.get('components', {}).get('schemas', {}).get(schema['$ref'].rsplit('/', 1)[-1], {})
    return next((_resolve(row, api) for row in schema.get('anyOf', []) if row.get('type') != 'null'), schema)


def _child(schema, api, *path):
    for key in path:
        schema = _resolve(schema, api)
        schema = schema.get('properties', {}).get(key) if key != '*' else schema.get('additionalProperties')
        if not isinstance(schema, dict):
            return None
    return _resolve(schema, api)


def support(schema, api):
    """EOS presets if this EOS plans heat pumps in thermal zones, otherwise None."""
    heat_pump = _child(schema, api, 'devices', 'heat_sources', '*', 'heat_pump')
    zone = _child(schema, api, 'thermal', 'zones', '*')
    channels = _child(schema, api, 'measurement', 'channels', '*')
    if not heat_pump or not zone or not channels or 'mode' not in _resolve(_child(schema, api, 'thermal') or {}, api).get('properties', {}):
        return None
    preset = heat_pump.get('properties', {}).get('preset', {})
    names = next((row.get('enum') for row in [preset, *preset.get('anyOf', [])] if isinstance(row.get('enum'), list)), [])
    thermal = _resolve(_child(schema, api, 'thermal') or {}, api).get('properties', {})
    return {'presets': sorted(name for name in names if isinstance(name, str)),
            'pattern': [field for field, name in PATTERN.items() if name in thermal]}


def _number(value):
    return value if type(value) in (int, float) and isfinite(value) else None


def _numeric(value, low, high, field):
    if _number(value) is None or not low <= value <= high:
        rejected('out_of_range', field)
    return float(value)


def room_model(value, field='room_model'):
    """Building parameters for ``model_parameters``: four positive finite numbers or None."""
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() != set(ROOM_MODEL_FIELDS):
        rejected('invalid_type', field)
    return {name: _numeric(value[name], 1e-6, 1000, field) for name in ROOM_MODEL_FIELDS}


def current_room_model(zone):
    """The zone's building parameters in EOS, if they are of the type EOS plans with."""
    value = zone.get('model_parameters')
    if not isinstance(value, dict) or value.keys() != set(ROOM_MODEL_FIELDS):
        return None
    return value if all(_number(value[name]) is not None and value[name] > 0 for name in ROOM_MODEL_FIELDS) else None


def current_source(current):
    return ((current.get('devices') or {}).get('heat_sources') or {}).get(HEAT_SOURCE) or {}


def current_zone(current):
    return ((current.get('thermal') or {}).get('zones') or {}).get(HEAT_ZONE) or {}


def load(current, supported, sensors):
    """Draft and choices of the heat pump step; read-only."""
    source, zone = current_source(current), current_zone(current)
    heat_pump = source.get('heat_pump') or {}
    existing = bool(heat_pump.get('preset') or heat_pump.get('custom_profile'))
    first = next(iter(MODELS))
    curve = heat_pump.get('heating_curve')
    if isinstance(curve, dict) and all(_number(curve.get(name)) is not None for name in CURVE_FIELDS.values()):
        curve = {'heat_curve_type': 'manual', **{field: curve[name] for field, name in CURVE_FIELDS.items()}}
    else:
        curve = dict(CURVE_DEFAULTS['manual'])
    comfort = zone.get('comfort') or {}
    electrical = heat_pump.get('electrical') or {}
    standby = _number(electrical.get('standby_power_w')) if electrical.get('extras_are_outside_cop') else None
    thermal = current.get('thermal') or {}
    block = thermal.get('electric_power_block_seconds')
    polish = _number(thermal.get('pattern_polish_seconds'))
    draft = {
        'enabled': bool(supported and source.get('enabled') and zone.get('enabled')),
        'model': 'keep' if existing else first,
        'max_electric_w': _number(source.get('max_electric_power_w')) or MODELS[first].max_electric_kw * 1000,
        'min_electric_w': _number(source.get('min_electric_power_w')) or 0,
        'curve': curve,
        'comfort_min_c': _number(comfort.get('min_temperature_c')) or 20,
        'comfort_target_c': _number(comfort.get('target_temperature_c')) or 21,
        'comfort_max_c': _number(comfort.get('max_temperature_c')) or 23,
        # Without building parameters EOS 0.4.0rc4 does not plan the heat pump.
        'room_model': current_room_model(zone),
        'standby_w': standby if existing else MODELS[first].standby_w,
        # None keeps a block length the wizard does not offer (for example null in EOS).
        'block_s': block if type(block) is int and block in BLOCKS else None,
        'polish_s': polish if polish is not None and 0 <= polish <= POLISH_MAX_S else 0,
        **{field: _number(electrical.get(name)) if electrical.get('extras_are_outside_cop') else None
           for field, (name, _, _) in STARTUP.items()},
    }
    meta = {'supported': supported is not None, 'models': catalogue(),
            'presets': (supported or {}).get('presets', []), 'existing': existing,
            'curve_types': list(CURVE_TYPES), 'curve_defaults': CURVE_DEFAULTS, 'sensors': dict(sensors),
            'pattern': list((supported or {}).get('pattern', [])), 'blocks': list(BLOCKS), 'polish_max_s': POLISH_MAX_S}
    return draft, meta


def device(model, source, supported):
    """The ``heat_pump`` settings of the chosen model, without the heating curve."""
    heat_pump = {}
    if model in MODELS:
        heat_pump.update(preset=None, custom_profile=profile(model))
        if MODELS[model].standby_w is not None:
            # The datasheet standby input is measured with the compressor off, outside the
            # EN 14511 COP rating. EOS rejects a positive addition without this declaration.
            heat_pump['electrical'] = {'standby_power_w': float(MODELS[model].standby_w),
                                       'extras_are_outside_cop': True}
    elif isinstance(model, str) and model.startswith('eos:') and model[4:] in supported['presets']:
        heat_pump.update(preset=model[4:], custom_profile=None)
    elif model == 'keep' and ((source.get('heat_pump') or {}).get('preset') or (source.get('heat_pump') or {}).get('custom_profile')):
        heat_pump = {key: value for key, value in source['heat_pump'].items() if key != 'heating_curve'}
    else:
        rejected('invalid_type', 'heat_model')
    return heat_pump


def standby_power(value):
    """Standby input in W or None (then the model's datasheet value applies)."""
    return None if value is None else _numeric(value, 0, STANDBY_MAX_W, 'heat_standby_w')


def run_pattern(heat, supported):
    """``thermal`` settings of the run pattern this EOS knows; a block of None stays as configured."""
    block, polish = heat['block_s'], heat['polish_s']
    if block is not None and (type(block) is not int or block not in BLOCKS):
        rejected('out_of_range', 'heat_block_s')
    polish = _numeric(polish, 0, POLISH_MAX_S, 'heat_polish_s')
    values = {'block_s': block, 'polish_s': polish}
    return {PATTERN[field]: values[field] for field in supported.get('pattern', []) if values[field] is not None}


def startup(heat, current, sensors):
    """``electrical`` startup settings; without a heat meter positive values are refused and cleared."""
    values = {}
    for field, (name, high, error) in STARTUP.items():
        value = heat[field]
        if value is None:
            continue
        values[name] = _numeric(value, 0, high, error)
        if values[name] > 0 and not sensors.get('thermal'):
            rejected('heat_sensors_missing', 'heat_thermal_entity')
    if not sensors.get('thermal'):
        # A meter removed later: EOS would stop planning with startup costs left in place.
        configured = (current_source(current).get('heat_pump') or {}).get('electrical') or {}
        values.update({name: 0.0 for name, _, _ in STARTUP.values() if (_number(configured.get(name)) or 0) > 0})
    return values


def estimate_inputs(heat, current, supported, sensors):
    """Profile, heating curve, standby power and room target for the building estimate.

    Read-only; the draft need not be complete otherwise. Needs all three heat pump sensors.
    """
    if not isinstance(heat, dict) or not {'model', 'curve', 'comfort_target_c'} <= heat.keys():
        rejected('unknown_fields', 'heat')
    if supported is None:
        rejected('setup_unsupported', 'heat')
    if not all(sensors.get(name) for name in ('room', 'outdoor', 'power')):
        rejected('heat_sensors_missing', 'room_temperature_entity', 'outdoor_temperature_entity', 'heat_entity')
    heat_pump = device(heat['model'], current_source(current), supported)
    electrical = heat_pump.get('electrical') or {}
    standby = standby_power(heat.get('standby_w'))
    if standby is None and electrical.get('extras_are_outside_cop'):
        standby = _number(electrical.get('standby_power_w'))
    return {'profile': heat_pump.get('custom_profile'), 'curve': heating_curve(heat['curve'])['heating_curve'],
            'standby_w': standby, 'room_target_c': _numeric(heat['comfort_target_c'], 5, 30, 'comfort_target_c')}


def build(heat, current, supported, sensors):
    """Configuration patch of the heat pump step; empty when nothing is to be written."""
    if not isinstance(heat, dict) or heat.keys() != FIELDS or type(heat['enabled']) is not bool:
        rejected('unknown_fields', 'heat')
    source = current_source(current)
    if not heat['enabled']:
        # Switching off keeps the zone and the profile; EOS then no longer plans the heat pump.
        return {'devices': {'heat_sources': {HEAT_SOURCE: {'enabled': False}}}} if source.get('enabled') else {}
    if supported is None:
        rejected('setup_unsupported', 'heat')
    if not sensors.get('room') or not sensors.get('outdoor'):
        rejected('heat_sensors_missing', 'room_temperature_entity', 'outdoor_temperature_entity')
    high = _numeric(heat['max_electric_w'], 100, 50000, 'heat_max_electric_w')
    low = _numeric(heat['min_electric_w'], 0, high, 'heat_min_electric_w')
    comfort = [_numeric(heat[key], 5, 30, key) for key in ('comfort_min_c', 'comfort_target_c', 'comfort_max_c')]
    if not comfort[0] <= comfort[1] <= comfort[2]:
        rejected('out_of_range', 'comfort_target_c')
    heat_pump = device(heat['model'], source, supported)
    if heat['model'] == 'keep':
        # The configured device stays as EOS has it. EOS validates every heat_pump block of a
        # write on its own and needs exactly one of preset and profile, so the current one is sent again.
        heat_pump = {key: heat_pump[key] for key in ('preset', 'custom_profile') if heat_pump.get(key) is not None}
    standby = standby_power(heat['standby_w'])
    electrical = startup(heat, current, sensors)
    if standby is not None:
        electrical['standby_power_w'] = standby
    if electrical:
        # Standby and startup are outside the COP rating. EOS rejects positive additions
        # without this declaration and counts no heat at or below the standby input.
        heat_pump['electrical'] = {**(heat_pump.get('electrical') or {}), **electrical, 'extras_are_outside_cop': True}
    heat_pump['heating_curve'] = heating_curve(heat['curve'])['heating_curve']
    pattern = run_pattern(heat, supported)
    parameters = room_model(heat['room_model'])
    reference = current_zone(current).get('model_reference')
    if not isinstance(reference, str) or not reference.strip():
        reference = MODEL_REFERENCE
    return {
        'devices': {'heat_sources': {HEAT_SOURCE: {
            'device_id': HEAT_SOURCE, 'kind': 'heat_pump', 'enabled': True,
            'max_electric_power_w': high, 'min_electric_power_w': low,
            'electric_power_measurement_key': HEAT_POWER_KEY if sensors.get('power') else None,
            'thermal_power_measurement_key': HEAT_THERMAL_KEY if sensors.get('thermal') else None,
            'zone_ids': [HEAT_ZONE], 'heat_pump': heat_pump}}},
        'thermal': {'mode': 'shadow', **pattern, 'zones': {HEAT_ZONE: {
            'zone_id': HEAT_ZONE, 'enabled': True, 'model_reference': reference,
            'room_temperature_measurement_key': ROOM_KEY, 'outdoor_temperature_measurement_key': OUTDOOR_KEY,
            'comfort': dict(zip(('min_temperature_c', 'target_temperature_c', 'max_temperature_c'), comfort)),
            **({'model_parameters': parameters} if parameters else {})}}},
        'measurement': {'channels': {key: dict(value) for key, value in CHANNELS.items()
                                     if key not in CHANNEL_SENSORS or sensors.get(CHANNEL_SENSORS[key])}},
    }


def twin_config(current):
    """Heat pump and zone values the digital twin needs (``heating.twin``), read from the EOS setup.

    Returns ``{'reason': ...}`` when EOS does not plan the heat pump with the values the twin uses:
    an enabled heat source and zone, building parameters and a profile with COP points.
    """
    if not isinstance(current, dict):
        return {'reason': 'config_unavailable'}
    source, zone = current_source(current), current_zone(current)
    if not source.get('enabled') or not zone.get('enabled'):
        return {'reason': 'heat_pump_disabled'}
    heat_pump = source.get('heat_pump') or {}
    profile = heat_pump.get('custom_profile')
    if not isinstance(profile, dict) or not profile.get('cop_points'):
        # EOS presets and operating-point profiles carry no COP map the twin can read.
        return {'reason': 'profile_unsupported'}
    electrical = heat_pump.get('electrical') or {}
    comfort = zone.get('comfort') or {}
    return {'room_model': current_room_model(zone), 'curve': heat_pump.get('heating_curve'),
            'cop_points': profile.get('cop_points'),
            'comfort': [comfort.get(key) for key in ('min_temperature_c', 'target_temperature_c', 'max_temperature_c')],
            'max_electric_w': source.get('max_electric_power_w'),
            'standby_w': electrical.get('standby_power_w') if electrical.get('extras_are_outside_cop') else 0}


def switches_profile(patch, current):
    """Whether the write clears a setting of the configured heat pump: ``preset`` or
    ``custom_profile``, or the heat meter binding ``thermal_power_measurement_key``.

    ``PUT /v1/config`` drops null values (EOS ``merge_settings`` with ``exclude_none``). An old
    profile choice would stay next to the new one, and EOS refuses both together with HTTP 400;
    a binding to a meter no longer sent would leave EOS without a fresh heat measurement.
    """
    source = ((patch.get('devices') or {}).get('heat_sources') or {}).get(HEAT_SOURCE) or {}
    pump = source.get('heat_pump') or {}
    configured = current_source(current)
    existing = configured.get('heat_pump') or {}
    return (any(key in pump and pump[key] is None and existing.get(key) is not None for key in ('preset', 'custom_profile'))
            or ('thermal_power_measurement_key' in source and source['thermal_power_measurement_key'] is None
                and configured.get('thermal_power_measurement_key') is not None))


def whole_group(patch, current):
    """All heat sources with the patch applied, null values included, for a write of the whole group.

    A group set as a whole replaces its members (EOS ``_merge_settings``); this is how EOS
    clears the previous profile choice.
    """
    def apply(target, changes):
        for key, value in changes.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                apply(target[key], value)
            else:
                target[key] = deepcopy(value)
    group = deepcopy(((current.get('devices') or {}).get('heat_sources')) or {})
    apply(group, patch['devices']['heat_sources'])
    return group


def profile_label(value):
    """Short description of a custom profile for the review list instead of all map points."""
    if not isinstance(value, dict):
        return value
    model = MODELS.get(value.get('profile_id'))
    return model.label if model else 'custom_profile'
