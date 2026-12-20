"""The controller fetches the EOS heat pump plan with the forecast and reports why it is missing."""
from datetime import timedelta
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.eos.thermal import Thermal
from custom_components.eos_energiezentrale.energy.views.status import view_state
from helpers.common import NOW, temporary_project_directory

HEAT = {'room_temperature_entity': 'sensor.room', 'outdoor_temperature_entity': 'sensor.outdoor'}


def thermal(warnings=()):
    begin = NOW.replace(minute=0, second=0, microsecond=0)
    plan = [{'zone_id': 'zone1', 'valid_until': (NOW + timedelta(minutes=20)).isoformat(), 'intervals': [
        {'start_datetime': (begin + timedelta(minutes=15 * k)).isoformat(),
         'end_datetime': (begin + timedelta(minutes=15 * (k + 1))).isoformat(),
         'min_temperature_c': 20.0, 'target_temperature_c': 21.5, 'max_temperature_c': 24.0} for k in range(8)]}]
    solution = {'start_datetime': begin.isoformat(), 'interval_seconds': 900,
                'controls': {'heatpump1_heat_w': [3000.0] * 8}, 'warnings': list(warnings)}
    return plan, solution


class ThermalPlan(unittest.TestCase):
    def controller(self, options=HEAT):
        directory = self.enterContext(temporary_project_directory())
        config = Configuration({**DEFAULTS, **options}, Mock(), directory)
        config.eos = Mock()
        config.eos.solution.return_value = {}
        config.eos.health.return_value = {}
        config.eos.thermal.return_value = thermal()
        return Controller(Mock(), config), config.eos

    def notices(self, app):
        return {row['code']: row['message'] for row in
                view_state({'errors': app.errors, 'error_details': app.error_details}, NOW)['notices']}

    def test_the_plan_is_fetched_with_the_forecast_and_joins_its_rows(self):
        app, eos = self.controller()
        app.update_eos(NOW, 1000)
        eos.thermal.assert_called_once_with()
        self.assertTrue(app.forecast)
        self.assertTrue(all(row['room_target'] == 21.5 and row['heat_planned'] == 3000.0 for row in app.forecast))
        self.assertNotIn('thermal', app.errors)

    def test_the_electrical_plan_of_the_same_run_joins_the_rows_and_a_plain_pair_still_works(self):
        app, _ = self.controller()
        plan, solution = thermal()
        begin = NOW.replace(minute=0, second=0, microsecond=0)
        app.apply_eos_thermal(Thermal(plan, solution, {begin + timedelta(minutes=15 * k): 600.0 + k for k in range(8)}), NOW)
        self.assertTrue(app.thermal and all(600.0 <= row['electric_planned'] < 608.0 for row in app.thermal))
        self.assertTrue(all(row['electric_planned'] >= 600.0 for row in app.forecast if 'electric_planned' in row))
        self.assertTrue(all(row['heat_planned'] == 3000.0 for row in app.thermal))
        # The next plan without the series drops the electrical values: nothing stale is kept.
        app.apply_eos_thermal(Thermal(plan, solution), NOW + timedelta(minutes=1))
        self.assertTrue(app.thermal and all('electric_planned' not in row for row in app.thermal))
        app.apply_eos_thermal((plan, solution), NOW + timedelta(minutes=2))
        self.assertTrue(app.thermal and all('electric_planned' not in row for row in app.thermal))
        self.assertTrue(all('electric_planned' not in row for row in app.forecast))

    def test_the_time_of_the_last_good_plan_is_kept_for_the_heat_area_and_cleared_without_a_plan(self):
        app, _ = self.controller()
        self.assertIsNone(app.thermal_at)
        app.apply_eos_thermal(thermal(), NOW)
        self.assertEqual(app.thermal_at, NOW)
        app.apply_eos_thermal(None, NOW + timedelta(minutes=1), HTTPError('http://eos', 500, 'error', {}, None))
        self.assertIsNone(app.thermal_at)
        app.apply_eos_thermal(thermal(), NOW + timedelta(minutes=2))
        app.apply_eos_thermal(None, NOW + timedelta(minutes=3))
        self.assertIsNone(app.thermal_at)

    def test_without_heat_sensors_nothing_is_fetched(self):
        app, eos = self.controller(options={})
        app.update_eos(NOW, 1000)
        eos.thermal.assert_not_called()
        self.assertEqual(app.forecast, [])

    def test_a_missing_plan_is_a_notice_with_its_fixed_cause_and_is_resolved(self):
        app, _ = self.controller()
        warning = {'code': 'thermal_not_planned', 'devices': ['heatpump1'],
                   'message': 'The delivered heat of heatpump1 cannot be inferred from its electric power (54 W)'}
        app.apply_eos_thermal(thermal([warning]), NOW)
        self.assertEqual(app.error_details['thermal']['reason'], 'thermal_heat_inference')
        self.assertNotIn('54', str(app.error_details))
        self.assertEqual(self.notices(app)['thermal'], 'notice.thermal_heat_inference')
        app.apply_eos_thermal(thermal(), NOW + timedelta(minutes=1))
        self.assertNotIn('thermal', app.errors)

    def test_a_failed_fetch_drops_the_plan_and_an_eos_without_thermal_planning_reports_nothing(self):
        app, _ = self.controller()
        app.apply_eos_thermal(thermal(), NOW)
        app.apply_eos_thermal(None, NOW, HTTPError('http://eos', 500, 'error', {}, None))
        self.assertEqual(app.forecast, [])
        self.assertEqual(self.notices(app)['thermal'], 'notice.thermal')
        app.apply_eos_thermal(None, NOW)
        self.assertNotIn('thermal', app.errors)
        self.assertEqual(app.forecast, [])
