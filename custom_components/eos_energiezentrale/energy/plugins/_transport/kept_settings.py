"""Settings a storage keeps until they are changed: used as limits, then given back to the user.

Some storages have no command that ends by itself. A plugin limits them by changing settings, which stay in the device
through a lost connection, a restart of Home Assistant and the end of control. ``KeptSettings`` remembers the values of
the user, writes limits over them and gives them back. A plugin derives a class that knows the registers. Its driver
calls ``confirm`` with every reading, also a failed one, ``command`` for a command and ``give_back`` for the release.
Its connection has ``diagnostics``, ``fail`` and ``unread`` like ``ModbusDevice``.

Every write follows the same steps: read the device and its settings, compare them with what was sent, decide, write.

For every setting on its own:

* A written value is confirmed when the device shows it SETTLE_S later. Until then an earlier one may appear.
* A value that neither the user had nor this plugin can have written was set by somebody else. It becomes the user's
  value and is not written over. If it has replaced a limit, the next command fails.
* One without an answer is sent up to REPEATS times in a row. Then the device decides by what it shows SETTLE_S after
  the first of them.
* Reading alone repeats only the return to the user's value. A limit is repeated by the next command, after its checks.

A command ends with the first request that fails, so that no limit follows a write whose outcome is unknown. The return
goes on with the other settings.

Without usable remembered values (the file cannot be read, or they are impossible) a release writes nothing and fails.
The next command takes what the device shows for the user's settings, except for a value in BLOCKS.
"""
from dataclasses import dataclass, replace
import logging
from math import inf
from time import monotonic
from typing import Any

from .falling import Falling
from ...sdk import HardwareAPIError, report_plugin_read

_LOGGER = logging.getLogger(__name__)

# A value that is not confirmed is written again this often, then there is a notice and, while it limits, one more
# attempt after every LATE_S.
REPEATS, LATE_S = 3, 6*3600
# The attempts count anew for a value the device still shows this long after the last one. One that is lost earlier,
# again and again, would otherwise be written without an end.
STABLE_S = 3600
# While they may be changed, settings that cannot be read for this long are reported.
UNREAD_S = 1800
# Seconds of a flow beyond a limit until the limit is sent once more, then reported.
REPEAT_S, EFFECT_S = 75, 150
# Beside the settings of the user: which device they belong to.
DEVICE = 'device'


@dataclass(frozen=True)
class Setting:
    """What is known of one setting."""
    #: The value last acknowledged or read; None while unknown.
    sent: int | None
    #: When it was written, without an answer the first time in a row; for a value that was read SETTLE_S before that,
    #: as it needs no confirmation.
    at: float
    #: What else the device may still show: values from before the last write, and writes without an answer.
    maybe: frozenset = frozenset()
    #: How often the same value has been written again; from 0 once the device has shown it STABLE_S after that.
    repeats: int = 0
    #: The value sent last while it has no answer, how often in a row since ``at``, and the last failure.
    unanswered: int | None = None
    tries: int = 0
    error: OSError | None = None
    #: From before a restart: any value this plugin can have written may be its own.
    inherited: bool = False


class KeptSettings:
    """The release counts as done once the device has acknowledged the settings of the user.

    Whether it shows them ``confirm`` compares afterwards. Until then the mark stays, and the return is repeated.
    """
    #: Register -> name in the write monitor and in the values remembered for the release.
    SETTINGS: dict[Any, str] = {}
    #: Register -> values that can be true. Others are never written, and an answer with one counts as none.
    RANGES: dict[Any, Any] = {}
    #: Register -> values by which it blocks the battery. Nobody knows whether one left behind is the user's own.
    BLOCKS: dict[Any, Any] = {}
    #: Registers written in one request; by default each on its own.
    GROUPS: tuple[tuple[Any, ...], ...] = ()
    #: Stage of the failures; '<STAGE>_invalid' is their reason without usable values of the user.
    STAGE = ''
    #: Without anything to write the settings are read this often; a written one is shown at the latest after SETTLE_S.
    MAX_AGE_S, SETTLE_S = 60, 300

    def __init__(self, driver, connection):
        self.driver, self.connection = driver, connection
        # Empty after a start until the first command or release.
        self.settings = {}
        # Register of a limit that somebody else has replaced: until the release every command fails.
        self.replaced = None
        # Whether ``prove`` has passed since the takeover or the start.
        self.proven = False
        # Number of another device that answers instead of the one with the limits, and when it was first seen.
        self.stranger = None
        # Since when the battery passes a limit, and whether that was sent once more for it.
        self.excess_since, self.repeated, self.falling = None, False, Falling()
        # The last answer with all settings, and when it was asked for at the latest; since when there has been none.
        self.shown, self.shown_at, self.unread_since = None, None, None
        # When the present reading or command began.
        self.began = -inf

    # What a plugin provides

    def read(self, since):
        """Ask the device for the settings, all of them; only what it has answered at ``since`` or later will do.

        They are kept here, so a plugin keeps them only where it needs the same answer itself.
        """
        raise NotImplementedError

    def write(self, words):
        """Send settings; no answer and a refusal raise."""
        raise NotImplementedError

    def refused(self, error):
        """Whether the settings are certain not to have reached the device."""
        raise NotImplementedError

    def valid(self, own):
        """Whether settings of the user that are possible each on their own can be true together."""
        return True

    def possible(self, address, word, own):
        """Whether this plugin can have written ``word`` over the user's ``own`` settings."""
        raise NotImplementedError

    def prove(self, since):
        """Fail if the settings would go to another device than the one that is read; asked once before writing."""

    def device(self, since):
        """Fail if the device read at ``since`` or later must not get settings at all, limits or the user's own ones.

        Returns an integer that is another one for another device, e.g. from its serial number; None if it tells
        none. It is remembered with the settings, so that another device does not get those of this one. The number
        has to be read anew: seen twice, SETTLE_S apart, it stands for an exchanged device and ends the mark.
        """

    def adopt(self, own, foreign, shown):
        """The settings of the user after somebody else has changed ``foreign`` of those the device has shown."""
        return {**own, **foreign}

    # For the driver

    def own(self):
        """The settings of the user as remembered; None each while the device has no limit and so shows them."""
        return {address: self.driver.held_settings.get(name) for address, name in self.SETTINGS.items()}

    def limit(self, address):
        """The limit of this plugin in the device; None for the user's own value and while it is unknown."""
        if not self.driver.limits_held or not self.settings or self.settings[address].sent == self.own()[address]:
            return None
        return self.settings[address].sent

    def returned(self):
        """True when the device has the user's settings as far as is known, so that a release has nothing to do."""
        own = self.own()
        return self.driver.limits_held is False or bool(self.settings) and all(
            setting.sent == own[address] for address, setting in self.settings.items())

    def watch(self, beyond, watts=None):
        """Note since when the battery goes on beyond a limit; None: the reading does not tell.

        With its power ``watts`` a battery that comes down slowly is waited for.
        """
        if beyond is False:
            self.excess_since, self.repeated = None, False
        elif beyond and self.excess_since is None:
            self.excess_since = monotonic()
            self.falling.start(watts or 0)
        elif beyond and watts is not None and self.falling.goes_on(watts):
            self.excess_since = monotonic()

    def confirm(self, now):
        """Compare the settings with what was sent; the mark ends once the device shows the user's own ones again.

        Before the return is repeated everything is read again, as for a command.
        """
        if not self.driver.limits_held or not self.settings:
            return
        clock = self.began = monotonic()
        # That of the measurements stays, whatever happens here.
        failure = self.connection.diagnostics.get('failure')
        try:
            for since in self._since(clock), clock:
                own, late = self._compare(since)
                # Not more often: after the return the value shown may be a new one of the user.
                words = {address: own[address] for address in late if self.settings[address].sent == own[address]
                         and self.settings[address].repeats < REPEATS}
                if not words:
                    break
        except OSError:
            # The next reading compares again, and with control on a command reports it.
            self.connection.diagnostics['failure'] = failure
            if self.unread_since is None:
                self.unread_since = clock
            if clock-self.unread_since >= UNREAD_S:
                self._note(True, now)
            return
        self.unread_since = None
        if any(self.settings[address].repeats >= REPEATS for address in late):
            self._note(True, now)
        try:
            self._write(words, limiting=False)
        except OSError:
            self.connection.diagnostics['failure'] = failure  # It has the next turn after SETTLE_S.
        if not late and all(setting.at+self.SETTLE_S <= since for setting in self.settings.values()):
            self._note(False, now)
            if self.returned() and self.driver.held_settings.keys() <= {*self.SETTINGS.values(), DEVICE}:
                self.proven = False
                self.driver.hold_limits(False)

    def command(self, check, want):
        """Bring the settings to ``want(own)``; ``check(since)`` fails while the device must not be limited.

        What was read up to MAX_AGE_S ago only tells whether there is something to write. If so, everything is read
        again: the user or another control may have changed it since. ``want`` comes last, right before the write, so
        that it can use the present measurements.
        """
        clock = self.began = monotonic()
        repeat = self._passed(REPEAT_S) and not self.repeated
        for last, since in enumerate((self._since(clock), clock)):
            check(since)
            own, late = self._compare(since, assume=True)
            if self.replaced is not None:
                self._fail(self.replaced, 'Something else changes the settings', 'forcible_foreign')
            self._check(own)
            if last:
                self._prepare(since)
            words = {address: word for address, word in want(own).items()
                     if word != self.settings[address].sent
                     or repeat and (word != own[address] or self.settings[address].maybe)
                     or word != own[address] and address in late and self._again(address, clock)}
            if not words:
                break
        # Not a limit more for a battery that does not follow them; what is left is the release.
        if self._passed(EFFECT_S):
            self._fail(next(iter(self.SETTINGS)), 'The battery passes the limit', 'readback_mismatch')
        for address, word in words.items():
            if word not in self.RANGES[address]:
                self._fail(address, 'The device would not show this limit', 'limit_not_returnable')
        self._send(words, own, clock, limiting=True)
        self.repeated = self.repeated or repeat

    def give_back(self):
        """Write the user's settings, if any are changed.

        One that the device shows already is not left out: that may be an old value.
        """
        if not self.returned():
            clock = monotonic()
            own, _ = self._compare(clock)
            words = {address: word for address, word in own.items() if word != self.settings[address].sent}
            if words:
                self._prepare(clock)
                self._send(words, own, clock, limiting=False)
        self.replaced = None

    # The settings one by one

    def _since(self, clock):
        """From when on a reading counts: not too old, and after the last value written had its time."""
        return max([clock-self.MAX_AGE_S, *(settled for setting in self.settings.values()
                                            if (settled := setting.at+self.SETTLE_S) <= clock)])

    def _again(self, address, clock):
        setting = self.settings[address]
        return setting.repeats < REPEATS or clock-setting.at >= LATE_S

    def _passed(self, seconds):
        return self.excess_since is not None and monotonic()-self.excess_since >= seconds

    def _shown(self, since):
        if self.shown is None or self.shown_at < since:
            asked = max(since, self.began)
            words = self.read(asked)
            for address, values in self.RANGES.items():
                if words.get(address) not in values:
                    self.connection.unread(self.STAGE, address)
            self.shown, self.shown_at = words, asked
        return self.shown

    def _compare(self, since, assume=False):
        """The settings of the user, and the registers that show an earlier value although it is late for that.

        Without usable remembered ones ``assume`` takes those in the device, once it is sure to be the same.
        """
        assume = assume and self.driver.limits_held is not False and not self._usable()
        if assume:
            since = self.began
        if self.driver.limits_held:
            self._check_device(since)
        if assume and self.driver.limits_held is not False:
            self._assume()
        if self.driver.limits_held is False:
            own = dict(self._shown(since))
            self.settings = {address: Setting(word, since-self.SETTLE_S) for address, word in own.items()}
            return own, set()
        own = self.own()
        if not self._usable():
            self._invalid(own)
        if not self.settings:
            self.settings = {address: Setting(None, monotonic(), inherited=True) for address in own}
        shown, foreign, late = self._shown(since), {}, set()
        for address, word in shown.items():
            setting = self.settings[address]
            settled = setting.at+self.SETTLE_S <= since
            if word in (setting.sent, setting.unanswered) or (
                    setting.sent is None and setting.unanswered is None and word == own[address]):
                if settled:
                    self.settings[address] = Setting(
                        word, setting.at, repeats=0 if setting.at+STABLE_S <= since else setting.repeats)
            elif word != own[address] and word not in setting.maybe and not (
                    setting.inherited and self.possible(address, word, own)):
                foreign[address] = word
            elif settled:
                late.add(address)
        if foreign:
            # Not those of another device that has taken the place of this one since the last look.
            self._check_device(self.began)
            self.replaced = next((address for address in foreign if self.settings[address].sent != own[address]),
                                 self.replaced)
            for address, word in foreign.items():
                setting = self.settings[address]
                if setting.at+self.SETTLE_S <= since:
                    self.settings[address] = Setting(word, since-self.SETTLE_S)
                elif setting.sent == own[address]:
                    self.settings[address] = replace(setting, sent=word, repeats=0)
                # Otherwise it may have been set before the limit and only shown now. The limit is still to come, so
                # the release has to write the new value.
            own = self.adopt(own, foreign, shown)
            self._mark(own)
            self._check(own)
        return own, late

    def _usable(self):
        """Whether the settings of the user are remembered."""
        return self._possible(self.own())

    def _possible(self, own):
        return all(own[address] in values for address, values in self.RANGES.items()) and self.valid(own)

    def _check(self, own):
        if not self._possible(own):
            self._invalid(own)

    def _invalid(self, own):
        self._fail(next(iter(own)), 'No usable settings of the user', f'{self.STAGE}_invalid')

    def _assume(self):
        """Begin as without a mark: what the settings of the user were is not known any more."""
        shown = self._shown(self.began)
        self._check(shown)
        for address, word in shown.items():
            if word in self.BLOCKS.get(address, ()):
                self.connection.fail(self.SETTINGS[address], address, 'The setting blocks the battery',
                                     f'{self.STAGE}_invalid')
        _LOGGER.warning('%s settings_assumed: the settings of the user are not known any more, those in the device now '
                        'count as such; one of them may be a limit left behind', self.driver.info.identifier)
        self.driver.hold_limits(False)

    def _check_device(self, since):
        """Fail for another device than the one with the limits; once it is sure to be exchanged, forget these."""
        device, known = self.device(since), self.driver.held_settings.get(DEVICE)
        if known is None or device == known:
            self.stranger = None
            return
        # A single answer may be garbled. One without a number tells nothing.
        if device is not None:
            if self.stranger is None or self.stranger[0] != device:
                self.stranger = device, monotonic()
            elif since >= self.stranger[1]+self.SETTLE_S:
                _LOGGER.warning('%s device_exchanged: another device answers at this address; the former one may still '
                                'have limits of this installation', self.driver.info.identifier)
                self.replaced, self.proven = None, False
                self.driver.hold_limits(False)
                return
        self._fail(next(iter(self.SETTINGS)), 'The limits are in another device', 'device_identity')

    def _mark(self, own, device=None):
        # What a plugin remembers beside them, e.g. of a charge, stays; so does the mark while there is any.
        self.driver.hold_limits(True, {**self.driver.held_settings, **({} if device is None else {DEVICE: device}),
                                       **{self.SETTINGS[address]: word for address, word in own.items()}})

    def _prepare(self, since):
        """Fail while nothing may be written."""
        if not self.proven:
            self.prove(since)
            self.proven = True
        self.device(since)

    def _send(self, words, own, since, limiting):
        if words and not self.driver.limits_held:
            self._mark(own, self.device(since))
        self._write(words, limiting)

    def _write(self, words, limiting):
        """Write the groups; ``limiting`` ends with the first failure, a return raises it after the last group."""
        failure = None
        for group in self.GROUPS or [(address,) for address in self.SETTINGS]:
            part = {address: words[address] for address in group if address in words}
            try:
                if part:
                    self._write_group(part)
            except OSError as error:
                failure = failure or error
                if limiting:
                    break
        if failure is not None:
            raise failure

    def _write_group(self, part):
        before, clock = {address: self.settings[address] for address in part}, monotonic()
        for address, setting in before.items():
            if self._waits(address, part[address], clock):
                raise setting.error.with_traceback(None)
        for address, setting in before.items():
            word = part[address]
            same, again = setting.sent == word, setting.unanswered == word and clock < setting.at+self.SETTLE_S
            self.settings[address] = replace(
                setting, sent=word if same else None, at=setting.at if again else clock,
                repeats=setting.repeats if again else setting.repeats+1 if same or setting.unanswered == word else 0,
                unanswered=word, tries=setting.tries+1 if again else 1, maybe=setting.maybe | {setting.sent, word})
        try:
            self.write(part)
        except OSError as error:
            for address, setting in before.items():
                # Refused, nothing has changed; only a repetition counts.
                self.settings[address] = (
                    replace(self.settings[address], error=error) if not self.refused(error)
                    else replace(self.settings[address], unanswered=None) if setting.sent == part[address] else setting)
            raise
        self.settings.update({address: replace(self.settings[address], sent=word, at=clock, unanswered=None)
                              for address, word in part.items()})

    def _waits(self, address, word, clock):
        """Whether ``word`` was sent often enough without an answer: what the device shows after SETTLE_S decides."""
        setting = self.settings[address]
        if setting.unanswered != word:
            return False
        return setting.tries >= REPEATS if clock < setting.at+self.SETTLE_S else not self._again(address, clock)

    # Reports

    def _fail(self, address, message, reason):
        self.connection.fail(self.STAGE, address, message, reason)

    def _note(self, failing, now):
        """One notice while a setting stays unconfirmed; it ends when all are confirmed."""
        error = HardwareAPIError('The device does not show the settings sent',
                                 reason='settings_unconfirmed') if failing else None
        report_plugin_read(self.driver, error=error, group='readback', context={'stage': 'readback'} if failing else {},
                           scope=getattr(self.driver, 'diagnostic_scope', 'plugin/battery')+'/readback',
                           include_partial=False, failure_code='plugin_operation_failed', now=now, brief=False)
