"""Remote control of devices that show their state late: what a shown command means, and which limits are none."""
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_late
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_late import (
    OFF, START, FreeLimits, ShownCommand,
)


@pytest.fixture
def clock():
    now = [1000.]
    with patch.object(modbus_late, 'monotonic', side_effect=lambda: now[0]):
        yield lambda seconds: now.__setitem__(0, 1000. + seconds)


def judged(clock, commands, steps):
    for seconds, key, *meaning in steps:
        clock(seconds)
        if meaning:
            assert commands.judge(key) == meaning[0], (seconds, key)
        else:
            commands.add(key.strip('+!') if key else key, bool(key) and '!' in key)


@pytest.mark.parametrize('steps', [
    # Seconds, commands sent (+, ! anew) and shown, and what the latter means. The one before may be shown for 330 s.
    [(0, '+A'), (0, 'A', 'shown'), (10, '+B'), (340, 'A', 'late'), (340, 'B', 'shown'), (341, 'B', 'shown')],
    # Once the new one is shown, the old one comes from another control.
    [(0, '+A'), (0, 'A', 'shown'), (10, '+B'), (20, 'B', 'shown'), (25, 'A', 'foreign')],
    [(0, '+A'), (5, '+B'), (10, '+C'), (15, 'B', 'late'), (20, 'A', 'foreign')],
    # Off may be an answer without content or come from a restart of the device: the old one may still follow.
    [(0, '+A'), (0, 'A', 'shown'), (5, OFF), (10, OFF, 'shown'), (15, OFF, 'shown'), (335, 'A', 'late'),
     (336, 'A', 'foreign')],
    [(0, '+A'), (0, 'A', 'shown'), (5, OFF), (10, '+B'), (12, OFF, 'late'), (14, 'A', 'late')],
    # Not shown after 330 s and three times: the device does not take it.
    [(0, '+A'), (0, 'A', 'shown'), (10, '+B'), (341, 'A', 'late'), (341, '+B'), (342, '+B'), (342, 'A', 'stuck')],
    [(0, '+B'), (80, '+B'), (85, '+B'), (330, None, 'late'), (331, None, 'stuck')],
    # Gone after it was shown, or replaced by one of another control.
    [(0, '+A'), (0, 'A', 'shown'), (5, OFF, 'ended')], [(0, '+A'), (0, 'A', 'shown'), (5, None, 'foreign')],
    # Sent once more it may be shown late, and can end again. It may also not have ended: zeros may be an empty answer.
    [(0, '+A'), (0, 'A', 'shown'), (5, OFF, 'ended'), (5, '+A'), (335, OFF, 'late'), (335, 'A', 'shown'),
     (340, OFF, 'ended'), (340, '+B'), (345, 'A', 'late')],
    # Off is shown because the device has restarted, and only then the repeated A from before it was switched off.
    [(0, '+A'), (0, 'A', 'shown'), (5, OFF, 'ended'), (5, OFF), (5, OFF, 'shown'), (10, 'A', 'late'),
     (336, 'A', 'foreign')],
    [(0, '+A'), (0, 'A', 'shown'), (5, OFF, 'ended'), (5, '+A'), (5, 'A', 'shown'), (10, OFF, 'ended')],
    # The restart may also have been before other commands, which are still to be shown.
    [(0, '+A'), (1, '+B'), (2, '+A'), (100, 'A', 'shown'), (101, OFF, 'ended'), (101, '+A'), (102, OFF, 'late'),
     (103, OFF, 'late'), (104, 'B', 'late'), (105, 'A', 'shown')],
    # Switched on, the device waits for the command; that does not rule out an earlier one either.
    [(0, '+A'), (0, 'A', 'shown'), (5, '+B'), (6, START, 'late'), (7, 'A', 'late'), (8, 'B', 'shown')],
    [(0, '+A'), (100, '+A'), (200, '+A'), (330, START, 'late'), (331, START, 'stuck')],
    # Sent anew, it may take its time once more.
    [(0, '+A'), (0, 'A', 'shown'), (400, '+A!'), (401, 'A', 'shown'), (500, '+A'), (600, '+A'), (730, START, 'late'),
     (731, START, 'stuck'), (732, 'A', 'shown'), (733, OFF, 'ended')],
    [(0, '+A'), (0, 'A', 'shown'), (400, OFF, 'ended'), (400, '+A'), (500, '+A'), (600, '+A'), (730, OFF, 'late'),
     (731, OFF, 'stuck')],
    [(0, '+A'), (5, 'C', 'foreign')], [(0, '+A'), (5, None, 'late'), (5, OFF, 'late')],
    [(0, '+A'), (5, OFF), (5, None, 'foreign')],
    # An old A is taken for the new one, which was lost: B lasts until A was repeated.
    [(0, '+A'), (60, '+B'), (65, '+A'), (65, 'A', 'shown'), (300, 'B', 'late'), (300, '+A'), (315, '+A'),
     (630, 'B', 'late'), (646, 'B', 'foreign')],
    [(0, '+A'), (60, '+B'), (65, '+A'), (65, 'A', 'shown'), (390, 'B', 'late'), (396, '+A'), (396, 'B', 'foreign')],
    # That does not make another one last longer.
    [(0, '+C'), (5, '+A'), (10, '+B'), (15, '+C'), (16, 'C', 'shown'), (20, 'A', 'late'), (340, '+C'),
     (350, 'B', 'foreign')],
])
def test_a_shown_command_is_the_last_one_a_former_one_or_not_the_own(clock, steps):
    judged(clock, ShownCommand(), steps)


def test_a_command_is_surely_shown_when_no_earlier_one_of_its_kind_can_be_meant(clock):
    commands = ShownCommand()
    for steps, sure in (([(0, '+A'), (0, 'A', 'shown')], True), ([(5, OFF), (5, OFF, 'shown')], False),
                        ([(6, OFF, 'shown')], True), ([(10, '+A'), (11, '+B'), (12, '+A'), (13, 'A', 'shown')], False),
                        ([(341, 'A', 'shown')], False), ([(342, 'A', 'shown')], True)):
        judged(clock, commands, steps)
        assert commands.shown is sure and commands.taken
    judged(clock, commands, [(343, OFF, 'ended')])
    assert not commands.shown and not commands.taken


@pytest.mark.parametrize('former,steps', [
    ('AB', [(330, 'A', 'late'), (330, 'B', 'late'), (331, 'A', 'foreign')]), ('AB', [(5, 'C', 'foreign')]),
    # Without a note of the former commands, any one may be the own.
    ('', [(330, 'C', 'late'), (330, None, 'late'), (331, 'C', 'foreign')]),
    ('', [(5, '+C'), (6, 'C', 'shown'), (10, 'A', 'late'), (330, '+C'), (340, 'A', 'late'), (661, 'A', 'foreign')])])
def test_after_a_restart_former_commands_may_be_shown_for_a_while(clock, former, steps):
    commands = ShownCommand()
    clock(0)
    commands.expect(former)
    # Off may also be what the device was before them.
    judged(clock, commands, [(0, OFF), (0, OFF, 'shown'), (1, OFF, 'shown')])
    assert not commands.shown
    judged(clock, commands, steps)
    assert set(commands.keys()) <= {OFF, *former}


@pytest.mark.parametrize('steps', [
    # Seconds, limit, what the battery can take, and whether the limit is none.
    [(0, 850, 1000, True), (0, 849, 1000, False)],
    # The voltage swings: the same limit stays one until it was none for 5 minutes.
    [(0, 7800, 9300, False), (10, 7800, 8400, False), (20, 7800, 9300, False), (319, 7899, 8400, False),
     (320, 7800, 8400, True), (325, 7800, 9300, False)],
    # Another limit counts at once.
    [(0, 0, 9000, False), (5, 8000, 9000, True)], [(0, 7700, 9300, False), (5, 7800, 8400, True)]])
def test_a_limit_close_to_what_the_battery_can_take_is_none(clock, steps):
    limits = FreeLimits()
    for seconds, limit, most, free in steps:
        clock(seconds)
        assert limits.free('charge', limit, most) is free and limits.free('discharge', most, most) is True
