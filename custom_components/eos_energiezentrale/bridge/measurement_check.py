"""Data for the check of the house measurements: hourly means of the last days.

The recorder keeps long-term statistics of every sensor with a state class, so a check right after the setup has
a week of data. A sensor without statistics, a recorder that is not loaded or a measurement that comes from a
device plugin (no Home Assistant entity) is covered by the minute history of this integration, which holds 48
hours. Nothing here changes a setting; the result is a plain dict for the setup page, the settings and the panel.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from time import monotonic
from typing import NamedTuple

from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from ..const import DEFAULTS
from ..energy.adapters.storage import save_json
from ..energy.measurements.plausibility import Frame, Hour, battery_direction, check
from ..energy.sdk.measurements import grid_factor
from ..energy.sdk.states import MAX_POWER_SENSORS, entity_ids
from ..energy.sdk.values import instant, number

_LOGGER = logging.getLogger(__name__)

CHECK_DAYS = 7
# Overall limit of one read of the recorder; a slow database must not hold up the setup page.
CHECK_TIMEOUT_S = 10
MAX_SENSORS = 2 * MAX_POWER_SENSORS + 2
HOUR = timedelta(hours=1)
KEYS = ('solar', 'grid', 'house', 'battery')
# The live values of the minute history that carry each key (the grid and the battery sign are already normalized).
LIVE_KEYS = {'solar': 'solar', 'grid': 'grid', 'house': 'house_total_measured'}


class Sensors(NamedTuple):
    """The entities to read and what turns their sign into import / charging positive (1 or -1)."""
    solar: str = ''
    grid: str = ''
    house: str = ''
    battery: str = ''
    grid_factor: int = 1
    battery_factor: int = 1


async def read_statistics(hass, entities, start, end, *, period='hour', types=('mean',), units=None):
    """Hourly mean power in W per entity from the recorder; ``{entity: [{'start': ts, 'mean': W}, ...]}``.
    ``period``, ``types`` and ``units`` read other statistics, e.g. the energy of every hour.

    Raises ``KeyError`` when the recorder is not loaded and ``TimeoutError`` when the database is too slow."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period
    instance = get_instance(hass)
    async with asyncio.timeout(CHECK_TIMEOUT_S):
        return await instance.async_add_executor_job(
            statistics_during_period, hass, start, end, set(entities), period, units or {'power': 'W'}, set(types))


def hourly(rows, factor=1):
    """``{hour start (UTC datetime): W}`` of statistic rows; rows without a mean are left out."""
    result = {}
    for row in rows or ():
        value, stamp = number(row.get('mean')), number(row.get('start'))
        if value is not None and stamp is not None:
            result[datetime.fromtimestamp(stamp, timezone.utc)] = value * factor
    return result


def sum_series(series):
    """Sum only timestamps that occur in every constituent series."""
    if not series:
        return {}
    return {stamp: sum(rows[stamp] for rows in series)
            for stamp in set(series[0]).intersection(*series[1:])}


def history_hourly(samples):
    """Hourly means of the minute history, per key; the values are already normalized."""
    sums = {key: {} for key in KEYS}
    for sample in samples:
        stamp = instant(sample.get('time'))
        if stamp is None:
            continue
        hour = stamp.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        charge, discharge = number(sample.get('battery_charge')), number(sample.get('battery_discharge'))
        values = {key: number(sample.get(live)) for key, live in LIVE_KEYS.items()}
        values['battery'] = charge - discharge if charge is not None and discharge is not None else None
        for key, value in values.items():
            if value is not None:
                total, count = sums[key].get(hour, (0., 0))
                sums[key][hour] = (total + value, count + 1)
    return {key: {hour: total / count for hour, (total, count) in rows.items()} for key, rows in sums.items()}


def night_flags(hass, starts):
    """``{hour start: whether the sun is down the whole hour}``, from the sun helper of Home Assistant (local)."""
    events, flags = {}, {}
    for start in starts:
        day = dt_util.as_local(start).date()
        if day not in events:
            events[day] = (get_astral_event_date(hass, 'sunrise', day), get_astral_event_date(hass, 'sunset', day))
        sunrise, sunset = events[day]
        flags[start] = bool(sunrise and sunset and (start + HOUR <= sunrise or start >= sunset))
    return flags


async def async_check(hass, sensors, frame, *, history=None, now=None):
    """The check as a plain dict: the report (``status``, ``findings``, ``checks``, ``hours``, ``house``) plus
    ``source`` ('recorder', 'history', 'both' or None), ``reason`` (why nothing was checked) and ``time``.

    ``history`` is a function ``(start, end) -> samples`` of the local minute history (blocking, runs in the
    executor)."""
    now = now or datetime.now(timezone.utc)
    end = now.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=CHECK_DAYS)
    entities = {key: getattr(sensors, key) for key in KEYS if getattr(sensors, key)}
    result = {'time': now.isoformat(), 'source': None, 'reason': None}
    series, reason = {}, None
    ids = {entity for source in entities.values() for entity in entity_ids(source)}
    if ids and len(ids) <= MAX_SENSORS:
        try:
            rows = await read_statistics(hass, ids, start, end)
        except KeyError:
            reason = 'recorder_missing'
        except TimeoutError:
            reason = 'timeout'
        except Exception as error:  # noqa: BLE001 - a broken database only means: no check from it; the type is logged
            _LOGGER.warning('Measurement check: the recorder statistics could not be read (%s)', type(error).__name__)
            reason = 'recorder_failed'
        else:
            factors = {'grid': sensors.grid_factor, 'battery': sensors.battery_factor}
            series = {key: sum_series([hourly(rows.get(entity), factors.get(key, 1)) for entity in entity_ids(source)])
                      for key, source in entities.items()}
    sources = {'recorder'} if any(series.values()) else set()
    if history is not None:
        # What the recorder does not have (a device plugin has no entity; a sensor without statistics) comes from here.
        try:
            local = history_hourly(await hass.async_add_executor_job(history, start, end))
        except (OSError, ValueError, TypeError) as error:
            _LOGGER.warning('Measurement check: the local history could not be read (%s)', type(error).__name__)
            local = {}
        for key in KEYS:
            if not series.get(key) and local.get(key):
                series[key] = local[key]
                sources.add('history')
    starts = sorted({hour for rows in series.values() for hour in rows if start <= hour < end})
    if not starts:
        reason = reason or ('no_sensors' if not entities else 'no_statistics')
        return {**result, 'reason': reason, **check([], frame).to_dict()}
    nights = night_flags(hass, starts)
    hours = [Hour(hour, **{key: series.get(key, {}).get(hour) for key in KEYS}, night=nights[hour]) for hour in starts]
    report = check(hours, Frame(frame.pv_peak_w, frame.annual_kwh, frame.grid_limit_w,
                                frame.battery or any(hour.battery is not None for hour in hours)))
    return {**result, 'source': 'both' if len(sources) > 1 else next(iter(sources)), 'reason': reason, **report.to_dict()}


async def async_battery_direction(hass, soc, power, now=None):
    """1 when the sensor ``power`` counts charging as positive, -1 for discharging, None when the recorder does not
    say it clearly; never raises, the setup page then keeps the default."""
    end = (now or datetime.now(timezone.utc)).replace(minute=0, second=0, microsecond=0)
    try:
        rows = await read_statistics(hass, {soc, power}, end - timedelta(days=CHECK_DAYS), end)
        return battery_direction(hourly(rows.get(soc)), hourly(rows.get(power)))
    except KeyError:
        return None  # The recorder is not loaded.
    except Exception as error:  # noqa: BLE001 - only a suggestion depends on it; the type is logged
        _LOGGER.warning('Sign of the battery power: the recorder statistics could not be read (%s)', type(error).__name__)
        return None


# The daily check on the own history of the running integration --------------------------------------------------
CHECK_INTERVAL_S = 24 * 3600
# Without data the check tries again after this; the first minutes after the start leave the poll alone.
RETRY_S = 3600
START_DELAY_S = 120
CONFIRMED_FILE = 'measurement_check.json'


def options_frame(options, *, pv_peak_w=None, annual_kwh=None, battery=False):
    """What the options say about the installation; the nominal power of the PV system is only taken from the options
    when it was set (the preset is a scale of the display, not a statement about the plant)."""
    peak = number(options.get('pv_peak_w'))
    if pv_peak_w is None and peak and peak != DEFAULTS['pv_peak_w']:
        pv_peak_w = peak
    return Frame(pv_peak_w=pv_peak_w, annual_kwh=annual_kwh, grid_limit_w=number(options.get('grid_limit_w')), battery=battery)


def signature(findings):
    """Which clear findings were seen: the confirmation holds as long as these stay the same."""
    return '|'.join(sorted(f"{item['code']}:{','.join(item['fields'])}" for item in findings))


def clear_findings(result):
    return [item for item in (result or {}).get('findings') or () if item.get('severity') == 'warning']


class MeasurementCheck:
    """The daily check of the running integration and what the person confirmed about it.

    The result sits in the snapshot (``measurement_check``); a clear finding must be confirmed once when the control
    is switched on, but it never blocks the control."""

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.result = None
        self.task = None
        self.started = monotonic()
        self.checked = None
        self.confirmed = None

    def sensors(self):
        options = self.coordinator.app.config.options
        return Sensors(solar=options.get('pv_entity', ''), grid=options.get('grid_entity', ''),
                       house=options.get('house_entity', ''), grid_factor=grid_factor(options))

    def frame(self):
        return options_frame(self.coordinator.app.config.options)

    def due(self):
        if self.task is not None and not self.task.done():
            return False
        if self.checked is None:
            return monotonic() - self.started >= START_DELAY_S
        wait = RETRY_S if (self.result or {}).get('status') == 'no_data' else CHECK_INTERVAL_S
        return monotonic() - self.checked >= wait

    def schedule(self):
        """After each poll (event loop): start the check in the background when it is due."""
        coordinator = self.coordinator
        if coordinator.closing or not self.due():
            return
        self.task = coordinator.hass.async_create_background_task(self.run(), 'eos_energiezentrale measurement check')

    async def run(self):
        coordinator = self.coordinator
        history = getattr(getattr(coordinator.app, 'history', None), 'read_range', None)
        try:
            result = await async_check(coordinator.hass, self.sensors(), self.frame(), history=history)
        except Exception as error:  # noqa: BLE001 - a check must never disturb the control; the type is logged
            _LOGGER.warning('Measurement check failed (%s)', type(error).__name__)
            result = None
        self.checked = monotonic()
        if result is not None:
            self.result = result
            await self.load_confirmation()
            coordinator.async_set_updated_data({**(coordinator.data or {})})

    async def load_confirmation(self):
        if self.confirmed is None:
            self.confirmed = await self.coordinator.hass.async_add_executor_job(self.read_confirmation)

    def path(self):
        return self.coordinator.app.config.directory / CONFIRMED_FILE

    def read_confirmation(self):
        try:
            value = json.loads(self.path().read_text(encoding='utf-8')).get('confirmed')
        except (OSError, ValueError, AttributeError):
            return ''
        return value if isinstance(value, str) else ''

    def view(self):
        """The result for the snapshot, or None before the first one; ``clear``: a finding the person must see
        before the control starts, ``confirmed``: they already did for exactly these findings."""
        if self.result is None:
            return None
        clear = clear_findings(self.result)
        return {**self.result, 'clear': bool(clear), 'confirmed': bool(clear) and self.confirmed == signature(clear)}

    def unconfirmed(self):
        """The clear findings the person has not confirmed yet."""
        clear = clear_findings(self.result)
        return clear if clear and self.confirmed != signature(clear) else []

    async def async_confirm(self):
        """Remember that the person saw these findings; the control may start without asking again."""
        clear = clear_findings(self.result)
        if not clear:
            return
        value = signature(clear)
        await self.coordinator.hass.async_add_executor_job(save_json, self.path(), {'confirmed': value})
        self.confirmed = value
        _LOGGER.info('Measurement check: findings confirmed when the control was switched on: %s',
                     ', '.join(item['code'] for item in clear))
