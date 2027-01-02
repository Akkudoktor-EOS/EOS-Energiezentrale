"""A clear finding of the measurement check is named when the control starts and confirmed once; it never locks it."""
import asyncio
from datetime import datetime, timedelta, timezone
import json

from homeassistant.exceptions import HomeAssistantError

from custom_components.eos_energiezentrale.bridge import measurement_check
from custom_components.eos_energiezentrale.config_flow import OptionsFlow
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError
from custom_components.eos_energiezentrale.switch import EnergySwitch

from helpers.forms import form_fields
from helpers.homeassistant import HomeAssistantCase, WebSocketClient
from helpers.measurement_week import scaled, week
from unittest.mock import patch

CONFIRMED = 'measurement_check.json'


class Confirmation(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = WebSocketClient(self.hass)
        # On the equator the sun is up from 6 to 18 o'clock UTC, as in the generated week.
        self.hass.config.latitude, self.hass.config.longitude = 0.0, 0.0
        await self.hass.config.async_set_time_zone('UTC')
        self.coordinator, self.app = self.controller()

    def recorder(self, **factors):
        """The recorder of a week that ends now with the grid sensor of the person (``grid=-1``: reversed)."""
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=7)
        hours = scaled(week(False, start=start), **factors)
        sensors = self.coordinator.measurement_check.sensors()
        names = {'solar': sensors.solar, 'grid': sensors.grid, 'house': sensors.house}
        rows = {entity: [{'start': hour.start.timestamp(), 'mean': getattr(hour, key)} for hour in hours]
                for key, entity in names.items()}

        async def read(hass, entities, begin, end):
            return rows
        return patch.object(measurement_check, 'read_statistics', read)

    async def checked(self, **factors):
        with self.recorder(**factors):
            await self.coordinator.measurement_check.run()
        return self.coordinator.measurement_check.view()

    def file(self):
        return self.directory / CONFIRMED

    async def test_a_reversed_grid_sensor_is_a_clear_finding_in_the_snapshot_that_is_not_confirmed_yet(self):
        view = await self.checked(grid=-1)
        self.assertEqual((view['status'], view['clear'], view['confirmed']), ('finding', True, False))
        self.assertEqual([item['code'] for item in view['findings']], ['grid_sign'])
        self.assertEqual(self.coordinator.data['measurement_check']['findings'][0]['code'], 'grid_sign')

    async def test_a_meter_that_counts_export_as_positive_is_checked_with_the_sign_turned(self):
        self.app.config.options['grid_power_sign'] = 'export_positive'
        view = await self.checked(grid=-1)
        self.assertEqual((view['status'], view['clear'], view['findings']), ('ok', False, []))
        # Without the option the same sensor is a clear finding.
        self.app.config.options['grid_power_sign'] = 'import_positive'
        self.assertEqual((await self.checked(grid=-1))['findings'][0]['code'], 'grid_sign')

    async def test_without_a_finding_the_control_starts_as_before(self):
        view = await self.checked()
        self.assertEqual((view['status'], view['clear']), ('ok', False))
        await self.coordinator.async_change(enabled=True)
        self.app.set_armed.assert_called_once_with(True)
        self.assertFalse(self.file().exists())

    async def test_stopping_the_integration_ends_a_running_check(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(*_args, **_kwargs):
            started.set()
            await release.wait()

        check = self.coordinator.measurement_check
        check.started -= measurement_check.START_DELAY_S
        with patch.object(measurement_check, 'async_check', slow):
            check.schedule()
            task = check.task
            try:
                await asyncio.wait_for(started.wait(), 5)
                await self.coordinator.async_stop()
                await asyncio.wait({task}, timeout=2)
                self.assertTrue(task.cancelled())
            finally:
                release.set()

    async def test_before_the_first_check_nothing_is_asked(self):
        self.assertIsNone(self.coordinator.measurement_check.view())
        await self.coordinator.async_change(enabled=True)
        self.app.set_armed.assert_called_once_with(True)

    async def test_a_clear_finding_must_be_confirmed_once_and_the_control_is_not_locked(self):
        await self.checked(grid=-1)
        with self.assertRaises(BackendError) as raised:
            await self.coordinator.async_change(enabled=True)
        self.assertEqual(raised.exception.reason, 'measurement_check_unconfirmed')
        self.app.set_armed.assert_not_called()
        self.assertFalse(self.file().exists())
        # The confirmation lets the control start, and it is remembered for exactly these findings ...
        await self.coordinator.async_change(enabled=True, confirm_measurement_check=True)
        self.app.set_armed.assert_called_once_with(True)
        self.assertIn('grid_sign', json.loads(self.file().read_text(encoding='utf-8'))['confirmed'])
        self.assertTrue(self.coordinator.measurement_check.view()['confirmed'])
        # ... so the next start, even of a single area, does not ask again.
        await self.coordinator.async_change(enabled=False)
        await self.coordinator.async_change(control={'battery': True})
        self.app.set_control.assert_called_once_with(battery=True)

    async def test_shadow_mode_starts_no_control_so_nothing_is_asked_or_confirmed(self):
        await self.checked(grid=-1)
        await self.coordinator.async_change(control={'battery': 'shadow'})
        self.app.set_control.assert_called_once_with(battery='shadow')
        self.assertFalse(self.file().exists())
        answer = await self.client.request('control', {'vehicle': 'shadow'})
        self.assertEqual(answer['result'], {'ok': True})
        self.assertFalse(self.file().exists())
        # Going on from there is asked as before.
        answer = await self.client.request('control', {'battery': True})
        self.assertEqual(answer['error']['code'], 'invalid_settings')
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'measurement_check_unconfirmed')

    async def test_switching_off_is_never_asked(self):
        await self.checked(grid=-1)
        await self.coordinator.async_change(enabled=False)
        await self.coordinator.async_change(control={'battery': False})
        self.app.set_armed.assert_called_once_with(False)

    async def test_the_confirmation_survives_a_restart_and_a_different_finding_is_asked_again(self):
        await self.checked(grid=-1)
        await self.coordinator.async_change(enabled=True, confirm_measurement_check=True)
        restarted = type(self.coordinator.measurement_check)(self.coordinator)
        restarted.result = self.coordinator.measurement_check.result
        await restarted.load_confirmation()
        self.assertEqual(restarted.unconfirmed(), [])
        # Another finding (a unit instead of the sign) is another thing to look at.
        other = type(self.coordinator.measurement_check)(self.coordinator)
        with self.recorder(solar=1 / 1000):
            result = await measurement_check.async_check(self.hass, other.sensors(), other.frame())
        other.result = result
        await other.load_confirmation()
        self.assertEqual([item['code'] for item in other.unconfirmed()], ['unit_scale'])

    async def test_the_panel_confirms_with_its_flag_and_only_with_a_boolean(self):
        await self.checked(grid=-1)
        answer = await self.client.request('control', {'enabled': True})
        self.assertEqual(answer['error']['code'], 'invalid_settings')
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'measurement_check_unconfirmed')
        answer = await self.client.request('control', {'enabled': True, 'confirm_measurement_check': 'yes'})
        self.assertEqual(answer['error']['code'], 'invalid_settings')
        self.app.set_armed.assert_not_called()
        answer = await self.client.request('control', {'enabled': True, 'confirm_measurement_check': True})
        self.assertEqual(answer['result'], {'ok': True})
        self.app.set_armed.assert_called_once_with(True)

    async def test_an_area_of_the_panel_is_confirmed_the_same_way(self):
        await self.checked(grid=-1)
        answer = await self.client.request('control', {'battery': True})
        self.assertEqual(answer['error']['code'], 'invalid_settings')
        answer = await self.client.request('control', {'battery': True, 'confirm_measurement_check': True})
        self.assertEqual(answer['result'], {'ok': True})
        self.app.set_control.assert_called_once_with(battery=True)

    async def test_a_switch_cannot_ask_and_says_where_the_finding_is_shown(self):
        await self.checked(grid=-1)
        switch = EnergySwitch(self.coordinator, 'control')
        with self.assertRaises(HomeAssistantError) as raised:
            await switch.async_turn_on()
        self.assertEqual((raised.exception.translation_domain, raised.exception.translation_key),
                         ('eos_energiezentrale', 'measurement_check_unconfirmed'))
        self.app.set_armed.assert_not_called()
        # After the person confirmed it in the panel the switch works as before.
        await self.coordinator.async_change(enabled=True, confirm_measurement_check=True)
        self.app.set_armed.reset_mock()
        await switch.async_turn_on()
        self.app.set_armed.assert_called_once_with(True)

    async def test_a_failing_check_leaves_the_control_and_the_snapshot_alone(self):
        with patch.object(measurement_check, 'async_check', side_effect=RuntimeError('boom')):
            await self.coordinator.measurement_check.run()
        self.assertIsNone(self.coordinator.measurement_check.view())
        await self.coordinator.async_change(enabled=True)
        self.app.set_armed.assert_called_once_with(True)


class ChangedSensors(HomeAssistantCase):
    """New house sensors in Configure are checked before they are saved; the page only shows the result."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # On the equator the sun is up from 6 to 18 o'clock UTC, as in the generated week.
        self.hass.config.latitude, self.hass.config.longitude, self.hass.config.language = 0.0, 0.0, 'de'
        await self.hass.config.async_set_time_zone('UTC')
        self.controller()

    def flow(self):
        flow = OptionsFlow()
        flow.hass, flow.handler, flow.context = self.hass, self.entry.entry_id, {'entry_id': self.entry.entry_id}
        return flow

    def submitted(self, **changes):
        values = {key: self.entry.data[key] for key in ('pv_entity', 'grid_entity', 'house_entity', 'price_entity', 'grid_power_sign')}
        return {**values, **changes}

    def recorder(self, pv_entity='sensor.new_pv', **factors):
        """The recorder of the sensors the person submits (``pv_entity`` is the one that is new)."""
        sensors = {'pv_entity': 'solar', 'grid_entity': 'grid', 'house_entity': 'house'}
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=7)
        hours = scaled(week(False, start=start), **factors)
        rows = {self.submitted(pv_entity=pv_entity)[key]: [{'start': hour.start.timestamp(), 'mean': getattr(hour, field)}
                                                            for hour in hours] for key, field in sensors.items()}

        async def read(hass, entities, begin, end):
            self.asked = set(entities)
            return rows
        return patch.object(measurement_check, 'read_statistics', read)

    async def test_a_new_sensor_is_checked_and_saved_when_the_result_was_read(self):
        flow = self.flow()
        with self.recorder(grid=-1):
            result = await flow.async_step_house_sensors(self.submitted(pv_entity='sensor.new_pv'))
        self.assertEqual((result['type'], result['step_id'], result['last_step']), ('form', 'house_check', True))
        self.assertIn('Vorzeichen der Netzleistung', result['description_placeholders']['result'])
        self.assertIn('sensor.new_pv', self.asked)
        # Nothing was saved yet; Submit saves the sensors as they were entered.
        result = await flow.async_step_house_check({})
        self.assertEqual(result['type'], 'create_entry')
        self.assertEqual(result['data']['pv_entity'], 'sensor.new_pv')

    async def test_unchanged_sensors_are_saved_without_a_page(self):
        result = await self.flow().async_step_house_sensors(self.submitted(price_entity='sensor.other_price'))
        self.assertEqual(result['type'], 'create_entry')
        self.assertEqual(result['data']['price_entity'], 'sensor.other_price')

    async def test_a_check_that_fails_never_prevents_saving(self):
        flow = self.flow()
        with patch('custom_components.eos_energiezentrale.flow.house_check.async_check', side_effect=RuntimeError('boom')):
            result = await flow.async_step_house_sensors(self.submitted(pv_entity='sensor.new_pv'))
        self.assertEqual(result['step_id'], 'house_check')
        self.assertIn('Noch keine Verlaufsdaten', result['description_placeholders']['result'])
        self.assertEqual((await flow.async_step_house_check({}))['data']['pv_entity'], 'sensor.new_pv')

    async def test_a_reversed_grid_sensor_can_be_turned_with_the_ticked_box_and_only_with_it(self):
        with self.recorder(grid=-1):
            result = await self.flow().async_step_house_sensors(self.submitted(pv_entity='sensor.new_pv'))
        self.assertIn('Vorschlag übernehmen', result['description_placeholders']['result'])
        self.assertIn('apply_suggestion', form_fields(result))
        for ticked, expected in ((False, 'import_positive'), (True, 'export_positive')):
            flow = self.flow()
            with self.recorder(grid=-1):
                await flow.async_step_house_sensors(self.submitted(pv_entity='sensor.new_pv'))
            saved = await flow.async_step_house_check({'apply_suggestion': ticked})
            self.assertEqual((saved['type'], saved['data']['grid_power_sign'], saved['data']['pv_entity']),
                             ('create_entry', expected, 'sensor.new_pv'))

    async def test_choosing_the_other_sign_is_checked_with_it(self):
        flow = self.flow()
        # The meter counts export as positive: with the sign turned the week is correct.
        with self.recorder(pv_entity=self.entry.data['pv_entity'], grid=-1):
            result = await flow.async_step_house_sensors(self.submitted(grid_power_sign='export_positive'))
        self.assertEqual(result['step_id'], 'house_check')
        self.assertNotIn('Vorzeichen der Netzleistung', result['description_placeholders']['result'])
        self.assertNotIn('apply_suggestion', form_fields(result))
        self.assertEqual((await flow.async_step_house_check({}))['data']['grid_power_sign'], 'export_positive')

    async def test_the_sign_is_a_choice_of_the_house_measurements_and_the_default_changes_nothing(self):
        from custom_components.eos_energiezentrale.config_flow import schema_for
        fields = form_fields({'data_schema': schema_for('house_sensors', {**self.entry.data})})
        marker, control = fields['grid_power_sign']
        self.assertEqual(marker.default(), 'import_positive')
        self.assertEqual(control.config['options'], ['import_positive', 'export_positive'])
        self.assertEqual(control.config['translation_key'], 'grid_power_sign')
        result = await self.flow().async_step_house_sensors(self.submitted(price_entity='sensor.other_price'))
        self.assertEqual(result['data']['grid_power_sign'], 'import_positive')
