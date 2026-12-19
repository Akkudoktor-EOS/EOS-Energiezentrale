"""SolarAssistant storage (Deye, Sunsynk, Sol-Ark) through the entities of its MQTT discovery.

SolarAssistant steers these hybrid inverters with currents in ampere and a table of six time windows
(time of use), not with a power in watt. The plugin turns each EOS command into the wanted state of
those settings and writes only what differs:

- ``limits``: charge and discharge current from watt divided by the battery voltage, whole ampere.
- ``block_discharge``: discharge current 0.
- ``grid_charge``: grid charging only in the window that is active now (and, close to a window border,
  the neighbour window), with the charge target and the grid charge current. The grid charge current
  caps the whole charge current, the PV share included.
- ``grid_discharge``: the selling work mode with the discharge current; only if it is allowed.
- release: the safe basic state, as ``auto``: no grid charging in any window, rest targets, both
  currents at their maximum, the normal work mode.

SolarAssistant writes one setting after the other over a serial line (about 5 s each) and reports the
new state after 3 to 55 s. Nothing here waits for it: ``_apply`` runs every control cycle, compares wanted
and reported state and writes again only after ``readback_timeout_s`` (at most ``MAX_REPEATS`` times, then
every ``BACKOFF_S``); a setting that stays unconfirmed becomes one notice. A release is verified the same
way by ``_read``, because control no longer calls the plugin after it. In shadow mode nothing is awaited,
remembered or verified: the writes are only recorded.
"""
from datetime import datetime, timedelta, timezone
from math import ceil, floor
import re

from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, DeviceReadError, HardwareAPIError, Measurement, PluginField,
    PluginInfo, PluginParameterError, UnsupportedFeature, entity_reading, number, parameters, plugin_operation,
    reading, report_plugin_read, report_time,
)
from ..sdk.states import ENTITY

WINDOWS = tuple(range(1, 7))
CURRENTS = ('max_charge_current', 'max_discharge_current', 'max_grid_charge_current')
# Setting of SolarAssistant (the end of the unique id of its discovery entity) -> domain of its entity.
SETTING_DOMAINS = {
    **dict.fromkeys(CURRENTS, 'number'),
    'grid_charge': 'select', 'work_mode': 'select', 'solar_export_when_battery_full': 'select',
    **{f'voltage_point_{n}': 'number' for n in WINDOWS},
    **{f'capacity_point_{n}': 'number' for n in WINDOWS},
    **{f'grid_charge_point_{n}': 'switch' for n in WINDOWS},
}
# Defaults of the charge target and of the rest value per kind of target (voltage in V, capacity in %).
TARGETS = {'voltage': ('voltage_point', 55.2, 48.0, 10, 1000), 'capacity': ('capacity_point', 100.0, 10.0, 0, 100)}
# Reported by a select entity for on and off; the option of the entity that says it is written.
ENABLED = ('enabled', 'enable', 'on', 'yes', 'true')
DISABLED = ('disabled', 'disable', 'off', 'no', 'false')
UNAVAILABLE = (None, '', 'unknown', 'unavailable')
# A written setting that is not reported back: repeated this often after the timeout, then every BACKOFF_S.
MAX_REPEATS = 3
BACKOFF_S = 600
TIME = re.compile(r'([01]?\d|2[0-3]):([0-5]\d)\Z')


def _same(first, second):
    if isinstance(first, str) or isinstance(second, str):
        return str(first).casefold() == str(second).casefold()
    return first == second if isinstance(first, bool) or isinstance(second, bool) else abs(first - second) < .05


def _times(text):
    """Start of the six windows in minutes after midnight, from ``HH:MM,HH:MM,...``."""
    parts = [part.strip() for part in str(text).split(',')]
    found = [TIME.match(part) for part in parts]
    if len(parts) != 6 or not all(found):
        raise PluginParameterError('Six window start times (HH:MM) are required', 'window_times')
    starts = [int(row.group(1)) * 60 + int(row.group(2)) for row in found]
    if len(set(starts)) != 6:
        raise PluginParameterError('Window start times must differ', 'window_times')
    return starts


class SolarAssistant(BatteryDriver):
    info = PluginInfo('solarassistant', 'SolarAssistant (Deye, Sunsynk, Sol-Ark) through Home Assistant', 'battery')
    writes_via_home_assistant = True
    soc_max_age = 360
    configuration = (
        PluginField('soc', 'Battery SoC (%)', domains=('sensor',)),
        PluginField('battery_power', 'Signed battery power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('battery_power_sign', 'Sign of the battery power', 'choice', default='charging_positive',
                    choices=('charging_positive', 'discharging_positive')),
        PluginField('battery_voltage', 'Battery voltage (optional)', required=False, default='', domains=('sensor',)),
        PluginField('solar', 'PV power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('inverter_ac', 'Signed inverter AC power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('grid', 'Signed grid power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('control_enabled', 'Allow control', 'boolean', default=False),
        PluginField('setting_entities', 'Entities of the SolarAssistant settings', 'json', default={}),
        PluginField('target_control', 'The battery is controlled by', 'choice', default='voltage',
                    choices=('voltage', 'capacity')),
        PluginField('charge_target', 'Charge target in the window', 'number', required=False, default=None),
        PluginField('idle_target', 'Rest value of the other windows', 'number', required=False, default=None),
        PluginField('window_times', 'Start of the six time windows', 'text',
                    default='01:00,05:00,09:00,13:00,17:00,21:00'),
        PluginField('window_margin_min', 'Minutes around a window border', 'number', default=5),
        PluginField('battery_nominal_voltage', 'Nominal battery voltage (V)', 'number', default=48),
        PluginField('grid_to_battery_efficiency', 'Efficiency grid to battery', 'number', default=.93),
        PluginField('max_current_a', 'Highest current (A)', 'number', required=False, default=None),
        PluginField('normal_work_mode', 'Work mode in normal operation', 'text', default='Zero export to CT'),
        PluginField('export_work_mode', 'Work mode for discharging to the grid', 'text', default='Selling first'),
        PluginField('solar_export_when_full', 'PV export when the battery is full', 'choice', default='unchanged',
                    choices=('unchanged', 'enabled', 'disabled')),
        PluginField('grid_discharge_supported', 'Allow discharging to the grid', 'boolean', default=False),
        PluginField('readback_timeout_s', 'Seconds until a setting is written again', 'number', default=120),
    )

    def __init__(self, ha, params):
        self.ha = ha
        values = parameters(self.configuration, params)
        self.values = values
        self._clock = lambda: datetime.now(timezone.utc)
        self._sent = {}
        self._releasing = False
        #: Settings that did not match their wanted value after the last command, and those not confirmed in time.
        self.unconfirmed = ()
        self.failing = ()
        self.enabled = values['control_enabled']
        self.sign = -1 if values['battery_power_sign'] == 'discharging_positive' else 1
        self.entities = self._entities(values['setting_entities'])
        self.ids = {key: values[key] or '' for key in ('soc', 'battery_power', 'battery_voltage', 'solar', 'inverter_ac', 'grid')}
        used = [entity for entity in (*self.ids.values(), *self.entities.values()) if entity]
        if len(used) != len(set(used)):
            raise PluginParameterError('SolarAssistant entities must be distinct', 'setting_entities')
        # A signed power is not two independent measurements of the history. Whether the storage is ready is
        # judged by its first setting (the "mode" of the storage in control).
        self.ids.update(charge_power='', discharge_power='',
                        mode=self.entities.get('max_charge_current', '') if self.enabled else '')
        self.ids.update({f'setting_{key}': entity for key, entity in self.entities.items()})
        self.measurement_keys = BatteryDriver.measurement_keys + tuple(
            key for key in ('solar', 'inverter_ac', 'grid') if self.ids[key])
        for key, low, high in (('window_margin_min', 0, 30), ('battery_nominal_voltage', 10, 1000),
                               ('grid_to_battery_efficiency', .5, 1), ('readback_timeout_s', 30, 3600)):
            if not low <= values[key] <= high:
                raise PluginParameterError('Invalid SolarAssistant value', key)
        if values['max_current_a'] is not None and not 1 <= values['max_current_a'] <= 1000:
            raise PluginParameterError('Invalid SolarAssistant value', 'max_current_a')
        for key in ('normal_work_mode', 'export_work_mode'):
            if any(ord(char) < 32 for char in values[key]):
                raise PluginParameterError('Invalid SolarAssistant work mode', key)
        self.starts = _times(values['window_times'])
        self.margin = timedelta(minutes=values['window_margin_min'])
        prefix, charge, idle, low, high = TARGETS[values['target_control']]
        self.target_key = prefix
        self.charge_target = charge if values['charge_target'] is None else values['charge_target']
        self.idle_target = idle if values['idle_target'] is None else values['idle_target']
        if not (low <= self.idle_target < self.charge_target <= high):
            raise PluginParameterError('Invalid SolarAssistant target', 'charge_target')
        self.window_switches = all(f'grid_charge_point_{n}' in self.entities for n in WINDOWS)
        self.has_grid_charge = self.window_switches or 'grid_charge' in self.entities
        if self.enabled:
            needed = (*CURRENTS, *(f'{self.target_key}_{n}' for n in WINDOWS))
            if any(key not in self.entities for key in needed):
                raise PluginParameterError('SolarAssistant control entities are required', 'setting_entities')
            if any(f'grid_charge_point_{n}' in self.entities for n in WINDOWS) and not self.window_switches:
                raise PluginParameterError('Either all six window switches or none', 'setting_entities')
        self.features = BatteryFeatures(
            charge_limit=self.enabled, discharge_limit=self.enabled, grid_charge=self.enabled and self.has_grid_charge,
            grid_discharge=self.enabled and values['grid_discharge_supported'] and 'work_mode' in self.entities)

    @staticmethod
    def _entities(supplied):
        found = {}
        for key, entity in supplied.items():
            domain = SETTING_DOMAINS.get(key)
            if (domain is None or not isinstance(entity, str) or not ENTITY.fullmatch(entity)
                    or not entity.startswith(domain + '.')):
                raise PluginParameterError('Invalid SolarAssistant setting entity', 'setting_entities')
            found[key] = entity
        return found

    # Reading -------------------------------------------------------------------------------------
    def _read(self, states, now):
        self._source_problems = {}
        soc = entity_reading(self, states, now, 'soc', 'soc', self.soc_max_age, ('battery_soc',), {'%'})
        # Without the signed power the plan works from the state of charge only.
        power = (entity_reading(self, states, now, 'battery_power', 'power', 120, ('battery_charge', 'battery_discharge'))
                 if self.ids['battery_power'] else None)
        sample = report_time(states, self.ids['battery_power']) if self.ids['battery_power'] else None
        extra = {key: Measurement(entity_reading(self, states, now, key, 'power', 45, (key,)), report_time(states, self.ids[key]))
                 for key in ('solar', 'inverter_ac', 'grid') if self.ids[key]}
        self._verify_release(states, now)
        return BatteryReading(soc, max(0, power * self.sign) if power is not None else None,
                              max(0, -power * self.sign) if power is not None else None,
                              report_time(states, self.ids['soc']), sample, sample, extra)

    # Wanted state --------------------------------------------------------------------------------
    def _shadow(self):
        return getattr(self.ha, 'shadow', False) is True

    def _local(self, now):
        zone = getattr(self.ha, 'time_zone', None)
        return now.astimezone(zone) if zone is not None else now.astimezone()

    def _window_at(self, local):
        """The window a clock time belongs to: the latest start up to then, else the latest of the previous day."""
        minutes = local.hour * 60 + local.minute + local.second / 60
        started = [index for index, start in enumerate(self.starts) if start <= minutes]
        return 1 + (max(started, key=lambda index: self.starts[index]) if started
                    else max(range(6), key=lambda index: self.starts[index]))

    def _row(self, states, key):
        entity = self.entities[key]
        self._operation_context = {'stage': 'control_state', 'parameter': key}
        row = states.get(entity) or self.ha.state(entity) or {}
        if row.get('state') in UNAVAILABLE:
            raise DeviceReadError('SolarAssistant setting is not available', reason='entity_unavailable')
        return row

    def _rows(self, states, keys=None):
        return {key: self._row(states, key) for key in (self.entities if keys is None else keys)}

    def _voltage(self, states, now):
        """The measured battery voltage while it is fresh and plausible, else the nominal one."""
        entity = self.ids['battery_voltage']
        if entity:
            value = reading(states, entity, now, 'voltage', 120)
            unit = states.get(entity, {}).get('attributes', {}).get('unit_of_measurement')
            if unit == 'V' and value is not None and 10 <= value <= 1000:
                return value
        return self.values['battery_nominal_voltage']

    def _maximum(self, key, row):
        self._operation_context = {'stage': 'control_bounds', 'parameter': key}
        limits = [value for value in (number(row.get('attributes', {}).get('max')), self.values['max_current_a'])
                  if value is not None]
        if not limits:
            raise ValueError('SolarAssistant current limit unknown')
        return min(limits)

    @staticmethod
    def _amps(watts, voltage, maximum):
        return min(maximum, max(0, floor(watts / voltage + 1e-9)))

    def _option(self, key, row, wanted):
        """The option of a select entity that says ``wanted`` (a text, or a flag for on and off)."""
        self._operation_context = {'stage': 'mode_option', 'parameter': key}
        options = [str(option) for option in row.get('attributes', {}).get('options', [])]
        words = (ENABLED if wanted else DISABLED) if isinstance(wanted, bool) else (str(wanted).casefold(),)
        for word in words:
            for option in options:
                if option.casefold() == word:
                    return option
        raise ValueError('Configured SolarAssistant option is not available')

    def _steps(self, command, rows, states, now):
        """The wanted settings in the order they are sent; ``command`` None is the basic state (auto)."""
        voltage = self._voltage(states, now)
        maximum = {key: self._maximum(key, rows[key]) for key in CURRENTS}
        charge_a, discharge_a = maximum['max_charge_current'], maximum['max_discharge_current']
        grid_a, charging, export = 0, False, False
        if command is not None:
            charge_w = 0 if command.mode == 'grid_discharge' else command.charge_w
            discharge_w = 0 if command.mode in ('block_discharge', 'grid_charge') else command.discharge_w
            # In a grid charge the grid current caps the whole charge: the PV share stays free.
            charge_a = charge_a if command.mode == 'grid_charge' else self._amps(charge_w, voltage, charge_a)
            discharge_a = self._amps(discharge_w, voltage, discharge_a)
            if command.required_discharge_w > 0:
                discharge_a = max(discharge_a, min(maximum['max_discharge_current'],
                                                   ceil(command.required_discharge_w / voltage - 1e-9)))
                if discharge_a * voltage + 1e-6 < command.required_discharge_w:
                    raise ValueError('SolarAssistant discharge support unavailable')
            if command.mode == 'grid_charge':
                grid_a = self._amps(command.charge_w / self.values['grid_to_battery_efficiency'], voltage,
                                    maximum['max_grid_charge_current'])
                charging = grid_a >= 1
            export = command.mode == 'grid_discharge'
        low = {key: number(rows[key].get('attributes', {}).get('min')) or 0 for key in CURRENTS}
        local = self._local(now)
        raised = {self._window_at(local + shift) for shift in (timedelta(0), -self.margin, self.margin)} if charging else set()
        targets = [(f'{self.target_key}_{n}', self.charge_target if n in raised else self.idle_target) for n in WINDOWS]
        switches = [(f'grid_charge_point_{n}', n in raised) for n in WINDOWS] if self.window_switches else []
        master = [('grid_charge', self._option('grid_charge', rows['grid_charge'], charging))] if 'grid_charge' in self.entities else []
        grid = [('max_grid_charge_current', max(low['max_grid_charge_current'], grid_a))]
        currents = [('max_charge_current', max(low['max_charge_current'], charge_a)),
                    ('max_discharge_current', max(low['max_discharge_current'], discharge_a))]
        mode = [('work_mode', self._option('work_mode', rows['work_mode'], self.values['export_work_mode'] if export
                                           else self.values['normal_work_mode']))] if 'work_mode' in self.entities else []
        flag = self.values['solar_export_when_full']
        solar = [('solar_export_when_battery_full', self._option('solar_export_when_battery_full',
                 rows['solar_export_when_battery_full'], flag == 'enabled'))] \
            if flag != 'unchanged' and 'solar_export_when_battery_full' in self.entities else []
        if charging:
            # Target and current first, then release: the inverter works through the writes in this order.
            order = targets + grid + currents + switches + master + mode + solar
        elif export:
            order = master + switches + grid + targets + currents + mode + solar
        else:
            order = master + switches + grid + targets + mode + solar + currents
        for key, wanted in order:
            if SETTING_DOMAINS[key] == 'number' and key.startswith(self.target_key):
                attrs = rows[key].get('attributes', {})
                low_, high_ = number(attrs.get('min')), number(attrs.get('max'))
                if (low_ is not None and wanted < low_) or (high_ is not None and wanted > high_):
                    self._operation_context = {'stage': 'control_bounds', 'parameter': key}
                    raise ValueError('SolarAssistant target outside entity bounds')
        return order

    # Comparing and writing -----------------------------------------------------------------------
    @staticmethod
    def _matches(key, row, wanted):
        state = row.get('state')
        domain = SETTING_DOMAINS[key]
        if domain == 'switch':
            return state == ('on' if wanted else 'off')
        if domain == 'select':
            return str(state).casefold() == str(wanted).casefold()
        value = number(state)
        return value is not None and abs(value - wanted) < (.05 if key.startswith('voltage_point') else .5)

    def _write(self, key, wanted):
        self._operation_context = {'stage': 'write_command', 'parameter': key}
        if SETTING_DOMAINS[key] == 'number' and float(wanted) == int(wanted) and not key.startswith('voltage_point'):
            wanted = int(wanted)
        self.ha.set(self.entities[key], wanted)

    def _sync(self, steps, rows, now):
        """Write what differs from the reported state, once; returns (unconfirmed, failing) settings.

        A setting written less than ``readback_timeout_s`` ago is not written again; a value that differs
        from the one still on its way is written at once (the earlier one would still be applied later)."""
        shadow = self._shadow()
        timeout = self.values['readback_timeout_s']
        unconfirmed, failing = [], []
        for key, wanted in steps:
            sent = None if shadow else self._sent.get(key)
            on_its_way = sent is not None and not _same(sent['value'], wanted)
            age = (now - sent['at']).total_seconds() if sent is not None else 0
            repeats = 0
            if self._matches(key, rows[key], wanted):
                if not (on_its_way and age < timeout):
                    self._sent.pop(key, None)
                    continue
            elif sent is not None and not on_its_way:
                exhausted = sent['repeats'] >= MAX_REPEATS
                if exhausted:
                    failing.append(key)
                if age < (BACKOFF_S if exhausted else timeout):
                    unconfirmed.append(key)
                    continue
                repeats = sent['repeats'] + 1
            self._write(key, wanted)
            if not shadow:
                self._sent[key] = {'value': wanted, 'at': now, 'repeats': repeats}
                unconfirmed.append(key)
        if shadow:
            return [], []
        # Settings no longer wanted need no confirmation any more.
        for key in set(self._sent) - {key for key, _ in steps}:
            self._sent.pop(key)
        self.unconfirmed, self.failing = tuple(unconfirmed), tuple(failing)
        return unconfirmed, failing

    def _note(self, failing, now, error=None):
        """One notice while settings stay unconfirmed; the issue log writes it once and again when it ends."""
        scope = getattr(self, 'diagnostic_scope', 'plugin/battery') + '/readback'
        if failing or error is not None:
            error = error or HardwareAPIError('SolarAssistant settings are not confirmed', reason='settings_unconfirmed')
            report_plugin_read(self, error=error, group='readback', scope=scope, include_partial=False,
                               context={'stage': 'readback', 'parameter': failing[0] if failing else None},
                               failure_code='plugin_operation_failed', severity='warning', now=now, brief=False)
        else:
            report_plugin_read(self, group='readback', scope=scope, context={}, include_partial=False, now=now)

    def _verify_release(self, states, now):
        """Go on confirming a release: control does not call the plugin once it has released the storage."""
        if not self._releasing or self._shadow():
            return
        try:
            rows = self._rows(states)
            unconfirmed, failing = self._sync(self._steps(None, rows, states, now), rows, now)
        except (OSError, ValueError, RuntimeError) as error:
            self._note((), now, error)
            return
        self._note(failing, now)
        self._releasing = bool(unconfirmed)

    # Commands ------------------------------------------------------------------------------------
    @plugin_operation('power_limits')
    def power_limits(self, states):
        if not self.enabled:
            return None
        now = self._clock()
        rows = self._rows(states, ('max_charge_current', 'max_discharge_current'))
        voltage = self._voltage(states, now)
        return tuple(min(1000000, self._maximum(key, rows[key]) * voltage)
                     for key in ('max_charge_current', 'max_discharge_current'))

    @plugin_operation('apply')
    def _apply(self, command, states):
        if not self.enabled:
            raise UnsupportedFeature('SolarAssistant is read-only')
        now = self._clock()
        self._releasing = False
        rows = self._rows(states)
        _, failing = self._sync(self._steps(command, rows, states, now), rows, now)
        self._note(failing, now)

    @plugin_operation('release')
    def _release(self, states):
        if not self.enabled:
            return
        now = self._clock()
        rows = self._rows(states)
        unconfirmed, failing = self._sync(self._steps(None, rows, states, now), rows, now)
        self._note(failing, now)
        # Whether the inverter reports the basic state is checked by the next reads, not waited for here.
        self._releasing = bool(unconfirmed)


PLUGINS = (SolarAssistant,)
