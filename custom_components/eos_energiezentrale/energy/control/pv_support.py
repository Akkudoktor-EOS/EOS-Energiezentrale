"""Debounced battery assistance for a PV session below minimum EV power."""


# The storage refused to support a vehicle, e.g. because it is too cold: only after this time is it asked again.
REFUSED_WAIT_S = 900
# A storage that gives nothing this long while the grid supplies the vehicle does not support it.
UNHELPED_S = 120
UNHELPED_W = 50


class PVSupport:
    def __init__(self):
        self.refused_until = self.refused_policy = None
        self.reset()

    def reset(self):
        self.since = self.last = self.import_since = self.deficit_since = self.unhelped_since = None
        self.active = False
        self.session = False
        self.required_w = 0
        self.policy = None

    def refuse(self, clock):
        """End the support because the storage refused it; the next update stops the vehicle.

        New settings of the user end the wait early.
        """
        self.active = False
        self.required_w = 0
        self.refused_until, self.refused_policy = clock+REFUSED_WAIT_S, self.policy

    def update(self, *, enabled, eligible, soc, floor, wait, clock, surplus,
               minimum, required, capacity, grid, discharge, threshold, pv_balance, running, grid_rest=0):
        """``grid_rest`` is the power in W that may come from the grid once the storage gives all it can."""
        policy = (enabled, floor, wait, threshold, grid_rest)
        if self.last is not None and not 0 <= clock-self.last <= 45:
            self.reset()
            return False
        if self.policy != policy:
            self.reset()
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
            self.reset()
            return False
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
            if clock-self.import_since >= 10:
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
        self.active = assisting
        # A meter reading older than that of the wallbox can show more PV than the vehicle needs.
        # The storage must give what the grid may not; it may give everything up to its limit.
        self.required_w = max(0, required-grid_rest) if self.active else 0
        return self.active
