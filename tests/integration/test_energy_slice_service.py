"""Energy on time slices next to the ledger: poll, restart, damaged state and the comparison."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from unittest.mock import patch

from custom_components.eos_energiezentrale import sensor
from custom_components.eos_energiezentrale.bridge import energy_slices
from custom_components.eos_energiezentrale.bridge.configuration import entry_options
from custom_components.eos_energiezentrale.config_flow import OptionsFlow, schema_for
from custom_components.eos_energiezentrale.diagnostics import async_get_config_entry_diagnostics
from helpers.homeassistant import HomeAssistantCase

T0 = datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc)
START = int(T0.timestamp())
LOGGER = 'custom_components.eos_energiezentrale'
COUNTER_KEYS = ('pv_energy_entity', 'grid_import_energy_entity', 'grid_export_energy_entity', 'heat_energy_entity',
                'load_energy_entity')


def inputs(second, counters=None):
    """What a control cycle hands on: 1.2 kW PV, 600 W import, the car charges with 900 W."""
    stamp = (T0 + timedelta(seconds=second)).isoformat()
    watts = {'solar': 1200, 'grid': 600, 'battery_charge': 0, 'battery_discharge': 0, 'car': 900}
    return {'time': stamp, 'readings': {**{key: [value, stamp] for key, value in watts.items()}, 'heat': None, 'house_total': None},
            'counters': counters or {}, 'expected': list(watts)}


class EnergySliceServiceTest(HomeAssistantCase):
    def saved(self):
        return json.loads((self.directory / energy_slices.FILE).read_text(encoding='utf-8'))

    async def run_polls(self, coordinator, app, seconds):
        for second in seconds:
            app.energy_inputs = inputs(second)
            await self.poll(coordinator)

    async def test_a_restart_continues_the_minute_that_was_open_at_the_stop(self):
        coordinator, app = self.controller()
        await self.run_polls(coordinator, app, range(0, 90, 5))
        await coordinator.async_stop()
        self.assertEqual(list(self.saved()['slices']['slices']), [str(START + 60)])
        coordinator, app = self.controller()
        with self.assertLogs(LOGGER, 'INFO') as logs:
            await self.run_polls(coordinator, app, range(160, 320, 5))
        self.assertIn('Energy slices restored: open=1 hours=1', '\n'.join(logs.output))
        await coordinator.async_stop()
        hour = self.saved()['hours'][str(START)]
        # 75 s without the integration, joined as an estimate: five whole minutes, none of them lost.
        self.assertEqual((hour['slices'], hour['complete'], hour['estimated']), (5, 5, 2))
        self.assertAlmostEqual(hour['wh']['grid_import'], 600 * 300 / 3600, places=6)
        self.assertAlmostEqual(hour['house_wh'], 900 * 300 / 3600, places=6)

    async def test_the_computed_energies_rise_over_a_restart_and_are_gone_while_a_source_is_missing(self):
        coordinator, app = self.controller()
        await self.run_polls(coordinator, app, range(0, 150, 5))
        first = coordinator.data['energy_totals']
        # The first minute is where the totals begin. 1.2 kW PV and 600 W import for one more; of the 1.8 kW the car takes 900 W.
        self.assertEqual(first, {'solar': 0.02, 'grid_import': 0.01, 'grid_export': 0.0, 'load': 0.015})
        await coordinator.async_stop()
        coordinator, app = self.controller()
        app.controllers = []
        await self.run_polls(coordinator, app, (220,))
        found = []
        await sensor.async_setup_entry(self.hass, self.entry, lambda entities, config_subentry_id=None: found.extend(entities))
        load = next(entity for entity in found if entity.unique_id == f'{self.entry.entry_id}_computed_load')
        self.assertFalse(load.entity_registry_enabled_default)
        await self.run_polls(coordinator, app, range(225, 380, 5))
        self.assertAlmostEqual(coordinator.data['energy_totals']['load'], 5 * 0.015, places=3)
        self.assertTrue(load.available)
        self.assertAlmostEqual(load.native_value, 5 * 0.015, places=3)
        for second in range(380, 960, 5):
            values = inputs(second)
            values['readings']['solar'] = None
            app.energy_inputs = values
            await self.poll(coordinator)
        # Without PV the load is unknown too; the grid is still measured.
        self.assertEqual(set(coordinator.data['energy_totals']), {'grid_import', 'grid_export'})
        self.assertFalse(load.available)

    async def test_the_house_without_the_heat_pump_counts_only_while_its_power_is_measured(self):
        coordinator, app = self.controller()

        async def run(seconds, watts):
            for second in seconds:
                values = inputs(second)
                values['expected'].append('heat')
                values['readings']['heat'] = [watts, values['time']] if watts is not None else None
                app.energy_inputs = values
                await self.poll(coordinator)

        await run(range(0, 150, 5), 600)
        # Of 1.8 kW the car takes 900 W and the heat pump 600 W.
        self.assertEqual({name: coordinator.data['energy_totals'][name] for name in ('load', 'house')}, {'load': 0.015, 'house': 0.005})
        await run(range(150, 960, 5), None)
        self.assertIn('load', coordinator.data['energy_totals'])
        self.assertNotIn('house', coordinator.data['energy_totals'])

    async def test_a_total_goes_to_eos_with_the_end_of_its_last_slice(self):
        coordinator, app = self.controller()
        service = coordinator.energy_slices
        self.assertEqual(service.meters(), {})
        await self.run_polls(coordinator, app, range(0, 150, 5))
        self.assertEqual(service.meters()['energiezentrale-load-emr'], (T0 + timedelta(seconds=120), 0.015))
        await coordinator.async_stop()
        # A restart goes on with the same total and time.
        coordinator, app = self.controller()
        await self.run_polls(coordinator, app, (155,))
        self.assertEqual(coordinator.energy_slices.energy.until['load'], START + 120)

    async def test_a_meter_of_the_user_goes_to_eos_instead_of_the_computed_load_and_a_brief_zero_does_not(self):
        coordinator, app = self.controller()
        app.config.options['load_energy_entity'] = 'sensor.house_only'
        service = coordinator.energy_slices
        key = service.own_keys()['load']

        def read(second, kwh):
            app.energy_inputs = {**inputs(second), 'load_meter': kwh}
            service.observe(None)
            return service.meters().get(key)
        self.assertIsNone(read(0, None))
        self.assertNotIn('load', service.measured())
        self.assertEqual(read(5, 5000.), (T0 + timedelta(seconds=5), 5000.))
        for kwh in (0., None):
            self.assertEqual(read(10, kwh), (T0 + timedelta(seconds=5), 5000.))
        # A meter that really starts again shows more than zero soon.
        self.assertEqual(read(15, .2), (T0 + timedelta(seconds=15), .2))
        self.assertNotIn('energiezentrale-load-emr', service.meters())

    async def test_a_reading_of_the_users_meter_from_a_time_still_ahead_is_none_of_now(self):
        coordinator, app = self.controller()
        app.config.options['load_energy_entity'] = 'sensor.house_only'
        service = coordinator.energy_slices
        key = service.own_keys()['load']
        for second, kwh in ((0, 5000.), (5, 5000.)):
            app.energy_inputs = {**inputs(second), 'load_meter': kwh}
            service.observe(None)
        self.assertEqual(service.meters().get(key), (T0 + timedelta(seconds=5), 5000.))
        # The clock is set back by a day while the meter is away.
        for second in (-86400, -86395):
            app.energy_inputs = {**inputs(second), 'load_meter': None}
            service.observe(None)
        self.assertIsNone(service.meters().get(key))
        self.assertNotIn('load', service.measured())
        app.energy_inputs = {**inputs(-86390), 'load_meter': 5000.1}
        service.observe(None)
        self.assertEqual(service.meters().get(key), (T0 + timedelta(seconds=-86390), 5000.1))

    async def test_a_state_without_totals_continues_and_damaged_totals_are_set_aside(self):
        coordinator, app = self.controller()
        await self.run_polls(coordinator, app, range(0, 90, 5))
        await coordinator.async_stop()
        saved = self.saved()
        for totals, kept in ((None, True), ({'load': -1}, False), ({'other': 1}, False)):
            state = {key: value for key, value in saved.items() if key != 'totals'}
            (self.directory / energy_slices.FILE).write_text(
                json.dumps(state if totals is None else {**state, 'totals': totals}), encoding='utf-8')
            service = energy_slices.EnergySliceService(self.controller()[0])
            service.open()
            self.assertEqual((bool(service.hours.hours), service.energy.kwh['load']), (kept, 0))

    async def test_without_a_regular_stop_at_most_the_save_interval_is_lost(self):
        coordinator, app = self.controller()
        with patch.object(energy_slices, 'monotonic', side_effect=[100, 105, 105, 116, 116]):
            await self.run_polls(coordinator, app, (0, 5, 10, 15))
        # Saved with the first poll and again once the interval has passed; the poll in between only counts.
        self.assertEqual(self.saved()['slices']['polled'], START + 15)
        with patch.object(energy_slices, 'monotonic', return_value=120):
            await self.run_polls(coordinator, app, (20,))
        self.assertEqual(self.saved()['slices']['polled'], START + 15)

    async def test_a_stop_whose_device_release_fails_still_saves_the_open_slices(self):
        coordinator, app = self.controller()
        await self.run_polls(coordinator, app, (0, 5, 10))
        app.set_armed.side_effect = TimeoutError('release unconfirmed')
        with self.assertRaises(TimeoutError):
            await coordinator.async_stop()
        self.assertEqual(self.saved()['slices']['polled'], START + 10)

    async def test_the_totals_stay_when_only_the_comparison_with_the_ledger_fails(self):
        from custom_components.eos_energiezentrale.energy.accounting.ledger import Accounting
        coordinator, app = self.controller()
        seen = []
        with patch.object(Accounting, 'hour_totals', side_effect=sqlite3.OperationalError('database is locked')):
            # Across a full hour, so that there is something to compare with the ledger.
            for second in range(3400, 3900, 5):
                app.energy_inputs = inputs(second)
                seen.append((await self.poll(coordinator))['energy_totals'])
        # The first minutes have no final slice yet; after that every poll has the totals.
        self.assertTrue(seen[40])
        self.assertEqual([index for index, totals in enumerate(seen) if not totals and index > 40], [])

    async def test_a_state_file_that_is_no_text_is_set_aside_too(self):
        (self.directory / energy_slices.FILE).write_bytes(b'{"slices": \xff\xfe}')
        coordinator, app = self.controller()
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            await self.run_polls(coordinator, app, (0, 5))
        self.assertIn('energy_slices_state_rejected', '\n'.join(logs.output))
        self.assertEqual((self.directory / energy_slices.REJECTED_FILE).read_bytes(), b'{"slices": \xff\xfe}')
        self.assertEqual(self.saved()['slices']['polled'], START)

    async def test_a_damaged_state_file_is_set_aside_and_named_in_the_log(self):
        (self.directory / energy_slices.FILE).write_text('{"slices": {"version": 1}, "hours": {}}', encoding='utf-8')
        coordinator, app = self.controller()
        with self.assertLogs(LOGGER, 'WARNING') as logs:
            await self.run_polls(coordinator, app, (0, 5))
        self.assertIn('energy_slices_state_rejected', '\n'.join(logs.output))
        self.assertEqual((self.directory / energy_slices.REJECTED_FILE).read_text(encoding='utf-8'),
                         '{"slices": {"version": 1}, "hours": {}}')
        self.assertEqual(self.saved()['slices']['polled'], START)
        self.assertEqual(coordinator.data['energy_slices']['hours'], [])

    async def test_a_counter_from_another_source_starts_again_instead_of_counting_the_jump(self):
        coordinator, app = self.controller()

        def counted(second, kwh, source):
            app.energy_inputs = {**inputs(second, {'solar': [kwh, (T0 + timedelta(seconds=second)).isoformat()]}),
                                 'counter_sources': {'solar': source}}
            coordinator.energy_slices.observe(None)
            return coordinator.energy_slices.recorder.counters['solar']
        for second in range(0, 60, 5):
            counter = counted(second, 1000 + second / 3600, 'sensor:sensor.pv_total')
        self.assertIsNotNone(counter['t'])
        coordinator.energy_slices.save()
        # The same source continues after a restart, another one is a new counter.
        coordinator, app = self.controller()
        self.assertIsNotNone(counted(60, 1000.02, 'sensor:sensor.pv_total')['t'])
        counter = counted(65, 1000.5, 'plugin:modbus:inverter')
        self.assertEqual((counter['t'], counter['seen'], counter['rejected']), (None, 1000.5, None))
        view = coordinator.energy_slices.view(None, T0)
        self.assertEqual(view['counters']['solar']['source'], 'plugin')
        self.assertNotIn('inverter', json.dumps(view))

    async def test_a_failing_save_is_logged_once_and_stops_nothing_else(self):
        coordinator, app = self.controller()
        with patch.object(energy_slices, 'save_json', side_effect=OSError('disk full')):
            with self.assertLogs(LOGGER, 'WARNING') as logs:
                await self.run_polls(coordinator, app, (0, 5, 10))
            self.assertEqual(len([line for line in logs.output if 'energy_slices' in line]), 1)
            self.assertIsNone(coordinator.data['energy_slices'])
            self.assertFalse(coordinator.data['armed'])
        with self.assertLogs(LOGGER, 'INFO') as logs:
            await self.run_polls(coordinator, app, (15,))
        self.assertIn('EOS issue resolved', '\n'.join(logs.output))
        self.assertEqual(self.saved()['slices']['polled'], START + 15)

    async def test_a_controller_without_a_finished_cycle_books_nothing(self):
        coordinator, app = self.controller()
        app.energy_inputs = None
        await self.poll(coordinator)
        self.assertIsNone(coordinator.data['energy_slices'])
        self.assertFalse((self.directory / energy_slices.FILE).exists())

    async def test_the_comparison_names_shares_and_deviations_but_no_energy(self):
        coordinator, app = self.controller()
        ledger = coordinator.accounting.open()
        summary = None
        for second in range(0, 3700, 20):
            # The counter of the PV reads 5 % more than its power sensor.
            app.energy_inputs = inputs(second, {'solar': [round(1000 + 1260 * second / 3600000, 6), (T0 + timedelta(seconds=second)).isoformat()]})
            if second % 60 == 0:
                ledger.observe({'time': app.energy_inputs['time'], 'solar': 1200, 'grid': 600, 'battery_charge': 0, 'battery_discharge': 0,
                                'battery_soc': 50, 'house_total': 1800, 'house': 900, 'heat': 0, 'car': 900, 'price': 30})
            summary = coordinator.energy_slices.observe(ledger)
        (hour,) = summary['hours']
        self.assertEqual({key: value for key, value in hour.items() if key not in ('counter_share', 'counter_correction', 'ledger')},
                         {'time': T0.isoformat(), 'slices': 60, 'complete': 60, 'estimated': 0, 'fitted_share': 0.0})
        self.assertEqual({key: value for key, value in hour['ledger'].items() if key not in ('total_ratio', 'house_ratio')},
                         {'unknown_share': 0.0, 'estimated_share': 0.0, 'car_ratio': 1.0, 'heat_ratio': None})
        # The first slices ended before the counter was first seen to change.
        self.assertEqual(list(hour['counter_share']), ['solar'])
        self.assertGreater(hour['counter_share']['solar'], 0.8)
        self.assertAlmostEqual(hour['counter_correction']['solar'], 1 + 0.05 * hour['counter_share']['solar'], delta=0.005)
        # 60 W more PV than the power sensor shows is house consumption the ledger does not see.
        self.assertAlmostEqual(hour['ledger']['house_ratio'], 1 + 60 * hour['counter_share']['solar'] / 900, delta=0.005)
        self.assertEqual(summary['counters']['solar']['rejected'], None)
        self.assertAlmostEqual(summary['counters']['solar']['ratio'], 1.05, delta=0.01)
        self.assertEqual(summary['quantities'], ['battery_charge', 'battery_discharge', 'car', 'grid_export', 'grid_import', 'solar'])
        coordinator.async_set_updated_data({**(coordinator.data or {}), 'energy_slices': summary})
        self.assertEqual((await async_get_config_entry_diagnostics(self.hass, self.entry))['energy_slices'], summary)


class ChangedSourceTest(HomeAssistantCase):
    """A total whose sources changed is another meter, and holds nothing the former source measured."""

    def site(self, pv):
        coordinator, app = self.controller()
        app.config.options.update(pv_entity=pv, grid_entity='sensor.grid', devices='[]', battery_type='none',
                                  wallbox_type='generic', wallbox_parameters=json.dumps({'power': 'sensor.box'}))
        return coordinator, app

    @staticmethod
    def readings(second, solar):
        """PV and grid report with every poll; the wallbox rests at 0 W and reports only on change."""
        stamp = (T0 + timedelta(seconds=second)).isoformat()
        watts = {'solar': solar, 'grid': 600, 'battery_charge': 0, 'battery_discharge': 0}
        return {'time': stamp, 'counters': {}, 'expected': [*watts, 'car'],
                'readings': {**{key: [value, stamp] for key, value in watts.items()}, 'car': [0, T0.isoformat()],
                             'heat': None, 'house_total': None}}

    async def test_a_new_edition_begins_after_the_slices_of_the_former_source(self):
        coordinator, app = self.site('sensor.wrong_pv')
        for second in range(0, 600, 5):
            # The sensor entered by mistake shows 6 kW.
            app.energy_inputs = self.readings(second, 6000)
            await self.poll(coordinator)
        self.assertEqual(coordinator.energy_slices.edition('solar'), 1)
        await coordinator.async_stop()
        # The user corrects the PV sensor and the entry reloads at once; the right sensor shows 0 W (it is night).
        for first, last in ((605, 900), (905, 1200)):
            coordinator, app = self.site('sensor.right_pv')
            seen = {'solar': [], 'grid_import': []}
            for second in range(first, last, 5):
                app.energy_inputs = self.readings(second, 0)
                data = await self.poll(coordinator)
                for name, values in seen.items():
                    values.extend([data['energy_totals'][name]] if name in data['energy_totals'] else [])
            self.assertEqual(coordinator.energy_slices.edition('solar'), 2)
            # Nothing of the 6 kW: neither in the slices that were open at the change nor joined across it.
            self.assertEqual(max(seen['solar']), 0)
            # The grid meter stayed what it was and goes on.
            self.assertEqual(coordinator.energy_slices.edition('grid_import'), 1)
            self.assertEqual(seen['grid_import'], sorted(seen['grid_import']))
            self.assertGreater(seen['grid_import'][0], 0.05)
            # A second start in between changes nothing: where the new meter begins is saved.
            await coordinator.async_stop()


    async def heated(self, seconds, base=T0, **options):
        """A start with the heat pump measured, its polls, and the totals they showed."""
        coordinator, app = self.site('sensor.pv')
        app.config.options.update({'heat_entity': 'sensor.heat', **options})
        seen = []
        for second in seconds:
            stamp = (base + timedelta(seconds=second)).isoformat()
            watts = {'solar': 1200, 'grid': 600, 'battery_charge': 0, 'battery_discharge': 0, 'car': 0, 'heat': 300}
            app.energy_inputs = {'time': stamp, 'counters': {}, 'expected': list(watts),
                                 'readings': {**{key: [value, stamp] for key, value in watts.items()}, 'house_total': None}}
            seen.append((await self.poll(coordinator))['energy_totals'])
        await coordinator.async_stop()
        return coordinator.energy_slices, seen

    async def test_another_heat_pump_sensor_leaves_the_load_as_it_is(self):
        """The load contains the heat pump either way; only the house without it is another meter."""
        _, before = await self.heated(range(0, 905, 5))
        service, after = await self.heated(range(925, 1300, 5), heat_entity='sensor.other_heat')
        self.assertEqual((service.edition('load'), service.edition('house')), (1, 2))
        load = [values['load'] for values in after if 'load' in values]
        self.assertGreaterEqual(min(load), before[-1]['load'])
        self.assertEqual(load, sorted(load))

    async def test_a_changed_total_goes_on_after_the_clock_was_set_back(self):
        ahead = T0 + timedelta(days=1)
        await self.heated(range(0, 300, 5), ahead, pv_entity='sensor.wrong_pv')
        # The source changed while the clock was a day ahead; then it is corrected.
        await self.heated(range(310, 320, 5), ahead)
        _, seen = await self.heated(range(330, 1200, 5))
        self.assertLessEqual({'solar', 'load', 'house', 'grid_import'}, set(seen[-1]))


class EnergyCounterOptionsTest(HomeAssistantCase):
    def flow(self):
        flow = OptionsFlow()
        flow.hass, flow.handler, flow.context = self.hass, self.entry.entry_id, {'entry_id': self.entry.entry_id}
        return flow

    async def test_house_counters_stand_next_to_their_power_and_a_cleared_one_is_no_longer_used(self):
        form = await self.flow().async_step_house_sensors()
        keys = [str(key) for key in form['data_schema'].schema]
        for power, counters in (('pv_entity', ['pv_energy_entity']), ('heat_entity', ['heat_energy_entity']),
                                ('house_entity', ['load_energy_entity']),
                                ('grid_power_sign', ['grid_import_energy_entity', 'grid_export_energy_entity'])):
            at = keys.index(power) + 1
            self.assertEqual(keys[at:at + len(counters)], counters)
        base = schema_for('house_sensors', entry_options(self.entry))({})
        result = await self.flow().async_step_house_sensors({**base, 'pv_energy_entity': 'sensor.pv_total', 'heat_energy_entity': 'sensor.heat_total'})
        self.assertEqual(result['type'], 'create_entry')
        self.assertEqual({key: result['data'][key] for key in COUNTER_KEYS},
                         {**dict.fromkeys(COUNTER_KEYS, ''), 'pv_energy_entity': 'sensor.pv_total', 'heat_energy_entity': 'sensor.heat_total'})
        self.hass.config_entries.async_update_entry(self.entry, options=result['data'])
        form = await self.flow().async_step_house_sensors()
        suggested = {str(key): (key.description or {}).get('suggested_value') for key in form['data_schema'].schema}
        self.assertEqual((suggested['pv_energy_entity'], suggested['grid_import_energy_entity']), ('sensor.pv_total', None))
        # The form leaves a cleared picker out.
        result = await self.flow().async_step_house_sensors({**base, 'heat_energy_entity': 'sensor.heat_total'})
        self.assertEqual((result['data']['pv_energy_entity'], result['data']['heat_energy_entity']), ('', 'sensor.heat_total'))

    async def test_a_counter_for_two_energies_or_no_sensor_is_rejected(self):
        base = schema_for('house_sensors', entry_options(self.entry))({})
        for values, error in (({'grid_import_energy_entity': 'sensor.meter', 'grid_export_energy_entity': 'sensor.meter'}, 'counter_twice'),
                              ({'pv_energy_entity': 'switch.pv'}, 'invalid_config'), ({'heat_energy_entity': 'sensor.Heat Total'}, 'invalid_config')):
            result = await self.flow().async_step_house_sensors({**base, **values})
            self.assertEqual((result['type'], result['errors']), ('form', {'base': error}), values)
