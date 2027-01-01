"""What the device flows really store, and that a total then stays the same meter."""
import json
from unittest.mock import patch

from custom_components.eos_energiezentrale.bridge.energy_slices import site_scopes
from helpers.forms import browser_start, browser_view
from integration.test_device_subentries import SubentryCase


def names(before, after):
    return sorted(name for name in before if before[name] != after.get(name))


class EditionsAfterFlows(SubentryCase):
    def scopes(self):
        return site_scopes(self.options())

    async def test_the_default_storage_saved_with_one_counter_added_stays_the_same_meter(self):
        """const.DEFAULTS: battery_type 'fronius', battery_parameters '{}'. The user opens the page of the
        measurements, enters a counter for the charged energy and saves; nothing else is touched."""
        self.hass.config_entries.async_update_entry(self.entry, data={
            **self.entry.data, 'pv_entity': 'sensor.pv', 'grid_entity': 'sensor.grid', 'wallbox_type': 'none'})
        legacy = self.add('storage', {'id': 'primary', 'name': '', 'legacy': {
            'battery_type': 'fronius', 'battery_parameters': '{}'}}, 'Fronius')
        before = self.scopes()
        flow = self.flow('storage', legacy)
        await flow.async_step_reconfigure()
        form = await flow.async_step_measurements()
        sent = browser_start(browser_view(form))
        sent['counter_battery_charge'] = 'sensor.charged_total'
        with patch('socket.create_connection'):
            result = await flow.async_step_measurements(sent)
        self.assertEqual(result.get('reason'), 'reconfigure_successful', result)
        row = json.loads(self.options()['devices'])[0]
        self.assertEqual(row['counters'], {'battery_charge': 'sensor.charged_total'})
        self.assertEqual(names(before, self.scopes()), [])

    async def test_entering_what_a_wallbox_is_controlled_with_leaves_the_load_the_same_meter(self):
        """A wallbox is first only shown (power and plug sensor); later the user enters the entities it is
        controlled with. Its power sensor, the only thing a total is made of, stays the same."""
        from integration.test_device_subentries import EOS_CONFIG, wallbox_input
        from helpers.plugins import generic_wallbox
        params, _ = generic_wallbox()
        shown = {key: params[key] for key in ('power', 'plugged')}
        self.hass.config_entries.async_update_entry(self.entry, data={
            **self.entry.data, 'pv_entity': 'sensor.pv', 'grid_entity': 'sensor.grid', 'battery_type': 'none'})
        with patch(EOS_CONFIG, return_value={'devices': {'electric_vehicles': {'ev1': {}}}}):
            flow = self.flow('vehicle')
            await flow.async_step_user({'name': 'Auto', 'capacity_kwh': 60})
            await flow.async_step_measurements({'soc_scale': 'percent'})
            await flow.async_step_wallbox({'wallbox_type': 'generic'})
            car = self.saved('vehicle', await flow.async_step_control(wallbox_input(shown, max_current_a=16, max_phases='3')))
            before = self.scopes()
            flow = self.flow('vehicle', car)
            await flow.async_step_reconfigure()
            result = await flow.async_step_control(wallbox_input(params, max_current_a=16, max_phases='3'))
        self.assertEqual(result.get('reason'), 'reconfigure_successful', result)
        stored = json.loads(self.options()['vehicles'])[0]['wallbox_parameters']
        self.assertEqual((stored['power'], stored['current']), (params['power'], params['current']))
        self.assertEqual(names(before, self.scopes()), [])
