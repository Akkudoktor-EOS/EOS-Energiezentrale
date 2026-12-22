"""Energy counters of device plugins, combined over several devices, with the identity of their source."""
from ..sdk.contracts import Measurement


def device_identity(driver):
    """Tells one physical device from another; kept locally, never shown or logged."""
    key = getattr(driver, 'device_key', None)
    return key if isinstance(key, str) and key else driver.info.identifier


def counter_source(driver, key):
    source = getattr(driver, 'counter_source', None)
    return source(key) if callable(source) else device_identity(driver)


def summed_counters(groups):
    """{name: Measurement} from {name: readings}; a sum needs every device, as a missing one would
    look like a counter running backwards. It is as old as its oldest part."""
    result = {}
    for name, readings in groups.items():
        items = [reading.counters.get(name) if reading is not None else None for reading in readings]
        if items and all(item is not None for item in items):
            result[name] = Measurement(sum(item.value for item in items), min(item.sample for item in items))
    return result


def plugin_counters(driver, reading):
    """{name: (source, Measurement or None)} of everything the plugin declares."""
    declared = getattr(driver, 'counter_keys', ())
    if not isinstance(declared, tuple):
        return {}
    return {name: (counter_source(driver, name), reading.counters.get(name)) for name in declared}


def fleet_counters(boxes):
    """The charged energy of all wallboxes together, only if every one of them counts."""
    if not boxes or not all('car' in plugin_counters(driver, reading) for driver, reading in boxes):
        return {}
    total = summed_counters({'car': [reading for _, reading in boxes]})
    return {'car': ('+'.join(counter_source(driver, 'car') for driver, _ in boxes), total.get('car'))}
