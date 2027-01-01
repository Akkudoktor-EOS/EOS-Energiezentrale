"""The what-if calculation inside Home Assistant: from the meters to the page, kept in a file, only when asked for the
exchange prices, never in the way of anything."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import sys
from unittest.mock import patch

from homeassistant.components.energy.data import async_get_manager
from homeassistant.helpers import entity_registry as er

from custom_components.eos_energiezentrale.bridge import market_prices, what_if, what_if_data
from custom_components.eos_energiezentrale.bridge.configuration import GUIDED_TARIFF
from custom_components.eos_energiezentrale.const import DEFAULTS, DOMAIN
from custom_components.eos_energiezentrale.diagnostics import async_get_config_entry_diagnostics
from helpers.homeassistant import HomeAssistantCase, WebSocketClient
from helpers.plant_data import ZONE
from helpers.smard import Smard

GRID = {'type': 'grid', 'stat_energy_from': 'sensor.in', 'stat_energy_to': 'sensor.out', 'stat_cost': None,
        'stat_compensation': None, 'entity_energy_price': None, 'number_energy_price': None,
        'entity_energy_price_export': None, 'number_energy_price_export': None}
SOURCES = [GRID, {'type': 'solar', 'stat_energy_from': 'sensor.sun', 'config_entry_solar_forecast': None},
           {'type': 'battery', 'stat_energy_from': 'sensor.discharged', 'stat_energy_to': 'sensor.charged'}]


def energy(hour):
    """The meters of one local hour of an invented house: 0.5 kWh used, 12 kWh of sun a day, a small storage."""
    sun = 2. if 10 <= hour < 16 else 0.
    charged = 1. if hour in (11, 12) else 0.
    discharged = .8 if hour in (18, 19) else 0.
    return {'sensor.in': max(0., .5 - sun + charged - discharged), 'sensor.out': max(0., sun - charged - .5),
            'sensor.sun': sun, 'sensor.charged': charged, 'sensor.discharged': discharged}


def fine_meters(hour, usual=energy):
    """``energy`` with decimals: meters that only show whole kWh say nothing about curtailing."""
    return {entity: 1.1 * kwh for entity, kwh in usual(hour).items()}


def dull_days(hour):
    """``energy`` with little sun, which never fills the storage."""
    sun = .6 if 10 <= hour < 16 else 0.
    return {'sensor.in': max(0., .5 - sun), 'sensor.out': max(0., sun - .5), 'sensor.sun': sun,
            'sensor.charged': .1 if hour == 12 else 0., 'sensor.discharged': .08 if hour == 19 else 0.}


class Statistics:
    def __init__(self):
        self.failure = None
        # The price in ct/kWh of a local hour.
        self.price = lambda hour: 32.
        # The meters count only from this moment on.
        self.since = None

    async def read(self, hass, entities, start, end, *, period='hour', types=('mean',), units=None):
        if self.failure:
            raise self.failure
        step = timedelta(minutes=5) if period == '5minute' else timedelta(hours=1)
        result = {entity: [] for entity in entities}
        moment = start
        while moment < end:
            values = energy(moment.astimezone(ZONE).hour)
            values.update({'sensor.eos_house_total': 500.,
                           'sensor.eos_price': self.price(moment.astimezone(ZONE).hour)})
            for entity, rows in result.items():
                if not self.since or moment >= self.since:
                    rows.append({'start': moment.timestamp(), types[0]: values[entity]})
            moment += step
        return result


class WhatIfTests(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = WebSocketClient(self.hass)
        self.hass.config.country = 'DE'
        registry = er.async_get(self.hass)
        for key in ('house_total', 'price'):
            registry.async_get_or_create('sensor', DOMAIN, f'{self.entry.entry_id}_{key}',
                                         suggested_object_id=f'eos_{key}')
        self.manager = await async_get_manager(self.hass)
        await self.manager.async_update({'energy_sources': SOURCES})
        self.statistics, self.smard = Statistics(), Smard()
        for patcher in (patch.object(what_if_data, 'read_statistics', self.statistics.read),
                        patch.object(market_prices, 'async_get_clientsession', return_value=self.smard)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def start(self):
        coordinator, app = self.controller()
        # What the last plan of EOS said about powers; empty before the first one.
        app.eos_powers = {}
        app.config.options = {**DEFAULTS, 'battery_min_soc': 10, 'battery_charge_w': 5000, 'battery_discharge_w': 5000,
                              'pv_entity': 'sensor.pv'}
        app.config.daily['battery_min_soc'] = 10
        app.battery_group_capacity.return_value = None
        app.config.battery.driver = None
        app.config.eos.pv_planes.return_value = [('Dach', 5., None)]
        app.config.eos.battery_accounting.return_value = {'capacity_wh': 10000.}
        app.config.eos.sells_at_market_price.return_value = False
        coordinator.plant_check.result = {'items': [], 'checked_at': None, 'duration_s': 0., 'problems': [],
                                          'tips': [], 'potential': None, 'systems': []}
        return coordinator

    def hold_the_reading(self):
        """Keep runs before their first reading until the returned event is set.

        The websocket client waits for every background task, so these tests ask the coordinator itself."""
        gate, read = asyncio.Event(), what_if.collect

        async def held(*args):
            await gate.wait()
            return await read(*args)

        patcher = patch.object(what_if, 'collect', held)
        patcher.start()
        self.addCleanup(patcher.stop)
        return gate

    def hold_the_check(self, coordinator, items):
        """A first plant check that ends only when the returned event is set."""
        gate = asyncio.Event()

        async def look():
            await gate.wait()
            coordinator.plant_check.result = {'items': items}
            coordinator.plant_check.checked = what_if.monotonic()

        coordinator.plant_check.result = None
        patcher = patch.object(coordinator.plant_check, 'run', look)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(gate.set)
        return gate

    async def ask(self, values=None):
        answer = await self.client.request('what_if', values or {})
        self.assertTrue(answer['success'], answer)
        return answer['result']

    async def ready(self, values=None):
        await self.ask(values)
        await self.settle()
        return await self.ask()

    def stored(self):
        return json.loads((self.directory / 'what_if.json').read_text(encoding='utf-8'))

    async def test_opening_the_page_calculates_and_keeps_the_result(self):
        coordinator = self.start()
        first = await self.ask()
        self.assertEqual((first['status'], first['checking'], first['result']), ('collecting', True, None))
        await self.settle()
        answer = await self.ask()
        self.assertEqual((answer['status'], answer['checking'], answer['missing'], answer['problems']),
                         ('ready', False, None, []))
        self.assertEqual(answer['tariff'], {'state': 'recognised', 'kind': 'fixed'})
        self.assertEqual(answer['assumptions']['fixed_price_ct'], {'value': 32., 'usual': 32., 'recognised': True})
        self.assertEqual(answer['market'], {'consent': False, 'loaded': False, 'failed': False})
        result = answer['result']
        self.assertEqual((result['own'], result['selected'], list(result['tables'])), ('fixed', 'fixed', ['fixed']))
        table = result['tables']['fixed']
        self.assertEqual((table['solar'], table['added'], table['sizes'][table['now']]),
                         ([0, 2, 4, 6, 8], [0, 5, 10, 15], 10.))
        self.assertEqual(table['year'][0][table['now']], 0)
        self.assertEqual((result['has_solar'], result['has_storage'], result['period']['whole_year']), (True, True, True))
        self.assertGreater(result['saved']['year'], 0)
        self.assertIsNone(result['saved']['price_ct'])
        self.assertEqual((len(result['work']), len(result['work'][0])), (5, result['period']['days']))
        self.assertEqual((len(result['too_small']), len(result['too_small'][0])), (5, 4))
        self.assertIsNone(result['tiles']['tariff']['year'])
        self.assertLess(len(json.dumps(answer)), 30_000)
        self.assertEqual(self.smard.paths, [])
        saved = {'saved_year': result['saved']['year']}
        self.assertEqual(coordinator.what_if.summary, saved)
        self.assertEqual((await self.poll(coordinator))['what_if'], saved)
        self.assertEqual(self.stored()['last']['tariff'], 'recognised')

    async def test_after_a_restart_the_stored_result_is_there_at_once(self):
        self.start()
        first = await self.ready()
        coordinator = self.start()
        answer = await self.ask()
        self.assertEqual((answer['checking'], answer['computed_at']), (False, first['computed_at']))
        self.assertEqual(coordinator.what_if.summary, {'saved_year': first['result']['saved']['year']})

    async def test_what_was_found_out_about_curtailing_is_there_after_the_first_run(self):
        coordinator = self.start()
        self.assertIsNone(coordinator.what_if.curtailed())
        with patch.object(sys.modules[__name__], 'energy', fine_meters):
            await self.ready()
        found = coordinator.what_if.curtailed()
        self.assertEqual((found['state'], found['kwh'], found['storage']), ('none', 0., True))
        self.assertEqual(self.stored()['last']['curtailed'], found)

    async def test_a_stored_result_of_the_form_before_is_calculated_again(self):
        self.start()
        await self.ready()
        old = self.stored()
        old.update(version=what_if.VERSION - 1, market=True,
                   assumptions={'storage_cost_eur': 400., 'storage_mode': 'solar'})
        del old['last']['grid_fee']
        (self.directory / 'what_if.json').write_text(json.dumps(old), encoding='utf-8')
        coordinator = self.start()
        first = await self.ask()
        self.assertEqual((first['checking'], first['result']), (True, None))
        await self.settle()
        stored = self.stored()
        self.assertEqual((stored['version'], stored['market']), (what_if.VERSION, True))
        self.assertEqual(stored['assumptions'], {'storage_cost_eur': 400., 'storage_mode': 'solar'})
        self.assertIsNotNone(coordinator.what_if.curtailed())

    async def cheap_nights(self, powers):
        """A run with a cheap night price, so that charging from the grid pays; ``powers``: what EOS planned with."""
        self.statistics.price = lambda hour: 10. if hour < 6 else 40.
        coordinator = self.start()
        coordinator.app.eos_powers = powers
        with patch.object(sys.modules[__name__], 'energy', dull_days):
            return await self.ready()

    def spent(self, answer):
        return answer['result']['tables']['own']['use_year'][0][0]['spent']

    async def test_without_grid_charging_in_eos_the_storage_takes_nothing_from_the_grid_unless_chosen(self):
        answer = await self.cheap_nights({'eos_grid_charge_w': 0})
        self.assertEqual((answer['result']['storage']['grid_kw'], answer['result']['storage']['assumed']), (0., []))
        self.assertEqual((answer['mode']['value'], answer['result']['tables']['own']['mode']), ('solar', 'solar'))
        chosen = await self.ready({'assumptions': {'storage_mode': 'grid'}})
        self.assertEqual(chosen['mode']['value'], 'grid')
        self.assertLess(self.spent(chosen), self.spent(answer) - 100)
        coordinator = self.start()
        coordinator.app.eos_powers = {'eos_grid_charge_w': 0}
        restarted = await self.ask()
        self.assertEqual((restarted['checking'], restarted['mode']['value']), (False, 'grid'))
        self.assertEqual(self.spent(restarted), self.spent(chosen))

    async def test_before_the_first_plan_the_grid_power_is_assumed(self):
        answer = await self.cheap_nights({})
        storage = answer['result']['storage']
        self.assertEqual((storage['grid_kw'], storage['charge_kw'], storage['assumed']), (5., 5., ['grid']))
        self.assertEqual(answer['mode']['value'], 'grid')

    async def test_meters_of_whole_kwh_say_nothing_about_curtailing(self):
        coordinator = self.start()
        await self.ready()
        self.assertEqual(coordinator.what_if.curtailed(), {'state': 'unknown', 'reason': 'whole_kwh'})

    async def test_without_a_meter_of_the_feed_in_nobody_can_tell_about_curtailing(self):
        await self.manager.async_update({'energy_sources': [{**GRID, 'stat_energy_to': None}, *SOURCES[1:]]})
        coordinator = self.start()
        answer = await self.ready()
        self.assertEqual(coordinator.what_if.curtailed(), {'state': 'unknown', 'reason': 'no_export'})
        self.assertEqual((answer['result']['export_missing'], answer['result']['curtailed']), (True, None))

    async def test_an_unreadable_file_is_ignored(self):
        (self.directory / 'what_if.json').write_text('{"version": 1, "assumptions": {"solar_cost_eur": 1}, "last": 5}',
                                                    encoding='utf-8')
        self.start()
        answer = await self.ask()
        self.assertEqual((answer['status'], answer['assumptions']['solar_cost_eur']['value']), ('collecting', 1000.))
        await self.settle()

    async def test_a_stored_value_that_no_longer_fits_is_left_out_alone(self):
        self.start()
        first = await self.ready()
        kept = {'storage_cost_eur': 400., 'storage_mode': 'solar'}
        stored = self.stored()
        # A value outside today's limits and a name that this version does not know.
        stored.update(market=True, assumptions={**kept, 'solar_cost_eur': 1., 'a_name_of_another_version': 1.})
        (self.directory / 'what_if.json').write_text(json.dumps(stored), encoding='utf-8')
        coordinator = self.start()
        with self.assertNoLogs(what_if.__name__, 'WARNING'):
            answer = await self.ask()
        self.assertEqual((coordinator.what_if.chosen, coordinator.what_if.consent), (kept, True))
        self.assertEqual((answer['checking'], answer['computed_at']), (False, first['computed_at']))
        self.assertEqual(answer['assumptions']['solar_cost_eur']['value'], 1000.)

    async def read_stored(self):
        coordinator = self.start()
        await coordinator.what_if.load()
        return coordinator.what_if.chosen, coordinator.what_if.consent, coordinator.what_if.last

    async def test_a_file_that_cannot_be_read_is_logged_and_gives_nothing(self):
        for content, error in ((b'{"version": 5,', 'JSONDecodeError'), (b'\xff', 'UnicodeDecodeError'),
                               (b'[]', 'ValueError')):
            (self.directory / 'what_if.json').write_bytes(content)
            with self.assertLogs(what_if.__name__, 'WARNING') as logs:
                self.assertEqual(await self.read_stored(), ({}, False, None))
            self.assertEqual([record.getMessage() for record in logs.records], [f'what_if load_failed: {error}'])

    async def test_no_file_and_a_sound_one_are_read_without_a_warning(self):
        last = {'computed_at': '2026-05-01T00:00:00+00:00', 'missing': {'code': 'no_grid'}, 'curtailed': None}
        with self.assertNoLogs(what_if.__name__, 'WARNING'):
            self.assertEqual(await self.read_stored(), ({}, False, None))
            (self.directory / 'what_if.json').write_text(json.dumps(
                {'version': what_if.VERSION, 'assumptions': {'storage_cost_eur': 400.}, 'market': True,
                 'last': last}), encoding='utf-8')
            self.assertEqual(await self.read_stored(), ({'storage_cost_eur': 400.}, True, last))

    async def test_the_poll_calculates_once_a_day_after_the_first_minutes(self):
        coordinator = self.start()
        await self.poll(coordinator)
        await self.settle()
        self.assertIsNone(coordinator.what_if.last)
        coordinator.what_if.next_run = 0
        await self.poll(coordinator)
        await self.settle()
        self.assertIsNotNone(coordinator.what_if.last)
        self.assertGreater(coordinator.what_if.next_run - what_if.monotonic(), what_if.STALE_S)

    async def test_the_plant_check_looks_at_the_entered_power_first(self):
        coordinator = self.start()
        coordinator.plant_check.result = None

        async def look():
            coordinator.plant_check.result = {'items': [{'check': 'M9', 'state': 'finding', 'code': 'peak_low',
                                                         'signature': 'peak:sensor.sun'}]}
            coordinator.plant_check.checked = what_if.monotonic()

        with patch.object(coordinator.plant_check, 'run', look):
            answer = await self.ready()
        self.assertEqual(answer['result']['tables']['fixed']['solar'], [0])
        self.assertIsNone(answer['result']['feed']['balcony'])

    async def test_the_first_calculation_waits_for_the_plant_check(self):
        coordinator = self.start()
        gate = self.hold_the_check(coordinator, [{'check': 'M9', 'state': 'finding', 'code': 'peak_low',
                                                  'signature': 'peak:sensor.sun'}])
        collected, read = [], what_if.collect

        async def counted(*args):
            collected.append(args)
            return await read(*args)

        with patch.object(what_if, 'collect', counted):
            # The websocket client would wait for the held check itself.
            await coordinator.what_if.async_request({})
            await asyncio.sleep(.2)
            self.assertEqual((coordinator.plant_check.running(), collected, coordinator.what_if.last), (True, [], None))
            gate.set()
            await coordinator.what_if.task
        # With what the check found: the entered power is doubted, so there is nothing to scale more solar with.
        self.assertEqual(coordinator.what_if.last['result']['tables']['fixed']['solar'], [0])

    async def test_a_failed_plant_check_does_not_hold_the_calculation(self):
        coordinator = self.start()
        coordinator.plant_check.result = None
        with patch.object(coordinator.plant_check, 'collect', side_effect=RuntimeError):
            answer = await self.ready()
        self.assertIsNone(coordinator.plant_check.result)
        self.assertEqual(answer['result']['tables']['fixed']['solar'], [0, 2, 4, 6, 8])

    async def test_a_plant_check_that_takes_too_long_is_not_waited_for(self):
        coordinator = self.start()
        self.hold_the_check(coordinator, [])
        with patch.object(what_if, 'CHECK_WAIT_S', .05):
            await coordinator.what_if.async_request({})
            await asyncio.wait_for(coordinator.what_if.task, 60)
        self.assertIsNotNone(coordinator.what_if.last['result'])
        # The check goes on.
        self.assertTrue(coordinator.plant_check.running())

    async def test_a_first_storage_is_reckoned_dearer_than_more_of_one(self):
        await self.manager.async_update({'energy_sources': SOURCES[:2]})
        self.start()
        reckoned, calculation = [], what_if.what_if

        def keep(*args):
            reckoned.append((args[4].solar_cost, args[4].storage_cost))
            return calculation(*args)

        with patch.object(what_if_data, 'storage_values', return_value=(False, None)), \
                patch.object(what_if, 'what_if', keep):
            answer = await self.ready()
        self.assertEqual(reckoned, [(1000., 500.)])
        self.assertEqual((answer['result']['has_storage'], answer['assumptions']['storage_cost_eur']['usual']), (False, 500.))

    async def test_the_saving_names_a_storage_counted_as_yield_until_it_is_hidden(self):
        coordinator = self.start()
        coordinator.plant_check.result['items'] = [
            {'check': 'M2', 'state': 'finding', 'code': 'storage_on_meter', 'severity': 'info', 'subject': 'Dach',
             'signature': 'storage:dach', 'numbers': {}}]
        coordinator.plant_check.checked = what_if.monotonic()
        answer = await self.ready()
        named = {'name': 'Dach', 'until': None}
        self.assertEqual(answer['result']['saved']['too_high'], {'year': named, 'month': named})
        hidden = await self.client.request('plant_check', {'dismiss': 'storage:dach'})
        self.assertTrue(hidden['success'], hidden)
        answer = await self.ask()
        self.assertEqual(answer['result']['saved']['too_high'], {'year': None, 'month': None})

    async def test_new_modules_do_not_take_after_a_meter_that_also_counts_a_storage(self):
        await self.manager.async_update({'energy_sources': [
            *SOURCES, {'type': 'solar', 'stat_energy_from': 'sensor.hybrid', 'config_entry_solar_forecast': None}]})
        usual = energy

        def meters(hour):
            return {**usual(hour), 'sensor.hybrid': .3 if hour < 5 else 0.}

        coordinator = self.start()
        coordinator.plant_check.result['items'] = [
            {'check': 'M2', 'state': 'finding', 'code': 'storage_on_meter', 'severity': 'info', 'subject': 'Hybrid',
             'signature': 'storage:sensor.hybrid', 'numbers': {'entered_kw': 1.}}]
        coordinator.plant_check.checked = what_if.monotonic()
        with patch.object(sys.modules[__name__], 'energy', meters):
            answer = await self.ready()
        # The yield of a balcony system over the hours of the day, taken from the new modules.
        day = answer['result']['feed']['balcony_day'][-1]
        self.assertEqual(day[:5], [0] * 5)
        self.assertGreater(max(day), 0)

    async def test_without_grid_meter_or_with_too_few_days_the_page_says_what_is_missing(self):
        await self.manager.async_update({'energy_sources': SOURCES[1:]})
        self.start()
        answer = await self.ready()
        self.assertEqual((answer['status'], answer['missing'], answer['result']), ('missing', {'code': 'no_grid'}, None))
        await self.manager.async_update({'energy_sources': SOURCES})
        self.statistics.since = datetime.now(timezone.utc) - timedelta(days=30)
        self.start()
        (self.directory / 'what_if.json').unlink()
        answer = await self.ready()
        self.assertEqual(answer['missing']['code'], 'too_few_days')
        self.assertGreater(answer['missing']['date'], datetime.now(ZONE).date().isoformat())

    async def test_a_roof_that_feeds_everything_into_the_grid_is_not_calculated(self):
        def meters(hour):
            sun = 2. if 10 <= hour < 16 else 0.
            return {'sensor.in': .5, 'sensor.out': sun, 'sensor.sun': sun, 'sensor.charged': 0.,
                    'sensor.discharged': 0.}

        self.start()
        with patch.object(sys.modules[__name__], 'energy', meters):
            answer = await self.ready()
        self.assertEqual((answer['status'], answer['missing'], answer['result']),
                         ('missing', {'code': 'full_feed_in'}, None))

    async def test_without_a_recorder_it_says_so_and_tries_again_soon(self):
        self.statistics.failure = KeyError('recorder')
        coordinator = self.start()
        answer = await self.ready()
        self.assertEqual((answer['missing'], answer['problems']), ({'code': 'recorder'}, ['recorder_missing']))
        self.assertLessEqual(coordinator.what_if.next_run - what_if.monotonic(), what_if.STALE_S)
        self.assertIn('what_if/recorder_missing', coordinator.issue_log.active_since('what_if'))

    async def test_a_failing_run_leaves_the_integration_running(self):
        coordinator = self.start()
        with patch.object(what_if, 'calculate', side_effect=RuntimeError('broken')):
            answer = await self.ready()
        self.assertEqual((answer['status'], answer['checking']), ('collecting', False))
        self.assertIn('what_if', coordinator.issue_log.active_since('what_if'))
        self.assertIsNotNone(await self.poll(coordinator))

    async def test_assumptions_are_set_checked_and_reset(self):
        self.start()
        await self.ready()
        answer = await self.ready({'assumptions': {'storage_cost_eur': 400}})
        self.assertEqual(answer['assumptions']['storage_cost_eur'], {'value': 400., 'usual': 300., 'recognised': False})
        self.assertEqual(self.stored()['assumptions'], {'storage_cost_eur': 400.})
        answer = await self.ready({'assumptions': {'fixed_price_ct': 40}})
        self.assertEqual(self.stored()['assumptions'], {'storage_cost_eur': 400., 'fixed_price_ct': 40.})
        for values in ({'assumptions': {'storage_cost_eur': 10}}, {'assumptions': {'windows': 1}}, {'assumptions': 5},
                       {'market': 'yes'}, {'unknown': 1}, {'assumptions': None, 'market': True}):
            refused = await self.client.request('what_if', values)
            self.assertEqual(refused['error']['code'], 'invalid_what_if', values)
        answer = await self.ready({'assumptions': None})
        self.assertEqual((answer['assumptions']['fixed_price_ct']['value'], self.stored()['assumptions']), (32., {}))

    async def test_who_gets_the_flat_reduction_of_section_14a_has_it_taken_off_every_tariff(self):
        self.start()
        before = await self.ready({'assumptions': {'reduction_eur': 100}})
        answer = await self.ready({'assumptions': {'reduced': True}})
        self.assertEqual([view['result']['flat'] for view in (before, answer)],
                         [{'case': 'open', 'eur': 100.}, {'case': 'known', 'eur': 100.}])
        self.assertEqual(self.stored()['assumptions'], {'reduction_eur': 100., 'reduced': True})
        costs = [view['result']['tariffs'][0]['year'] for view in (before, answer)]
        self.assertAlmostEqual(costs[0] - costs[1], 100 * answer['result']['period']['days'] / 365.25, delta=1)
        refused = await self.client.request('what_if', {'assumptions': {'reduced': 'yes'}})
        self.assertEqual(refused['error']['code'], 'invalid_what_if')

    async def test_a_module_of_section_14a_in_the_setup_stands_for_a_device(self):
        coordinator = self.start()
        coordinator.app.config.options.update(battery_charge_w=3000)
        self.assertEqual((await self.ready())['result']['flat'], None)
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, GUIDED_TARIFF: {'grid_fee': {'module': 'modul1'}}})
        answer = await self.ready({'assumptions': {'reduction_eur': 100}})
        self.assertEqual((answer['result']['steerable'], answer['result']['flat']), (True, {'case': 'known', 'eur': 100.}))
        # Whoever says that the module is not there after all keeps the device, and nobody knows about the reduction.
        answer = await self.ready({'assumptions': {'reduced': False}})
        self.assertEqual(answer['result']['flat'], {'case': 'open', 'eur': 100.})

    async def test_a_change_during_a_run_is_calculated_after_it(self):
        coordinator, gate = self.start(), self.hold_the_reading()
        await coordinator.async_what_if({})
        await coordinator.async_what_if({'assumptions': {'fixed_price_ct': 45}})
        self.assertTrue(coordinator.what_if.again)
        with patch.object(what_if, 'calculate', wraps=what_if.calculate) as calculate:
            gate.set()
            await self.settle()
        self.assertEqual(calculate.call_count, 2)
        self.assertEqual(calculate.call_args.args[1], {'fixed_price_ct': 45.})

    async def test_the_exchange_prices_are_loaded_only_after_the_click_and_deleted_on_request(self):
        coordinator = self.start()
        await self.ready()
        self.assertEqual(self.smard.paths, [])
        answer = await self.ready({'market': True})
        self.assertEqual(answer['market'], {'consent': True, 'loaded': True, 'failed': False})
        self.assertEqual(set(answer['result']['tables']), {'fixed', 'dynamic', 'section14a', 'marketing'})
        self.assertIsNotNone(answer['result']['tiles']['tariff']['year'])
        self.assertTrue((self.directory / 'market_prices.json').exists())
        answer = await self.ready({'market': False})
        self.assertEqual(answer['market'], {'consent': False, 'loaded': False, 'failed': False})
        self.assertEqual(list(answer['result']['tables']), ['fixed'])
        self.assertFalse((self.directory / 'market_prices.json').exists())
        self.assertFalse(coordinator.what_if.consent)

    async def test_at_the_exchange_a_storage_that_may_not_charge_from_the_grid_sells_solar_power_with_the_premium(self):
        coordinator = self.start()
        coordinator.app.eos_powers = {'eos_grid_charge_w': 0}
        # A rate above what the exchange pays on average, so that there is a premium.
        await self.ready({'assumptions': {'feed_in_ct': 30}})
        answer = await self.ready({'market': True})
        self.assertEqual(answer['mode'], {'value': 'sell', 'options': ['solar', 'grid', 'sell', 'both']})
        said = [answer['result']['exchange'][name] for name in ('sells_today', 'fee_known', 'premium')]
        self.assertEqual(said, [False, False, True])
        chosen = await self.ready({'assumptions': {'storage_mode': 'both', 'marketing_fee_eur': 60}})
        self.assertEqual((chosen['mode']['value'], chosen['result']['tables']['marketing']['mode']), ('both', 'both'))
        said = [chosen['result']['exchange'][name] for name in ('sells_today', 'fee_known', 'premium')]
        self.assertEqual(said, [False, True, False])

    async def test_a_failed_load_is_named_and_logged(self):
        coordinator = self.start()
        self.smard.replaced['index_hour'] = type(self.smard.get('x/index_hour.json'))({}, status=503)
        answer = await self.ready({'market': True})
        self.assertEqual(answer['market'], {'consent': True, 'loaded': False, 'failed': True})
        self.assertEqual(answer['status'], 'ready')
        self.assertIn('what_if/market_prices_unavailable', coordinator.issue_log.active_since('what_if'))

    async def test_outside_germany_there_is_no_exchange(self):
        self.hass.config.country = 'AT'
        self.start()
        refused = await self.client.request('what_if', {'market': True})
        self.assertEqual(refused['error']['code'], 'invalid_what_if')
        answer = await self.ready()
        self.assertFalse(answer['germany'])
        self.assertEqual((answer['result']['selling_keys'], self.smard.paths), ([], []))

    async def test_unloading_stops_the_calculation_between_two_rows(self):
        coordinator = self.start()
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            coordinator.what_if.stop.set()

        with patch.object(what_if, 'sleep', pause):
            await self.ask()
            await self.settle()
        self.assertEqual(len(pauses), 1)
        self.assertIsNone(coordinator.what_if.last)
        self.assertFalse((self.directory / 'what_if.json').exists())
        # The next start calculates from the beginning.
        self.start()
        self.assertEqual((await self.ready())['status'], 'ready')

    async def test_cancel_ends_the_run(self):
        coordinator, _ = self.start(), self.hold_the_reading()
        await coordinator.async_what_if({})
        task = coordinator.what_if.task
        coordinator.what_if.cancel()
        await self.settle()
        self.assertTrue(task.cancelled())
        self.assertTrue(coordinator.what_if.stop.is_set())

    async def test_diagnostics_keep_amounts_and_names_private(self):
        coordinator = self.start()
        self.assertEqual(coordinator.what_if.diagnostics()['status'], 'not_calculated')
        answer = await self.ready()
        diagnostics = (await async_get_config_entry_diagnostics(self.hass, self.entry))['what_if']
        self.assertEqual((diagnostics['status'], diagnostics['days'], diagnostics['tariff']),
                         ('ready', answer['result']['period']['days'], 'recognised'))
        text = json.dumps(diagnostics)
        for part in ('saved', 'kwh', '"load"', 'sensor', 'Dach'):
            self.assertNotIn(part, text)
