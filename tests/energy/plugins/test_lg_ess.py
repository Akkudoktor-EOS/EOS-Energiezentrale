"""LG ESS Home 8/10: reading, blocking and charging over a local HTTPS emulator."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import logging
from random import Random
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.held_limits import HeldLimits
from custom_components.eos_energiezentrale.energy.plugins import lg_ess as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    COMMAND_REASONS, GridChargeUnavailable, HardwareAPIError, PluginParameterError, brief_device_failure,
    pauses_control,
)

from helpers.common import NOW
from helpers.lg_ess import Direct, HOME, LOGIN, PASSWORD, POWERS, SETTINGS, SYSTEM, lg_ess, server_context

CYCLE_S = 5
SETTLE_S = plugin.BatterySettings.SETTLE_S
POWER = 5000
FREE, HOLD = BatteryCommand('limits', POWER, POWER), BatteryCommand('block_discharge', POWER)
CHARGE = BatteryCommand('grid_charge', POWER, max_soc=90)
# Battery settings: reserve on, its state of charge, charging from the grid.
OWN, BLOCKED, CHARGING, PULSE = (0, 30, 0), (1, 100, 0), (1, 90, 1), (1, 100, 1)
# The answer to battery settings the device does not take.
REFUSED = (200, {'status': 'fail'})


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@contextmanager
def polled(**options):
    """A driver with a clock that only moves on demand; ``read`` takes the seconds since the start."""
    now = [0.]
    with lg_ess(**options) as (driver, server), patch.object(plugin, 'monotonic', side_effect=lambda: now[0]):
        def read(second):
            now[0] = second
            return driver.read({}, NOW + timedelta(seconds=second))
        yield driver, server, read


def refused(read, second):
    """The reason a reading fails for."""
    with pytest.raises(HardwareAPIError) as failure:
        read(second)
    # Every cause but a failed read has a text of its own and ends the control.
    assert failure.value.reason in {'device_api_error', *COMMAND_REASONS}
    assert pauses_control(failure.value) is (failure.value.reason in ('device_api_error', 'invalid_response'))
    return failure.value.reason


# Reading

@pytest.mark.parametrize('solar,house,battery,grid', [
    (3000, 500, 2500, 0), (0, 1700, -1700, 0), (6000, 500, 3000, -2500), (0, 2500, -1000, 1500), (0, 300, 0, 300)])
def test_measurements_get_their_sign_from_the_direction(solar, house, battery, grid):
    with lg_ess(solar=solar, house=house, battery=battery) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50.5, max(0, battery), max(0, -battery))
        assert watts(value) == {'solar': solar, 'inverter_ac': house - grid, 'grid': grid, 'house_total': house}
        assert value.soc_sample == value.charge_sample == NOW
        assert all(item.sample == NOW for item in value.measurements.values())


def test_the_grid_meter_can_be_left_to_another_device():
    with lg_ess(grid_meter_enabled=False) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 3000, 'inverter_ac': 500}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('statistics,directions,missing', [
    ({'bat_user_soc': ''}, {}, {'soc'}), ({'bat_user_soc': '100.5'}, {}, {'soc'}),
    ({'bat_user_soc': None}, {}, {'soc'}),
    ({'batconv_power': None}, {}, {'charge', 'discharge'}), ({'batconv_power': '-5'}, {}, {'charge', 'discharge'}),
    ({}, {'is_battery_discharging_': '1'}, {'charge', 'discharge'}), ({'pcs_pv_total_power': 'nan'}, {}, {'solar'}),
    ({}, {'is_grid_selling_': '1', 'is_grid_buying_': '1'}, {'grid', 'inverter_ac'}),
    ({'load_power': ''}, {}, {'house_total', 'inverter_ac'}),
    ({}, {'is_battery_charging_': '0'}, {'charge', 'discharge'}), ({}, {'is_grid_selling_': None}, set()),
    ({'grid_power': '100'}, {}, {'grid', 'inverter_ac'})])
def test_a_missing_impossible_or_contradictory_value_is_none_and_the_rest_is_read(statistics, directions, missing):
    with lg_ess() as (driver, server):
        server.statistics, server.directions = statistics, directions
        value = driver.read({}, NOW)
        reported = {**watts(value), 'soc': value.soc, 'charge': value.charge, 'discharge': value.discharge}
        assert {key for key, item in reported.items() if item is None} == missing


def test_a_small_power_without_a_direction_is_none_at_all():
    with lg_ess() as (driver, server):
        server.statistics, server.directions = {'batconv_power': '20'}, {'is_battery_charging_': '0'}
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == (0, 0)


@pytest.mark.parametrize('solar', [0, 12])
def test_a_home_15_is_declined_also_at_night(solar):
    with lg_ess() as (driver, server):
        # Its powers are numbers, most of them in fields of another name.
        server.statistics = {**dict.fromkeys(POWERS), 'pcs_pv_total_power': solar, 'grid_power_01kW': 4,
                             'load_power_01kW': 5, 'batconv_power_01kW': 3}
        assert refused(lambda _: driver.read({}, NOW), 0) == 'device_unsupported'


def test_the_device_is_asked_in_every_second_cycle_and_the_time_of_the_answer_counts():
    with polled() as (_, server, read):
        for second, asked in zip(range(0, 31, CYCLE_S), (0, 0, 10, 10, 20, 20, 30)):
            value = read(second)
            times = {value.soc_sample, value.charge_sample, *(row.sample for row in value.measurements.values())}
            assert times == {NOW + timedelta(seconds=asked)}
        assert [path for _, path, _ in server.requests] == [LOGIN, *[HOME] * 4]


def test_after_a_failed_answer_the_former_values_are_not_used():
    with polled() as (_, server, read):
        read(0)
        server.answers[HOME] = 'lost'
        assert [refused(read, second) for second in (10, 15)] == ['device_api_error'] * 2
        server.answers.clear()
        assert read(20).soc == 50.5 and server.logins == 1


# Setup

@pytest.mark.parametrize('size,expected', [
    ({'capacity': '64'}, 6400), ({'capacity': '129'}, 12900), ({'capacity': '0'}, None), ({'capacity': ''}, None),
    ({}, None), (None, None)])
def test_the_setup_takes_the_size_of_the_battery(size, expected):
    with lg_ess() as (driver, server):
        server.size = size
        plate = driver.nameplate()
        assert (plate.capacity_wh, plate.charge_w, plate.discharge_w, plate.hybrid) == (expected, None, None, True)


@pytest.mark.parametrize('plant,statistics,metered', [
    ({'solar': 9000}, {}, True), ({'solar': 0, 'battery': 0}, {}, True),
    # Some power is lost in the conversion, and the values are not of the same moment.
    ({'solar': 0, 'battery': 0}, {'load_power': '350'}, True),
    ({'solar': 0, 'battery': 0}, {'load_power': '250'}, None),
    ({'solar': 9000}, {'load_power': '100'}, True), ({'solar': 9000, 'house': 2000}, {'load_power': '800'}, True),
    ({'solar': 9000, 'house': 2000}, {'load_power': '400'}, None),
    # Nothing flows, or there is no meter; the meter sits elsewhere; a value is missing.
    ({}, {}, None), ({'solar': 9000}, {'grid_power': '0'}, None), ({'solar': 0}, {'grid_power': '900'}, None),
    ({'solar': 0, 'battery': 0}, {'load_power': '0', 'grid_power': '100'}, None),
    ({'solar': 0, 'battery': 0}, {'load_power': ''}, None),
    ({'solar': 0, 'battery': 0}, {'pcs_pv_total_power': ''}, None),
    ({'solar': 0, 'battery': 0}, {'batconv_power': ''}, None), ({'solar': 0, 'battery': 0}, {'grid_power': ''}, None),
    ({'solar': 9000, 'grid_meter_enabled': False}, {}, None)])
def test_the_setup_takes_the_device_for_the_grid_meter_only_if_its_measurements_fit(plant, statistics, metered):
    with lg_ess(**plant) as (driver, server):
        server.statistics = statistics
        assert driver.nameplate().grid_meter is metered


# Session

def test_an_ended_session_is_opened_again_once():
    with polled() as (_, server, read):
        read(0)
        server.session = None
        assert read(10).soc == 50.5 and server.logins == 2
        for second, answer in ((20, (405, {})), (60, (200, {'auth': 'auth_key failed'}))):
            read(second)
            server.answers[HOME], before = [answer], server.logins
            assert read(second + 10).soc == 50.5 and server.logins == before + 1
            server.answers[HOME] = answer
            assert refused(read, second + 20) == 'invalid_response' and server.logins == before + 2
            server.answers.clear()


def test_a_refused_password_is_not_sent_again_at_once():
    with polled(password='wrong') as (_, server, read):
        assert {refused(read, second) for second in range(0, plugin.RETRY_S, 60)} == {'credential_rejected'}
        assert server.requests == [('PUT', LOGIN, {'password': 'wrong'})]
        refused(read, plugin.RETRY_S)
        assert len(server.requests) == 2


@pytest.mark.parametrize('answer', [(200, {'status': 'fail'}), (401, {}), (403, {'status': 'locked'}), (429, {})])
def test_a_login_refused_in_other_words_is_not_sent_in_every_cycle_either(answer):
    with polled() as (_, server, read):
        read(0)
        server.session, server.answers[LOGIN], before = None, answer, len(server.requests)
        assert {refused(read, second) for second in range(10, 6000, 10)} == {'invalid_response'}
        # The first ones in a row at once, as it may have been a single wrong answer.
        logins = [path for _, path, _ in server.requests[before:]].count(LOGIN)
        assert plugin.LOGINS < logins <= plugin.LOGINS + 6000 // plugin.RETRY_S
        server.answers.clear()
        assert read(6000 + plugin.RETRY_S).soc == 50.5


def test_a_single_refused_login_or_a_device_that_starts_does_not_slow_down_the_next_one():
    with polled() as (_, server, read):
        read(0)
        for second in range(100, 1000, 100):
            answers = [(200, {'status': 'fail'})] * (plugin.LOGINS - 1) if second % 200 else [(503, {}), (200, {})] * 5
            server.session, server.answers[LOGIN], tries = None, list(answers), len(answers)
            assert {refused(read, second + 9 * number) for number in range(tries)} == {'invalid_response'}
            assert read(second + 9 * tries).soc == 50.5


@pytest.mark.parametrize('typed', ['02:00:00:AB:CD:EF', '02-00-00-ab-cd-ef', '020000ABCDEF', ' 020000abcdef '])
def test_a_mac_address_is_accepted_as_it_is_printed(typed):
    with lg_ess(password=typed) as (driver, server):
        assert driver.read({}, NOW).soc == 50.5
        assert server.requests[0] == ('PUT', LOGIN, {'password': PASSWORD})


@pytest.mark.parametrize('answer', [
    (200, {'status': 'success'}), (200, {'status': 'success', 'auth_key': ''}),
    (200, {'status': 'busy', 'auth_key': 'key'}),
    (200, b'<html>'), (200, b'[]'), (302, {}),
    (200, b' ' * plugin.MAX_RESPONSE + b'{"status": "success", "auth_key": "key"}'), (503, b''), 'lost'])
def test_an_answer_that_opens_no_session_is_a_failure_and_tried_again(answer):
    with polled() as (_, server, read):
        server.answers[LOGIN] = answer
        assert refused(read, 0) == ('device_api_error' if answer == 'lost' else 'invalid_response')
        assert {path for _, path, _ in server.requests} == {LOGIN}
        server.answers.clear()
        assert read(5).soc == 50.5


@pytest.mark.parametrize('answer', [
    (500, {}), (503, b''), (200, {}), (200, {'statistics': {}}), (200, {'statistics': [], 'direction': {}}),
    (200, {'statistics': {}, 'direction': {}}), (200, {'statistics': dict.fromkeys(POWERS), 'direction': {}}),
    (200, {'statistics': dict.fromkeys((*POWERS, 'bat_user_soc'), '0'), 'direction': {}})])
def test_an_answer_without_measurements_is_a_failure(answer):
    with polled() as (_, server, read):
        server.answers[HOME] = answer
        assert refused(read, 0) == 'invalid_response' and server.logins == 1


def test_a_device_that_does_not_speak_tls_right_now_is_a_failure_to_read():
    with polled() as (_, server, read):
        server.context, context = Mock(wrap_socket=lambda connection, **_: connection), server.context
        assert refused(read, 0) == 'invalid_response'
        server.context = context
        assert read(5).soc == 50.5


def test_a_device_that_answers_too_slowly_does_not_hold_the_control():
    with lg_ess() as (driver, server), patch.object(plugin, 'DEADLINE_S', .3):
        server.delay = 1.5
        assert refused(lambda _: driver.read({}, NOW), 0) == 'device_api_error'
        # Never two requests at the same time.
        assert refused(lambda _: driver.read({}, NOW), 0) == 'device_api_error' and server.connections == 1


# Certificate

def test_nothing_is_sent_to_a_device_with_another_certificate():
    with polled() as (driver, server, read):
        read(0)
        server.context, server.session = server_context('second'), None
        server.requests.clear()
        assert refused(read, 10) == 'certificate_changed' and not server.requests
        # The former one again, e.g. another device had the address for a while.
        server.context = server_context('first')
        assert read(20).soc == 50.5
        # Loaded again, the integration accepts the certificate the device has now.
        server.context = server_context('second')
        again = BATTERY_DRIVERS['lg_ess'](None, {'host': '127.0.0.1', 'port': driver.connection.port,
                                                 'password': PASSWORD})
        assert again.read({}, NOW).soc == 50.5


# Control

class Rig:
    """The control of one storage: a cycle every 5 s, on a clock that only moves on demand."""

    def __init__(self, driver, server, directory):
        self.driver, self.server, self.directory = driver, server, directory
        self.now, self.count = 1000., 0
        self.restart()

    def restart(self, **options):
        """Home Assistant starts again, or the integration is loaded with other options."""
        address = {'host': '127.0.0.1', 'port': self.driver.connection.port, 'password': PASSWORD}
        control = {'remote_control': True, 'grid_charge_supported': True, 'battery_max_charge_w': POWER,
                   'battery_max_discharge_w': POWER}
        self.driver = BATTERY_DRIVERS['lg_ess'](None, {**address, **control, **options})
        self.held = HeldLimits(self.directory, self.driver)

    def advance(self, seconds):
        self.now += seconds
        self.server.tick(seconds)

    def apply(self, command):
        """What control does with a command: a refused grid charge blocks the discharge instead."""
        try:
            self.driver.apply(command, {})
        except GridChargeUnavailable:
            self.driver.apply(HOLD, {})
            return 'refused'
        return None

    def cycle(self, command, seconds=CYCLE_S):
        self.advance(seconds)
        self.driver.read({}, NOW)
        return self.apply(command)

    def run(self, command, seconds, step=CYCLE_S):
        """The settings written meanwhile, with the second; a longer step only saves time."""
        written, start = [], self.now
        for _ in range(0, seconds, step):
            before = len(self.server.writes)
            self.cycle(command, step)
            written += [(round(self.now - start), settings) for settings in self.server.writes[before:]]
        return written

    def wait(self, command):
        """Until any other command is taken at once."""
        return self.run(command, plugin.CHANGE_S + 60, 60)

    def reads(self, count=2, seconds=CYCLE_S):
        """Reading alone, e.g. with control switched off."""
        for _ in range(count):
            self.advance(seconds)
            self.driver.read({}, NOW)

    def fails(self, command, seconds=CYCLE_S):
        """The failure a command ends with within this time."""
        with pytest.raises(OSError) as failure:
            self.run(command, seconds)
        assert pauses_control(failure.value) or failure.value.reason in COMMAND_REASONS
        return failure.value


@pytest.fixture
def rig(tmp_path):
    with lg_ess(solar=0, house=800) as (driver, server), \
            patch.object(plugin, 'HTTPSConnection', lambda *_, **__: Direct(server)):
        clock = [None]
        now = Mock(side_effect=lambda: clock[0].now if clock[0] else 1000.)
        with patch.object(plugin, 'monotonic', now), patch.object(kept_settings, 'monotonic', now):
            clock[0] = rig = Rig(driver, server, tmp_path)
            yield rig


def test_without_a_limit_nothing_is_written(rig):
    assert rig.run(FREE, 60) == [] and rig.server.battery == -800
    rig.driver.release({})
    assert rig.server.writes == [] and rig.driver.limits_held is False


@pytest.mark.parametrize('late', [0, 8, 60, 300])
@pytest.mark.parametrize('own', [OWN, (1, 20, 0), (1, 49, 1)])
def test_a_block_and_a_charge_end_with_the_settings_the_device_had(rig, own, late):
    server = rig.server
    server.settings = own
    server.past, server.late = [(0, own, server.battery)], late
    written = rig.run(HOLD, 200) + rig.wait(HOLD)
    # Sent once more if the battery seems to go on discharging, as its power is shown late.
    assert written[0] == (5, BLOCKED) and len(written) <= 1 + (late == 300) and server.battery == 0
    server.solar = 3000
    assert rig.run(HOLD, 60) == [] and server.battery == 2200
    server.solar = 0
    assert rig.run(CHARGE, 200) + rig.wait(CHARGE) == [(5, CHARGING)] and server.battery == POWER
    written = rig.run(FREE, 200) + rig.wait(FREE)
    assert written[0] == (5, own) and len(written) <= 1 + (late == 300)
    rig.run(FREE, 200)
    # Only now the device shows them for sure: a new block reads them again.
    assert rig.driver.limits_held is False
    server.settings = (0, 45, 0)
    server.tick(0)
    rig.advance(late)
    rig.run(HOLD, CYCLE_S)
    assert rig.driver.settings.own() == {0: plugin.encoded((0, 45, 0))}


@pytest.mark.parametrize('late', [0, 8, 60, 300])
@pytest.mark.parametrize('pause', [5, 50, 150])
@pytest.mark.parametrize('restarted', [False, True])
def test_a_release_soon_after_a_command_never_takes_the_command_for_own_settings(rig, late, pause, restarted):
    server = rig.server
    server.late = late
    rig.advance(600)
    for _ in range(3):
        rig.run(HOLD, 10)
        if restarted:
            rig.restart()
        rig.driver.release({})
        assert server.settings == OWN
        # A second release does not need the device; reading goes on.
        before = len(server.requests)
        rig.driver.release({})
        assert len(server.requests) == before
        for _ in range(0, pause, CYCLE_S):
            rig.advance(CYCLE_S)
            rig.driver.read({}, NOW)
        # The device may show the own settings from before the block.
        assert rig.driver.limits_held
    assert server.writes == [BLOCKED, OWN] * 3
    for _ in range(80):
        rig.advance(CYCLE_S)
        rig.driver.read({}, NOW)
    assert rig.driver.limits_held is False and server.settings == OWN


@pytest.mark.parametrize('restarted', [False, True])
def test_an_earlier_target_that_is_shown_late_is_no_other_control(rig, restarted):
    lower = replace(CHARGE, max_soc=80)
    rig.server.late = 300
    rig.run(CHARGE, 60)
    rig.run(lower, 30)
    if restarted:
        rig.restart()
    assert {settings for _, settings in rig.run(lower, 900)} <= {(1, 80, 1)}
    assert rig.server.settings == (1, 80, 1)


@pytest.mark.parametrize('late', [0, 60, 300])
@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_after_a_restart_the_own_settings_are_still_known(rig, command, late):
    rig.server.late = late
    rig.run(command, 30)
    rig.restart(remote_control=False)
    assert rig.driver.limits_held and rig.held.pending()
    rig.driver.release({})
    assert rig.server.settings == OWN
    rig.restart()
    # The mark stays until the device shows them; until then a new command does not read them.
    rig.run(HOLD, 10)
    rig.driver.release({})
    assert rig.server.settings == OWN


def test_what_the_user_changes_after_the_release_stays(rig):
    rig.run(HOLD, 10)
    rig.driver.release({})
    rig.server.settings = (1, 40, 0)
    rig.reads(2, SETTLE_S)
    assert rig.driver.limits_held is False and rig.server.writes == [BLOCKED, OWN]
    # A block of its own is found when control starts again.
    rig.server.settings = BLOCKED
    assert rig.fails(FREE, 70).reason == 'own_settings_unknown'


def unconfirmed(caplog):
    return caplog.text.count('settings_unconfirmed')


@pytest.mark.parametrize('restarted', [False, True])
@pytest.mark.parametrize('command,settings', [(HOLD, BLOCKED), (CHARGE, CHARGING)])
def test_own_settings_that_do_not_take_effect_are_sent_again_and_reported_once(
        rig, caplog, command, settings, restarted):
    server = rig.server
    rig.run(command, 300, 60)
    if restarted:
        rig.restart()
    server.deaf, server.house = True, 200
    rig.driver.release({})
    # Reading is enough, control may be switched off by now.
    for pause in [60] * 30 + [1800] * 24:
        rig.advance(pause)
        rig.driver.read({}, NOW)
    assert server.writes == [settings] + [OWN] * (1 + kept_settings.REPEATS) and rig.driver.limits_held
    assert unconfirmed(caplog) == 1
    # What the user sets then stays.
    server.settings = (1, 40, 0)
    rig.reads(3, 60)
    assert rig.driver.limits_held is False and len(server.writes) == 2 + kept_settings.REPEATS


def test_own_settings_that_cannot_be_read_after_the_release_are_reported(rig, caplog):
    server = rig.server

    def unread(minutes):
        server.answers['POST', SETTINGS] = 'lost'
        for _ in range(minutes):
            rig.advance(60)
            rig.driver.read({}, NOW)
        server.answers.clear()
        return unconfirmed(caplog)

    # Once they are confirmed, the next time is reported anew.
    for before in (0, 1):
        rig.run(HOLD, 300, 60)
        rig.driver.release({})
        for expected, minutes in ((before, 19), (before + 1, 15)):
            assert unread(minutes) == expected and rig.driver.limits_held
        rig.reads(2, 60)
        assert rig.driver.limits_held is False


def test_a_lost_answer_does_not_end_the_check_of_the_own_settings(rig):
    server = rig.server
    rig.run(HOLD, 300, 60)
    server.deaf = True
    rig.driver.release({})
    server.deaf = False
    for way, answer, writes in (('POST', 'lost', 2), ('PUT', 'done', 3)):
        server.answers = {(way, SETTINGS): [answer]}
        rig.advance(SETTLE_S)
        assert rig.driver.read({}, NOW).soc == 50.5 and len(server.writes) == writes
    server.answers = {}
    rig.reads(2, SETTLE_S)
    assert server.settings == OWN and rig.driver.limits_held is False


@pytest.mark.parametrize('stuck', [OWN, CHARGING, BLOCKED])
def test_a_device_that_shows_an_old_state_for_ever_is_no_other_control(rig, caplog, stuck):
    server = rig.server
    rig.run(CHARGE, 60)
    rig.run(HOLD, 60)
    server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on' if stuck[0] else 'off',
                                              'backup_soc': str(stuck[1]), 'auto_charge': str(stuck[2])})
    late = stuck != BLOCKED
    assert [settings for _, settings in rig.run(HOLD, 7200, 60)] == [BLOCKED] * kept_settings.REPEATS * late
    assert unconfirmed(caplog) == late
    # Later once in a while.
    assert [settings for _, settings in rig.run(HOLD, kept_settings.LATE_S + 1200, 600)] == [BLOCKED] * late


def test_a_target_that_keeps_changing_does_not_hide_that_nothing_is_confirmed(rig, caplog):
    rig.server.fixed = POWER
    rig.run(CHARGE, 60)
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'off', 'backup_soc': '30', 'auto_charge': '0'})
    for minute in range(30):
        rig.run(replace(CHARGE, max_soc=60 + minute % 3), 60, 60)
    assert unconfirmed(caplog) == 1


def test_a_target_that_keeps_changing_and_is_shown_is_no_failure(rig, caplog):
    rig.server.fixed = POWER
    for minutes in range(0, 40, 2):
        rig.run(replace(CHARGE, max_soc=55 + minutes), 120, 60)
    assert unconfirmed(caplog) == 0


@pytest.mark.parametrize('commands,settings,restarted', [
    ([CHARGE, HOLD], CHARGING, False), ([CHARGE, HOLD], CHARGING, True), ([CHARGE, HOLD], (1, 90, 0), False),
    ([HOLD, CHARGE], BLOCKED, False), ([HOLD, CHARGE], BLOCKED, True),
    ([replace(CHARGE, max_soc=70), CHARGE], (1, 70, 1), True)])
def test_earlier_settings_the_user_sets_after_a_confirmed_command_stay(rig, commands, settings, restarted):
    for command in commands:
        rig.wait(command)
    if restarted:
        rig.restart()
        rig.advance(SETTLE_S)
    written = len(rig.server.writes)
    rig.server.settings = settings
    assert rig.fails(command, 120).reason == 'settings_changed'
    rig.driver.release({})
    assert rig.server.settings == settings and {*rig.server.writes[written:]} <= {settings}


@pytest.mark.parametrize('restarted', [False, True])
@pytest.mark.parametrize('command,settings', [(HOLD, BLOCKED), (CHARGE, CHARGING)])
def test_what_is_shown_late_from_an_earlier_command_confirms_nothing(rig, command, settings, restarted):
    rig.server.late = 300
    rig.advance(600)
    rig.run(command, 100)
    rig.driver.release({})
    rig.advance(20)
    if restarted:
        rig.restart()
    rig.driver.settings.loosened_at = None
    assert [sent for _, sent in rig.run(command, 900)] == [settings]


def test_own_settings_that_are_refused_after_the_release_are_not_sent_in_every_cycle(rig):
    rig.wait(HOLD)
    rig.server.deaf = True
    rig.driver.release({})
    rig.server.answers['PUT', SETTINGS] = REFUSED
    before = len(rig.server.requests)
    for _ in range(200):
        rig.advance(CYCLE_S)
        rig.driver.read({}, NOW)
    assert [path for _, path, _ in rig.server.requests[before:]].count(SETTINGS) < 40
    assert sum(method == 'PUT' for method, *_ in rig.server.requests[before:]) == 3


def test_an_unconfirmed_charge_is_not_sent_again_when_a_block_is_due(rig):
    rig.server.fixed = POWER
    rig.run(CHARGE, 60)
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'off', 'backup_soc': '30', 'auto_charge': '0'})
    rig.advance(SETTLE_S)
    rig.driver.read({}, NOW)
    written = len(rig.server.writes)
    rig.apply(HOLD)
    assert rig.server.writes[written:] == [BLOCKED]


def test_every_command_is_sent_again_a_few_times(rig):
    rig.run(CHARGE, 60)
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on', 'backup_soc': '90', 'auto_charge': '1'})
    for command, settings in ((HOLD, BLOCKED), (FREE, OWN), (HOLD, BLOCKED)):
        assert [sent for _, sent in rig.run(command, 3600, 60)] == [settings] * (1 + kept_settings.REPEATS)


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
@pytest.mark.parametrize('found', [BLOCKED, PULSE, CHARGING, (1, 50, 1)])
def test_a_block_or_charge_left_behind_is_not_taken_for_own_settings(rig, command, found):
    """By another control, or by this one before the address of the device changed."""
    rig.server.settings = found
    assert rig.fails(command).reason == 'own_settings_unknown' and rig.server.writes == []
    rig.server.settings = OWN
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_an_own_command_whose_note_is_lost_is_not_taken_for_own_settings(rig, command):
    rig.run(command, 60)
    (rig.directory / 'held_limits.json').unlink()
    rig.restart()
    left, writes = rig.server.settings, len(rig.server.writes)
    for following in (FREE, HOLD, CHARGE):
        assert rig.fails(following).reason == 'own_settings_unknown'
    rig.driver.release({})
    assert rig.server.settings == left and len(rig.server.writes) == writes
    rig.server.settings = (1, 20, 0)
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]
    rig.driver.release({})
    assert rig.server.settings == (1, 20, 0)


@pytest.mark.parametrize('note', [{}, {'battery_settings': 11001}, {'battery_settings': 99999}])
@pytest.mark.parametrize('left', [BLOCKED, CHARGING])
def test_an_incomplete_note_of_the_own_settings_changes_nothing_until_the_user_has_set_them(rig, note, left):
    rig.driver.hold_limits(True, note)
    rig.server.settings = left
    for _ in range(2):
        assert rig.fails(FREE).reason == rig.fails(HOLD).reason == 'own_settings_unknown'
        with pytest.raises(plugin.LGESSError):
            rig.driver.release({})
        assert rig.server.writes == [] and rig.driver.limits_held
        rig.restart()
    rig.server.settings = (1, 20, 0)
    assert rig.wait(HOLD) == [(60, BLOCKED)]
    rig.driver.release({})
    assert rig.server.settings == (1, 20, 0)


@pytest.mark.parametrize('shown,known', [
    ((0, 30, 0), True), ((1, 20, 0), True), ((0, 100, 0), True), ((0, 90, 1), True), (BLOCKED, False),
    (CHARGING, False)])
def test_without_a_readable_note_a_possible_command_is_not_taken_for_own_settings(rig, shown, known):
    (rig.directory / 'held_limits.json').write_text('{')
    rig.restart()
    rig.server.settings = shown
    assert rig.driver.limits_held is None
    if known:
        assert rig.wait(HOLD) == [(60, BLOCKED)]
        assert rig.wait(FREE) == [(60, shown)]
        return
    for action in (lambda: rig.fails(HOLD), lambda: rig.fails(FREE)):
        assert action().reason == 'own_settings_unknown'
    with pytest.raises(plugin.LGESSError):
        rig.driver.release({})
    assert rig.server.writes == [] and rig.driver.limits_held is None


@pytest.mark.parametrize('command,blocked', [
    (BatteryCommand('limits', POWER, POWER), False), (BatteryCommand('limits', 0, POWER), False),
    (BatteryCommand('limits', POWER, 2000), True), (BatteryCommand('limits', POWER, 2000, net_demand_w=800), False),
    (BatteryCommand('limits', POWER, 2000, net_demand_w=2500), True), (BatteryCommand('limits'), True),
    (BatteryCommand('limits', POWER, 4950, net_demand_w=9000), False),
    (BatteryCommand('limits', POWER, 0, net_demand_w=-500), False),
    (BatteryCommand('block_discharge', POWER, POWER), True)])
def test_a_limit_the_device_cannot_keep_blocks_the_battery(rig, command, blocked):
    rig.run(command, 10)
    assert rig.server.writes == ([BLOCKED] if blocked else [])


SUPPORT = BatteryCommand('limits', 0, POWER, required_discharge_w=1000)


class Group:
    """Two of them behind the same meter, each with a share of the common command."""

    def __init__(self, servers, soc):
        self.servers, self.now, self.solar, self.house = servers, 1000., 0, 800
        for server, level in zip(servers, soc):
            server.soc = level
        parameters = {'host': '127.0.0.1', 'password': PASSWORD, 'remote_control': True,
                      'battery_max_charge_w': POWER, 'battery_max_discharge_w': POWER}
        self.site = DeviceSite(None, [
            {'id': f'lg{number}', 'name': f'LG {number}', 'kind': 'battery', 'plugin': 'lg_ess',
             'grid_source': not number, 'capacity_wh': 6400, 'charge_w': POWER, 'discharge_w': POWER,
             'parameters': {**parameters, 'port': server.server_address[1]}} for number, server in enumerate(servers)])

    def run(self, seconds, mode='limits', discharge=2 * POWER, required=0, **plant):
        """Control for a while: the settings written meanwhile, and the seconds with power from the grid."""
        vars(self).update(plant)
        first, second = self.servers
        written, imports = [len(server.writes) for server in self.servers], 0
        for _ in range(0, seconds, CYCLE_S):
            self.now += CYCLE_S
            second.fixed = 0
            for this, other in ((first, second), (second, first)):
                # Each measures what the other one does as consumption, or as generation if it discharges.
                load = self.house + other.battery
                this.solar, this.house, this.fixed = self.solar + max(0, 100 - load), max(100, load), None
            for server in self.servers:
                server.tick(CYCLE_S)
            need = self.house - self.solar
            imports += CYCLE_S * (need + first.battery + second.battery >= 100)
            self.site.read({}, datetime.now(timezone.utc))
            self.site.apply(BatteryCommand(mode, 0 if required else 2 * POWER, discharge, min_soc=10, max_soc=100,
                                           net_demand_w=need, required_discharge_w=required), {})
        return [server.writes[count:] for server, count in zip(self.servers, written)], imports


@contextmanager
def group(*soc):
    with lg_ess() as (_, first), lg_ess() as (_, second):
        servers = {server.server_address[1]: server for server in (first, second)}
        with patch.object(plugin, 'HTTPSConnection', lambda _, port, **__: Direct(servers[port])):
            plant = Group((first, second), soc)
            now = Mock(side_effect=lambda: plant.now)
            with patch.object(plugin, 'monotonic', now), patch.object(kept_settings, 'monotonic', now):
                yield plant


@pytest.mark.parametrize('soc', [('60', '40'), ('100', '40'), ('100', '100'), ('60', '10')])
def test_two_of_them_are_left_to_themselves_while_the_plan_allows_everything(soc):
    with group(*soc) as plant:
        for solar, house in ((0, 800), (3000, 800), (0, 5000), (6000, 250), (0, 250), (0, 2000)) * 2:
            writes, imports = plant.run(300, solar=solar, house=house)
            assert writes == [[], [] if soc[1] != '10' else writes[1]] and imports == 0


NOTHING = BatteryCommand('limits', net_demand_w=800)


@pytest.mark.parametrize('charge,need', [(0, 0), (0, -500), (POWER, -500)])
def test_while_pv_covers_the_need_a_battery_is_only_blocked_once_it_supplies_another_one(rig, charge, need):
    command = BatteryCommand('limits', charge, net_demand_w=need)
    for watts, seconds in ((0, 60), (2000, 60), (-800, plugin.SPILL_S - CYCLE_S), (0, 10)) * 2:
        rig.server.fixed = watts
        assert rig.run(command, seconds) == []
    rig.server.fixed = -800
    # With a power to charge there is no other one it could be meant to supply.
    assert [settings for _, settings in rig.run(command, 90)] == ([] if charge else [BLOCKED])


def test_a_battery_that_gets_no_power_for_one_command_only_is_not_blocked(rig):
    rig.run(replace(FREE, net_demand_w=800), 10)
    for following in (replace(FREE, net_demand_w=800), BatteryCommand('limits', POWER, net_demand_w=-500)):
        assert rig.run(NOTHING, CYCLE_S) == rig.run(following, CYCLE_S) == []
    assert rig.run(NOTHING, 2 * CYCLE_S) == [(2 * CYCLE_S, BLOCKED)]


def test_a_limit_of_nothing_with_power_left_to_charge_blocks_at_once(rig):
    assert rig.run(BatteryCommand('limits', POWER, net_demand_w=800), CYCLE_S) == [(CYCLE_S, BLOCKED)]


def test_two_of_them_are_blocked_by_the_plan_and_released_with_the_first_need():
    with group('60', '40') as plant:
        plant.run(300)
        assert plant.run(3600, 'block_discharge', 0) == ([[BLOCKED]] * 2, 3600 - CYCLE_S)
        # Without a need nothing is written, and a block that lasts is as good as none.
        assert plant.run(3600, solar=3000) == ([[], []], 0)
        assert plant.run(3600, solar=0) == ([[OWN]] * 2, CYCLE_S)
        assert plant.run(600, 'block_discharge', 0, solar=3000)[0] == [[BLOCKED]] * 2


def test_a_group_supports_a_vehicle_although_it_was_released_a_moment_ago():
    with group('60', '40') as plant:
        plant.run(300, 'block_discharge', 0)
        plant.run(60)
        plant.run(300, 'block_discharge', 0)
        # 800 W of surplus before the vehicle starts, a need of 580 W with it.
        writes, _ = plant.run(CYCLE_S, required=580, solar=1100, house=300)
        assert writes == [[OWN]] * 2
        assert plant.run(600, required=580, house=1680) == ([[], []], 0)


def test_after_a_release_or_a_charge_only_a_block_does_not_wait(rig):
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]
    assert rig.run(FREE, 10) == [(5, OWN)]
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]
    # Without a vehicle this is the plan, although it allows more than the house needs.
    for command in (BatteryCommand('limits', 0, POWER), BatteryCommand('limits', POWER, 1500)):
        assert rig.run(replace(command, net_demand_w=800), 600) == []
    # A charge is said to be refused meanwhile.
    assert rig.cycle(CHARGE) == 'refused' and not rig.driver.grid_charge_available
    assert [settings for _, settings in rig.wait(CHARGE)] == [CHARGING]
    # A short charge ends with a block until the battery may be released.
    assert [settings for _, settings in rig.wait(FREE)] == [BLOCKED, OWN]


def test_a_battery_that_supports_a_vehicle_is_released_at_once_and_the_next_block_waits(rig):
    rig.run(FREE, 10)
    rig.run(HOLD, 10)
    for _ in range(2):
        assert rig.run(SUPPORT, 60) == [(5, OWN)] and rig.server.battery == -800
        # Meanwhile the battery supplies the house although it should be blocked or charged.
        assert rig.run(HOLD, 600) == [] and rig.server.battery == -800
        assert rig.cycle(CHARGE) == 'refused' and rig.run(SUPPORT, 60) == []
        assert [settings for _, settings in rig.wait(HOLD)] == [BLOCKED]
    # The plan waits as after any other release.
    assert rig.run(FREE, 300) == []


@pytest.mark.parametrize('own,soc,supports', [
    ((1, 60, 0), '55', False), ((1, 60, 0), '60', False), ((1, 40, 1), '40', False), ((1, 60, 0), '61', True),
    ((0, 60, 0), '55', True), ((1, 60, 0), None, True)])
def test_a_battery_that_keeps_its_reserve_supports_no_vehicle(rig, own, soc, supports):
    rig.server.settings = own
    rig.run(HOLD, 10)
    if soc is None:
        rig.server.statistics = {'bat_user_soc': ''}
    else:
        rig.server.soc = soc
    if supports:
        assert rig.run(SUPPORT, 60) == [(5, own)]
        return
    for _ in range(20):
        failure = rig.fails(SUPPORT)
        # Control ends the support alone and at once, unlike after a lost connection. The block goes on.
        assert failure.reason == 'support_unavailable'
        assert not pauses_control(failure) and not brief_device_failure(failure)
        rig.run(HOLD, 60)
    assert rig.server.writes == [BLOCKED]


def test_right_after_a_start_a_battery_that_keeps_its_reserve_supports_no_vehicle_either(rig):
    rig.server.settings, rig.server.soc = (1, 60, 0), '55'
    assert rig.fails(SUPPORT).reason == 'support_unavailable' and rig.server.writes == []


@pytest.mark.parametrize('need,allowed', [(500, 2500), (0, 2500), (-500, 2500)])
def test_without_a_vehicle_a_battery_that_keeps_its_reserve_refuses_nothing(rig, need, allowed):
    rig.server.settings, rig.server.soc = (1, 60, 0), '55'
    assert rig.run(BatteryCommand('limits', 0, allowed, net_demand_w=need), 300) == []


@pytest.mark.parametrize('soc,reserves,supported', [
    (('55', '55'), 1, True), (('55', '10'), 1, False), (('55', '55'), 2, False), (('70', '10'), 1, True)])
def test_in_a_group_a_vehicle_is_supported_by_those_that_do_not_keep_their_reserve(soc, reserves, supported):
    with group(*soc) as plant:
        for server in plant.servers[:reserves]:
            server.settings = (1, 60, 0)
        plant.run(300)
        if supported:
            assert plant.run(60, required=580, solar=1100, house=300) == ([[], []], 0)
            assert plant.run(300, required=580, solar=1100, house=1680)[1] == 0
            return
        with pytest.raises(ValueError, match='Insufficient storage support') as failure:
            plant.run(CYCLE_S, required=580, solar=1100, house=300)
        assert not pauses_control(failure.value) and not brief_device_failure(failure.value)


@pytest.mark.parametrize('commands', [[SUPPORT, HOLD], [SUPPORT, CHARGE], [HOLD, FREE, SUPPORT]])
def test_however_often_a_vehicle_needs_the_battery_the_writes_of_a_day_stay_few(rig, commands):
    times = []
    for minute in range(1440):
        before = len(rig.server.writes)
        rig.cycle(commands[minute % len(commands)], 60)
        times += [minute] * (len(rig.server.writes) - before)
    assert 80 < len(times) <= 96
    # Two in any 30 minutes; four at once if the plan has just blocked and released the battery itself.
    most = max(sum(start <= minute < start + 30 for minute in times) for start in times)
    assert most == (4 if FREE in commands else 2)


def test_however_often_the_plan_changes_the_writes_of_a_day_stay_few(rig):
    commands = [FREE, HOLD, CHARGE, BatteryCommand('limits', 0, 0), BatteryCommand('limits', POWER, 1000)]
    for step in range(86400 // 300):
        rig.cycle(commands[step % len(commands)], 300)
    assert 48 <= len(rig.server.writes) <= 97


@pytest.mark.parametrize('cycle', [2.6, 11])
def test_control_does_the_same_whatever_its_cycle(rig, cycle):
    rig.server.sleepy, written = True, []
    for command, seconds in ((HOLD, 60), (CHARGE, 1900), (HOLD, 60), (FREE, 900)):
        for _ in range(int(seconds / cycle)):
            rig.cycle(command, cycle)
        written, before = rig.server.writes[:], len(written)
        assert written[before:] == {HOLD: [BLOCKED], CHARGE: [CHARGING], FREE: [OWN, PULSE, OWN]}[command]
    assert rig.server.battery == -800


def test_the_settings_are_read_once_a_minute_and_the_software_once(rig):
    rig.run(HOLD, 5)
    rig.server.requests.clear()
    rig.run(HOLD, 600)
    asked = [path for _, path, _ in rig.server.requests]
    assert asked.count(SETTINGS) <= 10 and SYSTEM not in asked


def test_a_charge_follows_a_new_target(rig):
    rig.run(CHARGE, 60)
    assert rig.run(replace(CHARGE, charge_w=POWER - .4, max_soc=95), 60) == [(5, (1, 95, 1))]


def test_a_charge_from_the_grid_needs_the_whole_power(rig):
    assert rig.cycle(BatteryCommand('grid_charge', POWER - 10)) == 'refused'
    assert rig.server.writes == [BLOCKED] and not rig.driver.grid_charge_available
    rig.advance(plugin.CHANGE_S - 20)
    assert rig.cycle(CHARGE) == 'refused'
    assert rig.run(replace(CHARGE, max_soc=None), 30) == [(15, PULSE)]


def test_charging_from_the_grid_has_a_switch_of_its_own(rig):
    rig.restart(grid_charge_supported=False)
    assert rig.driver.features.grid_charge and rig.cycle(CHARGE) == 'refused'
    assert rig.server.writes == [BLOCKED]


def test_a_charge_that_works_clears_the_failed_ones(rig):
    for _ in range(2):
        for _ in range(plugin.ATTEMPTS - 1):
            rig.server.fixed = 0
            rig.run(CHARGE, plugin.START_S + 60)
            rig.wait(HOLD)
        rig.server.fixed = None
        rig.run(CHARGE, 60)
        assert rig.server.battery == POWER
        rig.wait(HOLD)
    assert rig.driver.grid_charge_available


@pytest.mark.parametrize('watts,soc,gives_up', [(0, 50, True), (-400, 50, True), (50, 86, False), (400, 50, False)])
def test_a_charge_without_effect_is_given_up(rig, watts, soc, gives_up):
    rig.server.fixed, rig.server.soc = watts, soc
    outcomes = []
    for _ in range(plugin.ATTEMPTS + 1):
        outcomes.append(set())
        for _ in range(0, plugin.START_S + 60, CYCLE_S):
            outcomes[-1].add(rig.cycle(CHARGE))
            if 'refused' in outcomes[-1]:
                break
        rig.server.fixed, fixed = 0, rig.server.fixed
        rig.wait(HOLD)
        rig.wait(HOLD)
        rig.server.fixed = fixed
    assert outcomes == ([{None, 'refused'}] * plugin.ATTEMPTS + [{'refused'}] if gives_up
                        else [{None}] * (plugin.ATTEMPTS + 1))
    if gives_up:
        # The battery may be empty and in standby for hours.
        charges, rig.server.fixed = rig.server.writes.count(CHARGING), 0
        rig.run(CHARGE, 24 * 3600, 60)
        assert rig.server.writes.count(CHARGING) == charges + 4


@pytest.mark.parametrize('command', [HOLD, FREE])
@pytest.mark.parametrize('late', [0, 90])
def test_a_charge_that_does_not_end_is_reported(rig, command, late):
    rig.server.late = late
    rig.run(CHARGE, plugin.CHANGE_S + 60, 60)
    rig.server.deaf = True
    # Sent once more before it is reported.
    written = [settings for _, settings in rig.run(command, kept_settings.EFFECT_S)]
    assert {*written} == {BLOCKED if command is HOLD else OWN} and len(written) <= 2
    failure = rig.fails(command, 120)
    assert failure.reason == 'readback_mismatch' and brief_device_failure(failure)
    rig.driver.release({})
    assert rig.server.writes[-1] == OWN and rig.server.settings == CHARGING
    # The release goes on until the device follows.
    rig.server.deaf = False
    for _ in range(160):
        rig.advance(CYCLE_S)
        rig.driver.read({}, NOW)
    assert rig.server.settings == OWN and rig.driver.limits_held is False


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
@pytest.mark.parametrize('before,command,start', [(CHARGE, HOLD, 5000), (CHARGE, FREE, 5000), (FREE, HOLD, -5000)])
def test_a_battery_that_comes_down_slowly_follows_the_settings(rig, before, command, start):
    rig.server.house = 6000
    rig.wait(before)
    written, begin = [], rig.now
    while rig.server.fixed != 0:
        rest = max(0, abs(start) - 8 * (rig.now - begin))
        rig.server.fixed = rest if start > 0 else -rest
        written += rig.run(command, 10)
    assert [settings for _, settings in written] == [BLOCKED if command is HOLD else OWN]


@pytest.mark.parametrize('before,command,power', [(CHARGE, HOLD, 4000), (CHARGE, FREE, 4000), (FREE, HOLD, -4000)])
def test_a_battery_whose_power_only_goes_up_and_down_does_not_follow_the_settings(rig, before, command, power):
    rig.server.house = 6000
    rig.wait(before)
    begin = rig.now
    with pytest.raises(plugin.LGESSError) as failure:
        for turn in range(60):
            rig.server.fixed = power + (200 if turn % 2 else -200)
            rig.run(command, 10)
    assert failure.value.reason == 'readback_mismatch' and rig.now - begin <= kept_settings.EFFECT_S + 20


@pytest.mark.parametrize('command', [HOLD, FREE])
def test_a_grid_power_that_is_missing_now_and_then_does_not_hide_a_charge_that_does_not_end(rig, command):
    rig.run(CHARGE, plugin.CHANGE_S + 60, 60)
    rig.server.deaf, start = True, rig.now
    with pytest.raises(plugin.LGESSError) as failure:
        for cycle in range(40):
            rig.server.statistics = {'grid_power': None} if cycle % 2 else {}
            rig.cycle(command, 10)
    assert failure.value.reason == 'readback_mismatch' and rig.now - start < 200


def test_a_target_the_user_may_have_set_is_never_charged_to(rig):
    assert rig.cycle(replace(CHARGE, max_soc=49)) == 'refused' and rig.server.writes == [BLOCKED]
    assert [settings for _, settings in rig.wait(replace(CHARGE, max_soc=50))] == [(1, 50, 1)]


def test_the_own_settings_may_charge_from_the_grid(rig):
    rig.server.settings = (1, 49, 1)
    rig.wait(HOLD)
    assert rig.wait(FREE) == [(60, (1, 49, 1))]
    # Or once they are confirmed, e.g. a mode for the winter.
    rig.server.settings, rig.server.fixed = (0, 30, 0), POWER
    rig.run(FREE, 900)


def test_a_block_does_not_end_the_charge_from_pv(rig):
    rig.server.solar = 3000
    rig.run(HOLD, 2 * kept_settings.EFFECT_S)
    assert rig.server.battery == 3000 - rig.server.house


@pytest.mark.parametrize('gap', [{'bat_user_soc': ''}, {'bat_user_soc': '255'}, {'batconv_power': None}])
def test_a_value_that_is_missing_now_and_then_does_not_hide_that_a_charge_has_no_effect(rig, gap):
    rig.server.fixed, outcomes = 0, set()
    for cycle in range(40):
        rig.server.statistics = gap if cycle % 2 else {}
        outcomes.add(rig.cycle(CHARGE, 10))
    assert outcomes == {None, 'refused'}


@pytest.mark.parametrize('gap', [{'bat_user_soc': ''}, {'batconv_power': None}, {'grid_power': None}])
def test_a_value_that_is_missing_now_and_then_does_not_hide_that_the_battery_discharges(rig, gap):
    rig.run(HOLD, 5)
    rig.server.fixed = -800
    with pytest.raises(plugin.LGESSError) as failure:
        for cycle in range(40):
            rig.server.statistics = gap if cycle % 2 else {}
            rig.cycle(HOLD, 10)
    assert failure.value.reason == 'readback_mismatch' and rig.now < 1300


def test_a_discharge_near_the_target_of_a_charge_is_a_failure(rig):
    rig.server.soc, rig.server.fixed = 88, -800
    outcomes = {rig.cycle(CHARGE) for _ in range(0, plugin.START_S + 60, CYCLE_S)}
    assert outcomes == {None, 'refused'}


def test_a_battery_in_standby_is_woken_by_a_short_charge_or_the_user_is_told(rig, caplog):
    server = rig.server
    server.sleepy = True
    rig.wait(HOLD)
    written = rig.run(FREE, 900)
    assert [settings for _, settings in written] == [OWN, PULSE, OWN] and server.battery == -800
    assert written[2][0] - written[1][0] == plugin.WAKE_S and 'battery_standby' not in caplog.text
    rig.restart(grid_charge_supported=False)
    rig.wait(HOLD)
    assert rig.wait(FREE) == [(60, OWN)] and server.battery == 0
    assert caplog.text.count('battery_standby') == 1


@pytest.mark.parametrize('gap', [{'bat_user_soc': ''}, {'grid_power': None}])
def test_a_value_that_is_missing_now_and_then_does_not_hide_a_standby(rig, gap):
    rig.server.sleepy = True
    rig.wait(HOLD)
    for cycle in range(90):
        rig.server.statistics = gap if cycle % 2 else {}
        rig.cycle(FREE, 10)
    assert PULSE in rig.server.writes


def test_a_standby_after_a_charge_that_ended_late_is_found(rig):
    rig.server.sleepy = True
    rig.wait(HOLD)
    rig.server.fixed = POWER
    rig.run(FREE, 60)
    rig.server.fixed = None
    rig.run(FREE, 900)
    assert PULSE in rig.server.writes


def test_a_long_standby_does_not_count_against_the_charge_after_it(rig):
    rig.server.sleepy = True
    rig.wait(HOLD)
    # The device goes on showing the block, so nothing wakes the battery.
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on', 'backup_soc': '100', 'auto_charge': '0'})
    rig.wait(FREE)
    rig.server.late = 60
    assert {rig.cycle(CHARGE) for _ in range(3)} == {None}


def test_a_battery_that_may_still_be_blocked_is_not_woken(rig, caplog):
    rig.wait(HOLD)
    rig.server.deaf = True
    assert {settings for _, settings in rig.run(FREE, 1800, 60)} == {OWN}
    assert 'battery_standby' not in caplog.text and unconfirmed(caplog) == 1


def test_after_a_restart_a_short_charge_is_known_as_an_own_one(rig):
    rig.server.sleepy = True
    rig.wait(HOLD)
    while rig.server.settings != PULSE:
        rig.cycle(FREE)
    rig.restart()
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on', 'backup_soc': '100', 'auto_charge': '1'})
    assert rig.run(HOLD, 240) == [(5, BLOCKED)]
    rig.driver.release({})
    assert rig.server.settings == OWN


def test_a_device_that_refuses_the_short_charge_is_released_all_the_same(rig, caplog):
    rig.server.sleepy = True
    rig.wait(HOLD)
    rig.run(FREE, 60)
    rig.server.answers['PUT', SETTINGS] = [REFUSED]
    assert rig.run(FREE, 1200) == [] and rig.server.settings == OWN
    assert caplog.text.count('battery_standby') == 1


def test_a_block_without_effect_ends_with_the_own_settings_not_with_a_charge(rig):
    rig.wait(HOLD)
    rig.server.fixed = -800
    for _ in range(70):
        rig.advance(10)
        rig.driver.read({}, NOW)
    assert rig.run(FREE, 10) == [(5, OWN)]


@pytest.mark.parametrize('before', [None, CHARGE])
def test_a_battery_that_was_not_blocked_is_not_woken(rig, before):
    if before:
        rig.wait(before)
        rig.server.settings = OWN
    rig.server.fixed = 0
    rig.run(FREE, 1200)
    assert PULSE not in rig.server.writes


def test_a_short_charge_that_begins_late_and_does_not_end_is_reported(rig):
    rig.server.sleepy = True
    rig.wait(HOLD)
    rig.server.fixed = 0
    while PULSE not in rig.server.writes:
        rig.cycle(FREE)
    rig.run(FREE, plugin.WAKE_S)
    rig.server.fixed = POWER
    assert rig.fails(FREE, 300).reason == 'readback_mismatch'


def test_a_charge_that_the_device_begins_after_the_own_one_is_no_failure(rig):
    rig.wait(CHARGE)
    rig.run(FREE, 60)
    rig.server.fixed = POWER
    rig.run(FREE, 900)


def test_a_battery_that_has_worked_since_the_block_is_not_woken(rig):
    rig.wait(HOLD)
    rig.run(FREE, 60)
    rig.server.fixed = 0
    assert rig.run(FREE, 1200) == []


@pytest.mark.parametrize('change', [{'soc': 25}, {'house': 200}, {'solar': 900}, {'statistics': {'grid_power': None}}])
def test_a_battery_that_rests_for_another_reason_is_not_woken(rig, change):
    server = rig.server
    server.settings = (1, 20, 0)
    rig.wait(HOLD)
    server.fixed = 0
    for key, value in change.items():
        setattr(server, key, value)
    assert rig.wait(FREE) == [(60, (1, 20, 0))]


@pytest.mark.parametrize('own,soc,woken', [((0, 50, 0), 40, True), ((1, 5, 0), 15, False)])
def test_only_a_reserve_that_is_on_or_a_low_charge_explains_a_rest(rig, own, soc, woken):
    rig.server.settings, rig.server.soc, rig.server.sleepy = own, soc, True
    rig.wait(HOLD)
    assert (PULSE in [settings for _, settings in rig.run(FREE, 900)]) is woken


# A device that refuses, answers late or is commanded by something else

@pytest.mark.parametrize('answer', ['done', 'lost', (200, b'<html>'), (503, {})])
def test_a_command_without_an_answer_is_sent_again_unless_the_device_shows_it(rig, answer):
    server = rig.server
    rig.advance(plugin.CHANGE_S)
    for command, settings in ((HOLD, BLOCKED), (CHARGE, CHARGING), (FREE, OWN)):
        server.answers['PUT', SETTINGS] = [answer]
        written = len(server.writes)
        failure = rig.fails(command)
        assert brief_device_failure(failure) and pauses_control(failure)
        rig.run(command, 600)
        assert {*server.writes[written:]} == {settings} and len(server.writes) <= written + 2
        assert server.settings == settings
        rig.advance(plugin.CHANGE_S)


def failures(rig, command, seconds):
    """How often a command fails without an answer in this time."""
    count = 0
    for _ in range(0, seconds, CYCLE_S):
        try:
            rig.run(command, CYCLE_S)
        except OSError as error:
            assert brief_device_failure(error)
            count += 1
    return count


def test_a_device_that_never_answers_a_command_is_not_written_to_in_every_cycle(rig):
    # What it shows may be from before the restart; only later does it confirm the block.
    rig.server.answers['PUT', SETTINGS] = 'done'
    assert 50 < failures(rig, HOLD, 600) < 70 and len(rig.server.writes) == kept_settings.REPEATS
    # Another command does not wait for that.
    rig.server.deaf = True
    failures(rig, CHARGE, 60)
    written = len(rig.server.writes)
    rig.fails(HOLD)
    assert rig.server.writes[written:] == [BLOCKED]


@pytest.mark.parametrize('answer', ['lost', 'done'])
def test_a_release_without_an_answer_goes_on_until_the_device_answers(rig, answer):
    rig.wait(HOLD)
    rig.server.answers['PUT', SETTINGS] = answer
    written, left = len(rig.server.writes), []
    for cycle in range(120):
        rig.reads(1)
        try:
            rig.driver.release({})
        except OSError as error:
            assert brief_device_failure(error)
            left.append(cycle)
        if cycle == 20:
            rig.server.answers.clear()
    # As soon as the device can show what it has taken.
    assert 50 < len(left) < 65 and rig.server.settings == OWN
    assert len(rig.server.writes) - written == (1 if answer == 'lost' else kept_settings.REPEATS)


def test_own_settings_are_confirmed_without_measurements(rig):
    rig.wait(HOLD)
    rig.driver.release({})
    rig.server.answers[HOME] = (200, {})
    for _ in range(40):
        with pytest.raises(OSError):
            rig.reads(1, plugin.POLL_S)
    assert rig.driver.limits_held is False


def test_only_a_charge_without_an_answer_is_tried_again_at_once(rig):
    rig.server.answers['PUT', SETTINGS] = ['done']
    rig.fails(CHARGE)
    assert rig.driver.grid_charge_available
    # Taken now, then ended: the next one waits, also after a block without an answer.
    rig.run(CHARGE, 60)
    rig.server.answers['PUT', SETTINGS] = ['done']
    rig.fails(HOLD)
    assert not rig.driver.grid_charge_available
    rig.run(HOLD, 60)
    assert not rig.driver.grid_charge_available


def test_a_charge_without_an_answer_that_somebody_else_has_ended_waits_like_any_other(rig):
    rig.server.answers['PUT', SETTINGS] = ['done']
    rig.fails(CHARGE)
    rig.server.settings = (1, 60, 0)
    assert rig.fails(CHARGE).reason == 'settings_changed'
    rig.driver.release({})
    assert not rig.driver.grid_charge_available


def test_a_change_without_an_answer_counts_like_any_other(rig):
    rig.wait(HOLD)
    rig.server.answers['PUT', SETTINGS] = ['done']
    rig.fails(FREE)
    assert rig.run(HOLD, 5) == [(5, BLOCKED)] and rig.run(FREE, 60) == []


def test_after_a_release_without_an_answer_a_block_is_sent_anew(rig):
    rig.wait(HOLD)
    rig.server.answers['PUT', SETTINGS] = ['done']
    assert brief_device_failure(rig.fails(FREE)) and rig.server.settings == OWN
    assert rig.run(HOLD, 5) == [(5, BLOCKED)]


@pytest.mark.parametrize('answer,counted', [
    (REFUSED, 0), ((405, {'auth': 'auth_key failed'}), 0), ((405, {}), 0), ('done', 1), ('vague', 1),
    ('lost', 1), ((503, {}), 1), ((500, {'status': 'fail'}), 1), ((200, b'<html>'), 1), ((200, b'[]'), 1)])
def test_a_command_is_counted_once_if_the_device_may_have_carried_it_out(rig, answer, counted):
    reported = []
    rig.driver.write_listener = lambda *change: reported.append(change)
    rig.server.answers['PUT', SETTINGS] = [answer, answer]
    with pytest.raises(OSError):
        rig.driver.apply(HOLD, {})
    assert reported == [('backupmode', 'on'), ('backup_soc', '100'), ('autocharge', '0')] * counted


def test_a_command_that_is_too_late_is_not_sent(rig):
    rig.reads(1)

    def connect(device):
        rig.now += plugin.DEADLINE_S

    reported = []
    rig.driver.write_listener = lambda *change: reported.append(change)
    with patch.object(Direct, 'connect', connect), pytest.raises(OSError):
        rig.driver.connection.command(BLOCKED)
    assert rig.server.writes == reported == []


def test_an_empty_answer_to_a_command_leaves_the_own_settings_to_give_back(rig):
    rig.server.answers['PUT', SETTINGS] = ['vague']
    assert brief_device_failure(rig.fails(HOLD)) and rig.server.settings == BLOCKED
    rig.driver.release({})
    assert rig.server.settings == OWN


@pytest.mark.parametrize('restarted', [False, True])
def test_every_target_of_the_last_minutes_may_be_shown_late(rig, restarted):
    rig.server.late = 300
    for target in (90, 80, 70):
        rig.run(replace(CHARGE, max_soc=target), 20)
    if restarted:
        rig.restart()
    rig.run(replace(CHARGE, max_soc=70), 600)
    rig.driver.release({})
    assert rig.server.settings == OWN


def test_a_charge_that_is_confirmed_goes_on_after_the_release_and_is_reported(rig):
    rig.wait(CHARGE)
    rig.server.fixed = POWER
    assert rig.fails(FREE, 300).reason == 'readback_mismatch' and rig.server.settings == OWN


def test_a_charge_that_never_began_is_not_taken_for_a_finished_one(rig, caplog):
    rig.wait(HOLD)
    rig.server.deaf, rig.server.solar = True, 1000
    assert len(rig.run(replace(CHARGE, max_soc=100), 1800, 60)) == 1 + kept_settings.REPEATS
    assert unconfirmed(caplog) == 1


def test_a_battery_that_works_again_is_not_woken(rig):
    rig.server.sleepy = True
    rig.wait(HOLD)
    while not rig.driver._idle(plugin.STANDBY_S - 10):
        rig.cycle(FREE)
    rig.reads(2)
    rig.advance(1)
    rig.server.fixed = -800
    rig.apply(FREE)
    assert rig.run(FREE, 900) == [] and PULSE not in rig.server.writes


def test_every_command_the_device_may_have_received_is_reported(rig):
    reported = []
    rig.driver.write_listener = lambda *change: reported.append(change)
    block = [('backupmode', 'on'), ('backup_soc', '100'), ('autocharge', '0')]
    for answers, expected in (([REFUSED], []), (['done'], block), ([], block)):
        rig.server.answers['PUT', SETTINGS] = answers
        reported.clear()
        try:
            rig.driver.apply(HOLD, {})
        except OSError:
            pass
        assert reported == expected


@pytest.mark.parametrize('command', [HOLD, CHARGE, FREE])
@pytest.mark.parametrize('path,answer', [
    (HOME, (200, {'statistics': dict.fromkeys((*POWERS, 'bat_user_soc'), '0'), 'direction': {}})),
    (HOME, 'lost'), (SYSTEM, (200, {})), (SETTINGS, (200, {'backup_setting': '', 'backup_soc': '', 'auto_charge': ''})),
    (SETTINGS, (200, {'backup_setting': 'on', 'backup_soc': '250', 'auto_charge': '0'})),
    (SETTINGS, [(200, {'backup_setting': 'off', 'backup_soc': '0', 'auto_charge': '0'})])])
def test_an_empty_answer_before_a_command_is_a_brief_failure(rig, command, path, answer):
    rig.server.settings = (1, 20, 0)
    if path != HOME:
        rig.driver.read({}, NOW)
    rig.server.answers['POST', path] = list(answer) if isinstance(answer, list) else answer
    with pytest.raises(OSError) as failure:
        rig.driver.apply(command, {})
    assert brief_device_failure(failure.value) and pauses_control(failure.value)
    assert rig.server.writes == []
    rig.server.answers.clear()
    rig.wait(HOLD)
    rig.run(FREE, 10)
    assert rig.server.settings == (1, 20, 0)


def test_a_refused_block_ends_the_control(rig):
    rig.server.answers['PUT', SETTINGS] = REFUSED
    failure = rig.fails(HOLD)
    assert failure.reason == 'settings_refused' and not brief_device_failure(failure)


def test_a_refused_charge_blocks_the_battery_instead(rig):
    rig.server.answers['PUT', SETTINGS] = [REFUSED]
    assert rig.cycle(CHARGE) == 'refused' and rig.server.writes == [BLOCKED]
    rig.wait(HOLD)
    rig.server.answers['PUT', SETTINGS] = [REFUSED]
    # The battery is still blocked: nothing has to be written.
    assert rig.cycle(CHARGE) == 'refused' and rig.server.writes == [BLOCKED]


def test_own_settings_that_are_refused_end_the_control_and_the_release_goes_on(rig):
    rig.wait(HOLD)
    rig.server.answers['PUT', SETTINGS] = [REFUSED, REFUSED]
    assert rig.fails(FREE).reason == 'settings_refused'
    with pytest.raises(plugin.LGESSError):
        rig.driver.release({})
    assert rig.driver.limits_held and rig.server.settings == BLOCKED
    rig.driver.release({})
    assert rig.server.settings == OWN


def test_values_that_are_missing_for_a_while_are_no_failure(rig):
    for command, statistics in ((HOLD, {'batconv_power': None}), (CHARGE, {'bat_user_soc': ''})):
        rig.server.statistics = {}
        rig.reads(2)
        rig.run(command, 5)
        rig.server.statistics = statistics
        rig.server.fixed = 0
        rig.run(command, 900, 60)


@pytest.mark.parametrize('command,settings', [(HOLD, (1, 40, 1)), (HOLD, (1, 100, 1)), (CHARGE, (1, 60, 1))])
def test_settings_changed_by_another_control_end_the_own_one_and_stay(rig, command, settings):
    rig.run(command, 300, 60)
    rig.server.settings = settings
    failure = rig.fails(command, 90)
    assert failure.reason == 'settings_changed' and not brief_device_failure(failure)
    rig.driver.release({})
    rig.reads(3, SETTLE_S)
    assert rig.server.settings == settings and rig.driver.limits_held is False
    # Taken over again, the control starts from them, unless they may be a charge of its own.
    if settings[1] > 40:
        assert rig.fails(HOLD).reason == 'own_settings_unknown'
        return
    rig.wait(HOLD)
    assert rig.server.settings == BLOCKED
    rig.driver.release({})
    assert rig.server.settings == settings


@pytest.mark.parametrize('command', [HOLD, CHARGE, FREE, 'release'])
def test_settings_changed_while_home_assistant_was_off_are_not_overwritten(rig, command):
    rig.run(HOLD, 60)
    rig.server.settings = (1, 60, 1)
    rig.restart()
    reasons = []
    for _ in range(6):
        rig.advance(CYCLE_S)
        try:
            rig.driver.release({}) if command == 'release' else rig.driver.apply(command, {})
        except GridChargeUnavailable:
            pytest.fail('a hold would follow')
        except OSError as error:
            reasons.append((error.reason, brief_device_failure(error)))
            if error.reason == 'settings_changed':
                break
    assert reasons == [] if command == 'release' else reasons == [('settings_changed', False)]
    rig.driver.release({})
    rig.reads(3, SETTLE_S)
    assert rig.server.settings == (1, 60, 1) and rig.driver.limits_held is False


@pytest.mark.parametrize('version,statistics,reason', [
    ('10.05.7429', {}, 'firmware_too_old'),
    (None, {**dict.fromkeys(POWERS), 'pcs_pv_total_power': 12}, 'device_unsupported')])
def test_after_a_restart_the_release_writes_nothing_to_a_device_of_another_kind(rig, version, statistics, reason):
    rig.run(HOLD, 60)
    rig.restart()
    rig.server.version, rig.server.statistics = version, statistics
    for _ in range(2):
        with pytest.raises(plugin.LGESSError) as failure:
            rig.driver.release({})
        assert failure.value.reason == reason and rig.server.writes == [BLOCKED] and rig.driver.limits_held


# The second ones are those the device would show while it takes the block.
@pytest.mark.parametrize('settings', [(1, 60, 1), (1, 30, 0)])
@pytest.mark.parametrize('command', [CHARGE, FREE, 'release'])
def test_settings_changed_just_before_a_command_are_not_overwritten(rig, command, settings):
    rig.wait(HOLD)
    rig.run(HOLD, 120, 60)
    written = len(rig.server.writes)
    rig.server.settings = settings
    if command == 'release':
        rig.driver.release({})
    else:
        assert rig.fails(command, 70).reason == 'settings_changed'
        rig.driver.release({})
    rig.reads(3, SETTLE_S)
    assert len(rig.server.writes) == written and rig.driver.limits_held is False


@pytest.mark.parametrize('command', [CHARGE, FREE, 'release'])
def test_settings_changed_right_after_a_command_are_not_overwritten(rig, command):
    rig.run(HOLD, 30)
    rig.server.settings = (1, 60, 0)
    if command == 'release':
        rig.driver.release({})
    else:
        assert rig.fails(command, 70).reason == 'settings_changed'
        rig.driver.release({})
    # It may have been set before the block and shown only now, so it is sent.
    rig.reads(3, SETTLE_S)
    assert rig.server.writes == [BLOCKED, (1, 60, 0)] and rig.driver.limits_held is False


@pytest.mark.parametrize('shown', ['85', '90', ''])
def test_a_charge_the_device_ends_at_its_target_is_no_other_control(rig, shown):
    rig.run(CHARGE, 300, 60)
    rig.server.settings, rig.server.soc, rig.server.statistics = (1, 90, 0), '90', {'bat_user_soc': shown}
    assert rig.run(CHARGE, 300) == [] and rig.run(HOLD, 300) == [(5, BLOCKED)]


@pytest.mark.parametrize('target', [90, 100])
@pytest.mark.parametrize('seconds,restarted', [(5, False), (600, False), (600, True)])
def test_a_charge_the_user_ends_does_not_begin_again_and_leaves_no_reserve(rig, target, seconds, restarted):
    charge = replace(CHARGE, max_soc=target)
    rig.run(charge, seconds)
    rig.server.settings, rig.server.soc = (1, target, 0), str(target - 6)
    if restarted:
        rig.restart()
    assert rig.fails(charge, 320).reason == 'settings_changed'
    rig.driver.release({})
    assert rig.server.settings == OWN
    rig.reads(3, SETTLE_S)
    assert rig.server.writes == [(1, target, 1), OWN] and rig.driver.limits_held is False


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_an_own_charge_the_user_switches_off_during_a_command_stays_off(rig, command):
    rig.server.settings = (1, 40, 1)
    rig.run(command, 600, 60)
    rig.server.settings = left = (1, 40, 0) if command is HOLD else (1, 90, 0)
    assert rig.fails(command, 120).reason == 'settings_changed'
    rig.driver.release({})
    rig.reads(3, SETTLE_S)
    assert rig.server.settings == (1, 40, 0) and rig.driver.limits_held is False
    assert rig.server.writes[1:] == ([] if left == (1, 40, 0) else [(1, 40, 0)])


def test_settings_the_device_takes_one_after_the_other_are_no_other_control(rig):
    rig.run(HOLD, 5)
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on', 'backup_soc': '30', 'auto_charge': '0'})
    assert rig.run(HOLD, 100) == []
    rig.driver.release({})
    assert rig.server.settings == OWN and rig.driver.limits_held


@pytest.mark.parametrize('command,between', [(FREE, (0, 100, 0)), (CHARGE, (1, 100, 1))])
def test_settings_the_device_is_still_taking_after_a_lost_answer_are_no_other_control(rig, command, between):
    rig.wait(HOLD)
    rig.server.answers['PUT', SETTINGS] = ['done']
    rig.fails(command)
    reserve, level, charge = between
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on' if reserve else 'off',
                                                  'backup_soc': str(level), 'auto_charge': str(charge)})
    rig.run(command, 100)
    rig.server.answers.clear()
    rig.wait(command)
    rig.driver.release({})
    assert rig.server.settings == OWN


def test_after_somebody_else_has_set_the_battery_their_settings_may_be_shown_late(rig):
    rig.wait(HOLD)
    rig.server.late = 120
    rig.server.settings = (1, 60, 0)
    assert rig.fails(HOLD, 300).reason == 'settings_changed'
    rig.driver.release({})
    assert rig.run(HOLD, 300) == [(5, BLOCKED)]


def test_the_notice_ends_when_somebody_else_has_set_the_battery(rig, caplog):
    for reported in (1, 2):
        rig.run(HOLD, 60)
        rig.server.deaf = True
        rig.driver.release({})
        for minute in range(40):
            rig.advance(60)
            rig.driver.read({}, NOW)
            assert minute > 15 or unconfirmed(caplog) == reported - 1
        assert unconfirmed(caplog) == reported
        rig.server.settings, rig.server.deaf = (1, 40 + reported, 0), False
        rig.reads(3, 60)
        assert rig.driver.limits_held is False


def test_a_refused_target_is_not_remembered_as_an_own_one(rig):
    rig.run(CHARGE, 5)
    rig.server.answers['PUT', SETTINGS] = [REFUSED]
    assert rig.cycle(replace(CHARGE, max_soc=70)) == 'refused'
    assert 70 not in rig.driver.held_settings.values()
    # Somebody else charges up to it.
    rig.run(HOLD, 180, 60)
    rig.server.settings = (1, 70, 1)
    assert rig.fails(HOLD, 120).reason == 'settings_changed'


def test_a_first_command_that_is_refused_leaves_nothing_to_give_back(rig):
    rig.server.answers['PUT', SETTINGS] = REFUSED
    rig.fails(HOLD)
    rig.server.settings = (1, 60, 0)
    rig.server.answers.clear()
    rig.driver.release({})
    rig.reads(3, 60)
    assert rig.server.writes == [] and rig.driver.limits_held is False


def test_one_wrong_answer_is_no_other_control(rig):
    rig.run(HOLD, 300, 60)
    rig.server.answers['POST', SETTINGS] = [(200, {'backup_setting': 'off', 'backup_soc': '0', 'auto_charge': '0'})]
    assert rig.run(HOLD, 300) == [] and not rig.server.answers['POST', SETTINGS]


def test_a_block_that_is_sent_again_does_not_hide_that_the_battery_discharges(rig):
    rig.server.deaf = True
    rig.run(HOLD, kept_settings.EFFECT_S + 2 * CYCLE_S)
    assert {rig.fails(HOLD).reason for _ in range(20)} == {'readback_mismatch'}
    assert len(rig.server.writes) == 2


def test_a_refused_charge_does_not_hide_that_the_battery_discharges(rig):
    rig.server.fixed = -800
    rig.run(HOLD, kept_settings.EFFECT_S + CYCLE_S)
    rig.server.answers['PUT', SETTINGS] = [REFUSED]
    rig.advance(CYCLE_S)
    with pytest.raises(GridChargeUnavailable):
        rig.driver.apply(CHARGE, {})
    assert rig.fails(HOLD).reason == 'readback_mismatch'


def test_a_short_discharge_during_a_block_is_no_failure(rig):
    for watts, seconds in ((-800, 60), (0, 300), (-800, 60)):
        rig.server.fixed = watts
        assert len(rig.run(HOLD, seconds)) <= 1


@pytest.mark.parametrize('seed', range(40))
def test_whatever_happens_the_battery_can_discharge_after_the_release(rig, seed):
    server, chance = rig.server, Random(seed)
    commands = [FREE, HOLD, CHARGE, replace(CHARGE, max_soc=80), BatteryCommand('limits', POWER, 1000), SUPPORT,
                BatteryCommand('limits', net_demand_w=800), BatteryCommand('limits', net_demand_w=-500),
                BatteryCommand('limits', 0, 580, net_demand_w=-500), 'release', 'restart']
    server.late, server.soc = chance.choice([0, 8, 60, 300]), chance.choice(['50.5', '86', '100'])
    server.settings = own = chance.choice([OWN, (1, 20, 0), (1, 49, 1)])
    server.past = [(0, own, server.battery)]
    for _ in range(80):
        server.answers.clear()
        if chance.random() < .3:
            key, answers = chance.choice([
                (('PUT', SETTINGS), ['done', 'vague', 'lost', REFUSED, (503, {})]),
                (('POST', SETTINGS), ['lost', (200, {})]),
                (HOME, ['lost', (200, {'statistics': dict.fromkeys(POWERS, '0'), 'direction': {}}), (503, b'')]),
                (LOGIN, ['lost', (200, {})])])
            server.answers[key] = [chance.choice(answers)]
        rig.advance(chance.choice([2.6, 5, 11, 30, 130, 700, 1900]))
        command = chance.choice(commands)
        try:
            if command == 'restart':
                rig.restart()
            elif command == 'release':
                rig.driver.release({})
            else:
                rig.driver.read({}, NOW)
                rig.apply(command)
        except OSError as error:
            assert brief_device_failure(error) or error.reason == 'settings_refused'
        # What the device had before is never forgotten too early.
        assert server.settings == own or rig.driver.limits_held
    server.answers.clear()
    rig.driver.release({})
    assert server.settings == own and server.battery == -800
    for _ in range(10):
        rig.advance(60)
        rig.driver.read({}, NOW)
    assert rig.driver.limits_held is False and server.settings == own


def test_a_device_that_ignores_its_settings_is_reported(rig):
    rig.server.deaf = True
    failure = rig.fails(HOLD, 300)
    assert failure.reason == 'readback_mismatch'
    # Or it takes them, but the battery goes on discharging.
    rig.restart()
    rig.server.deaf, rig.server.fixed = False, -800
    failure = rig.fails(HOLD, 300)
    assert failure.reason == 'readback_mismatch'


@pytest.mark.parametrize('version', [None, '', ' '])
def test_a_device_that_does_not_name_its_software_right_now_pauses_control(rig, version):
    rig.server.version = version
    assert pauses_control(rig.fails(HOLD)) and rig.server.writes == []
    rig.server.version = '10.05.7430'
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]


@pytest.mark.parametrize('answer', ['lost', (503, {}), (404, {})])
def test_a_block_the_device_never_confirms_is_a_lost_connection_not_a_battery_that_ignores_it(rig, answer):
    rig.server.answers['PUT', SETTINGS] = answer
    for _ in range(20):
        failure = rig.fails(HOLD, 60)
        assert pauses_control(failure) and isinstance(failure, ConnectionError)
        rig.reads(2)
    del rig.server.answers['PUT', SETTINGS]
    assert [settings for _, settings in rig.run(HOLD, SETTLE_S)] == [BLOCKED] and rig.server.battery == 0


@pytest.mark.parametrize('version', ['10.05.7429', '10.05.6012', 'R2155'])
def test_an_older_device_software_is_only_read(rig, version):
    rig.server.version = version
    failure = rig.fails(HOLD)
    assert failure.reason == 'firmware_too_old' and rig.server.writes == []
    assert rig.driver.read({}, NOW).soc == 50.5
    # After an update control may start.
    rig.server.version = '10.05.8001'
    assert [settings for _, settings in rig.run(HOLD, 10)] == [BLOCKED]


@pytest.mark.parametrize('operation,fault', [
    ({}, {'pcs_status': 'pcs_fault'}), ({'status': 'stop', 'mode': '1'}, {}), ({'status': 'start', 'mode': '0'}, None)])
def test_a_device_with_a_fault_or_stopped_gets_no_new_commands(rig, operation, fault):
    rig.run(HOLD, 5)
    normal = rig.server.operation, rig.server.fault
    rig.server.operation, rig.server.fault = operation, fault
    rig.advance(60)
    for command in (CHARGE, FREE, HOLD):
        failure = rig.fails(command)
        assert failure.reason == 'device_fault' and pauses_control(failure) and failure.reason in COMMAND_REASONS
    assert rig.server.writes == [BLOCKED] and rig.driver.read({}, NOW).soc == 50.5
    # The settings it had are given back all the same.
    rig.driver.release({})
    assert rig.server.settings == OWN
    for rig.server.operation, rig.server.fault in (normal, (None, None), ({}, {'pcs_status': ''})):
        assert rig.wait(HOLD) == [(60, BLOCKED)]
        rig.driver.release({})


@pytest.mark.parametrize('command', [HOLD, CHARGE])
def test_a_fault_since_the_last_reading_stops_a_command(rig, command):
    rig.reads(1)
    rig.advance(1)
    rig.server.fault = {'pcs_status': 'pcs_fault'}
    with pytest.raises(OSError) as failure:
        rig.driver.apply(command, {})
    assert failure.value.reason == 'device_fault' and rig.server.writes == [] and rig.driver.limits_held is False


@pytest.mark.parametrize('field', ['bat_user_soc', 'batconv_power'])
def test_a_charge_does_not_start_without_measurements_of_the_battery_but_a_block_does(rig, field):
    rig.server.statistics = {field: ''}
    with pytest.raises(OSError) as failure:
        rig.cycle(CHARGE)
    assert brief_device_failure(failure.value) and pauses_control(failure.value) and rig.server.writes == []
    assert rig.run(HOLD, 5) == [(5, BLOCKED)]


def test_a_charge_starts_without_a_measurement_of_the_grid(rig):
    rig.server.statistics = {'grid_power': ''}
    assert rig.run(CHARGE, 5) == [(5, CHARGING)]


def test_without_the_control_switch_nothing_is_written():
    with lg_ess() as (driver, server):
        driver.read({}, NOW)
        for mode in ('limits', 'block_discharge', 'grid_charge', 'grid_discharge'):
            with pytest.raises(UnsupportedFeature):
                driver.apply(BatteryCommand(mode, 1000, 0), {})
        driver.release({})
        assert driver.power_limits({}) is None
        assert [(method, path) for method, path, _ in server.requests] == [('PUT', LOGIN), ('POST', HOME)]


def test_control_needs_the_powers_the_user_has_entered(rig):
    assert rig.driver.power_limits({}) == (POWER, POWER)
    for key in ('battery_max_charge_w', 'battery_max_discharge_w'):
        for watts in (None, 499):
            with pytest.raises(PluginParameterError) as failure:
                rig.restart(**{key: watts})
            assert failure.value.parameter == key


# Settings

@pytest.mark.parametrize('changed,parameter', [
    ({'host': 'https://192.0.2.10'}, 'host'), ({'port': 0}, 'port'), ({'port': 65536}, 'port'),
    ({'port': 443.5}, 'port'),
    ({'password': ' '}, 'password')])
def test_an_unusable_setting_is_named(changed, parameter):
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['lg_ess'](None, {'host': '192.0.2.10', 'password': PASSWORD, **changed})
    assert failure.value.parameter == parameter


def test_one_device_has_one_identity_however_its_address_is_written():
    keys = {BATTERY_DRIVERS['lg_ess'](None, {'host': host, 'password': PASSWORD}).device_key
            for host in ('2001:DB8::1', '2001:db8:0:0:0:0:0:1', 'LG.local', 'lg.local')}
    assert keys == {'lg_ess:2001:db8::1:443', 'lg_ess:lg.local:443'}


@pytest.mark.parametrize('failing', [{}, {LOGIN: (200, {'status': 'password mismatched'})}, {HOME: 'lost'}])
def test_neither_password_nor_session_reach_the_log_or_the_diagnostics(failing, caplog):
    caplog.set_level(logging.DEBUG)
    with lg_ess() as (driver, server):
        server.answers = failing
        try:
            driver.read({}, NOW)
        except HardwareAPIError as error:
            assert not any(secret in repr(error) for secret in (PASSWORD, 'session-1'))
        written = caplog.text + repr(driver.telemetry_status) + repr(driver.info)
        assert not any(secret in written for secret in (PASSWORD, 'session-1', '127.0.0.1'))
