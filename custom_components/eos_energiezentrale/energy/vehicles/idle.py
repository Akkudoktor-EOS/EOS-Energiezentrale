"""Notice when a confirmed charging release does not lead to charging.

Like evcc's wake-up timer (30 s x 6), a connected vehicle that takes no power for
three minutes although the Energiezentrale wants to charge and the wallbox has
confirmed the release becomes a notice. It is display and log only and never
changes control. Wallbox plugins may explain the cause with ``idle_reason()``
returning one of ``IDLE_REASONS``.
"""
VEHICLE_IDLE_S = 180
IDLE_W = 30
AREA = 'vehicle_idle'
from ..sdk.failures import IDLE_REASONS  # noqa: E402



class IdleReleaseWatch:
    def __init__(self):
        self.since = None
        self.reason = None
        self.updated = False

    def begin(self):
        """Start of a control cycle: a cycle without update ends the observation."""
        if not self.updated:
            self.since = self.reason = None
        self.updated = False

    def keep(self):
        """A cycle on a held wallbox reading neither ends nor advances the observation."""
        self.updated = True

    def update(self, box, wants_charge, clock, driver):
        self.updated = True
        idle = bool(wants_charge and box.plugged and box.status == 'connected'
                    and box.watts is not None and box.watts <= IDLE_W
                    # A charger that no longer starts a session cannot report a release.
                    and (box.enabled or self.explain(driver) == 'replug_needed'))
        if not idle:
            self.since = self.reason = None
            return
        if self.since is None:
            self.since = clock
        if clock - self.since >= VEHICLE_IDLE_S:
            reason = self.explain(driver)
            self.reason = reason if reason in IDLE_REASONS else 'unknown'

    @staticmethod
    def explain(driver):
        explain = getattr(driver, 'idle_reason', None)
        try:
            return explain() if callable(explain) else None
        except Exception:  # A display hint never affects control.
            return None

    def active(self):
        return self.reason if self.updated and self.since is not None and self.reason else None
