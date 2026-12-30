"""Energy counters of the site as sensors EOS can read, for the EOS setup.

A counter a device plugin reads has a sensor of the Energiezentrale, which is off by default. The setup names
it to EOS like a sensor the user entered, and turns it on once EOS has it. One the user turned off stays off.
Where the site has no counter, the energy the Energiezentrale computes from the power takes its place.
"""
from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN
from ..energy.eos.setup import COMPUTED, ENTERED, OWN
from ..energy.measurements.plugin_counters import OwnCounter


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
    """The keys the sensor of a counter may have: its device is a storage or a PV inverter."""
    prefixes = ('',) if counter.device is None else (f'storage_{counter.device}_', f'inverter_{counter.device}_')
    return [f'{prefix}counter_{counter.name}' for prefix in prefixes]


def meter_entities(hass, entry, meters, computed=()):
    """{name: {entity id: kind}} for ``EOSSetup.meters``: the counters of ``site_meters``, where an energy needs
    all of its counters, else the total the Energiezentrale computes (``computed`` names those it measures)."""
    result = {}
    for name, items in meters.items():
        found = {}
        for item in items:
            own = isinstance(item, OwnCounter)
            entity_id = own_sensor(hass, entry, *counter_keys(item)) if own else item
            if entity_id is None:
                break
            found[entity_id] = OWN if own else ENTERED
        else:
            result[name] = found
    for name in computed:
        entity_id = own_sensor(hass, entry, f'computed_{name}') if name not in result else None
        if entity_id is not None:
            result[name] = {entity_id: COMPUTED}
    return result


def turn_on(hass, entity_ids):
    """Turn on own counter sensors EOS reads; Home Assistant then reloads the integration by itself."""
    registry = er.async_get(hass)
    for entity_id in entity_ids:
        row = registry.async_get(entity_id)
        if row is not None and row.platform == DOMAIN and row.disabled_by is er.RegistryEntryDisabler.INTEGRATION:
            registry.async_update_entity(entity_id, disabled_by=None)
