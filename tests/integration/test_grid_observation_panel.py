"""The grid index reads only available meter statistics through the admin panel."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import State
from homeassistant.helpers import device_registry as dr, entity_registry as er

from helpers.homeassistant import HomeAssistantCase, WebSocketClient


class GridObservationTests(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = WebSocketClient(self.hass)
        self.coordinator, self.app = self.controller()
        self.app.config.options.update(grid_entity='sensor.grid', grid_power_sign='export_positive')
        self.sensor('grid', 'kW', '-2', 'Grid')
        self.sensor('l1', 'V', '231', 'Phase 1')
        self.sensor('l2', 'V', '232', 'Phase 2')
        self.sensor('l3', 'V', '233', 'Phase 3')
        self.sensor('other', 'V', '232', 'Another meter', device='elsewhere')
        self.sensor('battery', 'V', '48', 'Battery')
        self.sensor('temp', '°C', '20', 'Temperature')
        self.reads = []
        self.reader = patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics', self.read)
        self.reader.start()
        self.addCleanup(self.reader.stop)

    def sensor(self, key, unit, value, name, device='meter'):
        meter = dr.async_get(self.hass).async_get_or_create(config_entry_id=self.entry.entry_id,
                                                           identifiers={('test', device)})
        entity = er.async_get(self.hass).async_get_or_create('sensor', 'test', key, device_id=meter.id,
                                                             suggested_object_id=key, unit_of_measurement=unit)
        self.hass.states.async_set(entity.entity_id, value, {'friendly_name': name, 'unit_of_measurement': unit})

    async def read(self, hass, entities, start, end, *, period, units):
        self.assertEqual((end - start, end.minute % 15, end.second, end.microsecond),
                         (timedelta(days=7), 0, 0, 0))
        self.assertEqual((period, units), ('5minute', {'voltage': 'V', 'power': 'W'}))
        self.reads.append(entities)
        values = {'sensor.grid': -2000., 'sensor.l1': 231., 'sensor.l2': 232., 'sensor.l3': 233., 'sensor.other': 234.}
        # A missing five-minute sample invalidates just its own quarter. Neither an off-grid time
        # nor a value from the still-running quarter may fill it.
        return {key: [{'start': end.timestamp() - offset * 300, 'mean': values[key]}
                      for offset in range(10) if key != 'sensor.l2' or offset != 4]
                     + [{'start': end.timestamp() - 1199, 'mean': 240.}] for key in entities}

    async def request(self, **values):
        answer = await self.client.request('grid_observation', values)
        self.assertTrue(answer['success'], answer)
        return answer['result']

    async def test_short_term_recorder_reads_only_five_minute_means_for_selected_channels(self):
        self.reader.stop()
        recorder = SimpleNamespace(async_add_executor_job=self.hass.async_add_executor_job)

        def statistics(hass, start, end, entities, period, units, fields):
            self.assertEqual(end - start, timedelta(days=7))
            self.assertEqual(entities, {'sensor.grid', 'sensor.l3'})
            self.assertEqual((period, units, fields), ('5minute', {'voltage': 'V', 'power': 'W'}, {'mean'}))
            return {name: [{'start': end.timestamp() - k * 300, 'mean': value} for k in range(1, 4)]
                    for name, value in (('sensor.grid', 70.), ('sensor.l3', 230.5))}

        with (patch('homeassistant.components.recorder.get_instance', return_value=recorder),
              patch('homeassistant.components.recorder.statistics.statistics_during_period', statistics)):
            result = await self.request(voltages=['sensor.l3'])
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['history'][-1]['mean'], 230.5)
        self.assertEqual(result['history'][-1]['power'], -70.)

    async def test_same_device_ac_voltages_and_only_the_configured_import_positive_grid_power(self):
        before = self.app.config.options.copy()
        report = await self.request()
        self.assertEqual(report['status'], 'ready')
        self.assertIsNone(report['minute_source'])
        self.assertEqual((report['grid_entity'], report['grid_factor']), ('sensor.grid', -1))
        self.assertEqual(report['voltages'], ['sensor.l1', 'sensor.l2', 'sensor.l3'])
        self.assertEqual({s['id']: s['name'] for s in report['sensors']},
                         {'sensor.l1': 'Phase 1', 'sensor.l2': 'Phase 2', 'sensor.l3': 'Phase 3',
                          'sensor.other': 'Another meter'})
        self.assertEqual(self.reads, [{'sensor.grid', 'sensor.l1', 'sensor.l2', 'sensor.l3'}])
        self.assertEqual(len(report['history']), 7 * 96)
        self.assertTrue(all(len(p['readings']) == 3 for p in report['history']))
        self.assertEqual(report['history'][0]['readings'],
                         [{'volts': [None] * 3, 'power': None, 'frequency': None, 'frequencies': []}] * 3)
        self.assertEqual(report['history'][-2]['readings'], [
            {'volts': [231., 232., 233.], 'power': 2000., 'frequency': None, 'frequencies': []},
            {'volts': [231., 232., 233.], 'power': 2000., 'frequency': None, 'frequencies': []},
            {'volts': [231., None, 233.], 'power': 2000., 'frequency': None, 'frequencies': []},
        ])
        self.assertNotIn('samples', report)
        self.assertEqual([p['mean'] for p in report['history'][-4:]], [None, 232., None, 232.])
        self.assertEqual(report['history'][-1]['power'], 2000.)
        self.assertIsNone(report['history'][-1]['index'])
        self.assertEqual(before, self.app.config.options)
        self.app.tick.assert_not_called()
        self.app.set_armed.assert_not_called()
        self.app.history.read.assert_not_called()

    async def test_ambiguous_meters_require_a_selection_and_no_grid_meter_still_allows_raw_voltage(self):
        self.sensor('extra', 'V', '230', 'Unclear')
        self.assertEqual((await self.request())['status'], 'setup')
        self.app.config.options['grid_entity'] = ''
        self.assertEqual((await self.request(voltages=[]))['status'], 'setup')
        explicit = await self.request(voltages=['sensor.other'])
        self.assertEqual(self.reads, [{'sensor.other'}])
        self.assertEqual(explicit['voltages'], ['sensor.other'])
        self.assertEqual(explicit['history'][-1]['mean'], 234.)
        self.assertIsNone(explicit['history'][-1]['power'])
        self.assertIsNone(explicit['grid_entity'])
        self.assertEqual(explicit['history'][-1]['readings'],
                         [{'volts': [234.], 'power': None, 'frequency': None, 'frequencies': []}] * 3)

    async def test_report_lists_the_same_sensor_order_as_the_underlying_readings(self):
        order = ['sensor.l3', 'sensor.l1', 'sensor.l2']
        result = await self.request(voltages=order)
        self.assertEqual(result['voltages'], order)
        self.assertEqual(result['history'][-2]['readings'][2]['volts'], [233., 231., None])

    async def test_invalid_or_stale_ids_and_extra_fields_never_reach_the_database(self):
        for values in (None, 'sensor.l1', [1], [{}], ['sensor.secret'], ['sensor.temp'], ['sensor.grid'],
                       ['sensor.l1', 'sensor.l1'], ['sensor.l1', 'sensor.l2', 'sensor.l3', 'sensor.other']):
            with self.subTest(values=values):
                result = await self.request(voltages=values)
                self.assertEqual((result['status'], result['voltages']), ('setup', []))
                self.assertNotIn('sensor.secret', json.dumps(result))
        self.assertEqual((await self.request(grid_entity='sensor.temp'))['status'], 'setup')
        self.assertFalse(self.reads)

    async def test_non_admin_may_not_read_or_select_the_voltage_sensors(self):
        denied = await WebSocketClient(self.hass, admin=False).request('grid_observation')
        self.assertFalse(denied['success'])
        self.assertNotIn('sensor.l1', json.dumps(denied))
        self.assertFalse(self.reads)

    async def test_simultaneous_requests_share_one_read_and_a_new_sign_is_applied_immediately(self):
        second = WebSocketClient(self.hass)
        one, two = await asyncio.gather(self.request(), second.request('grid_observation'))
        self.assertEqual(one, two['result'])
        self.assertEqual((await self.request())['history'][-1]['power'], 2000.)
        self.assertEqual(len(self.reads), 1)
        self.app.config.options['grid_power_sign'] = 'import_positive'
        updated = await self.request()
        self.assertEqual(updated['grid_factor'], 1)
        self.assertEqual(updated['history'][-1]['power'], -2000.)
        self.assertEqual(updated['history'][-1]['readings'][0]['power'], -2000.)
        self.assertEqual(len(self.reads), 2)

    async def test_recorder_outage_is_local_to_this_view_and_logs_no_private_values(self):
        logger = 'custom_components.eos_energiezentrale.bridge.grid_observation'
        with patch(logger + '.CACHE_S', 0), self.assertLogs(logger) as log:
            with patch(logger + '.read_statistics', side_effect=TimeoutError('sensor.private')):
                for _ in range(2):
                    result = await self.request()
                    self.assertEqual(result['status'], 'unavailable')
                    self.assertNotIn('history', result)
                    self.assertNotIn('sensor.private', json.dumps(result))
            self.assertEqual((await self.request())['status'], 'ready')
        self.assertEqual([entry.levelname for entry in log.records], ['WARNING', 'INFO'])
        self.assertNotIn('sensor.private', str(log.output))
        self.assertTrue((await self.client.request('snapshot'))['success'])

    async def test_unloading_cancels_the_pending_read_even_with_an_open_view(self):
        started = asyncio.Event()

        async def hold(*args, **kwargs):
            started.set()
            await asyncio.Future()

        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics', hold):
            async with asyncio.timeout(2):
                request = asyncio.create_task(self.coordinator.async_grid_observation({}))
                await started.wait()
                await self.coordinator.async_stop()
                self.assertEqual((await request)['status'], 'unavailable')


    def shelly(self, relation='parent', foreign=False, frequency=False, entry=None, model='SPEM-003CEBEU63',
               url='http://10.24.17.31'):
        """Generate a Shelly Pro parent and three independent HA phase devices."""
        mac = '020000000001'
        self.meter = f'shellypro3em63-{mac}'
        devices, entities = dr.async_get(self.hass), er.async_get(self.hass)
        create = dict(config_entry_id=(entry or self.entry).entry_id)
        main = devices.async_get_or_create(**create, identifiers={('shelly', mac.upper())}, model_id=model,
                                           configuration_url=url)

        def register(device, provider, name, key, unit):
            device_key = '020000000002' if relation == 'conflict' and key == 'b_voltage' else mac
            entity = entities.async_get_or_create('sensor', provider, f'{device_key.upper()}-em:0-{key}',
                                                  config_entry=entry,
                                                  device_id=device.id if device else None,
                                                  suggested_object_id=name,
                                                  unit_of_measurement=unit)
            self.hass.states.async_set(entity.entity_id, '50' if unit == 'Hz' else '230', {'unit_of_measurement': unit})
            return entity.entity_id

        self.grid = register(main, 'shelly', 'my_import', 'total_act_power', 'W')
        self.app.config.options.update(grid_entity=self.grid)
        phases, frequencies = [], []
        for phase, name in zip('cba', ('hall', 'attic', 'yard')):
            address = '020000000002' if relation == 'conflict' and phase == 'b' else mac
            ident = f'{address.upper()}-em:0-{phase}'
            if relation == 'entities':
                child = None  # Only the entity registry describes these phases.
            elif relation in ('parent', 'conflict'):
                child = devices.async_get_or_create_child(**create, identifiers={('shelly', ident)},
                                                           parent_device_id=main.id)
            else:
                via = {'via_device_id': main.id} if relation == 'via' else {}
                child = devices.async_get_or_create(**create, identifiers={('shelly', ident)}, **via)
            provider = 'test' if foreign and phase == 'b' else 'shelly'
            phases.append(register(child, provider, f'u_{name}', f'{phase}_voltage', 'V'))
            if frequency:
                frequencies.append(register(child, provider, f'f_{name}', f'{phase}_freq', 'Hz'))
        self.frequency_ids = frequencies[::-1]
        self.phases = phases[::-1]

    async def shelly_statistics(self, hass, entities, start, end, **kwargs):
        self.reads.append(entities)
        rows = {name: [] for name in entities}
        for i in range(1, 13):
            stamp = end - timedelta(minutes=5 * i)
            for name in entities:
                if name == self.grid or (i <= 8 and not (i == 2 and name == self.phases[1])):
                    offset = self.phases.index(name) if name in self.phases else 0
                    value = -500. if name == self.grid else 230. + offset
                    rows[name].append({'start': stamp.timestamp(), 'mean': value})
        return rows

    async def shelly_report(self, **values):
        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics',
                   self.shelly_statistics):
            return await self.request(**values)

    async def test_phases_without_devices_still_count_and_the_model_comes_from_the_device_registry(self):
        await self.minute_meter(relation='entities', model=None)
        self.assertIsNone((await self.shelly_report())['minute_source'])
        meter = er.async_get(self.hass).async_get(self.grid).device_id
        dr.async_get(self.hass).async_update_device(meter, model_id='SPEM-003CEBEU63')
        self.assertEqual((await self.shelly_report())['minute_source'], 'shelly')
        self.assertEqual((await self.request(**self.values))['status'], 'ready')

    async def test_no_minute_access_with_an_unusable_registry_entry_or_address(self):
        await self.minute_meter()
        devices = dr.async_get(self.hass)
        meter = devices.async_get(er.async_get(self.hass).async_get(self.grid).device_id)
        original = dict(model_id=meter.model_id, configuration_url=meter.configuration_url,
                        new_identifiers=meter.identifiers)
        for change in ({'model_id': None}, {'model_id': 'SPEM-002'}, {'model_id': 'SPEM-003cebeu63'},
                       {'configuration_url': 'https://10.24.17.31'}, {'configuration_url': 'https://10.24.17.31:80'},
                       {'configuration_url': 'http://10.24.17.31:8123'},
                       {'new_identifiers': {('shelly', '020000000002')}}, {'new_identifiers': {('test', 'meter')}}):
            with self.subTest(change=change):
                devices.async_update_device(meter.id, **{**original, **change})
                self.assertIsNone((await self.shelly_report())['minute_source'])
                self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        devices.async_update_device(meter.id, **original)
        self.assertEqual((await self.shelly_report())['minute_source'], 'shelly')
        self.assertFalse(self.session.urls)

    async def test_a_single_phase_power_sensor_cannot_pass_as_total_grid_power(self):
        await self.minute_meter()
        registry = er.async_get(self.hass)
        registry.async_update_entity(self.grid, new_unique_id='020000000001-em:0-a_act_power')
        result = await self.shelly_report(voltages=self.phases)
        self.assertEqual(result['status'], 'ready')
        self.assertIsNone(result['minute_source'])
        self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        self.assertFalse(self.session.urls)

    async def test_child_phase_sensors_do_not_trigger_home_assistant_legacy_device_warnings(self):
        await self.minute_meter(frequency=True)
        # Exercise HA's own custom-integration compatibility checks in the isolated test runner.
        with (patch.object(dr, 'get_integration_frame', return_value=SimpleNamespace(custom_integration=True)),
              patch.object(dr, 'report_usage') as deprecated):
            result = await self.shelly_report()
            self.assertEqual(result['minute_source'], 'shelly')
            self.assertEqual(result['frequency_sensors'], self.frequency_ids)
            self.assertEqual((await self.request(**self.values))['status'], 'ready')
        deprecated.assert_not_called()

    async def test_legacy_phase_device_linked_to_another_parent_cannot_enable_minute_access(self):
        entry = await self.minute_meter(relation='via')
        devices = dr.async_get(self.hass)
        foreign = devices.async_get_or_create(config_entry_id=entry.entry_id,
                                              identifiers={('shelly', '020000000002')})
        phase = er.async_get(self.hass).async_get(self.phases[1])
        devices.async_update_device(phase.device_id, via_device_id=foreign.id)
        self.assertIsNone((await self.shelly_report(voltages=self.phases))['minute_source'])
        self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        self.assertFalse(self.session.urls)

    async def test_registered_phases_have_canonical_order_even_with_unrelated_names_and_reverse_selection(self):
        await self.minute_meter()
        for values in ({}, {'voltages': self.phases[::-1]}):
            result = await self.shelly_report(**values)
            self.assertEqual(result['minute_source'], 'shelly')
            self.assertEqual(result['voltages'], self.phases)
            self.assertEqual([p['mean'] for p in result['history'][-4:]], [None, None, 231., None])
            self.assertEqual(result['history'][-2]['readings'][1]['volts'], [230., 231., 232.])
        self.assertFalse(self.session.urls)  # No automatic network probe in the regular report.
        self.assertEqual(len(self.reads), 1)
        self.assertEqual((await self.request(**self.values))['status'], 'ready')

    async def test_only_all_three_active_channels_from_the_same_registered_meter_offer_minutes(self):
        await self.minute_meter(relation='via')
        self.assertEqual((await self.shelly_report())['minute_source'], 'shelly')
        for selection in (self.phases[:1], ['sensor.other', *self.phases[1:]]):
            result = await self.shelly_report(voltages=selection)
            self.assertIsNone(result['minute_source'])
            self.assertEqual(result['voltages'], selection)
        self.hass.states.async_set(self.phases[1], '230', {'unit_of_measurement': 'V', 'restored': True})
        self.assertIsNone((await self.shelly_report())['minute_source'])
        self.hass.states.async_set(self.phases[1], 'unavailable', {'unit_of_measurement': 'V'})
        self.assertIsNone((await self.shelly_report())['minute_source'])
        self.hass.states.async_remove(self.phases[1])
        result = await self.shelly_report()
        self.assertNotIn(self.phases[1], result['voltages'])
        self.assertIsNone(result['minute_source'])
        self.assertFalse(self.session.urls)

    async def test_unrelated_provider_never_supplies_a_shelly_channel(self):
        await self.minute_meter(foreign=True)
        result = await self.shelly_report()
        self.assertNotIn(self.phases[1], result['voltages'])
        self.assertIsNone(result['minute_source'])
        self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        self.assertFalse(self.session.urls)

    async def test_conflicting_native_identity_prevents_access_even_for_an_explicit_selection(self):
        await self.minute_meter(relation='conflict')
        result = await self.shelly_report(voltages=self.phases)
        self.assertIsNone(result['minute_source'])
        self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        self.assertFalse(self.session.urls)

    async def test_other_meter_model_keeps_the_recorder_and_never_advertises_minute_data(self):
        await self.minute_meter(model='SPEM-002')
        result = await self.shelly_report()
        self.assertIsNone(result['minute_source'])
        self.assertEqual(result['history'][-2]['mean'], 231.)
        self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        self.assertFalse(self.session.urls)

    async def frequency_statistics(self, hass, entities, start, end, *, period, units):
        self.assertEqual(period, '5minute')
        if 'frequency' in units:
            self.assertEqual(units, {'frequency': 'Hz'})
        self.reads.append(entities)
        data = {}
        for entity in entities:
            value = self.hass.states.get(entity).state
            if entity in self.frequency_ids:
                value = [49.95, 50., 50.05][self.frequency_ids.index(entity)]
            data[entity] = [{'start': end.timestamp() - offset * 300, 'mean': float(value)}
                            for offset in range(7)
                            if entity not in self.frequency_ids or offset != 2]
        return data

    async def test_native_shelly_frequencies_remain_independent_of_gaps_in_voltage(self):
        self.shelly(frequency=True)
        self.sensor('netzfrequenz', 'Hz', '49.73', 'Grid frequency', device='elsewhere')
        self.sensor('inverter_frequency', 'Hz', '51', 'Other frequency', device='elsewhere')

        async def read(*args, **kwargs):
            data = await self.frequency_statistics(*args, **kwargs)
            for phase in self.phases:
                if phase in data:
                    data[phase] = []
            return data

        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics', read):
            result = await self.request()
        self.assertEqual(result['frequency_sensors'], self.frequency_ids)
        self.assertEqual(self.reads, [{self.grid, *self.phases}, set(self.frequency_ids)])
        previous, current = result['history'][-2:]
        self.assertEqual(previous['frequency'], 50.)
        self.assertEqual(previous['readings'][0]['frequencies'], [49.95, 50., 50.05])
        self.assertEqual(previous['readings'][0]['volts'], [None] * 3)
        self.assertIsNone(current['frequency'])
        self.assertEqual(current['readings'][1]['frequencies'], [None] * 3)
        self.assertIsNone(current['readings'][1]['frequency'])
        self.assertIsNone(current['mean'])
        self.assertIsNone(result['voltage_band']['phases'][0]['min'])
        self.app.tick.assert_not_called()

    async def test_only_one_explicit_grid_frequency_can_be_used_as_fallback(self):
        self.frequency_ids = []
        self.sensor('netzfrequenz', 'Hz', '49.99', 'Grid frequency', device='elsewhere')
        self.sensor('compressor_frequency', 'Hz', '53', 'Compressor frequency', device='other')
        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics',
                   self.frequency_statistics):
            result = await self.request()
        self.assertEqual(result['frequency_sensors'], ['sensor.netzfrequenz'])
        self.assertEqual(result['history'][-1]['frequency'], 49.99)
        self.assertEqual(self.reads[-1], {'sensor.netzfrequenz'})
        self.sensor('other_grid_frequency', 'Hz', '49.95', 'Another frequency', device='other')
        changed = await self.request()
        self.assertEqual(changed['frequency_sensors'], [])
        self.assertIsNone(changed['history'][-1]['frequency'])
        self.assertEqual(changed['history'][-1]['mean'], 232.)

    async def test_frequency_query_failure_keeps_voltage_history_and_never_uses_current_state_instead(self):
        self.sensor('netzfrequenz', 'Hz', '49.98', 'Grid frequency', device='elsewhere')

        async def fail_frequency(hass, entities, start, end, *, period, units):
            if entities == {'sensor.netzfrequenz'}:
                self.assertEqual(units, {'frequency': 'Hz'})
                raise TimeoutError('private')
            return await self.read(hass, entities, start, end, period=period, units=units)

        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics', fail_frequency):
            result = await self.request()
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['history'][-1]['mean'], 232.)
        self.assertEqual(result['history'][-1]['readings'][0]['frequencies'], [None])
        self.assertTrue(all(p['frequency'] is None for p in result['history']))
        self.assertNotIn('private', json.dumps(result))

    async def test_invalid_frequency_statistics_leave_the_other_channels_intact(self):
        self.shelly(frequency=True)

        async def broken(*args, **kwargs):
            result = await self.frequency_statistics(*args, **kwargs)
            if 'frequency' in kwargs['units']:
                result[self.frequency_ids[0]] = [{'start': 1.e35, 'mean': 50.}]
            return result

        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics', broken):
            result = await self.request()
        self.assertEqual(result['status'], 'ready')
        slot = result['history'][-1]['readings'][0]
        self.assertEqual(slot['frequencies'], [None, 50., 50.05])
        self.assertEqual(slot['frequency'], 50.025)
        self.assertEqual(slot['volts'], [230.] * 3)

    def context_sensors(self):
        self.app.config.options.update(pv_entity='sensor.configured_pv', price_entity='sensor.configured_price')
        self.pv, self.price = 'sensor.configured_pv', 'sensor.configured_price'
        self.hass.states.async_set(self.pv, '9500', {'unit_of_measurement': 'W', 'state_class': 'measurement'})
        self.hass.states.async_set(self.price, '0.95', {'unit_of_measurement': 'EUR/kWh', 'state_class': 'measurement'})
        self.pv_reads, self.price_reads = [], []

    async def context_statistics(self, hass, entities, start, end, *, period, units):
        if self.pv not in entities:
            self.period = (start, end)
            return await self.read(hass, entities, start, end, period=period, units=units)
        self.pv_reads.append((entities, start, end, period, units))
        # One missing interval, one shifted reading and one outside the closed plot.
        return {self.pv: [{'start': end.timestamp() - offset * 300, 'mean': value}
                          for offset, value in [(0, 9000), (1, 1500), (2, 3000), (3, 0), (4, 600),
                                                (5.01, 800), (6, 700), (7, 0), (8, 0), (9, 0)]]}

    def context_prices(self, hass, start, end, entity_ids, **kwargs):
        self.price_reads.append((entity_ids, start, end, kwargs))

        def event(minutes, value, unit='EUR/kWh'):
            return State(self.price, value, {'unit_of_measurement': unit, 'state_class': 'measurement'},
                         last_updated=end - timedelta(minutes=minutes))

        # A stale reading, a gap, a unit change, and the next quarter's price at its exact boundary.
        return {self.price: [event(135, '0.17'), event(59, '0.10'), event(51, 'unavailable'),
                             event(42, '0.23', 'EUR/MWh'), event(27, '12.3', 'ct/kWh'),
                             event(15, '0.42'), event(12, '-0.053', '€/kWh'), event(0, '0.88')]}

    async def context_request(self, *, pv=None, price=None, again=False):
        recorder = SimpleNamespace(async_add_executor_job=self.hass.async_add_executor_job)
        with (patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics',
                    pv or self.context_statistics),
              patch('homeassistant.components.recorder.get_instance', return_value=recorder),
              patch('homeassistant.components.recorder.history.get_significant_states',
                    side_effect=price or self.context_prices)):
            result = await self.request()
            if again:
                self.assertEqual(await self.request(), result)
            return result

    async def test_pv_needs_all_closed_bins_and_price_uses_the_last_real_state_before_quarter_end(self):
        self.context_sensors()
        result = await self.context_request(again=True)
        self.assertEqual((result['pv_entity'], result['price_entity']), (self.pv, self.price))
        start, end = self.period
        self.assertEqual(self.pv_reads, [({self.pv}, start, end, '5minute', {'power': 'W'})])
        self.assertEqual(len(self.price_reads), 1)
        ids, since, until, kwargs = self.price_reads[0]
        self.assertEqual((ids, since, until), ([self.price], start - timedelta(hours=1), end))
        self.assertFalse(kwargs['include_start_time_state'])
        self.assertFalse(kwargs['significant_changes_only'])
        rows = result['history']
        self.assertEqual([p['pv_kw'] for p in rows[-3:]], [0., None, 1.5])
        self.assertEqual([p['price_ct'] for p in rows[-5:]], [None, None, None, 12.3, -5.3])
        self.assertEqual(rows[-7]['price_ct'], 17.)
        self.assertEqual(rows[-6]['price_ct'], 17.)  # 60 minutes at the endpoint, then stale.
        self.assertIsNone(rows[-2]['mean'])
        self.assertEqual(rows[-1]['mean'], 232.)
        self.assertEqual(len(self.reads), 1)
        self.app.tick.assert_not_called()
        self.app.set_armed.assert_not_called()

    async def test_only_compatible_configured_context_sensors_are_used(self):
        self.context_sensors()
        result = await self.context_request()
        self.assertEqual((result['pv_entity'], result['price_entity']), (self.pv, self.price))
        self.assertEqual(result['history'][-1]['pv_kw'], 1.5)
        self.hass.states.async_set(self.pv, '1', {'unit_of_measurement': 'kWh'})
        self.hass.states.async_set(self.price, '1', {'unit_of_measurement': 'EUR/MWh'})
        changed = await self.context_request()
        self.assertIsNone(changed['pv_entity'])
        self.assertIsNone(changed['price_entity'])
        self.assertEqual(len(self.price_reads), 1)
        self.assertEqual(len(self.pv_reads), 1)
        self.assertTrue(all(p['price_ct'] is None and p['pv_kw'] is None for p in changed['history']))

    async def test_context_outages_leave_the_observation_available_and_never_fill_with_live_values(self):
        self.context_sensors()

        async def fail_pv(hass, entities, *args, **kwargs):
            if self.pv in entities:
                raise TimeoutError('private')
            return await self.context_statistics(hass, entities, *args, **kwargs)

        result = await self.context_request(pv=fail_pv, price=OSError('private'))
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['history'][-1]['mean'], 232.)
        self.assertTrue(all(p['price_ct'] is None and p['pv_kw'] is None for p in result['history']))
        self.assertNotIn('private', json.dumps(result))

    async def test_pv_misconfiguration_cannot_replace_the_meter_and_price_is_independent(self):
        self.context_sensors()
        self.hass.states.async_remove(self.pv)
        self.app.config.options['pv_entity'] = 'sensor.grid'
        result = await self.context_request()
        self.assertIsNone(result['pv_entity'])
        self.assertEqual(result['history'][-1]['power'], 2000.)
        self.assertEqual(result['history'][-1]['price_ct'], -5.3)
        self.assertEqual(len(self.reads), 1)

    async def test_invalid_tariff_transition_cancels_the_previous_value_without_hiding_pv(self):
        self.context_sensors()

        def restored(hass, start, end, **kwargs):
            def event(minutes, value, **attributes):
                return State(self.price, value, {'unit_of_measurement': 'EUR/kWh', **attributes},
                             last_updated=end - timedelta(minutes=minutes))
            return {self.price: [event(57, '0.11'), event(42, 'unknown'), event(27, '0'),
                                 event(12, '0.22', restored=True)]}

        result = await self.context_request(price=restored)
        self.assertEqual([p['price_ct'] for p in result['history'][-4:]], [11., None, 0., None])
        self.assertEqual(result['history'][-1]['pv_kw'], 1.5)

    async def minute_meter(self, **kwargs):
        # The monitor reads the address from the device registry, never from the other integration's data.
        entry = ConfigEntry(domain='shelly', data={'host': 'unused.invalid'}, options={}, version=1, minor_version=1,
                            source='user', title='Meter', unique_id='020000000001',
                            discovery_keys=MappingProxyType({}), subentries_data=[])
        with patch.object(self.hass.config_entries, 'async_setup', new_callable=AsyncMock):
            await self.hass.config_entries.async_add(entry)
        self.shelly(entry=entry, **kwargs)
        self.marker = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=5)
        self.values = {'voltages': self.phases, 'minute_at': self.marker.isoformat()}
        self.session = MinuteSession(self.meter, self.marker)
        client = patch('custom_components.eos_energiezentrale.bridge.grid_observation.async_get_clientsession',
                       return_value=self.session)
        client.start()
        self.addCleanup(client.stop)
        return entry

    async def test_real_minute_rows_use_per_phase_wh_gaps_and_a_separate_bounded_cache(self):
        await self.minute_meter()
        one, two = await asyncio.gather(self.request(**self.values),
                                        WebSocketClient(self.hass).request('grid_observation', self.values))
        self.assertEqual(one, two['result'])
        self.assertEqual(one['status'], 'ready')
        self.assertEqual(one['source'], 'shelly')
        self.assertEqual(one['minutes'], [
            {'time': (self.marker - timedelta(minutes=1)).isoformat(), 'volts': [231., 232., 233.],
             'watts': [-300., 60., 0.], 'power': -240., 'min_v': [None] * 3, 'max_v': [None] * 3},
            {'time': (self.marker + timedelta(minutes=1)).isoformat(), 'volts': [231., 232., 233.],
             'watts': [60., 60., 0.], 'power': 120., 'min_v': [None] * 3, 'max_v': [None] * 3}])
        self.assertEqual(len(self.session.urls), 2)
        self.assertEqual(self.session.urls[0], 'http://10.24.17.31/rpc/Shelly.GetDeviceInfo')
        ts = int(self.marker.timestamp())
        self.assertTrue(self.session.urls[1].endswith(
            f'/emdata/0/data.csv?ts={ts-3600}&end_ts={ts+3599}&add_keys=true'))
        self.assertTrue(all(call.get('allow_redirects') is False for call in self.session.calls))
        self.assertFalse(self.reads)
        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.read_statistics',
                   self.shelly_statistics):
            week = await self.request()
        self.assertEqual(len(week['history']), 672)
        self.assertEqual(len(self.session.urls), 2)
        await self.request(**dict(self.values, minute_at=(self.marker + timedelta(minutes=5)).isoformat()))
        self.assertEqual(len(self.session.urls), 4)
        self.assertEqual(await self.request(**self.values), one)
        self.assertEqual(len(self.session.urls), 4)
        self.app.tick.assert_not_called()
        self.app.set_armed.assert_not_called()

    async def test_pending_and_cached_minute_reads_use_the_current_grid_direction_without_another_download(self):
        await self.minute_meter()
        self.app.config.options['grid_power_sign'] = 'import_positive'
        started, release = asyncio.Event(), asyncio.Event()
        data = self.session.csv

        async def hold(url):
            started.set()
            await release.wait()
            return data

        self.session.csv = hold
        async with asyncio.timeout(4):
            request = asyncio.create_task(self.poll(**self.values))
            await started.wait()
            self.app.config.options['grid_power_sign'] = 'export_positive'
            release.set()
            export = await request
        minute = export['minutes'][0]
        self.assertEqual((minute['watts'], minute['power']), ([-300., 60., 0.], -240.))
        self.app.config.options['grid_power_sign'] = 'import_positive'
        original = (await self.poll(**self.values))['minutes'][0]
        self.assertEqual((original['watts'], original['power']), ([300., -60., 0.], 240.))
        self.assertEqual(original['volts'], minute['volts'])
        self.app.config.options['grid_power_sign'] = 'export_positive'
        self.assertEqual(await self.poll(**self.values), export)
        self.assertEqual(len(self.session.urls), 2)

    async def test_minute_requests_require_verified_phases_and_a_recent_utc_five_minute_marker(self):
        await self.minute_meter()
        for value in (None, {}, self.marker.replace(tzinfo=None).isoformat(),
                      (self.marker - timedelta(days=7)).isoformat(), (self.marker + timedelta(days=1)).isoformat(),
                      (self.marker + timedelta(minutes=1)).isoformat(), 'not a timestamp'):
            response = await self.request(**dict(self.values, minute_at=value))
            self.assertEqual(response, {'status': 'unavailable', 'minutes': [], 'source': 'shelly'})
        for extra in ({'url': 'http://example.invalid'}, {'voltages': self.phases[::-1]},
                      {'voltages': []}, {'voltages': ['sensor.other', *self.phases[1:]]}):
            self.assertEqual((await self.request(**{**self.values, **extra}))['status'], 'unavailable')
        denied = await WebSocketClient(self.hass, admin=False).request('grid_observation', self.values)
        self.assertFalse(denied['success'])
        self.assertFalse(self.session.urls)
        self.assertFalse(self.reads)

    async def test_unverified_shelly_identity_and_redirect_reject_the_export(self):
        await self.minute_meter()
        for i, bad in enumerate(({'id': 'another'}, {'mac': '020000000002'}, {'profile': 'monophase'},
                                  {'model': 'wrong'}, {'redirect': True})):
            self.session.overrides = bad
            result = await self.request(**dict(self.values, minute_at=(self.marker + timedelta(minutes=i*5)).isoformat()))
            self.assertEqual(result, {'status': 'unavailable', 'minutes': [], 'source': 'shelly'})
        self.assertTrue(all(path.endswith('/rpc/Shelly.GetDeviceInfo') for path in self.session.urls))
        self.assertEqual(len(self.session.urls), 5)

    async def test_an_address_registered_by_another_integration_is_never_used(self):
        await self.minute_meter(relation='entities')
        foreign = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id, identifiers={('shelly', '020000000001')},
            model_id='SPEM-003CEBEU63', configuration_url='http://10.24.17.99')
        er.async_get(self.hass).async_update_entity(self.grid, device_id=foreign.id)
        self.assertIsNone((await self.shelly_report())['minute_source'])
        self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        self.assertFalse(self.session.urls)

    async def test_an_untrusted_address_never_becomes_a_network_request(self):
        await self.minute_meter()
        devices = dr.async_get(self.hass)
        meter = er.async_get(self.hass).async_get(self.grid).device_id
        for url in (None, 'http://example.invalid', 'http://127.0.0.1', 'http://169.254.169.254', 'http://8.8.8.8',
                    'http://10.0.0.1:8000', 'http://user@example.invalid', 'http://[fd00::1]', 'http://meter.lan',
                    'http://meter.example.local', 'homeassistant://config/devices'):
            with self.subTest(url=url):
                devices.async_update_device(meter, configuration_url=url)
                self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
                self.assertIsNone((await self.shelly_report())['minute_source'])
        self.assertFalse(self.session.urls)

    async def test_truncated_oversize_or_bad_csv_does_not_expose_exception_details(self):
        await self.minute_meter()
        for i, payload in enumerate((b'timestamp\n123', b'x' * 1_100_000, b'\xff', TimeoutError('private'))):
            self.session.csv = payload
            result = await self.request(**dict(self.values, minute_at=(self.marker + timedelta(minutes=5*i)).isoformat()))
            self.assertEqual(result, {'status': 'unavailable', 'minutes': [], 'source': 'shelly'})
        self.assertEqual(len(self.session.urls), 8)

    async def test_a_registered_local_name_is_used_as_it_is_and_never_appears_in_the_answer(self):
        await self.minute_meter(url='http://Meter.local')
        self.assertEqual((await self.shelly_report())['minute_source'], 'shelly')
        result = await self.request(**dict(self.values, minute_at=self.marker.strftime('%Y-%m-%dT%H:%M:00.000Z')))
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(len(result['minutes']), 2)
        self.assertEqual(len(self.session.urls), 2)
        self.assertTrue(all(url.startswith('http://meter.local/') for url in self.session.urls))
        self.assertNotIn('meter.local', json.dumps(result))
        self.assertNotIn(self.meter, json.dumps(result))

    async def test_a_password_protected_meter_is_asked_once_and_not_offered_again(self):
        await self.minute_meter()
        logger = 'custom_components.eos_energiezentrale.bridge.grid_observation'
        self.session.overrides = {'auth_en': True, 'mac': '020000000002'}  # Not this meter: nothing to remember.
        self.assertEqual((await self.request(**self.values))['status'], 'unavailable')
        self.assertEqual((await self.shelly_report())['minute_source'], 'shelly')
        self.session.overrides = {'auth_en': True}
        later = dict(self.values, minute_at=(self.marker + timedelta(minutes=5)).isoformat())
        with self.assertLogs(logger, 'INFO') as log:
            result = await self.request(**later)  # The first answer is cached briefly.
        self.assertEqual(result, {'status': 'unavailable', 'minutes': [], 'source': 'shelly'})
        self.assertNotIn('10.24.17.31', str(log.output))
        self.assertNotIn(self.meter, str(log.output))
        self.assertIsNone((await self.shelly_report())['minute_source'])
        self.session.overrides = {}  # Only a reload asks the meter again.
        unread = dict(self.values, minute_at=(self.marker + timedelta(minutes=10)).isoformat())
        self.assertEqual((await self.request(**unread))['status'], 'unavailable')
        self.assertIsNone((await self.shelly_report())['minute_source'])
        self.assertEqual(len(self.session.urls), 2)
        self.assertTrue(all(url.endswith('/rpc/Shelly.GetDeviceInfo') for url in self.session.urls))

    async def test_minute_window_clips_to_closed_data_and_duplicate_minutes_stay_missing(self):
        await self.minute_meter()
        now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        marker = now - timedelta(minutes=5 + now.minute % 5)
        header, first, second, *_ = self.session.csv.decode().splitlines()
        ts = int(marker.timestamp())
        rows = [header, f'{ts},' + first.split(',', 1)[1], f'{ts},' + second.split(',', 1)[1],
                f'{ts+60},' + second.split(',', 1)[1], f'{ts+600},' + first.split(',', 1)[1]]
        self.session.csv = '\n'.join(rows).encode()
        result = await self.request(**dict(self.values, minute_at=marker.isoformat()))
        self.assertEqual([r['time'] for r in result['minutes']], [(marker + timedelta(minutes=1)).isoformat()])

    async def test_minute_query_timeout_and_shutdown_leave_no_queued_device_calls(self):
        await self.minute_meter()
        started = asyncio.Event()

        async def hold(*args):
            started.set()
            await asyncio.Future()
            yield b''

        with patch.object(MinuteReply, 'iter_chunked', hold):
            with patch('custom_components.eos_energiezentrale.bridge.grid_observation.MINUTE_TIMEOUT_S', .015):
                result = await self.request(**self.values)
                self.assertEqual(result['status'], 'unavailable')
            started.clear()
            marker = (self.marker + timedelta(minutes=5)).isoformat()
            async with asyncio.timeout(3):
                request = asyncio.create_task(self.coordinator.async_grid_observation(dict(self.values, minute_at=marker)))
                await started.wait()
                await self.coordinator.async_stop()
                self.assertEqual((await request)['status'], 'unavailable')
        self.assertEqual(len(self.session.urls), 2)


    async def tap_meter(self):
        await self.minute_meter()
        self.now = self.marker + timedelta(hours=5, minutes=36)
        self.end = self.now.replace(minute=30)
        case = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return case.now

        clock = patch('custom_components.eos_energiezentrale.bridge.grid_observation.datetime', Clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.week = {'voltages': self.phases, 'tap_week': self.end.isoformat()}
        self.blocks = []
        self.skip = set()
        self.session.csv = self.tap_csv

    def tap_csv(self, url):
        args = parse_qs(urlsplit(url).query)
        start, end = int(args['ts'][0]), int(args['end_ts'][0]) + 1
        self.blocks.append((start, end))
        names = [f'{p}_{k}' for p in 'abc' for k in ('avg_voltage', 'total_act_energy',
                                                     'total_act_ret_energy', 'min_voltage', 'max_voltage')]
        rows = [','.join(['timestamp', *names])]
        for stamp in range(start, end, 60):
            if stamp in self.skip:
                continue
            # One raw outlier has an inconsistent lower bound, another an inconsistent upper bound.
            offset = int(self.end.timestamp()) - stamp
            if offset == 21600:  # Needs a neighbour in the preceding six-hour block.
                rows.append(f'{stamp},230,1,0,229,233,231,3,1,230,234,232,0,1,231,235')
                continue
            if offset == 21540:
                rows.append(f'{stamp},232.5,2,0,232,233,233.5,2,1,233,234,234.5,1,0,234,235')
                continue
            if 21000 <= offset < 21540:  # Keep the new power level throughout the ten-minute check.
                rows.append(f'{stamp},230,2,0,229,231,231,2,1,230,232,232,1,0,231,234')
                continue
            low = 233 if offset == 3600 else 229
            high = 230 if offset == 3540 else 234
            rows.append(f'{stamp},230,1,0,{low},231,231,3,1,230,232,232,0,1,231,{high}')
        return '\n'.join(rows).encode()

    async def wait_for_week(self):
        async with asyncio.timeout(30):
            await self.hass.async_block_till_done(wait_background_tasks=True)
        return await self.request(**self.week)

    async def poll(self, **values):
        # The websocket test helper waits for all HA background work. Query the panel coordinator
        # directly for in-flight snapshots, and through HA for the final response and admin checks.
        return await self.coordinator.async_grid_observation(values)

    async def test_tap_week_loads_recent_data_first_and_minute_detail_never_waits_for_an_older_block(self):
        await self.tap_meter()
        blocked, release = asyncio.Event(), asyncio.Event()

        async def hold_second(url):
            data = self.tap_csv(url)
            if len(self.blocks) == 2:
                blocked.set()
                await release.wait()
            return data

        self.session.csv = hold_second
        first = await self.poll(**self.week)
        self.assertEqual((first['status'], first['source'], first['expected']), ('loading', 'shelly', 10080))
        self.assertEqual(first['start'], (self.end - timedelta(days=7)).isoformat())
        self.assertEqual(first['end'], self.end.isoformat())
        try:
            async with asyncio.timeout(4):
                await blocked.wait()
                partial = await self.poll(**self.week)
                self.assertEqual(partial['status'], 'loading')
                self.assertEqual(partial['count'], 360)
                self.assertEqual(partial['events'], [])
                self.assertEqual((partial['valid'], partial['invalid']), (358, 2))
                detail = await self.poll(voltages=self.phases, minute_at=(self.end - timedelta(hours=1)).isoformat())
                self.assertEqual(detail['status'], 'ready')
                self.assertEqual(len(detail['minutes']), 120)
                self.assertEqual(detail['minutes'][60]['min_v'], [233., 230., 231.])
                self.assertEqual(detail['minutes'][61]['max_v'], [231., 232., 230.])
                edge = await self.poll(voltages=self.phases, minute_at=(self.end - timedelta(hours=6)).isoformat())
                self.assertEqual(len(edge['minutes']), 60)
                self.assertEqual(edge['minutes'][1]['power'], -240.)
                self.assertEqual(edge['minutes'][1]['watts'], [-120., -60., -60.])
                self.app.config.options['grid_power_sign'] = 'import_positive'
                changed = await self.poll(voltages=self.phases, minute_at=(self.end - timedelta(hours=6)).isoformat())
                self.assertEqual(changed['minutes'][1]['power'], 240.)
                self.assertEqual(changed['minutes'][1]['watts'], [120., 60., 60.])
                self.assertEqual(len(self.blocks), 2)
        finally:
            release.set()
        result = await self.wait_for_week()
        self.assertEqual((result['status'], result['count'], result['valid'], result['invalid']),
                         ('ready', 10080, 10078, 2))
        self.assertEqual([(e['time'], e['dv']) for e in result['events']],
                         [((self.end - timedelta(hours=6)).isoformat(), 2.5)])
        event = result['events'][0]
        self.assertEqual((event['dp'], event['delta_p'], event['hold_p']), (120., [60., -60., 120.], 120.))
        self.app.config.options['grid_power_sign'] = 'export_positive'
        reversed_week = await self.poll(**self.week)
        self.assertEqual(reversed_week['events'],
                         [dict(event, dp=-120., delta_p=[-60., 60., -120.], hold_p=-120.)])
        self.app.config.options['grid_power_sign'] = 'import_positive'
        self.assertGreater(result['pairs'], 0)
        self.assertEqual(len(self.blocks), 28)
        self.assertEqual(self.blocks[0][1], int(self.end.timestamp()))
        self.assertEqual(self.blocks[-1][0], int((self.end - timedelta(days=7)).timestamp()))
        self.assertFalse(self.reads)
        self.assertNotIn('minutes', result)
        self.assertNotIn(self.meter, json.dumps(result))
        self.assertEqual(await self.poll(**self.week), result)
        self.assertEqual(len(self.blocks), 28)
        self.now += timedelta(minutes=15)
        self.week['tap_week'] = (self.end + timedelta(minutes=15)).isoformat()
        self.assertEqual((await self.poll(**self.week))['status'], 'loading')
        shifted = await self.wait_for_week()
        self.assertEqual((shifted['status'], shifted['count']), ('ready', 10080))
        self.assertEqual(self.blocks[28:], [(int(self.end.timestamp()), int(self.end.timestamp()) + 900)])
        self.app.tick.assert_not_called()
        self.app.set_armed.assert_not_called()

    async def test_tap_week_one_bounded_retry_per_gap_then_wait_for_a_later_request(self):
        await self.tap_meter()
        missing = int(self.end.timestamp()) - 420
        self.skip.add(missing)
        await self.poll(**self.week)
        partial = await self.wait_for_week()
        self.assertEqual((partial['status'], partial['count']), ('partial', 10079))
        self.assertEqual(self.blocks[28:], [(missing, missing + 60)])
        for _ in range(3):
            self.assertEqual(await self.poll(**self.week), partial)
        self.assertEqual(len(self.blocks), 29)
        self.skip.clear()
        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.monotonic', return_value=1.e12):
            self.assertEqual((await self.poll(**self.week))['status'], 'loading')
            ready = await self.wait_for_week()
        self.assertEqual((ready['status'], ready['count']), ('ready', 10080))
        self.assertEqual(self.blocks[29:], [(missing, missing + 60)])

    async def test_tap_week_rejects_noncanonical_times_foreign_ids_and_client_addresses(self):
        await self.tap_meter()
        for when in (None, {}, self.end.replace(tzinfo=None).isoformat(),
                     (self.end - timedelta(minutes=15)).isoformat(), (self.end + timedelta(minutes=5)).isoformat()):
            self.assertEqual((await self.request(**dict(self.week, tap_week=when)))['status'], 'unavailable')
        for change in ({'url': 'https://example.invalid'}, {'voltages': self.phases[::-1]}, {'voltages': []},
                       {'minute_at': self.marker.isoformat()}, {'voltages': ['sensor.other', *self.phases[1:]]}):
            self.assertEqual((await self.request(**{**self.week, **change}))['status'], 'unavailable')
        denied = await WebSocketClient(self.hass, admin=False).request('grid_observation', self.week)
        self.assertFalse(denied['success'])
        self.assertFalse(self.session.urls)
        self.session.overrides = {'mac': '020000000002'}
        await self.request(**self.week)
        result = await self.wait_for_week()
        self.assertEqual((result['status'], result['count'], result['events']), ('unavailable', 0, []))
        self.assertEqual(len(self.session.urls), 1)
        self.assertFalse(self.reads)

    async def test_tap_week_preserves_partial_data_when_a_meter_times_out_and_never_guesses_extremes(self):
        await self.tap_meter()

        async def offline_after_first(url):
            if self.blocks:
                await asyncio.Future()
            return self.tap_csv(url).replace(b'231,234', b'231,', 1)

        self.session.csv = offline_after_first
        with patch('custom_components.eos_energiezentrale.bridge.grid_observation.TAP_BLOCK_TIMEOUT_S', .15):
            await self.poll(**self.week)
            result = await self.wait_for_week()
        self.assertEqual((result['status'], result['count'], result['valid'], result['invalid']),
                         ('partial', 360, 357, 2))
        edge = await self.poll(voltages=self.phases, minute_at=(self.end - timedelta(hours=6)).isoformat())
        self.assertEqual(edge['minutes'][2]['max_v'], [231., 232., None])
        self.assertEqual(await self.poll(**self.week), result)
        self.assertEqual(len(self.session.urls), 6)  # One successful block and two timeouts.

    async def test_tap_week_stops_at_a_password_protected_meter(self):
        await self.tap_meter()
        self.session.overrides = {'auth_en': True}
        await self.request(**self.week)
        result = await self.wait_for_week()
        self.assertEqual((result['status'], result['count'], result['events']), ('unavailable', 0, []))
        self.assertIsNone((await self.shelly_report())['minute_source'])
        self.assertEqual(len(self.session.urls), 1)
        self.assertFalse(self.blocks)

    async def test_stopping_the_panel_cancels_the_tap_download_and_does_not_resume_it(self):
        await self.tap_meter()
        started, stopped = asyncio.Event(), asyncio.Event()

        async def hold(url):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        self.session.csv = hold
        async with asyncio.timeout(3):
            await self.poll(**self.week)
            await started.wait()
            await self.coordinator.async_stop()
            await stopped.wait()
        self.assertEqual(len(self.session.urls), 2)


class MinuteSession:
    """Synthetic Shelly protocol replies. No socket connection, credentials or real device data."""

    def __init__(self, meter, marker):
        self.urls, self.calls = [], []
        self.overrides = {}
        self.info = {'id': meter, 'mac': '020000000001', 'profile': 'triphase', 'model': 'SPEM-003CEBEU63'}
        ts = int(marker.timestamp())
        columns = [f'{p}_{k}' for p in 'abc' for k in ('avg_voltage', 'total_act_energy', 'total_act_ret_energy')]
        header = ','.join(['timestamp', *columns, 'unused'])
        lines = [f'{ts+60},231,0,1,232,0,1,233,0,0,x', f'{ts-60},231,5,0,232,0,1,233,0,0,x',
                 f'{ts},231,0,0,,0,0,233,0,0,x', f'{ts+1},231,0,0,232,0,0,233,0,0,x',
                 f'{ts+3600},231,0,0,232,0,0,233,0,0,x']
        self.csv = ('\ufeff' + '\n'.join([header, *lines])).encode()

    def get(self, url, **kwargs):
        self.urls.append(str(url))
        self.calls.append(kwargs)
        if str(url).endswith('/rpc/Shelly.GetDeviceInfo'):
            return MinuteReply(json.dumps({**self.info, **self.overrides}).encode(),
                               302 if self.overrides.get('redirect') else 200)
        return MinuteReply(self.csv(str(url)) if callable(self.csv) else self.csv)


class MinuteReply:
    def __init__(self, payload, status=200):
        self.payload, self.status = payload, status
        self.content = self
        self.headers = {}
        self.content_length = None

    async def __aenter__(self):
        if asyncio.iscoroutine(self.payload):
            self.payload = await self.payload
        if isinstance(self.payload, Exception):
            raise self.payload
        return self

    async def __aexit__(self, *args):
        return False

    async def iter_chunked(self, size):
        for i in range(0, len(self.payload), size):
            yield self.payload[i:i+size]
