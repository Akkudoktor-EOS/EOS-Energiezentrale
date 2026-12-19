"""Shared test helpers (SolarAssistant storage); no tests are defined here."""
from copy import deepcopy
from datetime import timedelta, timezone

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins.solarassistant import SETTING_DOMAINS
from custom_components.eos_energiezentrale.energy.sdk.device_io import ScopedHardwareAdapter

from helpers.common import NOW

PREFIX = 'test_inverter_'
CHARGE_V, IDLE_V = 55.2, 48.0
WORK_MODES = ['Zero export to Load', 'Zero export to CT', 'Selling first']


def entity(setting):
    """Entity id of a setting in the invented device of the tests."""
    return f'{SETTING_DOMAINS[setting]}.{PREFIX}{setting}'


def present(setting, voltage):
    """Whether the discovery has this setting: the targets of the kind of battery control in use."""
    if setting.startswith('capacity_point'):
        return not voltage
    return voltage or not setting.startswith('voltage_point')


def setting_rows(voltage=True):
    """The entities of the discovery as the fake inverter starts: nothing is charged from the grid."""
    rows = {}
    for setting, domain in SETTING_DOMAINS.items():
        if not present(setting, voltage):
            continue
        if domain == 'number':
            if setting.startswith('voltage_point'):
                row = {'state': str(IDLE_V), 'attributes': {'min': 40, 'max': 60, 'step': .1, 'unit_of_measurement': 'V'}}
            elif setting.startswith('capacity_point'):
                row = {'state': '10', 'attributes': {'min': 0, 'max': 100, 'step': 1, 'unit_of_measurement': '%'}}
            else:
                row = {'state': '150', 'attributes': {'min': 0, 'max': 150, 'step': 1, 'unit_of_measurement': 'A'}}
        elif domain == 'switch':
            row = {'state': 'off', 'attributes': {}}
        else:
            options = WORK_MODES if setting == 'work_mode' else ['Disabled', 'Enabled']
            row = {'state': 'Zero export to CT' if setting == 'work_mode' else 'Disabled', 'attributes': {'options': options}}
        rows[entity(setting)] = row
    return rows


class SolarAssistantHA:
    """A Home Assistant with the entities of a SolarAssistant discovery.

    Writes are listed in ``writes``. By default the inverter obeys at once; with ``instant`` False they wait
    in ``queue`` until ``deliver`` (a setting SolarAssistant reports only after seconds)."""

    time_zone = timezone.utc
    shadow = False

    def __init__(self, voltage=True):
        self.now = NOW
        self.rows = setting_rows(voltage)
        for key, value, unit in (('soc', 60, '%'), ('battery_power', 0, 'W'), ('battery_voltage', 50, 'V')):
            self.rows[f'sensor.test_{key}'] = {'state': str(value), 'attributes': {'unit_of_measurement': unit}}
        self.writes, self.queue, self.instant = [], [], True
        self.refresh(NOW)

    def refresh(self, now):
        self.now = now
        for key in ('soc', 'battery_power', 'battery_voltage'):
            self.rows[f'sensor.test_{key}']['last_reported'] = now.isoformat()

    def state(self, entity_id):
        return deepcopy(self.rows.get(entity_id, {}))

    def states(self):
        return deepcopy(self.rows)

    def set(self, entity_id, value):
        self.writes.append((entity_id, value))
        if self.instant:
            self.obey(entity_id, value)
        else:
            self.queue.append((entity_id, value))

    def obey(self, entity_id, value):
        self.rows[entity_id]['state'] = ('on' if value else 'off') if isinstance(value, bool) else str(value)

    def deliver(self, keep=()):
        """The inverter reports the queued writes (except those of ``keep``)."""
        rest = [(entity_id, value) for entity_id, value in self.queue if entity_id in keep]
        for entity_id, value in self.queue:
            if entity_id not in keep:
                self.obey(entity_id, value)
        self.queue = rest

    def drain(self):
        """The writes since the last call."""
        writes, self.writes = self.writes, []
        return writes


def parameters(**extra):
    """Plugin parameters of a fully mapped inverter with a controlled storage."""
    voltage = extra.pop('voltage', True)
    mapped = {setting: entity(setting) for setting in SETTING_DOMAINS if present(setting, voltage)}
    return {'soc': 'sensor.test_soc', 'battery_power': 'sensor.test_battery_power',
            'battery_voltage': 'sensor.test_battery_voltage', 'control_enabled': True, 'setting_entities': mapped,
            **extra}


class Rig:
    """The plugin over the fake inverter with a clock the test moves."""

    def __init__(self, voltage=True, instant=True, **extra):
        self.ha = SolarAssistantHA(voltage)
        self.ha.instant = instant
        self.scope = ScopedHardwareAdapter(self.ha)
        self.driver = BATTERY_DRIVERS['solarassistant'](self.scope, parameters(voltage=voltage, **extra))
        self.scope.bind(self.driver.ids.values())
        self.now = NOW
        self.driver._clock = lambda: self.now

    def at(self, **delta):
        """Move the clock to the start of the tests plus ``delta`` (seconds=…, minutes=…)."""
        self.now = NOW + timedelta(**delta)
        self.ha.refresh(self.now)

    def apply(self, command):
        self.driver.apply(command, self.ha.states())

    def release(self):
        self.driver.release(self.ha.states())

    def read(self):
        return self.driver.read(self.ha.states(), self.now)

    def writes(self):
        return self.ha.drain()

    def wrote(self):
        """The writes since the last call as setting -> value."""
        return {entity_id.split('.', 1)[1].removeprefix(PREFIX): value for entity_id, value in self.writes()}

    def state(self, setting):
        return self.ha.rows[entity(setting)]['state']
