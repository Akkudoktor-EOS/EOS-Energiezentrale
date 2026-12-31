"""What a plugin has sent to a device, what of it is proven, and since when.

For devices in which a command stays until the next one. They may acknowledge a command without carrying it out, and
show a new value late. One record serves the commands, the release and the time after a restart alike.
"""
from enum import Enum, auto
from math import inf

from ...sdk import HardwareAPIError, report_plugin_read


class Shown(Enum):
    """What the value a device shows tells about the last one sent."""
    #: It is that value, and an earlier look of the device can no longer be the reason.
    PROVEN = auto()
    #: It may be outdated.
    OPEN = auto()
    #: An earlier value that should be gone by now: a command was not carried out.
    LATE = auto()
    #: Never sent: the user or another control has set it.
    OTHER = auto()


class CommandRecord:
    """The settings of one device. ``settle_s``: how long it may show values from before a command."""

    def __init__(self, settle_s, clock, pack=lambda setting, value: value):
        self.settle_s, self.clock, self.pack = settle_s, clock, pack
        # The value acknowledged last; missing while it is not known whether the device has taken the last one.
        self.sent = {}
        # The value sent last and when; the settings for which that is not proven yet, and those without an answer.
        self.meant, self.at, self.open, self.unanswered = {}, {}, set(), set()
        # Every earlier value and when it was replaced; those of them that the device can no longer show by itself.
        self.left, self.over = {}, {}
        # After a restart the earlier values are not known, so any may be one until a new one is proven; when the
        # first of them was replaced.
        self.unknown, self.proven, self.first = True, set(), {}
        # An earlier value the device goes on showing, and how often it was told the new one again for that.
        self.stuck, self.tries = {}, {}

    def start(self, shown):
        """No command of this plugin is in the device; ``shown``: its values before the first one."""
        self.__init__(self.settle_s, self.clock, self.pack)
        self.unknown = False
        for setting, value in shown.items():
            self.saw(setting, value)

    def saw(self, setting, value):
        """The value a setting had before the first command for it."""
        self.meant.setdefault(setting, self.pack(setting, value))

    def look(self, shown):
        """The device shows these values right now.

        It shows them in the order in which they came into effect. So once it shows the one sent last, an earlier one
        does not come back by itself.
        """
        for setting, value in shown.items():
            self.saw(setting, value)
            if self.shows(setting, value):
                self.over[setting] = set(self.left.get(setting, ()))

    def put(self, setting, value, command, refused=lambda error: False, shown=None):
        """Send a value unless the device has acknowledged it already, or shows it after its answer got lost.

        ``command(setting, value)`` returns once the device has acknowledged it. Until then the value in the device is
        unknown, unless the error tells that it was ``refused``: then nothing has changed.
        """
        if self.sent.get(setting) == value:
            return
        was_open, now, packed = setting in self.open, self.clock(), self.pack(setting, value)
        if setting in self.unanswered and self.meant[setting] == packed and shown is not None \
                and self.shows(setting, shown):
            self.sent[setting] = value
            self.unanswered.discard(setting)
            return
        before = [dict(table) for table in (self.sent, self.meant, self.at, self.first)]
        self.sent.pop(setting, None)
        if self.meant.get(setting, packed) != packed:
            self.left.setdefault(setting, {})[self.meant[setting]] = now
            self.over.get(setting, set()).discard(self.meant[setting])
        self.meant[setting], self.at[setting] = packed, now
        self.first.setdefault(setting, now)
        self.open.add(setting)
        self.unanswered.add(setting)
        try:
            command(setting, value)
        except OSError as error:
            if refused(error):
                self.sent, self.meant, self.at, self.first = before
                self.unanswered.discard(setting)
                if not was_open:
                    self.open.discard(setting)
            raise
        self.sent[setting] = value
        self.unanswered.discard(setting)

    def shows(self, setting, shown):
        """Whether the device shows the value sent last, and not just the same one from an earlier time."""
        shown, earlier = self.pack(setting, shown), self.left.get(setting, {})
        if shown != self.meant.get(setting):
            return False
        return (shown not in earlier or shown in self.over.get(setting, ())
                or self.clock() - earlier[shown] >= self.settle_s)

    def knows(self, setting, shown):
        """Whether the device may show this value because of this plugin."""
        shown = self.pack(setting, shown)
        return self.vague(setting) or shown == self.meant.get(setting) or shown in self.left.get(setting, {})

    def vague(self, setting):
        """Whether the device may still show a value from before a restart, which nobody knows any more."""
        return self.unknown and setting not in self.proven

    def _since(self, setting, shown):
        """When the value was sent last or, if it is an earlier one, replaced."""
        if shown == self.meant.get(setting):
            return self.at.get(setting, -inf)
        return self.left.get(setting, {}).get(shown, self.first.get(setting, inf))

    def judge(self, setting, shown):
        """What the value the device shows tells; see ``Shown``."""
        if not self.knows(setting, shown):
            return Shown.OTHER
        shown = self.pack(setting, shown)
        if self.clock() - self._since(setting, shown) < self.settle_s:
            return Shown.OPEN
        return Shown.PROVEN if shown == self.meant.get(setting) else Shown.LATE

    def compare(self, shown):
        """Judge the open settings; returns those that were not carried out, and when to look again (or None).

        A command in between moves only the time from which its own value is proven, not that of the earlier ones.
        """
        late, looks, now = [], [], self.clock()
        for setting in tuple(self.open):
            judged, value = self.judge(setting, shown[setting]), self.pack(setting, shown[setting])
            if judged is Shown.LATE:
                late.append(setting)
                self.stuck[setting] = value
                looks.append(now + self.settle_s)
                continue
            if judged is Shown.PROVEN:
                self.proven.add(setting)
            if judged is Shown.PROVEN or value != self.stuck.get(setting):
                self._carried_out(setting)
            since = self.at[setting] if judged is Shown.OTHER else self._since(setting, value)
            if now - since >= self.settle_s:
                self.open.discard(setting)
            else:
                looks.append(since + self.settle_s)
        return late, min(looks, default=None)

    def retry(self, setting):
        """Let the next ``put`` send a value again that ``compare`` has found not carried out."""
        self.sent.pop(setting, None)
        self.left.setdefault(setting, {})[self.stuck[setting]] = self.clock()
        self.tries[setting] = self.tries.get(setting, 0) + 1

    def _carried_out(self, setting):
        self.stuck.pop(setting, None)
        self.tries.pop(setting, None)

    def drop(self, *settings):
        """These are no longer commanded by this plugin; it still knows which values were its own."""
        for setting in settings:
            self.sent.pop(setting, None)
            self.open.discard(setting)
            self._carried_out(setting)


class RecordedCommands:
    """The part of a battery driver that looks later whether the device has carried out what it was told.

    After a release it also repeats what was not, and takes the mark away once the device has its own settings. The
    driver keeps the ``record`` and tells how to look, send and end a charge; see the methods without content.
    """
    #: A setting that was not carried out is written again this often, then reported; and, while control is on, again
    #: after this time.
    REPEATS, LATE_S = 3, 0
    #: The settings cannot be read back, or are not given back after a release, for this long: that is reported.
    UNREAD_S = 1800

    #: From when on the settings are compared; when the own ones were sent, and the mark stays until they show.
    compare_at = released_at = None

    @property
    def released(self):
        return self.released_at is not None

    def _look(self):
        """The settings the device shows, at least the open ones, and who drives the battery.

        That is None, 'own', 'other', or 'unknown' if a charge may be our own.
        """
        raise NotImplementedError

    def _put(self, setting, value):
        """Send one setting unless the device has acknowledged it already."""
        raise NotImplementedError

    def _answered(self, error):
        """Whether the device has answered a command, although it did not take it."""
        raise NotImplementedError

    def _charge_over(self):
        """Whether the end of an own charge is proven."""
        raise NotImplementedError

    def _forget_charge(self):
        """No own charge is running any more."""
        raise NotImplementedError

    def _finish_release(self):
        """Send what had to wait after a release; returns when to try again, or None."""

    def _forget(self):
        """The device has its own settings again."""
        self.hold_limits(False)
        self.record.sent.clear()
        self.released_at = self.compare_at = None

    def _expect(self, setting, value):
        """A command is about to be sent: later look whether it was carried out. One before it keeps its time."""
        if self.compare_at is None and self.record.sent.get(setting) != value:
            self.compare_at = self.record.clock() + self.record.settle_s

    def _compare(self, now):
        """Look whether the device shows what it was told; a failure to read it does not spoil the measurements."""
        due, clock = self.compare_at, self.record.clock
        if due is None or clock() < due:
            return
        failing = None
        try:
            failing = self._look_again()
        except OSError:
            self._measured()
            if clock() - due >= self.UNREAD_S:
                failing = True
        if self.released and clock() - self.released_at >= self.UNREAD_S:
            failing = True
        if failing is not None:
            self._note(failing, now)

    def _measured(self):
        """The measurements of this cycle are complete although a later request has failed."""
        raise NotImplementedError

    def _look_again(self):
        """One comparison; returns whether a setting stays without effect.

        Only an earlier value counts as late: any other was set by the user or another control.
        """
        record = self.record
        shown, drives = self._look()
        if drives == 'other' and self._own_charge:
            self._forget_charge()
        late, again = record.compare(shown)
        if self._own_charge and self._charge_over():
            # From now on such a charge is from another control.
            self._forget_charge()
        # A running charge is looked at with every command; one ended at the device is not started again.
        late = [setting for setting in late
                if setting in record.open and (self.charging is None or setting in self.LIMITS)]
        failing = any(record.tries.get(setting, 0) >= self.REPEATS for setting in record.open)
        # Nothing is sent, nor counted as sent, while something else drives the battery.
        if drives in (None, 'own'):
            for setting in late:
                if self._may_repeat(setting):
                    # Sent with the next command, after a release now.
                    record.retry(setting)
                    if self.released:
                        self._repeat(setting)
            if self.released:
                wait = self._finish_release()
                again = again if wait is None else wait
        if self.released and again is None:
            self._forget()
            return False
        self.compare_at = again
        return failing

    def _may_repeat(self, setting):
        if self.record.tries.get(setting, 0) < self.REPEATS:
            return True
        # After a release never again: the user may have set the value meanwhile.
        return not self.released and self.record.clock() - self.record.at[setting] >= self.LATE_S

    def _repeat(self, setting):
        try:
            self._put(setting, self._given_back(setting))
        except OSError as error:
            if not self._answered(error):
                # It may never have reached the device, so it does not count.
                self.record.tries[setting] -= 1
                raise

    def _given_back(self, setting):
        """The value a setting has after a release."""
        raise NotImplementedError

    def _note(self, failing, now):
        """One notice while the device does not show its settings; it ends when it does."""
        error = HardwareAPIError('The device does not show its settings',
                                 reason='settings_unconfirmed') if failing else None
        report_plugin_read(self, error=error, group='readback', context={'stage': 'readback'} if failing else {},
                           scope=getattr(self, 'diagnostic_scope', 'plugin/battery') + '/readback',
                           include_partial=False, failure_code='plugin_operation_failed', now=now, brief=False)
