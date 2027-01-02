"""EOS commissioning from the panel: review first, only with control off, no plan of the old configuration."""
from datetime import datetime, timedelta, timezone
import asyncio
import json
import threading
from time import monotonic
from unittest.mock import Mock, patch

from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from custom_components.eos_energiezentrale.const import DOMAIN
from custom_components.eos_energiezentrale.bridge import eos_meters
from custom_components.eos_energiezentrale.bridge.first_setup import setup_hardware
from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.diagnostics import async_get_config_entry_diagnostics
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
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

    async def decide(self, **choices):
        return await self.client.request('eos_setup', {'operation': 'meters', 'choices': choices})

    async def check(self):
        meters = self.coordinator.eos_meters
        meters.due = float('-inf')
        meters.schedule()
        await meters.task
        return {row['name']: row['state'] for row in self.coordinator.data['eos_meters']}

    def issue(self):
        return ir.async_get(self.hass).async_get_issue(DOMAIN, 'eos_meters')

    async def measure(self, *names):
        """The last final slice had a value for these energies."""
        slices = self.coordinator.energy_slices
        if slices.energy is None:
            await self.hass.async_add_executor_job(slices.open)
        slices.energy.measured = frozenset(names)

    def shown(self):
        return {row['name']: row for row in self.coordinator.data['eos_meters']}

    async def test_the_first_setup_knows_the_own_keys_before_there_is_a_controller(self):
        _, meters = setup_hardware({**DEFAULTS, 'wallbox_type': 'none', 'heat_entity': '', 'load_energy_entity': ''})
        self.assertEqual((meters.measured, 'house' in meters.keys), (None, False))
        self.assertEqual(meters.keys['load'], self.coordinator.energy_slices.own_keys()['load'])

    async def test_a_parallel_meter_is_found_shown_and_corrected_while_control_is_on(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['grid_import']
        self.backend.current['measurement'] = {'grid_import_emr_keys': ['node_red', own], 'grid_export_emr_keys': ['node_red_2']}
        with self.assertLogs('custom_components.eos_energiezentrale', 'WARNING') as logs:
            states = await self.check()
        self.assertEqual((states['grid_import'], states['grid_export'], states['load']), ('parallel', 'other', 'missing'))
        self.assertIn('grid_import=parallel', '\n'.join(logs.output))
        self.assertNotIn('node_red', '\n'.join(logs.output))
        self.assertIsNotNone(self.issue())
        shown = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertEqual(shown['eos_meters']['grid_import'], 'parallel')
        self.assertNotIn('node_red', json.dumps(shown, default=str))
        self.assertEqual(self.writes(), [])
        self.app.armed = True
        self.app.eos_measurements.keys_at = 5
        # A value that is not measured at the moment replaces no meter, whatever the panel showed.
        refused = await self.decide(grid_import='send')
        self.assertFalse(refused['success'])
        self.assertEqual(self.writes(), [])
        await self.measure('grid_import')
        answer = await self.decide(grid_import='send')
        self.assertTrue(answer['success'], answer)
        self.assertEqual(self.backend.current['measurement'], {'grid_import_emr_keys': [own], 'grid_export_emr_keys': ['node_red_2']})
        self.assertIsNone(self.issue())
        # The next exchange asks EOS for its keys again.
        self.assertIsNone(self.app.eos_measurements.keys_at)

    async def plant(self):
        """The meters of EOS as the plant check shows them now, after its first run; the run itself reads nothing here."""
        service = self.coordinator.plant_check
        if service.result is None:
            with patch('custom_components.eos_energiezentrale.bridge.plant_check.read_statistics', return_value={}):
                await service.run()
        view = await service.async_request({})
        return [(item['code'], item['signature']) for part in ('findings', 'ok', 'unknown') for item in view[part]
                if item['check'] == 'E1']

    async def test_the_plant_check_judges_the_meters_again_as_soon_as_they_change(self):
        # A run after the poll would hide what comes at once.
        self.coordinator.plant_check.attempted = monotonic()
        own = self.coordinator.energy_slices.own_keys()
        await self.measure('grid_import', 'load', 'solar')
        self.assertEqual(await self.plant(), [('meters_pending', '')])
        self.backend.current['measurement'] = {'load_emr_keys': ['node_red', own['load']]}
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            await self.check()
        [(code, signature)] = await self.plant()
        self.assertEqual(code, 'meters_double')
        self.assertIn('plant_meters_double', '\n'.join(logs.output))
        self.assertNotIn('node_red', '\n'.join(logs.output) + signature)
        summary = self.coordinator.data['plant_check']
        self.assertEqual([item['code'] for item in summary['warnings']], ['meters_double'])
        # Hidden it stays away until another meter comes.
        await self.coordinator.plant_check.async_request({'dismiss': signature})
        await self.check()
        self.assertEqual(await self.plant(), [])
        self.backend.current['measurement'] = {'load_emr_keys': ['other', own['load']]}
        await self.check()
        [(code, renewed)] = await self.plant()
        self.assertEqual((code, renewed == signature), ('meters_double', False))
        self.assertEqual(self.coordinator.plant_check.dismissed, {})
        # The choice shows at once. EOS could learn from the meter, but its forecast is the plain one.
        answer = await self.decide(load='send')
        self.assertTrue(answer['success'], answer)
        self.assertEqual([code for code, _ in await self.plant()], ['meters_unused'])
        self.backend.current['load']['provider'] = 'LoadAkkudoktorAdjusted'
        await self.check()
        self.assertEqual(await self.plant(), [('meters_ok', '')])
        self.assertEqual(self.coordinator.data['plant_check']['warnings'], [])

    async def test_sensors_of_the_energiezentrale_that_eos_reads_itself_are_told_apart(self):
        self.coordinator.plant_check.attempted = monotonic()
        entity = er.async_get(self.hass).async_get_or_create('sensor', DOMAIN, 'grid').entity_id
        self.backend.current['load']['provider'] = 'LoadVrm'
        self.backend.current['adapter']['homeassistant'].update(
            grid_import_emr_entity_ids=[entity], grid_export_emr_entity_ids=['sensor.node_red'])
        await self.measure('grid_import', 'grid_export')
        await self.check()
        [(code, signature)] = await self.plant()
        [found] = [item for item in self.coordinator.plant_check.shown() if item['check'] == 'E1']
        self.assertEqual((code, found['numbers']['energies']), ('meters_own_sensor', ['grid_import']))
        # Hidden, and the value is missing for a while, as after a restart: it stays hidden.
        await self.coordinator.plant_check.async_request({'dismiss': signature})
        await self.measure()
        await self.check()
        self.assertEqual(await self.plant(), [('meters_unmeasured', '')])
        await self.measure('grid_import')
        await self.check()
        self.assertEqual(await self.plant(), [])

    async def test_a_hidden_warning_returns_after_it_was_solved_although_another_value_is_missing(self):
        self.coordinator.plant_check.attempted = monotonic()
        own = self.coordinator.energy_slices.own_keys()['grid_import']
        double = {'grid_import_emr_keys': ['node_red', own]}
        self.backend.current['measurement'] = dict(double)
        await self.measure('grid_import')
        await self.check()
        found = dict(await self.plant())
        self.assertEqual(set(found), {'meters_double', 'meters_unmeasured'})
        await self.coordinator.plant_check.async_request({'dismiss': found['meters_double']})
        self.backend.current['measurement'] = {'grid_import_emr_keys': [own]}
        await self.check()
        self.assertEqual(self.coordinator.plant_check.dismissed, {})
        self.backend.current['measurement'] = dict(double)
        await self.check()
        self.assertIn('meters_double', dict(await self.plant()))

    async def test_a_click_while_the_hidden_findings_are_written_is_not_lost(self):
        service = self.coordinator.plant_check
        service.attempted = monotonic()
        own = self.coordinator.energy_slices.own_keys()['grid_import']
        self.backend.current['measurement'] = {'grid_import_emr_keys': ['node_red', own]}
        await self.check()
        signature = dict(await self.plant())['meters_double']
        service.dismissed = {'meters:outdated:load:m1': 'E1'}
        writing, go_on, save = asyncio.Event(), asyncio.Event(), service.save_dismissed

        async def slowly(value):
            writing.set()
            await go_on.wait()
            await save(value)
        with patch.object(service, 'save_dismissed', slowly):
            pruned = asyncio.ensure_future(service.prune(service.items))
            await writing.wait()
            clicked = asyncio.ensure_future(service.async_request({'dismiss': signature}))
            await asyncio.sleep(0)
            go_on.set()
            await asyncio.gather(pruned, clicked)
        self.assertEqual(service.dismissed, {signature: 'E1'})

    async def test_the_plant_check_says_why_it_cannot_look_at_the_meters(self):
        self.coordinator.plant_check.attempted = monotonic()
        await self.plant()
        meters = self.coordinator.eos_meters
        self.backend.hosts = ()
        meters.schedule()
        await meters.task
        self.assertEqual(await self.plant(), [('meters_unreachable', '')])
        # A short outage of EOS changes nothing of what was found before.
        self.backend.hosts = None
        self.backend.current['load']['provider'] = 'LoadAkkudoktorAdjusted'
        await self.check()
        before = await self.plant()
        self.backend.hosts = ()
        meters.due = float('-inf')
        meters.schedule()
        await meters.task
        self.assertEqual(await self.plant(), before)
        with patch.object(meters, 'external', return_value=True):
            await self.coordinator.plant_check.meters_changed()
        self.assertEqual(await self.plant(), [('meters_external', '')])

    async def test_a_failing_plant_check_does_not_fail_the_choice_of_a_meter(self):
        await self.plant()
        await self.measure('grid_import')
        with patch.object(self.coordinator.eos_meters, 'checked', side_effect=ValueError('private-value')), \
                self.assertLogs('custom_components.eos_energiezentrale', 'WARNING') as logs:
            answer = await self.decide(grid_import='send')
        self.assertTrue(answer['success'], answer)
        self.assertIn('plant_check meters_failed: ValueError', '\n'.join(logs.output))
        self.assertNotIn('private-value', '\n'.join(logs.output))

    async def test_meters_left_side_by_side_stay_accepted_until_another_one_appears(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['solar']
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own, 'barn']}
        self.assertEqual((await self.check())['solar'], 'parallel')
        self.assertTrue((await self.decide(solar='leave'))['success'])
        self.assertEqual(self.writes(), [])
        self.assertIsNone(self.issue())
        # Also after a restart.
        self.coordinator = EnergyCoordinator(self.hass, self.entry, self.app)
        self.assertEqual((await self.check())['solar'], 'accepted')
        self.backend.current['measurement']['pv_production_emr_keys'].append('garage')
        self.assertEqual((await self.check())['solar'], 'parallel')
        self.assertIsNotNone(self.issue())

    async def test_a_meter_the_user_removed_is_asked_about_again_when_it_comes_back(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['solar']
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own, 'barn']}
        await self.measure('solar')
        await self.check()
        self.assertTrue((await self.decide(solar='leave'))['success'])
        self.assertEqual((await self.check())['solar'], 'accepted')
        self.assertTrue((await self.decide(solar='send'))['success'])
        self.assertEqual(json.loads(self.coordinator.eos_meters.path.read_text(encoding='utf-8')), {})
        self.backend.current['measurement']['pv_production_emr_keys'] = [own, 'barn']
        self.assertEqual((await self.check())['solar'], 'parallel')
        self.assertIsNotNone(self.issue())

    async def test_leaving_meters_side_by_side_replaces_a_former_own_key(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['solar']
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own + '-9', 'barn']}
        self.assertEqual((await self.check())['solar'], 'parallel')
        self.assertTrue((await self.decide(solar='leave'))['success'])
        self.assertEqual(self.backend.current['measurement']['pv_production_emr_keys'], [own, 'barn'])
        self.assertTrue(self.backend.saved)
        self.assertEqual(self.shown()['solar']['state'], 'accepted')
        self.assertIsNone(self.issue())

    async def test_meters_left_side_by_side_in_the_wizard_are_not_asked_about_again(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['solar']
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own, 'barn']}
        loaded = (await self.client.request('eos_setup', {'operation': 'load'}))['result']
        self.assertNotIn('solar', loaded['draft']['meter_sources'])
        for answer, state in (({}, 'parallel'), ({'solar': 'leave'}, 'accepted')):
            draft = {**loaded['draft'], 'latitude': 48.1, 'longitude': 11.5, 'meter_sources': {**loaded['draft']['meter_sources'], **answer}}
            preview = await self.client.request('eos_setup', {'operation': 'preview', 'draft': draft})
            applied = await self.client.request('eos_setup', {'operation': 'apply', 'token': preview['result']['token'], 'confirm': True})
            self.assertTrue(applied['success'], applied)
            # Without an answer nothing of the two changes.
            self.assertEqual(self.backend.current['measurement']['pv_production_emr_keys'], [own, 'barn'])
            # The setup asks for a new check at once.
            self.assertEqual(self.coordinator.eos_meters.due, float('-inf'))
            self.assertEqual((await self.check())['solar'], state)
        self.assertIsNone(self.issue())

    async def test_leaving_the_meters_ends_the_notice_also_when_the_own_value_can_no_longer_be_sent(self):
        await ir.async_load(self.hass, load_empty=True)
        # EOS plans the heat pump, whose power is not measured: there is no house consumption without it.
        self.configure(heat_entity='')
        self.backend.current['devices']['heat_sources'] = {'heat': {'enabled': True}}
        self.backend.current['measurement'] = {'load_emr_keys': ['energiezentrale-load-emr', 'node_red']}
        self.assertEqual((await self.check())['load'], 'parallel')
        self.assertTrue((await self.decide(load='leave'))['success'])
        self.assertEqual(self.backend.current['measurement']['load_emr_keys'], ['node_red'])
        self.assertEqual(self.shown()['load']['state'], 'other')
        self.assertIsNone(self.issue())

    async def test_a_check_that_read_before_a_decision_does_not_bring_the_notice_back(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['solar']
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own, 'barn']}
        self.assertEqual((await self.check())['solar'], 'parallel')
        setup, meters = self.coordinator.commissioning.setup, self.coordinator.eos_meters
        real_read, real_change, read, decided = setup.read_meters, meters.change, threading.Event(), threading.Event()

        def slow(own_meters):
            # The check has its answer from EOS, but its thread only goes on after the decision.
            states = real_read(own_meters)
            read.set()
            decided.wait(10)
            return states

        def change(choices):
            try:
                return real_change(choices)
            finally:
                decided.set()
        with patch.object(setup, 'read_meters', side_effect=slow), patch.object(meters, 'change', side_effect=change):
            meters.due = float('-inf')
            meters.schedule()
            await self.hass.async_add_executor_job(read.wait, 10)
            answer = await self.decide(solar='keep')
            await meters.task
        self.assertTrue(answer['success'], answer)
        self.assertEqual(self.shown()['solar']['state'], 'other')
        self.assertIsNone(self.issue())
        # The next cycle checks anew instead of waiting a quarter of an hour.
        self.assertEqual(meters.due, float('-inf'))

    async def test_a_named_load_meter_that_went_away_is_no_longer_measured(self):
        start = datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)
        self.configure(load_energy_entity='sensor.house_only')
        service = self.coordinator.energy_slices

        def read(second, kwh):
            stamp = (start + timedelta(seconds=second)).isoformat()
            self.app.energy_inputs = {'time': stamp, 'readings': {'solar': [0, stamp], 'grid': [500, stamp]}, 'counters': {},
                                      'expected': ['solar', 'grid'], 'load_meter': kwh}
            service.observe(None)
        self.backend.current['measurement'] = {'load_emr_keys': ['node_red']}
        await self.hass.async_add_executor_job(read, 0, 5000.)
        await self.hass.async_add_executor_job(read, 300, None)
        key = service.own_keys()['load']
        # A short pause changes nothing.
        self.assertIn('load', service.measured())
        self.assertEqual(service.meters()[key], (start, 5000.))
        await self.check()
        self.assertTrue(self.shown()['load']['available'])
        for second in range(900, 7200, 600):
            await self.hass.async_add_executor_job(read, second, None)
        await self.coordinator.publish_snapshot()
        self.assertFalse(self.shown()['load']['available'])
        self.assertNotIn(key, service.meters())
        self.assertFalse((await self.decide(load='send'))['success'])
        self.assertEqual(self.backend.current['measurement']['load_emr_keys'], ['node_red'])

    async def test_a_choice_eos_took_but_did_not_save_is_saved_by_the_next_check(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['solar']
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own, 'barn']}
        await self.check()
        await self.measure('solar')
        self.backend.fail_save = True
        refused = await self.decide(solar='send')
        self.assertEqual(refused['error']['translation_placeholders']['reason'], 'setup_save_failed')
        # EOS holds the choice in memory only; the next cycle looks again instead of waiting a quarter of an hour.
        self.assertEqual(self.backend.current['measurement']['pv_production_emr_keys'], [own])
        self.assertEqual(self.coordinator.eos_meters.due, float('-inf'))
        # While EOS still cannot save, the check tries again soon, and goes on finding meters side by side.
        grid = self.coordinator.energy_slices.own_keys()['grid_import']
        self.backend.current['measurement']['grid_import_emr_keys'] = [grid, 'node_red']
        states = await self.check()
        self.assertEqual((states['solar'], states['grid_import']), ('own', 'parallel'))
        self.assertLessEqual(self.coordinator.eos_meters.due, monotonic() + eos_meters.RETRY_S)
        self.assertFalse(self.backend.saved)
        self.backend.current['measurement']['grid_import_emr_keys'] = [grid]
        self.backend.fail_save = False
        self.assertEqual((await self.check())['solar'], 'own')
        self.assertTrue(self.backend.saved)
        self.assertIsNone(self.issue())

    async def test_no_notice_comes_back_after_the_integration_stopped(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own['solar'], 'barn'], 'load_emr_keys': [own['load'], 'x']}
        await self.check()
        self.assertIsNotNone(self.issue())
        meters = self.coordinator.eos_meters
        real, entered, go = meters.change, threading.Event(), threading.Event()

        def slow(choices):
            entered.set()
            go.wait(10)
            return real(choices)
        with patch.object(meters, 'change', side_effect=slow):
            self.client.next_id += 1
            self.client.connection.async_handle({'id': self.client.next_id, 'type': DOMAIN + '/request', 'action': 'eos_setup',
                                                 'values': {'operation': 'meters', 'choices': {'solar': 'keep'}}})
            await self.hass.async_add_executor_job(entered.wait, 10)
            stop = self.hass.async_create_task(self.coordinator.async_stop())
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertIsNone(self.issue())
            go.set()
            await stop
            await self.hass.async_block_till_done(wait_background_tasks=True)
        # Nothing checks the meters any more, so nothing would ever end a notice again.
        self.assertTrue(self.coordinator.closing)
        self.assertIsNone(self.issue())

    async def test_the_energiezentrale_takes_over_a_meter_an_adapter_that_is_off_left_behind(self):
        # As the wizard of the released version leaves an EOS that read its load meter through Home Assistant: the
        # adapter is off, its entity is still in both lists (EOS enters what its adapter reads in the keys).
        self.backend.current['adapter'] = {'provider': [], 'homeassistant': {
            'load_emr_entity_ids': ['sensor.house'], 'homeassistant_entity_ids': ['sensor.house', 'sensor.pv']}}
        self.backend.current['measurement'] = {'load_emr_keys': ['sensor.house']}
        loaded = (await self.client.request('eos_setup', {'operation': 'load'}))['result']
        # Nothing to ask and no access to ask for: no meter comes from elsewhere.
        self.assertEqual((loaded['meters']['load']['state'], loaded['meters']['load']['others']), ('missing', []))
        self.assertNotIn('load', loaded['draft']['meter_sources'])
        preview = await self.client.request('eos_setup', {'operation': 'preview', 'draft': {**loaded['draft'], 'latitude': 48.1, 'longitude': 11.5}})
        applied = await self.client.request('eos_setup', {'operation': 'apply', 'token': preview['result']['token'], 'confirm': True})
        self.assertTrue(applied['success'], applied)
        self.assertEqual(self.backend.current['measurement']['load_emr_keys'], [self.coordinator.energy_slices.own_keys()['load']])
        self.assertEqual(self.backend.current['adapter']['homeassistant']['load_emr_entity_ids'], ['sensor.house'])
        self.assertEqual((await self.check())['load'], 'own')

    async def test_the_notice_ends_with_the_check(self):
        await ir.async_load(self.hass, load_empty=True)
        own = self.coordinator.energy_slices.own_keys()['solar']
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own, 'barn']}
        await self.check()
        self.assertIsNotNone(self.issue())
        # Unloading, also for another tool that plans EOS from now on: nothing checks the meters any more.
        await self.coordinator.async_stop()
        self.assertIsNone(self.issue())
        self.assertIsNone(self.coordinator.eos_meters.view())

    async def test_the_panel_tells_what_is_measured_now_not_at_the_time_of_the_check(self):
        own = self.coordinator.energy_slices.own_keys()
        self.backend.current['measurement'] = {'pv_production_emr_keys': [own['solar'] + '-7'], 'load_emr_keys': ['node_red']}
        # Right after a start no slice is final yet.
        await self.measure()
        await self.check()
        self.assertEqual({name: row['available'] for name, row in self.shown().items()}, dict.fromkeys(self.shown(), False))
        await self.measure('solar', 'load')
        await self.coordinator.publish_snapshot()
        self.assertEqual({name for name, row in self.shown().items() if row['available']}, {'solar', 'load'})

    async def test_a_damaged_list_of_accepted_meters_only_asks_again(self):
        self.coordinator.eos_meters.path.write_text('[1', encoding='utf-8')
        self.backend.current['measurement'] = {'load_emr_keys': [self.coordinator.energy_slices.own_keys()['load'], 'x']}
        self.assertEqual((await self.check())['load'], 'parallel')

    async def test_an_unknown_choice_changes_nothing_and_an_unreachable_eos_keeps_the_last_state(self):
        for choices in ({}, {'load': 'all'}, {'car': 'send'}):
            self.assertFalse((await self.decide(**choices))['success'])
        self.assertEqual(self.writes(), [])
        states = await self.check()
        self.backend.hosts = set()
        self.assertEqual(await self.check(), states)
        self.assertFalse((await self.decide(load='send'))['success'])

    async def test_an_eos_planned_by_another_tool_is_neither_checked_nor_changed(self):
        with patch.object(self.coordinator.eos_meters, 'external', return_value=True):
            self.coordinator.eos_meters.schedule()
        self.assertIsNone(self.coordinator.eos_meters.task)
        self.assertIsNone(self.coordinator.eos_meters.view())

    async def test_another_pv_inverter_makes_new_sensors_and_a_new_key_for_eos(self):
        await ir.async_load(self.hass, load_empty=True)
        registry = er.async_get(self.hass)
        roofs = [{'id': name, 'name': name, 'kind': 'inverter', 'plugin': 'generic', 'grid_source': False,
                  'parameters': {'solar': f'sensor.{name}', 'inverter_ac': f'sensor.{name}_ac'}} for name in ('east', 'west')]
        options = {'wallbox_type': 'none', 'pv_entity': '', 'grid_entity': 'sensor.grid'}
        totals = {'solar': 1., 'grid_import': 2.}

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
            return {name: self.backend.current['measurement'][name + '_emr_keys'] for name in ('pv_production', 'grid_import')}

        def own(key):
            return registry.async_get_entity_id('sensor', DOMAIN, f'{self.entry.entry_id}_computed_{key}')

        def added():
            return [entity for platform in platforms for entity in platform.entities.values()]

        await start(roofs[:1])
        first = {name: own(name) for name in totals}
        self.assertEqual(await set_up(), {'pv_production': ['energiezentrale-pv-emr'], 'grid_import': ['energiezentrale-grid-import-emr']})
        # The user uses both sensors, for example in the energy dashboard.
        for entity in first.values():
            registry.async_update_entity(entity, disabled_by=None)
        self.coordinator.energy_slices.energy.kwh.update(solar=5., grid_import=7.)
        self.coordinator.energy_slices.dirty = True
        self.coordinator.energy_slices.save()

        # The same devices again: nothing changes.
        await start(roofs[:1])
        self.assertIsNone(own('solar_2'))
        self.assertEqual((await self.check())['solar'], 'own')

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
        self.assertEqual((await self.check())['solar'], 'outdated')
        self.assertIsNotNone(self.issue())

        self.assertEqual(await set_up(), {'pv_production': ['energiezentrale-pv-emr-2'], 'grid_import': ['energiezentrale-grid-import-emr']})
        self.assertEqual((await self.check())['solar'], 'own')
        self.assertIsNone(self.issue())
        # The number stays over a restart.
        await start(roofs)
        self.assertIsNone(own('solar_3'))

    async def test_a_token_is_checked_by_home_assistant_before_eos_gets_it(self):
        self.backend.current['adapter'] = {'provider': ['HomeAssistant'], 'homeassistant': {'load_emr_entity_ids': ['sensor.house']}}
        await async_process_ha_core_config(self.hass, {'internal_url': 'http://192.168.1.5:8123'})
        user = await self.hass.auth.async_create_user('EOS')
        refresh = await self.hass.auth.async_create_refresh_token(
            user, client_name='EOS', token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN, access_token_expiration=timedelta(days=1))
        valid = self.hass.auth.async_create_access_token(refresh)
        draft = (await self.client.request('eos_setup', {'operation': 'load'}))['result']['draft']
        self.assertEqual((draft['ha_url'], draft['ha_token']), ('http://192.168.1.5:8123', ''))
        session = self.hass.auth.async_create_access_token(await self.hass.auth.async_create_refresh_token(user, client_id='http://panel'))
        # The token of a session ends after half an hour: EOS needs a long-lived one.
        for token in ('eyJhbGciOiJIUzI1NiJ9.e30.unknown-token', 5, ['x'], session):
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
