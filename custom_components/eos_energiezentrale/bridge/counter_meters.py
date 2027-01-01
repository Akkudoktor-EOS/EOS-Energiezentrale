"""Editions of the energy total sensors: with other sources a total is another sensor with a number in its name."""
import re

from homeassistant.helpers import entity_registry as er

from ..energy.measurements.plugin_counters import GRID
from ..energy.measurements.scopes import GRID_METER
from ..energy.measurements.slices import EnergyTotals


def edition_key(key, number):
    """The key of a sensor whose sources changed ``number`` - 1 times; the first keeps its plain key."""
    return key if number == 1 else f'{key}_{number}'


def editions(hass, entry, key):
    """{number: registry entry} of every edition of an own sensor Home Assistant knows."""
    if hass is None or entry is None:
        return {}
    pattern = re.compile(re.escape(f'{entry.entry_id}_{key}') + r'(?:_(\d+))?')
    rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return {int(match[1] or 1): row for row in rows if row.domain == 'sensor' and (match := pattern.fullmatch(row.unique_id))}


def registered_editions(hass, entry):
    """{name: highest known number}, for a state that was lost."""
    keys = {**{name: [f'computed_{name}'] for name in EnergyTotals.NAMES}, GRID_METER: [f'counter_{name}' for name in GRID]}
    return {name: max((number for key in found for number in editions(hass, entry, key)), default=1) for name, found in keys.items()}


def supersede(hass, entry, key, number):
    """Turn off the earlier editions of a sensor. True if one of them was in use: the new one then is as well."""
    used = [row for old, row in editions(hass, entry, key).items() if old < number and row.disabled_by is None]
    for row in used:
        er.async_get(hass).async_update_entity(row.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
    return bool(used)
