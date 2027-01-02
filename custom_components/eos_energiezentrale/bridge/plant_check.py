"""Plant check in Home Assistant: collect the data, run the checks once a day, remember what was dismissed.

The check only observes: it reads the recorder statistics, the solar sources of the energy dashboard, the entered
parts of the PV system from EOS, what is known of the energy meters of EOS (``eos_meters.py``) and the result of the
measurement check. It changes no setting and sends no command.
Every entry point catches its own failures, so it never disturbs a poll, the control or the unload.

The short summary for the navigation and the start page is worked out only when a run ends, the meters of EOS
change or a finding is hidden or shown again, never per poll.
"""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import json
import logging
from time import monotonic, perf_counter

from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN
from ..energy.accounting.base_prices import fixed_grid_price
from ..energy.adapters.storage import save_json
from ..energy.checks.gaps import TWILIGHT_HOURS, Sensor
from ..energy.checks.items import change_of, dismissed_finding, same_finding
from ..energy.checks.meters import CHECK as METERS
from ..energy.checks.producers import BEFORE_DAYS, HISTORY_DAYS, Plane, Producer
from ..energy.checks.report import Data, report, with_meters
from ..energy.sdk.measurements import grid_factor
from ..energy.sdk.values import number
from ..energy.views.plant_check import plant_check_summary, plant_check_view
from .measurement_check import hourly, night_flags, read_statistics

_LOGGER = logging.getLogger(__name__)
# Once a day in the background; opening the page runs it again when the result is older than an hour.
INTERVAL_S = 24 * 3600
STALE_S = 3600
# A run that failed is not repeated at once, or an open page that asks again would repeat it without end.
RETRY_S = 60
# The first minutes after the start belong to the poll and the measurement check.
START_DELAY_S = 300
DISMISSED_FILE = 'plant_check.json'
# Days read for each part: dropouts, nights and battery, grid share of the money tip, systems, price.
GAP_DAYS = 8
NIGHT_DAYS = 90
# What always runs looks a year back for the warm months, so that heating does not count as it.
BASE_DAYS = 365
SHARE_DAYS = 365
SYSTEM_DAYS = HISTORY_DAYS + BEFORE_DAYS
# Months the cards of the systems show, the running one last.
CARD_MONTHS = 12
PRICE_DAYS = 30
MAX_SYSTEMS = 10
# 5-minute statistics appear a little after their slot has ended.
SLOT_DELAY = timedelta(minutes=10)
# The configured sensors whose dropouts are checked, by role.
GAP_OPTIONS = (('solar', 'pv_entity'), ('grid', 'grid_entity'), ('house', 'house_entity'), ('heat', 'heat_entity'))


def friendly_name(hass, entity, fallback=None):
    state = hass.states.get(entity)
    name = state.attributes.get('friendly_name') if state is not None else None
    return name if isinstance(name, str) and name else fallback or entity


def build(raw):
    """``Data`` of the checks from the rows read (executor; only calculation)."""
    now, grid_sign = raw['now'], raw['grid_sign']
    sensors = tuple(Sensor(role, name, frozenset(hourly(rows))) for role, name, rows in raw['gaps'])
    producers = [Producer(key, name, hourly_energy(rows)) for key, name, rows in raw['systems']]
    if not producers and raw['pv']:
        name, rows = raw['pv']
        producers = [Producer('pv', name, {hour: value / 1000 for hour, value in hourly(rows).items()})]
    planes = None if raw['planes'] is None else tuple(Plane(*row) for row in raw['planes'])
    months = {key: monthly_energy(rows, raw['zone']) for key, rows in raw['months'].items()}
    price = raw['price']
    if price is None:
        values = [value for value in hourly(raw['price_rows']).values()]
        price = sum(values) / len(values) / 100 if values else None
    return Data(now=now, zone=raw['zone'], sensors=sensors, slot_end=raw['slot_end'], night_hours=raw['night_hours'],
                producers=tuple(producers), planes=planes, months=months, latitude=raw['latitude'],
                house=hourly(raw['house']),
                total=hourly(raw['total']), grid=hourly(raw['grid'], grid_sign), battery=hourly(raw['battery']),
                soc=hourly(raw['soc']), min_soc=raw['min_soc'], max_discharge_w=raw['max_discharge_w'],
                measurement=raw['measurement'], price=price, heat_metered=raw.get('heat_metered', False),
                curtailed=raw.get('curtailed'))


def hourly_energy(rows):
    """``{hour start (UTC): kWh}`` of ``change`` statistics."""
    result = {}
    for row in rows or ():
        value, stamp = number(row.get('change')), number(row.get('start'))
        if value is not None and stamp is not None:
            result[datetime.fromtimestamp(stamp, timezone.utc)] = value
    return result


def monthly_energy(rows, zone):
    """``{first day of a month: kWh}`` of monthly ``change`` statistics, in the months of the installation."""
    months = {}
    for stamp, value in hourly_energy(rows).items():
        # A month may start a few hours earlier in the time zone of Home Assistant than in the one of the installation.
        month = (stamp + timedelta(days=2)).astimezone(zone).date().replace(day=1)
        months[month] = months.get(month, 0.) + value
    return months


def first_month(today, months=CARD_MONTHS):
    """The first day of the first of the last ``months`` months."""
    index = today.year * 12 + today.month - months
    return date(index // 12, index % 12 + 1, 1)


def check_plant(raw):
    return report(build(raw))


def log_identities(signatures):
    """A short id per finding that stays while the day of a change is estimated anew: the signature without the day,
    and for several changes of one system their order."""
    seen, result = {}, []
    for signature in signatures:
        what = change_of(signature)[0]
        seen[what] = seen.get(what, 0) + 1
        text = what if seen[what] == 1 else f'{what}#{seen[what]}'
        result.append(sha256(text.encode()).hexdigest()[:8])
    return result


class PlantCheck:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.result = None
        # The items of the result as the checks made them.
        self.items = []
        self.task = None
        # Monotonic time of the next run, of the last start and of the last complete one.
        self.next_run = monotonic() + START_DELAY_S
        self.attempted = self.checked = None
        # Whether the last complete run came before the measurement check had a result (first minutes after the start).
        self.unmeasured = False
        # What the yearly calculation had found out about curtailing by then, None before the first one.
        self.curtailed = None
        # {signature: check} of the findings the person said are fine, loaded on first use.
        self.dismissed = None
        # One change of them after the other: a click must not be lost while another one is written.
        self.store = asyncio.Lock()
        # The short form for the snapshot, None before the first result.
        self.summary = None

    def running(self):
        return self.task is not None and not self.task.done()

    def schedule(self):
        """After each poll (event loop): run the check in the background when it is due."""
        try:
            if not self.coordinator.closing and not self.running() and monotonic() >= self.next_run:
                self.start()
        except Exception as error:  # noqa: BLE001 - observation only
            _LOGGER.warning('plant_check schedule_failed: %s', type(error).__name__)

    def start(self):
        self.attempted = monotonic()
        self.task = self.coordinator.hass.async_create_background_task(self.run(), 'EOS plant check')

    def due(self):
        """Whether opening the page starts a run: never checked, older than an hour, or run without a result of the
        measurement check or the yearly calculation that is there now; and not just tried."""
        now = monotonic()
        arrived = (self.unmeasured and self.coordinator.measurement_check.result is not None
                   or self.coordinator.what_if.curtailed() != self.curtailed)
        return ((self.checked is None or now - self.checked >= STALE_S or arrived)
                and (self.attempted is None or now - self.attempted >= RETRY_S))

    def cancel(self):
        if self.running():
            self.task.cancel()

    async def run(self):
        started, hass = perf_counter(), self.coordinator.hass
        self.next_run = monotonic() + STALE_S
        try:
            raw, problems = await self.collect(datetime.now(timezone.utc))
            checked = await hass.async_add_executor_job(check_plant, raw)
            # Only now: the meters may have changed while the rest was calculated.
            items = with_meters(checked.items, self.coordinator.eos_meters.checked())
        except Exception as error:  # noqa: BLE001 - a check must never disturb the control; the type is logged
            _LOGGER.warning('plant_check run_failed: %s', type(error).__name__)
            return
        self.items = items
        self.result = {'checked_at': raw['now'].isoformat(), 'duration_s': round(perf_counter() - started, 1),
                       'problems': sorted(problems), 'items': [item.to_dict() for item in items],
                       'tips': [tip.to_dict() for tip in checked.tips], 'potential': checked.potential,
                       'systems': checked.systems}
        self.checked = monotonic()
        self.unmeasured, self.curtailed = raw['measurement'] is None, raw['curtailed']
        early = self.unmeasured or self.curtailed is None
        self.next_run = self.checked + (STALE_S if problems or early else INTERVAL_S)
        try:
            await self.load_dismissed()
            await self.prune(items)
        except OSError as error:
            _LOGGER.warning('plant_check store_failed: %s', type(error).__name__)
        self.log_findings()
        self.summarize()

    async def meters_changed(self):
        """The energy meters of EOS were looked at or changed: judge them anew at once, without the other checks."""
        if self.result is None:
            return
        try:
            items = with_meters(self.items, self.coordinator.eos_meters.checked())
            if items == self.items:
                return
            self.items, self.result = items, {**self.result, 'items': [item.to_dict() for item in items]}
            try:
                await self.load_dismissed()
                await self.prune([item for item in items if item.check == METERS])
            except OSError as error:
                _LOGGER.warning('plant_check store_failed: %s', type(error).__name__)
            self.log_findings()
            self.summarize()
        except Exception as error:  # noqa: BLE001 - the choice of the meters must not fail because of the check
            _LOGGER.warning('plant_check meters_failed: %s', type(error).__name__)

    async def collect(self, now):
        """``(raw, problems)``: the rows of every part; a part that cannot be read stays empty."""
        coordinator, hass = self.coordinator, self.coordinator.hass
        options, zone = coordinator.app.config.options, coordinator.app.config.zone
        problems = set()
        registry = er.async_get(hass)

        def own(key):
            return registry.async_get_entity_id('sensor', DOMAIN, f'{coordinator.entry.entry_id}_{key}')

        async def read(entities, days, end=None, start=None, **kwargs):
            entities = {entity for entity in entities if entity}
            if not entities:
                return {}
            end = end or now.replace(minute=0, second=0, microsecond=0)
            try:
                return await read_statistics(hass, entities, start or end - timedelta(days=days), end, **kwargs)
            except KeyError:
                problems.add('recorder_missing')
            except TimeoutError:
                problems.add('timeout')
            except Exception as error:  # noqa: BLE001 - a broken database only means: no check from it
                _LOGGER.warning('plant_check read_failed: %s', type(error).__name__)
                problems.add('recorder_failed')
            return {}

        slot_end = datetime.fromtimestamp((now - SLOT_DELAY).timestamp() // 300 * 300, timezone.utc)
        gaps = [(role, options.get(option)) for role, option in GAP_OPTIONS if options.get(option)]
        gaps += [('battery', own('battery_soc'))] if own('battery_soc') else []
        gap_rows = await read([entity for _, entity in gaps], GAP_DAYS, slot_end, period='5minute')

        keys = {key: own(key) for key in ('house', 'house_total', 'battery', 'battery_soc', 'price')}
        grid = options.get('grid_entity')
        nights = await read([keys['house'], keys['battery']], BASE_DAYS)
        nights |= await read([keys['battery_soc']], NIGHT_DAYS)
        shares = await read([grid, keys['house_total']], SHARE_DAYS)
        prices = await read([keys['price']], PRICE_DAYS)

        sources = await self.solar_sources()
        energy = await read([statistic for statistic, _ in sources], SYSTEM_DAYS, types=('change',),
                            units={'energy': 'kWh'})
        today = now.astimezone(zone).date()
        months = await read([statistic for statistic, _ in sources], None, period='month', types=('change',),
                            units={'energy': 'kWh'},
                            start=datetime.combine(first_month(today), time(), zone).astimezone(timezone.utc))
        systems = [(statistic, name or friendly_name(hass, statistic), energy.get(statistic))
                   for statistic, name in sources]
        pv = options.get('pv_entity')
        solar = None
        if not systems and pv:
            solar = (friendly_name(hass, pv), (await read([pv], SYSTEM_DAYS)).get(pv))

        planes = await self.planes() if systems or solar else []
        # For the whole time of the systems, to tell yield in the dark apart, and the coming hours, so that the dusk of
        # an evening is known already.
        night_hours = [now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=index)
                       for index in range(-TWILIGHT_HOURS, max(GAP_DAYS, SYSTEM_DAYS) * 24 + 1)]
        ledger = coordinator.accounting.current
        settings = getattr(ledger, 'settings', None)
        fixed = fixed_grid_price(settings, now.astimezone(zone).date().isoformat()) if isinstance(settings, dict) else None
        daily = getattr(coordinator.app.config, 'daily', None) or {}
        raw = {
            'now': now, 'zone': zone, 'latitude': number(hass.config.latitude), 'slot_end': slot_end,
            'gaps': [(role, friendly_name(hass, entity), gap_rows.get(entity)) for role, entity in gaps],
            'night_hours': frozenset(hour for hour, dark in night_flags(hass, night_hours).items() if dark),
            'systems': systems, 'pv': solar, 'planes': planes, 'months': months,
            'house': nights.get(keys['house']), 'battery': nights.get(keys['battery']),
            'soc': nights.get(keys['battery_soc']), 'grid': shares.get(grid), 'grid_sign': grid_factor(options),
            'total': shares.get(keys['house_total']),
            'price': None if fixed is None else fixed / 100, 'price_rows': prices.get(keys['price']),
            'min_soc': number(daily.get('battery_min_soc', options.get('battery_min_soc'))),
            'max_discharge_w': number(options.get('battery_discharge_w')),
            'measurement': coordinator.measurement_check.result,
            'heat_metered': bool(options.get('heat_entity')), 'curtailed': coordinator.what_if.curtailed(),
        }
        return raw, problems

    async def solar_sources(self):
        """``[(statistic id, name or None)]`` of the solar sources of the energy dashboard."""
        try:
            from homeassistant.components.energy.data import async_get_manager
            manager = await async_get_manager(self.coordinator.hass)
            rows = (manager.data or {}).get('energy_sources') or ()
            return [(row['stat_energy_from'], row.get('name')) for row in rows
                    if row.get('type') == 'solar' and row.get('stat_energy_from')][:MAX_SYSTEMS]
        except Exception as error:  # noqa: BLE001 - without the dashboard the configured PV sensor is used
            _LOGGER.warning('plant_check dashboard_failed: %s', type(error).__name__)
            return []

    async def planes(self):
        """The entered parts of the PV system, None when EOS cannot be asked."""
        eos = getattr(self.coordinator.app.config, 'eos', None)
        if eos is None:
            return None
        try:
            planes = await self.coordinator.hass.async_add_executor_job(eos.pv_planes)
        except Exception as error:  # noqa: BLE001 - EOS not reachable only means: no comparison with the entry
            _LOGGER.debug('plant_check planes_failed: %s', type(error).__name__)
            return None
        return planes if isinstance(planes, list) else None

    def summarize(self):
        """The short form of the snapshot after a run or a change of the dismissed findings, shown at once."""
        self.summary = plant_check_summary(self.result, self.dismissed)
        if self.coordinator.data:
            self.coordinator.data = {**self.coordinator.data, 'plant_check': self.summary}

    def shown(self):
        """The findings of the last run that the person did not hide."""
        return [item for item in (self.result or {}).get('items', ())
                if item['state'] == 'finding' and not dismissed_finding(item['signature'], self.dismissed)]

    def log_findings(self):
        """Each finding once in the log and the diagnostics, without names or values."""
        shown = self.shown()
        self.coordinator.issue_log.update('plant_check', [
            {'id': f"plant_check/{item['check']}/{identity}", 'code': f"plant_{item['code']}",
             'severity': item['severity'], 'scope': 'plant_check'}
            for item, identity in zip(shown, log_identities(item['signature'] for item in shown))])

    def path(self):
        return self.coordinator.app.config.directory / DISMISSED_FILE

    def read_dismissed(self):
        try:
            value = json.loads(self.path().read_text(encoding='utf-8')).get('dismissed')
        except (OSError, ValueError, AttributeError):
            return {}
        if not isinstance(value, dict):
            return {}
        return {key: check for key, check in value.items() if isinstance(check, str)}

    async def load_dismissed(self):
        if self.dismissed is None:
            self.dismissed = await self.coordinator.hass.async_add_executor_job(self.read_dismissed)

    async def save_dismissed(self, value):
        await self.coordinator.hass.async_add_executor_job(save_json, self.path(), {'dismissed': value})
        self.dismissed = value

    async def prune(self, items):
        """Forget what was dismissed once the check ran and the finding is gone or changed."""
        evaluated = {item.check for item in items if item.state != 'unknown' or 'held' in item.numbers}
        current = [item.signature for item in items if item.state == 'finding']
        # A meter without a value for a while hides its finding but does not settle it; the others are judged.
        current += [signature for item in items for signature in item.numbers.get('held', ())]
        async with self.store:
            kept = {signature: check for signature, check in self.dismissed.items()
                    if check not in evaluated or any(same_finding(signature, found) for found in current)}
            if kept != self.dismissed:
                await self.save_dismissed(kept)

    async def async_request(self, values):
        """The page: ``{}`` to read, ``{'dismiss': signature}`` or ``{'restore': True}``."""
        if not (values == {} or values.keys() == {'dismiss'} and isinstance(values['dismiss'], str)
                or values == {'restore': True}):
            raise ValueError('Invalid plant check request')
        await self.load_dismissed()
        if 'dismiss' in values:
            found = next((item for item in (self.result or {}).get('items', ())
                          if item['state'] == 'finding' and item['signature'] == values['dismiss']), None)
            if found is not None:
                async with self.store:
                    await self.save_dismissed({**self.dismissed, found['signature']: found['check']})
                self.log_findings()
                self.summarize()
        elif values:
            async with self.store:
                await self.save_dismissed({})
            self.log_findings()
            self.summarize()
        if not self.coordinator.closing and not self.running() and self.due():
            self.start()
        return plant_check_view(self.result, self.dismissed, self.running())

    def diagnostics(self):
        """States and codes of the last run, without names, values or keys."""
        if self.result is None:
            return {'status': 'not_checked'}
        return {'status': 'ready', 'checked_at': self.result['checked_at'], 'duration_s': self.result['duration_s'],
                'problems': self.result['problems'],
                'items': [{key: item[key] for key in ('check', 'state', 'code', 'severity')}
                          for item in self.result['items']]}
