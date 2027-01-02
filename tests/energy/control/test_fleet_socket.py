"""Review: a switched-off socket next to another wallbox, as the fleet hands it to the energy slices."""
from datetime import timedelta
import json
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins.goe_http_v2 import GoEHTTPv2
from helpers.common import NOW
from helpers.controller import FleetCase, definitions, reading, state

LATER = NOW + timedelta(minutes=10)


def fleet(case, first):
    """Two wallboxes: ``first`` and a switched socket that is off; its plug reports its power only on change."""
    rows = definitions()
    rows[0].update(first)
    rows[1].update(wallbox_type='switched_socket', wallbox_parameters={'switch': 'switch.plug', 'power': 'sensor.plug_power'})
    app, ha, _, _ = case.setup_fleet(vehicles=json.dumps(rows))
    for row in ha.rows.values():
        row['last_reported'] = row['last_updated'] = LATER.isoformat()
    ha.rows['switch.plug'] = state('off', None, LATER)
    ha.rows['sensor.plug_power'] = state(0, 'W', NOW)       # 0 W since ten minutes, nothing to report
    return app, ha


class SwitchedOffSocketInAFleet(FleetCase):
    def test_next_to_a_wallbox_read_through_home_assistant_the_cars_draw_what_the_other_one_measures(self):
        app, ha = fleet(self, {})
        ha.rows['sensor.first_power'] = state(1500, 'W', LATER)
        app.tick(LATER, 0)
        self.assertEqual((app.live['car'], app.energy_inputs['readings']['car'][0]), (1500.0, 1500.0))

    def test_next_to_a_wallbox_read_by_its_plugin_the_cars_draw_what_the_other_one_measures(self):
        with patch.object(GoEHTTPv2, '_read', lambda self, states, now: reading(watts=1500, status='charging', enabled=True, sample=now)):
            app, ha = fleet(self, {'wallbox_type': 'goe_http_v2', 'wallbox_parameters': {'url': 'http://192.0.2.7'}})
            app.tick(LATER, 0)
        # Consumption and display know the power of the cars ...
        self.assertEqual(app.live['car'], 1500.0)
        # ... and so must the slices: without it no slice is complete and the load total never gets a value.
        self.assertIsNotNone(app.energy_inputs['readings']['car'])
