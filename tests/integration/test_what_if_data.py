"""What the what-if calculation reads inside Home Assistant: energy dashboard, statistics, storage and EOS."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from homeassistant.components.energy.data import async_get_manager
from homeassistant.helpers import entity_registry as er

from custom_components.eos_energiezentrale.bridge import what_if_data
from custom_components.eos_energiezentrale.bridge.configuration import GUIDED_TARIFF
from custom_components.eos_energiezentrale.const import DEFAULTS, DOMAIN
from helpers.homeassistant import HomeAssistantCase

NOW = datetime(2026, 5, 20, 12, 30, tzinfo=timezone.utc)
METERS = ('sensor.in', 'sensor.out', 'sensor.sun', 'sensor.charged', 'sensor.discharged')


class Statistics:
    """Invented statistics: every row holds the hour of its day; a reading may fail."""

    def __init__(self):
        self.failures = []
        self.calls = []

    async def read(self, hass, entities, start, end, *, period='hour', types=('mean',), units=None):
        self.calls.append((tuple(sorted(entities)), start, end, period, types))
        if self.failures:
            failure = self.failures.pop(0)
            if failure:
                raise failure
        step = timedelta(minutes=5) if period == '5minute' else timedelta(hours=1)
        count = int((end - start) / step)
        return {entity: [{'start': (start + step * index).timestamp(), types[0]: float(index % 24)}
                         for index in range(count)] for entity in entities}


class WhatIfDataTests(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.hass.config.country = 'DE'
        registry = er.async_get(self.hass)
        for key in ('house_total', 'price', 'battery_soc'):
            registry.async_get_or_create('sensor', DOMAIN, f'{self.entry.entry_id}_{key}',
                                         suggested_object_id=f'eos_{key}')
        manager = await async_get_manager(self.hass)
        await manager.async_update({'energy_sources': [
            {'type': 'grid', 'stat_energy_from': 'sensor.in', 'stat_energy_to': 'sensor.out', 'stat_cost': None,
             'stat_compensation': None, 'entity_energy_price': None, 'number_energy_price': None,
             'entity_energy_price_export': None, 'number_energy_price_export': None},
            {'type': 'solar', 'stat_energy_from': 'sensor.sun', 'config_entry_solar_forecast': None},
            {'type': 'battery', 'stat_energy_from': 'sensor.discharged', 'stat_energy_to': 'sensor.charged'}]})
        self.statistics = Statistics()
        reader = patch.object(what_if_data, 'read_statistics', self.statistics.read)
        reader.start()
        self.addCleanup(reader.stop)

    def start(self, **options):
        coordinator, app = self.controller()
        app.config.options = {**DEFAULTS, 'battery_min_soc': 10, 'battery_charge_w': 5000,
                              'battery_discharge_w': 4000, 'pv_entity': 'sensor.pv', **options}
        app.config.daily['battery_min_soc'] = 10
        app.battery_group_capacity.return_value = None
        app.config.battery.driver = None
        app.config.eos.pv_planes.return_value = [('Dach', 5., None)]
        app.config.eos.battery_accounting.return_value = {'capacity_wh': 12000.}
        app.config.eos.sells_at_market_price.return_value = True
        return coordinator

    async def test_everything_for_the_calculation_is_read(self):
        coordinator = self.start()
        raw, problems = await what_if_data.collect(coordinator, NOW)
        self.assertEqual(problems, set())
        self.assertEqual(raw['flows'], {'imported': ['sensor.in'], 'exported': ['sensor.out'], 'solar': ['sensor.sun'],
                                        'charged': ['sensor.charged'], 'discharged': ['sensor.discharged']})
        self.assertEqual(set(raw['meters']), set(METERS))
        self.assertEqual(len(raw['meters']['sensor.in']), 366 * 24)
        self.assertEqual((len(raw['short']), len(raw['prices'])), (10 * 24 * 12, 365 * 24))
        self.assertEqual((raw['storage'], raw['capacity_wh'], raw['min_soc'], raw['charge_w'], raw['discharge_w']),
                         (True, 12000., 10, 5000, 4000))
        self.assertEqual((raw['germany'], raw['selling'], raw['pv_entity'], raw['fixed_ct']), (True, True, True, None))
        self.assertEqual(raw['planes'], [('Dach', 5., None)])
        # A year of meters, the short values in five minutes.
        year, short, prices, soc = self.statistics.calls
        self.assertEqual(len(raw['soc']), 366 * 24)
        self.assertEqual((soc[0], soc[2] - soc[1], soc[3]), (('sensor.eos_battery_soc',), timedelta(days=366), 'hour'))
        self.assertEqual((year[2] - year[1], year[3], year[4]), (timedelta(days=366), 'hour', ('change',)))
        self.assertEqual((short[0], short[3]), (('sensor.eos_house_total',), '5minute'))
        self.assertEqual((prices[0], prices[2] - prices[1]), (('sensor.eos_price',), timedelta(days=365)))

    async def test_the_rate_eos_pays_for_the_feed_in_is_read_unless_the_exchange_does(self):
        coordinator = self.start()
        coordinator.app.config.eos.feedin_accounting.return_value = {'constant_ct': 8.2}
        raw, _ = await what_if_data.collect(coordinator, NOW)
        self.assertEqual((raw['selling'], raw['feed_in_ct']), (True, None))
        coordinator.app.config.eos.sells_at_market_price.return_value = False
        raw, _ = await what_if_data.collect(coordinator, NOW)
        self.assertEqual((raw['selling'], raw['feed_in_ct']), (False, 8.2))
        coordinator.app.config.eos.feedin_accounting.side_effect = ValueError('not ready')
        raw, _ = await what_if_data.collect(coordinator, NOW)
        self.assertIsNone(raw['feed_in_ct'])

    async def test_the_window_the_grid_power_and_the_permission_to_export_are_read(self):
        coordinator = self.start()
        coordinator.app.eos_powers = {}
        raw, _ = await what_if_data.collect(coordinator, NOW)
        self.assertEqual((raw['max_soc'], raw['grid_charge_w'], raw['export_allowed']), (100, None, False))
        coordinator.app.config.daily['battery_max_soc'] = 90
        coordinator.app.config.options['allow_battery_export'] = True
        coordinator.app.eos_powers = {'eos_grid_charge_w': 0}
        raw, _ = await what_if_data.collect(coordinator, NOW)
        self.assertEqual((raw['max_soc'], raw['grid_charge_w'], raw['export_allowed']), (90, 0, True))

    async def test_a_heat_pump_or_a_wallbox_is_a_device_to_dim(self):
        coordinator = self.start()
        self.assertFalse((await what_if_data.collect(coordinator, NOW))[0]['controllable'])
        coordinator.app.config.options['heat_entity'] = 'sensor.heat'
        self.assertTrue((await what_if_data.collect(coordinator, NOW))[0]['controllable'])
        coordinator.app.config.options['heat_entity'] = ''
        with patch.object(coordinator.commissioning, 'hardware', return_value=[{'kind': 'electric_vehicles'}]):
            self.assertTrue((await what_if_data.collect(coordinator, NOW))[0]['controllable'])

    async def test_the_module_of_section_14a_comes_from_the_setup(self):
        coordinator = self.start()
        self.assertIsNone((await what_if_data.collect(coordinator, NOW))[0]['grid_fee'])
        for stored, module in (({'grid_fee': {'module': 'modul1'}}, 'modul1'), ({'grid_fee': {'module': 'none'}}, None),
                               ({'grid_fee': {'module': 'modul3', 'later': True}}, 'modul3'), ({'grid_fee': 'modul1'}, None),
                               ('broken', None)):
            self.hass.config_entries.async_update_entry(self.entry, options={GUIDED_TARIFF: stored})
            self.assertEqual((await what_if_data.collect(coordinator, NOW))[0]['grid_fee'], module)

    async def test_a_slow_database_is_read_in_quarters(self):
        self.statistics.failures = [TimeoutError()]
        raw, problems = await what_if_data.collect(self.start(), NOW)
        self.assertEqual(problems, set())
        self.assertEqual(len(raw['meters']['sensor.in']), 366 * 24)
        quarters = self.statistics.calls[1:5]
        self.assertEqual([call[2] - call[1] for call in quarters], [timedelta(days=366) / 4] * 4)
        self.assertEqual(sorted(row['start'] for row in raw['meters']['sensor.sun']),
                         [row['start'] for row in raw['meters']['sensor.sun']])

    async def test_a_quarter_that_fails_gives_no_year(self):
        self.statistics.failures = [TimeoutError(), None, TimeoutError()]
        raw, problems = await what_if_data.collect(self.start(), NOW)
        self.assertEqual((raw['meters'], problems), ({}, {'timeout'}))

    async def test_without_a_recorder_the_parts_stay_empty(self):
        self.statistics.failures = [KeyError('recorder')] * 4
        raw, problems = await what_if_data.collect(self.start(), NOW)
        self.assertEqual((raw['meters'], raw['short'], raw['prices'], problems), ({}, None, None, {'recorder_missing'}))
        self.assertIsNone(raw['soc'])

    async def test_the_side_of_the_equator_comes_with_the_data(self):
        self.hass.config.latitude = -33.9
        self.assertEqual((await what_if_data.collect(self.start(), NOW))[0]['latitude'], -33.9)

    async def test_without_a_country_the_time_zone_of_germany_counts(self):
        config = self.hass.config
        for country, time_zone, germany in (('DE', 'Europe/Vienna', True), ('AT', 'Europe/Berlin', False),
                                            (None, 'Europe/Berlin', True), (None, 'Europe/Vienna', False),
                                            ('', 'Europe/Berlin', True)):
            config.country, config.time_zone = country, time_zone
            self.assertEqual(what_if_data.in_germany(self.hass), germany, (country, time_zone))

    async def test_without_eos_and_outside_germany(self):
        self.hass.config.country = 'AT'
        coordinator = self.start(battery_type='none')
        coordinator.app.config.eos.pv_planes.side_effect = OSError('offline')
        raw, _ = await what_if_data.collect(coordinator, NOW)
        self.assertEqual((raw['germany'], raw['selling'], raw['planes'], raw['storage'], raw['capacity_wh']),
                         (False, False, None, False, None))
        coordinator.app.config.eos.sells_at_market_price.assert_not_called()

    async def test_the_dashboard_without_sources(self):
        manager = await async_get_manager(self.hass)
        await manager.async_update({'energy_sources': []})
        raw, problems = await what_if_data.collect(self.start(), NOW)
        self.assertEqual((raw['meters'], raw['flows']['imported'], problems), ({}, [], set()))
