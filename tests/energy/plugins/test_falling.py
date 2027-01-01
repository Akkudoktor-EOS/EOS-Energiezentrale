"""A battery power that comes down slowly follows its command, one that stays does not."""
import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport.falling import FALL_W, Falling


@pytest.mark.parametrize('sign', [1, -1], ids=['charge', 'discharge'])
@pytest.mark.parametrize('powers, expected', [
    ([4501, 4500, 4001, 4000], [False, True, False, True]),
    # Once down it has to fall again, and a rise in between does not help.
    ([4500, 4500, 5000, 4400, 4001], [True, False, False, False, False]),
    ([5000, 6000, 5500, 4800], [False] * 4),
])
def test_only_a_further_fall_counts(sign, powers, expected):
    falling = Falling()
    falling.start(sign * 5000)
    assert FALL_W == 500 and [falling.goes_on(sign * power) for power in powers] == expected


def test_a_new_start_forgets_the_power_from_before():
    falling = Falling()
    falling.start(1000)
    falling.start(5000)
    assert falling.goes_on(4000)
