"""Counters of the devices as sensors: off by default, on the device they belong to, never falling back."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

from custom_components.eos_energiezentrale import sensor
from custom_components.eos_energiezentrale.bridge.devices import vehicle_identifier
from custom_components.eos_energiezentrale.energy.measurements.plugin_counters import declared_counters
from custom_components.eos_energiezentrale.entity import OWN_NAMES
from custom_components.eos_energiezentrale.const import DOMAIN
from helpers.common import ROOT
from helpers.homeassistant import HomeAssistantCase


def plugin(*keys):
    return SimpleNamespace(counter_keys=keys)


class CounterEntities(HomeAssistantCase):
    def site(self, battery=(), wallbox=()):
        coordinator, app = self.controller()
        app.controllers = []
        app.battery_driver = plugin(*battery)
        app.config.battery, app.config.wallbox = plugin(*battery), plugin(*wallbox)
        return coordinator, app

    async def counters(self):
        added = []
        await sensor.async_setup_entry(self.hass, self.entry, lambda entities, config_subentry_id=None: added.extend(entities))
        return {entity.unique_id.removeprefix(self.entry.entry_id + '_'): entity
                for entity in added if isinstance(entity, sensor.CounterSensor)}

    async def test_only_counters_a_plugin_offers_become_sensors_and_they_are_off_by_default(self):
        self.site()
        self.assertEqual(await self.counters(), {})
        coordinator, _ = self.site(('grid_import', 'grid_export'), ('car',))
        found = await self.counters()
        self.assertEqual(set(found), {'counter_grid_import', 'counter_grid_export', 'counter_car'})
        for entity in found.values():
            self.assertFalse(entity.entity_registry_enabled_default)
            self.assertEqual((entity.native_unit_of_measurement, entity.device_class, entity.state_class),
                             ('kWh', SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING))
        coordinator.data = {'device_counters': {'site': {'grid_import': 8453.923439999999, 'grid_export': None}, 'vehicles': {'': 6863.203}}}
        self.assertEqual([found[key].native_value for key in ('counter_grid_import', 'counter_grid_export', 'counter_car')],
                         [8453.923, None, 6863.203])
        self.assertEqual(found['counter_car'].device_info['identifiers'], {(DOMAIN, vehicle_identifier(self.entry.entry_id))})
        self.assertEqual(found['counter_grid_import'].device_info['identifiers'], {(DOMAIN, self.entry.entry_id)})

    async def test_the_last_reading_stays_while_the_device_is_away_and_over_a_restart(self):
        coordinator, _ = self.site(wallbox=('car',))
        entity = (await self.counters())['counter_car']
        coordinator.data = {'device_counters': {'vehicles': {'': 100.5}}}
        self.assertEqual(entity.native_value, 100.5)
        for data in ({'device_counters': {'vehicles': {'': None}}}, {'device_counters': {}}, {}, None):
            coordinator.data = data
            self.assertEqual(entity.native_value, 100.5)
        # After a restart the wallbox may still be unplugged.
        for saved, expected in ((SimpleNamespace(native_value=100.5), 100.5), (SimpleNamespace(native_value=None), None), (None, None)):
            entity = (await self.counters())['counter_car']
            entity.hass = self.hass
            with patch.object(entity, 'async_get_last_sensor_data', AsyncMock(return_value=saved)):
                await entity.async_added_to_hass()
            self.assertEqual(entity.native_value, expected)
        coordinator.data = {'device_counters': {'vehicles': {'': 101}}}
        self.assertEqual(entity.native_value, 101)

    async def test_every_wallbox_of_a_fleet_has_its_own_counter(self):
        coordinator, app = self.site()
        app.controllers = [(name, SimpleNamespace(config=SimpleNamespace(wallbox=plugin(*keys), options={'vehicle_name': name})), None)
                           for name, keys in (('first', ('car',)), ('second', ()), ('third', ('car',)))]
        self.assertEqual(declared_counters(app), ((), (), ('first', 'third')))
        found = await self.counters()
        self.assertEqual(set(found), {'vehicle_first_counter_car', 'vehicle_third_counter_car'})
        coordinator.data = {'device_counters': {'vehicles': {'first': 10, 'second': None, 'third': 30}}}
        self.assertEqual([entity.native_value for entity in found.values()], [10, 30])

    async def test_every_storage_and_every_inverter_has_its_own_counter(self):
        coordinator, app = self.site()
        storages = [{'id': name, 'name': name.title(), 'kind': 'battery', 'plugin': 'generic'} for name in ('keller', 'garage')]
        app.config.options = {**app.config.options, 'devices': json.dumps(storages)}
        app.config.battery = SimpleNamespace(devices=[
            *((row, plugin('battery_charge')) for row in storages),
            *(({'id': name, 'name': name.title(), 'kind': 'inverter'}, plugin('solar')) for name in ('west', 'ost'))])
        found = await self.counters()
        self.assertEqual(set(found), {'storage_keller_counter_battery_charge', 'storage_garage_counter_battery_charge',
                                      'inverter_west_counter_solar', 'inverter_ost_counter_solar'})
        coordinator.data = {'device_counters': {'site': {}, 'devices': {
            'keller': {'battery_charge': 1}, 'garage': {'battery_charge': 2}, 'west': {'solar': 3}, 'ost': {'solar': None}}}}
        self.assertEqual({key: entity.native_value for key, entity in found.items()}, {
            'storage_keller_counter_battery_charge': 1, 'storage_garage_counter_battery_charge': 2,
            'inverter_west_counter_solar': 3, 'inverter_ost_counter_solar': None})
        self.assertEqual(found['storage_garage_counter_battery_charge'].device_info['identifiers'],
                         {(DOMAIN, f'{self.entry.entry_id}_storage_garage')})
        west = found['inverter_west_counter_solar']
        self.assertEqual((west.translation_key, west.translation_placeholders), ('counter_solar_device', {'device': 'West'}))

    def test_every_counter_has_a_name_in_every_language(self):
        keys = {f'counter_{name}' for name in ('solar', 'grid_import', 'grid_export', 'battery_charge', 'battery_discharge', 'heat', 'car')}
        keys.add('counter_solar_device')
        keys |= {'own_' + key for key in keys & OWN_NAMES}
        for language in ('de', 'en', 'es'):
            path = ROOT / 'custom_components' / DOMAIN / 'translations' / f'{language}.json'
            names = json.loads(path.read_text(encoding='utf-8'))['entity']['sensor']
            self.assertTrue(all(names[key]['name'] for key in keys))
