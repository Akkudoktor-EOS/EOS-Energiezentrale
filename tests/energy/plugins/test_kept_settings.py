"""Limits that stay in a storage as settings: confirmation, repetition and return, against a made-up device."""
from contextlib import contextmanager, suppress
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings
from custom_components.eos_energiezentrale.energy.plugins._transport.kept_settings import LATE_S, REPEATS, KeptSettings
from custom_components.eos_energiezentrale.energy.sdk import BatteryDriver, PluginInfo

from helpers.common import NOW

LOW, HIGH, RATE = range(3)
OWN = {LOW: 10, HIGH: 20, RATE: 50}
BLOCK, SLOW = {LOW: 80, HIGH: 90}, {RATE: 70}
MINUTE, SETTLE = 60, KeptSettings.SETTLE_S


class Refused(OSError):
    reason = 'rejected'


class Limits(KeptSettings):
    SETTINGS = {LOW: 'low', HIGH: 'high', RATE: 'rate'}
    RANGES = {LOW: range(1, 101), HIGH: range(1, 101), RATE: range(101)}
    GROUPS = (LOW, HIGH), (RATE,)
    BLOCKS = {LOW: (80,), RATE: (0,)}
    STAGE = 'battery_settings'

    def __init__(self, device, held=False, settings=None):
        driver = SimpleNamespace(info=PluginInfo('made_up', 'Made up', 'battery'), telemetry_status=[],
                                 limits_held=held, held_settings=settings or {}, held_listener=None)
        driver.hold_limits = lambda *mark: BatteryDriver.hold_limits(driver, *mark)
        super().__init__(driver, device)
        self.number = None

    def read(self, since):
        if not self.connection.keeps:
            return self.connection.read()
        # Like a plugin that uses the same answer for its own checks.
        if self.connection.cached is None or self.connection.cached[0] < since:
            self.connection.cached = self.connection.now, self.connection.read()
        return self.connection.cached[1]

    def device(self, since):
        if self.connection.serial == 'read only':
            self.connection.fail('identity', 0, '', 'read_only_device')
        if self.number is None or self.number[0] < since:
            self.number = self.connection.now, self.connection.serial
            self.connection.asked.append('device')
        return self.number[1]

    def write(self, words):
        self.connection.write(words)

    def refused(self, error):
        return isinstance(error, Refused)

    def possible(self, address, word, own):
        return own[address] <= word <= 90

    def prove(self, since):
        self.connection.proofs += 1
        self.connection.asked.append('prove')

    @property
    def notes(self):
        return [notice['details']['reason'] for notice in self.driver.telemetry_status]


class Device:
    """The settings as a device keeps them. ``ignored`` values are acknowledged only, ``shown`` ones always read."""

    def __init__(self):
        self.now, self.values, self.writes, self.reads, self.proofs = 1000, dict(OWN), [], 0, 0
        self.diagnostics, self.ignored, self.shown, self.failure = {}, set(), {}, {}
        self.blocked, self.serial, self.keeps, self.cached = False, None, False, None
        # What was asked before a write, in this order.
        self.asked = []

    def read(self):
        self.reads += 1
        self.asked.append('read')
        if 'read' in self.failure:
            self.diagnostics['failure'] = 'settings'
            raise ConnectionError
        return {**self.values, **self.shown}

    def write(self, words):
        self.writes.append(words)
        failure = self.failure.get(next(iter(words)))
        if failure is not Refused:
            self.values.update({key: word for key, word in words.items() if (key, word) not in self.ignored})
        if failure:
            self.diagnostics['failure'] = 'settings'
            raise failure

    def fail(self, stage, address, message, reason):
        self.diagnostics['failure'] = 'settings'
        raise Failure(message, stage, address, reason)

    def unread(self, stage, address):
        self.fail(stage, address, '', 'invalid_response')


def in_order(settings, own):
    return own[LOW] < own[HIGH]


class Failure(OSError):
    def __init__(self, message, stage, address, reason):
        super().__init__(message)
        self.stage, self.address, self.reason = stage, address, reason


@contextmanager
def limits(**options):
    """The settings of a storage, and ``run`` for control cycles: a reading, then the command."""
    device = Device()
    with patch.object(kept_settings, 'monotonic', side_effect=lambda: device.now):
        settings = Limits(device, **options)

        def run(seconds, command=None, step=10, settings=settings):
            for _ in range(0, seconds, step):
                device.now += step
                settings.confirm(NOW)
                if command is not None:
                    limit(settings, command)
        yield settings, device, run


def limit(settings, words):
    def check(since):
        if settings.connection.blocked:
            raise Refused
    settings.command(check, lambda own: {**own, **words})


def restarted(settings):
    return Limits(settings.connection, settings.driver.limits_held, settings.driver.held_settings)


def test_limits_are_given_back_and_the_mark_ends_once_the_device_has_shown_the_own_settings():
    with limits() as (settings, device, run):
        run(MINUTE, {})
        assert not device.writes and settings.driver.limits_held is False and settings.returned()
        run(MINUTE, BLOCK)
        assert device.writes == [BLOCK] and settings.driver.held_settings == {'low': 10, 'high': 20, 'rate': 50}
        assert (settings.limit(LOW), settings.limit(RATE), settings.returned()) == (80, None, False)
        settings.give_back()
        assert device.values == OWN and settings.returned()
        run(SETTLE-10)
        assert settings.driver.limits_held is True
        run(20)
        assert settings.driver.limits_held is False and len(device.writes) == 2 and settings.notes == []


def test_a_write_relies_on_nothing_read_before():
    with limits() as (settings, device, run):
        run(MINUTE, {})
        assert device.reads == 1
        # Changed by the user a moment ago.
        device.values[LOW] = 15
        limit(settings, BLOCK)
        assert settings.driver.held_settings['low'] == 15
        device.blocked = True
        with pytest.raises(Refused):
            limit(settings, SLOW)
        assert device.writes == [BLOCK]


def test_settings_that_need_no_write_are_read_as_rarely_as_the_plugin_says():
    with patch.object(Limits, 'MAX_AGE_S', SETTLE), limits() as (settings, device, run):
        run(2*SETTLE, {})
        assert device.reads == 2


def test_settings_that_are_only_compared_are_not_read_with_every_measurement():
    with limits() as (settings, device, run):
        run(2*SETTLE, BLOCK)
        device.reads = 0
        run(10*MINUTE)
        assert 8 <= device.reads <= 10


def test_a_limit_that_vanishes_again_and_again_is_not_written_every_time():
    with limits() as (settings, device, run):
        for _ in range(3*REPEATS):
            run(2*SETTLE, SLOW)
            device.values = dict(OWN)
        assert len(device.writes) == 1+REPEATS


@pytest.mark.parametrize('minutes', [10, 50])
def test_another_control_that_always_restores_the_value_of_the_user_is_reported_and_not_fought(minutes):
    with limits() as (settings, device, run):
        for _ in range(24*60//minutes):
            run(minutes*MINUTE, SLOW)
            device.values[RATE] = OWN[RATE]
        run(2*MINUTE, SLOW)
        assert len(device.writes) <= 1+REPEATS+24*3600/LATE_S and settings.notes == ['settings_unconfirmed']


def test_a_limit_the_device_has_shown_for_long_has_all_its_repetitions_again():
    with limits() as (settings, device, run):
        device.ignored = {(RATE, 70)}
        run((REPEATS+1)*(SETTLE+MINUTE), SLOW)
        assert len(device.writes) == 1+REPEATS and settings.notes == ['settings_unconfirmed']
        device.ignored, device.values[RATE] = set(), 70
        run(65*MINUTE, SLOW)
        assert settings.notes == []
        # Lost by the device later on: a case of its own, not the fifth attempt of the first one.
        device.values[RATE], device.ignored = OWN[RATE], {(RATE, 70)}
        run(2*MINUTE, SLOW)
        assert len(device.writes) == 2+REPEATS and settings.notes == []
        run((REPEATS+1)*(SETTLE+MINUTE), SLOW)
        assert len(device.writes) == 1+2*REPEATS and settings.notes == ['settings_unconfirmed']


def test_a_limit_without_an_answer_that_is_shown_after_the_return_is_not_the_users():
    with limits() as (settings, device, run):
        device.failure = {RATE: ConnectionResetError}
        with pytest.raises(ConnectionResetError):
            limit(settings, SLOW)
        device.failure = {}
        settings.give_back()
        device.shown = {RATE: 70}
        run(2*MINUTE)
        assert settings.driver.held_settings['rate'] == 50


def test_after_a_restart_the_mark_ends_with_the_own_settings_although_their_return_was_refused():
    with limits() as (settings, device, run):
        run(MINUTE, SLOW)
        settings, device.values, device.failure = restarted(settings), dict(OWN), {LOW: Refused, RATE: Refused}
        with pytest.raises(Refused):
            settings.give_back()
        run(SETTLE+MINUTE, settings=settings)
        assert settings.driver.limits_held is False


def test_a_limit_is_repeated_only_by_a_command_a_few_times_and_then_rarely():
    with limits() as (settings, device, run):
        device.ignored = {(LOW, 80)}
        run(10, BLOCK)
        run(2*SETTLE)
        assert device.writes == [BLOCK]
        run(4*SETTLE+10, BLOCK)
        assert device.writes == [BLOCK, *[{LOW: 80}]*3] and settings.notes == ['settings_unconfirmed']
        run(5*3600, BLOCK, step=MINUTE)
        assert len(device.writes) == 4
        run(2*3600, BLOCK, step=MINUTE)
        assert len(device.writes) == 5
        device.ignored = set()
        run(6*3600, BLOCK, step=MINUTE)
        assert device.values[LOW] == 80 and settings.notes == []


@pytest.mark.parametrize('command', [None, {}])
def test_a_return_is_repeated_by_reading_a_few_times_and_then_left_to_the_user(command):
    with limits() as (settings, device, run):
        run(10, BLOCK)
        device.ignored = {(HIGH, 20)}
        settings.give_back()
        run(3*SETTLE, command)
        assert settings.notes == []
        run(7*3600, command, step=MINUTE)
        assert device.writes[2:] == [{HIGH: 20}]*3 and settings.driver.limits_held
        assert settings.notes == ['settings_unconfirmed']
        device.values[HIGH] = 30
        run(2*MINUTE)
        assert settings.notes == [] and settings.driver.limits_held is False


@pytest.mark.parametrize('first, second', [(BLOCK, OWN), (BLOCK, {**OWN, LOW: 60}), ({}, BLOCK)])
def test_a_new_value_gets_all_its_repetitions(first, second):
    with limits() as (settings, device, run):
        run(10, BLOCK)
        device.ignored = {(LOW, 80), (LOW, 10)}
        device.values[LOW] = 10 if first else 80
        run(5*SETTLE, first)
        device.ignored = {(LOW, second[LOW])}
        device.shown = {LOW: 10 if second[LOW] != 10 else 80}
        run(10, second)
        writes = len(device.writes)
        run(3*SETTLE+10, second)
        assert device.writes[writes:] == [{LOW: second[LOW]}]*3


def test_every_setting_has_its_own_deadline():
    with limits() as (settings, device, run):
        device.ignored = {(LOW, 80)}
        for _ in range(3):
            run(2*MINUTE, BLOCK)
            run(2*MINUTE, {**BLOCK, **SLOW})
        assert {LOW: 80} in device.writes


@pytest.mark.parametrize('failure', [ConnectionResetError, Refused])
def test_a_command_ends_with_the_first_setting_that_fails_and_the_return_does_not(failure):
    both = {**BLOCK, **SLOW}
    with limits() as (settings, device, run):
        run(10, {})
        device.failure = {LOW: failure}
        with pytest.raises(failure):
            limit(settings, both)
        assert device.writes == [BLOCK] and settings.limit(RATE) is None
        device.failure = {}
        limit(settings, both)
        assert device.writes[1:] == [BLOCK, SLOW] and device.values == both
        # Every setting that is given back is worth having; the first failure is the one to report.
        device.failure = {LOW: failure, RATE: TimeoutError}
        with pytest.raises(failure):
            settings.give_back()
        assert device.writes[3:] == [{LOW: 10, HIGH: 20}, {RATE: 50}] and device.values[RATE] == 50


def test_a_repeated_return_goes_on_after_a_setting_that_fails():
    back = [{LOW: 10, HIGH: 20}, {RATE: 50}]
    with limits() as (settings, device, run):
        run(10, {**BLOCK, **SLOW})
        device.ignored = set(OWN.items())
        settings.give_back()
        device.failure = {LOW: ConnectionResetError}
        device.diagnostics['failure'] = 'solar'
        run(SETTLE)
        assert device.writes[2:] == [*back, *back] and device.diagnostics['failure'] == 'solar'


def test_a_refused_setting_holds_up_no_other_one():
    with limits() as (settings, device, run):
        run(10, {**BLOCK, **SLOW})
        device.failure = {LOW: Refused}
        with pytest.raises(Refused):
            settings.give_back()
        assert device.values[RATE] == 50 and settings.limit(LOW) == 80 and not settings.returned()
        device.failure = {}
        # Acknowledged, but not carried out; then one of the two is refused.
        device.ignored = {(LOW, 10), (RATE, 50)}
        device.values.update(SLOW)
        settings.give_back()
        device.ignored, device.failure = set(), {LOW: Refused}
        run(2*SETTLE)
        assert device.values[RATE] == 50 and device.values[LOW] == 80 and settings.notes == []
        run(2*SETTLE)
        assert settings.notes == ['settings_unconfirmed']


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('before, seconds', [(MINUTE, 0), (MINUTE, 30), (2*SETTLE, 0)])
def test_a_limit_that_somebody_else_has_replaced_is_not_written_over(restart, before, seconds):
    with limits() as (settings, device, run):
        run(before, {**BLOCK, **SLOW})
        device.values[LOW] = 95
        settings = restarted(settings) if restart else settings
        run(seconds, settings=settings)
        for _ in range(2):
            with pytest.raises(Failure) as failure:
                limit(settings, BLOCK)
            assert (failure.value.reason, failure.value.address) == ('forcible_foreign', LOW)
        settings.give_back()
        # As long as it may be an older one than the limit, it is written again.
        again = {} if before > SETTLE and not restart else {LOW: 95}
        assert device.writes[1:] == [SLOW, {**again, HIGH: 20}, {RATE: 50}]
        run(SETTLE+MINUTE, settings=settings)
        assert settings.driver.limits_held is False and device.values == {LOW: 95, HIGH: 20, RATE: 50}
        # The end of control has settled it: a new one starts from there.
        limit(settings, SLOW)
        assert settings.driver.held_settings['low'] == 95


@pytest.mark.parametrize('words, back', [({LOW: 80}, []), (BLOCK, [{HIGH: 20}])])
def test_a_replaced_limit_ends_control_although_another_setting_was_changed_after_it(words, back):
    with limits() as (settings, device, run):
        run(2*SETTLE, words)
        device.values[LOW] = 95
        run(2*MINUTE)
        device.values[RATE] = 40
        run(2*MINUTE)
        with pytest.raises(Failure) as failure:
            limit(settings, BLOCK)
        assert failure.value.address == LOW
        # The release settles it, also with nothing of this plugin left in the device.
        settings.give_back()
        limit(settings, BLOCK)
        assert device.writes == [words, *back, BLOCK]


def test_an_impossible_answer_is_neither_remembered_nor_kept_and_nothing_is_written():
    with limits() as (settings, device, run):
        device.shown = {RATE: 0xFFFF}
        with pytest.raises(Failure) as failure:
            limit(settings, BLOCK)
        assert (failure.value.reason, failure.value.address) == ('invalid_response', RATE)
        assert not device.writes and settings.driver.limits_held is False
        device.shown = {}
        limit(settings, BLOCK)
        assert settings.driver.held_settings['rate'] == 50
        run(10)
        device.shown = {RATE: 0xFFFF}
        with pytest.raises(Failure):
            settings.give_back()
        assert device.writes == [BLOCK] and settings.driver.held_settings['rate'] == 50


def test_a_zero_of_somebody_else_stays_after_a_restart():
    with limits() as (settings, device, run):
        run(MINUTE, {**BLOCK, **SLOW})
        device.values[RATE] = 0
        run(2*MINUTE)
        restarted(settings).give_back()
        assert device.values == {**OWN, RATE: 0}


def test_another_device_gets_neither_a_limit_nor_the_settings_of_this_one():
    with limits() as (settings, device, run):
        device.serial = 1
        run(10, BLOCK)
        # Acknowledged, but not carried out: repeated by reading alone.
        device.ignored = {(LOW, 10)}
        settings.give_back()
        device.ignored = set()
        # A number that is missing or changes tells nothing, however long.
        for device.serial, cause, seconds in ((2, 'device_identity', SETTLE), (None, 'device_identity', 1800),
                                              (3, 'device_identity', SETTLE), ('read only', 'read_only_device', 1800)):
            run(seconds)
            after = restarted(settings)
            for call in partial(limit, settings, SLOW), partial(limit, after, SLOW), after.give_back:
                with pytest.raises(Failure) as failure:
                    call()
                assert failure.value.reason == cause
        # The return stays open, which is reported.
        assert len(device.writes) == 2 and settings.driver.limits_held and settings.notes == ['settings_unconfirmed']
        device.serial = 1
        run(2*SETTLE)
        assert device.values == OWN and settings.driver.limits_held is False


@pytest.mark.parametrize('call', ['read', 'command', 'release'])
def test_an_exchanged_device_ends_the_mark_and_is_taken_over_like_a_new_one(caplog, call):
    with limits() as (settings, device, run):
        device.serial = 12345
        run(MINUTE, BLOCK)
        device.values[LOW] = 95
        run(70)
        former, new = device.values, {LOW: 30, HIGH: 40, RATE: 60}
        # With the former one in between it was not exchanged yet.
        for device.values, device.serial, seconds in (new, 67890, SETTLE), (former, 12345, 70), (new, 67890, 0):
            run(seconds)
        for seconds in 10, 280:
            run(seconds)
            with pytest.raises(Failure):
                settings.give_back()
        # Late enough now, but the last number was read before that.
        run(50)
        assert settings.driver.limits_held and len(device.writes) == 1 and not caplog.records
        device.now += 40
        {'read': lambda: run(10), 'release': settings.give_back, 'command': lambda: limit(settings, {})}[call]()
        assert settings.driver.limits_held is False and len(device.writes) == 1
        limit(settings, BLOCK)
        assert settings.driver.held_settings == {'low': 30, 'high': 40, 'rate': 60, 'device': 67890}
        assert device.proofs == 2
        run(2*SETTLE, BLOCK)
        logged = [record.getMessage() for record in caplog.records if record.levelname == 'WARNING'
                  and 'device_exchanged' in record.getMessage()]
        assert len(logged) == 1 and '12345' not in logged[0] and '67890' not in logged[0]


def test_a_return_is_not_repeated_to_a_device_exchanged_since_its_number_was_read():
    with limits() as (settings, device, run):
        device.serial = 1
        run(MINUTE, BLOCK)
        device.ignored = {(LOW, 10), (HIGH, 20)}
        settings.give_back()
        device.failure = {'read': True}
        run(SETTLE+10)
        # The other one has the same limits, but they are those of its user.
        device.failure, device.serial = {}, 2
        device.writes.clear()
        run(SETTLE)
        assert not device.writes and settings.driver.limits_held is True


@pytest.mark.parametrize('call', ['command', 'release'])
def test_another_device_is_noticed_although_the_remembered_settings_are_incomplete(caplog, call):
    with limits() as (settings, device, run):
        device.serial = 1
        run(MINUTE, SLOW)
        settings.driver.held_settings = {'low': 10, 'device': 1}
        settings, device.serial, device.values = restarted(settings), 2, dict(OWN)
        device.writes.clear()
        start = device.now
        while not device.writes and device.now < start+4*SETTLE:
            device.now += 10
            with suppress(Failure):
                limit(settings, SLOW) if call == 'command' else settings.give_back()
        if call == 'command':
            assert device.now-start >= SETTLE and settings.driver.held_settings == {
                'low': 10, 'high': 20, 'rate': 50, 'device': 2}
        else:
            assert not device.writes and settings.driver.limits_held is False
        assert device.proofs == 1+(call == 'command') and 'settings_assumed' not in caplog.text


def test_settings_of_another_device_do_not_become_the_users_in_the_former_one():
    with limits() as (settings, device, run):
        device.serial = 1
        run(SETTLE+MINUTE, SLOW)
        kept = dict(settings.driver.held_settings)
        # Exchanged between a look at the device and the next one at its settings.
        settings.device(device.now)
        device.serial, device.values = 2, {LOW: 30, HIGH: 80, RATE: 40}
        run(2*MINUTE)
        assert settings.driver.held_settings == kept and settings.replaced is None


def test_settings_are_not_taken_for_the_users_after_a_look_at_the_device_before_it():
    with limits() as (settings, device, run):
        device.serial = 1
        run(MINUTE, SLOW)
        settings.driver.held_settings = {'low': 10, 'device': 1}
        settings.device(device.now)
        device.now, device.serial, device.values = device.now+10, 2, dict(OWN)
        with pytest.raises(Failure) as caught:
            limit(settings, SLOW)
        assert caught.value.reason == 'device_identity' and len(device.writes) == 1


@pytest.mark.parametrize('carried_out', [False, True])
@pytest.mark.parametrize('call', ['command', 'release'])
def test_a_value_without_an_answer_is_sent_a_few_times_and_then_the_device_decides(call, carried_out):
    with limits() as (settings, device, run):
        if call == 'release':
            run(MINUTE, SLOW)
        device.failure = {RATE: ConnectionResetError}
        device.ignored = set() if carried_out else {(RATE, 50), (RATE, 70)}
        device.writes.clear()
        cause = None
        for _ in range(0, 2*3600, 10):
            device.now += 10
            settings.confirm(NOW)
            try:
                limit(settings, SLOW) if call == 'command' else settings.give_back()
                cause = None
            except ConnectionResetError as error:
                cause = error
        # Without an effect a few more series, each after the device had time to show it.
        assert len(device.writes) == (REPEATS if carried_out else REPEATS*(1+REPEATS))
        assert (cause is None) is carried_out
        assert settings.notes == ([] if carried_out else ['settings_unconfirmed'])
        assert settings.driver.limits_held is (call == 'command' or not carried_out)


def test_a_setting_missing_in_an_answer_confirms_nothing():
    with limits() as (settings, device, run):
        run(MINUTE, SLOW)
        device.ignored = {(RATE, 50)}
        settings.give_back()
        device.read = lambda: {LOW: 10, HIGH: 20}
        run(2*SETTLE)
        assert settings.driver.limits_held is True and device.values[RATE] == 70
        with pytest.raises(Failure) as caught:
            limit(settings, {})
        assert caught.value.reason == 'invalid_response'


@pytest.mark.parametrize('keeps', [False, True])
def test_a_value_the_user_has_set_since_an_earlier_look_is_the_own_one(keeps):
    with limits() as (settings, device, run):
        device.keeps = keeps
        settings.read(device.now)
        device.now += 30
        device.values[RATE] = 40
        limit(settings, SLOW)
        assert settings.driver.held_settings['rate'] == 40


def test_what_a_check_has_read_for_the_same_command_is_not_asked_again():
    with limits() as (settings, device, run):
        device.keeps = True
        run(MINUTE, {})
        device.reads = 0

        def check(since):
            settings.read(since)
            device.now += 1
        settings.command(check, lambda own: {**own, **SLOW})
        assert device.reads == 1 and device.writes == [SLOW]


def test_a_value_that_arrives_with_a_later_try_has_its_own_time_to_be_shown():
    with limits() as (settings, device, run):
        run(MINUTE, SLOW)
        device.failure, device.ignored = {RATE: ConnectionResetError}, {(RATE, 50)}
        for wait in 140, 140:
            with pytest.raises(ConnectionResetError):
                settings.give_back()
            run(wait)
        device.failure, device.ignored, device.shown = {}, set(), {RATE: 70}
        settings.give_back()
        run(SETTLE-10)
        assert len(device.writes) == 4
        device.shown = {}
        run(20)
        assert settings.driver.limits_held is False


def test_the_deadline_of_a_value_without_an_answer_begins_with_the_first_try():
    with limits() as (settings, device, run):
        run(MINUTE, SLOW)
        device.failure = {RATE: ConnectionResetError}
        for wait in 200, SETTLE-190:
            with pytest.raises(ConnectionResetError):
                settings.give_back()
            run(wait)
        assert settings.driver.limits_held is False


def test_a_limit_the_battery_passes_is_sent_once_more_although_earlier_tries_had_no_answer():
    with limits() as (settings, device, run):
        device.failure = {RATE: ConnectionResetError}
        for _ in range(REPEATS-1):
            with pytest.raises(ConnectionResetError):
                limit(settings, SLOW)
        device.failure = {}
        limit(settings, SLOW)
        settings.watch(True)
        run(80, SLOW)
        assert len(device.writes) == REPEATS+1


def test_a_device_that_must_not_be_written_to_is_not_taken_over():
    with limits() as (settings, device, run):
        device.serial = 'read only'
        with pytest.raises(Failure):
            limit(settings, BLOCK)
        assert not device.writes and settings.driver.limits_held is False


def test_a_mark_from_before_the_device_was_remembered_is_still_good():
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        device.serial = 1
        restarted(settings).give_back()
        assert device.values == OWN


@pytest.mark.parametrize('restart', [False, True])
def test_a_setting_changed_before_the_limit_but_shown_after_it_is_what_the_release_writes(restart):
    with limits() as (settings, device, run):
        # The user has just set 95; the device still shows 10, carries out the limit and shows the 95 for a while.
        limit(settings, BLOCK)
        device.shown = {LOW: 95}
        settings = restarted(settings) if restart else settings
        run(70, settings=settings)
        with pytest.raises(Failure) as failure:
            limit(settings, BLOCK)
        assert failure.value.reason == 'forcible_foreign' and settings.driver.held_settings['low'] == 95
        settings.give_back()
        device.shown = {}
        run(2*SETTLE, settings=settings)
        assert device.values == {**OWN, LOW: 95} and settings.driver.limits_held is False


def test_nothing_is_written_over_another_control_that_takes_over_before_the_return_is_shown():
    with limits() as (settings, device, run):
        def adopt(own, foreign, shown):
            """Whoever changes the rate has taken over the other settings as they are."""
            settings.settings.update({key: replace(settings.settings[key], sent=shown[key]) for key in (LOW, HIGH)})
            return {**own, **shown}
        settings.adopt = adopt
        run(MINUTE, BLOCK)
        device.ignored = set(OWN.items())
        settings.give_back()
        run(SETTLE-10)
        device.values[RATE] = 33
        run(3*SETTLE)
        assert device.writes == [BLOCK, {LOW: 10, HIGH: 20}] and settings.driver.limits_held is False


def test_a_limit_that_is_not_carried_out_stays_reported_when_the_user_changes_another_setting():
    with limits() as (settings, device, run):
        device.ignored = set(BLOCK.items())
        run(5*SETTLE, BLOCK)
        assert settings.notes == ['settings_unconfirmed']
        device.values[RATE] = 33
        for _ in range(MINUTE, 2*SETTLE, 10):
            run(10, BLOCK)
            assert settings.notes == ['settings_unconfirmed']
        assert settings.own()[RATE] == 33


def test_a_setting_changed_soon_after_the_return_ends_the_mark():
    with limits() as (settings, device, run):
        run(2*SETTLE, BLOCK)
        settings.give_back()
        device.now += 5
        device.values[LOW] = 60
        run(SETTLE+MINUTE)
        assert settings.driver.limits_held is False and settings.notes == [] and len(device.writes) == 2


@pytest.mark.parametrize('carried_out', [False, True])
def test_a_return_without_an_answer_ends_the_mark_once_the_device_has_shown_it(carried_out):
    with limits() as (settings, device, run):
        run(2*SETTLE, BLOCK)
        device.failure = {LOW: ConnectionError}
        device.ignored = set() if carried_out else {(LOW, 10), (HIGH, 20)}
        with pytest.raises(ConnectionError):
            settings.give_back()
        run(SETTLE-10)
        assert settings.driver.limits_held and not settings.returned()
        run(20)
        assert settings.driver.limits_held is not carried_out and len(device.writes) == 2


@pytest.mark.parametrize('waited', [10, 3*SETTLE+30])
def test_a_setting_changed_before_the_return_but_shown_after_it_is_written_again(waited):
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        device.ignored = {(LOW, 10)}
        settings.give_back()
        run(waited)
        device.shown = {LOW: 95}
        run(70)
        assert settings.returned() and settings.driver.held_settings['low'] == 95
        device.shown = {}
        run(2*SETTLE)
        assert device.values == {**OWN, LOW: 95} and settings.driver.limits_held is False


@pytest.mark.parametrize('seconds', [30, 2*SETTLE])
def test_a_setting_changed_again_and_again_is_never_written_over(seconds):
    with limits() as (settings, device, run):
        run(seconds, BLOCK)
        for device.values[LOW] in 50, 60:
            run(2*MINUTE)
        device.values[LOW] = 70
        settings.give_back()
        run(2*SETTLE)
        assert device.values == {**OWN, LOW: 70} and settings.driver.limits_held is False


def test_what_a_plugin_remembers_beside_the_settings_stays_and_keeps_the_mark():
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        settings.driver.hold_limits(True, {**settings.driver.held_settings, 'charge': 7})
        device.values[RATE] = 40
        run(2*MINUTE)
        settings.give_back()
        run(2*SETTLE)
        assert dict(settings.driver.held_settings) == {'low': 10, 'high': 20, 'rate': 40, 'charge': 7}
        settings.driver.hold_limits(True, {'low': 10, 'high': 20, 'rate': 40})
        run(MINUTE)
        assert settings.driver.limits_held is False


def test_a_limit_that_has_vanished_is_set_again():
    with limits() as (settings, device, run):
        run(2*SETTLE, BLOCK)
        # As after a reset of the device: nobody has chosen another value.
        device.values[LOW] = 10
        run(2*MINUTE, BLOCK)
        assert device.writes == [BLOCK, {LOW: 80}] and settings.driver.held_settings['low'] == 10


def test_a_setting_changed_just_before_the_release_stays():
    with limits() as (settings, device, run):
        run(2*SETTLE, BLOCK)
        device.values[LOW] = 95
        settings.give_back()
        assert device.writes == [BLOCK, {HIGH: 20}] and settings.driver.held_settings['low'] == 95


def test_the_device_is_only_asked_when_there_is_something_to_limit_or_to_give_back():
    with limits() as (settings, device, run):
        run(MINUTE)
        settings.give_back()
        assert not device.reads and settings.own() == dict.fromkeys(OWN)
        run(MINUTE, BLOCK)
        after, reads = restarted(settings), device.reads
        run(MINUTE, settings=after)
        assert device.reads == reads and after.limit(LOW) is None and after.own() == OWN


def test_a_setting_beside_the_limits_may_be_changed():
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        device.values[RATE] = 40
        run(2*MINUTE, BLOCK)
        assert settings.driver.held_settings['rate'] == 40
        settings.give_back()
        assert device.values == {**OWN, RATE: 40}


@pytest.mark.parametrize('word, kept', [(95, 95), (30, 10)])
def test_after_a_restart_a_return_does_not_undo_what_the_user_sets_meanwhile(word, kept):
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        settings = restarted(settings)
        settings.give_back()
        # The other one is a value that a limit from before the restart may have had.
        device.values[LOW] = word
        run(2*SETTLE+10, settings=settings)
        assert device.values[LOW] == kept
        run(SETTLE, settings=settings)
        assert settings.driver.limits_held is False


def test_after_a_restart_only_unconfirmed_settings_may_show_any_limit_of_before():
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        settings = restarted(settings)
        run(SETTLE+20, SLOW, settings=settings)
        device.values[RATE] = 60
        with pytest.raises(Failure) as failure:
            run(2*MINUTE, SLOW, settings=settings)
        assert failure.value.reason == 'forcible_foreign' and device.values == {**OWN, RATE: 60}


@pytest.mark.parametrize('waited', [0, 2*SETTLE])
def test_a_write_without_an_answer_may_have_been_carried_out(waited):
    with limits() as (settings, device, run):
        device.failure = {LOW: ConnectionError}
        with pytest.raises(ConnectionError):
            limit(settings, BLOCK)
        run(waited)
        assert settings.limit(LOW) == (80 if waited else None) and not settings.returned()
        device.failure, device.values[LOW] = {}, 40
        run(70)
        with pytest.raises(Failure) as failure:
            limit(settings, BLOCK)
        assert failure.value.reason == 'forcible_foreign' and settings.driver.held_settings['low'] == 40
        settings.give_back()
        assert device.values == {**OWN, LOW: 40}


def test_a_refused_value_is_none_of_this_plugin():
    with limits() as (settings, device, run):
        run(10, SLOW)
        device.failure = {LOW: Refused}
        with pytest.raises(Refused):
            limit(settings, {**BLOCK, **SLOW})
        assert settings.limit(LOW) is None
        device.values.update(BLOCK)
        settings.give_back()
        assert device.values == {**OWN, **BLOCK}


def test_a_value_used_before_is_the_users_once_a_later_one_was_confirmed():
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        run(SETTLE+20, {LOW: 60, HIGH: 70})
        device.values[LOW] = 80
        with pytest.raises(Failure):
            run(2*MINUTE, {LOW: 60, HIGH: 70})
        assert settings.driver.held_settings['low'] == 80


@pytest.mark.parametrize('held, kept', [
    (None, {}), (True, {}), (True, {'low': 10, 'high': 20}), (True, {'low': -1, 'high': 20, 'rate': 50}),
    (True, {'low': 10, 'high': 101, 'rate': 50})])
def test_without_usable_remembered_settings_those_in_the_device_count_from_the_next_command(caplog, held, kept):
    with limits(held=held, settings=kept) as (settings, device, run):
        device.serial = 7
        for _ in range(2):
            with pytest.raises(Failure) as failure:
                settings.give_back()
            assert failure.value.reason == 'battery_settings_invalid' and not settings.returned()
        device.blocked = True
        with pytest.raises(Refused):
            limit(settings, BLOCK)
        assert not device.writes and settings.driver.limits_held is held and settings.driver.held_settings == kept
        device.blocked = False
        run(MINUTE, {})
        assert settings.driver.limits_held is False and not device.writes
        run(10, BLOCK)
        assert settings.driver.held_settings == {'low': 10, 'high': 20, 'rate': 50, 'device': 7}
        settings.give_back()
        run(SETTLE+10)
        assert device.values == OWN and settings.driver.limits_held is False
        assert ['settings_assumed' in record.getMessage() for record in caplog.records] == [True]


def test_a_block_left_behind_does_not_become_the_users_own_setting():
    with limits(held=None) as (settings, device, run):
        device.values[RATE] = 0
        for _ in range(2):
            with pytest.raises(Failure) as failure:
                limit(settings, {})
            assert (failure.value.stage, failure.value.address) == ('rate', RATE)
            assert failure.value.reason == 'battery_settings_invalid' and settings.driver.limits_held is None
        # Corrected by the user a moment ago.
        device.now += 10
        device.values[RATE] = 40
        limit(settings, BLOCK)
        assert settings.driver.held_settings['rate'] == 40 and device.writes == [BLOCK]


@pytest.mark.parametrize('held', [False, True])
def test_a_limit_is_decided_after_the_device_has_been_asked_everything(held):
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK if held else {})
        device.now += 5
        device.asked.clear()

        def want(own):
            device.asked.append('want')
            return {**own, RATE: 70}
        settings.command(lambda since: device.asked.append('check'), want)
        assert device.asked == ['check', 'want', 'check', *(
            ['device', 'read'] if held else ['read', 'prove', 'device']), 'want'] and RATE in device.writes[-1]


@patch.object(Limits, 'valid', in_order)
@pytest.mark.parametrize('own', [{'low': 20, 'high': 20, 'rate': 50}, {'low': 30, 'high': 20, 'rate': 50}])
def test_remembered_settings_that_cannot_be_true_together_are_not_given_back(own):
    with limits() as (settings, device, run):
        run(MINUTE, SLOW)
        settings.driver.held_settings = own
        settings = restarted(settings)
        with pytest.raises(Failure) as caught:
            settings.give_back()
        assert caught.value.reason == 'battery_settings_invalid' and len(device.writes) == 1
        assert settings.driver.limits_held is True
        run(MINUTE, {RATE: 90}, settings=settings)
        assert settings.driver.held_settings == {'low': 10, 'high': 20, 'rate': 70}


@patch.object(Limits, 'valid', in_order)
@pytest.mark.parametrize('call', ['command', 'release'])
def test_a_change_of_the_user_that_does_not_fit_the_remembered_settings_is_reported_and_nothing_written(call):
    with limits() as (settings, device, run):
        run(2*SETTLE, {LOW: 70})
        device.values[HIGH] = 5
        device.writes.clear()
        device.now += MINUTE
        with pytest.raises(Failure) as caught:
            limit(settings, BLOCK) if call == 'command' else settings.give_back()
        assert caught.value.reason == 'battery_settings_invalid' and not device.writes
        # What the device shows does not fit either: it is not taken for the user's.
        settings = restarted(settings)
        with pytest.raises(Failure) as caught:
            limit(settings, {})
        assert caught.value.reason == 'battery_settings_invalid' and settings.driver.limits_held is True
        device.values = {**OWN, HIGH: 40}
        run(MINUTE, BLOCK, settings=settings)
        assert settings.driver.held_settings == {'low': 10, 'high': 40, 'rate': 50}


@patch.object(Limits, 'valid', in_order)
def test_a_return_that_does_not_fit_a_change_of_the_user_any_more_is_not_repeated_but_reported():
    with limits() as (settings, device, run):
        run(2*SETTLE, {LOW: 80})
        device.ignored = {(LOW, 10)}
        settings.give_back()
        device.values[HIGH] = 5
        device.writes.clear()
        run(8*SETTLE)
        assert not device.writes and settings.notes == ['settings_unconfirmed'] and settings.driver.limits_held is True


@patch.object(Limits, 'valid', in_order)
def test_settings_of_the_user_that_do_not_fit_together_are_not_limited():
    with limits() as (settings, device, run):
        device.values[HIGH] = 5
        with pytest.raises(Failure) as caught:
            run(10, SLOW)
        assert caught.value.reason == 'battery_settings_invalid' and not device.writes
        settings.give_back()
        assert settings.driver.limits_held is False


def test_a_limit_the_device_could_not_show_is_not_written():
    with limits() as (settings, device, run):
        with pytest.raises(Failure) as failure:
            limit(settings, {**SLOW, LOW: 0})
        assert failure.value.reason == 'limit_not_returnable'
        assert not device.writes and settings.driver.limits_held is False


@pytest.mark.parametrize('returned', [False, True])
@pytest.mark.parametrize('failure', [{'failure': {'read': True}}, {'shown': {RATE: 0xFFFF}}])
def test_settings_that_cannot_be_read_are_reported_after_half_an_hour(returned, failure):
    with limits() as (settings, device, run):
        run(3600, BLOCK)
        if returned:
            settings.give_back()
        vars(device).update(failure)
        # That of the measurements, which this one does not replace.
        device.diagnostics['failure'] = 'solar'
        run(1700)
        assert settings.notes == [] and device.diagnostics['failure'] == 'solar'
        run(200)
        assert settings.notes == ['settings_unconfirmed'] and settings.driver.limits_held
        device.failure, device.shown = {}, {}
        run(20)
        assert settings.notes == [] and settings.driver.limits_held is not returned


def test_short_failures_to_read_the_settings_do_not_add_up():
    with limits() as (settings, device, run):
        run(MINUTE, BLOCK)
        for _ in range(3):
            device.failure = {'read': True}
            run(1200)
            assert settings.notes == []
            device.failure = {}
            run(2*MINUTE)


@pytest.mark.parametrize('foreign, cause', [(None, 'readback_mismatch'), (90, 'forcible_foreign')])
def test_a_device_that_does_not_follow_its_limits_gets_no_other_ones_but_its_own_settings_back(foreign, cause):
    with limits() as (settings, device, run):
        run(10, BLOCK)
        settings.watch(True)
        run(kept_settings.EFFECT_S+1)
        if foreign is not None:
            device.values[LOW] = foreign
        with pytest.raises(Failure) as failure:
            limit(settings, SLOW)
        assert failure.value.reason == cause and device.writes == [BLOCK]
        settings.give_back()
        assert device.values == {**OWN, LOW: foreign or OWN[LOW]}


def test_a_limit_the_battery_passes_is_sent_once_more_and_then_reported():
    with limits() as (settings, device, run):
        def passes(beyond, cycles):
            for _ in range(cycles):
                settings.watch(beyond)
                run(10, BLOCK)
        run(10, BLOCK)
        for writes in 2, 3:
            passes(True, 7)
            assert len(device.writes) == writes-1
            # A reading that does not tell is no end of it.
            passes(None, 1)
            passes(True, 5)
            assert device.writes == [BLOCK]*writes
            with pytest.raises(Failure) as failure:
                passes(True, 3)
            assert failure.value.reason == 'readback_mismatch' and device.writes == [BLOCK]*writes
            passes(False, 1)


@pytest.mark.parametrize('start,rate', [(5000, 8), (-5000, -8)], ids=['charge', 'discharge'])
def test_a_battery_that_comes_down_slowly_is_waited_for(start, rate):
    with limits() as (settings, device, run):
        run(10, BLOCK)
        for cycle in range(60):
            settings.watch(True, start-rate*10*cycle)
            run(10, BLOCK)
        assert device.writes == [BLOCK]


@pytest.mark.parametrize('rate', [-8, 0, 1])
def test_a_battery_that_hardly_comes_down_ignores_the_limit(rate):
    with limits() as (settings, device, run):
        run(10, BLOCK)
        with pytest.raises(Failure) as failure:
            for cycle in range(20):
                settings.watch(True, 5000-rate*10*cycle+(200 if cycle % 2 else -200))
                run(10, BLOCK)
        assert failure.value.reason == 'readback_mismatch' and device.writes == [BLOCK, BLOCK]


def test_a_return_that_shows_no_effect_yet_is_sent_once_more_as_well():
    with limits() as (settings, device, run):
        run(2*SETTLE, {**BLOCK, **SLOW})
        device.ignored = {(RATE, 50)}
        run(10, BLOCK)
        device.ignored = set()
        settings.watch(True)
        run(kept_settings.REPEAT_S+20, BLOCK)
        assert device.writes[2:] == [{RATE: 50}, BLOCK, {RATE: 50}]


def test_the_way_of_writing_is_proved_once_for_every_takeover_and_start():
    with limits() as (settings, device, run):
        for proofs in 1, 2:
            run(10, BLOCK)
            settings.give_back()
            run(SETTLE+10)
            assert device.proofs == proofs
        run(10, BLOCK)
        restarted(settings).give_back()
        assert device.proofs == 4
