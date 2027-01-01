"""Home Assistant backups: its backup manager pauses the database writes, control goes on."""
from datetime import timedelta
from unittest.mock import patch

from homeassistant.components.backup.manager import BackupManager
from homeassistant.exceptions import HomeAssistantError

from custom_components.eos_energiezentrale import backup
from custom_components.eos_energiezentrale.const import DOMAIN
from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.energy.adapters.storage_pause import STORAGE
from helpers.common import NOW
from helpers.homeassistant import HomeAssistantCase
from helpers.shadow import ShadowSite


class BackupTests(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.addCleanup(STORAGE.resume)
        # The manager calls the hooks of a platform only when it finds both.
        self.manager = BackupManager(self.hass, None)
        self.manager._add_platform_pre_post_handler(DOMAIN, backup)
        self.assertIn(DOMAIN, self.manager.platforms)

    def databases(self):
        return {str(path): path.read_bytes() for path in self.directory.rglob('*.sqlite3')}

    async def test_devices_are_controlled_during_a_backup_without_a_database_write(self):
        site = ShadowSite(self.directory / 'site')
        site.app.config.directory = self.directory
        coordinator = EnergyCoordinator(self.hass, self.entry, site.app)
        self.entry.runtime_data = coordinator
        await self.hass.async_add_executor_job(coordinator.accounting.open)
        site.app.set_control(battery=True, vehicle=True)
        site.settings(fast=True)
        await self.manager.async_pre_backup_actions()
        before = self.databases()
        self.assertTrue(before)
        for seconds in (0, 134):
            site.app.plan = site.plan(NOW + timedelta(seconds=seconds))
            site.tick(seconds)
        await coordinator.write_monitor.async_flush()
        self.assertTrue(site.ha.writes)
        self.assertEqual(self.databases(), before)
        await self.manager.async_post_backup_actions()
        await coordinator.write_monitor.async_flush()
        self.assertNotEqual(self.databases(), before)

    async def test_a_backup_fails_visibly_when_the_writes_cannot_be_paused(self):
        with patch.object(STORAGE, 'pause', side_effect=TimeoutError):
            with self.assertRaises(HomeAssistantError):
                await self.manager.async_pre_backup_actions()
