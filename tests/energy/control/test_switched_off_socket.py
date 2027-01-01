"""A switched-off socket whose power sensor is silent: house consumption yes, control no."""
import json
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.fleet import create_controller

from helpers.common import DEFAULTS, instruction, NOW
from helpers.controller import LocalHA, state

# AC balance of ``LocalHA``: 7.5 kW PV, 6 kW export.
HOUSE_W = 1500


class Sockets:
    """Vehicles on switched sockets; PV surplus is there, the switches follow the commands."""

    def __init__(self, directory, count):
        self.names = ('first', 'second')[:count]
        rows = [{'id': name, 'name': name, 'resource': f'ev_{name}', 'soc_entity': f'sensor.soc_{name}',
                 'wallbox_type': 'switched_socket',
                 'wallbox_parameters': {'switch': f'switch.{name}', 'power': f'sensor.{name}_power'}}
                for name in self.names]
        self.options = {**DEFAULTS, 'heat_entity': '', 'vehicles': json.dumps(rows)}
        self.ha = LocalHA(self.options)
        self.silent = {}
        self.switched = []
        self.ha.set = self.switch
        for name in self.names:
            self.ha.rows[f'switch.{name}'] = state('off', None)
            self.ha.rows[f'sensor.{name}_power'] = state(0)
        self.app = create_controller(self.ha, self.options, directory)
        self.app.config.eos = Mock()
        self.app.config.eos.solution.return_value = {}
        self.app.battery_driver.apply = Mock()
        self.app.battery_driver.release = Mock()
        for name in self.names:
            self.app.change_vehicle_settings(name, {'pv': True})

    def switch(self, entity, value):
        self.switched.append((entity, value))
        self.ha.rows[entity] = state('on' if value else 'off', None)

    def silence(self, name, how):
        """The power sensor reports nothing usable from now on."""
        self.silent[f'sensor.{name}_power'] = how

    def run(self, start, end):
        for second in range(start, end, 20):
            now = NOW + timedelta(seconds=second)
            for entity, row in self.ha.rows.items():
                how = self.silent.get(entity)
                if how == 'unknown':
                    row['state'] = 'unknown'
                if how != 'stale':
                    row['last_reported'] = row['last_updated'] = now.isoformat()
            self.app.config.eos.plan.return_value = {
                'generated_at': now.isoformat(),
                'instructions': [instruction(NOW, 'SELF_CONSUMPTION')]
                + [{**instruction(NOW), 'resource_id': f'ev_{name}'} for name in self.names]}
            self.app.tick(now, second)
        return self.app.live


@pytest.mark.parametrize('count', (1, 2))
@pytest.mark.parametrize('how', ('unknown', 'stale'))
def test_the_house_consumption_stays_known_while_the_socket_is_off(tmp_path, count, how):
    site = Sockets(tmp_path, count)
    site.silence('first', how)
    live = site.run(0, 1200)
    assert (live['car'], live['house']) == (0, HOUSE_W)
    assert not live['balance']['estimated']


@pytest.mark.parametrize('count', (1, 2))
@pytest.mark.parametrize('switch', ('on', 'unavailable', 'unknown'))
def test_a_socket_not_confirmed_off_is_never_assumed_idle(tmp_path, count, switch):
    site = Sockets(tmp_path, count)
    site.ha.rows['switch.first'] = state(switch, None)
    site.silence('first', 'unknown')
    live = site.run(0, 1200)
    assert live['car'] is None and live['house'] is None


def test_a_fresh_reading_counts_even_if_the_switch_reports_off(tmp_path):
    site = Sockets(tmp_path, 1)
    site.ha.rows['sensor.first_power'] = state(400)
    assert site.run(0, 60)['car'] == 400


@pytest.mark.parametrize('count', (1, 2))
@pytest.mark.parametrize('how', ('unknown', 'stale'))
def test_a_silent_power_sensor_never_switches_the_socket_on(tmp_path, count, how):
    site = Sockets(tmp_path, count)
    site.silence('first', how)
    # Beyond the age up to which the last reading counts.
    site.run(0, 200)
    site.switched.clear()
    site.app.set_control(battery=True, vehicle=True)
    site.run(200, 1400)
    assert ('switch.first', True) not in site.switched


@pytest.mark.parametrize('count', (1, 2))
def test_a_reporting_socket_is_switched_on_by_the_same_surplus(tmp_path, count):
    site = Sockets(tmp_path, count)
    site.app.set_control(battery=True, vehicle=True)
    site.run(0, 200)
    assert ('switch.first', True) in site.switched
