"""A vehicle that ends charging by itself just below 100 % is full.

The estimated SoC ends at ``MAX_ESTIMATED_SOC``: only the vehicle knows when it is full. Some report 100 % late or
never. Without this rule their charging release would stay, and with it the power reserved for them.
"""
from ..model.domain import MAX_ESTIMATED_SOC
from .idle import IDLE_W

# Shorter than the notice of a vehicle that does not charge (``idle.VEHICLE_IDLE_S``).
FULL_AFTER_S = 120
# Released time at the highest estimated SoC after which every vehicle counts as full: one that keeps drawing standby
# power or a wallbox that keeps waking it up never shows two minutes without power.
FULL_AT_LATEST_S = 3600
# Causes of a pause that lie with the vehicle; with any other one the wallbox makes it wait.
VEHICLE_REASONS = frozenset({None, 'unknown', 'vehicle_complete', 'vehicle_waiting'})


class FullWatch:
    """Whether the plugged-in vehicle counts as full; a new SoC source or vehicle starts a new watch.

    ``soc`` is the estimated SoC of a vehicle that counts as full, else None."""

    def __init__(self):
        self.soc = None
        self.since = None  # No power since then.
        self.at = None  # Last update with a reading of the wallbox, None after one without.
        self.released = False
        self.spent = 0  # Released seconds at the highest estimated SoC.

    def update(self, box, soc, now, held=False, wanted=False, reason=None):
        """Full once a released vehicle at the highest estimated SoC took no power for ``FULL_AFTER_S``, or after
        ``FULL_AT_LATEST_S`` of release.

        ``wanted``: control commands it to charge. A release the wallbox ended by itself then still counts, unlike
        one control ended. ``reason``: why the vehicle takes no power (``idle_reason``); while the wallbox makes it
        wait only the hour counts. A full vehicle stays full until it charges again (not after
        ``FULL_AT_LATEST_S``: it may never have stopped), is unplugged or reports less. A missing or ``held``
        reading of the wallbox proves nothing: the time without power starts again and the hour stands still."""
        readable = not held and box.status not in {'unknown', 'unavailable'}
        # A long gap between two readings (control stood still) is no observed release.
        elapsed = min((now - self.at).total_seconds(), FULL_AFTER_S) if readable and self.at else 0
        self.at = now if readable else None
        if readable:
            self.released = box.plugged and (box.enabled or self.released and wanted)
        if soc is None or soc < MAX_ESTIMATED_SOC or readable and not box.plugged:
            self.since = self.soc = None
            self.spent = 0
            return
        if (self.released or wanted) and self.soc is None:
            self.spent += elapsed
        late = self.spent >= FULL_AT_LATEST_S
        if readable and not late and (box.watts or 0) > IDLE_W:
            self.since = self.soc = None
        elif self.soc is not None or readable and late:
            self.soc = soc
        elif (not readable or not self.released or box.watts is None or box.status == 'wakeup'
              or reason not in VEHICLE_REASONS):
            self.since = None
        elif self.since is None:
            self.since = now
        elif (now - self.since).total_seconds() >= FULL_AFTER_S:
            self.soc = soc
