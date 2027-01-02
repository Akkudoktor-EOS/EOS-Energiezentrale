"""Vehicle charging limits in EOS: only a confirmed write counts, a failure stays visible."""
from time import monotonic
from unittest.mock import Mock, patch

from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError
from helpers.common import DEFAULTS
from helpers.homeassistant import HomeAssistantCase

CLOCK = 'custom_components.eos_energiezentrale.bridge.eos_sync.monotonic'
ACTIVE = (2300., 1380., (0., .6, 1.), True)


class VehicleLimits(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        config = Configuration(dict(DEFAULTS), Mock(), self.directory)
        config.eos = Mock()
        config.eos.release_vehicle_goals.return_value = {}
        self.app = Controller(Mock(), config)
        self.app.vehicle_profile = ACTIVE
        self.coordinator = EnergyCoordinator(self.hass, self.entry, self.app)

    async def sync(self):
        self.coordinator.eos_sync.schedule_vehicles()
        await self.settle()

    async def test_a_failed_write_withdraws_the_confirmation_and_names_the_reason(self):
        self.app.vehicle_profile_confirmed = ACTIVE
        self.app.config.eos.set_vehicle_charging_limits.side_effect = BackendError(
            'Configured vehicle is missing in EOS', reason='resource_missing')
        await self.sync()
        self.assertIsNone(self.app.vehicle_profile_confirmed)
        self.assertEqual(self.app.errors['vehicle_limits'], 'BackendError')
        self.assertEqual(self.app.error_details['vehicle_limits']['reason'], 'resource_missing')
        # The failure is published with the next snapshot, without waiting for the poll.
        self.assertIn('vehicle_limits', self.coordinator.data['errors'])

    async def test_a_later_confirmed_write_clears_the_failure(self):
        self.app.config.eos.set_vehicle_charging_limits.side_effect = TimeoutError('EOS busy')
        await self.sync()
        self.assertIn('vehicle_limits', self.app.errors)
        self.app.config.eos.set_vehicle_charging_limits.side_effect = None
        # An unconfirmed profile is sent again after 30 s.
        with patch(CLOCK, return_value=monotonic() + 31):
            await self.sync()
        self.assertEqual(self.app.vehicle_profile_confirmed, ACTIVE)
        self.assertIsNotNone(self.app.vehicle_profile_at)
        self.assertNotIn('vehicle_limits', self.app.errors)

    async def test_with_a_kept_configuration_the_values_of_eos_are_read_and_nothing_is_written(self):
        self.app.config.options.update(eos_planning='keep', eos_vehicle_goals=True)
        eos = self.app.config.eos
        eos.vehicle_values.return_value = {'capacity_wh': 60000, 'max_charge_power_w': 11040, 'charge_rates': None}
        await self.sync()
        self.assertEqual((self.app.eos_vehicle, self.app.error_details['vehicle_limits']['reason']), (None, 'vehicle_values_missing'))
        self.assertIn('vehicle_limits', self.coordinator.data['errors'])
        eos.vehicle_values.return_value = {**eos.vehicle_values.return_value, 'charge_rates': (0., 1.)}
        with patch(CLOCK, return_value=monotonic() + 31):
            await self.sync()
        self.assertEqual(self.app.eos_vehicle['max_charge_power_w'], 11040)
        self.assertNotIn('vehicle_limits', self.app.errors)
        self.coordinator.eos_sync.schedule_battery()
        await self.settle()
        eos.set_vehicle_charging_limits.assert_not_called()
        eos.set_battery_limits.assert_not_called()

    async def test_goals_of_removed_vehicles_are_released_once_eos_answers(self):
        self.app.config.options.update(eos_planning='keep', eos_vehicle_goals=True)
        release = self.app.config.eos.release_vehicle_goals
        release.return_value = {'old': TimeoutError()}
        await self.sync()
        release.return_value = {}
        for later in (31, 61, 122):
            with patch(CLOCK, return_value=monotonic() + later):
                await self.sync()
        self.assertEqual(release.call_count, 2)
        self.assertEqual(release.call_args.args, ({self.app.config.options['vehicle_resource']},))

    async def test_without_the_charging_plan_or_in_the_default_mode_no_goal_is_cleaned_up(self):
        for options in ({'eos_planning': 'own'}, {'eos_planning': 'keep', 'eos_vehicle_goals': False}, {'eos_planning': 'external'}):
            self.app.config.options.update(options)
            await self.sync()
        self.app.config.eos.release_vehicle_goals.assert_not_called()

    async def test_an_unchanged_failing_profile_is_not_resent_at_once(self):
        self.app.config.eos.set_vehicle_charging_limits.side_effect = OSError('offline')
        await self.sync()
        await self.sync()
        self.assertEqual(self.app.config.eos.set_vehicle_charging_limits.call_count, 1)
