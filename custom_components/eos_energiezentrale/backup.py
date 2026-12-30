"""Backup platform: Home Assistant calls these around every backup that contains its configuration."""
from homeassistant.exceptions import HomeAssistantError

from .energy.adapters.storage_pause import STORAGE


async def async_pre_backup(hass):
    """Stop database writes, so the copied files are complete; device control goes on."""
    try:
        await hass.async_add_executor_job(STORAGE.pause)
    except TimeoutError as error:
        raise HomeAssistantError('EOS Energiezentrale could not pause its database writes') from error


async def async_post_backup(hass):
    """Write again; also called after a failed backup."""
    STORAGE.resume()
