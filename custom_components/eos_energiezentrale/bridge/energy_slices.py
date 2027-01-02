"""Energy on one-minute slices, computed next to the ledger and compared with it.

The poll hands the readings of each cycle with their report times to ``EnergySlices``
(``energy/measurements/slices.py``). Final slices are summed per hour and compared with the hour
of the ledger; nothing here changes the ledger, the display or device control. Their running totals
are the computed energy sensors and the meters EOS gets (``meters``). The state is saved
every ``SAVE_INTERVAL_S`` and when the integration stops, so a restart continues the open slices.
"""
from datetime import datetime, timezone
import json
import logging
from math import ceil
from time import monotonic

from ..energy.adapters.storage import save_json
from ..energy.control.devices import device_rows
from ..energy.control.drivers import BATTERY_DRIVERS, INVERTER_DRIVERS, WALLBOX_DRIVERS
from ..energy.eos.meters import meter_keys
from ..energy.measurements.scopes import Editions, scopes
from ..energy.measurements.slices import (
    BRIDGE_S, COUNTERS, POLL_GAP_S, POWER, QUANTITIES, SLICE_S, EnergySlices, EnergyTotals, HourTotals,
)
from ..energy.sdk.values import instant
from .counter_meters import registered_editions

_LOGGER = logging.getLogger(__name__)

FILE = 'energy_slices.json'
REJECTED_FILE = 'energy_slices.rejected.json'
# A crash loses at most this much of the open slices; a regular stop loses nothing.
SAVE_INTERVAL_S = 15
# Hours of the comparison in the diagnostics.
VIEW_HOURS = 24
# Below this energy of an hour a relative deviation says nothing.
MIN_KWH = 0.05


def _ratio(value, reference):
    return round(value / reference, 4) if reference and reference >= MIN_KWH else None


def plugin_defaults(plugin):
    return {field.key: field.default for registry in (BATTERY_DRIVERS, INVERTER_DRIVERS, WALLBOX_DRIVERS)
            if plugin in registry for field in registry[plugin].configuration}


def measures_grid(plugin, parameters):
    """Whether a storage is the grid meter too, from its parameters: plugins have a switch or a sensor for it."""
    fields = plugin_defaults(plugin)
    for key in ('grid_meter_enabled', 'grid'):
        if key in fields:
            return bool(parameters.get(key, fields[key]))
    return 'grid' in getattr(BATTERY_DRIVERS.get(plugin), 'measurement_keys', ())


def site_scopes(options):
    """The fingerprints of the totals (``scopes``). A single storage from before the device list is told as the
    device it becomes when its form is saved, so that saving it is no other meter. One that measures the grid goes
    on doing so only as the grid meter of the house, which is how it is told here."""
    if options.get('devices') in (None, 'null') and options.get('battery_type', 'none') != 'none':
        try:
            rows = device_rows(options)
            rows[0] = {**rows[0], 'grid_source': measures_grid(rows[0]['plugin'], rows[0]['parameters'])}
            options = {**options, 'devices': rows}
        except (KeyError, ValueError, TypeError, IndexError, AttributeError):
            pass
    return scopes(options, plugin_defaults)


def changed_keys(changed):
    """The power readings (keys of ``POWER``) that may come from another source when these totals changed. The
    load is made of all of them but the heat pump, which only the house leaves out; PV and grid have a total of
    their own that tells."""
    changed = set(changed)
    return ({'solar'} & changed | ({'grid'} if changed & {'grid_import', 'grid_export'} else set())
            | ({'battery_charge', 'battery_discharge', 'car', 'house_total'} if 'load' in changed else set())
            | ({'heat'} if 'house' in changed else set()))


def site_options(app):
    """The options of the whole site; with several vehicles those of the controller name only its own one."""
    found = getattr(app, 'global_options', None)
    return found if isinstance(found, dict) else app.config.options


class EnergySliceService:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.recorder = None
        self.hours = None
        self.energy = None
        # Where each counter came from when it was last read ('sensor:…' or 'plugin:…').
        self.sources = {}
        # The edition of each total; a new one starts with other sources (``energy/measurements/scopes.py``).
        self.editions = Editions()
        self.registered = registered_editions(getattr(coordinator, 'hass', None), getattr(coordinator, 'entry', None))
        self.load_meter = None  # (time, kWh) of the meter the user named for the load
        self.polled = None  # time of the last poll with readings
        self.saved_at = None
        self.dirty = False
        self.summary = None

    @property
    def path(self):
        return self.coordinator.app.config.directory / FILE

    def open(self):
        """Executor only: the saved state, then the totals whose sources changed since start again."""
        if self.recorder is not None:
            return
        self.restore()
        changed = self.editions.follow(site_scopes(site_options(self.coordinator.app)), self.registered)
        if changed:
            # The slices up to the last poll hold what the former sources measured: the new meter begins after them.
            polled = self.recorder.polled
            self.energy.restart(changed, 0. if polled is None else ceil(polled / SLICE_S) * SLICE_S)
            for key in changed_keys(changed):
                self.recorder.forget_source(key)
            self.dirty = True
            _LOGGER.info('Energy totals start again as new sensors, their sources changed (energy_total_sources_changed): %s',
                         ', '.join(sorted(changed)))
            # At once: after a crash the same change would otherwise count as another one.
            self.save()

    def restore(self):
        """The saved state, or an empty one; a damaged file is set aside, not continued."""
        try:
            content = self.path.read_bytes()
        except FileNotFoundError:
            self.recorder, self.hours, self.energy = EnergySlices(), HourTotals(), EnergyTotals()
            return
        try:
            saved = json.loads(content.decode('utf-8'))
            recorder, hours, energy = EnergySlices(saved['slices']), HourTotals(saved['hours']), EnergyTotals(
                saved.get('totals'), saved.get('totals_until'), saved.get('totals_since'))
            editions = Editions(saved.get('editions'))
            self.recorder, self.hours, self.energy, self.editions = recorder, hours, energy, editions
            # Not in a state of the first version: the counters then start again.
            self.sources = dict(saved.get('sources') or {})
        except (ValueError, KeyError, TypeError, AttributeError):
            self.recorder, self.hours, self.energy, self.sources = EnergySlices(), HourTotals(), EnergyTotals(), {}
            self.path.replace(self.path.with_name(REJECTED_FILE))
            _LOGGER.warning('Energy slices: the saved state is damaged and was set aside (energy_slices_state_rejected); '
                            'the comparison starts again')
            return
        _LOGGER.info('Energy slices restored: open=%d hours=%d', len(self.recorder.slices), len(self.hours.hours))

    def save(self):
        """Executor only."""
        if self.recorder is None or not self.dirty:
            return
        save_json(self.path, {'slices': self.recorder.state(), 'hours': self.hours.state(), 'sources': self.sources,
                              'totals': self.energy.state(), 'totals_until': self.energy.until,
                              'totals_since': self.energy.since,
                              'editions': self.editions.state()})
        self.saved_at, self.dirty = monotonic(), False

    def observe(self, ledger):
        """Executor only, in the poll: take the readings of the last control cycle.

        Returns the comparison for the diagnostics; it only changes when a slice became final.
        """
        # Before the first reading: the sensors are named after the editions.
        self.open()
        inputs = getattr(self.coordinator.app, 'energy_inputs', None)
        now = instant(inputs.get('time')) if isinstance(inputs, dict) else None
        if now is None:
            return self.summary

        def timed(rows, names):
            return {name: (row[0], instant(row[1])) if row else None for name, row in rows.items() if name in names}

        sources = inputs.get('counter_sources') or {}
        for name in self.recorder.counters.keys() & sources.keys():
            if self.sources.get(name) != sources[name]:
                self.recorder.forget_counter(name)
        self.sources = dict(sources)
        reading = inputs.get('load_meter')
        if reading is None or reading == 0 and self.load_meter is not None and self.load_meter[1] > 0:
            # A meter that is briefly zero would jump by its whole reading afterwards; one that really starts again
            # soon shows more than zero.
            pass
        else:
            self.load_meter = (now, reading)
        self.polled = now
        if self.recorder.polled is not None and now.timestamp() < self.recorder.polled - POLL_GAP_S:
            # The clock was set back: the recorder drops what is open, so a total that waits for the slices after a
            # change of its sources would wait for a time that is long ahead.
            self.energy.since.clear()
        settled = self.recorder.observe(now, timed(inputs['readings'], POWER), timed(inputs['counters'], COUNTERS),
                                        inputs['expected'])
        for row in settled:
            self.hours.add(row)
            self.energy.add(row)
        self.dirty = True
        if self.saved_at is None or monotonic() - self.saved_at >= SAVE_INTERVAL_S:
            self.save()
        if settled or self.summary is None:
            self.summary = self.view(ledger, now)
        return self.summary

    def totals(self):
        """{name: kWh} of the energies measured in the last final slice, for the computed sensors."""
        return self.energy.values() if self.energy is not None else {}

    def own_keys(self):
        """{energy: key in EOS} of what this site can send."""
        options = site_options(self.coordinator.app)
        return meter_keys(self.edition, options.get('load_energy_entity') or '', bool(options.get('heat_entity')))

    def meters(self):
        """{key: (time, kWh)} for EOS. A total belongs to the end of its last slice, a few minutes ago."""
        if self.energy is None:
            return {}
        keys, totals = self.own_keys(), self.energy.values()
        result = {keys[name]: (datetime.fromtimestamp(self.energy.until[name], timezone.utc), kwh)
                  for name, kwh in totals.items() if name in keys and name in self.energy.until}
        if site_options(self.coordinator.app).get('load_energy_entity'):
            # The meter of the user counts the load, never the computed one under its key.
            result.pop(keys['load'], None)
            if self.load_meter_read():
                result[keys['load']] = self.load_meter
        return result

    def load_meter_read(self):
        """Whether the meter of the user for the load has a reading that is not older than a gap the slices join.
        One from a time that is still ahead (the clock was set back) is no reading of now either."""
        return self.load_meter is not None and 0 <= (self.polled - self.load_meter[0]).total_seconds() <= BRIDGE_S

    def measured(self):
        """The energies there is a value for at the moment."""
        found = set(self.totals())
        if site_options(self.coordinator.app).get('load_energy_entity'):
            found = found - {'load', 'house'} | ({'load', 'house'} if self.load_meter_read() else set())
        return frozenset(found)

    def edition(self, name):
        """The number of the running edition of a total or of the grid meter."""
        return self.editions.numbers().get(name) or self.registered.get(name, 1)

    def view(self, ledger, now):
        """Comparison of the last full hours without energy amounts: shares and relative deviations only."""
        current = int(now.timestamp()) // 3600 * 3600
        chosen = [hour for hour in sorted(self.hours.hours) if hour < current][-VIEW_HOURS:]
        booked = ledger.hour_totals(chosen[0], chosen[-1]) if chosen and ledger is not None else {}
        rows = []
        for hour in chosen:
            row = self.hours.hours[hour]
            entry = {'time': datetime.fromtimestamp(hour, timezone.utc).isoformat(), 'slices': row['slices'],
                     'complete': row['complete'], 'estimated': row['estimated'],
                     'fitted_share': _ratio(row['fitted_wh'] / 1000, row['total_wh'] / 1000),
                     'counter_share': {name: round(min(1., seconds / (row['slices'] * SLICE_S)), 3)
                                       for name, seconds in sorted(row['anchored_s'].items())},
                     'counter_correction': {name: _ratio(row['wh'].get(name, 0.) / 1000, row['measured_wh'].get(name, 0.) / 1000)
                                            for name in sorted(row['anchored_s'])}}
            ledger_hour = booked.get(hour)
            if ledger_hour is not None and row['complete'] == row['slices'] == 3600 // SLICE_S:
                # Only a whole hour of complete slices is the same time span as the hour of the ledger.
                entry['ledger'] = {
                    'unknown_share': _ratio(ledger_hour['unknown_kwh'], ledger_hour['kwh']),
                    'estimated_share': _ratio(ledger_hour['estimated_kwh'], ledger_hour['kwh']),
                    'total_ratio': _ratio(row['total_wh'] / 1000, ledger_hour['kwh']),
                    **{key + '_ratio': _ratio(row[key + '_wh'] / 1000, ledger_hour['consumers'].get(key, 0.))
                       for key in ('house', 'car', 'heat')}}
            rows.append(entry)
        return {'hours': rows, 'open_slices': len(self.recorder.slices),
                # Only whether a sensor or a device counts, never which one.
                'counters': {name: {**counter, 'source': self.sources.get(name, '').split(':', 1)[0] or None}
                             for name, counter in self.recorder.counter_view().items()},
                'quantities': sorted(name for name in QUANTITIES if any(name in self.hours.hours[hour]['wh'] for hour in chosen))}
