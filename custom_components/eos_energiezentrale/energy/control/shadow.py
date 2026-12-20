"""Shadow mode (Probebetrieb): a control area computes everything and writes nothing.

The commands a driver would send to Home Assistant are recorded instead, so that they can be
compared with another control running next to this one. ``ShadowState`` is the only place that
says which areas are in shadow mode; ``AreaAdapter`` consults it at every single write.
"""
from collections import deque
from datetime import datetime, timezone
from math import isfinite
from threading import Lock

# Request value of ``Controller.set_control`` next to True (on) and False (off).
SHADOW = 'shadow'
# Commands kept per area, in memory only.
RING_SIZE = 100
# Entities of one recorded command, and the length of what is kept of a value or an entity ID.
MAX_WRITES = 12
MAX_TEXT = 64
# Longest state of a sensor and the part of an entity ID or mode shown in it.
MAX_STATE = 255
MAX_NAME = 28


def writes_through_home_assistant(driver):
    """Whether every write of ``driver`` goes through its Home Assistant adapter.

    Only then shadow mode can hold the writes back. A plugin with a transport of its own
    (Modbus, HTTP, OCPP) never declares it, so shadow mode is refused for it, unless it declares
    ``shadow_capable``: it then asks its ``AreaAdapter`` (``hold``) before every write of its own
    and does nothing else while the area is in shadow mode.
    """
    return (getattr(driver, 'writes_via_home_assistant', False) is True
            or getattr(driver, 'shadow_capable', False) is True)


def _text(value):
    if isinstance(value, bool):
        return 'on' if value else 'off'
    if isinstance(value, float) and isfinite(value) and value == int(value):
        value = int(value)
    return str(value)[:MAX_TEXT]


def short_text(command):
    """A recorded command in one line of at most 255 characters (the limit of a state in Home Assistant).

    ``<mode> · <entity without domain>=<value>, ...``; the entities are in full in ``writes``."""
    parts = [f"{entity.split('.', 1)[-1][-MAX_NAME:]}={value}" for entity, value in command['writes'].items()]
    text = ', '.join(parts)
    if command.get('mode'):
        text = f"{str(command['mode'])[:MAX_NAME]} · {text}"
    return text if len(text) <= MAX_STATE else text[:MAX_STATE - 1] + '…'


class ShadowState:
    """Areas in shadow mode and the commands recorded for them.

    ``areas`` is read by the writing threads and replaced only by the controller under its
    lock, never emptied in place by anyone else.
    """

    def __init__(self, areas=()):
        self.areas = set(areas)
        self._lock = Lock()
        self._pending = {}
        self._ring = {}
        self._cycle = {}
        self._version = {}

    def active(self, area):
        return area in self.areas

    def record(self, area, entity, value):
        """A write that was held back; collected until the cycle ends (``close``)."""
        with self._lock:
            pending = self._pending.setdefault(area, {})
            entity = str(entity)[:MAX_TEXT * 2]
            if entity in pending or len(pending) < MAX_WRITES:
                pending[entity] = _text(value)

    def note(self, area, event, now=None):
        """An event of the area without a write, e.g. a confirmation that cannot arrive."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            self._append(area, {'event': event, 'writes': {}}, now)

    def close(self, area, now, mode=None):
        """End of a control cycle: the writes of the cycle form one command of the area."""
        with self._lock:
            writes = self._pending.pop(area, {})
            self._cycle[area] = (now, len(writes))
            if writes:
                self._append(area, {'mode': None if mode is None else str(mode)[:MAX_TEXT], 'writes': writes}, now)

    def _append(self, area, entry, now):
        ring = self._ring.setdefault(area, deque(maxlen=RING_SIZE))
        last = ring[-1] if ring else None
        if last is not None and all(last.get(key) == value for key, value in entry.items()):
            last['count'] += 1
            last['last'] = now.isoformat()
        else:
            ring.append({**entry, 'at': now.isoformat(), 'last': now.isoformat(), 'count': 1})
        self._version[area] = self._version.get(area, 0) + 1

    def _last(self, area):
        return next((item for item in reversed(self._ring.get(area, ())) if item['writes']), None)

    def last(self, area):
        """The latest command with writes, or None."""
        with self._lock:
            item = self._last(area)
            return dict(item, writes=dict(item['writes'])) if item else None

    def view(self, area, *, commands=True):
        with self._lock:
            ring = self._ring.get(area, ())
            cycle = self._cycle.get(area)
            last = self._last(area)
            result = {'version': self._version.get(area, 0),
                      'cycle_at': cycle[0].isoformat() if cycle else None,
                      'cycle_writes': cycle[1] if cycle else None,
                      # Changes only with the wanted command, not with every cycle: this is what the sensor
                      # of the area publishes, and the recorder stores every change of it.
                      'last': {'text': short_text(last), 'mode': last.get('mode'), 'at': last['at'],
                               'writes': dict(last['writes'])} if last else None}
            if commands:
                result['commands'] = [dict(item, writes=dict(item['writes'])) for item in reversed(ring)]
            return result

    def forget(self, area):
        """Drop what was recorded for an area, e.g. when shadow mode ends."""
        with self._lock:
            for store in (self._pending, self._ring, self._cycle):
                store.pop(area, None)
            self._version[area] = self._version.get(area, 0) + 1


class AreaAdapter:
    """The Home Assistant adapter of one control area, handed to its drivers.

    Reads always go to Home Assistant. A write goes there too, unless the area is in shadow
    mode: it is recorded instead and the driver goes on as if it had been sent. Drivers never
    notice, and a confirmation is not awaited (``confirmed_state``).
    """

    def __init__(self, adapter, area, state):
        self._adapter, self._area, self._state = adapter, area, state

    @property
    def shadow(self):
        return self._state.active(self._area)

    def state(self, entity):
        return self._adapter.state(entity)

    def states(self):
        return self._adapter.states()

    def set(self, entity, value):
        if self._state.active(self._area):
            self._state.record(self._area, entity, value)
            return None
        return self._adapter.set(entity, value)

    def hold(self, key, value):
        """A write of a plugin with a transport of its own: True if it was held back (recorded
        under ``key``, the plugin's own name of the setting), False if the plugin has to send it."""
        if self._state.active(self._area):
            self._state.record(self._area, key, value)
            return True
        return False

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self._adapter, name)
