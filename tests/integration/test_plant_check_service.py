"""The plant check inside Home Assistant: data from the statistics, the energy dashboard and EOS; panel and file."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import json
from unittest.mock import Mock, patch

from homeassistant.components.energy.data import async_get_manager
from homeassistant.helpers import entity_registry as er

from custom_components.eos_energiezentrale.bridge import plant_check
from custom_components.eos_energiezentrale.const import DEFAULTS, DOMAIN
from custom_components.eos_energiezentrale.diagnostics import async_get_config_entry_diagnostics
from helpers.common import ROOT
from helpers.homeassistant import HomeAssistantCase, WebSocketClient
from helpers.plant_data import ZONE, weather

SYSTEMS = {'sensor.pv_roof_energy': ('Dach', 12.), 'sensor.pv_carport_energy': ('Carport', 3.)}
OWN = ('house', 'house_total', 'battery_soc', 'price')


class Statistics:
    """Invented statistics of a house: every value of the recorder is made up from the time of day."""

    def __init__(self):
        self.failure = None
        # The carport system yields a third from this day on; the meter is silent every night from 2 to 4 o'clock.
        self.broken_from = None

    async def read(self, hass, entities, start, end, *, period='hour', types=('mean',), units=None):
        # A real database takes a moment; the page must not wait for it.
        await asyncio.sleep(0)
        if self.failure:
            raise self.failure
        if period == 'month':
            return {entity: self.months(entity, start, end) for entity in entities}
        step = timedelta(minutes=5) if period == '5minute' else timedelta(hours=1)
        result = {entity: [] for entity in entities}
        moment = start
        while moment < end:
            local = moment.astimezone(ZONE)
            for entity, rows in result.items():
                value = self.value(entity, local, period)
                if value is not None:
                    rows.append({'start': moment.timestamp(), types[0]: value})
            moment += step
        return result

    def months(self, entity, start, end):
        """A round number of kWh for every month, at the local start of the month."""
        rows, month = [], start.astimezone(ZONE).date().replace(day=1)
        while (moment := datetime.combine(month, datetime.min.time(), ZONE)) < end:
            rows.append({'start': moment.timestamp(), 'change': SYSTEMS[entity][1] * 10})
            month = (month + timedelta(days=31)).replace(day=1)
        return rows

    def value(self, entity, local, period):
        day, night = local.date(), local.hour < 5
        if entity in SYSTEMS:
            name, size = SYSTEMS[entity]
            if not 10 <= local.hour < 16:
                return 0.
            broken = .3 if name == 'Carport' and self.broken_from and day >= self.broken_from else 1.
            return size * weather(day) * broken / 6
        if entity == 'sensor.grid':
            return None if period == '5minute' and 2 <= local.hour < 4 else 200.
        if entity == 'sensor.eos_house':
            return 300. if night else 800.
        if entity == 'sensor.eos_house_total':
            return 500.
        if entity == 'sensor.eos_price':
            return 30.
        return 100.


class PlantCheckTests(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = WebSocketClient(self.hass)
        # On the equator the season never ends the comparison of the systems.
        self.hass.config.latitude, self.hass.config.longitude = 0.0, 0.0
        registry = er.async_get(self.hass)
        for key in OWN:
            registry.async_get_or_create('sensor', DOMAIN, f'{self.entry.entry_id}_{key}',
                                         suggested_object_id=f'eos_{key}')
        for entity, (name, _) in SYSTEMS.items():
            self.hass.states.async_set(entity, '1', {'friendly_name': name})
        manager = await async_get_manager(self.hass)
        await manager.async_update({'energy_sources': [
            {'type': 'solar', 'stat_energy_from': entity, 'config_entry_solar_forecast': None} for entity in SYSTEMS]})
        self.statistics = Statistics()
        self.reader = patch.object(plant_check, 'read_statistics', self.statistics.read)
        self.reader.start()
        self.addCleanup(self.reader.stop)

    def start(self):
        coordinator, app = self.controller()
        app.config.options = {**DEFAULTS, 'pv_entity': 'sensor.pv', 'grid_entity': 'sensor.grid',
                              'house_entity': 'sensor.house'}
        app.config.eos.pv_planes.return_value = [('Dach', 3., None), ('Carport', 1., 0.8)]
        return coordinator

    async def check(self, values=None):
        answer = await self.client.request('plant_check', values or {})
        self.assertTrue(answer['success'], answer)
        return answer['result']

    async def ready(self):
        await self.check()
        await self.settle()
        return await self.check()

    def today(self):
        return plant_check.datetime.now(ZONE).date()

    async def test_the_page_starts_a_run_and_shows_what_it_found(self):
        self.statistics.broken_from = self.today() - timedelta(days=20)
        self.start()
        first = await self.check()
        self.assertEqual((first['status'], first['checking']), ('collecting', True))
        await self.settle()
        result = await self.check()
        self.assertEqual((result['status'], result['checking'], result['problems']), ('ready', False, []))
        found = {item['check']: item for item in result['findings']}
        self.assertEqual(set(found), {'M5', 'S5'})
        self.assertEqual((found['S5']['subject'], found['S5']['numbers']['since']),
                         ('Carport', self.statistics.broken_from.isoformat()))
        self.assertEqual(found['M5']['numbers']['start'], '02:00')
        self.assertIn(('A13', 'no_battery'), [(item['check'], item['code']) for item in result['unknown']])
        self.assertIn(('G1', 'baseload_ok'), [(item['check'], item['code']) for item in result['ok']])
        [tip] = result['tips']
        self.assertEqual((tip['code'], tip['numbers']['share'], tip['numbers']['price_ct']), ('standby', .4, 30.))
        self.assertIsNotNone(result['checked_at'])

    async def test_the_cards_the_ring_and_the_potential_come_with_the_findings(self):
        self.statistics.broken_from = self.today() - timedelta(days=20)
        self.start()
        result = await self.ready()
        self.assertEqual([entry['check'] for entry in result['ring']],
                         ['M1', 'M2', 'M5', 'W2', 'S1', 'S5', 'M9', 'D13', 'G1', 'A13', 'E1'])
        roof, carport = result['systems']
        self.assertEqual((roof['name'], roof['state'], carport['name']), ('Dach', 'ok', 'Carport'))
        # The drop of the carport is only a note: the invented house never feeds in.
        self.assertEqual((carport['state'], len(carport['findings'])), ('info', 1))
        # Twelve months, the running one last.
        self.assertEqual((len(roof['months']), roof['months'][-1][0], roof['total_kwh']),
                         (12, self.today().replace(day=1).isoformat(), 1440))
        potential = result['potential']
        self.assertEqual((potential['state'], potential['base_w'], potential['share'], potential['price']),
                         ('tip', 300., .4, .3))
        self.assertEqual((len(potential['day']), potential['day'][2], potential['day'][12]), (24, 300, 800))

    async def test_the_snapshot_carries_a_short_summary_that_follows_hiding(self):
        self.statistics.broken_from = self.today() - timedelta(days=20)
        coordinator = self.start()
        self.assertIsNone((await self.poll(coordinator))['plant_check'])
        result = await self.ready()
        summary = (await self.poll(coordinator))['plant_check']
        self.assertEqual((summary['warnings'], summary['checked'], summary['largest']['code']), ([], True, 'standby'))
        self.assertEqual(summary['counts']['info'], 2)
        signature = next(item['signature'] for item in result['findings'] if item['check'] == 'S5')
        await self.check({'dismiss': signature})
        self.assertEqual(coordinator.data['plant_check']['counts']['info'], 1)
        await self.check({'restore': True})
        self.assertEqual(coordinator.data['plant_check']['counts']['info'], 2)

    async def test_yield_in_the_dark_is_looked_at_over_the_whole_time_of_the_systems(self):
        coordinator = self.start()
        raw, _ = await coordinator.plant_check.collect(datetime.now(timezone.utc))
        # On the equator about ten whole hours of every night of the last months are dark.
        self.assertGreater(len(raw['night_hours']), plant_check.SYSTEM_DAYS * 10)
        self.assertEqual(set(raw['months']), set(SYSTEMS))

    async def test_a_dismissed_finding_stays_hidden_after_a_restart_until_restored(self):
        self.statistics.broken_from = self.today() - timedelta(days=20)
        self.start()
        result = await self.ready()
        signature = next(item['signature'] for item in result['findings'] if item['check'] == 'S5')
        hidden = await self.check({'dismiss': signature})
        self.assertEqual((hidden['hidden'], [item['check'] for item in hidden['findings']]), (1, ['M5']))
        self.assertEqual(json.loads((self.directory / 'plant_check.json').read_text(encoding='utf-8')),
                         {'dismissed': {signature: 'S5'}})
        self.start()
        again = await self.ready()
        self.assertEqual((again['hidden'], [item['check'] for item in again['findings']]), (1, ['M5']))
        restored = await self.check({'restore': True})
        self.assertEqual((restored['hidden'], {item['check'] for item in restored['findings']}), (0, {'M5', 'S5'}))

    async def test_a_dismissal_ends_when_the_finding_is_gone(self):
        self.statistics.broken_from = self.today() - timedelta(days=20)
        coordinator = self.start()
        result = await self.ready()
        signature = next(item['signature'] for item in result['findings'] if item['check'] == 'S5')
        await self.check({'dismiss': signature})
        self.statistics.broken_from = None
        coordinator.plant_check.next_run = 0
        await self.poll(coordinator)
        await self.settle()
        self.assertEqual(json.loads((self.directory / 'plant_check.json').read_text(encoding='utf-8')),
                         {'dismissed': {}})

    async def test_the_poll_runs_the_check_once_a_day_at_most(self):
        coordinator = self.start()
        service = coordinator.plant_check
        await self.poll(coordinator)
        self.assertIsNone(service.task)
        service.next_run = 0
        await self.poll(coordinator)
        task = service.task
        await self.settle()
        self.assertIsNotNone(service.result)
        await self.poll(coordinator)
        self.assertIs(service.task, task)

    async def test_a_run_before_the_measurement_check_is_repeated_once_that_has_a_result(self):
        coordinator = self.start()
        # The yearly calculation is done, so only the measurement check is missing.
        self.calculated(coordinator, {'state': 'none'})
        service = coordinator.plant_check
        result = await self.ready()
        self.assertIn(('M1', 'not_checked_yet'), [(item['check'], item['code']) for item in result['unknown']])
        # Within the hour, not only the next day.
        self.assertAlmostEqual(service.next_run - service.checked, plant_check.STALE_S, places=3)
        # A result that stays away does not repeat the run, even after the minute between two runs.
        task = service.task
        service.attempted -= plant_check.RETRY_S
        await self.check()
        self.assertIs(service.task, task)
        coordinator.measurement_check.result = {'status': 'ok', 'findings': [], 'checks': ['balance', 'night'],
                                                'hours': 168}
        # Once it is there, opening the page runs the check again, but not right after the last run.
        service.attempted += plant_check.RETRY_S
        await self.check()
        self.assertIs(service.task, task)
        service.attempted -= plant_check.RETRY_S
        await self.check()
        self.assertIsNot(service.task, task)
        await self.settle()
        result = await self.check()
        self.assertIn(('M1', 'measurements_ok'), [(item['check'], item['code']) for item in result['ok']])
        self.assertAlmostEqual(service.next_run - service.checked, plant_check.INTERVAL_S, places=3)

    def calculated(self, coordinator, curtailed):
        """As after a run of the yearly calculation."""
        coordinator.what_if.last, coordinator.what_if.loaded = {'curtailed': curtailed}, True

    async def test_what_the_yearly_calculation_found_is_shown(self):
        coordinator = self.start()
        weeks, periods = [['2026-06-29', 40., 0.]], [{'from': '2026-07-01', 'to': '2026-07-02', 'kwh': 40., 'why': 'full'}]
        self.calculated(coordinator, {
            'state': 'unwanted', 'storage': True, 'from': '2025-07-01', 'whole_year': True, 'days': 2, 'recent_days': 0,
            'blind_days': 0, 'kwh': 40., 'recent_kwh': 0., 'unwanted_kwh': 40., 'eur': 3.1, 'recent_since': '2026-07-01',
            'unwanted_since': '2026-07-01', 'weeks': weeks, 'periods': periods})
        result = await self.ready()
        [found] = [item for item in result['findings'] if item['check'] == 'D13']
        self.assertEqual((found['code'], found['numbers']['kwh']), ('curtailed_unwanted', 40.))
        self.assertEqual(found['chart'], {'type': 'curtailed', 'values': weeks, 'periods': periods})

    async def test_opening_the_page_checks_again_once_the_yearly_calculation_has_something_new(self):
        coordinator = self.start()
        coordinator.measurement_check.result = {'status': 'ok', 'findings': [], 'checks': ['balance', 'night'],
                                                'hours': 168}
        service = coordinator.plant_check
        result = await self.ready()
        self.assertIn(('D13', 'not_calculated'), [(item['check'], item['code']) for item in result['unknown']])
        # The first yearly calculation comes within the hour.
        self.assertAlmostEqual(service.next_run - service.checked, plant_check.STALE_S, places=3)
        for curtailed, expected in (({'state': 'none'}, ('D13', 'not_curtailed')),
                                    ({'state': 'unknown', 'reason': 'no_export'}, ('D13', 'no_export'))):
            self.calculated(coordinator, curtailed)
            service.attempted -= plant_check.RETRY_S
            task = service.task
            await self.check()
            self.assertIsNot(service.task, task)
            await self.settle()
            result = await self.check()
            self.assertIn(expected, [(item['check'], item['code']) for item in result['ok'] + result['unknown']])
            self.assertAlmostEqual(service.next_run - service.checked, plant_check.INTERVAL_S, places=3)
        # Nothing new: the page shows what there is.
        task = service.task
        service.attempted -= plant_check.RETRY_S
        await self.check()
        self.assertIs(service.task, task)

    async def test_unreadable_statistics_are_named_and_count_as_not_checkable(self):
        self.statistics.failure = KeyError('recorder')
        coordinator = self.start()
        result = await self.ready()
        self.assertEqual(result['problems'], ['recorder_missing'])
        self.assertEqual(result['findings'], [])
        self.assertNotIn('M5', [item['check'] for item in result['ok']])
        # It is tried again within the hour, not only the next day.
        self.assertLess(coordinator.plant_check.next_run - coordinator.plant_check.checked, 3601)
        self.assertEqual((await self.poll(coordinator))['errors'], {})

    async def test_a_failing_run_leaves_the_integration_running(self):
        coordinator = self.start()
        with patch.object(plant_check, 'check_plant', side_effect=ValueError('private-value')):
            with self.assertLogs('custom_components.eos_energiezentrale', 'WARNING') as logs:
                result = await self.ready()
        self.assertEqual((result['status'], result['checking']), ('collecting', False))
        self.assertNotIn('private-value', ''.join(logs.output))
        # An open page asks again; the failed run is not repeated at once, but it is after a minute.
        service = coordinator.plant_check
        task = service.task
        self.assertFalse((await self.check())['checking'])
        self.assertIs(service.task, task)
        service.attempted -= plant_check.RETRY_S
        await self.check()
        self.assertIsNot(service.task, task)
        await self.settle()
        self.assertEqual((await self.check())['status'], 'ready')

    async def test_diagnostics_and_log_keep_names_and_entities_private(self):
        self.statistics.broken_from = self.today() - timedelta(days=20)
        self.start()
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            await self.ready()
        report = (await async_get_config_entry_diagnostics(self.hass, self.entry))['plant_check']
        self.assertEqual(report['status'], 'ready')
        # The invented house never feeds in, so the drop is only a note.
        self.assertIn({'check': 'S5', 'state': 'finding', 'code': 'yield_drop', 'severity': 'info'},
                      report['items'])
        for text in (json.dumps(report), ''.join(logs.output)):
            for private in ('Carport', 'sensor.', 'Dach'):
                self.assertNotIn(private, text)

    async def test_months_and_the_first_month_of_the_cards(self):
        self.assertEqual(plant_check.first_month(date(2026, 12, 26)), date(2026, 1, 1))
        self.assertEqual(plant_check.first_month(date(2026, 1, 15)), date(2025, 2, 1))
        rows = [{'start': datetime(2025, 12, 31, 23, tzinfo=timezone.utc).timestamp(), 'change': 10.},
                {'start': datetime(2026, 1, 31, 23, tzinfo=timezone.utc).timestamp(), 'change': 20.}]
        self.assertEqual(plant_check.monthly_energy(rows, ZONE), {date(2026, 1, 1): 10., date(2026, 2, 1): 20.})

    async def test_invalid_requests_are_rejected_without_repeating_them(self):
        self.start()
        for values in ({'dismiss': 1}, {'restore': 'private'}, {'private': 1},
                       {'dismiss': 'private', 'restore': True}):
            answer = await self.client.request('plant_check', values)
            self.assertEqual(answer['error']['code'], 'invalid_plant_check')
            self.assertNotIn('private', str(answer))
        for language in ('de', 'en', 'es'):
            path = ROOT / 'custom_components' / 'eos_energiezentrale' / 'energy' / 'i18n' / f'{language}.json'
            texts = json.loads(path.read_text(encoding='utf-8'))['messages']
            for key in ('action.plant_check', 'error.invalid_plant_check', 'error.plant_check_unavailable'):
                self.assertIn(key, texts)
