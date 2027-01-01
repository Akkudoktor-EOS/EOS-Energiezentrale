"""What the what-if calculation reads in Home Assistant and EOS: meters of the energy dashboard, prices, the
consumption of the last days, the storage and the entered power of the PV system.

It only reads; no setting is changed and no command sent. A part that cannot be read stays empty and is named in
``problems``; the rows are turned into numbers later in the executor.
"""
from datetime import timedelta
import logging

from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN
from ..energy.accounting.base_prices import fixed_grid_price
from ..energy.sdk.values import number
from ..energy.whatif import inputs
from .configuration import GUIDED_TARIFF, global_options
from .measurement_check import read_statistics

_LOGGER = logging.getLogger(__name__)
# The hours of a year and a day more for the first full day. The prices of a year give the mean that stands in for a
# tariff that cannot be read; the short values are needed for less.
YEAR_DAYS, PRICE_DAYS, SHORT_DAYS = 366, 365, 10
QUARTERS = 4
# Meters count energy; their unit is converted to kWh.
ENERGY = {'types': ('change',), 'units': {'energy': 'kWh'}}


async def energy_sources(hass):
    """The sources of the energy dashboard, [] without one."""
    try:
        from homeassistant.components.energy.data import async_get_manager
        manager = await async_get_manager(hass)
        return (manager.data or {}).get('energy_sources') or []
    except Exception as error:  # noqa: BLE001 - without the dashboard the page says that it is missing
        _LOGGER.warning('what_if dashboard_failed: %s', type(error).__name__)
        return []


class Reader:
    """One reading of the recorder; every failure is noted in ``problems`` and leaves its part empty."""

    def __init__(self, hass, now):
        self.hass, self.now = hass, now
        self.end = now.replace(minute=0, second=0, microsecond=0)
        self.problems = set()

    def note(self, error):
        if isinstance(error, KeyError):
            self.problems.add('recorder_missing')
        elif isinstance(error, TimeoutError):
            self.problems.add('timeout')
        else:
            _LOGGER.warning('what_if read_failed: %s', type(error).__name__)
            self.problems.add('recorder_failed')

    async def read(self, entities, start, **kwargs):
        entities = {entity for entity in entities if entity}
        if not entities:
            return {}
        try:
            return await read_statistics(self.hass, entities, start, self.end, **kwargs)
        except Exception as error:  # noqa: BLE001 - a broken database only means: no calculation from it
            self.note(error)
            return {}

    async def year(self, statistics):
        """Hourly kWh of the meters over a year, read in quarters when the database is too slow for one reading."""
        statistics = set(statistics)
        if not statistics:
            return {}
        start = self.end - timedelta(days=YEAR_DAYS)
        try:
            return await read_statistics(self.hass, statistics, start, self.end, **ENERGY)
        except TimeoutError:
            pass
        except Exception as error:  # noqa: BLE001 - as above
            self.note(error)
            return {}
        result, step = {}, timedelta(days=YEAR_DAYS) / QUARTERS
        for quarter in range(QUARTERS):
            first = start + step * quarter
            try:
                rows = await read_statistics(self.hass, statistics, first, first + step, **ENERGY)
            except Exception as error:  # noqa: BLE001 - a part of a year would be a wrong year: then nothing at all
                self.note(error)
                return {}
            for key, values in rows.items():
                result.setdefault(key, []).extend(values)
        return result


async def eos_call(hass, eos, name, *args):
    """A read of EOS, None when EOS cannot be asked."""
    if eos is None:
        return None
    try:
        return await hass.async_add_executor_job(getattr(eos, name), *args)
    except Exception as error:  # noqa: BLE001 - EOS not reachable only means: without this value
        _LOGGER.debug('what_if eos_failed: %s %s', name, type(error).__name__)
        return None


async def storage_values(coordinator, eos):
    """``(configured, capacity_wh)``: whether the integration has a storage and its size, from the device list or EOS."""
    try:
        storage = coordinator.commissioning.storage()
    except Exception as error:  # noqa: BLE001 - a device list that cannot be read only means: no storage known
        _LOGGER.warning('what_if storage_failed: %s', type(error).__name__)
        storage = None
    if storage is None:
        return False, None
    capacity = number(storage.get('capacity_wh'))
    if capacity is None:
        values = await eos_call(coordinator.hass, eos, 'battery_accounting',
                                coordinator.app.config.options.get('battery_resource'))
        capacity = number(values.get('capacity_wh')) if isinstance(values, dict) else None
    return True, capacity


def in_germany(hass):
    """Whether the house is in Germany: the country of Home Assistant, without one the time zone of Germany."""
    country = hass.config.country
    return country == 'DE' if country else str(getattr(hass.config, 'time_zone', None)) == 'Europe/Berlin'


def controllable_device(coordinator):
    """Whether the integration has a heat pump or a wallbox, which section 14a may dim."""
    if coordinator.app.config.options.get('heat_entity'):
        return True
    try:
        return any(row['kind'] == 'electric_vehicles' for row in coordinator.commissioning.hardware())
    except Exception as error:  # noqa: BLE001 - a device list that cannot be read only means: no wallbox known
        _LOGGER.warning('what_if hardware_failed: %s', type(error).__name__)
        return False


def grid_fee_module(entry):
    """The module of section 14a the setup was told, 'modul1' to 'modul3', None without one."""
    answers = global_options(entry).get(GUIDED_TARIFF)
    fee = answers.get('grid_fee') if isinstance(answers, dict) else None
    module = fee.get('module') if isinstance(fee, dict) else None
    return module if module in ('modul1', 'modul2', 'modul3') else None


def today_fixed_price(coordinator, now):
    """The fixed price in ct/kWh set in the integration for today, None for the price of the sensor."""
    ledger = coordinator.accounting.current
    settings = getattr(ledger, 'settings', None)
    if not isinstance(settings, dict):
        return None
    return fixed_grid_price(settings, now.astimezone(coordinator.app.config.zone).date().isoformat())


async def collect(coordinator, now):
    """``(raw, problems)``: everything read for one calculation."""
    hass, config = coordinator.hass, coordinator.app.config
    options = config.options
    reader = Reader(hass, now)
    registry = er.async_get(hass)

    def own(key):
        return registry.async_get_entity_id('sensor', DOMAIN, f'{coordinator.entry.entry_id}_{key}')

    flows = inputs.flow_statistics(await energy_sources(hass))
    meters = await reader.year(statistic for statistics in flows.values() for statistic in statistics)
    house, price, charge = own('house_total'), own('price'), own('battery_soc')
    short = await reader.read([house], reader.end - timedelta(days=SHORT_DAYS), period='5minute')
    prices = await reader.read([price], reader.end - timedelta(days=PRICE_DAYS))
    soc = await reader.read([charge], reader.end - timedelta(days=YEAR_DAYS))
    eos = getattr(config, 'eos', None)
    configured, capacity = await storage_values(coordinator, eos)
    germany = in_germany(hass)
    check = coordinator.plant_check.result
    daily = getattr(config, 'daily', None) or {}
    selling = germany and await eos_call(hass, eos, 'sells_at_market_price', now) is True
    # Where the exchange pays there is no fixed rate to know.
    feed_in = None if selling else inputs.steady_feed_in(await eos_call(hass, eos, 'feedin_accounting', now))
    raw = {
        'now': now, 'zone': config.zone, 'germany': germany, 'latitude': number(getattr(hass.config, 'latitude', None)),
        'flows': flows, 'meters': meters,
        'short': short.get(house), 'prices': prices.get(price), 'soc': soc.get(charge),
        'storage': configured, 'capacity_wh': capacity,
        'min_soc': daily.get('battery_min_soc', options.get('battery_min_soc')),
        'max_soc': daily.get('battery_max_soc', options.get('battery_max_soc')),
        'charge_w': options.get('battery_charge_w'), 'discharge_w': options.get('battery_discharge_w'),
        # What EOS lets the storage take from the grid, 0 for nothing; unknown before the first plan was read.
        'grid_charge_w': (getattr(coordinator.app, 'eos_powers', None) or {}).get('eos_grid_charge_w'),
        'export_allowed': options.get('allow_battery_export') is True,
        'pv_entity': bool(options.get('pv_entity')), 'planes': await eos_call(hass, eos, 'pv_planes'),
        'check_items': (check or {}).get('items', ()),
        'selling': selling, 'feed_in_ct': feed_in, 'controllable': controllable_device(coordinator),
        'grid_fee': grid_fee_module(coordinator.entry),
        'fixed_ct': today_fixed_price(coordinator, now),
    }
    return raw, reader.problems
