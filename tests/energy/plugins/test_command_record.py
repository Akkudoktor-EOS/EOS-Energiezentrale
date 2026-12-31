"""The record of commands: what a device shows proves a command only after its delay, and never by an old value."""
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport import command_record
from custom_components.eos_energiezentrale.energy.plugins._transport.command_record import (
    CommandRecord, RecordedCommands, Shown,
)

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


def shows(clock, record, seconds, value):
    clock.now = 1000. + seconds
    record.look({'limit': value})
    return record.shows('limit', value)


def test_a_device_shows_a_new_value_at_once_and_one_sent_before_only_when_the_look_cannot_be_older(case):
    clock, record = case
    at(clock, record, 0, 0)
    assert not shows(clock, record, 1, 9000) and shows(clock, record, 2, 0)
    # The own value again: what shows now may be from before the first command, until the 0 has shown.
    at(clock, record, 3, 9000)
    assert not shows(clock, record, 4, 0) and shows(clock, record, 5, 9000)
    # And back at once: the 0 of before may still show.
    at(clock, record, 6, 0)
    assert shows(clock, record, 7, 0)
    at(clock, record, 8, 9000)
    at(clock, record, 9, 0)
    assert not shows(clock, record, 10, 0)


def test_a_value_sent_before_that_never_showed_counts_after_the_delay(case):
    clock, record = case
    at(clock, record, 0, 0)
    at(clock, record, 10, 9000)
    assert not shows(clock, record, 10 + SETTLE_S - 1 - 10, 9000) and shows(clock, record, SETTLE_S, 9000)


def test_what_the_device_shows_after_a_restart_is_known_as_an_earlier_value():
    clock = Clock()
    record = CommandRecord(SETTLE_S, clock)
    record.look({'limit': 4000})
    at(clock, record, 0, 1000)
    at(clock, record, 1, 4000)
    assert not shows(clock, record, 2, 4000) and shows(clock, record, SETTLE_S, 4000)


class Driver(RecordedCommands):
    """Two settings in a device that does what the test says."""
    LIMITS = ('limit',)
    released_at = None

    def __init__(self):
        self.clock, self.shown = Clock(), {'limit': 9000, 'mode': 0}
        self.drives, self.writes, self.wait = None, [], None
        self.record = CommandRecord(SETTLE_S, self.clock)
        self.record.start(self.shown)
        self.error, self.unreadable, self.ignore = None, False, set()
        self._own_charge, self.charging, self.over, self.held = False, None, False, True

    def hold_limits(self, held):
        self.held = held

    def _look(self):
        if self.unreadable:
            raise OSError('no answer')
        return dict(self.shown), self.drives

    def _send(self, setting, value):
        self.writes.append((setting, value))
        if self.error:
            raise self.error
        if setting not in self.ignore:
            self.shown[setting] = value

    def _put(self, setting, value):
        self._expect(setting, value)
        self.record.put(setting, value, self._send)

    def _answered(self, error):
        return str(error) == 'declined'

    def _measured(self):
        pass

    def _charge_over(self):
        return self.over

    def _forget_charge(self):
        self._own_charge = False

    def _given_back(self, setting):
        return {'limit': 9000, 'mode': 0}[setting]

    def _finish_release(self):
        return self.wait

    def at(self, seconds):
        """Look at this time; returns whether something is reported, None without a look."""
        self.clock.now = 1000. + seconds
        with patch.object(command_record, 'report_plugin_read') as report:
            self._compare(None)
        return report.call_args.kwargs['error'] is not None if report.called else None


def test_settings_that_cannot_be_read_are_reported_after_a_while_also_without_a_release():
    driver = Driver()
    driver._put('limit', 0)
    driver.unreadable = True
    assert [driver.at(seconds) for seconds in (0, SETTLE_S, SETTLE_S + 1799, SETTLE_S + 1800)] == [None] * 3 + [True]
    driver.unreadable = False
    assert driver.at(SETTLE_S + 1801) is False and driver.compare_at is None


def test_a_setting_without_effect_stays_reported_when_another_one_is_looked_at():
    driver = Driver()
    driver.ignore = {'limit'}
    driver._put('limit', 0)
    for number in range(1, 4):
        assert driver.at(number * SETTLE_S) is False
        driver._put('limit', 0)
    driver.at(4 * SETTLE_S)
    driver._put('limit', 0)
    driver.compare_at = 0
    # Only seconds after it was sent once more its old value may still show, but it has not gone yet.
    assert driver.at(4 * SETTLE_S + 5) is True


@pytest.mark.parametrize('drives', ['other', 'unknown'])
def test_nothing_is_repeated_after_the_release_while_another_control_drives_the_battery(drives):
    driver = Driver()
    driver.ignore = {'limit'}
    driver._put('limit', 0)
    driver.shown['limit'] = 0
    driver.clock.now += SETTLE_S
    driver._compare(None)
    driver._put('limit', 9000)
    driver.released_at, driver.drives, driver._own_charge = driver.clock.now, drives, True
    writes = len(driver.writes)
    for number in range(2, 9):
        assert driver.at(number * SETTLE_S) is (number >= 6)
    assert len(driver.writes) == writes and not driver.record.tries and driver.held
    # A charge of our own is over then, but not one nobody can tell.
    assert driver._own_charge == (drives == 'unknown')
    driver.drives, driver.ignore = None, set()
    driver.at(9 * SETTLE_S)
    assert driver.writes[writes:] == [('limit', 9000)]
    assert driver.at(10 * SETTLE_S) is False and not driver.held and not driver.released


def test_a_released_device_is_repeated_three_times_and_answers_that_get_lost_do_not_count():
    driver = Driver()
    driver._put('limit', 0)
    driver.at(SETTLE_S)
    driver.ignore = {'limit'}
    driver._put('limit', 9000)
    driver.released_at = driver.clock.now
    driver.error = OSError('lost')
    for number in range(2, 5):
        driver.at(number * SETTLE_S)
    assert driver.record.tries['limit'] == 0 and len(driver.writes) == 5
    driver.error = None
    for number in range(5, 30):
        driver.at(number * SETTLE_S)
    assert len(driver.writes) == 8 and driver.held


def test_one_the_device_declines_counts_and_the_next_setting_still_follows():
    driver = Driver()
    for setting in ('limit', 'mode'):
        driver._put(setting, 1)
    driver.at(SETTLE_S)
    driver.ignore = {'limit', 'mode'}
    for setting in ('limit', 'mode'):
        driver._put(setting, driver._given_back(setting))
    driver.released_at = driver.clock.now
    driver.writes.clear()
    driver.error = OSError('declined')
    driver.at(2 * SETTLE_S)
    assert sorted(driver.writes) == [('limit', 9000), ('mode', 0)] and set(driver.record.tries.values()) == {1}


def test_a_running_charge_is_only_repeated_by_its_commands():
    driver = Driver()
    driver.ignore, driver.charging = {'limit', 'mode'}, 4000
    for setting in ('limit', 'mode'):
        driver._put(setting, 1)
    driver.at(SETTLE_S)
    assert set(driver.record.sent) == {'mode'}


def test_the_mark_waits_for_what_has_to_follow_after_a_release():
    driver = Driver()
    driver._put('limit', 0)
    driver.at(SETTLE_S)
    driver._put('limit', 9000)
    driver.released_at = driver.clock.now
    driver.wait = 1000. + 2 * SETTLE_S + 30
    assert driver.at(2 * SETTLE_S) is False and driver.held and driver.compare_at == driver.wait
    driver.wait = None
    assert driver.at(2 * SETTLE_S + 29) is None and driver.held
    driver.at(2 * SETTLE_S + 30)
    assert not driver.held and driver.compare_at is None and not driver.record.sent


def test_the_mark_of_a_charge_ends_once_that_is_proven():
    for over in (False, True):
        driver = Driver()
        driver._own_charge, driver.over = True, over
        driver._put('mode', 1)
        driver.at(SETTLE_S)
        assert driver._own_charge != over


def test_with_control_on_a_setting_without_effect_is_sent_again_after_three_times_only_rarely():
    driver = Driver()
    driver.LATE_S = 10 * SETTLE_S
    driver.ignore = {'limit'}
    for number in range(1, 30):
        driver._put('limit', 0)
        driver.at(number * SETTLE_S)
    assert len(driver.writes) == 6


def test_a_value_the_device_shows_after_a_lost_answer_counts_as_sent(case):
    clock, record = case
    with pytest.raises(OSError):
        record.put('limit', 0, fail)
    assert not record.sent
    record.put('limit', 0, fail, shown=0)
    assert record.sent == {'limit': 0} and not record.unanswered
