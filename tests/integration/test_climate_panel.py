"""The heat area through the coordinator and the panel API with a real Home Assistant core.

Trial operation must compute without a single service call; ``on`` commands the device in a
context of its own, so its echo is no hand intervention; a fault in the heat area never stops
the rest of the control cycle.
"""
from datetime import datetime, timedelta, timezone
import importlib
import json
from unittest.mock import Mock, patch

from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.energy.control.climate import ClimateControl
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.eos.measurements import PRESENCE_KEY
from helpers.climate import HVAC_MODES, FAN_MODES, plan
from helpers.common import DEFAULTS
from helpers.homeassistant import HomeAssistantCase, WebSocketClient

HEAT = {'room_temperature_entity': 'sensor.room', 'outdoor_temperature_entity': 'sensor.outdoor'}
DEVICE = {'entity': 'climate.living', 'room_entity': 'sensor.room', 'occupancy_entity': 'binary_sensor.home',
          'fan_high': 'Max', 'fan_quiet': 'Min', 'manual_c': 21.0, 'hold_c': 16.0}


class HeatAreaCase(HomeAssistantCase):
    """A real controller around a real Home Assistant with one climate device and a room sensor."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = WebSocketClient(self.hass)
        self.app = Controller(Mock(), Configuration({**DEFAULTS, **HEAT}, Mock(), self.directory))
        self.app.tick = Mock()
        # The rated power EOS knows of the heat source; tests never reach a real EOS.
        self.app.config.eos = Mock(heat_source_power=Mock(return_value=None))
        self.coordinator = EnergyCoordinator(self.hass, self.entry, self.app)
        self.entry.runtime_data = self.coordinator
        self.calls = []
        self.echo = True
        for service in ('set_temperature', 'set_hvac_mode', 'set_fan_mode'):
            self.hass.services.async_register('climate', service, self.handle(service))
        self.device()
        self.room(19.0)
        self.hass.states.async_set('binary_sensor.home', 'on', {'device_class': 'occupancy'})

    def handle(self, service):
        async def run(call):
            self.calls.append((service, {key: value for key, value in call.data.items() if key != 'entity_id'}))
            if self.echo:
                state = self.hass.states.get('climate.living')
                attributes, mode = dict(state.attributes), state.state
                if service == 'set_temperature':
                    attributes['temperature'] = call.data['temperature']
                elif service == 'set_hvac_mode':
                    mode = call.data['hvac_mode']
                else:
                    attributes['fan_mode'] = call.data['fan_mode']
                self.hass.states.async_set('climate.living', mode, attributes, context=call.context)
        return run

    def device(self, state='heat', temperature=21.0, fan='Max'):
        self.hass.states.async_set('climate.living', state, {
            'friendly_name': 'Living room unit', 'hvac_modes': HVAC_MODES, 'fan_modes': FAN_MODES, 'fan_mode': fan,
            'temperature': temperature, 'min_temp': 16, 'max_temp': 30, 'target_temp_step': 1, 'supported_features': 1 | 8})

    def room(self, value):
        self.hass.states.async_set('sensor.room', str(value), {'unit_of_measurement': '°C', 'device_class': 'temperature'})

    def planned(self, power_w, target_c=21.0, age_s=0):
        """A heat plan as the controller keeps it after an EOS fetch."""
        now = datetime.now(timezone.utc)
        self.app.thermal = plan(power_w, target_c, at=now)
        self.app.thermal_at = now - timedelta(seconds=age_s)

    async def configure(self, mode):
        answer = await self.client.request('climate', {'devices': [DEVICE]})
        self.assertTrue(answer['success'], answer)
        answer = await self.client.request('climate', {'mode': mode})
        self.assertTrue(answer['success'], answer)
        return answer['result']

    async def cycle(self):
        snapshot = await self.poll(self.coordinator)
        return snapshot['climate']



class HeatArea(HeatAreaCase):
    async def test_trial_operation_computes_the_set_point_and_sends_nothing(self):
        self.planned(3000.0)
        await self.configure('shadow')
        view = await self.cycle()
        view = await self.cycle()
        device = view['devices'][0]
        self.assertEqual((view['mode'], device['status']), ('shadow', 'shadow'))
        self.assertEqual((device['wanted']['setpoint_c'], device['wanted']['reason']), (23.0, 'plan_boost'))
        self.assertIsNone(device['applied'])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.hass.states.get('climate.living').attributes['temperature'], 21.0)

    async def test_mode_on_commands_the_device_once_and_its_own_echo_is_not_a_hand_intervention(self):
        self.planned(3000.0)
        await self.configure('on')
        with patch('custom_components.eos_energiezentrale.energy.control.climate.STARTUP_GRACE_S', 0):
            for _ in range(4):
                view = await self.cycle()
        # Someone is home: the set point rises and the fan goes quiet (the occupancy sensor is on).
        self.assertEqual(self.calls, [('set_temperature', {'temperature': 23.0}), ('set_fan_mode', {'fan_mode': 'Min'})])
        self.assertEqual(view['devices'][0]['status'], 'following')
        self.assertIsNone(view['devices'][0]['paused_until'])

    async def test_a_change_by_hand_pauses_the_automation_and_is_visible(self):
        self.planned(3000.0)
        await self.configure('on')
        for _ in range(3):
            view = await self.cycle()
        self.assertEqual(view['devices'][0]['status'], 'following')
        self.device(temperature=26.0)
        self.calls.clear()
        view = await self.cycle()
        self.assertEqual(view['devices'][0]['status'], 'manual')
        self.assertTrue(view['devices'][0]['paused_until'])
        await self.cycle()
        self.assertEqual(self.calls, [])

    async def test_without_any_plan_the_manual_set_point_holds_after_the_start_grace(self):
        self.device(temperature=19.0, fan='Min')
        await self.configure('on')
        self.app.thermal, self.app.thermal_at = [], None
        view = await self.cycle()
        self.assertEqual(view['devices'][0]['status'], 'starting')
        self.assertEqual(self.calls, [])
        with patch('custom_components.eos_energiezentrale.energy.control.climate.STARTUP_GRACE_S', 0):
            view = await self.cycle()
        self.assertEqual(view['devices'][0]['wanted']['reason'], 'no_plan')
        self.assertEqual(self.calls, [('set_temperature', {'temperature': 21.0})])

    async def test_a_short_eos_failure_keeps_the_last_plan_until_its_age_limit(self):
        self.planned(3000.0)
        await self.configure('shadow')
        await self.cycle()
        # The controller drops its rows after a failed fetch; the service keeps the last good plan.
        self.app.thermal, self.app.thermal_at = [], None
        view = await self.cycle()
        self.assertEqual(view['devices'][0]['wanted']['reason'], 'plan_boost')
        with patch.object(self.coordinator.climate, 'fetched', datetime.now(timezone.utc) - timedelta(minutes=16)):
            view = await self.cycle()
        self.assertEqual(view['devices'][0]['wanted']['reason'], 'no_plan')

    async def test_a_fault_in_the_heat_area_never_stops_the_control_cycle(self):
        self.planned(3000.0)
        await self.configure('on')
        with patch.object(ClimateControl, 'step', side_effect=RuntimeError('boom /private')):
            view = await self.cycle()
        self.assertTrue(view['failed'])
        self.assertIsNone(self.app.climate_occupied)
        self.app.tick.assert_called()
        self.assertNotIn('private', json.dumps(self.coordinator.issue_log.diagnostics()))
        view = await self.cycle()
        self.assertNotIn('failed', view)

    async def test_presence_is_reported_to_the_controller_and_a_missing_eos_channel_is_said_so(self):
        await self.configure('off')
        self.app.eos_measurements.sent[PRESENCE_KEY] = (1.0, 0)
        view = await self.cycle()
        self.assertTrue(self.app.climate_occupied)
        self.assertEqual(view['presence'], {'state': 'sent', 'key': PRESENCE_KEY})
        self.assertEqual(self.calls, [])
        self.hass.states.async_set('binary_sensor.home', 'off', {})
        await self.cycle()
        self.assertIs(self.app.climate_occupied, False)
        self.app.eos_measurements.missing = frozenset({PRESENCE_KEY})
        with self.assertLogs('custom_components.eos_energiezentrale.coordinator', level='WARNING') as logs:
            view = await self.cycle()
        self.assertEqual(view['presence']['state'], 'channel_missing')
        self.assertTrue(any('climate_presence_channel_missing' in line for line in logs.output))
        self.app.eos_measurements.missing = frozenset()
        self.hass.states.async_set('binary_sensor.home', 'unavailable', {})
        view = await self.cycle()
        self.assertIsNone(self.app.climate_occupied)
        self.assertEqual(view['presence']['state'], 'unknown')

    async def test_the_panel_loads_candidates_and_the_saved_settings(self):
        self.hass.states.async_set('sensor.outdoor', '3', {'unit_of_measurement': '°C', 'device_class': 'temperature'})
        answer = await self.client.request('climate', {'load': True})
        result = answer['result']
        self.assertEqual((result['mode'], result['devices']), ('off', []))
        self.assertEqual([row['entity'] for row in result['candidates']['climate']], ['climate.living'])
        self.assertEqual(result['defaults']['room_entity'], 'sensor.room')
        self.assertEqual(result['defaults']['device']['gap_boost_k'], 4.0)
        self.assertIn('binary_sensor.home', [row['entity'] for row in result['candidates']['occupancy']])
        await self.cycle()
        result = (await self.client.request('climate', {'mode': 'shadow'}))['result']
        self.assertEqual([row['entity'] for row in result['candidates']['climate']], ['climate.living'])
        await self.configure('shadow')
        result = (await self.client.request('climate', {'load': True}))['result']
        self.assertEqual((result['mode'], [row['entity'] for row in result['devices']]), ('shadow', ['climate.living']))
        self.assertEqual(self.coordinator.data['climate']['mode'], 'shadow')

    async def test_a_new_device_starts_from_the_rated_power_of_the_eos_heat_source_when_it_is_known(self):
        eos = self.app.config.eos
        answer = await self.client.request('climate', {'load': True})
        defaults = answer['result']['defaults']
        self.assertEqual((defaults['nominal_source'], defaults['device']['nominal_w']), ('default', 2000.0))
        eos.heat_source_power.return_value = 1500.0
        defaults = (await self.client.request('climate', {'load': True}))['result']['defaults']
        self.assertEqual((defaults['nominal_source'], defaults['device']['nominal_w']), ('eos', 1500.0))
        # Saving settings answers with the value read at the last load: EOS is not asked for it.
        eos.heat_source_power.reset_mock()
        defaults = (await self.client.request('climate', {'devices': [DEVICE]}))['result']['defaults']
        self.assertEqual(defaults['device']['nominal_w'], 1500.0)
        eos.heat_source_power.assert_not_called()

    async def test_an_eos_that_cannot_tell_the_rated_power_leaves_the_built_in_default_and_the_panel_working(self):
        self.app.config.eos.heat_source_power.side_effect = OSError('EOS down /private')
        answer = await self.client.request('climate', {'load': True})
        self.assertTrue(answer['success'], answer)
        self.assertEqual(answer['result']['defaults']['nominal_source'], 'default')
        self.assertNotIn('private', json.dumps(answer))

    async def test_without_the_heat_pump_sensors_eos_is_not_asked_at_all(self):
        self.app.config.options = {**self.app.config.options, 'room_temperature_entity': '', 'outdoor_temperature_entity': ''}
        answer = await self.client.request('climate', {'load': True})
        self.assertTrue(answer['success'], answer)
        self.app.config.eos.heat_source_power.assert_not_called()

    async def test_settings_survive_a_restart_and_a_damaged_file_leaves_the_area_off(self):
        await self.configure('shadow')
        again = Controller(Mock(), Configuration({**DEFAULTS, **HEAT}, Mock(), self.directory))
        restarted = EnergyCoordinator(self.hass, self.entry, again)
        self.assertEqual(restarted.climate.control().mode, 'shadow')
        (self.directory / 'climate.json').write_text('{broken', encoding='utf-8')
        damaged = EnergyCoordinator(self.hass, self.entry, Controller(Mock(), Configuration({**DEFAULTS, **HEAT}, Mock(), self.directory)))
        self.assertEqual(damaged.climate.control().mode, 'off')
        self.assertTrue(damaged.climate.control().storage_error)
        self.assertEqual((self.directory / 'climate.json').read_text(encoding='utf-8'), '{broken')

    async def test_invalid_requests_are_rejected_with_a_fixed_reason_and_change_nothing(self):
        await self.configure('shadow')
        before = (self.directory / 'climate.json').read_text(encoding='utf-8')
        cases = (({'mode': 'maybe'}, 'invalid_mode', 'mode'), ({'devices': 'x'}, 'invalid_type', 'devices'),
                 ({'devices': [{**DEVICE, 'nominal_w': -5}]}, 'out_of_range', 'nominal_w'),
                 ({'devices': [{**DEVICE, 'secret': 1}]}, 'unknown_fields', 'devices'),
                 ({'devices': [DEVICE, DEVICE]}, 'duplicate_device', 'entity'),
                 ({'load': False}, 'invalid_type', ''), ({'load': True, 'mode': 'on'}, 'unknown_fields', ''), ({'other': 1}, 'unknown_fields', ''), ({}, 'unknown_fields', ''))
        for values, reason, fields in cases:
            with self.subTest(values=values):
                answer = await self.client.request('climate', values)
                self.assertEqual(answer['error']['code'], 'invalid_settings')
                self.assertEqual(answer['error']['translation_placeholders']['reason'], reason)
                self.assertEqual(answer['error']['translation_placeholders']['fields'], fields)
        self.assertEqual((self.directory / 'climate.json').read_text(encoding='utf-8'), before)
        self.assertEqual(self.calls, [])

    async def test_a_failing_save_is_reported_and_the_old_settings_stay(self):
        await self.configure('shadow')
        with patch('custom_components.eos_energiezentrale.energy.control.climate.save_json', side_effect=OSError('disk full')):
            answer = await self.client.request('climate', {'mode': 'on'})
        self.assertFalse(answer['success'])
        self.assertEqual(answer['error']['code'], 'change_unconfirmed')
        self.assertEqual((await self.client.request('climate', {'load': True}))['result']['mode'], 'shadow')

    async def test_a_test_double_instead_of_the_real_controller_has_no_heat_area(self):
        coordinator, _ = self.controller()
        answer = await self.client.request('climate', {'load': True})
        self.assertFalse(answer['success'])
        self.assertIsNone(coordinator.climate.step(datetime.now(timezone.utc), 0.0))


class HeatEntities(HeatAreaCase):
    """The select of the area and one set point sensor per device, added and removed with the devices."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.added = []
        self.sensor_module = importlib.import_module('custom_components.eos_energiezentrale.sensor')
        self.select_module = importlib.import_module('custom_components.eos_energiezentrale.select')

    def sensors(self):
        self.sensor_module.heat_device_sensors(self.hass, self.entry, self.coordinator, self.added.extend)
        return self.added

    async def test_the_select_changes_the_mode_and_logs_who_did_it(self):
        entities = []
        await self.select_module.async_setup_entry(self.hass, self.entry, entities.extend)
        select = next(entity for entity in entities if entity.translation_key == 'heat_control')
        await self.cycle()
        self.assertEqual((select.current_option, select.options, select.available), ('off', ['off', 'shadow', 'on'], True))
        with self.assertLogs('custom_components.eos_energiezentrale.bridge.climate', 'INFO') as logs:
            await select.async_select_option('shadow')
        self.assertIn('Control changed: area=heat mode=shadow source=entity:system', '\n'.join(logs.output))
        self.assertEqual(select.current_option, 'shadow')
        with self.assertRaises(ValueError):
            await select.async_select_option('maybe')
        self.assertEqual(self.coordinator.data['climate']['mode'], 'shadow')

    async def test_a_sensor_per_device_shows_the_wanted_set_point_in_trial_operation(self):
        self.planned(3000.0)
        await self.cycle()
        sensors = self.sensors()
        self.assertEqual(sensors, [])
        await self.configure('shadow')
        await self.cycle()
        self.coordinator.async_update_listeners()
        self.assertEqual([sensor.device for sensor in sensors], ['living'])
        sensor = sensors[0]
        self.assertEqual((sensor.unique_id, sensor.translation_key, sensor.translation_placeholders),
                         (f'{self.entry.entry_id}_heat_device_living', 'heat_device', {'device': 'Living'}))
        self.assertEqual(sensor.native_value, 23.0)
        self.assertEqual(sensor.extra_state_attributes, {
            'mode': 'shadow', 'status': 'shadow', 'reason': 'plan_boost', 'planned_w': 3000.0, 'plan_basis': 'heat',
            'protecting': True, 'room_c': 19.0, 'fan_mode': 'Min', 'hvac_mode': 'heat', 'climate_entity': 'climate.living'})
        self.assertTrue(sensor.available)
        # A second change of the same device list adds nothing twice.
        self.coordinator.async_update_listeners()
        self.assertEqual(len(sensors), 1)

    async def test_the_sensor_is_unknown_while_the_area_is_off_and_gone_with_its_device(self):
        from homeassistant.helpers import device_registry as dr, entity_registry as er
        dr.async_setup(self.hass)
        await dr.async_load(self.hass, load_empty=True)
        registry = er.async_get(self.hass)
        await registry.async_load(load_empty=True)
        await self.configure('shadow')
        await self.cycle()
        sensors = self.sensors()
        sensors[0].entity_id = registry.async_get_or_create(
            'sensor', 'eos_energiezentrale', sensors[0].unique_id, suggested_object_id='heat_living').entity_id
        await self.client.request('climate', {'mode': 'off'})
        self.assertIsNone(sensors[0].native_value)
        self.assertTrue(sensors[0].available)
        self.assertEqual(sensors[0].extra_state_attributes, {'mode': 'off'})
        await self.client.request('climate', {'devices': []})
        self.coordinator.async_update_listeners()
        self.assertIsNone(registry.async_get(sensors[0].entity_id))
        self.assertFalse(sensors[0].available)
