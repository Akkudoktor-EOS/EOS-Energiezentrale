"""EOS commissioning from the panel: review first, only with control off, no plan of the old configuration."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from custom_components.eos_energiezentrale.const import DOMAIN
from custom_components.eos_energiezentrale.bridge.first_setup import setup_hardware
from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.eos.setup import ENTERED
from helpers.common import DEFAULTS, ROOT, instruction
from helpers.eos_setup import Backend
from helpers.homeassistant import HomeAssistantCase, WebSocketClient

SETUP_REQUEST = 'custom_components.eos_energiezentrale.energy.eos.setup.request'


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

    async def test_the_counters_of_the_devices_and_the_house_are_bound_in_eos(self):
        roofs = [{'id': name, 'name': name, 'kind': 'inverter', 'plugin': 'generic', 'grid_source': False,
                  'parameters': {'solar': f'sensor.{name}', 'inverter_ac': f'sensor.{name}_ac'},
                  'counters': {'solar': f'sensor.{name}_total'}} for name in ('east', 'west')]
        options = {'devices': json.dumps(roofs), 'wallbox_type': 'none', 'pv_entity': '',
                   'grid_import_energy_entity': 'sensor.import_total'}
        self.backend.current['adapter']['homeassistant']['homeassistant_entity_ids'] = [
            'sensor.east_total', 'sensor.west_total', 'sensor.import_total']
        # The first setup builds the same from the options, before there is a running controller.
        expected = {'solar': {'sensor.east_total': ENTERED, 'sensor.west_total': ENTERED},
                    'grid_import': {'sensor.import_total': ENTERED}}
        self.assertEqual(setup_hardware({**DEFAULTS, **options}), ([], expected))
        self.configure(**options)
        preview = await self.review()
        self.assertTrue(preview['success'], preview)
        changes = {row['path'].rsplit('/', 1)[-1]: row['after'] for row in preview['result']['changes']
                   if row['path'].startswith('adapter/')}
        self.assertEqual(changes, {'pv_production_emr_entity_ids': ['sensor.east_total', 'sensor.west_total'],
                                   'grid_import_emr_entity_ids': ['sensor.import_total']})

    async def test_a_plugin_counter_is_bound_by_its_own_sensor_which_is_turned_on(self):
        registry = er.async_get(self.hass)
        self.app.config.battery = SimpleNamespace(counter_keys=('grid_import', 'grid_export'), driver=None)
        self.app.config.battery.driver = self.app.config.battery
        self.backend.current['adapter']['homeassistant']['homeassistant_entity_ids'] = ['sensor.anything']

        def sensor(name, disabler):
            return registry.async_get_or_create('sensor', DOMAIN, f'{self.entry.entry_id}_counter_{name}',
                                                config_entry=self.entry, disabled_by=disabler).entity_id
        # The user turned the export sensor off: it stays off and EOS does not get it.
        own = sensor('grid_import', er.RegistryEntryDisabler.INTEGRATION)
        refused = sensor('grid_export', er.RegistryEntryDisabler.USER)
        preview = await self.review()
        self.assertIsNotNone(registry.async_get(own).disabled_by)
        answer = await self.client.request('eos_setup', {'operation': 'apply', 'token': preview['result']['token'], 'confirm': True})
        self.assertTrue(answer['success'], answer)
        adapter = self.backend.current['adapter']
        self.assertEqual((adapter['provider'], adapter['homeassistant']['grid_import_emr_entity_ids']), (['HomeAssistant'], [own]))
        self.assertNotIn('grid_export_emr_entity_ids', adapter['homeassistant'])
        self.assertIsNone(registry.async_get(own).disabled_by)
        self.assertEqual(registry.async_get(refused).disabled_by, er.RegistryEntryDisabler.USER)

    async def test_without_a_counter_the_computed_energies_that_are_measured_are_bound(self):
        registry = er.async_get(self.hass)
        self.backend.current['adapter']['homeassistant']['homeassistant_entity_ids'] = ['sensor.import_total']
        self.configure(grid_import_energy_entity='sensor.import_total')
        own = {name: registry.async_get_or_create(
            'sensor', DOMAIN, f'{self.entry.entry_id}_computed_{name}', config_entry=self.entry,
            disabled_by=er.RegistryEntryDisabler.INTEGRATION).entity_id for name in ('solar', 'grid_import', 'grid_export', 'load')}
        with patch.object(self.coordinator.energy_slices, 'totals', return_value={'grid_import': 1., 'grid_export': 0., 'load': 2.}):
            preview = await self.review()
        await self.client.request('eos_setup', {'operation': 'apply', 'token': preview['result']['token'], 'confirm': True})
        bound = {key: value for key, value in self.backend.current['adapter']['homeassistant'].items() if key.endswith('_emr_entity_ids')}
        # The import has a counter, and there is no PV measurement.
        self.assertEqual(bound, {'grid_import_emr_entity_ids': ['sensor.import_total'],
                                 'grid_export_emr_entity_ids': [own['grid_export']], 'load_emr_entity_ids': [own['load']]})
        self.assertEqual({name for name, entity in own.items() if registry.async_get(entity).disabled_by is None}, {'grid_export', 'load'})

    async def test_a_counter_the_device_does_not_have_leaves_its_place_to_the_computed_energy(self):
        registry = er.async_get(self.hass)
        self.configure(pv_entity='')
        self.app.config.battery = SimpleNamespace(counter_keys=('grid_import', 'solar'), driver=None)
        self.app.config.battery.driver = self.app.config.battery
        self.backend.current['adapter']['homeassistant']['homeassistant_entity_ids'] = ['sensor.anything']
        own = {key: registry.async_get_or_create('sensor', DOMAIN, f'{self.entry.entry_id}_{key}', config_entry=self.entry,
                                                 disabled_by=er.RegistryEntryDisabler.INTEGRATION).entity_id
               for key in ('counter_grid_import', 'storage_primary_counter_solar', 'computed_solar')}
        for solar, chosen in ((None, 'computed_solar'), (43583.7, 'storage_primary_counter_solar')):
            self.coordinator.data = {'device_counters': {'site': {'grid_import': 8912.}, 'devices': {'primary': {'solar': solar}}}}
            with patch.object(self.coordinator.energy_slices, 'totals', return_value={'solar': 1.}):
                found = self.coordinator.commissioning.meters()
            self.assertEqual({name: list(entities) for name, entities in found.items()},
                             {'grid_import': [own['counter_grid_import']], 'solar': [own[chosen]]})

    async def test_another_pv_inverter_makes_new_sensors_which_eos_gets_with_the_next_setup(self):
        await ir.async_load(self.hass, load_empty=True)
        registry, issues = er.async_get(self.hass), ir.async_get(self.hass)
        roofs = [{'id': name, 'name': name, 'kind': 'inverter', 'plugin': 'generic', 'grid_source': False,
                  'parameters': {'solar': f'sensor.{name}', 'inverter_ac': f'sensor.{name}_ac'}} for name in ('east', 'west')]
        options = {'wallbox_type': 'none', 'pv_entity': '', 'grid_entity': 'sensor.grid'}
        totals = {'solar': 1., 'grid_import': 2.}
        self.backend.current['adapter']['homeassistant']['homeassistant_entity_ids'] = ['sensor.anything']

        platforms = []

        async def start(rows):
            """The integration starts with these devices and registers its sensors."""
            self.configure(**options, devices=json.dumps(rows))
            self.coordinator = EnergyCoordinator(self.hass, self.entry, self.app)
            self.entry.runtime_data = self.coordinator
            await self.hass.async_add_executor_job(self.coordinator.energy_slices.open)
            for platform in platforms:
                await platform.async_reset()
            platforms[:] = (await self.add_platforms('sensor')).values()

        async def set_up():
            with patch.object(self.coordinator.energy_slices, 'totals', return_value=totals):
                preview = await self.review()
            answer = await self.client.request('eos_setup', {'operation': 'apply', 'token': preview['result']['token'], 'confirm': True})
            self.assertTrue(answer['success'], answer)
            return {key: value for key, value in self.backend.current['adapter']['homeassistant'].items() if key.endswith('_emr_entity_ids')}

        def own(key):
            return registry.async_get_entity_id('sensor', DOMAIN, f'{self.entry.entry_id}_computed_{key}')

        def added():
            return [entity for platform in platforms for entity in platform.entities.values()]

        def issue():
            return issues.async_get_issue(DOMAIN, 'energy_sources_changed')

        await start(roofs[:1])
        first = {name: own(name) for name in totals}
        self.assertEqual(await set_up(), {'pv_production_emr_entity_ids': [first['solar']], 'grid_import_emr_entity_ids': [first['grid_import']]})
        self.coordinator.energy_slices.energy.kwh.update(solar=5., grid_import=7.)
        self.coordinator.energy_slices.dirty = True
        self.coordinator.energy_slices.save()

        # The same devices again: nothing changes.
        await start(roofs[:1])
        self.assertIsNone(own('solar_2'))
        self.assertIsNone(issue())

        await start(roofs)
        second = own('solar_2')
        # The number is part of the visible name, from which Home Assistant makes the entity id.
        names = json.loads((ROOT / 'custom_components/eos_energiezentrale/translations/de.json').read_text(encoding='utf-8'))['entity']['sensor']
        shown = {entity.unique_id: names[entity.translation_key]['name'].format(**entity.translation_placeholders)
                 for entity in added() if entity.translation_key in ('computed_solar', 'computed_grid_import')}
        self.assertEqual(sorted(shown.values()), ['Netzbezug (berechnet)', 'PV-Energie (berechnet) 2'])
        self.assertEqual((self.coordinator.energy_slices.energy.kwh['solar'], self.coordinator.energy_slices.energy.kwh['grid_import']), (0, 7))
        self.assertIsNotNone(registry.async_get(first['solar']).disabled_by)
        self.assertIsNone(registry.async_get(second).disabled_by)
        # A total nobody used is renamed silently; the grid is still the same meter.
        self.assertIsNotNone(registry.async_get(own('load_2')).disabled_by)
        self.assertIsNone(own('grid_import_2'))
        self.assertIsNotNone(issue())

        self.assertEqual(await set_up(), {'pv_production_emr_entity_ids': [second], 'grid_import_emr_entity_ids': [first['grid_import']]})
        self.assertIsNone(issue())
        # The number stays over a restart.
        await start(roofs)
        self.assertIsNone(own('solar_3'))
        self.assertIsNone(issue())

    async def test_a_token_is_checked_by_home_assistant_before_eos_gets_it(self):
        self.backend.current['adapter']['homeassistant'] = {}
        await async_process_ha_core_config(self.hass, {'internal_url': 'http://192.168.1.5:8123'})
        user = await self.hass.auth.async_create_user('EOS')
        refresh = await self.hass.auth.async_create_refresh_token(
            user, client_name='EOS', token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN, access_token_expiration=timedelta(days=1))
        valid = self.hass.auth.async_create_access_token(refresh)
        draft = (await self.client.request('eos_setup', {'operation': 'load'}))['result']['draft']
        self.assertEqual((draft['ha_url'], draft['ha_token']), ('http://192.168.1.5:8123', ''))
        for token in ('eyJhbGciOiJIUzI1NiJ9.e30.unknown-token', 5, ['x']):
            refused = await self.client.request('eos_setup', {'operation': 'preview', 'draft': {**draft, 'ha_token': token}})
            self.assertFalse(refused['success'])
            self.assertIn('ha_token', json.dumps(refused))
            self.assertNotIn('unknown-token', json.dumps(refused))
        preview = await self.client.request('eos_setup', {'operation': 'preview', 'draft': {**draft, 'ha_token': valid}})
        self.assertTrue(preview['success'], preview)
        self.assertNotIn(valid, json.dumps(preview))
        await self.client.request('eos_setup', {'operation': 'apply', 'token': preview['result']['token'], 'confirm': True})
        self.assertEqual(self.backend.current['adapter']['homeassistant']['token'], valid)
        # Nothing of it stays in the files or the entry of the Energiezentrale.
        self.assertFalse([path for path in self.directory.rglob('*') if path.is_file() and valid.encode() in path.read_bytes()])
        self.assertNotIn(valid, str({**self.entry.data, **self.entry.options}))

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
