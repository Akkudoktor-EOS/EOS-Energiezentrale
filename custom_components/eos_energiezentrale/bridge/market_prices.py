"""Exchange prices and the German solar generation from SMARD (Bundesnetzagentur, CC BY 4.0), one file per week.

Loaded only after the person asked for them. A request names the series, the region and the week, nothing about the
installation. The values are kept in ``market_prices.json``; later at most once a day the missing weeks and the last
one are read again, never twice in a row.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..energy.adapters.storage import save_json
from ..energy.sdk.values import instant, number

_LOGGER = logging.getLogger(__name__)
BASE = 'https://www.smard.de/app/chart_data'
# Series: (filter of SMARD, region, lowest and highest value accepted). Prices in EUR/MWh, generation in MWh per hour.
SERIES = {'prices': (4169, 'DE-LU', -1000., 10000.), 'solar': (4068, 'DE', 0., 200000.)}
FILE = 'market_prices.json'
# A year and a few days, so that the first full day of the year is there as well.
WINDOW = timedelta(days=370)
# Automatic loading once a day; a click of the person may try again after a few minutes.
DAY, AGAIN = timedelta(days=1), timedelta(minutes=5)
TIMEOUT_S, MAX_BYTES, PARALLEL = 20, 2 * 1024 * 1024, 4
# Entries of an answer beyond any real one.
MAX_WEEKS, MAX_VALUES = 5000, 200
HOUR_MS, WEEK_MS = 3600 * 1000, 7 * 86400 * 1000


def weeks_of(answer):
    """The week starts in ms of an index file, checked."""
    weeks = answer.get('timestamps') if isinstance(answer, dict) else None
    if (not isinstance(weeks, list) or not 0 < len(weeks) <= MAX_WEEKS
            or any(type(week) is not int or week <= 0 for week in weeks)):
        raise ValueError('Invalid index of the exchange prices')
    return sorted(set(weeks))


def values_of(answer, low, high):
    """``{hour since 1970: value}`` of a week file, checked strictly."""
    series = answer.get('series') if isinstance(answer, dict) else None
    if not isinstance(series, list) or len(series) > MAX_VALUES:
        raise ValueError('Invalid week of exchange prices')
    result = {}
    for pair in series:
        if not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int or pair[0] % HOUR_MS:
            raise ValueError('Invalid week of exchange prices')
        if pair[1] is None:
            continue
        value = None if isinstance(pair[1], bool) or isinstance(pair[1], str) else number(pair[1])
        if value is None or not low <= value <= high:
            raise ValueError('Exchange price out of range')
        result[pair[0] // HOUR_MS] = value
    return result


def empty():
    return {'values': {name: {} for name in SERIES}, 'weeks': {name: set() for name in SERIES},
            'attempted': None, 'failed': False}


def parsed(stored):
    """The content of the file, everything unreadable left out."""
    state = empty()
    if not isinstance(stored, dict):
        return state
    for name, (_, _, low, high) in SERIES.items():
        rows = (stored.get('values') or {}).get(name)
        for row in rows if isinstance(rows, list) else ():
            if (isinstance(row, list) and len(row) == 2 and type(row[0]) is int and number(row[1]) is not None
                    and low <= number(row[1]) <= high):
                state['values'][name][row[0]] = number(row[1])
        weeks = (stored.get('weeks') or {}).get(name)
        state['weeks'][name] = {week for week in weeks if type(week) is int} if isinstance(weeks, list) else set()
    state['attempted'] = instant(stored.get('attempted'))
    state['failed'] = stored.get('failed') is True
    return state


class MarketPrices:
    def __init__(self, hass, directory):
        self.hass, self.directory = hass, directory
        self.state = None

    def path(self):
        return self.directory / FILE

    def read(self):
        try:
            return parsed(json.loads(self.path().read_text(encoding='utf-8')))
        except (OSError, ValueError, AttributeError, TypeError):
            return empty()

    async def load(self):
        """The stored values, read once."""
        if self.state is None:
            self.state = await self.hass.async_add_executor_job(self.read)
        return self.state

    def available(self):
        return bool(self.state and self.state['values']['prices'] and self.state['values']['solar'])

    def failed(self):
        return bool(self.state and self.state['failed'])

    def hours(self, name):
        """``{hour (UTC): value}``; prices in EUR/kWh (executor)."""
        factor = .001 if name == 'prices' else 1.
        values = self.state['values'][name] if self.state else {}
        return {datetime.fromtimestamp(hour * 3600, timezone.utc): value * factor for hour, value in values.items()}

    def due(self, now, manual=False):
        attempted = self.state and self.state['attempted']
        return attempted is None or now - attempted >= (AGAIN if manual else DAY)

    async def refresh(self, now, manual=False):
        """Read what is missing when it is due; True when new values arrived."""
        await self.load()
        if not self.due(now, manual):
            return False
        self.state['attempted'] = now
        first = int((now - WINDOW).timestamp() // 3600)
        try:
            fetched = await self.fetch(first, int(now.timestamp() // 3600))
        except Exception as error:  # noqa: BLE001 - the old prices stay; tomorrow it tries again
            cause = error.exceptions[0] if isinstance(error, ExceptionGroup) else error
            _LOGGER.warning('what_if market_failed: %s', type(cause).__name__)
            self.state['failed'] = True
            await self.save()
            return False
        changed = False
        for name, (values, weeks) in fetched.items():
            kept = self.state['values'][name]
            changed = changed or any(kept.get(hour) != value for hour, value in values.items())
            kept.update(values)
            self.state['values'][name] = {hour: value for hour, value in kept.items() if hour >= first}
            self.state['weeks'][name] = {week for week in self.state['weeks'][name] | weeks
                                         if week >= first * HOUR_MS - WEEK_MS}
        self.state['failed'] = False
        await self.save()
        return changed

    async def fetch(self, first, last):
        """``{name: ({hour: value}, {week in ms})}`` of the weeks that touch the hours and are missing or newest."""
        session = async_get_clientsession(self.hass)
        limit = asyncio.Semaphore(PARALLEL)

        async def get(path):
            async with limit:
                async with asyncio.timeout(TIMEOUT_S):
                    async with session.get(f'{BASE}/{path}') as response:
                        response.raise_for_status()
                        body = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            body.extend(chunk)
                            if len(body) > MAX_BYTES:
                                raise ValueError('Answer of the exchange prices too large')
            return json.loads(bytes(body))

        result = {}
        for name, (series, region, low, high) in SERIES.items():
            weeks = weeks_of(await get(f'{series}/{region}/index_hour.json'))
            wanted = [week for week, following in zip(weeks, weeks[1:] + [weeks[-1] + WEEK_MS])
                      if following > first * HOUR_MS and week <= last * HOUR_MS]
            known = self.state['weeks'][name]
            again = {max(known, default=None), wanted[-1] if wanted else None}
            wanted = [week for week in wanted if week not in known or week in again]
            # A week that fails stops the others.
            async with asyncio.TaskGroup() as group:
                answers = [group.create_task(get(f'{series}/{region}/{series}_{region}_hour_{week}.json'))
                           for week in wanted]
            values = {}
            for answer in answers:
                values.update(values_of(answer.result(), low, high))
            result[name] = ({hour: value for hour, value in values.items() if first <= hour <= last}, set(wanted))
        return result

    async def save(self):
        stored = {'values': {name: sorted(self.state['values'][name].items()) for name in SERIES},
                  'weeks': {name: sorted(self.state['weeks'][name]) for name in SERIES},
                  'attempted': self.state['attempted'] and self.state['attempted'].isoformat(),
                  'failed': self.state['failed']}
        try:
            await self.hass.async_add_executor_job(save_json, self.path(), stored)
        except OSError as error:
            _LOGGER.warning('what_if store_failed: %s', type(error).__name__)

    async def clear(self):
        """Forget the prices; they are loaded again only after another click."""
        self.state = empty()
        await self.hass.async_add_executor_job(lambda: self.path().unlink(missing_ok=True))
