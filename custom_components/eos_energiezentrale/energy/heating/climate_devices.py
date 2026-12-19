"""Climate devices (air-to-air heat pumps, split units) the Energiezentrale sets from the EOS heat plan.

A device is one Home Assistant ``climate`` entity with a room temperature sensor and optional
occupancy sensor. Its settings are validated here; the stored form keeps every key, so a newer or
older version never guesses a missing value. Defaults follow the rated heating power of the unit:
the plan lifts the set point from 40 % of it (reheating) and further from 70 % (boost). The rated
power is the electrical input at full load, like the planned electrical power of EOS it is measured
against; the heat plan is the fallback when EOS does not deliver that series.
"""
import re

from ..sdk.failures import BackendError
from ..sdk.states import ENTITY
from ..sdk.values import number

MAX_DEVICES = 8
# Shares of the rated power from which the plan lifts the set point by the reheat and boost gap.
REHEAT_SHARE = 0.4
BOOST_SHARE = 0.7
DEFAULTS = {
    'entity': '', 'room_entity': '', 'occupancy_entity': '',
    'nominal_w': 2000.0, 'reheat_w': None, 'boost_w': None,
    'gap_hold_k': 1.0, 'gap_reheat_k': 3.0, 'gap_boost_k': 4.0, 'sensor_offset_k': 0.0,
    'comfort_margin_k': 0.2, 'hold_c': 16.0, 'manual_c': 21.0, 'hvac_mode': 'heat', 'fan_high': '', 'fan_quiet': '',
    'plan_max_age_min': 15, 'manual_pause_min': 60, 'repeat_min': 0,
}
# Key, lower and upper bound of a numeric setting.
LIMITS = (('nominal_w', 300.0, 20000.0), ('gap_hold_k', 0.0, 6.0), ('gap_reheat_k', 0.0, 8.0),
          ('gap_boost_k', 0.0, 10.0), ('sensor_offset_k', -5.0, 8.0), ('comfort_margin_k', 0.0, 2.0), ('hold_c', 5.0, 30.0),
          ('manual_c', 5.0, 30.0), ('plan_max_age_min', 5, 120), ('manual_pause_min', 0, 720))
OCCUPANCY_DOMAINS = ('binary_sensor', 'input_boolean')
MODE_NAME = re.compile(r'[a-z_]{1,20}\Z')
FAN_HIGH_NAMES = ('high', 'max', 'strong', 'turbo', 'powerful')
FAN_QUIET_NAMES = ('quiet', 'silent', 'low', 'min', 'night')


def rejected(reason, *fields):
    raise BackendError('Climate device rejected', reason=reason, fields=fields)


def device_id(entity):
    """Stable identifier of a device: the object id of its climate entity."""
    return entity.split('.', 1)[1]


def levels(device):
    """``(reheat, boost)`` power in W of the plan share, from the settings or the rated power."""
    nominal = float(device['nominal_w'])
    reheat = device['reheat_w'] if device['reheat_w'] is not None else REHEAT_SHARE * nominal
    boost = device['boost_w'] if device['boost_w'] is not None else BOOST_SHARE * nominal
    return float(reheat), float(boost)


def _text(value, field, *, limit=40):
    if (not isinstance(value, str) or len(value) > limit or value != value.strip()
            or any(ord(char) < 32 for char in value)):
        rejected('invalid_type', field)
    return value


def _entity(value, field, domains):
    if not isinstance(value, str):
        rejected('invalid_type', field)
    if value and (not ENTITY.fullmatch(value) or value.split('.', 1)[0] not in domains):
        rejected('invalid_type', field)
    return value


def validate_device(row):
    """The normalised settings of one device; every rejection names its field and reason."""
    if not isinstance(row, dict) or row.keys() - DEFAULTS.keys():
        rejected('unknown_fields', 'devices')
    values = {**DEFAULTS, **row}
    values['entity'] = _entity(values['entity'], 'entity', ('climate',))
    values['room_entity'] = _entity(values['room_entity'], 'room_entity', ('sensor',))
    values['occupancy_entity'] = _entity(values['occupancy_entity'], 'occupancy_entity', OCCUPANCY_DOMAINS)
    if not values['entity']:
        rejected('invalid_type', 'entity')
    if not values['room_entity']:
        rejected('invalid_type', 'room_entity')
    for key, low, high in LIMITS:
        value = values[key]
        if type(value) is bool or number(value) is None or not low <= number(value) <= high:
            rejected('out_of_range', key)
        values[key] = int(value) if key.endswith('_min') else float(value)
    for key in ('reheat_w', 'boost_w'):
        value = values[key]
        if value is None:
            continue
        if type(value) is bool or number(value) is None or not 1 <= number(value) <= 20000:
            rejected('out_of_range', key)
        values[key] = float(value)
    reheat, boost = levels(values)
    if reheat > boost:
        rejected('out_of_range', 'reheat_w', 'boost_w')
    repeat = values['repeat_min']
    if type(repeat) is bool or not isinstance(repeat, int) or not (repeat == 0 or 5 <= repeat <= 240):
        rejected('out_of_range', 'repeat_min')
    if not isinstance(values['hvac_mode'], str) or not MODE_NAME.fullmatch(values['hvac_mode']):
        rejected('invalid_type', 'hvac_mode')
    values['fan_high'] = _text(values['fan_high'], 'fan_high')
    values['fan_quiet'] = _text(values['fan_quiet'], 'fan_quiet')
    return values


def validate_devices(rows):
    """Normalised list of devices; an entity may be used once."""
    if not isinstance(rows, list):
        rejected('invalid_type', 'devices')
    if len(rows) > MAX_DEVICES:
        rejected('too_many_devices', 'devices')
    devices = [validate_device(row) for row in rows]
    entities = [device['entity'] for device in devices]
    if len(set(entities)) != len(entities):
        rejected('duplicate_device', 'entity')
    return devices


def suggested_fans(modes):
    """``(high, quiet)`` fan mode names to start from; empty when the names give no clear choice."""
    lowered = {mode.casefold(): mode for mode in modes if isinstance(mode, str)}
    pick = lambda names: next((lowered[name] for name in names if name in lowered), '')
    return pick(FAN_HIGH_NAMES), pick(FAN_QUIET_NAMES)


def _names(value):
    return [item for item in value if isinstance(item, str)][:30] if isinstance(value, (list, tuple)) else []


def candidates(states, configured=()):
    """Climate entities with a heating mode, temperature sensors and occupancy sensors to choose from.

    Read-only; the panel offers them, nothing is configured by looking at them. An unavailable
    entity reports no modes and is therefore not offered.
    """
    result = {'climate': [], 'temperature': [], 'occupancy': []}
    taken = set(configured)
    for entity in sorted(states):
        row = states[entity] if isinstance(states[entity], dict) else {}
        attributes = row.get('attributes') if isinstance(row.get('attributes'), dict) else {}
        domain, name = entity.split('.', 1)[0], attributes.get('friendly_name')
        name = name if isinstance(name, str) else entity
        if domain == 'climate':
            modes = _names(attributes.get('hvac_modes'))
            if 'heat' not in modes:
                continue
            fans = _names(attributes.get('fan_modes'))
            high, quiet = suggested_fans(fans)
            features = attributes.get('supported_features')
            result['climate'].append({
                'entity': entity, 'name': name, 'state': row.get('state'), 'hvac_modes': modes, 'fan_modes': fans,
                'minimum_c': number(attributes.get('min_temp')), 'maximum_c': number(attributes.get('max_temp')),
                'step': number(attributes.get('target_temp_step')), 'assumed_state': attributes.get('assumed_state') is True,
                'setpoint': not isinstance(features, int) or bool(features & 1),
                'suggested_fan_high': high, 'suggested_fan_quiet': quiet, 'configured': entity in taken})
        elif domain == 'sensor' and attributes.get('device_class') == 'temperature':
            result['temperature'].append({'entity': entity, 'name': name, 'unit': attributes.get('unit_of_measurement')})
        elif (domain == 'binary_sensor' and attributes.get('device_class') in ('occupancy', 'presence', 'motion')) \
                or domain == 'input_boolean':
            result['occupancy'].append({'entity': entity, 'name': name})
    return {key: value[:200] for key, value in result.items()}
