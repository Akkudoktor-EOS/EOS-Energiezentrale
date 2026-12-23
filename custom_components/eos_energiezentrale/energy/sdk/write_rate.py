"""How often the settings of a storage inverter are written.

Many inverters keep every written setting in permanent memory, which wears out. Each storage plugin
states its limit (``BatteryDriver.write_limit``); the writes are counted per setting, shown in the panel
and slow down the planned powers while a setting is written too often. Counts live in memory only.
"""
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import logging
import re
from threading import Lock

_LOGGER = logging.getLogger(__name__)
SETTING = re.compile(r'[a-z0-9_]{1,40}\Z')
#: Days of counts kept, writes remembered for the last hour and different settings counted per day.
DAYS = 7
HOUR_WRITES = 10000
SETTINGS = 64
HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class WriteLimit:
    """What a plugin states about the settings it writes.

    ``source``: what the manufacturer says, or that nothing is stated. ``per_day``: writes of one setting per
    day; 48 is twice the pace of an hourly plan. ``transient``: settings held in RAM or control values with an
    expiry that the plugin must renew; they are counted, but have no limit.
    """
    source: str
    per_day: int = 48
    transient: frozenset[str] = frozenset()


class WriteRate:
    """Writes per setting of one inverter: today (local day), in the last 60 minutes and per day."""

    def __init__(self, limit, plugin):
        self.limit, self.plugin = limit, plugin
        #: Returns the time zone of the local day, None for UTC.
        self.zone = lambda: None
        self.clock = lambda: datetime.now(timezone.utc)
        self._since = None
        self._days = {}
        self._recent = deque(maxlen=HOUR_WRITES)
        self._warned = {}
        self._lock = Lock()

    def _day(self, now):
        zone = self.zone()
        return now.astimezone(zone if isinstance(zone, tzinfo) else timezone.utc).date().isoformat()

    def _trim(self, now):
        if self._since is None or now < self._since:
            self._since = now
        while self._recent and now - self._recent[0][0] >= HOUR:
            self._recent.popleft()

    def count(self, setting, now=None):
        """Count one write of ``setting``; a name outside ``[a-z0-9_]{1,40}`` is not counted."""
        if not isinstance(setting, str) or not SETTING.match(setting):
            return
        now = now or self.clock()
        with self._lock:
            self._trim(now)
            day = self._day(now)
            today = self._days.setdefault(day, Counter())
            if setting not in today and len(today) >= SETTINGS:
                return
            today[setting] += 1
            count = today[setting]
            for old in sorted(self._days)[:-DAYS]:
                del self._days[old]
            self._recent.append((now, setting))
            warn = (setting not in self.limit.transient and count > self.limit.per_day
                    and self._warned.get(setting) != day)
            if warn:
                self._warned[setting] = day
        if warn:
            _LOGGER.warning('%s setting written %d times today: setting=%s limit=%d; many inverters keep written '
                            'settings in permanent memory, which wears out: check what changes it',
                            self.plugin, count, setting, self.limit.per_day)

    def _over(self, today):
        return any(count > self.limit.per_day for key, count in today.items() if key not in self.limit.transient)

    def over_limit(self, now=None):
        """True when a setting with a limit was written more often than that today."""
        now = now or self.clock()
        with self._lock:
            return self._over(self._days.get(self._day(now), {}))

    def view(self, now=None):
        """The counts for the snapshot; ``today`` and ``hour`` only sum the settings with a limit."""
        now = now or self.clock()
        with self._lock:
            self._trim(now)
            today = self._days.get(self._day(now), Counter())
            hour = Counter(setting for _, setting in self._recent)
            transient, limit = self.limit.transient, self.limit.per_day
            rows = [{'key': key, 'today': today[key], 'hour': hour[key], 'transient': key in transient,
                     'over_limit': key not in transient and today[key] > limit}
                    for key in sorted(set(today) | set(hour), key=lambda key: (-today[key], key))]
            return {'since': self._since.isoformat(), 'limit': limit,
                    'today': sum(row['today'] for row in rows if not row['transient']),
                    'hour': sum(row['hour'] for row in rows if not row['transient']),
                    'over_limit': self._over(today), 'settings': rows,
                    'days': {day: dict(counts) for day, counts in sorted(self._days.items())}}
