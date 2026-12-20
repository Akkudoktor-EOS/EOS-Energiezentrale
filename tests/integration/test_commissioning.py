"""EOS commissioning from the panel: review first, only with control off, no plan of the old configuration."""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock, patch

from homeassistant.core import State

from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from helpers.common import DEFAULTS, instruction
from custom_components.eos_energiezentrale.bridge.heat_history import slots
from custom_components.eos_energiezentrale.energy.heating.curves import line
from custom_components.eos_energiezentrale.energy.heating.presets import profile
from custom_components.eos_energiezentrale.energy.heating.room_model import cop
from custom_components.eos_energiezentrale.energy.eos.measurements import HEAT_POWER_KEY, OUTDOOR_KEY, ROOM_KEY
from helpers.eos_setup import Backend, ohmrakel42_api
from helpers.heating import simulate
from helpers.homeassistant import HomeAssistantCase, WebSocketClient

SETUP_REQUEST = 'custom_components.eos_energiezentrale.energy.eos.setup.request'
HISTORY = 'custom_components.eos_energiezentrale.bridge.heat_history.'
COMMISSIONING = 'custom_components.eos_energiezentrale.bridge.commissioning.'
ENTITIES = {'room_temperature_entity': 'sensor.room', 'outdoor_temperature_entity': 'sensor.outdoor',
            'heat_entity': 'sensor.heat_pump_power'}


class Commissioning(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app = Controller(Mock(), Configuration(dict(DEFAULTS), Mock(), self.directory))
        self.coordinator = EnergyCoordinator(self.hass, self.entry, self.app)
        self.entry.runtime_data = self.coordinator
        self.client = WebSocketClient(self.hass)
        self.backend = Backend()
        patcher = patch(SETUP_REQUEST, side_effect=self.backend.request)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def review(self):
        loaded = await self.client.request('eos_setup', {'operation': 'load'})
        draft = {**loaded['result']['draft'], 'latitude': 48.1, 'longitude': 11.5}
        return await self.client.request('eos_setup', {'operation': 'preview', 'draft': draft})

    def writes(self):
        return [path for method, path, _ in self.backend.calls if method == 'PUT']

    def accept_plan(self, generated_at):
        now = datetime.now(timezone.utc)
        self.app.apply_eos_plan({'generated_at': generated_at.isoformat(),
                                 'instructions': [instruction(now, 'NON_EXPORT')]}, now)

    async def test_loading_and_reviewing_never_write_to_eos_and_hide_its_credentials(self):
        preview = await self.review()
        self.assertTrue(preview['success'])
        self.assertTrue(preview['result']['token'])
        self.assertEqual(self.writes(), [])
        self.assertNotIn('secret', json.dumps(preview))

    async def test_an_applied_configuration_discards_every_eos_state_of_the_previous_one(self):
        before = datetime.now(timezone.utc) - timedelta(seconds=5)
        self.accept_plan(before)
        self.app.battery_limits_confirmed = (20, 100, 4760, 4760)
        self.app.goal_at = before
        revision = self.app.goal_sync_revision
        self.assertTrue(self.app.resource_plans)
        token = (await self.review())['result']['token']
        answer = await self.client.request('eos_setup', {'operation': 'apply', 'token': token, 'confirm': True})
        self.assertTrue(answer['success'], answer)
        self.assertEqual(self.writes(), ['/v1/config', '/v1/config/file'])
        self.assertEqual(self.app.resource_plans, {})
        self.assertIsNone(self.app.battery_limits_confirmed)
        self.assertIsNone(self.app.goal_at)
        self.assertEqual(self.app.goal_sync_revision, revision + 1)
        # A plan EOS computed before the new configuration is never used, also after a restart.
        self.accept_plan(before)
        self.assertEqual(self.app.resource_plans, {})
        self.assertEqual(self.app.error_details['eos']['reason'], 'setup_plan_pending')
        restarted = Controller(Mock(), Configuration(dict(DEFAULTS), Mock(), self.directory))
        now = datetime.now(timezone.utc)
        restarted.apply_eos_plan({'generated_at': before.isoformat(), 'instructions': [instruction(now)]}, now)
        self.assertEqual(restarted.resource_plans, {})
        self.accept_plan(datetime.now(timezone.utc))
        self.assertTrue(self.app.resource_plans)

    def configure(self, **options):
        self.coordinator.app = self.app = Controller(
            Mock(), Configuration({**DEFAULTS, **options}, Mock(), self.directory))

    async def loaded_devices(self):
        return (await self.client.request('eos_setup', {'operation': 'load'}))['result']['draft']['devices']

    async def test_the_wizard_describes_the_storage_of_the_device_list(self):
        battery = {'id': 'one', 'name': 'One', 'kind': 'battery', 'plugin': 'fronius',
                   'parameters': {}, 'capacity_wh': 19000, 'charge_w': 2100, 'discharge_w': 2700}
        self.configure(devices=json.dumps([battery]), battery_charge_w=1500, battery_discharge_w=0)
        storage = (await self.loaded_devices())[0]
        self.assertEqual(storage['capacity_wh'], 19000)
        self.assertEqual(storage['locked'], ['capacity_wh', 'charge_w', 'discharge_w'])
        # The power is the common limit: control multiplies the EOS factors with it, and the
        # running synchronisation sends the same values. No substitute for a switched-off direction.
        self.assertEqual((storage['charge_w'], storage['discharge_w']), (1500, 0))
        self.assertEqual(self.app.battery_limits_request()[3:] or (1500, 0), (1500, 0))

    async def test_a_device_list_without_storage_configures_no_eos_battery(self):
        inverter = {'id': 'roof', 'name': 'Roof', 'kind': 'inverter', 'plugin': 'generic',
                    'parameters': {'solar': 'sensor.pv', 'inverter_ac': 'sensor.ac'}, 'grid_source': False}
        for devices in ([], [inverter]):
            with self.subTest(devices=len(devices)):
                self.configure(devices=json.dumps(devices), wallbox_type='none')
                self.assertEqual([row['kind'] for row in await self.loaded_devices()], [])

    async def test_eos_may_charge_a_new_vehicle_at_a_charger_without_limit_synchronisation(self):
        token = (await self.review())['result']['token']
        await self.client.request('eos_setup', {'operation': 'apply', 'token': token, 'confirm': True})
        rates = self.backend.current['devices']['electric_vehicles']['ev1']['charge_rates']
        vehicle = self.backend.current['devices']['electric_vehicles']['ev1']
        self.assertEqual((rates[0], len(rates)), (0, 12))
        # Each rate times the planned power is a whole current from 6 A, as control converts it;
        # the highest is the full power control releases.
        power = vehicle['profile_adjustment']['max_charge_power_w']
        self.assertEqual([round(rate * power / 690, 6) for rate in rates[1:]], list(range(6, 17)))
        self.assertEqual((rates[-1], power), (1, 16 * 3 * 230))

    async def test_applying_requires_released_control_and_an_explicit_confirmation(self):
        token = (await self.review())['result']['token']
        self.app.armed = True
        answer = await self.client.request('eos_setup', {'operation': 'apply', 'token': token, 'confirm': True})
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'setup_control_active')
        self.app.armed = False
        answer = await self.client.request('eos_setup', {'operation': 'apply', 'token': token, 'confirm': 'yes'})
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'invalid_type')
        answer = await self.client.request('eos_setup', {'operation': 'apply', 'token': 'forged', 'confirm': True})
        self.assertFalse(answer['success'])
        self.assertEqual(self.writes(), [])

    async def test_a_failed_save_is_reported_and_old_plans_stay_rejected(self):
        before = datetime.now(timezone.utc) - timedelta(seconds=5)
        token = (await self.review())['result']['token']
        self.backend.fail_save = True
        answer = await self.client.request('eos_setup', {'operation': 'apply', 'token': token, 'confirm': True})
        self.assertFalse(answer['success'])
        self.assertNotIn('private server response', json.dumps(answer))
        # The configuration may already be active in EOS; a plan of the old one must not return.
        self.accept_plan(before)
        self.assertEqual(self.app.resource_plans, {})


class RoomModelEstimate(HomeAssistantCase):
    """Building parameters from the recorder's five-minute statistics; nothing is written."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app = Controller(Mock(), Configuration({**DEFAULTS, **ENTITIES}, Mock(), self.directory))
        self.entry.runtime_data = EnergyCoordinator(self.hass, self.entry, self.app)
        self.client = WebSocketClient(self.hass)
        self.backend = Backend()
        ohmrakel42_api(self.backend)
        patcher = patch(SETUP_REQUEST, side_effect=self.backend.request)
        patcher.start()
        self.addCleanup(patcher.stop)
        loaded = await self.client.request('eos_setup', {'operation': 'load'})
        self.heat = {**loaded['result']['draft']['heat'], 'enabled': True, 'model': 'wolf_cha07'}

    def statistics(self, end):
        """Recorder means of a simulated house, converted back to the heat pump's electrical power."""
        room, outdoor, heat = simulate(days=3)
        device = profile('wolf_cha07')
        curve = {'design_outdoor_temperature_c': -14, 'heating_limit_outdoor_temperature_c': 16,
                 'min_flow_temperature_c': 25, 'max_flow_temperature_c': 45, 'reference_room_temperature_c': 20,
                 'room_target_correction_gain': 1}
        first = int(end.timestamp()) // 300 * 300 - len(room) * 300
        rows = {entity: [] for entity in ENTITIES.values()}
        for k, (r, o, h) in enumerate(zip(room, outdoor, heat)):
            electric = h / cop(device['cop_points'], o, line(curve, o, 21)) + 13 if h else 13
            for entity, value in zip(ENTITIES.values(), (r, o, electric)):
                rows[entity].append({'start': float(first + k * 300), 'mean': value})
        return rows

    async def estimate(self, rows):
        recorder = Mock()
        recorder.async_add_executor_job = self.hass.async_add_executor_job
        with patch(HISTORY + 'get_instance', return_value=recorder), \
                patch(HISTORY + 'statistics_during_period', return_value=rows) as statistics:
            answer = await self.client.request('eos_setup', {'operation': 'room_model', 'heat': self.heat})
        return answer, statistics

    async def test_the_estimate_reads_converted_five_minute_means_and_writes_nothing(self):
        answer, statistics = await self.estimate(self.statistics(datetime.now(timezone.utc)))
        self.assertTrue(answer['success'], answer)
        result = answer['result']
        self.assertEqual(set(result['model_parameters']), {
            'room_loss_per_hour', 'room_mass_exchange_per_hour', 'mass_capacity_ratio', 'heat_gain_kelvin_per_kwh'})
        self.assertLess(result['mae_c'], 0.75)
        _, start, end, entities, period, units, types = statistics.call_args.args
        self.assertEqual((entities, period, types), (set(ENTITIES.values()), '5minute', {'mean'}))
        self.assertEqual(units, {'power': 'W', 'temperature': '°C'})
        self.assertEqual(end - start, timedelta(days=7))
        self.assertEqual(self.writes(), [])
        self.assertNotIn('sensor.', json.dumps(answer))

    async def test_the_estimate_reads_the_hot_water_state_over_the_same_week(self):
        self.app.config.options.update(heat_dhw_entity='sensor.valve', heat_dhw_state='warmwasser')
        recorder = Mock()
        recorder.async_add_executor_job = self.hass.async_add_executor_job
        with patch(HISTORY + 'get_instance', return_value=recorder), \
                patch(HISTORY + 'statistics_during_period', return_value=self.statistics(datetime.now(timezone.utc))), \
                patch(HISTORY + 'state_changes_during_period', return_value={}) as changes:
            answer = await self.client.request('eos_setup', {'operation': 'room_model', 'heat': self.heat})
        self.assertTrue(answer['success'], answer)
        _, start, end, entity = changes.call_args.args
        self.assertEqual((entity, end - start), ('sensor.valve', timedelta(days=7)))
        self.assertNotIn('sensor.', json.dumps(answer))

    async def test_missing_statistics_or_recorder_name_the_option_not_the_entity(self):
        rows = self.statistics(datetime.now(timezone.utc))
        rows['sensor.outdoor'] = [{'start': row['start'], 'mean': None} for row in rows['sensor.outdoor']]
        answer, _ = await self.estimate(rows)
        error = answer['error']['translation_placeholders']
        self.assertEqual((error['reason'], error['fields']), ('heat_history_missing', 'outdoor_temperature_entity'))
        self.assertNotIn('sensor.', json.dumps(answer))
        with patch(HISTORY + 'get_instance', side_effect=KeyError('recorder')):
            answer = await self.client.request('eos_setup', {'operation': 'room_model', 'heat': self.heat})
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'heat_history_missing')

    async def test_the_estimate_needs_released_control_and_all_three_sensors(self):
        self.app.armed = True
        answer, statistics = await self.estimate({})
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'setup_control_active')
        statistics.assert_not_called()
        self.app.armed = False
        del self.app.config.options['heat_entity']
        answer, statistics = await self.estimate({})
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'heat_sensors_missing')
        statistics.assert_not_called()

    def writes(self):
        return [path for method, path, _ in self.backend.calls if method == 'PUT']


class HeatHistory(HomeAssistantCase):
    """Recorded state changes of the heat pump sensors, sent to EOS where EOS has no sample."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app = Controller(Mock(), Configuration({**DEFAULTS, **ENTITIES}, Mock(), self.directory))
        self.entry.runtime_data = EnergyCoordinator(self.hass, self.entry, self.app)
        self.client = WebSocketClient(self.hass)
        self.backend = Backend()
        self.backend.measurement_keys = [ROOM_KEY, OUTDOOR_KEY, HEAT_POWER_KEY]
        patcher = patch(SETUP_REQUEST, side_effect=self.backend.request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def states(self, now):
        """Room in °F with an outage, outdoor in °C, power in kW."""
        start = now - timedelta(hours=24)

        def state(entity, value, unit, minutes):
            at = start + timedelta(minutes=minutes)
            return State(entity, value, {'unit_of_measurement': unit}, last_changed=at, last_updated=at)
        return {
            'sensor.room': [state('sensor.room', '69.8', '°F', -5), state('sensor.room', 'unavailable', '°F', 60),
                            state('sensor.room', '71.6', '°F', 120)],
            'sensor.outdoor': [state('sensor.outdoor', '2.5', '°C', 0)],
            'sensor.heat_pump_power': [state('sensor.heat_pump_power', '0.85', 'kW', 0)],
        }

    # A fixed clock half a minute past a full minute, so the minute grid does not depend on the test's timing.
    NOW = datetime.now(timezone.utc).replace(second=30, microsecond=0)

    async def send(self, states):
        recorder = Mock()
        recorder.async_add_executor_job = self.hass.async_add_executor_job
        clock = Mock(wraps=datetime)
        clock.now.return_value = self.NOW
        with patch(COMMISSIONING + 'datetime', clock), patch(HISTORY + 'get_instance', return_value=recorder), \
                patch(HISTORY + 'state_changes_during_period',
                      side_effect=lambda hass, start, end, entity, **_: {entity: states.get(entity, [])}) as history:
            answer = await self.client.request('eos_setup', {'operation': 'heat_history'})
        return answer, history

    async def test_recorded_minutes_are_converted_and_only_gaps_in_eos_are_filled(self):
        now = self.NOW
        live = (now - timedelta(minutes=10)).isoformat()
        self.backend.measurements[ROOM_KEY] = {live: 22.0}
        with self.assertLogs('custom_components.eos_energiezentrale.bridge.commissioning', 'INFO') as logs:
            answer, history = await self.send(self.states(now))
        self.assertTrue(answer['success'], answer)
        sent = answer['result']['sent']
        # Room: 60 minutes before the outage, then held for three hours; the live sample stays as it is.
        self.assertEqual(sent['room'], 60 + 180)
        self.assertEqual((sent['outdoor'], sent['power']), (180, 180))
        room = self.backend.measurements[ROOM_KEY]
        self.assertEqual(room[live], 22.0)
        self.assertEqual(set(room.values()), {21.0, 22.0})
        self.assertEqual(set(self.backend.measurements[HEAT_POWER_KEY].values()), {850.0})
        self.assertEqual({call.args[3] for call in history.call_args_list}, set(ENTITIES.values()))
        self.assertNotIn('sensor.', json.dumps(answer) + ''.join(logs.output))
        self.assertNotIn('21.0', ''.join(logs.output))

    async def test_minutes_of_hot_water_charging_are_sent_without_zone_power(self):
        now = self.NOW
        self.app.config.options.update(heat_dhw_entity='sensor.valve', heat_dhw_state='warmwasser')
        start = now - timedelta(hours=24)

        def valve(state, minutes):
            at = start + timedelta(minutes=minutes)
            return State('sensor.valve', state, {}, last_changed=at, last_updated=at)
        states = {**self.states(now), 'sensor.valve': [valve('Heizen', 0), valve('warmwasser', 10), valve('Heizen', 40)]}
        answer, history = await self.send(states)
        self.assertTrue(answer['success'], answer)
        power = list(self.backend.measurements[HEAT_POWER_KEY].values())
        self.assertEqual((power.count(0.0), power.count(850.0)), (30, 150))
        self.assertIn('sensor.valve', {call.args[3] for call in history.call_args_list})
        # The room temperature is unaffected by hot water charging.
        self.assertNotIn(0.0, self.backend.measurements[ROOM_KEY].values())

    async def test_missing_history_keys_or_sensors_name_the_cause(self):
        now = self.NOW
        states = self.states(now)
        answer, _ = await self.send({**states, 'sensor.outdoor': []})
        error = answer['error']['translation_placeholders']
        self.assertEqual((error['reason'], error['fields']), ('heat_history_missing', 'outdoor_temperature_entity'))
        self.backend.measurement_keys = [HEAT_POWER_KEY]
        answer, _ = await self.send(states)
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'heat_keys_missing')
        self.assertEqual(self.backend.measurements, {})
        del self.app.config.options['room_temperature_entity']
        answer, history = await self.send(states)
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'heat_sensors_missing')
        history.assert_not_called()


def test_recorder_slots_are_aligned_trimmed_and_drop_implausible_means():
    end = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    start = end - timedelta(minutes=30)
    at = [start.timestamp() + k * 300 for k in range(6)]
    rows = {'sensor.room': [{'start': at[1], 'mean': 20.5}, {'start': at[2], 'mean': 99.0}],
            'sensor.outdoor': [{'start': at[2], 'mean': 3.0}, {'start': at[3], 'mean': float('nan')}],
            'sensor.heat_pump_power': [{'start': at[3], 'mean': 800.0}, {'start': at[4], 'mean': -5.0}]}
    entities = dict(zip(('room', 'outdoor', 'power'), ENTITIES.values()))
    assert slots(rows, entities, start, end) == [
        ('2026-12-09T11:35+00:00', 20.5, None, None),
        ('2026-12-09T11:40+00:00', None, 3.0, None),
        ('2026-12-09T11:45+00:00', None, None, 800.0)]


def test_recorder_slots_carry_the_metered_heat_and_need_no_meter_statistics():
    end = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    start = end - timedelta(minutes=10)
    at = [start.timestamp() + k * 300 for k in range(2)]
    rows = {'sensor.room': [{'start': at[0], 'mean': 20.5}, {'start': at[1], 'mean': 20.6}],
            'sensor.outdoor': [{'start': at[0], 'mean': 3.0}],
            'sensor.heat_pump_power': [{'start': at[0], 'mean': 800.0}],
            'sensor.heat_meter': [{'start': at[0], 'mean': 3200.0}, {'start': at[1], 'mean': -900.0}]}
    entities = {**dict(zip(('room', 'outdoor', 'power'), ENTITIES.values())), 'thermal': 'sensor.heat_meter'}
    assert slots(rows, entities, start, end) == [
        ('2026-12-09T11:50+00:00', 20.5, 3.0, 800.0, 3200.0),
        ('2026-12-09T11:55+00:00', 20.6, None, None, -900.0)]
    del rows['sensor.heat_meter']
    assert slots(rows, entities, start, end)[0] == ('2026-12-09T11:50+00:00', 20.5, 3.0, 800.0, None)


def test_recorder_slots_count_only_the_power_and_heat_outside_hot_water_charging():
    end = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    start = end - timedelta(minutes=10)
    at = [start.timestamp() + k * 300 for k in range(2)]
    rows = {'sensor.room': [{'start': at[0], 'mean': 20.5}, {'start': at[1], 'mean': 20.6}],
            'sensor.outdoor': [{'start': at[0], 'mean': 3.0}, {'start': at[1], 'mean': 3.0}],
            'sensor.heat_pump_power': [{'start': at[0], 'mean': 800.0}, {'start': at[1], 'mean': 2400.0}],
            'sensor.heat_meter': [{'start': at[0], 'mean': 3200.0}, {'start': at[1], 'mean': 7000.0}]}
    entities = {**dict(zip(('room', 'outdoor', 'power'), ENTITIES.values())), 'thermal': 'sensor.heat_meter'}
    assert slots(rows, entities, start, end, {int(at[0]): 0.25, int(at[1]): 1.0}) == [
        ('2026-12-09T11:50+00:00', 20.5, 3.0, 600.0, 2400.0),
        ('2026-12-09T11:55+00:00', 20.6, 3.0, 0.0, 0.0)]
