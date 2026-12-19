"""Data for the check of the house measurements: hourly means of the last days.

The recorder keeps long-term statistics of every sensor with a state class, so a check right after the setup has
a week of data. A sensor without statistics, a recorder that is not loaded or a measurement that comes from a
device plugin (no Home Assistant entity) is covered by the minute history of this integration, which holds 48
hours. Nothing here changes a setting; the result is a plain dict for the setup page, the settings and the panel.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import NamedTuple

from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from ..energy.measurements.plausibility import Frame, Hour, check
from ..energy.sdk.values import instant, number

_LOGGER = logging.getLogger(__name__)

CHECK_DAYS = 7
# Overall limit of one read of the recorder; a slow database must not hold up the setup page.
CHECK_TIMEOUT_S = 10
MAX_SENSORS = 5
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


async def read_statistics(hass, entities, start, end):
    """Hourly mean power in W per entity from the recorder; ``{entity: [{'start': ts, 'mean': W}, ...]}``.

    Raises ``KeyError`` when the recorder is not loaded and ``TimeoutError`` when the database is too slow."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period
    instance = get_instance(hass)
    async with asyncio.timeout(CHECK_TIMEOUT_S):
        return await instance.async_add_executor_job(
            statistics_during_period, hass, start, end, set(entities), 'hour', {'power': 'W'}, {'mean'})


def hourly(rows, factor=1):
    """``{hour start (UTC datetime): W}`` of statistic rows; rows without a mean are left out."""
    result = {}
    for row in rows or ():
        value, stamp = number(row.get('mean')), number(row.get('start'))
        if value is not None and stamp is not None:
            result[datetime.fromtimestamp(stamp, timezone.utc)] = value * factor
    return result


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
    if entities and len(set(entities.values())) <= MAX_SENSORS:
        try:
            rows = await read_statistics(hass, set(entities.values()), start, end)
        except KeyError:
            reason = 'recorder_missing'
        except TimeoutError:
            reason = 'timeout'
        except Exception as error:  # noqa: BLE001 - a broken database only means: no check from it; the type is logged
            _LOGGER.warning('Measurement check: the recorder statistics could not be read (%s)', type(error).__name__)
            reason = 'recorder_failed'
        else:
            factors = {'grid': sensors.grid_factor, 'battery': sensors.battery_factor}
            series = {key: hourly(rows.get(entity), factors.get(key, 1)) for key, entity in entities.items()}
    sources = {'recorder'} if any(series.values()) else set()
    if history is not None and not all(series.get(key) for key in ('solar', 'grid')):
        try:
            local = history_hourly(await hass.async_add_executor_job(history, start, end))
        except (OSError, ValueError) as error:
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
