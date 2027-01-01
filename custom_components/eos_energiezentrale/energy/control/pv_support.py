"""Debounced battery assistance for a PV session below minimum EV power."""


# The storage refused to support a vehicle, e.g. because it is too cold, or the vehicle could not be released:
# only after this time is it asked again.
REFUSED_WAIT_S = 900
# So long the support waits for a vehicle that cannot be released; late readings alone take less.
UNUSED_S = 60


class PVSupport:
    def __init__(self):
        self.refused_until = self.refused_policy = None
        self.reset()

    def reset(self):
        self.since = self.last = self.import_since = self.deficit_since = self.unused_since = None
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

    def used(self, released, clock):
        """Whether the vehicle is released with the active support.

        When it cannot be, e.g. because of the import limit, the support only keeps the storage from charging.
        """
        if released:
            self.unused_since = None
            return
        self.unused_since = clock if self.unused_since is None else self.unused_since
        if clock-self.unused_since >= UNUSED_S:
            self.refuse(clock)

    def update(self, *, enabled, eligible, soc, floor, wait, clock, surplus,
               minimum, required, capacity, grid, threshold, pv_balance, running):
        policy = (enabled, floor, wait, threshold)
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
        if not self.session:
            if running:
                # Preserve an existing local PV charge through later PV dips.
                self.session = True
            elif (soc >= floor + 2 and threshold <= surplus < minimum
                  and 0 < required <= capacity):
                self.since = clock if self.since is None else self.since
                self.session = clock-self.since >= wait
            else:
                self.since = None
        if not self.session:
            return False
        assisting = surplus < minimum
        if assisting and required > capacity:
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
        if assisting and grid > 100:
            self.import_since = clock if self.import_since is None else self.import_since
            if clock-self.import_since >= 10:
                self.reset()
                return False
        else:
            self.import_since = None
        self.active = assisting
        # A meter reading older than that of the wallbox can show more PV than the vehicle needs.
        self.required_w = max(0, required) if self.active else 0
        return self.active
