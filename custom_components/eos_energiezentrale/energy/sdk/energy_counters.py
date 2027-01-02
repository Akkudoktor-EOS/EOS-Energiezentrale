"""Optional energy counters of a device plugin: cumulative kWh that only ever rise.

They are kept apart from the power measurements: a missing counter is no device problem, never
a notice and never a reason to stop control. A plugin names its counters in ``counter_keys`` and
returns them in ``counters`` of its reading; ``CounterPoll`` reads them less often than the power.
"""
from collections.abc import Mapping
from datetime import datetime, timedelta
import logging

from .contracts import Measurement, PluginContractError
from .sanitiser import bounded

_LOGGER = logging.getLogger(__name__)

COUNTER_KEYS = frozenset(('solar', 'grid_import', 'grid_export', 'battery_charge', 'battery_discharge', 'car', 'heat'))
COUNTER_INTERVAL_S = 60
# A failed read may have cost a control cycle its time. A single missed answer is tried again with the next regular
# read; after a further failure the next attempt waits longer, and twice as long after each further one: a device
# that never answers for its counters is asked once an hour in the end. Only an answer this long after the last
# failure makes the next one a single missed answer again: a device that answers now and then costs no more.
COUNTER_RETRY_S = 900
COUNTER_RETRY_MAX_S = 3600
COUNTER_MAX_AGE_S = 600
COUNTER_MAX_KWH = 1e9


class CounterReused(ValueError):
    """One counter entered for two energies: it would correct both with the same sum."""


def checked_counters(values, declared, now):
    """Declared counters with a valid value and time; anything unusable is left out, never zero."""
    if not isinstance(values, Mapping) or values.keys() - (set(declared) & COUNTER_KEYS):
        raise PluginContractError("Undeclared plugin energy counters")
    result = {}
    for key, item in values.items():
        if not isinstance(item, Measurement):
            raise PluginContractError("Invalid plugin energy counter")
        value, stamp = bounded(item.value, 0, COUNTER_MAX_KWH), item.sample
        if (value is not None and isinstance(stamp, datetime) and stamp.utcoffset() is not None
                and 0 <= (now - stamp).total_seconds() < COUNTER_MAX_AGE_S):
            result[key] = Measurement(value, stamp)
    return result


class CounterPoll:
    """Reads counters once per ``COUNTER_INTERVAL_S``; a failure never reaches the device reading.

    ``collect`` should ask the device once: it answers for its power in the same cycle, so a second attempt only
    costs the cycle more time (``ModbusTCP.read`` with ``retry=False``)."""

    def __init__(self, name):
        self.name = name
        self.values = {}
        self.at = self.wait = None
        self.failed = False
        self.failure = None  # time of the last failed read
        self.retry = COUNTER_INTERVAL_S

    def missed(self, now):
        """Whether the read of this cycle failed: further counters of the same device then wait for the next one,
        so that one cycle loses one timeout at most."""
        return self.failed and self.at == now

    def read(self, now, collect):
        """``collect`` returns {counter: kWh or None}; in between the last values keep their time."""
        if self.at is not None and timedelta(0) <= now - self.at < self.wait:
            return self.values
        self.at, self.wait = now, timedelta(seconds=COUNTER_INTERVAL_S)
        try:
            self.values = {key: Measurement(value, now) for key, value in collect().items() if value is not None}
        except (OSError, ValueError) as error:
            self.values, self.wait, self.failure = {}, timedelta(seconds=self.retry), now
            self.retry = min(max(2 * self.retry, COUNTER_RETRY_S), COUNTER_RETRY_MAX_S)
            if not self.failed:
                _LOGGER.info('Energy counters not readable: plugin=%s exception=%s', self.name, type(error).__name__)
            self.failed = True
        else:
            if self.failed:
                _LOGGER.info('Energy counters readable again: plugin=%s', self.name)
            self.failed = False
            if self.failure is None or not timedelta(0) <= now - self.failure < timedelta(seconds=COUNTER_RETRY_MAX_S):
                self.retry = COUNTER_INTERVAL_S
        return self.values
