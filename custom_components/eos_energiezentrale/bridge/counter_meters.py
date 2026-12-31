"""Energy counters of the site as sensors EOS can read, for the EOS setup.

A counter a device plugin reads has a sensor of the Energiezentrale, which is off by default. The setup names
it to EOS like a sensor the user entered, and turns it on once EOS has it. One the user turned off stays off.
Where the site has no counter, the energy the Energiezentrale computes from the power takes its place.
"""
import re

from homeassistant.helpers import entity_registry as er, issue_registry as ir

from ..const import DOMAIN
from ..energy.eos.setup import COMPUTED, ENTERED, OWN
from ..energy.measurements.plugin_counters import GRID, OwnCounter
from ..energy.measurements.scopes import GRID_METER
from ..energy.measurements.slices import EnergyTotals

ISSUE = 'energy_sources_changed'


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
    """Turn off the earlier editions of a sensor. True if one of them was in use: the new one then is as well,
    and a repair issue asks to name it to EOS, which only the setup may change."""
    used = [row for old, row in editions(hass, entry, key).items() if old < number and row.disabled_by is None]
    for row in used:
        er.async_get(hass).async_update_entity(row.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
    if used:
        ir.async_create_issue(hass, DOMAIN, ISSUE, is_fixable=False, is_persistent=True, severity=ir.IssueSeverity.WARNING,
                              translation_key=ISSUE)
    return bool(used)


def own_sensor(hass, entry, *keys):
    """The entity id of the first own sensor there is, or None before it exists or if the user turned it off."""
    if hass is None:
        return None
    registry = er.async_get(hass)
    for key in keys:
        entity_id = registry.async_get_entity_id('sensor', DOMAIN, f'{entry.entry_id}_{key}')
        found = registry.async_get(entity_id) if entity_id else None
        if found is not None:
            return entity_id if found.disabled_by in (None, er.RegistryEntryDisabler.INTEGRATION) else None
    return None


def counter_keys(counter):
    """The keys the sensor of a device counter may have: its device is a storage or a PV inverter."""
    return [f'{kind}_{counter.device}_counter_{counter.name}' for kind in ('storage', 'inverter')]


def current_sensor(hass, entry, key, number):
    """The running edition of an own sensor, unless the user turned it or an earlier one off."""
    if number > 1 and any(row.disabled_by is er.RegistryEntryDisabler.USER for row in editions(hass, entry, key).values()):
        return None
    return own_sensor(hass, entry, edition_key(key, number))


def counts(item, values):
    """Whether an own counter has a value (``device_counters`` of the snapshot): a device may not implement one its
    plugin can read. True while nothing was read yet."""
    if not values:
        return True
    found = values.get('site') if item.device is None else (values.get('devices') or {}).get(item.device)
    return (found or {}).get(item.name) is not None


def meter_entities(hass, entry, meters, computed=(), edition=lambda name: 1, values=None):
    """{name: {entity id: kind}} for ``EOSSetup.meters``: the counters of ``site_meters``, where an energy needs
    all of its counters, else the total the Energiezentrale computes (``computed`` names those it measures).
    A counter of a device without a value (``values``, see ``counts``) is none.
    ``edition`` gives the running edition of a total; 'former' names the earlier ones, which EOS may still have."""
    result = {}
    for name, items in meters.items():
        found = {}
        for item in items:
            own = isinstance(item, OwnCounter)
            if own and not counts(item, values):
                entity_id = None
            elif own and item.device is None:
                entity_id = current_sensor(hass, entry, f'counter_{item.name}', edition(GRID_METER))
            else:
                entity_id = own_sensor(hass, entry, *counter_keys(item)) if own else item
            if entity_id is None:
                break
            found[entity_id] = OWN if own else ENTERED
        else:
            result[name] = found
    for name in computed:
        entity_id = current_sensor(hass, entry, f'computed_{name}', edition(name)) if name not in result else None
        if entity_id is not None:
            result[name] = {entity_id: COMPUTED}
    former = {row.entity_id: COMPUTED for name in EnergyTotals.NAMES
              for number, row in editions(hass, entry, f'computed_{name}').items() if number < edition(name)}
    return {**result, 'former': former} if former else result


def turn_on(hass, entity_ids):
    """Turn on own counter sensors EOS reads; Home Assistant then reloads the integration by itself."""
    registry = er.async_get(hass)
    for entity_id in entity_ids:
        row = registry.async_get(entity_id)
        if row is not None and row.platform == DOMAIN and row.disabled_by is er.RegistryEntryDisabler.INTEGRATION:
            registry.async_update_entity(entity_id, disabled_by=None)
