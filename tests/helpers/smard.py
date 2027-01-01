"""Answers like those of smard.de with invented values, for the weeks up to a given time."""
import asyncio
from datetime import datetime, timedelta, timezone
import json

from custom_components.eos_energiezentrale.bridge import market_prices

HOUR_MS, WEEK_MS = 3600 * 1000, 7 * 86400 * 1000


def week(start, name, value=None):
    """A week file: invented prices around 80 EUR/MWh, invented generation at midday."""
    rows = []
    for index in range(168):
        hour = index % 24
        usual = 80. + hour if name == 'prices' else max(0., 30000. - 5000 * abs(hour - 12))
        rows.append([start + index * HOUR_MS, value if value is not None else usual])
    return {'series': rows}


class Answer:
    def __init__(self, content, status=200, delay=0.):
        self.body = content if isinstance(content, bytes) else json.dumps(content).encode()
        self.status, self.delay = status, delay
        self.content = self

    async def __aenter__(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise OSError(f'status {self.status}')

    async def iter_chunked(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]


class Smard:
    """Both series from 56 weeks before ``until`` on; one path may be replaced."""

    def __init__(self, until=None):
        last = (until or datetime.now(timezone.utc)) + timedelta(days=4)
        monday = last - timedelta(days=last.weekday())
        start = datetime(monday.year, monday.month, monday.day, tzinfo=timezone.utc) - timedelta(hours=2)
        self.weeks = [int((start - timedelta(weeks=back)).timestamp()) * 1000 for back in range(55, -1, -1)]
        self.paths = []
        self.replaced = {}

    def get(self, url):
        path = url.removeprefix(market_prices.BASE + '/')
        self.paths.append(path)
        for part, answer in self.replaced.items():
            if part in path:
                return answer
        name = 'prices' if path.startswith('4169/') else 'solar'
        if path.endswith('index_hour.json'):
            return Answer({'timestamps': self.weeks})
        return Answer(week(int(path.rsplit('_', 1)[1].removesuffix('.json')), name))
