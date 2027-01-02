"""A charge from the grid that goes on until it is ended, together with kept limits, against a made-up device."""
from contextlib import contextmanager, suppress
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.plugins._transport import kept_charge, kept_settings
from custom_components.eos_energiezentrale.energy.plugins._transport.kept_charge import CHARGE, ChargeSettings
from custom_components.eos_energiezentrale.energy.sdk import BatteryDriver, PluginInfo

from helpers.common import NOW

SWITCH, POWER, MOST = range(3)
OWN = {SWITCH: 0, POWER: 0, MOST: 80}
MINUTE, SETTLE = 60, ChargeSettings.SETTLE_S


class Refused(OSError):
    reason = 'rejected'


class Failure(OSError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Settings(ChargeSettings):
    SETTINGS = {POWER: 'power', SWITCH: 'switch', MOST: 'most'}
    RANGES = {SWITCH: range(2), POWER: range(101), MOST: range(1, 101)}
    SWITCH, CHARGING, CHARGES, LIMIT, POWERS = SWITCH, 1, (POWER, SWITCH), MOST, (POWER, MOST)
    STAGE = 'power_limits'

    def __init__(self, device, held=False, settings=None):
        driver = SimpleNamespace(info=PluginInfo('made_up', 'Made up', 'battery'), telemetry_status=[],
                                 limits_held=held, held_settings=settings or {}, held_listener=None)
        driver.hold_limits = lambda *mark: BatteryDriver.hold_limits(driver, *mark)
        super().__init__(driver, device)

    def read(self, since):
        shown = {**self.connection.values, **self.connection.shown}
        self.look(shown[SWITCH] == 1)
        return shown

    def put(self, words):
        self.connection.put(words)

    def prepare(self):
        if self.connection.unprepared:
            self.connection.fail(None, None, None, 'readback_mismatch')

    def declined(self, error):
        return isinstance(error, Refused)

    def possible(self, address, word, own):
        return word <= own[address] if address == MOST else self.charge

    def device(self, since):
        shown = self._shown(since)
        self.taken = False
        if shown[SWITCH] and not (self.charge and self.known(POWER, shown[POWER])):
            self.foreign()
            self.connection.fail(None, None, None, 'forcible_foreign')


class Device:
    """``ignored`` settings are acknowledged only, ``shown`` ones always read."""

    def __init__(self):
        self.now, self.values, self.writes = 1000, dict(OWN), []
        self.diagnostics, self.ignored, self.shown, self.failure = {}, set(), {}, {}
        self.unprepared = False

    def put(self, words):
        self.writes.append(words)
        (address, word), = words.items()
        failure = self.failure.get(address)
        if failure is not Refused and address not in self.ignored:
            self.values[address] = word
        if failure:
            self.diagnostics['failure'] = 'settings'
            raise failure

    def fail(self, stage, address, message, reason):
        self.diagnostics['failure'] = 'settings'
        raise Failure(reason)

    def unread(self, stage, address):
        raise Failure('invalid_response')

    @property
    def charging(self):
        return min(self.values[POWER], self.values[MOST]) if self.values[SWITCH] else 0


@contextmanager
def storage():
    """The settings of a storage and ``run``: a reading every ten seconds and what control does then."""
    device = Device()

    def clock():
        device.now += 1e-6
        return device.now
    with patch.object(kept_settings, 'monotonic', clock), patch.object(kept_charge, 'monotonic', clock):
        settings = Settings(device)

        def run(seconds, action=None, settings=settings):
            for _ in range(0, seconds, 10):
                device.now += 10
                settings.confirm(NOW)
                if action is not None:
                    action(settings)
        yield settings, device, run


def passed(since, sending):
    """A check that allows everything."""


def charge(power, check=passed):
    return lambda settings: settings.command(
        check, lambda own: {POWER: power, MOST: own[MOST], SWITCH: 1}, charging=True)


def limit(most, check=passed):
    return lambda settings: settings.command(check, lambda own: {MOST: most})


def restarted(settings):
    return Settings(settings.connection, settings.driver.limits_held, settings.driver.held_settings)


def test_a_charge_is_remembered_before_its_first_setting_and_until_everything_of_it_is_taken_back():
    with storage() as (settings, device, run):
        device.failure[POWER] = ConnectionError
        with pytest.raises(ConnectionError):
            charge(40)(settings)
        assert CHARGE in settings.driver.held_settings and device.values == {**OWN, POWER: 40}
        device.failure.clear()
        charge(40)(settings)
        assert settings.on and device.charging == 40
        device.ignored = {POWER}
        settings.give_back()
        run(SETTLE + MINUTE)
        assert device.values == {**OWN, POWER: 40} and CHARGE in settings.driver.held_settings
        device.ignored.clear()
        run(2 * SETTLE + MINUTE)
        assert device.values == OWN and settings.driver.limits_held is False


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('action', [limit(80), ChargeSettings.give_back])
def test_the_limit_is_not_raised_while_an_ended_charge_may_still_run(action, restart):
    with storage() as (settings, device, run):
        charge(40)(settings)
        device.ignored = {POWER, SWITCH}
        limit(30)(settings)
        assert device.charging == 30
        settings = restarted(settings) if restart else settings
        for _ in range(3):
            with pytest.raises(OSError):
                action(settings)
                settings.give_back()
            assert device.charging == 30
        # Less at once, but after a restart nobody knows whether it is less.
        limit(20)(settings)
        assert device.charging == (30 if restart else 20)
        with suppress(Failure):
            limit(25)(settings)
        assert device.charging == (30 if restart else 20)
        device.ignored.clear()
        run(SETTLE + MINUTE, settings=settings)
        settings.give_back()
        assert device.values == OWN


def test_a_part_of_the_end_that_fails_does_not_keep_the_rest():
    with storage() as (settings, device, run):
        charge(40)(settings)
        device.failure[POWER] = Refused
        with pytest.raises(Refused):
            limit(80)(settings)
        assert device.values == {**OWN, POWER: 40}


def test_less_is_sent_with_every_command_until_it_is_answered():
    with storage() as (settings, device, run):
        charge(40)(settings)
        device.failure, device.ignored = {MOST: ConnectionError}, {MOST, POWER, SWITCH}
        for count in range(1, 9):
            with pytest.raises(ConnectionError):
                limit(30)(settings)
            assert sum(MOST in words for words in device.writes) == count


def test_a_failed_check_keeps_nothing_in_the_device_that_was_to_be_less():
    def refuse(since, sending):
        if sending:
            raise Failure('storage_fault')
    with storage() as (settings, device, run):
        charge(40)(settings)
        for action, charging in ((charge(60, refuse), 40), (charge(25, refuse), 25), (limit(80, refuse), 0)):
            with pytest.raises(Failure) as failure:
                action(settings)
            assert failure.value.reason == 'storage_fault' and settings.unchecked and device.charging == charging


def test_what_another_control_has_set_is_left_alone_and_the_settings_of_the_user_come_back_after_it():
    with storage() as (settings, device, run):
        limit(30)(settings)
        device.values.update({SWITCH: 1, POWER: 70, MOST: 90})
        device.writes.clear()
        device.now += 2 * MINUTE
        for action in (limit(30), charge(40), ChargeSettings.give_back):
            with pytest.raises(Failure) as failure:
                action(settings)
            assert failure.value.reason == 'forcible_foreign'
        run(2 * SETTLE)
        assert not device.writes and settings.driver.limits_held is True
        device.values[SWITCH] = 0
        run(2 * SETTLE + MINUTE)
        assert device.values == OWN and settings.driver.limits_held is False
        # From then on a limit that changes is the user's again.
        limit(30)(settings)
        run(SETTLE + MINUTE)
        device.values[MOST] = 50
        run(2 * MINUTE)
        settings.give_back()
        assert device.values == {**OWN, MOST: 50}


def test_the_switch_of_a_charge_another_control_has_taken_over_and_ended_is_not_written():
    with storage() as (settings, device, run):
        charge(40)(settings)
        device.values[POWER] = 70
        device.now += 2 * MINUTE
        with pytest.raises(Failure):
            charge(40)(settings)
        device.values.update(OWN)
        device.writes.clear()
        limit(30)(settings)
        settings.give_back()
        assert device.values == OWN and not any(SWITCH in words for words in device.writes)


def test_a_charge_nobody_remembers_is_none_of_this_plugin():
    with storage() as (settings, device, run):
        device.values.update({SWITCH: 1, POWER: 40})
        with pytest.raises(Failure):
            limit(30)(settings)
        assert not settings.on and not device.writes and settings.driver.limits_held is False


def test_a_return_fails_while_the_device_shows_a_charge_and_does_not_forget_it():
    with storage() as (settings, device, run):
        charge(40)(settings)
        device.ignored = {SWITCH}
        run(2 * MINUTE)
        for _ in range(3):
            with pytest.raises(Failure) as failure:
                settings.give_back()
            assert failure.value.reason == 'readback_mismatch' and not settings.returned()
        device.ignored.clear()
        run(SETTLE + MINUTE)
        assert device.values == OWN
        settings.give_back()
        run(SETTLE + MINUTE)
        assert settings.driver.limits_held is False


@pytest.mark.parametrize('action', [limit(80), ChargeSettings.give_back])
def test_after_a_restart_the_end_is_sent_whatever_the_device_shows(action):
    with storage() as (settings, device, run):
        charge(40)(settings)
        device.shown = dict(OWN)
        # A limit may have to wait for the end to be proven.
        with suppress(Failure):
            action(restarted(settings))
        assert device.charging == 0


def test_a_charge_that_comes_back_after_its_end_was_shown_is_ended_without_waiting():
    with storage() as (settings, device, run):
        charge(40)(settings)
        run(MINUTE, charge(40))
        limit(80)(settings)
        run(2 * MINUTE)
        device.values[SWITCH] = 1
        run(2 * MINUTE)
        assert device.values == OWN


def test_a_start_that_cannot_be_prepared_has_not_begun():
    with storage() as (settings, device, run):
        device.unprepared = True
        with pytest.raises(Failure):
            charge(40)(settings)
        settings.give_back()
        assert device.values == OWN and not any(SWITCH in words for words in device.writes)


def test_a_return_the_device_refuses_is_tried_again_now_and_then_beside_the_measurements():
    with storage() as (settings, device, run):
        limit(30)(settings)
        device.failure[MOST] = Refused
        with pytest.raises(Refused):
            settings.give_back()
        device.writes.clear()
        device.diagnostics['failure'] = 'measurement'
        run(3600)
        assert 3600 / SETTLE - 2 <= len(device.writes) <= 3600 / SETTLE + 1
        # The failure of the measurements is not hidden by it.
        assert device.diagnostics['failure'] == 'measurement'
        device.failure.clear()
        run(2 * SETTLE + MINUTE)
        assert device.values == OWN and settings.driver.limits_held is False


def test_a_value_the_device_has_taken_after_a_refusal_is_not_offered_for_ever():
    with storage() as (settings, device, run):
        limit(30)(settings)
        device.failure[MOST] = Refused
        with pytest.raises(Refused):
            settings.give_back()
        device.failure.clear()
        settings.give_back()
        # From now on it is acknowledged only: what is shown may be a new value of the user.
        device.values[MOST], device.ignored = 30, {MOST}
        device.writes.clear()
        run(10 * 3600)
        assert len(device.writes) == 3


def test_a_value_the_device_refuses_after_the_return_is_offered_again_every_hour():
    with storage() as (settings, device, run):
        limit(30)(settings)
        settings.give_back()
        # Another control has left its limit.
        device.values[MOST], device.failure[MOST] = 30, Refused
        device.writes.clear()
        run(10 * 3600)
        assert 10 <= len(device.writes) <= 13 and settings.driver.limits_held is True
        device.failure.clear()
        run(3600 + 2 * SETTLE)
        assert device.values == OWN and settings.driver.limits_held is False
