"""A charge from the grid on top of ``KeptSettings``, for storages in which it goes on until it is ended.

Such a storage charges with the power of its settings until a switch is set back. It may acknowledge the end without
carrying it out, and show an earlier value for a while. So:

* While an ended charge may still run, its charging limit is not raised, neither by a command nor by the return.
* A power is lowered and a charge ended also when the check before a command fails.
* That a charge of this plugin may be running is remembered with the settings until its end is confirmed.
"""
from dataclasses import replace
from math import inf
from time import monotonic
from typing import Any

from .kept_settings import REPEATS, STABLE_S, KeptSettings, Setting

# Beside the settings of the user: a charge of this plugin may be running.
CHARGE = 'charge'
# The end of a charge is looked for this often before the rest of the return is left to the next one.
LOOKS = 5


class ChargeSettings(KeptSettings):
    #: The register that starts and ends a charge, and its value for one.
    SWITCH: Any = None
    CHARGING: Any = None
    #: Every register that only a charge changes, and the one of the charging limit.
    CHARGES: tuple[Any, ...] = ()
    LIMIT: Any = None
    #: Registers of the charging power whose smaller amount is a lower power.
    POWERS: tuple[Any, ...] = ()

    def __init__(self, driver, connection):
        super().__init__(driver, connection)
        # Whether the present command is a charge; whether the device has shown one since the start, and its end since.
        self.charging = self.seen = self.over = False
        # Whether another control drives the battery, and whether one has since the first command: the powers it has
        # left are not the user's.
        self.taken = self.driven = False
        # Whether the last order was the return, and before when its rest is not sent again.
        self.giving, self.giving_at = False, 0
        # Whether the last command has failed in its check: that says nothing about how the device takes it.
        self.unchecked = False
        # Registers whose last value the device has refused.
        self.declining = set()

    # What a plugin provides, ``put`` and ``declined`` instead of ``write`` and ``refused``

    def put(self, words):
        """Send settings; no answer and a refusal raise."""
        raise NotImplementedError

    def declined(self, error):
        """Whether the settings are certain not to have reached the device."""
        raise NotImplementedError

    def prepare(self):
        """Bring what the switch needs besides the settings into the device, or fail."""

    def blocked(self, shown):
        """The register by which the battery is blocked, None without one.

        If nothing is remembered, nobody can tell whether the user has set that or this plugin, e.g. before the device
        got a new address. So nothing is written, and the user has to change it.
        """

    # For the driver

    @property
    def charge(self):
        """A charge of this plugin may be running, also one from before a restart."""
        return CHARGE in self.driver.held_settings

    @property
    def on(self):
        """The device has taken the start of a charge, and no end since."""
        return self.charge and bool(self.settings) and self.settings[self.SWITCH].sent == self.CHARGING

    def lately(self):
        """From when on a reading will do as long as nothing is sent."""
        self.began = monotonic()
        return self.began-self.MAX_AGE_S

    def users(self):
        """The settings of the user: those remembered, or without any those in the device."""
        return self.own() if self._usable() else self._shown(self.lately())

    def command(self, check, want, charging=False):
        """As in ``KeptSettings``; anything but a charge ends one. ``check(since, sending)`` knows the last pass."""
        self.charging, self.giving, self.unchecked, passes = charging, False, False, []

        def checked(since):
            passes.append(since)
            self.unchecked = True
            check(since, len(passes) > 1)
            self.unchecked = False

        def wanted(own):
            words = {**self._end(own), **want(own)}
            if self.LIMIT in words and self._held_back(words[self.LIMIT]):
                del words[self.LIMIT]
            return words
        try:
            super().command(checked, wanted)
        except OSError:
            if self.unchecked:
                self._lower(want)
            raise
        if not self.ended() and self._ending() and self.settings[self.SWITCH].repeats >= REPEATS \
                and monotonic()-self.settings[self.SWITCH].at >= self.SETTLE_S:
            self._fail(self.SWITCH, 'The charge does not end', 'readback_mismatch')

    def end(self):
        """End a charge of this plugin, whatever the state of the battery."""
        if self.charge:
            self.command(lambda since, sending: None, lambda own: {})

    def returned(self):
        # What the device has acknowledged is not enough while it goes on showing a charge or another control drives it.
        return super().returned() and not (self.taken or self.charge and self.seen and not self.over)

    def give_back(self):
        self.charging, self.giving = False, True
        super().give_back()
        if self.charge and self.seen and not self.over:
            self._await_end()

    def confirm(self, now):
        if not self.driver.limits_held:
            self.driven = False
        elif self.charge and self.settings and all(
                self.settings[address].sent == word and self._confirmed(address)
                for address, word in self.own().items() if address in self.CHARGES):
            # Everything of it is taken back. From now on such a charge is one of another control.
            self._forget_charge()
        for address in self.declining & self.settings.keys():
            # What is refused is no new value of the user: it is offered again, but seldom.
            setting = self.settings[address]
            if setting.repeats >= REPEATS and setting.at+STABLE_S <= monotonic():
                self.settings[address] = replace(setting, repeats=REPEATS-1)
        super().confirm(now)
        failure = self.connection.diagnostics.get('failure')
        if self.giving and self.driver.limits_held and not self.returned() and monotonic() >= self.giving_at and all(
                setting.at+self.SETTLE_S <= monotonic() for setting in self.settings.values()):
            # What an unanswered request or another control has left after the return is given back as well.
            try:
                self.give_back()
            except OSError:
                # Now and then is enough, also for a value the device refuses.
                self.giving_at = monotonic()+self.SETTLE_S
                self.connection.diagnostics['failure'] = failure

    # For the class of the plugin

    def look(self, charging):
        """The device shows whether it charges by the switch.

        It shows values in the order in which they came into effect: an end after a charge is the end of that one.
        """
        if charging and self.over and self.charge and self.settings:
            # Fallen back into the charge: the end was not carried out, which ``confirm`` need not wait for.
            setting = self.settings[self.SWITCH]
            self.settings[self.SWITCH] = replace(setting, at=min(setting.at, monotonic()-self.SETTLE_S))
        self.seen, self.over = charging or self.seen, self.seen and not charging

    def known(self, address, word):
        """Whether the device may show this value because of this plugin."""
        setting = self.settings.get(address)
        # After a restart the device goes on showing one from before for a while, also once a new one was sent.
        return (setting is None or setting.inherited) and self.possible(address, word, self.own()) or (
            setting is not None and (word == setting.sent or word in setting.maybe))

    def foreign(self):
        """Another control drives the battery. A charge is its own from now on, and all settings stay as they are."""
        self.taken = self.driven = True
        if self.charge:
            if self.settings:
                self.settings[self.SWITCH] = Setting(self.own()[self.SWITCH], monotonic()-self.SETTLE_S)
            self._forget_charge()

    # KeptSettings

    def write(self, words):
        if words.get(self.SWITCH) == self.CHARGING:
            self._before(self.prepare)
            self.seen = self.over = False
        elif self.LIMIT in words and self._held_back(words[self.LIMIT]):
            self._before(self._await_end)
        if self.charging and not self.charge and not words.keys().isdisjoint(self.CHARGES):
            # From here on the device may charge, or keep what a charge needs, even if its answer gets lost.
            self.driver.hold_limits(True, {**self.driver.held_settings, CHARGE: 1})
        try:
            self.put(words)
        except OSError as error:
            if self.declined(error):
                self.declining |= words.keys()
            raise
        self.declining -= words.keys()

    def refused(self, error):
        return getattr(error, 'unsent', False) or self.declined(error)

    def adopt(self, own, foreign, shown):
        if self.replaced == self.SWITCH and self.SWITCH in foreign:
            # The user has ended a charge by choosing another value: no limit has been replaced.
            self.replaced = None
            self.settings[self.SWITCH] = replace(self.settings[self.SWITCH], sent=self.CHARGING)
        return {**own, **{address: word for address, word in foreign.items()
                          if address == self.SWITCH or not self.driven}}

    # Internal

    def _compare(self, since, assume=False):
        if self.driver.limits_held and not self.settings and self._usable():
            # After a restart the device may have any of our settings, but none of a charge if there was none.
            own, clock = self.own(), monotonic()
            self.settings = {address: Setting(word, clock-self.SETTLE_S) if address in self.CHARGES and not self.charge
                             else Setting(None, clock, inherited=True) for address, word in own.items()}
        own, late = super()._compare(since, assume)
        if self.driver.limits_held is False:
            self._refuse_block(own)
        return own, late

    def _assume(self):
        self._refuse_block(self._shown(self.began))
        super()._assume()

    def _refuse_block(self, shown):
        address = self.blocked(shown)
        if address is not None:
            self._fail(address, 'The battery is blocked, and the former setting is not known', f'{self.STAGE}_invalid')

    def _write(self, words, limiting):
        ends = {} if self.charging or not limiting else {
            address: word for address, word in words.items() if address in self.CHARGES}
        # Unlike a limit, the end of a charge goes on with its other settings when one of them fails.
        super()._write(ends, limiting=False)
        super()._write({address: word for address, word in words.items() if address not in ends}, limiting)

    def _waits(self, address, word, clock):
        # The end of a charge and a lower power are not put off.
        ends = address in self.CHARGES and not self.charging
        return not ends and not self._lowers(address, word) and super()._waits(address, word, clock)

    def _lowers(self, address, word):
        setting = self.settings[address]
        others = [abs(value) for value in (setting.sent, *setting.maybe) if value not in (None, word)]
        return address in self.POWERS and bool(others) and abs(word) < min(others)

    def _end(self, own):
        return {} if self.charging or not self.charge else {address: own[address] for address in self.CHARGES}

    def _ending(self):
        return bool(self.settings) and self.settings[self.SWITCH].sent == self.own()[self.SWITCH]

    def _confirmed(self, address):
        setting = self.settings[address]
        return not setting.maybe and not setting.inherited

    def ended(self):
        """Whether no charge of this plugin can be running any more."""
        return not self.charge or self._ending() and (self.over or self._confirmed(self.SWITCH))

    def _held_back(self, word):
        """Whether this charging limit could raise a charge that has been ended and may still run."""
        return not self.charging and not self.ended() and self.settings[self.LIMIT].sent != word \
            and not self._lowers(self.LIMIT, word)

    def _await_end(self):
        for _ in range(LOOKS):
            self.read(inf)
            if self.over:
                return
        self._fail(self.LIMIT, 'The charge has not ended yet', 'readback_mismatch')

    def _lower(self, want):
        """After a failed check: what ends a charge or lowers a power of this plugin is sent all the same."""
        if not self.driver.limits_held:
            return
        failure, repeated = self.connection.diagnostics.get('failure'), self.repeated

        def less(own):
            try:
                words = want(own)
            except OSError:
                words = {}
            return {**self._end(own), **{address: word for address, word in words.items() if address in self.POWERS
                                         and self.limit(address) is not None
                                         and abs(word) < abs(self.limit(address))}}
        try:
            super().command(lambda since: None, less)
        except OSError:
            pass  # The failure of the check is the one to report.
        self.connection.diagnostics['failure'], self.repeated = failure, repeated

    def _before(self, action):
        """Whatever fails here, the setting itself has not been sent."""
        try:
            action()
        except OSError as error:
            error.unsent = True
            raise

    def _forget_charge(self):
        self.driver.hold_limits(True, {name: value for name, value in self.driver.held_settings.items()
                                       if name != CHARGE})
