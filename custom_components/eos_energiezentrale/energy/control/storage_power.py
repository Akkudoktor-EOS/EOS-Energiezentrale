"""Power of the last commands, compared with what a grid reading can already contain.

Devices and grid meter report at different times. Shortly after a command one of them may show
the new power and the other one still the old. Counting both as simultaneous would spend the
same import twice. Every estimate here errs towards less free import. No device or network
access here; docs/DOCS.md shows the time line.
"""
from collections import deque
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

    def __init__(self, size=8):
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
        # Charging power the storage reported recently, see PowerTrace.
        self.trace = PowerTrace()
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
            self.trace = PowerTrace()
        self.cycle_at = now

    def state(self):
        """The command state without the readings, see ``withdraw``."""
        return {key: value for key, value in vars(self).items() if key != 'trace'}

    def withdraw(self, state):
        """Undo ``sending`` of a command the storage refused before writing anything."""
        vars(self).update(state)

    @staticmethod
    def _targets(command):
        charge = command.charge_w if command is not None and command.mode == 'grid_charge' else 0
        return charge, None if command is None else command.discharge_w

    def observe(self, charge, sample):
        """The storage reading of this cycle."""
        self.measured_at = sample
        self.trace.observe(charge, sample)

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

    def shaving_discharge(self, discharge, sample, charge=None, grid=None):
        """Discharge in the grid reading for peak shaving, which holds a value that is too high.

        A storage that reports later than the meter still names its former power after a cut. Once
        the meter can show the cut, no more than the permitted discharge counts; otherwise the end
        of a discharge would look like new import and start the next one."""
        metered = self.metered_discharge(discharge, sample, charge, grid)
        if metered is None or self.allowed_w is None or metered <= self.allowed_w + GRID_RISE_MARGIN_W:
            return metered
        shown = reflects(sample, self.discharge_since)
        if not shown and None not in (grid, self.discharge_grid_w, sample) and sample >= self.discharge_since:
            change = (self.discharge_before_w - self.allowed_w
                      + max(0, max(charge or 0, self.charge_w) - self.discharge_charge_w))
            shown = grid - self.discharge_grid_w >= change - GRID_RISE_MARGIN_W
        return self.allowed_w if shown else metered


# The discharge permitted for peak shaving is a multiple of this.
PEAK_SHAVING_STEP_W = 100


class PeakShavingHold:
    """Discharge permitted to keep the import below a threshold, without following every reading.

    More import is covered at once. Less discharge, also the end of peak shaving, only follows
    ``GRID_CHARGE_HOLD_S`` after the last change: every new limit is a device command, and near
    the threshold the storage would switch its mode all the time. The value only holds for the
    instruction and thresholds it was found with, see ``follow``.
    """

    def __init__(self):
        self.watts, self.changed_at, self.basis = 0, None, None

    def follow(self, order, grid_limit_w):
        """Before ``permit`` in every cycle: another instruction or threshold ends the held value.

        A new plan with the same instruction keeps it."""
        basis = None if order is None else (order.mode, order.factor, order.discharge_ceiling,
                                            order.peak_shaving_w, grid_limit_w)
        if basis != self.basis:
            self.watts, self.changed_at, self.basis = 0, None, basis

    def permit(self, required, most=None, *, clock):
        """Permitted discharge for ``required`` W above the threshold at the monotonic time ``clock``.

        A held value above ``most`` ends at once."""
        target = max(0, ceil(required / PEAK_SHAVING_STEP_W) * PEAK_SHAVING_STEP_W)
        held = (self.changed_at is not None and clock - self.changed_at < GRID_CHARGE_HOLD_S
                and (most is None or self.watts <= most))
        if target > self.watts or target < self.watts and not held:
            self.watts, self.changed_at = target, clock
        return self.watts
