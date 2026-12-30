"""Energy counters of device plugins, combined over several devices, with the identity of their source."""
from dataclasses import dataclass

from ..sdk.contracts import Measurement
from ..sdk.energy_counters import COUNTER_MAX_AGE_S
from ..sdk.measurements import SITE_COUNTER_OPTIONS
from ..sdk.states import reading as sensor_reading, report_time

GRID = ('grid_import', 'grid_export')


def device_identity(driver):
    """Tells one physical device from another; kept locally, never shown or logged."""
    key = getattr(driver, 'device_key', None)
    return key if isinstance(key, str) and key else driver.info.identifier


def counter_source(driver, key):
    source = getattr(driver, 'counter_source', None)
    return source(key) if callable(source) else device_identity(driver)


def counter_measurement(states, entity, now):
    """The counter (kWh) a sensor shows with its report time, or None."""
    value, stamp = sensor_reading(states, entity, now, 'energy'), report_time(states, entity)
    return Measurement(value, stamp) if value is not None and stamp is not None else None


def summed_counters(groups, now):
    """{name: Measurement} from {name: [Measurement or None per device]}.

    A sum needs every device, as a missing one would look like a counter running backwards. It is as
    old as its oldest part, except for idle devices: a sensor that reports only on change says nothing
    while its storage rests, and must not hold back the sum of the others."""
    result = {}
    for name, items in groups.items():
        if items and all(item is not None for item in items):
            stamps = [item.sample for item in items]
            active = [stamp for stamp in stamps if (now - stamp).total_seconds() < COUNTER_MAX_AGE_S]
            result[name] = Measurement(sum(item.value for item in items), min(active) if active else max(stamps))
    return result


def plugin_counters(driver, reading):
    """{name: (source, Measurement or None)} of everything the plugin declares."""
    declared = getattr(driver, 'counter_keys', ())
    if not isinstance(declared, tuple):
        return {}
    return {name: (counter_source(driver, name), reading.counters.get(name)) for name in declared}


def fleet_counters(boxes, states, now):
    """The charged energy of all wallboxes together, only if every one of them counts.

    ``boxes`` are (driver, reading, counter sensor of the vehicle or empty); the sensor wins."""
    parts = [('sensor:' + entity, counter_measurement(states, entity, now)) if entity
             else plugin_counters(driver, reading).get('car') for driver, reading, entity in boxes]
    if not parts or None in parts:
        return {}
    total = summed_counters({'car': [item for _, item in parts]}, now)
    return {'car': ('+'.join(source for source, _ in parts), total.get('car'))}


def counter_values(counters):
    """{name: kWh or None} of ``plugin_counters``, for the entities."""
    return {name: item.value if item is not None else None for name, (_, item) in counters.items()}


@dataclass(frozen=True)
class OwnCounter:
    """A counter a plugin reads: the Energiezentrale shows it as a sensor of its own (``CounterSensor``)."""
    name: str
    device: str | None = None  # The storage or PV inverter it belongs to; None for the grid meter of the house.


def site_meters(driver, options):
    """{'solar', 'grid_import', 'grid_export', 'load': [counter sensor or OwnCounter]}, chosen as ``slice_inputs``
    does: the sensor of the house wins, and the PV of the devices needs a counter at every device. Only the user
    can name a counter for the load, as no device counts it."""
    groups, pv = getattr(driver, 'counter_drivers', None), options.get('pv_entity') or ''
    rows = {id(item): row['id'] for row, item in _listed(driver)}
    result = {}
    for name in ('solar', *GRID):
        if options.get(SITE_COUNTER_OPTIONS[name]):
            result[name] = [options[SITE_COUNTER_OPTIONS[name]]]
        elif name in _keys(driver) and not (name == 'solar' and pv and not pv.startswith('@')):
            members = groups[name] if isinstance(groups, dict) else [driver]
            sensors = getattr(driver, 'sensors', {}) if isinstance(groups, dict) else {}
            result[name] = [sensors.get(id(item), {}).get(name) or OwnCounter(name, None if name in GRID else rows[id(item)])
                            for item in members]
    if options.get(SITE_COUNTER_OPTIONS['load']):
        result['load'] = [options[SITE_COUNTER_OPTIONS['load']]]
    return result


def _keys(driver):
    found = getattr(driver, 'counter_keys', ())
    return found if isinstance(found, tuple) else ()


def _listed(driver):
    """The (row, driver) pairs of a device list; a single storage from before it is its only device."""
    devices = getattr(driver, 'devices', None)
    return devices if isinstance(devices, list) else [({'id': 'primary', 'kind': 'battery', 'name': ''}, driver)]


def site_values(driver, reading):
    """What the plugins count themselves, for the entities: ``site`` the grid meter, ``devices`` the
    counters of every storage and PV inverter by its id. Sensors the user entered are not repeated."""
    counted = getattr(driver, 'plugin_counters', None)
    if not isinstance(counted, dict):
        counted = {'primary': counter_values(plugin_counters(driver, reading))}
    return {'site': {name: value for values in counted.values() for name, value in values.items() if name in GRID},
            'devices': {identity: {name: value for name, value in values.items() if name not in GRID}
                        for identity, values in counted.items()}}


def declared_counters(app):
    """What the configured plugins count, known before the first read: the grid counters, the
    counters of the devices as (row, name) and the vehicles whose wallbox counts (None for the
    vehicle of a single wallbox)."""
    fleet = getattr(app, 'controllers', None)
    fleet = fleet if isinstance(fleet, list) else []
    battery = app.battery_driver if fleet else app.config.battery
    boxes = [(identity, getattr(child.config, 'wallbox', None)) for identity, child, _ in fleet] or [(None, app.config.wallbox)]
    listed = [(row, name) for row, driver in _listed(battery) for name in _keys(driver) if name != 'car']
    return (tuple(dict.fromkeys(name for _, name in listed if name in GRID)),
            tuple((row, name) for row, name in listed if name not in GRID),
            tuple(identity for identity, driver in boxes if 'car' in _keys(driver)))
