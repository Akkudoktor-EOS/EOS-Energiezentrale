"""Household appliances as Home Assistant devices and entities, kept in the store of the panel."""
from datetime import datetime, time, timedelta, timezone
import json
from unittest.mock import Mock, patch

from homeassistant import loader
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, translation

from custom_components.eos_energiezentrale.bridge.adapter import HomeAssistantAdapter
from custom_components.eos_energiezentrale.bridge.configuration import ENTRY_VERSION
from custom_components.eos_energiezentrale.bridge.devices import DeviceSync
from custom_components.eos_energiezentrale.const import DOMAIN
from custom_components.eos_energiezentrale.sensor import APPLIANCE_STATES
from helpers.common import ROOT
from helpers.homeassistant import HomeAssistantCase, WebSocketClient

PLUG = 'input_boolean.dishwasher'
DISHWASHER = {'name': 'Dishwasher', 'kind': 'dishwasher', 'entity': PLUG, 'energy_wh': 1200, 'duration_min': 120,
              'auto': True}
KEYS = {'switch': ('auto', 'request'), 'sensor': ('state', 'next_start'), 'number': ('energy', 'duration'),
        'time': ('window_start', 'window_end')}
SELECT = 'select.dishwasher_program'
PROGRAMS = ['dishcare_dishwasher_program_eco_50', 'dishcare_dishwasher_program_auto_1']
NAMES = 'custom_components.eos_energiezentrale.bridge.appliances.translation.async_get_cached_translations'


class ApplianceEntityCase(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.coordinator, self.app = self.controller()
        self.app.controllers = []
        self.app.ha = HomeAssistantAdapter(self.hass)
        self.app.plan = None
        self.app.config.eos = Mock()
        self.client = WebSocketClient(self.hass)
        self.hass.states.async_set(PLUG, 'off')
        self.hass.config_entries.async_update_entry(self.entry, version=ENTRY_VERSION)
        await self.poll(self.coordinator)
        # As at the integration's setup: subentries and devices first, then the platforms with their updates.
        devices, entries = DeviceSync(self.hass, self.coordinator), self.coordinator.appliance_entries

        def follow():
            entries.sync()
            devices.update()
        follow()
        self.coordinator.async_add_listener(follow)
        self.platforms = await self.add_platforms(*KEYS, 'select')

    async def send(self, **values):
        answer = await self.client.request('appliances', values)
        self.assertTrue(answer['success'], answer)
        return answer['result']['appliances']

    def unique_id(self, identity, key):
        return f'{self.entry.entry_id}_appliance_{identity}_{key}'

    def entity(self, platform, identity, key):
        entity_id = er.async_get(self.hass).async_get_entity_id(platform, DOMAIN, self.unique_id(identity, key))
        return self.platforms[platform].entities.get(entity_id)

    def device(self, identity):
        return next((device for device in dr.async_entries_for_config_entry(dr.async_get(self.hass), self.entry.entry_id)
                     if (DOMAIN, f'{self.entry.entry_id}_appliance_{identity}') in device.identifiers), None)

    def stored(self):
        return json.loads((self.directory / 'appliances.json').read_text(encoding='utf-8'))['appliances'][0]


class ApplianceEntities(ApplianceEntityCase):
    async def test_an_appliance_added_in_the_panel_gets_a_device_with_its_entities(self):
        (row,) = await self.send(save=DISHWASHER)
        await self.settle()
        hub = next(device for device in dr.async_entries_for_config_entry(dr.async_get(self.hass), self.entry.entry_id)
                   if (DOMAIN, self.entry.entry_id) in device.identifiers)
        device = self.device(row['id'])
        self.assertEqual((device.name, device.via_device_id), ('Dishwasher', hub.id))
        registry = er.async_get(self.hass)
        for platform, keys in KEYS.items():
            for key in keys:
                with self.subTest(key=key):
                    entry = registry.async_get(registry.async_get_entity_id(platform, DOMAIN, self.unique_id(row['id'], key)))
                    self.assertEqual(entry.device_id, device.id)
                    self.assertEqual(entry.entity_category,
                                     EntityCategory.CONFIG if key in ('energy', 'duration') else None)
        self.assertTrue(self.entity('switch', row['id'], 'auto').is_on)
        self.assertEqual(self.entity('number', row['id'], 'energy').native_value, 1.2)
        self.assertEqual(self.entity('number', row['id'], 'duration').native_value, 120)
        self.assertEqual(self.entity('sensor', row['id'], 'state').native_value, 'off')
        self.assertIsNone(self.entity('sensor', row['id'], 'next_start').native_value)

    async def test_every_appliance_entity_and_state_is_translated(self):
        (row,) = await self.send(save=DISHWASHER)
        await self.settle()
        folder = ROOT / 'custom_components' / 'eos_energiezentrale' / 'translations'
        for lang in ('de', 'en', 'es'):
            texts = json.loads((folder / f'{lang}.json').read_text(encoding='utf-8'))
            names = texts['entity']
            for platform, keys in KEYS.items():
                for key in keys:
                    with self.subTest(lang=lang, key=key):
                        entity = self.entity(platform, row['id'], key)
                        self.assertTrue(names[platform][entity.translation_key]['name'])
            self.assertEqual(set(names['sensor']['appliance_state']['state']), set(APPLIANCE_STATES))
            self.assertTrue(names['select']['appliance_program']['name'])
            self.assertTrue(texts['exceptions']['appliance_running']['message'])

    async def test_the_switch_writes_the_stored_permission_and_keeps_the_planned_run(self):
        (row,) = await self.send(save=DISHWASHER)
        await self.send(schedule=row['id'])
        await self.settle()
        run = self.stored()['run']['id']
        switch = self.entity('switch', row['id'], 'auto')
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            await switch.async_turn_off()
        self.assertEqual((self.stored()['config']['auto'], self.stored()['run']['id']), (False, run))
        self.assertFalse(switch.is_on)
        self.assertIn('Appliance settings changed: appliance=dishwasher keys=auto source=entity:system', logs.output[-1])
        await switch.async_turn_on()
        self.assertTrue(self.stored()['config']['auto'])
        # The panel shows the same store.
        self.assertTrue((await self.send())[0]['auto'])

    async def test_a_refused_permission_names_reason_and_field(self):
        (row,) = await self.send(save={**DISHWASHER, 'entity': '', 'auto': False})
        await self.settle()
        with self.assertRaises(ServiceValidationError) as error:
            await self.entity('switch', row['id'], 'auto').async_turn_on()
        self.assertEqual(error.exception.translation_placeholders, {'reason': 'entity_required', 'fields': 'entity'})
        self.assertFalse(self.stored()['config']['auto'])

    async def test_energy_and_duration_change_the_stored_appliance(self):
        (row,) = await self.send(save=DISHWASHER)
        await self.settle()
        await self.entity('number', row['id'], 'energy').async_set_native_value(2.5)
        await self.entity('number', row['id'], 'duration').async_set_native_value(90)
        self.assertEqual({key: self.stored()['config'][key] for key in ('energy_wh', 'duration_min', 'name', 'entity')},
                         {'energy_wh': 2500, 'duration_min': 90, 'name': 'Dishwasher', 'entity': PLUG})
        with self.assertRaises(ServiceValidationError) as error:
            await self.entity('number', row['id'], 'duration').async_set_native_value(20)
        self.assertEqual(error.exception.translation_placeholders, {'reason': 'out_of_range', 'fields': 'duration_min'})
        self.assertEqual(self.stored()['config']['duration_min'], 90)

    async def test_the_next_start_is_the_run_eos_plans(self):
        (row,) = await self.send(save=DISHWASHER)
        await self.send(schedule=row['id'])
        await self.settle()
        run = self.stored()['run']['id']
        self.app.plan = self.plan(run)
        await self.poll(self.coordinator)
        state = self.entity('sensor', row['id'], 'state')
        self.assertIn(state.native_value, ('planned', 'due'))
        start = self.entity('sensor', row['id'], 'next_start')
        self.assertEqual(start.native_value.isoformat(), self.coordinator.data['appliances'][0]['start'])
        self.assertEqual(start.extra_state_attributes, {'end': self.coordinator.data['appliances'][0]['end']})

    def plan(self, resource):
        """An EOS plan that starts the run in 30 minutes."""
        now = datetime.now(timezone.utc)
        return {'generated_at': now.isoformat(), 'valid_until': (now + timedelta(hours=24)).isoformat(), 'instructions': [
            {'type': 'DDBCInstruction', 'resource_id': resource, 'execution_time': (now + timedelta(minutes=at)).isoformat(),
             'operation_mode_id': mode, 'operation_mode_factor': 1} for at, mode in ((-1, 'OFF'), (30, 'RUN'), (150, 'OFF'))]}

    async def test_a_removed_appliance_loses_its_device_and_entities(self):
        (row,) = await self.send(save=DISHWASHER)
        await self.settle()
        entity_id = self.entity('switch', row['id'], 'auto').entity_id
        await self.send(remove=row['id'])
        await self.settle()
        self.assertIsNone(self.device(row['id']))
        self.assertIsNone(er.async_get(self.hass).async_get(entity_id))
        self.assertIsNone(self.hass.states.get(entity_id))
        # Added again, the appliance gets its entities back.
        (row,) = await self.send(save=DISHWASHER)
        await self.settle()
        self.assertIsNotNone(self.entity('switch', row['id'], 'auto'))


class ApplianceControls(ApplianceEntityCase):
    """A run planned or withdrawn and its times set from Home Assistant."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.calls = []

        async def switch(call):
            self.calls.append(call.service)
            self.hass.states.async_set(call.data['entity_id'], 'on' if call.service == 'turn_on' else 'off')
        for service in ('turn_on', 'turn_off'):
            self.hass.services.async_register('input_boolean', service, switch)

    async def added(self, **values):
        (row,) = await self.send(save={**DISHWASHER, **values})
        await self.settle()
        return row['id']

    async def run_now(self):
        """A plan of EOS that runs the stored run from a minute ago on."""
        now = datetime.now(timezone.utc)
        self.app.plan = {'generated_at': now.isoformat(), 'instructions': [
            {'type': 'DDBCInstruction', 'resource_id': self.stored()['run']['id'], 'operation_mode_id': mode,
             'execution_time': (now + timedelta(minutes=at)).isoformat(), 'operation_mode_factor': 1}
            for at, mode in ((-1, 'RUN'), (119, 'OFF'))]}
        await self.poll(self.coordinator)
        await self.settle()

    def state(self):
        return self.coordinator.data['appliances'][0]['state']

    def sent_to_eos(self):
        return list(self.app.config.eos.set_home_appliances.call_args.args[1])

    def window(self):
        return self.stored()['config']['window_start'], self.stored()['config']['window_end']

    async def test_the_run_switch_plans_a_run_and_withdraws_it(self):
        identity = await self.added()
        switch = self.entity('switch', identity, 'request')
        self.assertFalse(switch.is_on)
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            await switch.async_turn_on()
            await self.settle()
        run = self.stored()['run']['id']
        self.assertEqual((switch.is_on, self.sent_to_eos()), (True, [run]))
        self.assertIn('Appliance run changed: appliance=dishwasher operation=schedule source=entity:system',
                      '\n'.join(logs.output))
        await switch.async_turn_off()
        await self.settle()
        self.assertEqual((switch.is_on, self.stored()['run'], self.sent_to_eos()), (False, None, []))

    async def test_a_running_appliance_is_neither_switched_off_nor_changed(self):
        identity = await self.added()
        switch = self.entity('switch', identity, 'request')
        await switch.async_turn_on()
        await self.run_now()
        self.assertEqual((self.state(), self.calls), ('running', ['turn_on']))
        for change in (switch.async_turn_off(), self.entity('time', identity, 'window_end').async_set_value(time(12))):
            with self.assertRaises(ServiceValidationError) as error:
                await change
            self.assertEqual((error.exception.translation_domain, error.exception.translation_key), (DOMAIN, 'appliance_running'))
        await self.settle()
        self.assertEqual((self.state(), self.calls, switch.is_on, self.window()), ('running', ['turn_on'], True, ('00:00', '00:00')))

    async def test_a_run_with_nothing_to_switch_can_be_ended_while_it_runs(self):
        identity = await self.added(entity='', auto=False)
        await self.send(start=identity)  # only reports a run started at the device
        await self.settle()
        switch = self.entity('switch', identity, 'request')
        self.assertEqual((self.state(), switch.is_on), ('running', True))
        await switch.async_turn_off()
        await self.settle()
        self.assertEqual((self.state(), switch.is_on, self.calls), ('off', False, []))

    async def test_a_failed_run_is_cleared_by_switching_off(self):
        async def refuse(call):
            raise HomeAssistantError('refused')
        self.hass.services.async_register('input_button', 'press', refuse)
        self.hass.states.async_set('input_button.dishwasher', 'unknown')
        identity = await self.added(entity='input_button.dishwasher')
        switch = self.entity('switch', identity, 'request')
        await switch.async_turn_on()
        await self.run_now()
        await self.poll(self.coordinator)
        self.assertEqual((self.state(), switch.is_on), ('failed', True))
        await switch.async_turn_off()
        await self.settle()
        self.assertEqual((self.state(), switch.is_on), ('off', False))

    async def test_the_run_switch_is_only_available_for_runs_on_request_planned_here(self):
        identity = await self.added(repeat='daily')
        switch = self.entity('switch', identity, 'request')
        self.assertFalse(switch.available)
        await self.added(id=identity)
        self.assertTrue(switch.available)
        self.app.config.options['eos_planning'] = 'external'
        self.assertFalse(switch.available)
        self.assertTrue(self.entity('time', identity, 'window_end').available)

    async def test_the_times_set_the_window_and_take_the_other_bound_along(self):
        identity = await self.added()  # any time of day
        start, end = (self.entity('time', identity, key) for key in ('window_start', 'window_end'))
        self.assertEqual((start.native_value, end.native_value), (time(0), time(0)))
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            await end.async_set_value(time(7, 0, 30))
            await self.settle()
        self.assertEqual(self.window(), ('07:15', '07:00'))
        self.assertEqual(self.hass.states.get(start.entity_id).state, '07:15:00')
        self.assertIn('Appliance settings changed: appliance=dishwasher keys=window_end source=entity:system',
                      '\n'.join(logs.output))
        # A fixed time moves as a whole.
        await self.added(id=identity, window_start='18:00', window_end='20:00')
        await start.async_set_value(time(20))
        self.assertEqual((start.native_value, end.native_value), (time(20), time(22)))
        await self.entity('number', identity, 'duration').async_set_native_value(180)
        self.assertEqual(self.window(), ('20:00', '23:00'))

    def register_selection(self, options=PROGRAMS):
        """The selection as the integration of the device registers it, with the translation key of its states."""
        loader.async_setup(self.hass)  # Home Assistant finds the integrations and their translations
        entry = er.async_get(self.hass).async_get_or_create('select', 'home_connect', 'dw-active',
                                                            suggested_object_id='dishwasher_program',
                                                            translation_key='active_program')
        self.assertEqual(entry.entity_id, SELECT)
        self.hass.states.async_set(SELECT, 'unknown', {'options': options})

    async def test_the_programs_have_the_names_home_assistant_shows_and_the_option_is_stored(self):
        self.hass.config.language = 'de'
        self.register_selection()
        await translation.async_load_integrations(self.hass, {'home_connect'})
        identity = await self.added(entity=SELECT, program=PROGRAMS[0])
        program = self.entity('select', identity, 'program')
        texts = await translation.async_get_translations(self.hass, 'de', 'entity', {'home_connect'})
        names = [texts[f'component.home_connect.entity.select.active_program.state.{option}'] for option in PROGRAMS]
        self.assertEqual((program.options, program.current_option), (names, names[0]))
        await program.async_select_option(names[1])
        await self.settle()
        self.assertEqual((self.stored()['config']['program'], program.current_option), (PROGRAMS[1], names[1]))

    async def test_a_program_without_a_name_of_its_own_shows_the_option(self):
        options = ['eco', 'eco_night', 'auto', 'intensive', 'rinse']
        self.register_selection(options)
        prefix = 'component.home_connect.entity.select.active_program.state.'
        # Two options share a name, one has the name of another option, one has none.
        texts = {prefix + option: name for option, name in
                 (('eco', 'Eco'), ('eco_night', 'Eco'), ('auto', 'intensive'), ('intensive', 'Intensive'))}
        with patch(NAMES, return_value=texts):
            identity = await self.added(entity=SELECT, program='eco_night')
            program = self.entity('select', identity, 'program')
            self.assertEqual(program.options, ['eco', 'eco_night', 'auto', 'Intensive', 'rinse'])
            self.assertEqual(program.current_option, 'eco_night')
            await program.async_select_option('Intensive')
            await self.settle()
        self.assertEqual(self.stored()['config']['program'], 'intensive')

    async def test_the_stored_program_stays_selected_while_the_device_does_not_offer_it(self):
        self.hass.states.async_set(SELECT, 'unknown', {'options': PROGRAMS})
        identity = await self.added(entity=SELECT, program=PROGRAMS[1])
        program = self.entity('select', identity, 'program')
        self.assertEqual((program.options, program.current_option), (PROGRAMS, PROGRAMS[1]))
        self.hass.states.async_set(SELECT, 'unavailable')  # disconnected
        self.assertEqual((program.options, program.current_option, program.available), ([PROGRAMS[1]], PROGRAMS[1], True))
        self.hass.states.async_set(SELECT, 'unknown', {'options': PROGRAMS[:1]})
        self.assertEqual((program.options, program.current_option), (PROGRAMS, PROGRAMS[1]))

    async def test_a_selection_assigned_later_gets_the_program_entity_once(self):
        self.hass.states.async_set(SELECT, 'unknown', {'options': PROGRAMS})
        identity = await self.added()
        self.assertIsNone(self.entity('select', identity, 'program'))
        with self.assertNoLogs(level='ERROR'):
            await self.added(id=identity, entity=SELECT, program=PROGRAMS[0])
            program = self.entity('select', identity, 'program')
            self.assertEqual(program.current_option, PROGRAMS[0])
            await self.added(id=identity)
            self.assertFalse(program.available)
            await self.added(id=identity, entity=SELECT, program=PROGRAMS[1])
        self.assertIs(self.entity('select', identity, 'program'), program)
        self.assertEqual((program.available, program.current_option), (True, PROGRAMS[1]))


class ApplianceSubentry(ApplianceEntityCase):
    """The appliance device is shown in the card of its subentry, not as a device outside of any subentry."""

    def subentry(self, identity):
        return self.coordinator.appliance_entries.subentries().get(identity)

    async def test_the_device_and_entities_of_an_appliance_belong_to_its_subentry(self):
        (row,) = await self.send(save=DISHWASHER)
        await self.settle()
        subentry = self.subentry(row['id'])
        self.assertIsNotNone(subentry)
        self.assertEqual(self.device(row['id']).config_subentry_id, subentry.subentry_id)
        registry = er.async_get(self.hass)
        for platform, keys in KEYS.items():
            for key in keys:
                with self.subTest(key=key):
                    entry = registry.async_get(registry.async_get_entity_id(platform, DOMAIN, self.unique_id(row['id'], key)))
                    self.assertEqual(entry.config_subentry_id, subentry.subentry_id)

    async def test_a_running_appliance_deleted_on_the_integration_page_comes_back_with_its_entities(self):
        calls = []

        async def switch(call):
            calls.append(call.service)
            self.hass.states.async_set(call.data['entity_id'], 'on' if call.service == 'turn_on' else 'off')
        for service in ('turn_on', 'turn_off'):
            self.hass.services.async_register('input_boolean', service, switch)
        (row,) = await self.send(save=DISHWASHER)
        await self.send(schedule=row['id'])
        await self.settle()
        _, desired = self.app.config.eos.set_home_appliances.call_args.args
        (resource,) = desired
        now = datetime.now(timezone.utc)
        self.app.plan = {'generated_at': now.isoformat(), 'instructions': [
            {'type': 'DDBCInstruction', 'resource_id': resource, 'execution_time': (now + timedelta(minutes=at)).isoformat(),
             'operation_mode_id': mode, 'operation_mode_factor': 1} for at, mode in ((-1, 'RUN'), (119, 'OFF'))]}
        await self.poll(self.coordinator)
        await self.settle()
        self.assertEqual((self.coordinator.data['appliances'][0]['state'], calls), ('running', ['turn_on']))
        entity_id = self.entity('switch', row['id'], 'auto').entity_id
        # Home Assistant deletes the subentry with its device and entities; the running appliance is kept.
        self.hass.config_entries.async_remove_subentry(self.entry, self.subentry(row['id']).subentry_id)
        await self.coordinator.appliance_entries.async_entry_changed()
        await self.settle()
        self.assertEqual([item['id'] for item in self.coordinator.data['appliances']], [row['id']])
        await self.poll(self.coordinator)
        await self.settle()
        subentry = self.subentry(row['id'])
        self.assertIsNotNone(subentry)
        self.assertEqual(self.device(row['id']).config_subentry_id, subentry.subentry_id)
        entity = self.entity('switch', row['id'], 'auto')
        self.assertIsNotNone(entity)
        self.assertEqual(entity.entity_id, entity_id)
        self.assertEqual(er.async_get(self.hass).async_get(entity_id).config_subentry_id, subentry.subentry_id)


class UnreadableAppliances(HomeAssistantCase):
    async def test_an_unreadable_file_keeps_the_devices_of_the_appliances(self):
        # A device of an earlier start; the file of the appliances is damaged since.
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id, identifiers={(DOMAIN, f'{self.entry.entry_id}_appliance_dishwasher')},
            name='Dishwasher')
        coordinator, app = self.controller()
        app.controllers = []
        (self.directory / 'appliances.json').write_text('{', encoding='utf-8')
        await self.poll(coordinator)
        self.assertEqual(coordinator.data['appliances_status'], 'unreadable')
        DeviceSync(self.hass, coordinator).update()
        self.assertIsNotNone(dr.async_get(self.hass).async_get(device.id))
