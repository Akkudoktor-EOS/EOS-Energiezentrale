"""What a control cycle hands to the energy slices: readings with the report time of their source."""
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import patch

from custom_components.eos_energiezentrale.energy.sdk import BatteryReading, DeviceNotReady, Measurement

from helpers.common import NOW
from helpers.controller import ControllerCase, FleetCase, definitions, operate, state, wallbox

LATER = NOW + timedelta(seconds=10)


class ControllerEnergyInputsTest(ControllerCase):
    def test_a_cycle_hands_on_each_reading_with_the_time_its_source_reported_it(self):
        self.ha.states.return_value = {**self.states(grid=350), 'sensor.pv': state(7000, when=LATER)}
        self.battery.read.return_value = BatteryReading(50, 1200, 0, charge_sample=NOW - timedelta(seconds=5))
        self.box.read.return_value = wallbox(watts=4100, status='charging', enabled=True)
        self.app.tick(LATER, 1)
        inputs = self.app.energy_inputs
        self.assertEqual(inputs['time'], LATER.isoformat())
        self.assertEqual(inputs['readings'], {
            'solar': [7000.0, LATER.isoformat()], 'grid': [350.0, NOW.isoformat()],
            # The storage named the time of its charging power; its discharge has none, so the poll counts.
            'battery_charge': [1200.0, (NOW - timedelta(seconds=5)).isoformat()], 'battery_discharge': [0.0, LATER.isoformat()],
            'car': [4100.0, NOW.isoformat()], 'heat': [1000.0, NOW.isoformat()], 'house_total': [4000.0, NOW.isoformat()]})
        self.assertEqual(inputs['expected'], ['solar', 'grid', 'battery_charge', 'battery_discharge', 'car', 'heat', 'house_total'])
        self.assertEqual(inputs['counters'], {})
        self.assertNotIn('energy_inputs', self.app.snapshot(LATER))

    def test_configured_counters_are_read_in_the_same_cycle_and_a_broken_one_does_not_stop_it(self):
        self.config.options.update(pv_energy_entity='sensor.pv_total', grid_import_energy_entity='sensor.import_total',
                                   car_energy_entity='sensor.wallbox_total')
        self.ha.states.return_value = {**self.states(), 'sensor.pv_total': state(18250.4, 'kWh'),
                                       'sensor.import_total': state('unknown', 'kWh')}
        self.app.tick(LATER, 1)
        self.assertEqual(self.app.energy_inputs['counters'],
                         {'solar': [18250.4, NOW.isoformat()], 'grid_import': None, 'car': None})
        self.assertNotIn('runtime', self.app.errors)

    def test_the_counters_of_the_devices_are_shown_even_when_a_sensor_counts_for_the_slices(self):
        self.config.options.update(grid_import_energy_entity='sensor.import_total')
        self.battery.counter_keys, self.box.counter_keys = ('grid_import', 'grid_export'), ('car',)
        self.battery.counter_source = self.box.counter_source = lambda key: 'device'
        self.battery.read.return_value = BatteryReading(50, 0, 0, counters={'grid_import': Measurement(8453.9, NOW)})
        self.box.read.return_value = replace(wallbox(), counters={'car': Measurement(6863.2, NOW)})
        self.ha.states.return_value = {**self.states(), 'sensor.import_total': state(12, 'kWh')}
        self.app.tick(LATER, 1)
        self.assertEqual(self.app.snapshot(LATER)['device_counters'],
                         {'site': {'grid_import': 8453.9, 'grid_export': None}, 'devices': {'primary': {}}, 'vehicles': {'': 6863.2}})
        self.assertEqual(self.app.energy_inputs['counters'],
                         {'grid_import': [12, NOW.isoformat()], 'grid_export': None, 'car': [6863.2, NOW.isoformat()]})

    def test_a_stale_grid_reading_is_handed_on_as_missing(self):
        self.ha.states.return_value = {**self.states(), 'sensor.grid': state(350, when=NOW - timedelta(minutes=5))}
        self.app.tick(LATER, 1)
        self.assertIsNone(self.app.energy_inputs['readings']['grid'])


class FleetEnergyInputsTest(FleetCase):
    def test_the_sum_of_the_wallboxes_is_as_old_as_its_oldest_reading(self):
        app, ha, _, _ = self.setup_fleet()
        first, second = (row['wallbox_parameters']['power'] for row in definitions())
        ha.rows[first].update(state='2000', last_reported=(NOW - timedelta(seconds=10)).isoformat())
        ha.rows[second].update(state='1000')
        app.tick(NOW, 0)
        inputs = app.energy_inputs
        self.assertEqual(inputs['readings']['car'], [3000.0, (NOW - timedelta(seconds=10)).isoformat()])
        self.assertEqual((inputs['readings']['grid'], inputs['time']), ([-6000.0, NOW.isoformat()], NOW.isoformat()))
        self.assertEqual(inputs['expected'], ['solar', 'grid', 'battery_charge', 'battery_discharge', 'car', 'house_total'])
        self.assertEqual(app.snapshot(NOW)['device_counters'], {'site': {}, 'devices': {'primary': {}}, 'vehicles': {'first': None, 'second': None}})

    def test_every_car_has_its_own_counter_and_the_sum_needs_all_of_them(self):
        rows = definitions()
        rows[0]['energy_entity'], rows[1]['energy_entity'] = 'sensor.first_total', 'sensor.second_total'
        app, ha, _, _ = self.setup_fleet(vehicles=json.dumps(rows))
        ha.rows.update({'sensor.first_total': state(100, 'kWh'), 'sensor.second_total': state(50000, 'Wh')})
        app.tick(NOW, 0)
        self.assertEqual(app.energy_inputs['counters'], {'car': [150, NOW.isoformat()]})
        self.assertEqual(app.energy_inputs['counter_sources'], {'car': 'sensor:sensor.first_total+sensor:sensor.second_total'})
        ha.rows['sensor.second_total'] = state('unavailable', 'kWh')
        app.tick(NOW, 0)
        self.assertEqual(app.energy_inputs['counters'], {'car': None})

    def test_a_storage_that_takes_no_command_does_not_stop_the_readings_of_the_site(self):
        """The readings of the whole site are complete before the storage is commanded."""
        app, ha, _, _ = self.setup_fleet()
        app.set_armed(True)
        app.battery_driver.apply.side_effect = DeviceNotReady('sensor.battery_voltage')
        for second in range(0, 60, 5):
            now = NOW + timedelta(seconds=second)
            for row in ha.rows.values():
                row['last_reported'] = row['last_updated'] = now.isoformat()
            app.config.eos.plan.return_value['generated_at'] = now.isoformat()
            operate(app, 1, second)
            if app.battery_driver.apply.called:
                self.assertEqual(app.energy_inputs['time'], now.isoformat())
        self.assertTrue(app.battery_driver.apply.called)

    def test_a_cycle_that_fails_at_the_second_vehicle_hands_on_nothing_of_the_first_alone(self):
        """The first vehicle's own cycle knows its wallbox only: with its 2 kW for both, the 7 kW of the second
        one would be house consumption. The slices keep the cycle before, whose time they have already taken."""
        app, ha, _, _ = self.setup_fleet()
        first, second = (row['wallbox_parameters']['power'] for row in definitions())
        ha.rows[first].update(state='2000')
        ha.rows[second].update(state='7000')
        app.tick(NOW, 0)
        whole = app.energy_inputs
        self.assertEqual(whole['readings']['car'][0], 9000.0)
        later = NOW + timedelta(seconds=5)
        for row in ha.rows.values():
            row['last_reported'] = row['last_updated'] = later.isoformat()
        with patch.object(app.controllers[1][1], 'control_tick', side_effect=TimeoutError('wallbox write')):
            with self.assertRaises(TimeoutError):
                app.tick(later, 5)
        self.assertIs(app.energy_inputs, whole)
        self.assertEqual(app.device_counters['vehicles'], {'first': None, 'second': None})
        # The next whole cycle hands on both again.
        app.tick(later + timedelta(seconds=5), 10)
        self.assertEqual((app.energy_inputs['readings']['car'][0], app.energy_inputs['time']),
                         (9000.0, (later + timedelta(seconds=5)).isoformat()))

