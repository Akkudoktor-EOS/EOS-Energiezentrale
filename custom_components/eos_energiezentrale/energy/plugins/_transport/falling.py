"""Tells a device that needs minutes to follow a command from one that ignores it."""

# A battery power that falls by this much while it is watched is on its way. A PLENTICORE M G3 comes down from a
# charge by 8 W/s, so about 1 kW within the two minutes after which a command counts as ignored; what the house
# uses changes by less most of the time.
FALL_W = 500


class Falling:
    """The lowest battery power since a command is exceeded.

    Each time it has come down by ``FALL_W``, the time for which a command may be without effect starts anew. That
    ends by itself: the power cannot fall for ever, and one that rises again or stands still never counts.
    """

    def __init__(self):
        self.lowest = 0

    def start(self, watts):
        """The command is exceeded from now on."""
        self.lowest = abs(watts)

    def goes_on(self, watts):
        """Whether the power has come down since the start, or since this was last true."""
        if abs(watts) > self.lowest-FALL_W:
            return False
        self.lowest = abs(watts)
        return True
