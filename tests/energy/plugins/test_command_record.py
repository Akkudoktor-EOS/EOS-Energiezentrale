"""The record of commands: what a device shows proves a command only after its delay, and never by an old value."""
import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport.command_record import CommandRecord, Shown

SETTLE_S = 360


class Clock:
    now = 1000.

    def __call__(self):
        return self.now


@pytest.fixture
def case():
    clock = Clock()
    record = CommandRecord(SETTLE_S, clock)
    record.start({'limit': 9000})
    return clock, record


def take(setting, value):
    """The device acknowledges everything."""


def fail(setting, value):
    raise OSError('declined')


def at(clock, record, seconds, value):
    clock.now = 1000. + seconds
    record.put('limit', value, take)


def look(clock, record, seconds, value):
    clock.now = 1000. + seconds
    return record.compare({'limit': value})


def test_a_value_is_proven_only_after_the_delay_of_the_device(case):
    clock, record = case
    at(clock, record, 0, 0)
    assert look(clock, record, 100, 0) == ([], 1000 + SETTLE_S) and record.open
    assert look(clock, record, SETTLE_S, 0) == ([], None) and not record.open


def test_an_earlier_value_is_late_only_after_the_delay(case):
    clock, record = case
    at(clock, record, 0, 0)
    assert look(clock, record, 359, 9000) == ([], 1000 + SETTLE_S)
    assert look(clock, record, SETTLE_S, 9000) == (['limit'], 1000 + 2 * SETTLE_S)


def test_commands_in_between_do_not_move_the_time_by_which_an_earlier_value_has_to_be_gone(case):
    clock, record = case
    for step in range(12):
        at(clock, record, step * 30, 5000 - step * 200)
    assert look(clock, record, 350, 9000) == ([], 1000 + SETTLE_S)
    # The lowest was never carried out, although the last command is only seconds old.
    assert look(clock, record, SETTLE_S, 9000)[0] == ['limit']
    # One that was in effect until a moment ago may still show.
    assert look(clock, record, SETTLE_S, 3000) == ([], 1000 + 330 + SETTLE_S)


def test_a_small_reduction_that_was_not_carried_out_is_found(case):
    clock, record = case
    at(clock, record, 0, 400)
    at(clock, record, 10, 300)
    assert look(clock, record, 370, 400)[0] == ['limit']


def test_a_value_of_somebody_else_ends_the_question_once_ours_had_its_time(case):
    clock, record = case
    at(clock, record, 0, 0)
    assert record.judge('limit', 1234) is Shown.OTHER and not record.knows('limit', 1234)
    assert look(clock, record, 10, 1234) == ([], 1000 + SETTLE_S) and record.open
    assert look(clock, record, SETTLE_S, 1234) == ([], None) and not record.open


def test_after_a_restart_any_value_may_be_an_earlier_one():
    clock = Clock()
    record = CommandRecord(SETTLE_S, clock)
    assert record.knows('limit', 1234) and record.judge('limit', 1234) is Shown.OPEN
    at(clock, record, 0, 9000)
    at(clock, record, 200, 8000)
    assert look(clock, record, 359, 1234)[0] == []
    assert look(clock, record, SETTLE_S, 1234)[0] == ['limit']


def test_a_lost_answer_leaves_the_value_open_and_it_is_sent_again(case):
    clock, record = case
    at(clock, record, 0, 0)
    with pytest.raises(OSError):
        record.put('limit', 500, fail)
    sent = []
    # Neither the former nor the new value counts as set.
    record.put('limit', 0, lambda *command: sent.append(command))
    assert sent == [('limit', 0)] and record.knows('limit', 500)


def test_a_refused_value_changes_nothing_and_is_never_taken_for_an_own_one(case):
    clock, record = case
    at(clock, record, 0, 0)
    clock.now += 50
    with pytest.raises(OSError):
        record.put('limit', 500, fail, refused=lambda error: True)
    assert record.sent == {'limit': 0} and record.at == {'limit': 1000} and not record.knows('limit', 500)
    assert look(clock, record, SETTLE_S, 0) == ([], None)


def test_a_refused_first_value_leaves_nothing_open(case):
    clock, record = case
    with pytest.raises(OSError):
        record.put('limit', 500, fail, refused=lambda error: True)
    assert not (record.open or record.sent or record.at) and record.judge('limit', 9000) is Shown.PROVEN


def test_a_value_not_carried_out_is_counted_until_the_device_lets_go_of_the_earlier_one(case):
    clock, record = case
    at(clock, record, 0, 0)
    for round_ in (1, 2):
        assert look(clock, record, round_ * SETTLE_S, 9000)[0] == ['limit']
        record.retry('limit')
        assert record.tries == {'limit': round_}
        record.put('limit', 0, take)
        assert look(clock, record, round_ * SETTLE_S + 100, 9000)[0] == [] and record.tries
    assert look(clock, record, 2 * SETTLE_S + 200, 0)[0] == [] and not record.tries


def test_dropped_settings_are_no_longer_asked_for_but_still_known(case):
    clock, record = case
    at(clock, record, 0, 0)
    record.drop('limit')
    assert not (record.open or record.sent) and record.knows('limit', 0) and record.knows('limit', 9000)


def test_values_are_compared_as_the_device_stores_them():
    record = CommandRecord(SETTLE_S, Clock(), pack=lambda setting, value: round(value, 1))
    record.start({'limit': 25})
    record.put('limit', 12.34, take)
    assert record.knows('limit', 12.3) and not record.knows('limit', 12.4)


def test_the_value_before_the_first_command_is_noted_only_once(case):
    _, record = case
    record.saw('limit', 1)
    record.saw('mode', 2)
    assert record.meant == {'limit': 9000, 'mode': 2}


def test_a_value_of_the_user_that_shows_right_after_a_command_does_not_close_that_command(case):
    clock, record = case
    record.put('limit', 3000, take)
    clock.now += 1000
    record.put('limit', 2000, take)
    clock.now += 5
    # The device may show the command only later.
    assert record.compare({'limit': 5555}) == ([], clock.now - 5 + SETTLE_S) and record.open == {'limit'}
    clock.now += SETTLE_S
    assert record.compare({'limit': 5555}) == ([], None) and not record.open


def test_a_setting_that_is_no_longer_commanded_starts_again_without_earlier_attempts(case):
    clock, record = case
    record.put('limit', 3000, take)
    clock.now += SETTLE_S
    assert record.compare({'limit': 9000})[0] == ['limit']
    record.retry('limit')
    record.drop('limit')
    assert not record.tries and not record.stuck and not record.open and not record.sent
    assert record.knows('limit', 3000)


def test_a_refused_command_after_a_restart_does_not_start_the_time_for_the_earlier_values(case):
    clock, _ = case
    record = CommandRecord(SETTLE_S, clock)
    with pytest.raises(OSError):
        record.put('limit', 3000, fail, refused=lambda error: True)
    clock.now += SETTLE_S
    record.put('limit', 2000, take)
    clock.now += 5
    # A value from before the restart may still show: the command has only just been taken.
    assert record.judge('limit', 1234) is Shown.OPEN
