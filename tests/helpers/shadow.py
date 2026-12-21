"""Shared test helpers (shadow mode); no tests are defined here."""
from copy import deepcopy
from datetime import timedelta
import json
from unittest.mock import Mock

from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from custom_components.eos_energiezentrale.energy.plugins.nrgkick import NRGkick

from helpers.common import DEFAULTS, instruction, NOW


class FakeHA:
    """A Home Assistant with the entities of a Fronius storage and an NRGkick wallbox.

    Every write changes the entity like a device that obeys at once, so that confirmations
    succeed; ``writes`` lists what was sent.
    """

    def __init__(self, options, *, backup=False):
        self.rows, self.writes = {}, []
        self.now = NOW
        for key in ('pv_entity', 'house_entity', 'grid_entity'):
            self.put(options[key], 1000, 'W')
        self.put(options['price_entity'], .3, 'EUR/kWh')
        self.put(options['car_soc_entity'], .4)
        if backup:
            self.put(options['backup_mode_entity'], 'off')
        ids = Fronius.defaults
        self.put(ids['soc'], 60, '%')
        self.put(ids['charge_power'], 0, 'W')
        self.put(ids['discharge_power'], 0, 'W')
        self.put(ids['mode'], 'Auto', options=list(Fronius.modes.values()) + ['Auto'])
        for key in ('pv_limit', 'discharge_limit', 'grid_charge'):
            self.put(ids[key], 0, 'W', min=0, max=4760, step=10)
        ids = NRGkick.defaults
        self.put(ids['power'], 0, 'W')
        self.put(ids['status'], 'connected')
        self.put(ids['enable'], 'off')
        self.put(ids['current'], 6, 'A', min=6, max=16, step=.1)
        self.put(ids['phases'], 3)

    def put(self, entity, value, unit=None, **attributes):
        self.rows[entity] = {'state': str(value), 'attributes': {**attributes, **({'unit_of_measurement': unit} if unit else {})},
                             'last_reported': self.now.isoformat(), 'last_updated': self.now.isoformat(),
                             'last_changed': self.now.isoformat()}

    def refresh(self, now):
        """Every entity reports again at ``now``."""
        self.now = now
        for row in self.rows.values():
            row['last_reported'] = row['last_updated'] = now.isoformat()

    def states(self):
        return deepcopy(self.rows)

    def state(self, entity):
        return deepcopy(self.rows.get(entity, {}))

    def set(self, entity, value):
        self.writes.append((entity, value))
        self.rows[entity]['state'] = ('on' if value else 'off') if isinstance(value, bool) else str(value)
        self.rows[entity]['last_reported'] = self.rows[entity]['last_updated'] = self.now.isoformat()

    def publish_soc(self, value, measured):
        pass


class ShadowSite:
    """A site with real plugins over ``FakeHA`` and a mocked EOS, driven cycle by cycle."""

    def __init__(self, directory, *, backup=False, **options):
        self.options = {**DEFAULTS, 'heat_entity': '', 'phase_wait_s': 10, **options}
        if backup:
            self.options['backup_mode_entity'] = 'binary_sensor.grid_backup'
        self.ha = FakeHA(self.options, backup=backup)
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.start()

    def start(self):
        self.app = create_controller(self.ha, self.options, self.directory)
        self.app.config.eos = Mock()
        self.app.config.eos.solution.return_value = {}
        self.app.config.eos.electricity_prices.return_value = []
        return self.app

    def plan(self, now, mode='GRID_SUPPORT_IMPORT', factor=.5, battery='IDLE'):
        when = now - timedelta(minutes=5)
        return {'generated_at': now.isoformat(), 'instructions': [
            instruction(when, battery), {**instruction(when, mode, factor), 'resource_id': self.options['vehicle_resource']}]}

    def tick(self, seconds, **rows):
        """One cycle ``seconds`` after the start; ``rows`` set entity states first, by key."""
        now = NOW + timedelta(seconds=seconds)
        self.ha.refresh(now)
        for entity, value in rows.items():
            self.ha.rows[entity]['state'] = str(value)
        self.app.config.eos.plan.return_value = self.plan(now)
        self.app.tick(now, seconds)
        return now

    def commands(self, area):
        return self.app.shadow.view(area)['commands']

    def wanted(self, area):
        """Everything the area would have written so far, as entity -> value."""
        return {entity: value for command in reversed(self.commands(area)) for entity, value in command['writes'].items()}

    def settings(self, **values):
        from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
        self.app.config.daily = daily_settings(values, self.options['regulation_interval_s'])

    def files(self):
        return {path.name: json.loads(path.read_text(encoding='utf-8')) for path in self.directory.glob('control*.json')}
