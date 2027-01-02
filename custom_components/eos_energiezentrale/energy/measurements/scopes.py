"""What an energy total of the site is made of, as a fingerprint.

EOS learns from the past of a meter. A total that gains a PV inverter or a wallbox is another meter: under
the same name EOS would mix two different things. ``scopes`` tells the two apart from the configuration.
Addresses and credentials are left out, as a device that moved in the network still measures the same. So are
the entities a device is controlled with, the names the devices have in the configuration, and what a form fills
in by itself.
"""
import hashlib
import json
import re

# What measures: a number or a switch is what a device is controlled with.
SENSOR = re.compile(r'sensor\.[a-z0-9_]+')
# Fingerprints made in another way say nothing about a change: they are taken over as they come.
SCHEME = '3:'
# Parameters of a device that say nothing about which energy it measures, also where a sensor is named: states,
# what a device is set to, and what it reports back about that.
IGNORED = re.compile(r'soc|mode|state|status|temp|volt|price|energy|counter|backup|phase|current|limit|target|setpoint'
                     r'|firmware|plug|setting|release')
# The grid meter of a device, for the counters it shows itself.
GRID_METER = 'grid_meter'
# Where a plugin reads only the counters of that meter: the power, and so every total, stays the same without it.
COUNTER_ONLY = {'victron_modbus': 'grid_meter_unit_id'}


def _decoded(value, default):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return default
    return value if isinstance(value, type(default)) else default


def _measured(parameters, defaults):
    """The parameters that name a source: sensors, bus addresses, signs, further devices and which PV a device
    reads. A stored default says the same as a missing one, as saving a form fills it in."""
    result = {}
    for key, value in sorted(_decoded(parameters, {}).items()):
        if key == 'additional_inverters':
            found = {str(name): _measured(row, defaults) for name, row in _decoded(value, {}).items()}
        elif IGNORED.search(key):
            continue
        elif isinstance(value, dict):
            found = _measured(value, {})
        elif value == defaults.get(key):
            continue
        elif isinstance(value, str) and SENSOR.fullmatch(value):
            found = value
        elif 'unit_id' in key or 'invert' in key or key.endswith('_sign') or 'pv' in key and key.endswith('_enabled'):
            found = str(float(value)) if type(value) in (int, float) else str(value)
        else:
            continue
        if found:
            result[key] = found
    return result


def _devices(options, defaults):
    rows = [row for row in _decoded(options.get('devices'), []) if isinstance(row, dict)]
    # Only without a device list: an empty list is a site without storage, whatever the default plugin says.
    if options.get('devices') in (None, 'null') and options.get('battery_type', 'none') != 'none':
        rows = [{'id': 'primary', 'kind': 'battery', 'plugin': options['battery_type'], 'grid_source': True,
                 'parameters': options.get('battery_parameters')}]
    found = [(row.get('kind') == 'battery', bool(row.get('grid_source')),
              [row.get('plugin'), _measured(row.get('parameters'), defaults(row.get('plugin')))]) for row in rows]
    return sorted(found, key=lambda row: json.dumps(row, sort_keys=True))


def _cars(options, defaults):
    rows = [row for row in _decoded(options.get('vehicles'), []) if isinstance(row, dict)]
    if not rows and options.get('wallbox_type', 'none') != 'none':
        rows = [{'id': '', **{key: options.get(key) for key in ('wallbox_type', 'wallbox_parameters')}}]
    # A row of an old list without its type is read as the wallbox that was the only one then (``fleet.vehicle_options``).
    rows = [{**row, 'wallbox_type': row.get('wallbox_type', 'nrgkick')} for row in rows]
    found = [[str(row['wallbox_type']), _measured(row.get('wallbox_parameters'), defaults(row['wallbox_type']))]
             for row in rows if row['wallbox_type'] != 'none']
    return sorted(found, key=lambda row: json.dumps(row, sort_keys=True))


def scopes(options, defaults=lambda plugin: {}):
    """{name of a total of ``EnergyTotals`` or ``GRID_METER``: fingerprint of its sources}.

    ``defaults`` gives the default parameters of a plugin. A total that does not exist has no fingerprint, so its
    first appearance is the first meter and not another one: no 'house' without the power of the heat pump, and no
    ``GRID_METER`` while no device at the grid can show a counter."""
    devices = _devices(options, defaults)
    pv, grid, heat = options.get('pv_entity') or '', options.get('grid_entity') or '', options.get('heat_entity') or ''
    meter = [row for _, source, row in devices if source]
    own = [row[1].pop(COUNTER_ONLY[row[0]], None) if row[0] in COUNTER_ONLY else None for _, _, row in devices]
    counting = any(source and (row[0] not in COUNTER_ONLY or named) for (_, source, row), named in zip(devices, own))
    solar = pv if pv and not pv.startswith('@') else [row for _, _, row in devices]
    grid = [grid, options.get('grid_power_sign')] if grid and not grid.startswith('@') else meter
    load = [solar, grid, [row for battery, _, row in devices if battery], _cars(options, defaults)]
    parts = {'solar': solar, 'grid_import': grid, 'grid_export': grid, 'load': load,
             **({'house': [*load, heat]} if heat else {}),
             **({GRID_METER: [meter, *filter(None, own)] if any(own) else meter} if counting else {})}
    return {name: SCHEME + hashlib.sha256(json.dumps(part, sort_keys=True).encode()).hexdigest()[:16]
            for name, part in parts.items()}


class Editions:
    """Which edition of each total runs: a new one starts whenever its sources change."""

    def __init__(self, state=None):
        self.rows = {}
        for name, row in ({} if state is None else state).items():
            fingerprint, number = row
            if not isinstance(fingerprint, str) or type(number) is not int or number < 1:
                raise ValueError('Invalid energy total editions')
            self.rows[name] = (fingerprint, number)

    def follow(self, found, registered):
        """Take the fingerprints of the running configuration; returns the names whose sources changed.

        ``registered`` ({name: number}) are the editions Home Assistant knows, for a state that was lost. A total
        that is gone for now keeps its row: the same sources continue it later, other ones are another meter."""
        changed = [name for name, value in found.items()
                   if name in self.rows and self.rows[name][0].startswith(SCHEME) and self.rows[name][0] != value]
        for name, value in found.items():
            number = self.rows[name][1] if name in self.rows else registered.get(name, 1)
            self.rows[name] = (value, max(number, registered.get(name, 1)) + (name in changed))
        return changed

    def numbers(self):
        return {name: number for name, (_, number) in self.rows.items()}

    def state(self):
        return {name: list(row) for name, row in self.rows.items()}
