"""Energy counters on the pages of the devices: each storage, PV inverter and wallbox has its own."""
import json
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.sdk.energy_counters import CounterReused
from custom_components.eos_energiezentrale.flow.validation import validate_options
from helpers.common import NOW
from helpers.controller import state
from helpers.forms import browser_start, browser_view, suggested
from test_device_subentries import EOS_CONFIG, EOS_WITHOUT_VEHICLES, SubentryCase, fields, wallbox_input


def shown_counter(form):
    return suggested(next(key for key in form['data_schema'].schema if str(key) == 'energy_entity'))


def storage(name, **counters):
    return {'id': name, 'name': name, 'kind': 'battery', 'plugin': 'generic', 'grid_source': False, 'capacity_wh': 10000,
            'charge_w': 5000, 'discharge_w': 5000, 'counters': counters,
            'parameters': {'soc': f'sensor.{name}_soc', 'battery_power': f'sensor.{name}_power'}}


def inverter(name, **counters):
    return {'id': name, 'name': name, 'kind': 'inverter', 'plugin': 'generic', 'grid_source': False, 'counters': counters,
            'parameters': {'solar': f'sensor.{name}_pv', 'inverter_ac': f'sensor.{name}_ac'}}


def box(name):
    return {'power': f'sensor.{name}_w', 'plugged': f'binary_sensor.{name}_plugged', 'enable': f'input_boolean.{name}_enable',
            'current': f'input_number.{name}_current', 'phases': f'sensor.{name}_phases', 'phase_switching': False}


def sent(form, change):
    """The page as the browser holds it, after ``change``, and as the flow manager hands it on (through the schema)."""
    data = browser_start(browser_view(form))
    change(data)
    return form['data_schema'](data)


def test_the_counters_of_several_storages_and_inverters_are_added_up():
    site = DeviceSite(Mock(), [storage('a', battery_charge='sensor.a_in'), storage('b', battery_charge='sensor.b_in'),
                               inverter('west', solar='sensor.west'), inverter('ost', solar='sensor.ost')])
    assert site.counter_keys == ('battery_charge', 'solar')
    assert site.counter_source('solar') == 'sensor:sensor.west+sensor:sensor.ost'
    rows = {'sensor.a_in': state(100, 'kWh'), 'sensor.b_in': state(20000, 'Wh'), 'sensor.west': state(7, 'kWh'), 'sensor.ost': state(3, 'kWh')}
    assert {key: item.value for key, item in site.read(rows, NOW).counters.items()} == {'battery_charge': 120, 'solar': 10}
    # One of them is away: the sum is unknown, not smaller.
    rows['sensor.ost'] = state('unavailable', 'kWh')
    assert set(site.read(rows, NOW).counters) == {'battery_charge'}
    # One has no counter at all: that energy is not counted.
    assert DeviceSite(Mock(), [inverter('west', solar='sensor.west'), inverter('ost')]).counter_keys == ()


def test_a_resting_storage_does_not_hold_back_the_sum():
    site = DeviceSite(Mock(), [storage('a', battery_charge='sensor.a_in'), storage('b', battery_charge='sensor.b_in')])
    slow = NOW - timedelta(minutes=2)
    rows = {'sensor.a_in': state(100, 'kWh'), 'sensor.b_in': state(20, 'kWh', when=slow)}
    assert site.read(rows, NOW).counters['battery_charge'].sample == slow
    rows['sensor.b_in'] = state(20, 'kWh', when=NOW - timedelta(hours=3))
    assert site.read(rows, NOW).counters['battery_charge'].sample == NOW


def test_the_house_has_one_grid_counter_and_unknown_counters_are_refused():
    assert DeviceSite(Mock(), [inverter('west', grid_import='sensor.meter')]).counter_keys == ('grid_import',)
    for rows in ([inverter('west', grid_import='sensor.m1'), inverter('ost', grid_import='sensor.m2')],
                 [inverter('west', car='sensor.m1')], [{**inverter('west'), 'counters': ['sensor.m1']}]):
        with pytest.raises(ValueError):
            DeviceSite(Mock(), rows)


class DeviceCounterPages(SubentryCase):
    async def test_a_storage_has_its_counters_next_to_its_power_and_keeps_those_of_a_section_not_sent(self):
        subentry = self.add('storage', storage('keller', battery_charge='sensor.keller_in', solar='sensor.keller_pv'))
        flow = self.flow('storage', subentry)
        await flow.async_step_reconfigure()
        form = await flow.async_step_measurements()
        keys = [str(key) for key in form['data_schema'].schema]
        self.assertEqual(keys[keys.index('battery_power') + 1:][:2], ['counter_battery_charge', 'counter_battery_discharge'])
        marker = next(key for key in form['data_schema'].schema if str(key) == 'counter_battery_charge')
        self.assertEqual(suggested(marker), 'sensor.keller_in')
        inside = [str(key) for key in fields(form, 'inverter_values').schema.schema]
        self.assertEqual(inside, ['solar', 'counter_solar', 'inverter_ac', 'grid', 'counter_grid_import', 'counter_grid_export', 'grid_source'])
        page = {'soc': 'sensor.keller_soc', 'battery_power': 'sensor.keller_power'}
        # A cleared field is not sent.
        result = await flow.async_step_measurements({**page, 'counter_battery_discharge': 'sensor.keller_out'})
        self.assertEqual(result['type'], 'abort', result.get('errors'))
        self.assertEqual(json.loads(self.options()['devices'])[0]['counters'],
                         {'battery_discharge': 'sensor.keller_out', 'solar': 'sensor.keller_pv'})
        await flow.async_step_measurements({**page, 'inverter_values': {'grid_source': False}})
        self.assertNotIn('counters', json.loads(self.options()['devices'])[0])
        validate_options(self.options())

    async def test_a_section_that_is_not_sent_at_all_keeps_its_values_and_counters(self):
        """The schema completes a section that is missing: as the form shows it, not empty."""
        row = storage('keller', battery_charge='sensor.keller_in', solar='sensor.keller_pv', grid_import='sensor.meter_in')
        row['parameters']['solar'] = 'sensor.keller_pv_w'
        subentry = self.add('storage', row)
        flow = self.flow('storage', subentry)
        await flow.async_step_reconfigure()
        form = await flow.async_step_measurements()
        result = await flow.async_step_measurements(sent(form, lambda data: data.pop('inverter_values')))
        self.assertEqual(result['type'], 'abort', result.get('errors'))
        saved = json.loads(self.options()['devices'])[0]
        self.assertEqual((saved['counters'], saved['parameters']['solar']), (row['counters'], 'sensor.keller_pv_w'))

    async def test_a_counter_entered_twice_for_a_new_storage_is_refused_on_the_page_it_is_entered_on(self):
        """Further pages follow while a storage is added; they do not show the counters."""
        self.add('inverter', inverter('west', solar='sensor.west'))
        with patch('socket.create_connection'):
            flow, form = await self.through_basics('storage', 'generic')
            page = {'soc': 'sensor.soc', 'battery_power': 'sensor.power'}
            result = await flow.async_step_measurements(sent(form, lambda data: data.update(page, counter_battery_charge='sensor.west')))
            self.assertEqual((result.get('step_id'), result.get('errors')), ('measurements', {'base': 'counter_twice'}))
            marker = next(key for key in result['data_schema'].schema if str(key) == 'counter_battery_charge')
            self.assertEqual(suggested(marker), 'sensor.west')
            result = await flow.async_step_measurements(sent(result, lambda data: data.update(counter_battery_charge='sensor.keller_in')))
            self.assertNotEqual(result.get('step_id'), 'measurements', result.get('errors'))

    async def test_each_inverter_has_its_own_counter_and_a_counter_is_entered_only_once(self):
        self.add('inverter', inverter('west', solar='sensor.west'))
        flow, form = await self.through_basics('inverter', 'generic', name='Ost')
        self.assertIn('counter_solar', [str(key) for key in form['data_schema'].schema])
        page = {'solar': 'sensor.ost_pv', 'inverter_ac': 'sensor.ost_ac'}
        result = await flow.async_step_measurements({**page, 'counter_solar': 'sensor.west'})
        self.assertEqual(result['errors'], {'base': 'counter_twice'})
        self.saved('inverter', await flow.async_step_measurements({**page, 'counter_solar': 'sensor.ost'}))
        self.assertEqual([row['counters'] for row in json.loads(self.options()['devices'])], [{'solar': 'sensor.west'}, {'solar': 'sensor.ost'}])

    async def test_each_car_has_the_counter_of_its_wallbox_and_another_wallbox_drops_it(self):
        first = {'id': 'first', 'name': 'First', 'resource': 'ev1', 'wallbox_type': 'generic', 'wallbox_parameters': box('first'),
                 'capacity_wh': 50000, 'charging_efficiency': 0.9, 'max_current_a': 16, 'max_phases': 3, 'soc_scale': 'percent',
                 'energy_entity': 'sensor.first_total'}
        self.add('vehicle', first)
        params = box('second')
        second = self.add('vehicle', {**first, 'id': 'second', 'name': 'Second', 'resource': 'ev2', 'wallbox_parameters': params, 'energy_entity': ''})
        flow = self.flow('vehicle', second)
        await flow.async_step_reconfigure()
        with patch(EOS_CONFIG, return_value=EOS_WITHOUT_VEHICLES):
            form = await flow.async_step_control()
            keys = [str(key) for key in form['data_schema'].schema]
            self.assertEqual(keys[keys.index('power') + 1], 'energy_entity')
            page = wallbox_input(params, max_current_a=16, max_phases='3')
            result = await flow.async_step_control({**page, 'energy_entity': 'sensor.first_total'})
            self.assertEqual(result['errors'], {'base': 'counter_twice'})
            result = await flow.async_step_control({**page, 'energy_entity': 'sensor.second_total'})
            self.assertEqual(result['type'], 'abort', result.get('errors'))
            self.assertEqual([row['energy_entity'] for row in json.loads(self.options()['vehicles'])], ['sensor.first_total', 'sensor.second_total'])
            await flow.wallbox_chosen('nrgkick')
        self.assertNotIn('energy_entity', flow.data)

    async def test_a_counter_entered_or_cleared_while_eos_does_not_answer_is_shown_again_as_it_was(self):
        params = box('car')
        car = self.add('vehicle', {
            'id': 'car', 'name': 'Car', 'resource': 'ev1', 'wallbox_type': 'generic', 'wallbox_parameters': params,
            'capacity_wh': 50000, 'charging_efficiency': 0.9, 'max_current_a': 16, 'max_phases': 3, 'soc_scale': 'percent',
            'energy_entity': 'sensor.old_total'})
        page = wallbox_input(params, max_current_a=16, max_phases='3')
        for sent, shown in (({'energy_entity': 'sensor.new_total'}, 'sensor.new_total'), ({}, None)):
            with self.subTest(sent=sent):
                flow = self.flow('vehicle', car)
                await flow.async_step_reconfigure()
                with patch.object(flow, 'resources', new=AsyncMock(side_effect=[['ev1'], None, ['ev1']])):
                    self.assertEqual(shown_counter(await flow.async_step_control()), 'sensor.old_total')
                    self.assertEqual((await flow.async_step_control({**page, **sent}))['step_id'], 'control_unreadable')
                    self.assertEqual(shown_counter(await flow.async_step_control_retry()), shown)

    async def test_the_same_counter_for_the_house_and_a_device_is_refused(self):
        self.add('inverter', inverter('west', solar='sensor.pv_total'))
        with self.assertRaises(CounterReused):
            validate_options({**self.options(), 'pv_energy_entity': 'sensor.pv_total'})
