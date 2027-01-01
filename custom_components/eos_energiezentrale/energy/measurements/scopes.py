"""What an energy total of the site is made of, as a fingerprint.

EOS learns from the past of a meter. A total that gains a PV inverter or a wallbox is another meter: under
the same name EOS would mix two different things. ``scopes`` tells the two apart from the configuration.
Addresses and credentials are left out, as a device that moved in the network still measures the same.
"""
import hashlib
import json
import re

SENSOR = re.compile(r'(sensor|binary_sensor|number|input_number)\.[a-z0-9_]+')
# Parameters of a device that say nothing about which energy it measures.
IGNORED = re.compile(r'soc|mode|state|status|temp|volt|price|energy|counter|backup')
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
        elif isinstance(value, str) and SENSOR.fullmatch(value):
            found = value
        elif value != defaults.get(key) and ('unit_id' in key or 'invert' in key or key.endswith('_sign')
                                             or 'pv' in key and key.endswith('_enabled')):
            found = str(float(value)) if type(value) in (int, float) else str(value)
        else:
            continue
        if found:
            result[key] = found
    return result


def _devices(options, defaults):
    rows = [row for row in _decoded(options.get('devices'), []) if isinstance(row, dict)]
    if not rows and options.get('battery_type', 'none') != 'none':
        rows = [{'id': 'primary', 'kind': 'battery', 'plugin': options['battery_type'], 'grid_source': True,
                 'parameters': options.get('battery_parameters')}]
    return [(str(row.get('id')), row.get('kind') == 'battery', bool(row.get('grid_source')),
             [str(row.get('id')), row.get('plugin'), _measured(row.get('parameters'), defaults(row.get('plugin')))]) for row in rows]


def _cars(options, defaults):
    rows = [row for row in _decoded(options.get('vehicles'), []) if isinstance(row, dict)]
    if not rows and options.get('wallbox_type', 'none') != 'none':
        rows = [{'id': '', **{key: options.get(key) for key in ('wallbox_type', 'wallbox_parameters')}}]
    return sorted([str(row.get('id')), str(row.get('wallbox_type')),
                    _measured(row.get('wallbox_parameters'), defaults(row.get('wallbox_type')))] for row in rows
                  if row.get('wallbox_type', 'none') != 'none')


def scopes(options, defaults=lambda plugin: {}):
    """{name of a total of ``EnergyTotals`` or ``GRID_METER``: fingerprint of its sources}.

    ``defaults`` gives the default parameters of a plugin. There is no ``GRID_METER`` while no device at the grid
    can show a counter: naming where to read it is then the first meter, not another one."""
    devices = sorted(_devices(options, defaults), key=lambda row: row[0])
    pv, grid = options.get('pv_entity') or '', options.get('grid_entity') or ''
    meter = [row for _, _, source, row in devices if source]
    own = [row[2].pop(COUNTER_ONLY[row[1]], None) if row[1] in COUNTER_ONLY else None for _, _, _, row in devices]
    counting = any(source and (row[1] not in COUNTER_ONLY or named) for (_, _, source, row), named in zip(devices, own))
    solar = pv if pv and not pv.startswith('@') else [row for _, _, _, row in devices]
    grid = [grid, options.get('grid_power_sign')] if grid and not grid.startswith('@') else meter
    load = [solar, grid, [row for _, battery, _, row in devices if battery], _cars(options, defaults)]
    parts = {'solar': solar, 'grid_import': grid, 'grid_export': grid, 'load': load,
             'house': [*load, options.get('heat_entity') or ''],
             **({GRID_METER: [meter, *filter(None, own)] if any(own) else meter} if counting else {})}
    return {name: hashlib.sha256(json.dumps(part, sort_keys=True).encode()).hexdigest()[:16] for name, part in parts.items()}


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

        ``registered`` ({name: number}) are the editions Home Assistant knows, for a state that was lost."""
        changed = [name for name, value in found.items() if name in self.rows and self.rows[name][0] != value]
        for name, value in found.items():
            number = self.rows[name][1] if name in self.rows else registered.get(name, 1)
            self.rows[name] = (value, max(number, registered.get(name, 1)) + (name in changed))
        for name in self.rows.keys() - found.keys():
            # Gone for now; what comes back is another one.
            self.rows[name] = ('', self.rows[name][1])
        return changed

    def numbers(self):
        return {name: number for name, (_, number) in self.rows.items()}

    def state(self):
        return {name: list(row) for name, row in self.rows.items()}
