"""Debounced battery assistance for a PV session below minimum EV power."""
import logging

_LOGGER = logging.getLogger(__name__)


# The storage refused to support a vehicle, e.g. because it is too cold, or the vehicle could not be released:
# only after this time is it asked again.
REFUSED_WAIT_S = 900
# A storage that gives nothing this long while the grid supplies the vehicle does not support it.
UNHELPED_S = 120
UNHELPED_W = 50
# So long the support waits for a vehicle that cannot be released; late readings alone take less.
UNUSED_S = 60
# So long late readings or a storage that only follows slowly can look like too little power.
SETTLE_S = 30
# Time between two starts of the vehicle with the support, whatever stopped it: every start wears the contactor of
# the wallbox, and late readings or a switching load would otherwise repeat it again and again.
START_GAP_S = 900


class PVSupport:
    def __init__(self):
        self.refused_until = self.refused_policy = None
        self.charging = False
        self.reset()

    def reset(self):
        self.since = self.last = self.import_since = self.deficit_since = self.unhelped_since = None
        self.short_since = self.unused_since = None
        self.active = False
        self.session = False
        self.required_w = 0
        self.policy = None

    def refuse(self, clock):
        """End the support because it does not work; the next update stops the vehicle.

        New settings of the user end the wait early.
        """
        self.active = False
        self.required_w = 0
        self.refused_until, self.refused_policy = clock+REFUSED_WAIT_S, self.policy

    def used(self, released, clock, *, over=False):
        """Whether a charge goes on with the active support although the vehicle is not ``released``.

        It outlasts late readings unless the measured grid import is really ``over`` the limit. A vehicle that
        cannot even start, e.g. because of the import limit, ends the support: it only keeps the storage from
        charging.
        """
        if released:
            self.unused_since = None
            return False
        self.unused_since = clock if self.unused_since is None else self.unused_since
        waited = clock-self.unused_since
        if not self.charging:
            if waited >= UNUSED_S:
                self.refuse(clock)
            return False
        if over or waited >= SETTLE_S:
            self.reset()
            return False
        return True

    def update(self, *, enabled, eligible, soc, floor, wait, clock, surplus,
               minimum, required, capacity, grid, discharge, threshold, pv_balance, running, grid_rest=0,
               charging=False, started=None):
        """``charging``: the vehicle is released, since the time ``started`` at the latest start.

        ``grid_rest`` is the power in W that may come from the grid once the storage gives all it can.
        """
        stopped, self.charging = self.charging and not charging, charging
        policy = (enabled, floor, wait, threshold, grid_rest)
        if self.last is not None and not 0 <= clock-self.last <= 45:
            self.reset()
            return False
        if self.policy != policy:
            self.reset()
        if stopped:
            self.reset()
        if not charging and started is not None and 0 <= clock-started < START_GAP_S:
            self.reset()
            if stopped and enabled and eligible:
                _LOGGER.info('The vehicle stopped, its next start with storage support follows after %d s at the '
                             'earliest', START_GAP_S-(clock-started))
            return False
        self.policy, self.last = policy, clock
        if self.refused_until is not None:
            if clock < self.refused_until and policy == self.refused_policy:
                self.reset()
                return False
            self.refused_until = None
        valid = (enabled and eligible and soc is not None and soc > floor
                 and surplus is not None and pv_balance is not None)
        if not valid:
            self.reset()
            return False
        # The rest only supplements the storage, it does not replace one without any discharge power.
        enough = required <= capacity+(grid_rest if capacity > 0 else 0)
        if not self.session:
            if running:
                # Preserve an existing local PV charge through later PV dips.
                self.session = True
            elif (soc >= floor + 2 and threshold <= surplus < minimum
                  and 0 < required and enough):
                self.since = clock if self.since is None else self.since
                self.session = clock-self.since >= wait
            else:
                self.since = None
        if not self.session:
            return False
        assisting = surplus < minimum
        if assisting and not enough:
            self.short_since = clock if self.short_since is None else self.short_since
            if clock-self.short_since >= SETTLE_S:
                self.reset()
                return False
        else:
            self.short_since = None
        # Compare PV with all loads except this EV, independently of the export
        # reserve and of battery power covering the deficit at the grid meter.
        if pv_balance <= -threshold:
            self.deficit_since = clock if self.deficit_since is None else self.deficit_since
            if clock-self.deficit_since >= 60:
                self.reset()
                return False
        else:
            self.deficit_since = None
        if assisting and grid > 100+grid_rest:
            self.import_since = clock if self.import_since is None else self.import_since
            if clock-self.import_since >= SETTLE_S:
                self.reset()
                return False
        else:
            self.import_since = None
        if assisting and grid > 100 and discharge <= UNHELPED_W:
            self.unhelped_since = clock if self.unhelped_since is None else self.unhelped_since
            if clock-self.unhelped_since >= UNHELPED_S:
                self.refuse(clock)
                self.reset()
                return False
        else:
            self.unhelped_since = None
        if not assisting and charging:
            # Before the start the wait goes on: late readings alone would block the storage again and again.
            self.unused_since = None
        self.active = assisting
        # A meter reading older than that of the wallbox can show more PV than the vehicle needs.
        # Nor may a late reading ask the storage for more than it can give, which the storage would refuse: the
        # vehicle needs its minimum power at most, and a demand above the capacity does not count. The storage
        # must give what the grid may not; it may give everything up to its limit.
        if not assisting:
            self.required_w = 0
        elif enough:
            self.required_w = max(0, min(minimum, required)-grid_rest)
        return self.active
