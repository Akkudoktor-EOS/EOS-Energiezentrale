"""Power of the last commands, compared with what a grid reading can already contain.

Devices and grid meter report at different times. Shortly after a command one of them may show
the new power and the other one still the old. Counting both as simultaneous would spend the
same import twice. Every estimate here errs towards less free import. No device or network
access here; docs/DOCS.md shows the time line.
"""
from collections import deque
from datetime import timedelta
from math import ceil

from ..model.domain import GRID_CHARGE_HOLD_S

# A reading contains a new power this long after the command.
GRID_FEEDBACK_S = 10
# A grid reading that rose by the new power within this margin already contains it.
GRID_RISE_MARGIN_W = 100


def reflects(sample, since):
    """Whether a reading of time ``sample`` contains the effect of a command at ``since``."""
    return since is None or sample is not None and (sample - since).total_seconds() >= GRID_FEEDBACK_S


class PowerTrace:
    """The last readings of one device, to know its power at the time of a grid reading."""

    # Enough for a grid reading of the greatest usable age (45 s) and GRID_FEEDBACK_S before it, with
    # one device reading per 5 s cycle.
    def __init__(self, size=16):
        self.readings = deque(maxlen=size)

    def observe(self, watts, sample):
        if watts is None or sample is None or self.readings and self.readings[-1][0] >= sample:
            return
        self.readings.append((sample, watts))

    def at(self, moment):
        """Power last reported at or before ``moment``, None if unknown."""
        if moment is None:
            return None
        return next((watts for sample, watts in reversed(self.readings) if sample <= moment), None)

    def settling(self, moment):
        """Powers a grid reading of time ``moment`` may show: it can lag by ``GRID_FEEDBACK_S``."""
        if moment is None or not self.readings:
            return []
        start = moment - timedelta(seconds=GRID_FEEDBACK_S)
        earlier = [watts for sample, watts in self.readings if sample <= start][-1:]
        return (earlier + [watts for sample, watts in self.readings if start < sample <= moment]
                or [self.readings[0][1]])


def metered_power(watts, measured_at, grid_at, *, since, before_w, reduced_at, target_w,
                  trace=None, grid_rise_w=None):
    """Part of a measured power that the grid reading surely contains and a command may reuse.

    - A device reading newer than the grid reading may show a change the grid reading lacks:
      only the power reported by the time of the grid reading counts (``trace``).
    - After a rise at ``since`` the grid reading may still show the power before it, unless it
      rose by the new power itself (``grid_rise_w``, the change since the command).
    - After a reduction at ``reduced_at`` to ``target_w`` the device may still report the
      former power, the grid meter no longer; this holds until a device reading after it.
    """
    if watts is None:
        return None
    if measured_at is not None and grid_at is not None and measured_at > grid_at:
        contained = trace.at(grid_at) if trace is not None else None
        watts = min(watts, before_w if contained is None else contained)
    if not reflects(grid_at, since):
        rose = (grid_rise_w is not None and grid_at is not None and grid_at >= since
                and grid_rise_w >= watts - before_w - GRID_RISE_MARGIN_W)
        if not rose:
            watts = min(watts, before_w)
    if target_w is not None and not reflects(measured_at, reduced_at):
        watts = min(watts, target_w)
    return watts


class StoragePower:
    """Grid charging and permitted discharge of the shared storage with the values before them."""

    def __init__(self):
        # Commanded grid charging power, time of its last rise, measured power and grid
        # reading before it.
        self.charge_w, self.charge_since, self.charge_before_w, self.charge_grid_w = 0, None, 0, None
        # Time and power of the last confirmed reduction, and time of the current storage reading.
        self.reduced_at = self.reduced_w = self.measured_at = None
        # Charging and discharging power the storage reported recently, see PowerTrace.
        self.trace, self.discharge_trace = PowerTrace(), PowerTrace()
        # Permitted discharge (None: the storage decides), time of its last cut, discharge, charge
        # and grid reading before it.
        self.allowed_w, self.discharge_since, self.discharge_before_w = None, None, 0
        self.discharge_charge_w, self.discharge_grid_w = 0, None
        # A rise or cut that was sent but not confirmed yet; its command may be repeated.
        self.charge_pending = self.discharge_pending = False
        # Time of the last change of the grid charging power, see changed_seconds.
        self.charge_changed_at = None
        self.cycle_at = None

    def begin_cycle(self, now):
        """Commands keep their age when the system clock goes back, instead of lying in the future.

        Vehicle controllers of a fleet share this object: a second call with the same time does nothing."""
        if self.cycle_at is not None and now < self.cycle_at:
            by = self.cycle_at - now
            for name in ('charge_since', 'charge_changed_at', 'discharge_since', 'reduced_at'):
                if (moment := getattr(self, name)) is not None:
                    setattr(self, name, moment - by)
            self.trace, self.discharge_trace = PowerTrace(), PowerTrace()
        self.cycle_at = now

    def state(self):
        """The command state without the readings, see ``withdraw``."""
        return {key: value for key, value in vars(self).items() if key not in {'trace', 'discharge_trace'}}

    def withdraw(self, state):
        """Undo ``sending`` of a command the storage refused before writing anything."""
        vars(self).update(state)

    @staticmethod
    def _targets(command):
        charge = command.charge_w if command is not None and command.mode == 'grid_charge' else 0
        return charge, None if command is None else command.discharge_w

    def observe(self, charge, sample, discharge=None, discharge_sample=None):
        """The storage reading of this cycle."""
        self.measured_at = sample
        self.trace.observe(charge, sample)
        self.discharge_trace.observe(discharge, discharge_sample or sample)

    def sending(self, command, now, sample, charge, discharge, grid=None):
        """Before a command: more import counts at once, as it may arrive without an answer."""
        target, allowed = self._targets(command)
        if target > self.charge_w:
            before = self.metered_charge(charge, sample, grid) or 0
            self.charge_w, self.charge_since, self.charge_before_w = target, now, before
            self.charge_grid_w = grid
            self.charge_pending = True
            self.charge_changed_at = now
        elif self.charge_pending:
            # Repeated: the power may have changed since the first attempt.
            self.charge_before_w = min(self.charge_before_w, charge or 0)
        if allowed is not None and (self.allowed_w is None or allowed < self.allowed_w):
            before = self.metered_discharge(discharge, sample, charge, grid) or 0
            self.allowed_w, self.discharge_since, self.discharge_before_w = allowed, now, before
            self.discharge_charge_w, self.discharge_grid_w = charge or 0, grid
            self.discharge_pending = True
        elif self.discharge_pending:
            self.discharge_before_w = max(self.discharge_before_w, discharge or 0)

    def confirmed(self, command, now=None):
        """After a command: less import counts only once the storage confirmed it.

        A pending change took effect by ``now``, perhaps only with a repeated command; the grid
        reading follows from then on."""
        target, allowed = self._targets(command)
        if now is not None:
            self.charge_since = now if self.charge_pending else self.charge_since
            self.charge_changed_at = now if self.charge_pending else self.charge_changed_at
            self.discharge_since = now if self.discharge_pending else self.discharge_since
        self.charge_pending = self.discharge_pending = False
        if target < self.charge_w:
            self.charge_w, self.reduced_at, self.reduced_w = target, now, target
            self.charge_changed_at = now
            if not target:
                self.charge_since, self.charge_before_w, self.charge_grid_w = None, 0, None
        if allowed is None or self.allowed_w is not None and allowed > self.allowed_w:
            self.allowed_w = allowed

    def changed_seconds(self, now):
        """Seconds since the grid charging power last changed, None if it never did."""
        if self.charge_changed_at is None or now is None:
            return None
        return max(0, (now - self.charge_changed_at).total_seconds())

    def metered_charge(self, charge, sample, grid=None):
        """Part of the measured charging power that the grid reading ``grid`` of time ``sample``
        surely contains."""
        rise = grid - self.charge_grid_w if grid is not None and self.charge_grid_w is not None else None
        return metered_power(charge, self.measured_at, sample, since=self.charge_since,
                             before_w=self.charge_before_w, reduced_at=self.reduced_at,
                             target_w=self.reduced_w, trace=self.trace, grid_rise_w=rise)

    def withdrawn(self, discharge, sample):
        """Discharge in the grid reading that the last command no longer allows."""
        return 0 if self.allowed_w is None else max(0, (self.metered_discharge(discharge, sample) or 0) - self.allowed_w)

    def metered_discharge(self, discharge, sample, charge=None, grid=None):
        """Discharge that lowers the grid reading, even if the storage has stopped it by now.

        A reading ``grid`` that rose since the cut by the former discharge, and by the charging
        power that followed it, no longer contains the discharge (fast meters)."""
        if discharge is None or reflects(sample, self.discharge_since):
            return discharge
        if (grid is not None and self.discharge_grid_w is not None and sample is not None
                and sample >= self.discharge_since):
            change = (self.discharge_before_w - discharge
                      + max(0, max(charge or 0, self.charge_w) - self.discharge_charge_w))
            if grid - self.discharge_grid_w >= change - GRID_RISE_MARGIN_W:
                return discharge
        return max(discharge, self.discharge_before_w)

    def shaving_net(self, discharge, charge, sample, commanded=True):
        """Least and greatest discharge minus charging power the grid reading can contain.

        While meter and storage may still show different states, a change of the storage must neither
        look like new import nor like the end of a peak: peak shaving holds its value for minutes.
        ``commanded`` False: the storage does not follow the commands (shadow mode), only its own
        readings count."""
        if discharge is None or charge is None:
            return None
        discharges, charges = self.discharge_trace.settling(sample), self.trace.settling(sample)
        least = min(discharges, default=discharge)
        if commanded and self.allowed_w is not None:
            # After a cut the storage may still report its former power, the grid meter no longer.
            least = min(least, self.allowed_w)
        return (least - max(charges, default=charge),
                max(discharges, default=discharge) - min(charges, default=charge))


# The discharge permitted for peak shaving is a multiple of this.
PEAK_SHAVING_STEP_W = 100


class PeakShavingHold:
    """Discharge permitted to keep the import below a threshold, without following every reading.

    More import is covered as soon as the readings prove it. Less discharge, also the end of peak
    shaving, only follows ``GRID_CHARGE_HOLD_S`` after the last change: every new limit is a device command, and near
    the threshold the storage would switch its mode all the time. The value only holds for the
    instruction and thresholds it was found with, see ``follow``.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        """The storage was handed back: the next control starts without a held value."""
        self.watts, self.changed_at, self.basis = 0, None, None

    def follow(self, order, grid_limit_w, commanded=True):
        """Before ``permit`` in every cycle: another instruction or threshold ends the held value.

        A new plan with the same instruction keeps it. ``commanded`` False: shadow mode, whose value
        is none for the storage once it is controlled."""
        basis = None if order is None else (order.mode, order.factor, order.discharge_ceiling,
                                            order.peak_shaving_w, grid_limit_w, commanded)
        if basis != self.basis:
            self.watts, self.changed_at, self.basis = 0, None, basis

    def permit(self, required, possible=None, most=None, *, clock):
        """Permitted discharge for ``required`` W above the threshold at the monotonic time ``clock``.

        ``possible`` is what may be needed as long as the readings do not agree yet, by default
        ``required``: the value never falls below it. A held value above ``most`` ends at once."""
        needed, lowest = (max(0, ceil(watts / PEAK_SHAVING_STEP_W) * PEAK_SHAVING_STEP_W)
                          for watts in (required, required if possible is None else possible))
        held = (self.changed_at is not None and clock - self.changed_at < GRID_CHARGE_HOLD_S
                and (most is None or self.watts <= most))
        if needed > self.watts:
            self.watts, self.changed_at = needed, clock
        elif lowest < self.watts and not held:
            self.watts, self.changed_at = lowest, clock
        return self.watts
