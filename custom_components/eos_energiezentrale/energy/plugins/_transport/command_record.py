"""What a plugin has sent to a device, what of it is proven, and since when.

For devices in which a command stays until the next one. They may acknowledge a command without carrying it out, and
show a new value late. One record serves the commands, the release and the time after a restart alike.
"""
from enum import Enum, auto
from math import inf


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
        # The value sent last and when, and the settings for which that is not proven yet.
        self.meant, self.at, self.open = {}, {}, set()
        # Every earlier value and when it was replaced.
        self.left = {}
        # After a restart the earlier values are not known, so any may be one; when the first of them was replaced.
        self.unknown, self.first = True, {}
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

    def put(self, setting, value, command, refused=lambda error: False):
        """Send a value unless the device has acknowledged it already.

        ``command(setting, value)`` returns once the device has acknowledged it. Until then the value in the device is
        unknown, unless the error tells that it was ``refused``: then nothing has changed.
        """
        if self.sent.get(setting) == value:
            return
        before = [dict(table) for table in (self.sent, self.meant, self.at, self.first)]
        was_open, now, packed = setting in self.open, self.clock(), self.pack(setting, value)
        self.sent.pop(setting, None)
        if self.meant.get(setting, packed) != packed:
            self.left.setdefault(setting, {})[self.meant[setting]] = now
        self.meant[setting], self.at[setting] = packed, now
        self.first.setdefault(setting, now)
        self.open.add(setting)
        try:
            command(setting, value)
        except OSError as error:
            if refused(error):
                self.sent, self.meant, self.at, self.first = before
                if not was_open:
                    self.open.discard(setting)
            raise
        self.sent[setting] = value

    def knows(self, setting, shown):
        """Whether the device may show this value because of this plugin."""
        shown = self.pack(setting, shown)
        return self.unknown or shown == self.meant.get(setting) or shown in self.left.get(setting, {})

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
