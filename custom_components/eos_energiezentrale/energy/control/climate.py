"""Control area "heat": climate devices follow the EOS heat plan (off, trial operation, on).

Every device is a ``climate`` entity of Home Assistant (a brand device or an infrared unit). The
set point comes from the plan heat, the user's room sensor and the device's habits
(``heating.climate_rules``). The area has three modes, kept in its own file ``climate.json`` so
that the control scope of the other areas stays as older versions read it:

- ``off``: nothing is calculated for the devices, nothing is written;
- ``shadow`` (trial operation): the wanted set point is calculated and shown, nothing is written;
- ``on``: the set point, the fan and, for planned heat, the heating mode are written.

A change of the device that did not come from this integration (another Home Assistant context
and not the value just commanded) is a hand change: control pauses for that device. Without a
usable plan the manual set point holds; the device is never switched off for lack of a plan. A
command is confirmed by the entity's own state on the following cycles and sent again when the
entity does not show it; an infrared unit has no feedback and may repeat its last command at a
set interval. Nothing here blocks: a cycle reads the entities once and calls at most three
services per device.
"""
from datetime import timedelta
import json
import logging
from pathlib import Path

from ..adapters.storage import save_json
from ..heating.climate_devices import DEFAULTS, LIMITS, candidates, device_id, validate_devices
from ..heating.climate_rules import (
    DOWN_STEP_S, Previous, current_plan, decide, limits_of, wanted_fan,
)
from ..sdk.failures import BackendError
from ..sdk.measurements import TEMPERATURE_MAX_AGE_S
from ..sdk.states import reading
from ..sdk.values import number

_LOGGER = logging.getLogger(__name__)

MODES = ('off', 'shadow', 'on')
LIMIT_NOMINAL = next(row[1:] for row in LIMITS if row[0] == 'nominal_w')
FILE = 'climate.json'
VERSION = 1
# After a start the device set points wait for the first EOS plan this long; then the manual set point holds.
STARTUP_GRACE_S = 180
# A device's set point is written at most this often.
COMMAND_GAP_S = 120
# A command the entity does not show after this is unconfirmed; it is sent again.
CONFIRM_S = 60
RETRIES = 3
RETRY_LONG_S = 600
CONTEXT_KEEP_S = 600
TOLERANCE_K = 0.05
# Without a plan end a hand change pauses for one plan block.
DEFAULT_PAUSE_MIN = 15
PRESENCE_ON = ('on', 'true', 'home', 'detected')
PRESENCE_OFF = ('off', 'false', 'not_home', 'clear')


def names(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, tuple)) else []


class Storage:
    """The mode and the devices of the area; a damaged file turns the area off but is never overwritten silently."""

    def __init__(self, directory):
        self.path = Path(directory) / FILE

    def load(self):
        """``(mode, devices, error)``; ``error`` is a fixed code when the file cannot be used."""
        if not self.path.exists():
            return 'off', [], None
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or data.keys() != {'version', 'mode', 'devices'}
                    or data['version'] != VERSION or data['mode'] not in MODES):
                raise ValueError('Invalid climate settings')
            return data['mode'], validate_devices(data['devices']), None
        except (OSError, ValueError):
            return 'off', [], 'storage_invalid'

    def save(self, mode, devices):
        save_json(self.path, {'version': VERSION, 'mode': mode, 'devices': devices})


class Runtime:
    """What one device has seen and been told since the start; not persisted."""

    def __init__(self):
        self.previous = None
        self.command = None
        self.observed = None
        self.contexts = {}
        self.pause_until = None
        self.attempts = 0
        self.attempt_clock = None
        self.wanted_key = None
        self.failure = None
        self.logged = None


class ClimateControl:
    def __init__(self, directory, ha):
        self.ha = ha
        self.storage = Storage(directory)
        self.mode, self.devices, self.storage_error = self.storage.load()
        self.runtime = {}
        self.started = None
        self.occupied = None
        self.unreadable = False
        self.view = self.build_view([])
        if self.storage_error:
            _LOGGER.warning('Climate settings unusable (climate_storage_invalid); the heat area stays off')

    # Settings ------------------------------------------------------------------------------------
    def set_mode(self, mode):
        if mode not in MODES:
            raise BackendError('Invalid heat control mode', reason='invalid_mode', fields=('mode',))
        if mode == self.mode:
            return False
        self.storage.save(mode, self.devices)
        self.mode = mode
        self.storage_error = None
        # Nothing decided in another mode applies to the next one.
        self.runtime.clear()
        return True

    def set_devices(self, rows):
        devices = validate_devices(rows)
        self.storage.save(self.mode, devices)
        self.devices = devices
        self.storage_error = None
        keep = {device['entity'] for device in devices}
        self.runtime = {key: value for key, value in self.runtime.items() if key in keep}

    def entities(self):
        return sorted({entity for device in self.devices for entity in
                       (device['entity'], device['room_entity'], device['occupancy_entity']) if entity})

    def load_view(self, states, options, nominal_w=None):
        """Settings, choices and defaults for the panel; read-only.

        ``nominal_w`` is the maximum electrical input of the EOS heat source, when it can be read: the
        rated power a new device starts from. Without it the built-in default stands.
        """
        found = candidates(states, [device['entity'] for device in self.devices])
        nominal = number(nominal_w)
        known = nominal is not None and LIMIT_NOMINAL[0] <= nominal <= LIMIT_NOMINAL[1]
        return {'mode': self.mode, 'devices': [dict(device) for device in self.devices], 'candidates': found,
                'defaults': {'room_entity': options.get('room_temperature_entity') or '',
                             'device': {**DEFAULTS, 'nominal_w': float(nominal) if known else DEFAULTS['nominal_w']},
                             'nominal_source': 'eos' if known else 'default'},
                'storage_error': self.storage_error is not None}

    # Cycle ---------------------------------------------------------------------------------------
    def step(self, now, clock, thermal, thermal_at, planning):
        """One control cycle: the view of every device; writes only in mode ``on``."""
        if self.started is None:
            self.started = clock
        self.occupied = None
        if not self.devices:
            self.view = self.build_view([], planning)
            return self.view
        try:
            rows = self.ha.read(self.entities() if self.mode != 'off' else self.occupancy_entities())
        except Exception as error:
            if not self.unreadable:
                # Once per outage, not every cycle.
                _LOGGER.warning('Climate devices not readable (climate_read_failed): exception=%s', type(error).__name__)
            self.unreadable = True
            self.view = self.build_view([] if self.mode == 'off' else [
                {'id': device_id(device['entity']), 'entity': device['entity'], 'status': 'unreadable'}
                for device in self.devices], planning)
            return self.view
        if self.unreadable:
            _LOGGER.info('Climate devices readable again (climate_read_failed resolved)')
            self.unreadable = False
        if self.mode == 'off':
            self.occupied = self.any_occupied([self.occupancy(rows, device['occupancy_entity']) for device in self.devices])
            self.view = self.build_view([], planning)
            return self.view
        total = sum(device['nominal_w'] for device in self.devices)
        ready = thermal_at is not None or clock - self.started >= STARTUP_GRACE_S
        views, occupied = [], []
        for device in self.devices:
            runtime = self.runtime.setdefault(device['entity'], Runtime())
            view, seen = self.device_step(device, runtime, rows, now, clock, thermal, thermal_at, ready,
                                          device['nominal_w'] / total)
            views.append(view)
            occupied.append(seen)
            self.log_change(device, runtime, view)
        self.occupied = self.any_occupied(occupied)
        self.view = self.build_view(views, planning)
        return self.view

    @staticmethod
    def any_occupied(values):
        """True if any sensor reports presence, False if all known ones report absence, None if none is known."""
        known = [value for value in values if value is not None]
        return any(known) if known else None

    def occupancy_entities(self):
        return sorted({device['occupancy_entity'] for device in self.devices if device['occupancy_entity']})

    def build_view(self, devices, planning=True):
        return {'mode': self.mode, 'devices': devices, 'planning': planning, 'storage_error': self.storage_error is not None,
                'occupied': self.occupied, 'configured': [device_id(device['entity']) for device in self.devices]}

    def log_change(self, device, runtime, view):
        signature = (view['status'], (view.get('wanted') or {}).get('reason'))
        if runtime.logged != signature:
            runtime.logged = signature
            level = logging.WARNING if view['status'] in ('failed', 'unconfirmed', 'unsupported', 'unreadable') else logging.INFO
            _LOGGER.log(level, 'Climate device decision: device=%s mode=%s status=%s reason=%s', device_id(device['entity']),
                        self.mode, view['status'], signature[1])

    @staticmethod
    def occupancy(rows, entity):
        if not entity:
            return None
        state = (rows.get(entity) or {}).get('state')
        state = state.casefold() if isinstance(state, str) else None
        return True if state in PRESENCE_ON else False if state in PRESENCE_OFF else None

    def device_step(self, device, runtime, rows, now, clock, thermal, thermal_at, ready, share):
        identity = device_id(device['entity'])
        row = rows.get(device['entity']) or {}
        attributes = row.get('attributes') if isinstance(row.get('attributes'), dict) else {}
        state = row.get('state')
        name = attributes.get('friendly_name') if isinstance(attributes.get('friendly_name'), str) else None
        occupied = self.occupancy(rows, device['occupancy_entity'])
        view = {'id': identity, 'entity': device['entity'], 'name': name, 'status': 'unavailable', 'wanted': None,
                'applied': None, 'plan_w': None, 'plan_basis': None, 'protecting': False, 'room_c': None, 'target_c': None,
                'min_c': None, 'occupied': occupied,
                'paused_until': None, 'warnings': [], 'state': None, 'fan_mode': None, 'setpoint_c': None}
        if not isinstance(state, str) or state in ('unavailable', 'unknown'):
            # A reappearing entity is not a hand change.
            runtime.observed = None
            return view, occupied
        modes, fans = names(attributes.get('hvac_modes')), names(attributes.get('fan_modes'))
        values = (state, number(attributes.get('temperature')),
                  attributes.get('fan_mode') if isinstance(attributes.get('fan_mode'), str) else None)
        view.update(state=state, setpoint_c=values[1], fan_mode=values[2])
        limits = limits_of(attributes)
        room = reading(rows, device['room_entity'], now, 'temperature', TEMPERATURE_MAX_AGE_S)
        age = (now - thermal_at).total_seconds() if thermal_at is not None else None
        plan = (current_plan(thermal, now, share) if age is not None and 0 <= age <= device['plan_max_age_min'] * 60
                else None)
        decision = decide(device, limits, plan, room, runtime.previous, now)
        fan, warning = wanted_fan(device, fans, occupied)
        if warning:
            view['warnings'].append(warning)
        features = attributes.get('supported_features')
        blocked = ('hvac_mode_unavailable' if device['hvac_mode'] not in modes
                   else 'setpoint_unsupported' if isinstance(features, int) and not features & 1 else None)
        if blocked:
            view['warnings'].append(blocked)
        hvac = device['hvac_mode'] if decision.heat else None
        wanted = {'setpoint_c': decision.setpoint_c, 'fan_mode': fan, 'hvac_mode': hvac, 'kind': decision.kind,
                  'reason': decision.reason}
        view.update(wanted=wanted, plan_w=None if plan is None else round(plan.power_w),
                    plan_basis=None if plan is None else plan.basis, protecting=decision.protect,
                    room_c=None if room is None else round(room, 2), target_c=None if plan is None else plan.target_c,
                    min_c=None if plan is None else plan.min_c)
        runtime.previous = self.remember(runtime.previous, decision, now)
        if self.mode == 'shadow':
            view['status'] = 'shadow'
            return view, occupied
        foreign = self.foreign_change(runtime, values, row.get('context_id'))
        runtime.observed = values
        if foreign:
            self.pause(device, runtime, plan, now)
        if runtime.pause_until is not None and now >= runtime.pause_until:
            runtime.pause_until = None
            runtime.attempts, runtime.wanted_key = 0, None
        if runtime.pause_until is not None:
            view.update(status='manual', paused_until=runtime.pause_until.isoformat())
            return view, occupied
        if blocked:
            view['status'] = 'unsupported'
        elif not ready:
            view['status'] = 'starting'
        elif state not in ('off', device['hvac_mode']):
            view['status'] = 'other_mode'
        elif state == 'off' and not decision.heat:
            view['status'] = 'idle_off'
        else:
            self.drive(device, runtime, view, wanted, values, now, clock)
        return view, occupied

    @staticmethod
    def remember(previous, decision, now):
        """The decision as the next cycle's ``previous``; the time counts from the last change of the set point."""
        changed = previous is None or previous.setpoint_c != decision.setpoint_c
        return Previous(decision.setpoint_c, decision.kind, now if changed else previous.changed_at, decision.protect)

    @staticmethod
    def same(key, value, expected):
        """Whether a shown value is the commanded one; the set point within the entity's resolution."""
        if key == 'setpoint':
            return value is not None and abs(value - expected) <= TOLERANCE_K
        return value == expected

    def foreign_change(self, runtime, values, context):
        """A change of mode, set point or fan the integration did not cause."""
        if runtime.observed is None or values == runtime.observed:
            return False
        if isinstance(context, str) and context in runtime.contexts:
            return False
        command = runtime.command
        for index, key in enumerate(('hvac', 'setpoint', 'fan')):
            if values[index] == runtime.observed[index]:
                continue
            if command is not None and command[key] is not None and self.same(key, values[index], command[key]):
                continue
            return True
        return False

    def pause(self, device, runtime, plan, now):
        minutes = device['manual_pause_min']
        until = (now + timedelta(minutes=minutes) if minutes
                 else plan.ends if plan is not None and plan.ends > now else now + timedelta(minutes=DEFAULT_PAUSE_MIN))
        runtime.pause_until = until
        runtime.attempts, runtime.wanted_key = 0, None
        _LOGGER.info('Climate device changed by hand (climate_manual_change): device=%s', device_id(device['entity']))

    def drive(self, device, runtime, view, wanted, values, now, clock):
        """Compare the entity with the wanted values and send what differs; sets the device status."""
        state, temperature, fan_mode = values
        setpoint, fan = wanted['setpoint_c'], wanted['fan_mode']
        turn_on = state == 'off' and wanted['hvac_mode'] is not None
        differs = {'hvac': turn_on,
                   'setpoint': turn_on or temperature is None or abs(temperature - setpoint) > TOLERANCE_K,
                   'fan': fan is not None and fan_mode != fan}
        key = (wanted['hvac_mode'], setpoint, fan)
        if key != runtime.wanted_key:
            runtime.wanted_key, runtime.attempts, runtime.attempt_clock = key, 0, None
        repeat = device['repeat_min']
        if not any(differs.values()):
            runtime.attempts, runtime.attempt_clock, runtime.failure = 0, None, None
            command = runtime.command
            if (repeat and command is not None and clock - command['clock'] >= repeat * 60):
                differs = {'hvac': False, 'setpoint': True, 'fan': fan is not None}
            else:
                view.update(status='following', applied=True)
                return
        elif runtime.attempt_clock is not None:
            waited = clock - runtime.attempt_clock
            if waited < CONFIRM_S:
                view.update(status='pending', applied=False)
                return
            if runtime.attempts >= RETRIES and waited < RETRY_LONG_S:
                view.update(status='failed' if runtime.failure else 'unconfirmed', applied=False,
                            failure=dict(runtime.failure) if runtime.failure else None)
                return
        command = runtime.command
        if (differs['setpoint'] and not turn_on and command is not None and command['setpoint'] != setpoint
                and (now - command['at']).total_seconds() < COMMAND_GAP_S):
            view.update(status='waiting', applied=False)
            return
        runtime.attempts += 1
        runtime.attempt_clock = clock
        calls = []
        if differs['hvac']:
            calls.append(('set_hvac_mode', {'hvac_mode': wanted['hvac_mode']}))
        if differs['setpoint']:
            calls.append(('set_temperature', {'temperature': setpoint}))
        if differs['fan']:
            calls.append(('set_fan_mode', {'fan_mode': fan}))
        try:
            contexts = [self.ha.call_service('climate', service, {'entity_id': device['entity'], **data})
                        for service, data in calls]
        except Exception as error:
            runtime.failure = {'reason': 'service_failed', 'since': runtime.failure['since'] if runtime.failure else now.isoformat(),
                               'exception': type(error).__name__}
            view.update(status='failed', applied=False, failure=dict(runtime.failure))
            return
        runtime.failure = None
        runtime.contexts.update({context: clock for context in contexts if isinstance(context, str)})
        runtime.contexts = {key: at for key, at in runtime.contexts.items() if clock - at < CONTEXT_KEEP_S}
        runtime.command = {'hvac': wanted['hvac_mode'] if differs['hvac'] else None, 'setpoint': setpoint,
                           'fan': fan if differs['fan'] else None, 'at': now, 'clock': clock}
        view.update(status='sent', applied=False)
