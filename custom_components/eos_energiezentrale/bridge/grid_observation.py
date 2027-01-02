"""Read-only, on-demand voltage history. No controller tick, settings or stored sensor selection."""
import asyncio
from bisect import bisect_left
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
from ipaddress import IPv4Address, IPv4Network
import json
import logging
import re
from time import monotonic
from urllib.parse import urlsplit

from aiohttp import ClientError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..energy.measurements.grid_observation import MAX_V, MIN_V, STEP, WEEK, analyse
from ..energy.measurements.grid_taps import scan_taps
from ..energy.sdk.measurements import SOURCES, grid_factor
from ..energy.sdk.values import number
from .measurement_check import CHECK_TIMEOUT_S, hourly

_LOGGER = logging.getLogger(__name__)
CACHE_S = 300
MINUTE_TIMEOUT_S = 10
MINUTE_CACHE_SIZE = 8
MINUTE_CSV_BYTES = 512 * 1024
MINUTE_ID_BYTES = 8192
TAP_WEEK_S = 7 * 86400
TAP_BLOCK_S = 6 * 3600
TAP_BLOCK_TIMEOUT_S = 40
TAP_TOTAL_TIMEOUT_S = 12 * 60
LOCAL_NETS = tuple(IPv4Network(net) for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
LOCAL_NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,62}\.local\.?')  # An mDNS name, answered within the LAN.
MINUTE_FIELDS = {'timestamp'} | {f'{p}_{k}' for p in 'abc' for k in
                                 ('avg_voltage', 'total_act_energy', 'total_act_ret_energy')}
PRICE_AGE = timedelta(seconds=SOURCES['price'][3])
PRICE_UNITS = {'EUR/kWh': 100., '€/kWh': 100., 'ct/kWh': 1., 'c/kWh': 1.}


async def read_statistics(hass, entities, start, end, *, period, units):
    """Use short-term recorder means only. Never upsample hourly statistics."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period
    async with asyncio.timeout(CHECK_TIMEOUT_S):
        return await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, start, end, entities, period, units, {'mean'})


def shelly_meter(devices, meter):
    """The configured grid sensor must measure total power on the triphase EM component."""
    if not meter or meter.platform != 'shelly' or meter.disabled_by:
        return None
    match = re.fullmatch(r'([a-f0-9]{12})-em:0-total_act_power', meter.unique_id.lower())
    if not match:
        return None
    if meter.device_id:
        device = devices.async_get(meter.device_id)
        if not isinstance(device, dr.DeviceEntry) or device.disabled_by:
            return None
        ids = {key.lower() for domain, key in device.identifiers if domain == 'shelly'}
        if ids and ids != {match[1]}:
            return None
    return match[1]


def shelly_phase(devices, meter, mac, sensor, *, frequency=False):
    """Only native channels belonging to this device and the same config entry, independent of names."""
    if (not mac or not sensor or sensor.platform != 'shelly' or sensor.disabled_by
            or sensor.config_entry_id != meter.config_entry_id):
        return None
    attribute = 'freq' if frequency else 'voltage'
    match = re.fullmatch(mac + r'-em:0-([abc])_' + attribute, sensor.unique_id.lower())
    if not match:
        return None
    if sensor.device_id:
        device = devices.async_get(sensor.device_id)
        if not device or device.disabled_by:
            return None
        # Only legacy full device entries have a via link. Child devices expose their parent directly.
        parent = device.via_device_id if isinstance(device, dr.DeviceEntry) else device.parent_device_id
        if parent and parent != meter.device_id:
            return None
        ids = {key.lower() for domain, key in device.identifiers if domain == 'shelly'}
        expected = mac if sensor.device_id == meter.device_id else f'{mac}-em:0-{match[1]}'
        if ids and ids != {expected}:
            return None
    return match[1]


def sources(hass, options, values):
    """Offer only voltage sensors. Infer a meter only from the registered device of the grid sensor."""
    grid = options.get('grid_entity')
    state = hass.states.get(grid) if isinstance(grid, str) and grid.startswith('sensor.') else None
    if not state or state.attributes.get('unit_of_measurement') not in ('W', 'kW'):
        grid = None
    registry = er.async_get(hass)
    meter = registry.async_get(grid) if grid else None
    devices = dr.async_get(hass)
    mac = shelly_meter(devices, meter)
    names, same_meter, phases = {}, [], {}
    frequencies, fallback = {}, []
    for state in hass.states.async_all('sensor'):
        attrs = state.attributes
        if attrs.get('unit_of_measurement') == 'Hz' and attrs.get('device_class') in (None, 'frequency'):
            entity = state.entity_id
            registered = registry.async_get(entity)
            if registered and registered.disabled_by:
                continue
            if phase := shelly_phase(devices, meter, mac, registered, frequency=True):
                frequencies.setdefault(phase, []).append(entity)
            elif (not registered or registered.platform != 'shelly') and re.search(
                    r'(?:^sensor\.|_)(?:netzfrequenz|grid_frequency)$', entity):
                # Never infer grid frequency from an unrelated inverter, fan or pulse counter.
                fallback.append(entity)
            continue
        if attrs.get('unit_of_measurement') != 'V' or attrs.get('device_class') not in (None, 'voltage'):
            continue
        value = number(state.state)
        if value is not None and not MIN_V <= value <= MAX_V:
            continue
        entity = state.entity_id
        name = attrs.get('friendly_name')
        names[entity] = name if isinstance(name, str) and name else entity
        registered = registry.async_get(entity)
        if not (meter and registered and registered.platform == meter.platform):
            continue
        if mac:
            if phase := shelly_phase(devices, meter, mac, registered):
                phases.setdefault(phase, []).append(entity)
        elif meter.device_id and registered.device_id == meter.device_id:
            same_meter.append(entity)
    sensors = [{'id': key, 'name': names[key]} for key in sorted(names)]
    selected = values.get('voltages', [])
    if selected == []:
        if phases:
            selected = ([phases[p][0] for p in sorted(phases)]
                        if all(len(group) == 1 for group in phases.values()) else [])
        else:
            selected = sorted(same_meter)
    if (values.keys() - {'voltages'} or not isinstance(selected, list) or not 1 <= len(selected) <= 3
            or not all(isinstance(key, str) and key in names for key in selected)
            or len(set(selected)) != len(selected)):
        selected = []
    channels = [frequencies[p][0] for p in sorted(frequencies) if len(frequencies[p]) == 1]
    if not channels and len(fallback) == 1:
        channels = fallback
    site = None
    if len(selected) == 3 and all(len(phases.get(p, ())) == 1 for p in 'abc'):
        ordered = [phases[p][0] for p in 'abc']
        if set(selected) == set(ordered):
            selected = ordered
            states = [hass.states.get(key) for key in [grid, *ordered]]
            if all(s and not s.attributes.get('restored') and number(s.state) is not None for s in states):
                site = minute_site(hass, meter, mac)
    return sensors, selected, grid, site, tuple(channels)


def context_entity(hass, configured, units):
    """Use the configured measurement source for the whole window."""
    if not isinstance(configured, str) or not configured.startswith('sensor.'):
        return None
    state = hass.states.get(configured)
    if state is None:
        return None
    unit = state.attributes.get('unit_of_measurement')
    return state.entity_id if isinstance(unit, str) and unit in units else None


def price_quarters(hass, entity, start, end):
    """Read one entity in the recorder executor. Do not manufacture a fresh state at window start."""
    from homeassistant.components.recorder.history import get_significant_states
    history = get_significant_states(hass, start - PRICE_AGE, end, entity_ids=[entity],
                                     include_start_time_state=False, significant_changes_only=False)
    stamps, values = [], []
    for state in history.get(entity, ()):
        stamp = state.last_updated
        if stamp.utcoffset() is None or (stamps and stamp < stamps[-1]):
            raise ValueError('Unusable price history timestamp')
        unit = state.attributes.get('unit_of_measurement')
        factor = PRICE_UNITS.get(unit) if isinstance(unit, str) else None
        value = None if state.attributes.get('restored') else number(state.state)
        # Keep invalid transitions. Dropping "unavailable" would falsely extend the previous price.
        stamps.append(stamp)
        values.append(round(value * factor, 6) if factor and value is not None else None)
    prices = {}
    for i in range(3, WEEK + 1, 3):
        close = start + i * STEP
        previous = bisect_left(stamps, close) - 1
        if previous >= 0 and close - stamps[previous] <= PRICE_AGE:
            prices[close] = values[previous]
    return prices


async def read_prices(hass, entity, start, end):
    if not entity:
        return {}
    try:
        from homeassistant.components.recorder import get_instance
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            return await get_instance(hass).async_add_executor_job(price_quarters, hass, entity, start, end)
    except Exception:  # noqa: BLE001 - optional price history must not hide independent meter data.
        _LOGGER.debug('grid_observation price history unavailable')
        return {}


async def optional_means(hass, sensors, start, end, quantity, unit):
    if not sensors:
        return {}
    try:
        stats = await read_statistics(hass, set(sensors), start, end, period='5minute', units={quantity: unit})
        return {key: stats.get(key) for key in sensors}
    except Exception:  # noqa: BLE001 - preserve voltage and all other independent series.
        _LOGGER.debug('grid_observation %s statistics unavailable', quantity)
        return {}


def optional_series(rows):
    try:
        return hourly(rows)
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        # A malformed optional series must not disable the other phases or voltage view.
        return {}


def report(statistics, start, voltages, grid, sign, frequencies=(), pv=None, prices=None):
    """Pair only equal UTC bin starts. Empty slots remain visible, including the latest recorder lag."""
    # hourly() indexes the recorder's means by their exact timestamp, without rounding or resampling.
    phases = [hourly(statistics.get(key)) for key in voltages]
    power = hourly(statistics.get(grid), sign) if grid else {}
    rows = []
    for i in range(WEEK):
        time = start + i * STEP
        rows.append({'time': time.isoformat(), 'volts': [phase.get(time) for phase in phases],
                     'power': power.get(time)})
    channels = [optional_series(statistics.get(key)) for key in frequencies]
    solar = optional_series(statistics.get(pv)) if pv else {}
    for i, row in enumerate(rows):
        stamp = start + i * STEP
        row['frequencies'] = [channel.get(stamp) for channel in channels]
        watts = solar.get(stamp)
        row['pv_kw'] = watts / 1000 if watts is not None else None
        row['price'] = prices.get(stamp + STEP) if prices else None
    result = analyse(rows)
    del result['samples']  # The panel only needs the aligned quarter hours.
    return result


def utc_marker(raw):
    if not isinstance(raw, str) or not re.fullmatch(
            r'\d{4}-\d\d-\d\dT\d\d:\d\d(?::00(?:\.0{1,6})?)?(?:Z|\+00:00)', raw):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def minute_window(marker, now):
    """A closed five-minute marker in the displayed week. Export at most two hours."""
    if not marker:
        return None
    closed = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    oldest = closed.replace(minute=closed.minute // 15 * 15) - WEEK * STEP
    if marker.minute % 5 or not oldest <= marker < closed:
        return None
    center = int(marker.timestamp())
    return max(int(oldest.timestamp()), center - 3600), min(int(now.timestamp()) // 60 * 60, center + 3600)


def meter_host(url):
    """Host of a registered meter address: plain HTTP on port 80 to a private IPv4 address or mDNS name."""
    try:
        parts = urlsplit(url or '')
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ''
    if parts.scheme != 'http' or port not in (None, 80):
        return None
    if LOCAL_NAME.fullmatch(host):
        return host  # Home Assistant's client session resolves mDNS names; no lookup of our own.
    try:
        address = IPv4Address(host)
    except ValueError:
        return None
    return str(address) if any(address in net for net in LOCAL_NETS) else None


def minute_site(hass, meter, mac):
    """A registered Pro 3EM with a local address, from the device registry alone."""
    if not meter.config_entry_id or not meter.device_id:
        return None
    entry = hass.config_entries.async_get_entry(meter.config_entry_id)
    if not entry or entry.domain != 'shelly' or entry.disabled_by:
        return None
    device = dr.async_get(hass).async_get(meter.device_id)
    # The address is trusted only from the device of the meter's own Shelly entry.
    if (not isinstance(device, dr.DeviceEntry) or device.disabled_by
            or device.config_entry_id != meter.config_entry_id
            or mac not in {key.lower() for domain, key in device.identifiers if domain == 'shelly'}):
        return None
    model = device.model_id
    if not isinstance(model, str) or not re.fullmatch(r'SPEM-003[A-Z0-9]{1,24}', model):
        return None
    host = meter_host(device.configuration_url)
    return (host, mac, model) if host else None


class MeterProtected(ValueError):
    """The meter asks for a password, which the device registry does not hold."""


def minute_rows(payload, start, end):
    """EMData rows are true minute averages. Omit gaps, duplicates and invalid measurements."""
    reader = csv.DictReader(StringIO(payload.decode('utf-8-sig')), strict=True)
    names = reader.fieldnames or []
    if not MINUTE_FIELDS.issubset(names) or len(set(names)) != len(names):
        raise ValueError('Missing or ambiguous EMData columns')
    seen, rows = set(), {}
    for i, row in enumerate(reader):
        if i >= 512:
            raise ValueError('Too many EMData records')
        raw = row['timestamp']
        if not raw or not re.fullmatch(r'[0-9]{1,12}', raw):
            continue
        stamp = int(raw)
        if stamp % 60 or not start <= stamp < end:
            continue
        if stamp in seen:
            rows.pop(stamp, None)
            continue
        seen.add(stamp)
        volts = [number(row[f'{p}_avg_voltage']) for p in 'abc']
        incoming = [number(row[f'{p}_total_act_energy']) for p in 'abc']
        outgoing = [number(row[f'{p}_total_act_ret_energy']) for p in 'abc']
        if (any(v is None or not MIN_V <= v <= MAX_V for v in volts)
                or any(v is None or not 0 <= v <= 1.e6 for v in incoming + outgoing)):
            continue
        # Keep the meter's native direction in both caches. Apply the current grid sign on display.
        watts = [round(60 * (a - b), 6) for a, b in zip(incoming, outgoing)]
        power = round(sum(watts), 6)
        if abs(power) <= 1.e7 and all(abs(v) <= 1.e7 for v in watts):
            rows[stamp] = dict(time=datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                               volts=volts, watts=watts, power=power,
                               min_v=[number(row.get(f'{p}_min_voltage')) for p in 'abc'],
                               max_v=[number(row.get(f'{p}_max_voltage')) for p in 'abc'])
    return [rows[stamp] for stamp in sorted(rows)]


async def minute_get(session, url, limit):
    """Only uncompressed local GETs. Bound chunked responses independently of Content-Length."""
    async with session.get(url, allow_redirects=False, auto_decompress=False,
                           headers={'Accept-Encoding': 'identity'}) as response:
        if (response.status != 200 or response.headers.get('Content-Encoding', 'identity') != 'identity'
                or (response.content_length is not None and response.content_length > limit)):
            raise ValueError('Invalid meter response')
        data = bytearray()
        async for part in response.content.iter_chunked(16384):
            if len(data) + len(part) > limit:
                raise ValueError('Meter response too large')
            data.extend(part)
        return data


async def read_minutes(hass, host, mac, model, start, end, *, week=False):
    """Verify the exact physical meter before requesting its read-only EMData export."""
    session = async_get_clientsession(hass)
    base = f'http://{host}'
    async with asyncio.timeout(TAP_BLOCK_TIMEOUT_S if week else MINUTE_TIMEOUT_S):
        info = json.loads(await minute_get(session, base + '/rpc/Shelly.GetDeviceInfo', MINUTE_ID_BYTES))
        if (not isinstance(info, dict) or info.get('profile') != 'triphase' or info.get('model') != model
                or str(info.get('mac')).lower() != mac
                or not re.fullmatch(r'shellypro3em(?:63|400)?-' + mac, str(info.get('id')))):
            raise ValueError('Meter identity mismatch')
        if info.get('auth_en'):
            raise MeterProtected('Meter asks for a password')
        url = f'{base}/emdata/0/data.csv?ts={start}&end_ts={end - 1}&add_keys=true'
        data = await minute_get(session, url, MINUTE_CSV_BYTES)
        return await hass.async_add_executor_job(minute_rows, data, start, end)


def import_positive(result, factor):
    """Normalize native EMData only at response time, including reads started before a settings change.

    Event filters use absolute power changes, so reversing the sign preserves the selected events.
    Never mutate raw readings or published snapshots shared with another panel.
    """
    if factor == 1:
        return result
    if 'minutes' in result:
        return dict(result, minutes=[dict(row, power=-row['power'], watts=[-p for p in row['watts']])
                                     for row in result['minutes']])
    return dict(result, events=[dict(event, dp=-event['dp'], delta_p=[-p for p in event['delta_p']],
                                     hold_p=None if event['hold_p'] is None else -event['hold_p'])
                                for event in result['events']])


def tap_response(end, status='unavailable'):
    return dict(status=status, source='shelly', count=0, expected=TAP_WEEK_S // 60,
                start=datetime.fromtimestamp(end - TAP_WEEK_S, timezone.utc).isoformat(),
                end=datetime.fromtimestamp(end, timezone.utc).isoformat(), valid=0, invalid=0, pairs=0, events=[])


class TapWeek:
    """One bounded UTC window. Keep raw readings in RAM and only publish analysis snapshots."""

    def __init__(self, site, end, previous):
        self.site = site
        self.start, self.end = end - TAP_WEEK_S, end
        self.result = tap_response(end, 'loading')
        self.rows = {}
        if previous and previous.site == site:
            self.rows = {k: v for k, v in previous.rows.items() if self.start <= k < end}
        self.retry_at = 0.

    def gaps(self):
        # At most one request per six-hour block even for a very sparse archive.
        for stop in range(self.end, self.start, -TAP_BLOCK_S):
            missing = [k for k in range(stop - TAP_BLOCK_S, stop, 60) if k not in self.rows]
            if missing:
                yield missing[0], missing[-1] + 60

    def detail(self, site, window, center):
        if self.site == site and any(k in self.rows for k in range(center, center + 300, 60)):
            # An event is rounded down to its five-minute bin. Keep partial edges and real gaps.
            return [self.rows[k] for k in range(*window, 60) if k in self.rows]
        return None

    async def publish(self, hass):
        stats = await hass.async_add_executor_job(scan_taps, list(self.rows.values()), self.start, self.end)
        self.result = {**self.result, **stats, 'count': len(self.rows)}


class GridObservation:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.lock = asyncio.Lock()  # Shared by panel readers only, independent of the control loop.
        self.task = self.key = self.result = self.failure = None
        self.expires = 0.
        self.minute_lock = asyncio.Lock()
        self.minute_task = None
        self.minute_cache = {}
        self.meter_lock = asyncio.Lock()
        self.tap = self.tap_task = None
        self.protected = set()  # MACs of meters that ask for a password: not offered again until reload.

    def cancel(self):
        for task in (self.task, self.minute_task, self.tap_task):
            if task and not task.done():
                task.cancel()
        self.minute_cache.clear()
        self.tap = None

    def usable(self, site):
        return site if site and site[1] not in self.protected else None

    def protect(self, site):
        if site[1] not in self.protected:
            self.protected.add(site[1])
            _LOGGER.info('grid_observation meter needs a password; no minute data until the next reload')

    def meter_site(self, values):
        hass = self.coordinator.hass
        _, ordered, _, site, _ = sources(hass, self.coordinator.app.config.options, {'voltages': values['voltages']})
        # The report normalizes the selection first. Detail clients must use that exact ABC order.
        return self.usable(site) if ordered == values['voltages'] else None

    def tap_request(self, values):
        latest = int(datetime.now(timezone.utc).timestamp()) // 900 * 900
        marker = utc_marker(values['tap_week'])
        if (self.coordinator.closing or set(values) != {'voltages', 'tap_week'}
                or not marker or not values['voltages']):
            return tap_response(latest)
        site = self.meter_site(values)
        previous = self.tap
        end = int(marker.timestamp())
        if not site:
            return tap_response(latest)
        if previous and previous.site == site and previous.end == end and end >= latest - 900:
            # Let an existing poll finish across a quarter-hour boundary. Only start jobs for the latest.
            if (end != latest or previous.result['status'] in ('loading', 'ready')
                    or previous.result['count'] == previous.result['expected'] or monotonic() < previous.retry_at):
                return previous.result
        if end != latest:
            return tap_response(latest)
        if self.tap_task and not self.tap_task.done():
            self.tap_task.cancel()
        self.tap = TapWeek(site, end, previous)
        self.tap_task = self.coordinator.hass.async_create_background_task(
            self.load_tap(self.tap, values), 'EOS voltage week', eager_start=False)
        return self.tap.result

    async def load_tap(self, week, values):
        hass = self.coordinator.hass
        failures = 0
        try:
            async with asyncio.timeout(TAP_TOTAL_TIMEOUT_S):
                if week.rows:
                    await week.publish(hass)
                for _ in range(2):  # Initial pass, then one bounded retry for holes.
                    for start, end in week.gaps():
                        async with self.meter_lock:
                            if self.coordinator.closing or self.meter_site(values) != week.site:
                                raise ValueError('Inactive meter')
                            try:
                                rows = await read_minutes(hass, *week.site, start, end, week=True)
                            except (OSError, ClientError):
                                failures += 1
                                if failures >= 2:
                                    raise
                                continue
                        failures = 0
                        if rows:
                            week.rows.update((int(datetime.fromisoformat(r['time']).timestamp()), r) for r in rows)
                            await week.publish(hass)
        except MeterProtected:
            self.protect(week.site)
            week.result = tap_response(week.end)  # Unavailable: nothing of this meter is offered.
            return
        except Exception as error:  # noqa: BLE001 - never disclose a meter address or response.
            _LOGGER.debug('grid_observation week unavailable (%s)', type(error).__name__)
        result = week.result
        complete = result['valid'] + result['invalid'] == result['expected']
        status = 'ready' if complete else 'partial' if result['count'] else 'unavailable'
        week.result = dict(result, status=status)
        week.retry_at = monotonic() + CACHE_S

    async def read_detail(self, site, window, center, values):
        async with self.meter_lock:
            if self.coordinator.closing or self.meter_site(values) != site:
                return []
            cached = self.tap and self.tap.detail(site, window, center)
            if cached:
                return cached
            return await read_minutes(self.coordinator.hass, *site, *window)

    async def async_minutes(self, values):
        unavailable = {'status': 'unavailable', 'minutes': [], 'source': 'shelly'}
        if set(values) != {'minute_at', 'voltages'} or not values['voltages']:
            return unavailable
        marker = utc_marker(values['minute_at'])
        window = minute_window(marker, datetime.now(timezone.utc))
        if self.coordinator.closing or not window or not (site := self.meter_site(values)):
            return unavailable
        center = int(marker.timestamp())
        detail = self.tap and self.tap.detail(site, window, center)
        if detail:
            return dict(unavailable, status='ready', minutes=detail)
        async with self.minute_lock:
            if self.coordinator.closing:
                return unavailable
            hass = self.coordinator.hass
            key = (*site, *window)
            cached = self.minute_cache.get(key)
            if cached and monotonic() < cached[0]:
                return cached[1]
            self.minute_task = hass.async_create_background_task(
                self.read_detail(site, window, center, values), 'EOS voltage minutes')
            try:
                minutes = await self.minute_task
            except asyncio.CancelledError:
                if not self.coordinator.closing:
                    raise
                return unavailable
            except MeterProtected:
                self.protect(site)
                return unavailable
            except Exception as error:  # noqa: BLE001 - optional detail, never reveal address or response.
                _LOGGER.debug('grid_observation minutes unavailable (%s)', type(error).__name__)
                minutes = []
            finally:
                self.minute_task = None
            result = dict(unavailable, status='ready', minutes=minutes) if minutes else unavailable
            if len(self.minute_cache) >= MINUTE_CACHE_SIZE and key not in self.minute_cache:
                self.minute_cache.pop(next(iter(self.minute_cache)))
            self.minute_cache[key] = monotonic() + (CACHE_S if minutes else 20), result
            return result

    async def async_request(self, values):
        if 'tap_week' in values or 'minute_at' in values:
            result = self.tap_request(values) if 'tap_week' in values else await self.async_minutes(values)
            return import_positive(result, grid_factor(self.coordinator.app.config.options))
        async with self.lock:
            hass = self.coordinator.hass
            options = self.coordinator.app.config.options
            sensors, voltages, grid, site, frequencies = sources(hass, options, values)
            site = self.usable(site)
            sign = grid_factor(options)
            pv = context_entity(hass, options.get('pv_entity'), ('W', 'kW'))
            if pv == grid:
                pv = None  # The grid meter cannot also supply production.
            price = context_entity(hass, options.get('price_entity'), PRICE_UNITS)
            response = {'sensors': sensors, 'voltages': voltages, 'grid_entity': grid, 'grid_factor': sign,
                        'minute_source': 'shelly' if site else None, 'frequency_sensors': list(frequencies),
                        'pv_entity': pv, 'price_entity': price}
            if not voltages:
                return {**response, 'status': 'setup'}
            if self.coordinator.closing:
                return {**response, 'status': 'unavailable'}
            now = datetime.now(timezone.utc)
            end = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
            key = (end, tuple(voltages), grid, sign, frequencies, pv, price)
            if key != self.key or monotonic() >= self.expires:
                self.task = hass.async_create_background_task(self.collect(*key), 'EOS grid observation')
                try:
                    self.result = await self.task
                except asyncio.CancelledError:
                    if not self.coordinator.closing:
                        raise
                    return {**response, 'status': 'unavailable'}
                finally:
                    self.task = None
                self.key, self.expires = key, monotonic() + CACHE_S
            return {**response, **self.result}

    async def collect(self, end, voltages, grid, sign, frequencies, pv, price):
        hass = self.coordinator.hass
        start = end - WEEK * STEP
        entities = set(voltages)
        if grid:
            entities.add(grid)
        try:
            statistics = await read_statistics(hass, entities, start, end, period='5minute',
                                               units={'voltage': 'V', 'power': 'W'})
            frequency_rows, pv_rows, prices = await asyncio.gather(
                optional_means(hass, frequencies, start, end, 'frequency', 'Hz'),
                optional_means(hass, (pv,) if pv else (), start, end, 'power', 'W'),
                read_prices(hass, price, start, end))
            data = await hass.async_add_executor_job(
                report, {**statistics, **frequency_rows, **pv_rows}, start, voltages, grid, sign,
                frequencies, pv, prices)
        except Exception as error:  # noqa: BLE001 - a missing or failed recorder affects this view only
            cause = type(error).__name__
            if cause != self.failure:
                _LOGGER.warning('grid_observation unavailable (%s)', cause)
                self.failure = cause
            return {'status': 'unavailable'}
        if self.failure:
            _LOGGER.info('grid_observation available again')
            self.failure = None
        return {'status': 'ready', **data}
