"""Energy counters (kWh) on the pages of the devices, next to the power sensors they belong to.

A storage counts charging and discharging, a PV inverter its PV energy, a wallbox what it charged; each
device has its own, so several storages, inverters or cars are never mixed. The device row keeps them in
``counters`` (the vehicle in ``energy_entity``); an empty field leaves the counter to the plugin.
"""
import probatio as vol
from homeassistant.helpers import selector

from .plugin_forms import ADVANCED, OptionalEntitySelector

PREFIX = 'counter_'
BATTERY = ('battery_charge', 'battery_discharge')
GRID = ('grid_import', 'grid_export')
# The power fields a counter is shown after.
ANCHORS = {'solar': ('solar',), 'grid': ('grid',),
           'battery': ('charge_power', 'discharge_power', 'battery_power', 'battery_power_sign'), 'car': ('power',)}


def energy_picker():
    return OptionalEntitySelector(selector.EntitySelectorConfig(domain=['sensor'], device_class='energy'))


def device_counters(factory, shown):
    """(names on the page, names in the section of the storage's own inverter) for a storage or PV inverter."""
    if factory.info.kind != 'battery':
        return ('solar', *GRID), ()
    if any(field.key == 'solar' for field in shown):
        return (*BATTERY, 'solar'), GRID
    return BATTERY, ('solar', *GRID)


def with_counters(fields, names, stored):
    """``fields`` with a picker for each counter behind the power it belongs to."""
    for group, members in (('battery', BATTERY), ('solar', ('solar',)), ('grid', GRID)):
        added = {vol.Optional(PREFIX + name, description={'suggested_value': stored[name]} if stored.get(name) else {}):
                 energy_picker() for name in members if name in names}
        fields = inserted(fields, added, ANCHORS[group])
    return fields


def inserted(fields, added, anchors):
    """``fields`` with ``added`` behind the last of ``anchors``, else before the collapsed section."""
    keys = [str(key) for key in fields]
    places = [index + 1 for index, key in enumerate(keys) if key in anchors]
    at = max(places) if places else keys.index(ADVANCED) if ADVANCED in keys else len(keys)
    items = list(fields.items())
    return dict([*items[:at], *added.items(), *items[at:]])


def counter_input(stored, *pages):
    """The counters after a page was sent; ``pages`` are (values or None if not sent, names on it)."""
    result = dict(stored or {})
    for values, names in pages:
        if values is None:
            continue
        for name in names:
            result.pop(name, None)
            if values.get(PREFIX + name):
                result[name] = values[PREFIX + name]
    return result
