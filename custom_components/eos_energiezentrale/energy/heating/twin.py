"""Digital twin of the heat pump, the heated building and the hot water cylinder.

The twin runs the heat pump twice on the same weather and the same hot water use:

- ``normal``: the heat pump follows its own heating curve and holds the comfort target of the
  zone; the cylinder is charged when it falls below its set point minus the hysteresis;
- ``optimized``: the same heat pump follows the SG-Ready state of the Energiezentrale. State 4
  raises the room target by ``sg_twin_raise_k`` (at most to the comfort maximum) and the hot
  water set point to ``sg_twin_dhw_raise_c``; state 1 stops the compressor, but holds the room
  ``ROOM_MARGIN_K`` above its comfort minimum and the hot water at ``sg_dhw_min_c``; state 2 is
  normal operation.

The building is the RC2 model EOS plans with (``room_model``): room and building mass, outdoor
temperature and heat as inputs. In every step the heat pump delivers the heat that brings the room
to its target at the end of the step, at most what the compressor can deliver at the flow
temperature of its heating curve, and nothing above the heating limit. Its electrical input is the
heat divided by the COP of the heat pump profile at that flow temperature.

Hot water: the cylinder is one mixed volume (``sg_twin_dhw_volume_l``) with a standing loss per
kelvin above 20 °C. Its draws are estimated from the measured cylinder temperature and the heat
the real heat pump charged while it reported hot water; both twins draw the same energy. While the
cylinder charges, the heat pump does not heat the zone (hot water priority). Without a cylinder
volume or temperature the measured hot water input is taken unchanged into both twins.

External block request (``sg_block_request_entity``, for example a stove controller that used to
drive the utility block input): it blocked the heat pump before the Energiezentrale too, so it
blocks both twins. With ``sg_twin_block_is_heat`` the request also marks heat from another source
in the cylinder (a stove with a water jacket): while it is active, a rise of the measured cylinder
beyond the heat pump's charge is that heat and goes into both twins' cylinders, instead of being
carried as a negative draw. The stove also heats the rooms, so the twin does not calibrate meanwhile.

Calibration: the twin's building is a model. While the real heat pump runs normally (SG-Ready off
or in shadow operation) the measured heating input above standby is compared with the normal
twin's; their ratio over about a week (``CALIBRATION_H``) scales the heating input of both twins.
Without enough normal operation the factor is 1 and the result is flagged as uncalibrated.

Every change of the twin's status is logged once (``Heat pump twin: status=...``); a model error
is logged as a warning and the step is left out.

Pure Python; nothing here talks to EOS, Home Assistant or a device.
"""
import logging
from math import exp, isfinite

from ..sdk.values import number
from .room_model import NAMES as ROOM_FIELDS, cop, line, transition
from .sg_ready import BLOCK, NORMAL, RAISE, limit

_LOGGER = logging.getLogger(__name__)

# Options of the twin, their bounds and defaults; validated with the SG-Ready options.
LIMITS = (('sg_twin_raise_k', 0.0, 3.0), ('sg_twin_dhw_volume_l', 0, 2000), ('sg_twin_dhw_target_c', 30.0, 65.0),
          ('sg_twin_dhw_hysteresis_k', 1.0, 15.0), ('sg_twin_dhw_raise_c', 30.0, 75.0),
          ('sg_twin_dhw_loss_w_k', 0.0, 10.0))
DEFAULTS = {'sg_twin_raise_k': 1.0, 'sg_twin_dhw_volume_l': 200, 'sg_twin_dhw_target_c': 50.0,
            'sg_twin_dhw_hysteresis_k': 5.0, 'sg_twin_dhw_raise_c': 55.0, 'sg_twin_dhw_loss_w_k': 1.5,
            'sg_twin_block_is_heat': False}
VARIANTS = ('normal', 'optimized')
# Water: 4.186 kJ/(kg·K), one litre per kilogram.
KWH_PER_LITRE_K = 4.186 / 3600
CYLINDER_ROOM_C = 20.0
# The condenser is this much warmer than the cylinder while charging.
CONDENSER_K = 5.0
# Share of the maximum electrical input while charging hot water, until one charge was measured.
DHW_SHARE = 0.5
DHW_LEARN_H = 1.0
CALIBRATION_H = 168.0
# Calibrated once the normal twin heated this much over the calibration window.
CALIBRATION_MIN_KWH = 5.0
FACTOR_RANGE = (0.5, 2.0)
# A block holds the room this far above its comfort minimum (like ``sg_ready.ROOM_MARGIN_K``).
ROOM_MARGIN_K = 0.3
# A negative draw balance (more measured heat than the temperature shows) is carried at most this far.
MAX_CREDIT_K = 10.0
MAX_STEP_S = 3600


def _finite(value, low=None, high=None):
    value = number(value)
    if value is None or not isfinite(value) or (low is not None and value < low) or (high is not None and value > high):
        return None
    return float(value)


def checked_config(value):
    """Heat pump and zone values of the EOS setup for the twin, or ``{'reason': ...}``.

    ``value`` comes from ``eos.heat_setup.twin_config``; only complete, plausible values are used.
    """
    if not isinstance(value, dict):
        return {'reason': 'config_unavailable'}
    if isinstance(value.get('reason'), str):
        return {'reason': value['reason']}
    model = value.get('room_model')
    if not isinstance(model, dict) or any(_finite(model.get(name), 1e-6, 1000) is None for name in ROOM_FIELDS):
        return {'reason': 'room_model_missing'}
    curve = value.get('curve')
    names = ('design_outdoor_temperature_c', 'heating_limit_outdoor_temperature_c', 'min_flow_temperature_c',
             'max_flow_temperature_c', 'reference_room_temperature_c', 'room_target_correction_gain')
    if (not isinstance(curve, dict) or any(_finite(curve.get(name)) is None for name in names)
            or curve['design_outdoor_temperature_c'] >= curve['heating_limit_outdoor_temperature_c']):
        return {'reason': 'curve_missing'}
    points = []
    for point in value.get('cop_points') or ():
        values = [_finite(point.get(key)) if isinstance(point, dict) else None
                  for key in ('outdoor_temperature_c', 'delivery_temperature_c', 'cop')]
        if None in values or values[2] <= 0:
            return {'reason': 'profile_unsupported'}
        points.append(dict(zip(('outdoor_temperature_c', 'delivery_temperature_c', 'cop'), values)))
    if not points:
        return {'reason': 'profile_unsupported'}
    comfort = [_finite(item, 5, 30) for item in value.get('comfort') or ()]
    if len(comfort) != 3 or None in comfort or not comfort[0] <= comfort[1] <= comfort[2]:
        return {'reason': 'comfort_missing'}
    maximum = _finite(value.get('max_electric_w'), 100, 50000)
    if maximum is None:
        return {'reason': 'power_missing'}
    standby = _finite(value.get('standby_w'), 0, 500) or 0.
    return {'room_model': {name: float(model[name]) for name in ROOM_FIELDS},
            'curve': {name: float(curve[name]) for name in names}, 'cop_points': points,
            'comfort': comfort, 'max_electric_w': maximum, 'standby_w': standby}


def block_is_heat(options):
    return isinstance(options, dict) and options.get('sg_twin_block_is_heat') is True


def option(options, key):
    value = options.get(key, DEFAULTS[key]) if isinstance(options, dict) else DEFAULTS[key]
    value = number(value)
    return float(DEFAULTS[key]) if value is None or isinstance(value, bool) else float(value)


def validate_twin_options(options):
    for key, low, high in LIMITS:
        value = options.get(key, DEFAULTS[key])
        if type(value) is bool or number(value) is None or not low <= number(value) <= high:
            raise ValueError(f'Invalid heat pump twin option: {key}')
    if type(options.get('sg_twin_block_is_heat', False)) is not bool:
        raise ValueError('Invalid heat pump twin option: sg_twin_block_is_heat')
    if option(options, 'sg_twin_dhw_raise_c') < option(options, 'sg_twin_dhw_target_c'):
        raise ValueError('Raised hot water set point is below the normal set point')


class HeatTwin:
    """Both twins and the calibration; ``state()`` is JSON compatible."""

    def __init__(self, state=None):
        state = state if isinstance(state, dict) else {}
        self.variants = {}
        for name in VARIANTS:
            item = state.get(name) if isinstance(state.get(name), dict) else {}
            self.variants[name] = {key: _finite(item.get(key), -50, 120) for key in ('room_c', 'mass_c', 'dhw_c')}
            self.variants[name]['charging'] = item.get('charging') is True
            self.variants[name]['power_w'] = _finite(item.get('power_w'), 0)
        draw = state.get('draw') if isinstance(state.get('draw'), dict) else {}
        self.draw = {'last_c': _finite(draw.get('last_c'), -50, 120), 'balance_kwh': _finite(draw.get('balance_kwh')) or 0.}
        calibration = state.get('calibration') if isinstance(state.get('calibration'), dict) else {}
        self.calibration = {key: _finite(calibration.get(key), 0) or 0. for key in ('measured_kwh', 'twin_kwh')}
        self.dhw_charge_w = _finite(state.get('dhw_charge_w'), 0, 50000)
        self.reason = state.get('reason') if isinstance(state.get('reason'), str) else 'not_started'
        self.signature = state.get('signature') if isinstance(state.get('signature'), str) else None
        self._transitions = {}

    def state(self):
        return {**{name: dict(value) for name, value in self.variants.items()}, 'draw': dict(self.draw),
                'calibration': dict(self.calibration), 'dhw_charge_w': self.dhw_charge_w, 'reason': self.reason,
                'signature': self.signature}

    def factor(self):
        """Calibration factor of the heating input, or None while uncalibrated."""
        if self.calibration['twin_kwh'] < CALIBRATION_MIN_KWH:
            return None
        return min(FACTOR_RANGE[1], max(FACTOR_RANGE[0], self.calibration['measured_kwh'] / self.calibration['twin_kwh']))

    def view(self):
        """Current state of both twins for the heat pump page."""
        factor = self.factor()
        return {'status': 'ready' if self.reason == 'ready' else 'unavailable', 'reason': self.reason,
                'calibrated': factor is not None, 'factor': factor,
                'calibration_kwh': self.calibration['twin_kwh'],
                **{name: {key: value[key] for key in ('room_c', 'dhw_c', 'power_w', 'charging')}
                   for name, value in self.variants.items()}}

    def status(self, reason):
        if reason != self.reason:
            _LOGGER.info('Heat pump twin: status=%s', reason)
            self.reason = reason

    def failed(self, error):
        """A step that raised: logged once per error type, the step is left out."""
        if self.reason != 'model_error':
            _LOGGER.warning('Heat pump twin: status=model_error error=%s', type(error).__name__)
            self.reason = 'model_error'

    def _transition(self, params, seconds):
        key = (params, round(seconds))
        matrix = self._transitions.get(key)
        if matrix is None:
            if len(self._transitions) > 64:
                self._transitions.clear()
            matrix = self._transitions[key] = transition(params, round(seconds))
        return matrix

    def _reset(self, config, options, dhw_c):
        target = config['comfort'][1]
        start = dhw_c if dhw_c is not None else option(options, 'sg_twin_dhw_target_c')
        for value in self.variants.values():
            value.update(room_c=target, mass_c=target, dhw_c=start, charging=False, power_w=None)
        self.draw = {'last_c': None, 'balance_kwh': 0.}

    def step(self, config, options, inputs, seconds):
        """Advance both twins by ``seconds``; returns their electrical input in W, or None.

        ``inputs``: ``outdoor_c``, ``heat_w`` (measured electrical input of the heat pump),
        ``dhw_active`` (True/False/None), ``dhw_c`` (cylinder temperature or None), ``sg_mode``,
        ``sg_state`` (the state the optimized twin follows) and ``external_block`` (the external
        block request is active).
        """
        config = checked_config(config)
        mode = inputs.get('sg_mode')
        reason = (config.get('reason') if 'reason' in config else 'sg_off' if mode not in ('shadow', 'control')
                  else 'outdoor_unknown' if _finite(inputs.get('outdoor_c'), -60, 60) is None
                  else 'heat_unknown' if _finite(inputs.get('heat_w'), 0) is None
                  else 'interval_invalid' if not 0 < seconds <= MAX_STEP_S else None)
        if reason is not None:
            self.status(reason)
            return None
        outdoor, measured = float(inputs['outdoor_c']), float(inputs['heat_w'])
        dhw_c = _finite(inputs.get('dhw_c'), 0, 100)
        signature = repr((config['room_model'], config['comfort'], config['curve']))
        if (signature != self.signature
                or any(value[key] is None for value in self.variants.values() for key in ('room_c', 'mass_c'))):
            self._reset(config, options, dhw_c)
            self.signature = signature
        for value in self.variants.values():
            if value['dhw_c'] is None and dhw_c is not None:
                value['dhw_c'] = dhw_c
        self.status('ready')
        hours = seconds / 3600
        active = inputs.get('dhw_active')
        measured_dhw = measured if active is True else 0.
        standby = config['standby_w']
        points = config['cop_points']
        tank = option(options, 'sg_twin_dhw_volume_l') > 0 and dhw_c is not None and all(
            value['dhw_c'] is not None for value in self.variants.values())
        external = inputs.get('external_block') is True
        draw_kwh, external_kwh = (self._draws(config, options, outdoor, measured_dhw, dhw_c, hours,
                                              external and block_is_heat(options)) if tank else (0., 0.))
        if active is True and measured_dhw > standby + 100:
            weight = hours / (hours + DHW_LEARN_H)
            self.dhw_charge_w = measured_dhw if self.dhw_charge_w is None else (
                self.dhw_charge_w + (measured_dhw - self.dhw_charge_w) * weight)
        factor = self.factor()
        # The external request blocked the heat pump without the Energiezentrale as well.
        states = {'normal': BLOCK if external else NORMAL,
                  'optimized': inputs.get('sg_state') if inputs.get('sg_state') in (BLOCK, NORMAL, RAISE) else NORMAL}
        result = {'measured_w': measured, 'factor': factor, 'tank': tank}
        for name in VARIANTS:
            space_w, dhw_w, dhw_share = self._variant(name, states[name], config, options, outdoor, measured_dhw,
                                                      draw_kwh, external_kwh, tank, seconds)
            scaled = space_w * (factor or 1.)
            power = scaled + standby + dhw_w
            self.variants[name]['power_w'] = power
            result[name + '_w'] = power
            result[name + '_dhw_w'] = dhw_w
            result[name + '_room_c'] = self.variants[name]['room_c']
            result[name + '_dhw_c'] = self.variants[name]['dhw_c'] if tank else None
            if name == 'normal':
                result['normal_space_w'] = space_w
        if mode != 'control' and not external:
            decay = exp(-hours / CALIBRATION_H)
            measured_space = max(0., measured - measured_dhw - standby)
            self.calibration['measured_kwh'] = self.calibration['measured_kwh'] * decay + measured_space * hours / 1000
            self.calibration['twin_kwh'] = self.calibration['twin_kwh'] * decay + result['normal_space_w'] * hours / 1000
        result['calibrated'] = factor is not None
        return result

    def _draws(self, config, options, outdoor, measured_dhw, dhw_c, hours, external=False):
        """Hot water drawn and heat from another source in this step [kWh], from the measured
        cylinder and the heat pump's charge; ``external``: another source may heat the cylinder."""
        capacity = option(options, 'sg_twin_dhw_volume_l') * KWH_PER_LITRE_K
        loss = option(options, 'sg_twin_dhw_loss_w_k') * max(0., dhw_c - CYLINDER_ROOM_C) * hours / 1000
        charged = max(0., measured_dhw - config['standby_w']) * hours / 1000 * cop(
            config['cop_points'], outdoor, dhw_c + CONDENSER_K)
        last = self.draw['last_c']
        self.draw['last_c'] = dhw_c
        if last is None:
            return 0., 0.
        balance = self.draw['balance_kwh'] + capacity * (last - dhw_c) + charged - loss
        supplied = 0.
        if external and balance < 0:
            # The rise the heat pump did not deliver came from the other source.
            supplied, balance = -balance, 0.
        drawn = max(0., balance)
        self.draw['balance_kwh'] = max(-capacity * MAX_CREDIT_K, balance - drawn)
        return drawn, supplied

    def _variant(self, name, state, config, options, outdoor, measured_dhw, draw_kwh, external_kwh, tank, seconds):
        """One step of one twin: (heating input before calibration, hot water input, hot water share)."""
        value = self.variants[name]
        hours = seconds / 3600
        low, target, high = config['comfort']
        points = config['cop_points']
        dhw_w, share = 0., 0.
        if tank:
            dhw_w, share = self._cylinder(value, state, config, options, outdoor, draw_kwh - external_kwh, hours)
        elif measured_dhw > 0:
            # Without a cylinder model both twins charge hot water as measured.
            dhw_w, share = measured_dhw, 1.
        # A block heats only to hold the room at its protection limit above the comfort minimum.
        room = (min(high, target + option(options, 'sg_twin_raise_k')) if state == RAISE
                else min(target, low + ROOM_MARGIN_K) if state == BLOCK else target)
        curve = config['curve']
        flow = line(curve, outdoor, room)
        params = tuple(config['room_model'][key] for key in ROOM_FIELDS)
        matrix = self._transition(params, seconds)
        free = matrix[0][0] * value['room_c'] + matrix[0][1] * value['mass_c'] + matrix[0][3] * outdoor
        heat = 0.
        if outdoor < curve['heating_limit_outdoor_temperature_c'] and matrix[0][2] > 0:
            capacity = config['max_electric_w'] * cop(points, outdoor, flow) * (1 - share)
            heat = min(capacity, max(0., (room - free) / matrix[0][2]))
        room_c = free + matrix[0][2] * heat
        value['mass_c'] = (matrix[1][0] * value['room_c'] + matrix[1][1] * value['mass_c']
                           + matrix[1][2] * heat + matrix[1][3] * outdoor)
        value['room_c'] = room_c
        return heat / cop(points, outdoor, flow) if heat > 0 else 0., dhw_w, share

    def _cylinder(self, value, state, config, options, outdoor, draw_kwh, hours):
        """Charge and draw of the twin's cylinder: (electrical input in W, share of the step)."""
        capacity = option(options, 'sg_twin_dhw_volume_l') * KWH_PER_LITRE_K
        temperature = value['dhw_c']
        minimum = limit(options, 'sg_dhw_min_c')
        setpoint = option(options, 'sg_twin_dhw_raise_c') if state == RAISE else option(options, 'sg_twin_dhw_target_c')
        loss = option(options, 'sg_twin_dhw_loss_w_k') * max(0., temperature - CYLINDER_ROOM_C) * hours / 1000
        blocked = state == BLOCK and temperature >= minimum
        if blocked or temperature >= setpoint:
            value['charging'] = False
        elif temperature < setpoint - option(options, 'sg_twin_dhw_hysteresis_k'):
            value['charging'] = True
        electric, share, heat = 0., 0., 0.
        if value['charging']:
            electric = self.dhw_charge_w or config['max_electric_w'] * DHW_SHARE
            rate = electric * cop(config['cop_points'], outdoor, temperature + CONDENSER_K) / 1000
            needed = max(0., capacity * (setpoint - temperature) + draw_kwh + loss)
            share = min(1., needed / (rate * hours)) if rate > 0 and hours > 0 else 0.
            heat = rate * hours * share
            if share < 1:
                value['charging'] = False
        value['dhw_c'] = min(95., max(5., temperature + (heat - draw_kwh - loss) / capacity))
        return electric * share, share
