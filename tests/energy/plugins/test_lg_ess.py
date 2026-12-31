"""LG ESS Home 8/10: reading, blocking and charging over a local HTTPS emulator."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import logging
from random import Random
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.held_limits import HeldLimits
from custom_components.eos_energiezentrale.energy.plugins import lg_ess as plugin
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    COMMAND_REASONS, GridChargeUnavailable, HardwareAPIError, PluginParameterError, brief_device_failure,
    pauses_control,
)

from helpers.common import NOW
from helpers.lg_ess import HOME, LOGIN, PASSWORD, POWERS, SETTINGS, SYSTEM, lg_ess, server_context

CYCLE_S = 5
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
    # Every cause but a failed read has a text of its own when it ends the control.
    assert failure.value.reason in {'device_api_error', *COMMAND_REASONS}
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


def test_a_home_15_is_declined():
    with lg_ess() as (driver, server):
        # Its powers are numbers, most of them in fields of another name.
        server.statistics = {**dict.fromkeys(POWERS), 'pcs_pv_total_power': 12, 'grid_power_01kW': 4,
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
            assert refused(read, second + 20) == 'device_api_error' and server.logins == before + 2
            server.answers.clear()


def test_a_refused_password_is_not_sent_again_at_once():
    with polled(password='wrong') as (_, server, read):
        assert {refused(read, second) for second in range(0, plugin.RETRY_S, 60)} == {'credential_rejected'}
        assert server.requests == [('PUT', LOGIN, {'password': 'wrong'})]
        refused(read, plugin.RETRY_S)
        assert len(server.requests) == 2


@pytest.mark.parametrize('typed', ['02:00:00:AB:CD:EF', '02-00-00-ab-cd-ef', '020000ABCDEF', ' 020000abcdef '])
def test_a_mac_address_is_accepted_as_it_is_printed(typed):
    with lg_ess(password=typed) as (driver, server):
        assert driver.read({}, NOW).soc == 50.5
        assert server.requests[0] == ('PUT', LOGIN, {'password': PASSWORD})


@pytest.mark.parametrize('answer', [
    (200, {'status': 'success'}), (200, {'status': 'success', 'auth_key': ''}),
    (200, {'status': 'busy', 'auth_key': 'key'}),
    (200, b'<html>'), (200, b'[]'), (302, {}),
    (200, b' ' * plugin.MAX_RESPONSE + b'{"status": "success", "auth_key": "key"}'), 'lost'])
def test_an_answer_that_opens_no_session_is_a_failure_and_tried_again(answer):
    with polled() as (_, server, read):
        server.answers[LOGIN] = answer
        assert refused(read, 0) == 'device_api_error' and {path for _, path, _ in server.requests} == {LOGIN}
        server.answers.clear()
        assert read(5).soc == 50.5


@pytest.mark.parametrize('answer', [
    (500, {}), (200, {}), (200, {'statistics': {}}), (200, {'statistics': [], 'direction': {}})])
def test_an_answer_without_measurements_is_a_failure(answer):
    with polled() as (_, server, read):
        server.answers[HOME] = answer
        assert refused(read, 0) == 'device_api_error' and server.logins == 1


def test_a_device_that_answers_too_slowly_does_not_hold_the_control():
    with lg_ess() as (driver, server), patch.object(plugin, 'DEADLINE_S', .05):
        server.delay = .2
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

    def fails(self, command, seconds=CYCLE_S):
        """The failure a command ends with within this time."""
        with pytest.raises(OSError) as failure:
            self.run(command, seconds)
        assert pauses_control(failure.value) or failure.value.reason in COMMAND_REASONS
        return failure.value


@pytest.fixture
def rig(tmp_path):
    with lg_ess(solar=0, house=800) as (driver, server):
        clock = [None]
        with patch.object(plugin, 'monotonic', side_effect=lambda: clock[0].now if clock[0] else 1000.):
            clock[0] = rig = Rig(driver, server, tmp_path)
            yield rig


def test_without_a_limit_nothing_is_written(rig):
    assert rig.run(FREE, 60) == [] and rig.server.battery == -800
    rig.driver.release({})
    assert rig.server.writes == [] and rig.driver.limits_held is False


@pytest.mark.parametrize('late', [0, 8, 60, 300])
@pytest.mark.parametrize('own', [OWN, (1, 20, 0), (1, 80, 1)])
def test_a_block_and_a_charge_end_with_the_settings_the_device_had(rig, own, late):
    server = rig.server
    server.settings = own
    server.past, server.late = [(0, own, server.battery)], late
    assert rig.run(HOLD, 200) + rig.wait(HOLD) == [(5, BLOCKED)] and server.battery == 0
    server.solar = 3000
    assert rig.run(HOLD, 60) == [] and server.battery == 2200
    server.solar = 0
    assert rig.run(CHARGE, 200) + rig.wait(CHARGE) == [(5, CHARGING)] and server.battery == POWER
    assert rig.run(FREE, 200) + rig.wait(FREE) == [(5, own)]
    rig.run(FREE, 200)
    # Only now the device shows them for sure: a new block reads them again.
    assert rig.driver.limits_held is False
    server.settings = (0, 45, 0)
    server.tick(0)
    rig.advance(late)
    rig.run(HOLD, CYCLE_S)
    assert dict(rig.driver.held_settings) == {'backupmode': 0, 'backup_soc': 45, 'autocharge': 0}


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
    rig.advance(plugin.SETTLE_S)
    rig.driver.read({}, NOW)
    assert rig.driver.limits_held is False and rig.server.writes == [BLOCKED, OWN]
    # A block of its own is found when control starts again.
    rig.server.settings = BLOCKED
    assert rig.fails(FREE).reason == 'own_settings_unknown'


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
    assert server.writes == [settings] + [OWN] * (1 + plugin.REPEATS) and rig.driver.limits_held
    assert unconfirmed(caplog) == 1
    # What the user sets then stays.
    server.settings = (1, 40, 0)
    rig.advance(60)
    rig.driver.read({}, NOW)
    assert rig.driver.limits_held is False and len(server.writes) == 2 + plugin.REPEATS


def test_own_settings_that_cannot_be_read_after_the_release_are_reported(rig, caplog):
    server = rig.server

    def unread(minutes):
        server.answers['POST', SETTINGS] = 'lost'
        for _ in range(minutes):
            rig.advance(60)
            rig.driver.read({}, NOW)
        server.answers.clear()
        return unconfirmed(caplog)

    # Each answer starts the time anew.
    for deaf in (False, True):
        rig.run(HOLD, 300, 60)
        server.deaf = deaf
        rig.driver.release({})
        assert unread(20) == 0
    rig.advance(60)
    rig.driver.read({}, NOW)
    for expected, minutes in ((0, 29), (1, 5)):
        assert unread(minutes) == expected and rig.driver.limits_held
    # Once they are confirmed, the next time is reported anew.
    server.deaf = False
    for _ in range(2):
        rig.advance(300)
        rig.driver.read({}, NOW)
    assert rig.driver.limits_held is False
    rig.run(HOLD, 300, 60)
    rig.driver.release({})
    assert unread(40) == 2


def test_a_lost_answer_does_not_end_the_check_of_the_own_settings(rig):
    server = rig.server
    rig.run(HOLD, 300, 60)
    server.deaf = True
    rig.driver.release({})
    server.deaf = False
    for way, answer, writes in (('POST', 'lost', 2), ('PUT', 'done', 3)):
        server.answers = {(way, SETTINGS): [answer]}
        rig.advance(plugin.SHOWN_S)
        assert rig.driver.read({}, NOW).soc == 50.5 and len(server.writes) == writes
    server.answers = {}
    rig.advance(60)
    rig.driver.read({}, NOW)
    assert server.settings == OWN and rig.driver.limits_held is False


@pytest.mark.parametrize('stuck', [OWN, CHARGING, BLOCKED])
def test_a_device_that_shows_an_old_state_for_ever_is_no_other_control(rig, caplog, stuck):
    server = rig.server
    rig.run(CHARGE, 60)
    rig.run(HOLD, 60)
    server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on' if stuck[0] else 'off',
                                              'backup_soc': str(stuck[1]), 'auto_charge': str(stuck[2])})
    late = stuck != BLOCKED
    assert [settings for _, settings in rig.run(HOLD, 7200, 60)] == [BLOCKED] * plugin.REPEATS * late
    assert unconfirmed(caplog) == late
    # Later once in a while, also when the device refuses it.
    for answers in ([], [REFUSED]):
        server.answers['PUT', SETTINGS] = answers
        assert [settings for _, settings in rig.run(HOLD, plugin.LATE_S + 1200, 600)] == [BLOCKED] * late


def test_every_command_is_sent_again_a_few_times(rig):
    rig.run(CHARGE, 60)
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on', 'backup_soc': '90', 'auto_charge': '1'})
    for command, settings in ((HOLD, BLOCKED), (FREE, OWN), (HOLD, BLOCKED)):
        assert [sent for _, sent in rig.run(command, 3600, 60)] == [settings] * (1 + plugin.REPEATS)


@pytest.mark.parametrize('command', [FREE, HOLD, CHARGE])
@pytest.mark.parametrize('found', [BLOCKED, PULSE])
def test_a_block_left_behind_is_not_taken_for_own_settings(rig, command, found):
    """By another control, or by this one before the address of the device changed."""
    rig.server.settings = found
    assert rig.fails(command).reason == 'own_settings_unknown' and rig.server.writes == []
    rig.server.settings = OWN
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]


def test_an_incomplete_note_of_the_own_settings_is_not_written_back(rig):
    rig.driver.hold_limits(True, {'backupmode': 0})
    assert rig.fails(FREE).reason == 'own_settings_unknown' and rig.server.writes == []


@pytest.mark.parametrize('shown,known', [
    ((0, 30, 0), True), ((1, 20, 0), True), ((0, 100, 0), True), ((0, 30, 1), True), (BLOCKED, False),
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
    (BatteryCommand('limits', POWER, 0, net_demand_w=-500), True),
    (BatteryCommand('block_discharge', POWER, POWER), True)])
def test_a_limit_the_device_cannot_keep_blocks_the_battery(rig, command, blocked):
    rig.run(command, 10)
    assert rig.server.writes == ([BLOCKED] if blocked else [])


def test_after_a_release_or_a_charge_only_a_block_does_not_wait(rig):
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]
    assert rig.run(FREE, 10) == [(5, OWN)]
    assert rig.run(HOLD, 10) == [(5, BLOCKED)]
    # A vehicle that counts on the battery waits as well; a charge is said to be refused meanwhile.
    assert rig.run(BatteryCommand('limits', 0, POWER, required_discharge_w=1000), 10) == []
    assert rig.cycle(CHARGE) == 'refused' and not rig.driver.grid_charge_available
    assert [settings for _, settings in rig.wait(CHARGE)] == [CHARGING]
    # A short charge ends with a block until the battery may be released.
    assert [settings for _, settings in rig.wait(FREE)] == [BLOCKED, OWN]


def test_however_often_the_plan_changes_the_writes_of_a_day_stay_few(rig):
    commands = [FREE, HOLD, CHARGE, BatteryCommand('limits', 0, 0), BatteryCommand('limits', POWER, 1000)]
    for step in range(86400 // 300):
        rig.cycle(commands[step % len(commands)], 300)
    assert 48 <= len(rig.server.writes) <= 97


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
def test_a_command_without_an_answer_is_sent_again(rig, answer):
    server = rig.server
    for command, settings in ((HOLD, BLOCKED), (FREE, OWN)):
        server.answers['PUT', SETTINGS] = [answer]
        failure = rig.fails(command)
        assert brief_device_failure(failure) and pauses_control(failure)
        assert [item for _, item in rig.run(command, 10)] == [settings] and server.settings == settings
        rig.advance(plugin.CHANGE_S)


def test_after_a_release_without_an_answer_a_block_is_sent_anew(rig):
    rig.wait(HOLD)
    rig.server.answers['PUT', SETTINGS] = ['done']
    assert brief_device_failure(rig.fails(FREE)) and rig.server.settings == OWN
    assert rig.run(HOLD, 5) == [(5, BLOCKED)]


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
    assert brief_device_failure(failure.value)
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


@pytest.mark.parametrize('restarted', [False, True])
def test_refused_own_settings_are_tried_again_later(rig, restarted):
    rig.wait(HOLD)
    if restarted:
        rig.restart()
    rig.server.answers['PUT', SETTINGS] = [REFUSED]
    rig.cycle(FREE)
    # Until then the battery stays blocked; after a restart the block is sent once more.
    assert rig.server.writes == [BLOCKED] * (2 if restarted else 1)
    assert rig.run(FREE, 120) == [(10, OWN)]


def test_refused_own_settings_are_tried_again_soon_and_then_less_often(rig):
    server = rig.server
    rig.run(HOLD, 10)
    server.answers['PUT', SETTINGS] = REFUSED
    rig.driver.loosened_at = None
    tries = []
    for second in range(0, 300, CYCLE_S):
        server.requests.clear()
        rig.run(FREE, CYCLE_S)
        tries += [second for method, path, _ in server.requests if (method, path) == ('PUT', SETTINGS)]
    assert [later - sooner for sooner, later in zip(tries, tries[1:])] == [10, 20, 30, 40, 50, 60, 60]
    assert server.writes == [BLOCKED]
    # The next time begins with 10 s again.
    server.answers.clear()
    rig.run(FREE, 60)
    rig.wait(HOLD)
    server.answers['PUT', SETTINGS] = [REFUSED]
    assert rig.run(FREE, 60) == [(15, OWN)]
    # The release says that it is not done.
    rig.run(HOLD, 10)
    rig.server.answers['PUT', SETTINGS] = [REFUSED]
    with pytest.raises(plugin.LGESSError):
        rig.driver.release({})
    assert rig.driver.limits_held
    rig.driver.release({})
    assert rig.server.settings == OWN


def test_values_that_are_missing_for_a_while_are_no_failure(rig):
    for command, statistics in ((HOLD, {'batconv_power': None}), (CHARGE, {'bat_user_soc': ''})):
        rig.server.statistics = statistics
        rig.server.fixed = 0
        rig.run(command, 900, 60)


@pytest.mark.parametrize('command,settings', [(HOLD, (1, 60, 1)), (HOLD, (1, 100, 1)), (CHARGE, (1, 60, 1))])
def test_settings_changed_by_another_control_end_the_own_one_and_stay(rig, command, settings):
    rig.run(command, 300, 60)
    rig.server.settings = settings
    failure = rig.fails(command, 90)
    assert failure.reason == 'settings_changed' and not brief_device_failure(failure)
    rig.driver.release({})
    assert rig.server.settings == settings and rig.driver.limits_held is False
    # Taken over again, the control starts from them, unless they keep the whole battery in reserve.
    if settings[1] == 100:
        assert rig.fails(HOLD).reason == 'own_settings_unknown'
        return
    rig.wait(HOLD)
    assert rig.server.settings == BLOCKED
    rig.driver.release({})
    assert rig.server.settings == settings


@pytest.mark.parametrize('command', [CHARGE, FREE, 'release'])
def test_settings_changed_just_before_a_command_are_not_overwritten(rig, command):
    rig.wait(HOLD)
    rig.run(HOLD, 120, 60)
    written = len(rig.server.writes)
    rig.server.settings = (1, 60, 1)
    if command == 'release':
        rig.driver.release({})
    else:
        assert rig.fails(command).reason == 'settings_changed'
    assert len(rig.server.writes) == written and rig.driver.limits_held is False


def test_a_charge_the_device_ends_by_itself_is_no_other_control(rig):
    rig.run(CHARGE, 300, 60)
    rig.server.settings, rig.server.soc = (1, 90, 0), 90
    assert rig.run(CHARGE, 300) == [] and rig.run(HOLD, 300) == [(5, BLOCKED)]


def test_settings_the_device_takes_one_after_the_other_are_no_other_control(rig):
    rig.run(HOLD, 5)
    rig.server.answers['POST', SETTINGS] = (200, {'backup_setting': 'on', 'backup_soc': '30', 'auto_charge': '0'})
    assert rig.run(HOLD, 100) == []
    rig.driver.release({})
    assert rig.server.settings == OWN and rig.driver.limits_held


def test_one_wrong_answer_is_no_other_control(rig):
    rig.run(HOLD, 300, 60)
    rig.server.answers['POST', SETTINGS] = [(200, {'backup_setting': 'off', 'backup_soc': '0', 'auto_charge': '0'})]
    assert rig.run(HOLD, 300) == [] and not rig.server.answers['POST', SETTINGS]


def test_a_block_that_is_sent_again_does_not_hide_that_the_battery_discharges(rig):
    rig.server.deaf = True
    rig.run(HOLD, 130)
    assert {rig.fails(HOLD).reason for _ in range(80)} == {'readback_mismatch'}
    assert len(rig.server.writes) == 2


def test_a_short_discharge_during_a_block_is_no_failure(rig):
    for watts, seconds in ((-800, 60), (0, 300), (-800, 60)):
        rig.server.fixed = watts
        assert len(rig.run(HOLD, seconds)) <= 1


@pytest.mark.parametrize('seed', range(40))
def test_whatever_happens_the_battery_can_discharge_after_the_release(rig, seed):
    server, chance = rig.server, Random(seed)
    commands = [FREE, HOLD, CHARGE, replace(CHARGE, max_soc=80), BatteryCommand('limits', POWER, 1000), 'release',
                'restart']
    server.late = chance.choice([0, 8, 60, 300])
    for _ in range(80):
        server.answers.clear()
        if chance.random() < .3:
            key, answers = chance.choice([
                (('PUT', SETTINGS), ['done', 'lost', REFUSED, (503, {})]), (('POST', SETTINGS), ['lost', (200, {})]),
                (HOME, ['lost', (200, {'statistics': dict.fromkeys(POWERS, '0'), 'direction': {}})]),
                (LOGIN, ['lost'])])
            server.answers[key] = [chance.choice(answers)]
        rig.advance(chance.choice([5, 5, 30, 130, 700, 1900]))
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
        assert server.settings == OWN or rig.driver.limits_held
    server.answers.clear()
    rig.driver.release({})
    assert server.settings == OWN and server.battery == -800
    for _ in range(10):
        rig.advance(60)
        rig.driver.read({}, NOW)
    assert rig.driver.limits_held is False and server.settings == OWN


def test_a_device_that_ignores_its_settings_is_reported(rig):
    rig.server.deaf = True
    failure = rig.fails(HOLD, 300)
    assert failure.reason == 'readback_mismatch'
    # Or it takes them, but the battery goes on discharging.
    rig.restart()
    rig.server.deaf, rig.server.fixed = False, -800
    failure = rig.fails(HOLD, 300)
    assert failure.reason == 'readback_mismatch'


@pytest.mark.parametrize('version', ['10.05.7429', '10.05.6012', 'R2155', None])
def test_an_older_device_software_is_only_read(rig, version):
    rig.server.version = version
    failure = rig.fails(HOLD)
    assert failure.reason == 'firmware_too_old' and rig.server.writes == []
    assert rig.driver.read({}, NOW).soc == 50.5
    # After an update control may start.
    rig.server.version = '10.05.8001'
    assert [settings for _, settings in rig.run(HOLD, 10)] == [BLOCKED]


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
