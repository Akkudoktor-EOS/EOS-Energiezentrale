"""Measured values the Energiezentrale owns, written to the EOS measurement store.

EOS takes the initial SoC of every battery and electric vehicle for its optimisation from the
measurement "<device_id>-soc-factor" and assumes 0 % without a fresh value. Charge and
discharge power describe the device's operating point. Only values this integration has
validated are sent; a missing or invalid value is never replaced by zero.
"""
from dataclasses import dataclass
import logging
from math import isfinite

_LOGGER = logging.getLogger(__name__)

# Every key is refreshed at least this often, so EOS always finds a recent value.
SYNC_INTERVAL_S = 60
# A SoC change of at least this factor is sent at once (one percentage point).
SOC_STEP = 0.01
# The accepted keys follow the EOS device configuration; re-read them now and then.
KEYS_INTERVAL_S = 900


@dataclass(frozen=True)
class Sample:
    key: str
    value: float


def device_samples(resource, *, soc=None, charge_w=None, discharge_w=None):
    """EOS measurement samples of one battery or vehicle resource from validated readings.

    ``soc`` is in percent (0–100); EOS stores it as a factor. Powers are in W and not negative.
    """
    if not isinstance(resource, str) or not resource:
        return []
    result = []
    if _finite(soc) and 0 <= soc <= 100:
        result.append(Sample(f'{resource}-soc-factor', round(soc / 100, 4)))
    for suffix, watts in (('charge-power-w', charge_w), ('discharge-power-w', discharge_w)):
        if _finite(watts) and watts >= 0:
            result.append(Sample(f'{resource}-{suffix}', round(watts, 1)))
    return result


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def timed_out(error):
    """A request that got no answer in time, also when urllib wraps the timeout."""
    return isinstance(error, TimeoutError) or isinstance(getattr(error, 'reason', None), TimeoutError)


class MeasurementSync:
    """Send due samples to EOS; keys EOS does not know are skipped and reported once."""

    def __init__(self):
        self.keys = None
        self.keys_at = None
        self.supported = None
        self.missing = frozenset()
        self.sent = {}
        self.metered = {}  # key -> time of the last meter reading EOS has
        self.sent_at = None
        self.failed_at = None
        self.deferred_at = None

    def due(self, sample, clock):
        previous = self.sent.get(sample.key)
        if previous is None:
            return True
        value, at = previous
        if clock - at >= SYNC_INTERVAL_S:
            return True
        return sample.key.endswith('-soc-factor') and abs(sample.value - value) >= SOC_STEP

    def sync(self, eos, samples, now, clock, calculating=False, meters=None):
        """Return True after sending, False when EOS has no measurement API, None when idle.

        ``meters`` ({key: (time, kWh)}) are the energy meters (``eos/meters.py``). Each goes to EOS with the time
        its reading belongs to, and only while EOS lists its key: the user may have left the energy to another meter.

        Once one value is due, all known values go to EOS in one call. Errors propagate and
        concern the whole call: the next attempt waits one interval, so a failing EOS is not
        flooded every control cycle. While EOS reports a running calculation (``calculating``),
        a timeout only postpones the values: it is no failure, they are tried again after one
        interval, so that a long calculation leaves no gap, and at once when it ends, because
        EOS takes them at the start of its next one.
        """
        if getattr(eos, 'external', False) is True:
            return None  # Another tool feeds this EOS.
        if self.deferred_at is not None:
            if calculating and clock - self.deferred_at < SYNC_INTERVAL_S:
                return None
            self.deferred_at = None
        elif self.failed_at is not None and clock - self.failed_at < SYNC_INTERVAL_S:
            return None
        try:
            return self._sync(eos, samples, now, clock, meters or {})
        except Exception as error:
            if calculating and timed_out(error):
                self.deferred_at = clock
                _LOGGER.debug('EOS measurements postponed while EOS calculates: exception=%s', type(error).__name__)
                return None
            self.failed_at = clock
            raise

    def _sync(self, eos, samples, now, clock, meters):
        if self.keys_at is None or clock - self.keys_at >= KEYS_INTERVAL_S:
            keys = eos.measurement_keys()
            self.keys_at = clock
            # Only a key set counts; None (or anything else) means EOS offers no measurement API.
            supported = isinstance(keys, (set, frozenset))
            if supported != self.supported and not supported:
                _LOGGER.info('EOS measurement API unavailable (eos_measurements_unsupported); SoC is not sent to EOS')
            self.supported, self.keys = supported, frozenset(keys) if supported else frozenset()
        self.failed_at = None
        if not self.supported:
            return False
        missing = frozenset(sample.key for sample in samples if sample.key not in self.keys)
        if missing != self.missing:
            if missing:
                # Keys are built from configured EOS resource ids, never from measured values.
                _LOGGER.info('EOS measurement keys not configured in EOS (eos_measurement_keys_missing): %s', ', '.join(sorted(missing)))
            self.missing = missing
        known = [sample for sample in samples if sample.key in self.keys]
        done = None
        if any(self.due(sample, clock) for sample in known):
            eos.put_measurements({sample.key: sample.value for sample in known}, now)
            self.sent.update((sample.key, (sample.value, clock)) for sample in known)
            done = True
        for at in sorted({at for at, _ in meters.values()}):
            values = {key: kwh for key, (stamp, kwh) in meters.items() if stamp == at and key in self.keys
                      and (key not in self.metered or abs((at - self.metered[key]).total_seconds()) >= SYNC_INTERVAL_S)}
            if values:
                eos.put_measurements(values, at)
                self.metered.update(dict.fromkeys(values, at))
                done = True
        if done:
            self.sent_at = now
        return done

    def diagnostics(self):
        """Which keys are sent, which EOS does not know; no values."""
        return {'supported': self.supported, 'keys': sorted({*self.sent, *self.metered}), 'missing': sorted(self.missing),
                'sent_at': self.sent_at.isoformat() if self.sent_at else None}
