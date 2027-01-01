"""Household appliances: which run EOS may plan, and when the assigned device is switched."""
from datetime import datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.control.appliances import IDLE_S, Appliances, follow_window, occurrence, validate
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError

ZONE = ZoneInfo('Europe/Berlin')
NOW = datetime(2026, 11, 9, 9, tzinfo=timezone.utc)  # 10:00 in Berlin
SWITCH, BUTTON, POWER = 'switch.dishwasher', 'button.dishwasher_start', 'sensor.dishwasher_power'
DISHWASHER = {'name': 'Geschirrspüler', 'kind': 'dishwasher', 'entity': SWITCH, 'energy_wh': 1200, 'duration_min': 120,
              'window_start': '08:00', 'window_end': '18:00', 'auto': True}
# A run at a fixed time of day, with nothing to switch.
SAUNA = {'name': 'Sauna', 'kind': 'other', 'entity': '', 'energy_wh': 3000, 'duration_min': 30,
         'window_start': '18:00', 'window_end': '18:30', 'auto': False}
EVENING = datetime(2026, 11, 9, 17, tzinfo=timezone.utc)  # 18:00 in Berlin


def hours(value):
    return timedelta(hours=value)


class Home:
    """The devices behind the assigned entities and every command they got."""

    def __init__(self, power=None):
        self.states, self.commands, self.power, self.reported = {SWITCH: 'off'}, [], power, None
        self.now = NOW
        self.error = None
        self.deaf = False

    def state(self, entity):
        if entity == POWER:
            return {'state': str(self.power), 'attributes': {'unit_of_measurement': 'W'}, 'last_reported': self.reported}
        return {'state': self.states.get(entity, 'unknown'), 'attributes': {}}

    def execute(self, appliances):
        """What bridge/appliances.py does after every cycle and request."""
        for command in appliances.take_commands():
            button = command.entity == BUTTON
            self.commands.append((command.entity, 'press' if button else command.on))
            if not self.deaf:
                self.states[command.entity] = (self.now + timedelta(seconds=1)).isoformat() if button else 'on' if command.on else 'off'
            appliances.command_done(command, self.error)


def cycle(appliances, home, current, now):
    """One control cycle, the commands it sends and the cycle that reads their effect."""
    home.reported, home.now = now.isoformat(), now
    appliances.tick(home, current, now)
    home.execute(appliances)
    appliances.tick(home, current, now)


def begin(appliances, identity, home, now):
    home.now = now
    appliances.start(identity, home, now)
    home.execute(appliances)
    appliances.tick(home, None, now)


def plan(resource, start, stop, generated):
    """An EOS plan that runs one appliance between start and stop."""
    rows = [(generated - hours(.5), 'OFF'), (start, 'RUN'), (stop, 'OFF')]
    return {'id': 'plan-ohmrakel42@1', 'generated_at': generated.isoformat(), 'valid_until': (generated + hours(24)).isoformat(),
            'instructions': [{'id': f'{resource}@{index}', 'type': 'DDBCInstruction', 'resource_id': resource,
                              'execution_time': when.isoformat(), 'operation_mode_id': mode, 'operation_mode_factor': 1.0}
                             for index, (when, mode) in enumerate(rows)]}


@pytest.fixture
def directory(tmp_path):
    return tmp_path


def opened(directory):
    appliances = Appliances(directory, ZONE)
    appliances.load()
    return appliances


def configured(directory, *, scheduled=True, **values):
    appliances = opened(directory)
    identity = appliances.configure({**DISHWASHER, **values}, NOW)
    if scheduled and values.get('repeat') != 'daily':
        appliances.schedule(identity, NOW)
    return appliances, identity


def shown(appliances, now, current=None):
    return appliances.view(current, now)[0]


def run_id(appliances):
    return next(iter(appliances.devices()))


# Configuration -------------------------------------------------------------------------------
@pytest.mark.parametrize('values, reason, field', [
    ({'name': ' '}, 'invalid_appliance', 'name'),
    ({'kind': 'toaster'}, 'invalid_appliance', 'kind'),
    ({'repeat': 'weekly'}, 'invalid_appliance', 'repeat'),
    ({'entity': 'light.kitchen'}, 'invalid_entity', 'entity'),
    ({'entity': 'switch.A b'}, 'invalid_entity', 'entity'),
    ({'power_entity': 'switch.plug'}, 'invalid_entity', 'power_entity'),
    ({'entity': ''}, 'entity_required', 'entity'),
    ({'energy_wh': 0}, 'out_of_range', 'energy_wh'),
    ({'energy_wh': True}, 'out_of_range', 'energy_wh'),
    ({'duration_min': 20}, 'out_of_range', 'duration_min'),
    ({'window_end': '25:00'}, 'invalid_appliance', 'window_end'),
    ({'window_end': '09:00'}, 'window_too_short', 'window_start'),
    ({'auto': 1}, 'invalid_type', 'auto'),
    ({'code': 'x'}, 'unknown_fields', None),
])
def test_an_invalid_appliance_is_refused_with_field_and_reason(directory, values, reason, field):
    appliances = opened(directory)
    with pytest.raises(BackendError) as failure:
        appliances.configure({**DISHWASHER, **values}, NOW)
    assert failure.value.reason == reason
    assert field is None or field in failure.value.fields
    assert appliances.view(None, NOW) == [] and not (directory / 'appliances.json').exists()


def test_an_entity_controlled_elsewhere_cannot_be_assigned(directory):
    appliances, _ = configured(directory)
    appliances.reserved = {'switch.wallbox'}
    for entity in ('switch.wallbox', SWITCH):
        with pytest.raises(BackendError) as failure:
            appliances.configure({**DISHWASHER, 'entity': entity}, NOW)
        assert failure.value.reason == 'entity_in_use'


def test_names_become_unique_readable_ids(directory):
    appliances = opened(directory)
    names = [appliances.configure({**DISHWASHER, 'name': name, 'entity': '', 'auto': False}, NOW)
             for name in ('Geschirrspüler', 'Geschirrspüler', '洗濯機', '3. Pumpe')]
    assert names == ['geschirrspuler', 'geschirrspuler_2', 'dishwasher', 'dishwasher_2']


def test_only_a_limited_number_of_appliances_is_accepted(directory):
    appliances = opened(directory)
    for index in range(8):
        appliances.configure({**DISHWASHER, 'name': f'A{index}', 'entity': '', 'auto': False}, NOW)
    with pytest.raises(BackendError) as failure:
        appliances.configure({**DISHWASHER, 'entity': ''  , 'auto': False}, NOW)
    assert failure.value.reason == 'too_many_appliances'


# Windows -------------------------------------------------------------------------------------
@pytest.mark.parametrize('now, start, end', [
    ('2026-11-09T09:00', '2026-11-09T07:00', '2026-11-09T17:00'),
    ('2026-11-09T15:00', '2026-11-09T07:00', '2026-11-09T17:00'),  # exactly enough time left
    ('2026-11-09T15:01', '2026-11-10T07:00', '2026-11-10T17:00'),
])
def test_a_run_gets_the_next_window_in_which_it_still_fits(now, start, end):
    now, start, end = (datetime.fromisoformat(value + '+00:00') for value in (now, start, end))
    assert occurrence(validate(DISHWASHER), now, ZONE) == (start, end)


def test_a_window_over_midnight_covers_the_night_in_progress():
    config = validate({**DISHWASHER, 'window_start': '22:00', 'window_end': '06:00'})
    now = datetime(2026, 11, 9, 1, tzinfo=timezone.utc)
    assert occurrence(config, now, ZONE) == (datetime(2026, 11, 8, 21, tzinfo=timezone.utc), datetime(2026, 11, 9, 5, tzinfo=timezone.utc))


def test_a_window_keeps_its_local_times_when_the_clocks_change():
    config = validate({**DISHWASHER, 'window_start': '22:00', 'window_end': '06:00'})
    start, end = occurrence(config, datetime(2027, 3, 27, 12, tzinfo=timezone.utc), ZONE)
    assert (start.astimezone(ZONE).hour, end.astimezone(ZONE).hour, end - start) == (22, 6, hours(7))


# One value changed at a time: the window follows ----------------------------------------------
@pytest.mark.parametrize('window, duration, change, expected', [
    ('00:00-00:00', 120, {'window_end': '07:00'}, '07:15-07:00'),  # an open start stays open
    ('07:15-07:00', 120, {'window_end': '22:00'}, '22:15-22:00'),
    ('00:00-00:00', 120, {'window_end': '00:00'}, '00:00-00:00'),  # the end stays what it was
    ('18:00-18:30', 30, {'window_start': '20:00'}, '20:00-20:30'),  # a fixed time moves with its start
    ('18:00-18:30', 30, {'duration_min': 60}, '18:00-19:00'),  # and grows with its run time
    ('18:00-18:30', 30, {'window_end': '20:00'}, '18:00-20:00'),  # a new end only widens it
    ('18:00-18:30', 30, {'window_start': '23:45'}, '23:45-00:15'),  # over midnight
    ('18:00-19:00', 60, {'window_end': '18:30'}, '17:30-18:30'),  # no room: the start gives way
    ('00:00-01:00', 60, {'window_end': '00:30'}, '23:30-00:30'),
    ('08:00-18:00', 120, {'window_start': '17:00'}, '17:00-19:00'),  # no room: the end gives way
    ('08:00-18:00', 120, {'window_end': '09:00'}, '07:00-09:00'),
    ('08:00-18:00', 120, {'window_start': '09:00'}, '09:00-18:00'),
    ('08:00-10:30', 120, {'duration_min': 180}, '08:00-11:00'),
    ('08:00-18:00', 120, {'duration_min': 240}, '08:00-18:00'),
    # One bound set onto the other never means the whole day.
    ('08:00-18:00', 120, {'window_start': '18:00'}, '18:00-20:00'),
    ('22:00-06:00', 120, {'window_start': '06:00'}, '06:00-08:00'),  # swapping the bounds, start first
    ('06:00-08:00', 120, {'window_end': '22:00'}, '06:00-22:00'),
    ('22:00-06:00', 120, {'window_end': '22:00'}, '14:00-22:00'),  # and end first: the length stays
    ('14:00-22:00', 120, {'window_start': '06:00'}, '06:00-22:00'),
    ('07:15-07:00', 120, {'window_start': '07:00'}, '07:00-09:00'),  # also from almost the whole day
    ('00:00-00:00', 120, {'window_start': '00:00'}, '00:00-00:00'),  # the whole day stays what it was
    # Only a start on the whole day: "not before", with room to choose from.
    ('00:00-00:00', 120, {'window_start': '22:00'}, '22:00-06:00'),
    ('22:00-06:00', 120, {'window_start': '20:00'}, '20:00-06:00'),  # and no fixed time after that either
    ('00:00-00:00', 600, {'window_start': '22:00'}, '22:00-08:15'),  # a long run keeps a choice too
    ('06:00-06:00', 120, {'window_start': '22:00'}, '22:00-06:00'),  # any equal bounds are the whole day
    ('18:15-18:00', 120, {'window_start': '20:00'}, '20:00-18:00'),  # an open start is not the whole day
])
def test_one_changed_value_takes_the_window_along(window, duration, change, expected):
    start, end = window.split('-')
    config = validate({**DISHWASHER, 'window_start': start, 'window_end': end, 'duration_min': duration})
    values = follow_window(config, change)
    result = validate({**config, **values})  # the completed change is a valid appliance
    assert f"{result['window_start']}-{result['window_end']}" == expected
    assert {key: values[key] for key in change} == change


@pytest.mark.parametrize('change', [
    {'window_start': '20:00', 'window_end': '20:15'},  # both ends given: nothing to guess
    {'window_start': '25:00'}, {'window_start': None}, {'window_end': '7:00'},
    {'duration_min': 20}, {'duration_min': 0}, {'duration_min': True}, {'duration_min': '60'},
    {'energy_wh': 1}, {'auto': False},
])
def test_a_change_the_window_cannot_follow_stays_as_it_is(change):
    config = validate({**DISHWASHER, 'window_start': '18:00', 'window_end': '18:30', 'duration_min': 30})
    assert follow_window(config, change) == change


def test_a_start_set_on_the_whole_day_is_waited_for():
    config = validate({**DISHWASHER, 'window_start': '00:00', 'window_end': '00:00'})
    config = validate({**config, **follow_window(config, {'window_start': '22:00'})})
    tonight = (datetime(2026, 11, 9, 21, tzinfo=timezone.utc), datetime(2026, 11, 10, 5, tzinfo=timezone.utc))
    assert occurrence(config, NOW, ZONE) == tonight  # at 10:00: not at once
    assert occurrence(config, NOW + hours(13), ZONE) == tonight  # at 23:00: still this night


# What EOS plans ------------------------------------------------------------------------------
def test_eos_only_plans_appliances_with_a_requested_run(directory):
    appliances, identity = configured(directory, scheduled=False)
    assert appliances.devices() == {} and shown(appliances, NOW)['state'] == 'off'
    appliances.schedule(identity, NOW)
    (name, device), = appliances.devices().items()
    assert name == device['device_id'] and name.startswith('geschirrspuler_')
    assert device['deadline_datetime'] == '2026-11-09T17:00:00+00:00'
    # 1200 Wh over two hours in quarter hours
    assert device['load_profile_power_w'] == [600.0] * 8 and device['load_profile_interval_seconds'] == 900
    assert shown(appliances, NOW)['state'] == 'waiting'
    appliances.cancel(identity, NOW)
    assert appliances.devices() == {}


def test_the_planned_run_is_shown_and_started_at_its_time(directory):
    appliances, _ = configured(directory)
    home, resource = Home(), run_id(appliances)
    start = NOW + hours(2)
    current = plan(resource, start, start + hours(2), NOW)
    cycle(appliances, home, current, NOW)
    row = shown(appliances, NOW, current)
    assert (row['state'], row['start'], row['end']) == ('planned', start.isoformat(), (start + hours(2)).isoformat())
    runs = [(item['start'], item['end'], item['kind']) for item in row['mode_timeline'] if item['mode'] == 'RUN']
    assert runs == [(start.timestamp() * 1000, (start + hours(2)).timestamp() * 1000, 'plan')]
    assert home.commands == []
    current = plan(resource, start, start + hours(2), start - hours(.5))
    cycle(appliances, home, current, start)
    assert home.commands == [(SWITCH, True)] and shown(appliances, start, current)['state'] == 'running'
    assert appliances.started() == {resource: start}


@pytest.mark.parametrize('age, resource, auto', [(1.1, None, True), (0, 'geschirrspuler_20261108090000', True), (0, None, False)])
def test_nothing_starts_from_a_stale_plan_an_old_run_or_without_permission(directory, age, resource, auto):
    appliances, _ = configured(directory, auto=auto)
    home = Home()
    current = plan(resource or run_id(appliances), NOW - hours(.1), NOW + hours(2), NOW - hours(age))
    cycle(appliances, home, current, NOW)
    assert home.commands == [] and appliances.started() == {}


def test_without_permission_the_user_is_told_and_reports_the_start(directory):
    appliances, identity = configured(directory, entity='', auto=False)
    home, current = Home(), plan(run_id(appliances), NOW - hours(.1), NOW + hours(2), NOW)
    assert shown(appliances, NOW, current)['state'] == 'due'
    begin(appliances, identity, home, NOW)
    assert home.commands == [] and shown(appliances, NOW)['state'] == 'running'
    cycle(appliances, home, None, NOW + hours(2))
    assert shown(appliances, NOW + hours(2))['state'] == 'off'


def test_a_second_run_on_the_same_day_is_a_new_device_for_eos(directory):
    appliances, identity = configured(directory)
    home, first = Home(), run_id(appliances)
    begin(appliances, identity, home, NOW)
    cycle(appliances, home, None, NOW + hours(2))
    appliances.schedule(identity, NOW + hours(2))
    assert run_id(appliances) != first
    # The old plan still says RUN for the finished run; it must not start the new one.
    cycle(appliances, home, plan(first, NOW, NOW + hours(4), NOW + hours(1.9)), NOW + hours(2))
    assert home.commands == [(SWITCH, True), (SWITCH, False)]


def test_a_missed_window_is_shown_and_nothing_starts_late(directory):
    appliances, _ = configured(directory)
    home, late = Home(), NOW + hours(6.1)
    cycle(appliances, home, plan(run_id(appliances), NOW, NOW + hours(8), late), late)
    assert home.commands == [] and shown(appliances, late)['state'] == 'missed' and appliances.devices() == {}


def test_a_run_planned_for_the_last_moment_that_fits_still_starts(directory):
    appliances, _ = configured(directory)
    home, start = Home(), NOW + hours(6)
    current = plan(run_id(appliances), start, start + hours(2), start - hours(.1))
    cycle(appliances, home, current, start + timedelta(seconds=4))
    assert home.commands == [(SWITCH, True)]


def test_an_extra_run_by_hand_does_not_replace_the_next_daily_run(directory):
    appliances, identity = configured(directory, repeat='daily')
    home, evening = Home(), NOW + hours(10)
    cycle(appliances, home, None, evening)
    (planned,) = appliances.devices().values()
    begin(appliances, identity, home, evening)
    cycle(appliances, home, None, evening + hours(2))
    cycle(appliances, home, None, evening + hours(2))
    (device,) = appliances.devices().values()
    assert device['earliest_start_datetime'] == planned['earliest_start_datetime'] == '2026-11-10T07:00:00+00:00'


def test_a_requested_run_without_a_plan_is_unknown_not_off(directory):
    appliances, _ = configured(directory)
    future = [item['mode'] for item in shown(appliances, NOW)['mode_timeline'] if item['kind'] == 'plan']
    assert future == [None]


def test_a_daily_appliance_runs_once_per_window(directory):
    appliances, identity = configured(directory, repeat='daily')
    home = Home()
    cycle(appliances, home, None, NOW)
    today = run_id(appliances)
    begin(appliances, identity, home, NOW)
    for step in (2, 2.1):
        cycle(appliances, home, None, NOW + hours(step))
    tomorrow = appliances.devices()
    assert today not in tomorrow
    assert next(iter(tomorrow.values()))['earliest_start_datetime'] == '2026-11-10T07:00:00+00:00'


# A fixed time without anything to switch -----------------------------------------------------
def test_a_run_at_a_fixed_time_without_a_switch_starts_then_and_ends_after_its_run_time(directory):
    appliances, _ = configured(directory, **SAUNA)
    home, resource = Home(), run_id(appliances)
    early = EVENING - timedelta(seconds=1)
    cycle(appliances, home, None, early)
    assert shown(appliances, early)['state'] == 'waiting' and appliances.started() == {}
    at = EVENING + timedelta(seconds=4)
    cycle(appliances, home, None, at)
    assert shown(appliances, at)['state'] == 'running' and appliances.started() == {resource: at}
    assert home.commands == []
    over = at + hours(.5)
    cycle(appliances, home, None, over)
    assert shown(appliances, over)['state'] == 'off' and appliances.devices() == {}


@pytest.mark.parametrize('seconds, state', [(300, 'running'), (301, 'missed')])
def test_a_fixed_time_that_passed_too_long_ago_is_missed(directory, seconds, state):
    appliances, _ = configured(directory, **SAUNA)
    at = EVENING + timedelta(seconds=seconds)
    cycle(appliances, Home(), None, at)
    assert shown(appliances, at)['state'] == state


def test_a_daily_fixed_time_without_a_switch_runs_once_a_day(directory):
    appliances, _ = configured(directory, **SAUNA, repeat='daily')
    home = Home()
    cycle(appliances, home, None, NOW)
    today = run_id(appliances)
    cycle(appliances, home, None, EVENING)
    assert appliances.started() == {today: EVENING}
    cycle(appliances, home, None, EVENING + hours(.5))
    cycle(appliances, home, None, EVENING + hours(.6))
    (tomorrow,) = appliances.devices().values()
    assert tomorrow['earliest_start_datetime'] == '2026-11-10T17:00:00+00:00'


def test_a_start_set_on_the_whole_day_starts_no_appliance_by_itself(directory):
    values = {**SAUNA, 'duration_min': 120, 'window_start': '00:00', 'window_end': '00:00'}
    appliances, identity = configured(directory, **values)
    config = appliances.row(identity)['config']
    appliances.configure({**config, **follow_window(config, {'window_start': '22:00'})}, NOW)
    at = datetime(2026, 11, 9, 21, 0, 5, tzinfo=timezone.utc)  # 22:00:05 in Berlin
    cycle(appliances, Home(), None, at)
    assert shown(appliances, at)['state'] == 'waiting' and appliances.started() == {}


@pytest.mark.parametrize('values', [
    {'entity': SWITCH},  # something is assigned: the plan or the user starts it
    {'window_end': '19:00'},  # there is time to choose from
])
def test_other_runs_without_a_start_still_wait(directory, values):
    appliances, _ = configured(directory, **{**SAUNA, **values})
    home = Home()
    cycle(appliances, home, None, EVENING)
    assert shown(appliances, EVENING)['state'] == 'waiting' and appliances.started() == {} and home.commands == []


def test_a_run_eos_had_to_plan_before_its_window_is_shown_and_started_at_the_window(directory):
    appliances, _ = configured(directory, window_start='18:10', window_end='18:40', duration_min=30)
    home, resource = Home(), run_id(appliances)
    current = plan(resource, EVENING, EVENING + hours(.5), EVENING - hours(.1))  # EOS can only say 18:00
    earliest = EVENING + timedelta(minutes=10)
    row = shown(appliances, EVENING, current)
    assert (row['state'], row['start'], row['end']) == ('planned', earliest.isoformat(), (earliest + hours(.5)).isoformat())
    cycle(appliances, home, current, EVENING)
    assert home.commands == []
    cycle(appliances, home, current, earliest)
    assert home.commands == [(SWITCH, True)]


def test_the_time_of_an_externally_planned_appliance_starts_nothing(directory):
    appliances, _ = configured(directory, scheduled=False, **SAUNA, plan_resource='sauna')
    appliances.external = True
    current = plan('sauna', EVENING, EVENING + hours(.5), EVENING - hours(.1))
    cycle(appliances, Home(), current, EVENING)
    assert shown(appliances, EVENING, current)['state'] == 'due' and appliances.started() == {}


# Runs in progress ----------------------------------------------------------------------------
def test_a_run_survives_a_restart_and_is_not_started_twice(directory):
    appliances, identity = configured(directory)
    home = Home()
    begin(appliances, identity, home, NOW)
    again = opened(directory)
    cycle(again, home, plan(run_id(again), NOW, NOW + hours(2), NOW), NOW + hours(.5))
    assert home.commands == [(SWITCH, True)] and shown(again, NOW + hours(.5))['state'] == 'running'
    cycle(again, home, None, NOW + hours(2))
    assert home.commands[-1] == (SWITCH, False)


def test_measured_power_keeps_the_device_on_until_it_is_really_done(directory):
    appliances, identity = configured(directory, power_entity=POWER)
    home = Home(power=1800)
    begin(appliances, identity, home, NOW)
    home.power = 0  # a pause before the set time is over never ends the run
    cycle(appliances, home, None, NOW + hours(1))
    cycle(appliances, home, None, NOW + hours(1.5))
    home.power = 300
    cycle(appliances, home, None, NOW + hours(2.5))
    assert home.states[SWITCH] == 'on'
    home.power = 1
    cycle(appliances, home, None, NOW + hours(2.6))
    assert home.states[SWITCH] == 'on'
    cycle(appliances, home, None, NOW + hours(2.7))
    assert home.states[SWITCH] == 'off'


def test_a_lost_power_sensor_ends_the_run_at_twice_its_time(directory):
    appliances, identity = configured(directory, power_entity=POWER)
    home = Home(power='unavailable')
    begin(appliances, identity, home, NOW)
    cycle(appliances, home, None, NOW + hours(3.9))
    assert home.states[SWITCH] == 'on'
    cycle(appliances, home, None, NOW + hours(4))
    assert home.states[SWITCH] == 'off'


@pytest.mark.parametrize('power', [0, 40])
def test_old_power_values_and_standby_power_do_not_decide(directory, power):
    """A frozen low value must not cut the power, standby power must not keep it on for ever."""
    appliances, identity = configured(directory, power_entity=POWER)
    home = Home(power=power)
    begin(appliances, identity, home, NOW)
    home.reported = NOW.isoformat()
    for step in (2, 2.5, 3.9):
        if power:
            home.reported = (NOW + hours(step)).isoformat()
        appliances.tick(home, None, NOW + hours(step))
    home.execute(appliances)
    assert home.states[SWITCH] == 'on'
    appliances.tick(home, None, NOW + hours(4))
    home.execute(appliances)
    assert home.states[SWITCH] == 'off'


@pytest.mark.parametrize('after, states', [
    (timedelta(seconds=1), 'off'),  # reported while the cycle ran: it counts
    (hours(1), 'on'),  # ahead of the clock: never a basis
])
def test_a_power_value_reported_after_the_cycle_began_counts_unless_it_is_from_the_future(directory, after, states):
    appliances, identity = configured(directory, power_entity=POWER)
    home = Home(power=0)
    begin(appliances, identity, home, NOW)
    for at in (NOW + hours(2), NOW + hours(2) + timedelta(seconds=IDLE_S)):
        home.reported = (at + after).isoformat()
        appliances.current_time = lambda at=at: at + timedelta(seconds=2)  # when the value is read
        appliances.tick(home, None, at)
    home.execute(appliances)
    assert home.states[SWITCH] == states


def test_switching_off_by_hand_ends_the_run_without_switching_on_again(directory):
    appliances, identity = configured(directory)
    home = Home()
    begin(appliances, identity, home, NOW)
    cycle(appliances, home, None, NOW + hours(.1))
    home.states[SWITCH] = 'off'
    cycle(appliances, home, None, NOW + hours(.2))
    cycle(appliances, home, None, NOW + hours(.25))
    assert home.commands == [(SWITCH, True)] and shown(appliances, NOW + hours(.25))['state'] == 'off'


def test_a_switch_is_repeated_until_it_reports_on_and_only_then_counts_as_running(directory):
    appliances, _ = configured(directory)
    home, resource = Home(), run_id(appliances)
    home.deaf, home.error = True, TimeoutError()
    current = plan(resource, NOW, NOW + hours(2), NOW)
    cycle(appliances, home, current, NOW)
    row = shown(appliances, NOW, current)
    assert (row['state'], row['error']) == ('starting', True) and appliances.started() == {}
    home.deaf, home.error = False, None
    cycle(appliances, home, current, NOW + timedelta(seconds=10))
    assert len(home.commands) == 1
    later = NOW + timedelta(seconds=40)
    cycle(appliances, home, current, later)
    # The run time counts from the moment the device really switched on.
    assert shown(appliances, later, current)['error'] is False and appliances.started() == {resource: later}


def test_a_command_without_answer_that_still_arrived_is_supervised(directory):
    """The call timed out, but the plug is on: it must be switched off after the run."""
    appliances, identity = configured(directory)
    home = Home()
    home.error = TimeoutError()
    begin(appliances, identity, home, NOW)
    assert shown(appliances, NOW)['state'] == 'running'
    home.error = None
    cycle(appliances, home, None, NOW + hours(2))
    assert home.states[SWITCH] == 'off' and shown(appliances, NOW + hours(2))['state'] == 'off'


def test_a_switch_that_reacts_after_giving_up_is_still_supervised(directory):
    appliances, _ = configured(directory)
    home = Home()
    home.deaf = True
    current = plan(run_id(appliances), NOW, NOW + hours(2), NOW)
    for minute in range(7):
        cycle(appliances, home, current, NOW + timedelta(minutes=minute))
    row = shown(appliances, NOW + timedelta(minutes=7), current)
    assert (row['state'], row['error']) == ('failed', True) and appliances.started() == {}
    home.deaf, home.states[SWITCH] = False, 'on'
    cycle(appliances, home, None, NOW + hours(1))
    assert shown(appliances, NOW + hours(1))['state'] == 'running'
    cycle(appliances, home, None, NOW + hours(2.9))
    assert home.states[SWITCH] == 'on'
    cycle(appliances, home, None, NOW + hours(3))
    assert home.states[SWITCH] == 'off'


@pytest.mark.parametrize('withdraw', ['finish', 'master'])
def test_a_withdrawn_start_that_still_arrives_is_switched_off(directory, withdraw):
    """The switch reports "off" while its "on" command is still under way."""
    appliances, identity = configured(directory)
    home = Home()
    appliances.start(identity, home, NOW)
    (late,) = appliances.take_commands()
    if withdraw == 'finish':
        appliances.finish(identity, home, NOW)
    else:
        appliances.stop_automatic()
    appliances.tick(home, None, NOW + timedelta(seconds=1))
    assert shown(appliances, NOW)['state'] == 'stopping'
    home.states[SWITCH] = 'on'
    appliances.command_done(late, None)
    for second in (2, 40, 70):
        cycle(appliances, home, None, NOW + timedelta(seconds=second))
    assert home.states[SWITCH] == 'off' and shown(appliances, NOW)['state'] == 'off'
    # An unconfirmed start is no run to show.
    assert all(item['mode'] != 'RUN' for item in shown(appliances, NOW)['mode_timeline'])


def test_a_start_is_only_repeated_while_eos_still_plans_it_and_the_grid_is_there(directory):
    appliances, _ = configured(directory)
    home = Home()
    current = plan(run_id(appliances), NOW, NOW + hours(2), NOW)
    appliances.paused = True
    cycle(appliances, home, current, NOW)
    assert home.commands == []
    appliances.paused, home.deaf = False, True
    cycle(appliances, home, current, NOW)
    for minute, order, paused, unavailable in ((1, None, False, False), (2, current, True, False), (3, current, False, True)):
        appliances.paused = paused
        home.states[SWITCH] = 'unavailable' if unavailable else 'off'
        cycle(appliances, home, order, NOW + timedelta(minutes=minute))
    assert home.commands == [(SWITCH, True)]
    home.states[SWITCH] = 'off'
    cycle(appliances, home, current, NOW + timedelta(minutes=4))
    assert home.commands == [(SWITCH, True)] * 2


def test_an_entity_assigned_elsewhere_during_a_run_is_not_switched_anymore(directory):
    appliances, identity = configured(directory)
    home = Home()
    begin(appliances, identity, home, NOW)
    appliances.reserved = {SWITCH}
    cycle(appliances, home, None, NOW + hours(2))
    row = shown(appliances, NOW + hours(2))
    assert home.commands == [(SWITCH, True)] and (row['state'], row['error']) == ('stopping', True)


def test_a_late_error_of_a_running_device_is_no_problem(directory):
    appliances, identity = configured(directory)
    home = Home()
    appliances.start(identity, home, NOW)
    (command,) = appliances.take_commands()
    home.states[SWITCH] = 'on'
    appliances.tick(home, None, NOW)
    appliances.command_done(command, TimeoutError())
    assert shown(appliances, NOW)['error'] is False


def test_a_button_that_did_not_register_the_press_is_not_running(directory):
    """Home Assistant answers without an error when the button became unavailable just before."""
    appliances, identity = configured(directory, entity=BUTTON)
    home = Home()
    home.deaf = True
    begin(appliances, identity, home, NOW)
    assert appliances.started() == {}
    cycle(appliances, home, None, NOW + timedelta(minutes=2))
    row = shown(appliances, NOW + timedelta(minutes=2))
    assert (row['state'], row['error']) == ('failed', True) and len(home.commands) == 1


def test_changing_from_daily_to_request_plans_nothing(directory):
    appliances, identity = configured(directory, repeat='daily')
    cycle(appliances, Home(), None, NOW)
    assert appliances.devices()
    appliances.configure({**DISHWASHER, 'id': identity, 'repeat': 'request'}, NOW)
    assert appliances.devices() == {}


def test_a_planned_time_that_passed_without_a_start_is_no_history(directory):
    appliances, _ = configured(directory, auto=False)
    later = NOW + hours(.5)
    row = shown(appliances, later, plan(run_id(appliances), NOW, NOW + hours(2), NOW))
    assert row['state'] == 'due'
    assert [item['mode'] for item in row['mode_timeline'] if item['kind'] == 'history'] == ['OFF']


def test_removed_runs_stay_known_because_eos_may_bring_them_back(directory):
    appliances, _ = configured(directory)
    name = run_id(appliances)
    appliances.publish({name}, NOW)
    appliances.publish(set(), NOW + timedelta(days=80))
    assert opened(directory).published == [name]
    appliances.publish(set(), NOW + timedelta(days=100))
    assert appliances.published == []


@pytest.mark.parametrize('entity', [SWITCH, BUTTON])
def test_nothing_is_started_through_an_unavailable_entity(directory, entity):
    appliances, identity = configured(directory, entity=entity)
    home = Home()
    home.states[entity] = 'unavailable'
    current = plan(run_id(appliances), NOW, NOW + hours(2), NOW)
    cycle(appliances, home, current, NOW)
    assert home.commands == [] and shown(appliances, NOW, current)['error'] is True and appliances.started() == {}
    with pytest.raises(BackendError) as failure:
        appliances.start(identity, home, NOW)
    assert failure.value.reason == 'entity_unavailable'
    home.states[entity] = 'off'
    cycle(appliances, home, current, NOW + timedelta(minutes=1))
    assert shown(appliances, NOW, current)['state'] == 'running'


def test_an_unconfirmed_button_press_is_never_repeated_on_its_own(directory):
    appliances, identity = configured(directory, entity=BUTTON)
    home, resource = Home(), run_id(appliances)
    home.error = TimeoutError()
    current = plan(resource, NOW, NOW + hours(2), NOW)
    for minute in range(3):
        cycle(appliances, home, current, NOW + timedelta(minutes=minute))
    assert home.commands == [(BUTTON, 'press')] and shown(appliances, NOW, current)['state'] == 'failed'
    home.error = None
    begin(appliances, identity, home, NOW + timedelta(minutes=5))
    assert shown(appliances, NOW + timedelta(minutes=5))['state'] == 'running'


@pytest.mark.parametrize('repeat', ['request', 'daily'])
def test_editing_after_an_unconfirmed_press_does_not_press_again(directory, repeat):
    appliances, identity = configured(directory, entity=BUTTON, repeat=repeat)
    home = Home()
    cycle(appliances, home, None, NOW)
    home.error = TimeoutError()
    begin(appliances, identity, home, NOW)
    appliances.configure({**DISHWASHER, 'id': identity, 'entity': BUTTON, 'repeat': repeat, 'name': 'Other'}, NOW)
    cycle(appliances, home, None, NOW)
    today = [name for name, device in appliances.devices().items() if device['deadline_datetime'].startswith('2026-11-09')]
    assert today == [] and len(home.commands) == 1


def test_a_press_interrupted_by_a_restart_is_not_repeated(directory):
    appliances, identity = configured(directory, entity=BUTTON)
    appliances.start(identity, Home(), NOW)
    again = opened(directory)
    home = Home()
    cycle(again, home, plan(run_id(again), NOW, NOW + hours(2), NOW), NOW)
    assert home.commands == [] and shown(again, NOW)['state'] == 'failed'


def test_a_run_only_ends_once_the_device_reports_off(directory):
    appliances, identity = configured(directory)
    home = Home()
    begin(appliances, identity, home, NOW)
    home.deaf = True
    for second in (0, 5, 40):
        cycle(appliances, home, None, NOW + hours(2) + timedelta(seconds=second))
    # One command at once, the next after a pause; the run stays visible.
    assert home.commands[1:] == [(SWITCH, False)] * 2
    assert shown(appliances, NOW + hours(2.1))['state'] == 'stopping' and appliances.started()
    cycle(appliances, home, None, NOW + hours(2.1))
    assert shown(appliances, NOW + hours(2.1))['error'] is True
    appliances.remove(identity)
    assert appliances.devices() == {}


def test_a_failure_of_one_appliance_neither_stops_nor_repeats_the_others(directory):
    appliances, _ = configured(directory)
    other = appliances.configure({**DISHWASHER, 'name': 'Pumpe', 'entity': BUTTON}, NOW)
    appliances.schedule(other, NOW)
    first, second = appliances.devices()
    current = plan(first, NOW, NOW + hours(2), NOW)
    current['instructions'] += plan(second, NOW, NOW + hours(2), NOW)['instructions']
    home, save = Home(), appliances.save
    # The start of the first appliance cannot be stored once.
    failures = iter([OSError()])
    appliances.save = lambda: (_ for _ in ()).throw(failure) if (failure := next(failures, None)) else save()
    for second_of_day in (0, 5, 10):
        cycle(appliances, home, current, NOW + timedelta(seconds=second_of_day))
    assert sorted(home.commands) == sorted([(BUTTON, 'press'), (SWITCH, True)])


def test_a_running_appliance_cannot_be_changed_or_removed(directory):
    appliances, identity = configured(directory)
    begin(appliances, identity, Home(), NOW)
    for action in (lambda: appliances.remove(identity), lambda: appliances.cancel(identity, NOW),
                   lambda: appliances.configure({**DISHWASHER, 'id': identity}, NOW)):
        with pytest.raises(BackendError) as failure:
            action()
        assert failure.value.reason == 'appliance_running'


def test_switching_off_all_control_ends_automatic_starts_but_not_a_run(directory):
    appliances, identity = configured(directory)
    home = Home()
    begin(appliances, identity, home, NOW)
    appliances.stop_automatic()
    cycle(appliances, home, None, NOW + hours(1))
    row = shown(appliances, NOW + hours(1))
    assert row['auto'] is False and row['state'] == 'running' and home.states[SWITCH] == 'on'


def test_the_permission_of_one_appliance_changes_without_planning_its_run_anew(directory):
    appliances, identity = configured(directory)
    resource = run_id(appliances)
    appliances.allow_automatic(identity, False)
    assert run_id(appliances) == resource and opened(directory).view(None, NOW)[0]['auto'] is False
    appliances.allow_automatic(identity, True)
    assert run_id(appliances) == resource and opened(directory).view(None, NOW)[0]['auto'] is True


@pytest.mark.parametrize('values, enabled, reason', [({'entity': '', 'auto': False}, True, 'entity_required'),
                                                     ({}, 'yes', 'invalid_type')])
def test_a_permission_that_cannot_apply_is_refused(directory, values, enabled, reason):
    appliances, identity = configured(directory, **values)
    with pytest.raises(BackendError) as error:
        appliances.allow_automatic(identity, enabled)
    assert error.value.reason == reason


@pytest.mark.parametrize('automatic', [True, False])
def test_withdrawing_the_permission_takes_back_only_an_unconfirmed_automatic_start(directory, automatic):
    appliances, identity = configured(directory)
    home = Home()
    if automatic:
        appliances.tick(home, plan(run_id(appliances), NOW, NOW + hours(2), NOW), NOW)
    else:
        appliances.start(identity, home, NOW)
    appliances.take_commands()
    appliances.allow_automatic(identity, False)
    assert shown(appliances, NOW)['state'] == ('stopping' if automatic else 'starting')


def test_switching_off_all_control_withdraws_an_unconfirmed_start_even_if_it_cannot_be_stored(directory):
    appliances, identity = configured(directory)
    home = Home()
    home.deaf = True
    cycle(appliances, home, plan(run_id(appliances), NOW, NOW + hours(2), NOW), NOW)
    appliances.save = lambda: (_ for _ in ()).throw(OSError())
    with pytest.raises(OSError):
        appliances.stop_automatic()
    del appliances.save
    home.deaf = False
    for second in (1, 40, 70):
        cycle(appliances, home, None, NOW + timedelta(seconds=second))
    assert home.commands[0] == (SWITCH, True) and (SWITCH, True) not in home.commands[1:]
    assert home.states[SWITCH] == 'off' and opened(directory).rows[0]['config']['auto'] is False
    row = shown(appliances, NOW + timedelta(minutes=2))
    assert (row['state'], row['auto']) == ('off', False)


def test_a_device_is_switched_off_even_if_nothing_can_be_stored(directory):
    appliances, identity = configured(directory)
    home = Home()
    begin(appliances, identity, home, NOW)
    appliances.save = lambda: (_ for _ in ()).throw(OSError())
    cycle(appliances, home, None, NOW + hours(2))
    assert home.states[SWITCH] == 'off' and shown(appliances, NOW + hours(2))['error'] is True
    del appliances.save
    cycle(appliances, home, None, NOW + hours(2.1))
    assert opened(directory).devices() == {}


def test_a_start_confirmed_after_a_restart_counts_from_its_command(directory):
    """Home Assistant was away for hours: the device must not run its full time once more."""
    appliances, identity = configured(directory)
    home = Home()
    appliances.start(identity, home, NOW)
    home.states[SWITCH] = 'on'
    again = opened(directory)
    cycle(again, home, None, NOW + hours(5))
    cycle(again, home, None, NOW + hours(5))
    assert home.states[SWITCH] == 'off'


def test_switching_on_by_hand_after_a_failed_start_and_a_restart_gets_the_full_time(directory):
    appliances, _ = configured(directory)
    home = Home()
    home.deaf = True
    current = plan(run_id(appliances), NOW, NOW + hours(2), NOW)
    for minute in (0, 6):
        cycle(appliances, home, current, NOW + timedelta(minutes=minute))
    again = opened(directory)
    cycle(again, home, None, NOW + hours(1))
    home.deaf, home.states[SWITCH] = False, 'on'
    for step in (3, 4.9):
        cycle(again, home, None, NOW + hours(step))
        assert home.states[SWITCH] == 'on'
    cycle(again, home, None, NOW + hours(5))
    assert home.states[SWITCH] == 'off'


def test_a_run_in_progress_is_shown_without_any_plan(directory):
    appliances, identity = configured(directory)
    begin(appliances, identity, Home(), NOW)
    later = NOW + hours(1)
    future = [(item['mode'], item['end'] - item['start']) for item in shown(appliances, later)['mode_timeline'] if item['kind'] == 'plan']
    assert future == [('RUN', 3600000), ('OFF', 23 * 3600000)]


# Stored data ---------------------------------------------------------------------------------
@pytest.mark.parametrize('damage', ['{', '{}', '{"appliances": [{"config": {"name": "x"}}]}',
                                    json.dumps({'appliances': [{'config': {**DISHWASHER, 'id': 'a'}, 'run': {'id': 'a_1', 'earliest': 'x', 'deadline': 'y'}}]})])
def test_damaged_stored_appliances_are_refused_and_kept(directory, damage):
    path = directory / 'appliances.json'
    path.write_text(damage, encoding='utf-8')
    with pytest.raises((ValueError, KeyError)):
        Appliances(directory, ZONE).load()
    assert path.read_text(encoding='utf-8') == damage


def test_a_change_that_cannot_be_stored_is_not_applied(directory):
    appliances, identity = configured(directory)
    (directory / 'appliances.json').unlink()
    (directory / 'appliances.json').mkdir()
    home = Home()
    with pytest.raises(OSError):
        begin(appliances, identity, home, NOW)
    assert home.commands == [] and appliances.started() == {}


def test_a_run_ends_in_time_even_if_its_confirmed_start_cannot_be_stored(directory):
    appliances, identity = configured(directory)
    home = Home()
    appliances.start(identity, home, NOW)
    home.execute(appliances)
    appliances.save = lambda: (_ for _ in ()).throw(OSError())
    cycle(appliances, home, None, NOW)
    assert shown(appliances, NOW)['state'] == 'running' and appliances.unsaved
    cycle(appliances, home, None, NOW + hours(2))
    assert home.states[SWITCH] == 'off'


def test_a_button_without_a_new_press_time_is_not_running(directory):
    """ "unknown" after the press, e.g. while the device reconnects, confirms nothing."""
    appliances, identity = configured(directory, entity=BUTTON)
    home = Home()
    home.states[BUTTON] = NOW.isoformat()
    home.deaf = True
    begin(appliances, identity, home, NOW + hours(1))
    for state in ('unknown', NOW.isoformat()):
        home.states[BUTTON] = state
        appliances.tick(home, None, NOW + hours(1))
        assert shown(appliances, NOW + hours(1))['state'] == 'starting'


@pytest.mark.parametrize('pressed', [NOW - hours(24), NOW + timedelta(minutes=10)])
def test_a_button_press_of_another_time_does_not_confirm_a_start(directory, pressed):
    appliances, identity = configured(directory, entity=BUTTON)
    home = Home()
    home.deaf = True
    begin(appliances, identity, home, NOW)
    home.states[BUTTON] = pressed.isoformat()
    appliances.tick(home, None, NOW + timedelta(seconds=5))
    assert shown(appliances, NOW)['state'] == 'starting'


class TestImportLimit:
    """The dishwasher of these tests draws 600 W on average."""

    def due(self, directory, free):
        appliances, identity = configured(directory)
        appliances.free_w = free
        home = Home()
        cycle(appliances, home, plan(run_id(appliances), NOW, NOW + hours(2), NOW), NOW)
        return appliances, identity, home

    def test_an_automatic_start_waits_and_asks_for_room(self, directory):
        appliances, _, home = self.due(directory, 500)
        assert home.commands == [] and appliances.reserve_w(NOW) == 600
        appliances.free_w = 600
        cycle(appliances, home, plan(run_id(appliances), NOW, NOW + hours(2), NOW), NOW + timedelta(seconds=10))
        assert home.commands == [(SWITCH, True)]

    def test_an_appliance_above_the_whole_limit_waits_without_holding_others_back(self, directory):
        appliances, _, home = self.due(directory, 500)
        appliances.limit_w = 500
        assert home.commands == [] and appliances.reserve_w(NOW) == 0
        # PV surplus of 100 W on top of the limit lets it start; then its power is reserved.
        appliances.free_w = 600
        cycle(appliances, home, plan(run_id(appliances), NOW, NOW + hours(2), NOW), NOW + timedelta(seconds=10))
        assert home.commands == [(SWITCH, True)] and appliances.reserve_w(NOW + timedelta(seconds=10)) == 600

    def test_a_started_load_counts_until_the_meter_can_show_it(self, directory):
        appliances, _, home = self.due(directory, 600)
        assert home.commands == [(SWITCH, True)]
        assert appliances.reserve_w(NOW + timedelta(seconds=30)) == 600
        assert appliances.reserve_w(NOW + timedelta(seconds=90)) == 0

    def test_a_repeated_start_needs_the_room_too(self, directory):
        appliances, _ = configured(directory)
        appliances.free_w = 600
        home, current = Home(), plan(run_id(appliances), NOW, NOW + hours(2), NOW)
        home.deaf = True
        cycle(appliances, home, current, NOW)
        appliances.free_w = 0
        cycle(appliances, home, current, NOW + timedelta(seconds=90))
        # The first command may still arrive, so its power stays reserved.
        assert home.commands == [(SWITCH, True)] and appliances.reserve_w(NOW + timedelta(seconds=90)) == 600
        appliances.free_w = 600
        cycle(appliances, home, current, NOW + timedelta(seconds=100))
        assert len(home.commands) == 2

    def test_a_start_interrupted_by_a_restart_stays_reserved(self, directory):
        appliances, identity = configured(directory)
        home = Home()
        appliances.start(identity, home, NOW)
        again = opened(directory)
        assert again.reserve_w(NOW) == 600
        home.states[SWITCH] = 'on'
        again.tick(home, None, NOW + timedelta(seconds=5))
        assert again.reserve_w(NOW + timedelta(seconds=30)) == 600

    def test_a_start_by_hand_is_the_decision_of_the_user(self, directory):
        appliances, identity, home = self.due(directory, 0)
        begin(appliances, identity, home, NOW)
        assert home.commands == [(SWITCH, True)]


# Program start through a selection ------------------------------------------------------------
SELECT, RELEASE, OPERATION = 'select.dishwasher_active_program', 'binary_sensor.dishwasher_remote_start', 'sensor.dishwasher_operation_state'
MAIN = 'switch.dishwasher_power'
PROGRAM, OTHER_PROGRAM = 'dishcare_dishwasher_program_eco_50', 'dishcare_dishwasher_program_auto_1'
PROGRAM_START = {'entity': SELECT, 'program': PROGRAM, 'release_entity': RELEASE, 'state_entity': OPERATION,
                 'state_ready': ['ready'], 'state_running': ['run', 'delayedstart']}


class Machine(Home):
    """A dishwasher with a program selection that starts, a remote start release and an operation state."""

    def __init__(self):
        super().__init__()
        self.states.update({SELECT: 'unknown', RELEASE: 'on', OPERATION: 'ready', MAIN: 'on'})
        self.options = [PROGRAM, OTHER_PROGRAM]
        self.runs = True
        # Switched on by a command, the device reports ready (with ``wakes``) and its power switch "on".
        self.wakes = True

    def state(self, entity):
        if entity == SELECT:
            return {'state': self.states[SELECT], 'attributes': {'options': self.options}}
        return super().state(entity)

    def execute(self, appliances):
        for command in appliances.take_commands():
            if command.entity == MAIN:
                self.commands.append((command.entity, command.on))
                if self.error is None:
                    self.states[MAIN] = 'on' if command.on else 'off'
                    if command.on and self.wakes:
                        self.states[OPERATION] = 'ready'
                appliances.command_done(command, self.error)
                continue
            self.commands.append((command.entity, command.option))
            if self.runs and self.error is None:
                self.states.update({SELECT: command.option, OPERATION: 'run'})
            appliances.command_done(command, self.error)


def program(directory, *, scheduled=True, **values):
    return configured(directory, scheduled=scheduled, **{**PROGRAM_START, **values})


def due(appliances, at):
    """The plan EOS delivers at ``at``: the run is due since a moment and plans on for hours."""
    return plan(run_id(appliances), at - hours(.1), NOW + hours(8), at)


@pytest.mark.parametrize('values, reason, field', [
    ({'program': ''}, 'program_required', 'program'),
    ({'program': 'x' * 121}, 'program_required', 'program'),
    ({'program': 3}, 'invalid_appliance', 'program'),
    ({'entity': SWITCH}, 'invalid_appliance', 'program'),
    ({'entity': BUTTON, 'program': ''}, 'invalid_entity', 'release_entity'),
    ({'entity': BUTTON, 'program': '', 'release_entity': ''}, 'invalid_entity', 'state_entity'),
    ({'release_entity': 'sensor.remote'}, 'invalid_entity', 'release_entity'),
    ({'release_entity': 'binary_sensor.A b'}, 'invalid_entity', 'release_entity'),
    ({'state_entity': 'binary_sensor.state'}, 'invalid_entity', 'state_entity'),
    ({'state_ready': []}, 'invalid_appliance', 'state_ready'),
    ({'state_running': []}, 'invalid_appliance', 'state_running'),
    ({'state_running': ['run'] * 9 + ['x']}, 'invalid_appliance', 'state_running'),
    ({'state_ready': [' ']}, 'invalid_appliance', 'state_ready'),
    ({'state_ready': 'ready'}, 'invalid_appliance', 'state_ready'),
    ({'state_entity': '', 'state_ready': [], 'state_running': ['run']}, 'invalid_appliance', 'state_running'),
])
def test_an_invalid_program_start_is_refused_with_field_and_reason(directory, values, reason, field):
    appliances = opened(directory)
    with pytest.raises(BackendError) as failure:
        appliances.configure({**DISHWASHER, **PROGRAM_START, **values}, NOW)
    assert failure.value.reason == reason and field in failure.value.fields
    assert appliances.view(None, NOW) == [] and not (directory / 'appliances.json').exists()


def test_a_program_start_without_release_and_state_is_valid(directory):
    appliances, identity = program(directory, release_entity='', state_entity='', state_ready=[], state_running=[])
    config = appliances.row(identity)['config']
    assert (config['release_entity'], config['state_entity'], config['state_ready']) == ('', '', [])


def test_states_are_compared_without_case_and_spaces(directory):
    appliances, identity = program(directory, state_ready=[' Ready ', 'READY'], state_running=['Run'])
    config = appliances.row(identity)['config']
    assert (config['state_ready'], config['state_running']) == (['ready'], ['run'])
    home = Machine()
    home.states[OPERATION] = ' READY'
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [(SELECT, PROGRAM)]


def test_a_program_is_started_through_its_selection_and_confirmed_by_the_operation_state(directory):
    appliances, _ = program(directory)
    home, resource = Machine(), run_id(appliances)
    current = due(appliances, NOW)
    cycle(appliances, home, current, NOW)
    row = shown(appliances, NOW, current)
    assert home.commands == [(SELECT, PROGRAM)]
    assert (row['state'], row['error'], row['hint']) == ('running', False, None) and appliances.started() == {resource: NOW}
    assert appliances.failures == {} and appliances.held == {}
    # Nothing is started a second time while the dishwasher runs.
    cycle(appliances, home, due(appliances, NOW + timedelta(minutes=10)), NOW + timedelta(minutes=10))
    assert home.commands == [(SELECT, PROGRAM)]


def test_a_delayed_start_of_the_device_counts_as_started(directory):
    appliances, _ = program(directory)
    home = Machine()
    home.states[SELECT] = 'unknown'
    original = home.execute

    def delayed(item):
        original(item)
        home.states[OPERATION] = 'delayedstart'
    home.execute = delayed
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert shown(appliances, NOW)['state'] == 'running'


@pytest.mark.parametrize('field, value, reason', [
    (RELEASE, 'off', 'release_missing'),
    (OPERATION, 'inactive', 'appliance_not_ready'),
    (OPERATION, 'run', 'appliance_not_ready'),
    (OPERATION, 'unknown', 'appliance_not_ready'),
])
def test_a_program_waits_for_the_release_and_the_ready_state_without_an_error(directory, field, value, reason):
    appliances, identity = program(directory)
    home = Machine()
    home.states[field] = value
    for minute in range(4):
        at = NOW + timedelta(minutes=minute)
        cycle(appliances, home, due(appliances, at), at)
    row = shown(appliances, NOW + timedelta(minutes=3), due(appliances, NOW))
    assert home.commands == [] and appliances.started() == {}
    # The panel says what is missing; it is no failure, so no warning is raised for it.
    assert (row['hint'], row['error'], row['state']) == (reason, False, 'due')
    assert appliances.failures == {} and appliances.held == {identity: reason}
    home.states[field] = 'on' if field == RELEASE else 'ready'
    cycle(appliances, home, due(appliances, NOW + timedelta(minutes=4)), NOW + timedelta(minutes=4))
    assert home.commands == [(SELECT, PROGRAM)] and appliances.held == {}
    assert shown(appliances, NOW + timedelta(minutes=4))['hint'] is None


def test_the_missing_release_is_shown_before_the_planned_start(directory):
    appliances, _ = program(directory)
    home = Machine()
    home.states[RELEASE] = 'off'
    current = plan(run_id(appliances), NOW + hours(2), NOW + hours(4), NOW)
    cycle(appliances, home, current, NOW)
    row = shown(appliances, NOW, current)
    assert (row['state'], row['hint']) == ('planned', 'release_missing')
    # Not due yet: nothing is held back, so nothing is reported.
    assert appliances.held == {}


def test_a_start_that_waits_for_the_release_is_missed_with_the_window_and_never_forced(directory):
    appliances, _ = program(directory)
    home = Machine()
    home.states[RELEASE] = 'off'
    for hour in (0, 2, 5):
        at = NOW + hours(hour)
        cycle(appliances, home, due(appliances, at), at)
    late = NOW + hours(6.2)  # after 15:00 UTC the dishwasher no longer fits into its window
    cycle(appliances, home, due(appliances, late), late)
    assert home.commands == [] and shown(appliances, late)['state'] == 'missed' and appliances.held == {}


def test_a_released_device_starts_within_the_window_after_waiting(directory):
    appliances, _ = program(directory)
    home = Machine()
    home.states[RELEASE] = 'off'
    cycle(appliances, home, due(appliances, NOW), NOW)
    home.states[RELEASE] = 'on'
    later = NOW + hours(3)
    cycle(appliances, home, due(appliances, later), later)
    assert home.commands == [(SELECT, PROGRAM)] and shown(appliances, later)['state'] == 'running'


def test_a_program_that_is_no_option_anymore_is_not_started_and_shown(directory):
    appliances, identity = program(directory)
    home = Machine()
    home.options = [OTHER_PROGRAM]
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [] and shown(appliances, NOW)['hint'] == 'program_missing'
    assert appliances.held == {identity: 'program_missing'} and appliances.failures == {}
    with pytest.raises(BackendError) as failure:
        appliances.start(identity, home, NOW)
    assert (failure.value.reason, failure.value.fields) == ('program_missing', ['program'])


@pytest.mark.parametrize('field, value, reason', [(RELEASE, 'off', 'release_missing'), (OPERATION, 'inactive', 'appliance_not_ready')])
def test_a_start_by_hand_says_what_the_device_misses_and_starts_nothing(directory, field, value, reason):
    appliances, identity = program(directory, scheduled=False)
    home = Machine()
    home.states[field] = value
    with pytest.raises(BackendError) as failure:
        appliances.start(identity, home, NOW)
    assert failure.value.reason == reason
    assert home.commands == [] and shown(appliances, NOW)['state'] == 'off' and appliances.started() == {}


@pytest.mark.parametrize('entity', [SELECT, RELEASE, OPERATION])
def test_nothing_is_started_while_an_entity_of_the_program_start_is_unavailable(directory, entity):
    appliances, identity = program(directory)
    home = Machine()
    home.states[entity] = 'unavailable'
    current = due(appliances, NOW)
    cycle(appliances, home, current, NOW)
    assert home.commands == [] and shown(appliances, NOW, current)['error'] is True and appliances.started() == {}
    with pytest.raises(BackendError) as failure:
        appliances.start(identity, home, NOW)
    assert failure.value.reason == 'entity_unavailable'
    assert failure.value.fields == [{SELECT: 'entity', RELEASE: 'release_entity', OPERATION: 'state_entity'}[entity]]
    home.states[entity] = {SELECT: 'unknown', RELEASE: 'on', OPERATION: 'ready'}[entity]
    cycle(appliances, home, current, NOW + timedelta(minutes=1))
    assert shown(appliances, NOW, current)['state'] == 'running'


def test_a_start_the_device_never_reports_is_not_running_and_not_repeated(directory):
    appliances, _ = program(directory)
    home = Machine()
    home.runs = False
    for minute in range(4):
        at = NOW + timedelta(minutes=minute)
        cycle(appliances, home, due(appliances, at), at)
    row = shown(appliances, NOW + timedelta(minutes=3))
    assert (row['state'], row['error']) == ('failed', True)
    assert home.commands == [(SELECT, PROGRAM)] and appliances.started() == {}


def test_a_refused_program_command_fails_the_start_at_once_and_is_not_repeated(directory):
    appliances, _ = program(directory)
    home = Machine()
    home.error = OSError()
    for second in (0, 40, 80):
        at = NOW + timedelta(seconds=second)
        cycle(appliances, home, due(appliances, at), at)
    row = shown(appliances, NOW)
    assert (row['state'], row['error']) == ('failed', True)
    assert home.commands == [(SELECT, PROGRAM)] and appliances.started() == {}


@pytest.mark.parametrize('error, state', [(None, 'running'), (OSError(), 'failed')])
def test_a_program_start_without_state_entity_is_confirmed_by_the_accepted_command(directory, error, state):
    appliances, _ = program(directory, release_entity='', state_entity='', state_ready=[], state_running=[])
    home = Machine()
    home.error = error
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [(SELECT, PROGRAM)] and shown(appliances, NOW)['state'] == state
    assert bool(appliances.started()) == (state == 'running')


def test_a_program_start_interrupted_by_a_restart_is_not_repeated(directory):
    appliances, identity = program(directory)
    appliances.start(identity, Machine(), NOW)
    again = opened(directory)
    home = Machine()
    cycle(again, home, due(again, NOW), NOW)
    assert home.commands == [] and shown(again, NOW)['state'] == 'failed'


def test_a_running_program_ends_by_its_time_without_any_command(directory):
    appliances, identity = program(directory)
    home = Machine()
    cycle(appliances, home, due(appliances, NOW), NOW)
    end = NOW + hours(2)
    cycle(appliances, home, None, end)
    assert shown(appliances, end)['state'] != 'running' and home.commands == [(SELECT, PROGRAM)]


def test_a_stored_appliance_with_a_switch_runs_as_before_and_gets_the_new_fields(directory):
    appliances, identity = configured(directory)
    path = directory / 'appliances.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    for key in ('program', 'release_entity', 'state_entity', 'state_ready', 'state_running', 'power_switch'):
        data['appliances'][0]['config'].pop(key, None)
    path.write_text(json.dumps(data), encoding='utf-8')
    old = opened(directory)
    home = Home()
    cycle(old, home, plan(run_id(old), NOW, NOW + hours(2), NOW), NOW)
    row = shown(old, NOW)
    assert home.commands == [(SWITCH, True)] and row['state'] == 'running'
    assert (row['program'], row['release_entity'], row['state_entity'], row['power_switch'], row['hint']) == ('', '', '', '', None)


# Switching the device on before the program starts -------------------------------------------
def off(home):
    """The device as Home Connect shows it switched off: its power switch "off", its operation state "inactive"."""
    home.states.update({MAIN: 'off', OPERATION: 'inactive'})
    return home


def minutes(value):
    return timedelta(minutes=value)


def test_a_device_that_is_off_is_switched_on_once_released_and_started_when_it_is_ready(directory):
    appliances, identity = program(directory, power_switch=MAIN)
    home = off(Machine())
    home.wakes = False
    cycle(appliances, home, due(appliances, NOW), NOW)
    # Released and switched off: it is switched on, the program waits for the ready state without an error.
    assert home.commands == [(MAIN, True)] and appliances.started() == {}
    row = shown(appliances, NOW, due(appliances, NOW))
    # The panel says that the device is not ready yet; no error, nothing sent again.
    assert (row['state'], row['hint'], row['error']) == ('due', 'appliance_not_ready', False) and appliances.failures == {}
    cycle(appliances, home, due(appliances, NOW + minutes(.5)), NOW + minutes(.5))
    assert home.commands == [(MAIN, True)]
    # The device reports ready now: the program starts, the switch is not touched again.
    home.states[OPERATION] = 'ready'
    cycle(appliances, home, due(appliances, NOW + minutes(1)), NOW + minutes(1))
    home.execute(appliances)
    assert home.commands == [(MAIN, True), (SELECT, PROGRAM)]
    appliances.tick(home, due(appliances, NOW + minutes(1)), NOW + minutes(1))
    assert shown(appliances, NOW + minutes(1))['state'] == 'running' and appliances.held == {} and appliances.failures == {}


def test_a_device_that_is_ready_right_after_switching_on_starts_in_the_same_cycle(directory):
    appliances, _ = program(directory, power_switch=MAIN)
    home = off(Machine())
    cycle(appliances, home, due(appliances, NOW), NOW)
    home.execute(appliances)
    assert home.commands == [(MAIN, True), (SELECT, PROGRAM)]


def test_a_device_without_a_release_is_never_switched_on(directory):
    appliances, identity = program(directory, power_switch=MAIN)
    home = off(Machine())
    home.states[RELEASE] = 'off'
    for step in range(6):
        at = NOW + minutes(step)
        cycle(appliances, home, due(appliances, at), at)
    assert home.commands == [] and appliances.held == {identity: 'release_missing'}
    assert shown(appliances, NOW + minutes(5), due(appliances, NOW))['hint'] == 'release_missing'
    # The release comes: only now it is switched on.
    home.states[RELEASE] = 'on'
    cycle(appliances, home, due(appliances, NOW + minutes(6)), NOW + minutes(6))
    assert home.commands[:1] == [(MAIN, True)]


def test_a_device_is_not_switched_on_before_its_start_is_due_and_nothing_is_said_about_it(directory):
    appliances, _ = program(directory, power_switch=MAIN)
    home = off(Machine())
    current = plan(run_id(appliances), NOW + hours(2), NOW + hours(4), NOW)
    cycle(appliances, home, current, NOW)
    assert home.commands == [] and shown(appliances, NOW, current)['hint'] is None and appliances.held == {}


def test_a_device_that_never_gets_ready_is_switched_on_only_once_and_reported_without_an_error(directory):
    appliances, identity = program(directory, power_switch=MAIN)
    home = off(Machine())
    home.wakes = False
    for step in range(0, 400, 10):
        at = NOW + timedelta(seconds=step)
        cycle(appliances, home, due(appliances, at), at)
        if step < 120:
            assert shown(appliances, at)['hint'] in (None, 'appliance_not_ready'), step
    assert home.commands == [(MAIN, True)]
    row = shown(appliances, NOW + timedelta(seconds=390), due(appliances, NOW))
    assert (row['hint'], row['error'], row['state']) == ('power_on_unanswered', False, 'due')
    assert appliances.failures == {} and appliances.held == {identity: 'power_on_unanswered'}
    # It still starts when the device gets ready within the window, and the switch stays as it is.
    home.states[OPERATION] = 'ready'
    cycle(appliances, home, due(appliances, NOW + minutes(8)), NOW + minutes(8))
    assert home.commands == [(MAIN, True), (SELECT, PROGRAM)] and appliances.held == {}


def test_a_refused_switch_on_command_is_not_repeated_and_no_failure_is_raised(directory):
    appliances, identity = program(directory, power_switch=MAIN)
    home = off(Machine())
    home.error = RuntimeError('refused')
    for step in range(4):
        at = NOW + minutes(step)
        cycle(appliances, home, due(appliances, at), at)
    assert home.commands == [(MAIN, True)] and appliances.started() == {}
    assert appliances.failures == {} and appliances.held == {identity: 'power_on_unanswered'}
    assert shown(appliances, NOW + minutes(3), due(appliances, NOW))['hint'] == 'power_on_unanswered'


def test_a_device_that_is_on_but_not_ready_is_not_switched_on_again(directory):
    appliances, identity = program(directory, power_switch=MAIN)
    home = Machine()
    home.states[OPERATION] = 'inactive'
    for step in range(3):
        at = NOW + minutes(step)
        cycle(appliances, home, due(appliances, at), at)
    assert home.commands == [] and appliances.held == {identity: 'appliance_not_ready'}


def test_a_new_run_is_switched_on_again_but_the_same_run_only_once(directory):
    appliances, identity = program(directory, power_switch=MAIN)
    home = off(Machine())
    home.wakes = False
    for step in range(3):
        at = NOW + minutes(step)
        cycle(appliances, home, due(appliances, at), at)
    assert home.commands == [(MAIN, True)]
    appliances.cancel(identity, NOW + minutes(3))
    appliances.schedule(identity, NOW + minutes(3))
    home.states[MAIN] = 'off'
    cycle(appliances, home, due(appliances, NOW + minutes(4)), NOW + minutes(4))
    assert home.commands == [(MAIN, True), (MAIN, True)]


def test_without_a_state_entity_the_power_switch_tells_that_the_device_is_ready(directory):
    appliances, identity = program(directory, power_switch=MAIN, state_entity='', state_ready=[], state_running=[])
    home = Machine()
    home.states[MAIN] = 'off'
    cycle(appliances, home, due(appliances, NOW), NOW)
    # Switched on; its switch says on, so the program starts, and the accepted command confirms it.
    assert home.commands == [(MAIN, True)]
    home.execute(appliances)
    appliances.tick(home, due(appliances, NOW), NOW)
    assert home.commands == [(MAIN, True), (SELECT, PROGRAM)] and shown(appliances, NOW)['state'] == 'running'


def test_without_a_power_switch_a_device_that_is_off_is_only_waited_for(directory):
    appliances, identity = program(directory)
    home = off(Machine())
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [] and appliances.held == {identity: 'appliance_not_ready'}
    assert shown(appliances, NOW, due(appliances, NOW))['hint'] == 'appliance_not_ready'


@pytest.mark.parametrize('values, reason, field', [
    ({'power_switch': 'sensor.power'}, 'invalid_entity', 'power_switch'),
    ({'power_switch': 'button.power'}, 'invalid_entity', 'power_switch'),
    ({'power_switch': 'switch.A b'}, 'invalid_entity', 'power_switch'),
    ({'power_switch': 3}, 'invalid_entity', 'power_switch'),
    ({'entity': BUTTON, 'program': '', 'release_entity': '', 'state_entity': '', 'state_ready': [], 'state_running': [],
      'power_switch': MAIN}, 'invalid_entity', 'power_switch'),
])
def test_an_invalid_power_switch_is_refused(directory, values, reason, field):
    appliances = opened(directory)
    with pytest.raises(BackendError) as failure:
        appliances.configure({**DISHWASHER, **PROGRAM_START, **values}, NOW)
    assert failure.value.reason == reason and field in failure.value.fields


def test_a_power_switch_of_another_appliance_or_of_the_integration_is_refused(directory):
    appliances, _ = program(directory, power_switch=MAIN)
    with pytest.raises(BackendError) as failure:
        appliances.configure({**DISHWASHER, 'name': 'Zweite', 'entity': MAIN}, NOW)
    assert (failure.value.reason, failure.value.fields) == ('entity_in_use', ['entity'])
    other = {**DISHWASHER, **PROGRAM_START, 'name': 'Dritte', 'entity': 'select.other_program', 'power_switch': MAIN}
    with pytest.raises(BackendError) as failure:
        appliances.configure(other, NOW)
    assert (failure.value.reason, failure.value.fields) == ('entity_in_use', ['power_switch'])
    appliances.reserved = frozenset({'switch.wallbox'})
    with pytest.raises(BackendError) as failure:
        appliances.configure({**other, 'power_switch': 'switch.wallbox'}, NOW)
    assert (failure.value.reason, failure.value.fields) == ('entity_in_use', ['power_switch'])


def test_an_unavailable_power_switch_is_a_failure_and_nothing_is_sent(directory):
    appliances, identity = program(directory, power_switch=MAIN)
    home = off(Machine())
    home.states[MAIN] = 'unavailable'
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [] and appliances.failures[identity]['reason'] == 'entity_unavailable'
    assert 'power_switch' in appliances.failures[identity]['fields']


# Shadow mode (Probebetrieb): the start is only recorded ----------------------------------------------------
def shadowed(directory, **values):
    from custom_components.eos_energiezentrale.energy.control.shadow import ShadowState
    appliances, identity = program(directory, auto=False, shadow=True, **values)
    appliances.shadow = ShadowState()
    return appliances, identity


def test_the_shadow_field_is_a_boolean_that_needs_an_entity_and_defaults_to_off():
    assert validate({**DISHWASHER, 'auto': False})['shadow'] is False
    for values, reason, field in (({'shadow': 1}, 'invalid_type', 'shadow'), ({'shadow': True, 'entity': ''}, 'entity_required', 'entity')):
        with pytest.raises(BackendError) as failure:
            validate({**DISHWASHER, 'auto': False, **values})
        assert (failure.value.reason, failure.value.fields) == (reason, [field])


def test_a_program_start_in_shadow_mode_is_recorded_once_and_sends_nothing(directory, caplog):
    appliances, identity = shadowed(directory)
    home, resource = Machine(), run_id(appliances)
    with caplog.at_level('INFO'):
        cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [] and appliances.take_commands() == []
    assert appliances.started() == {} and appliances.devices() == {} and phase_of(appliances) is None
    assert appliances.recorded[identity] == {'at': NOW.isoformat(), 'program': PROGRAM, 'power_on': False}
    assert shown(appliances, NOW)['shadow_start'] == appliances.recorded[identity]
    assert shown(appliances, NOW)['state'] == 'off' and not appliances.failures
    assert appliances.shadow.last('appliances')['writes'] == {SELECT: PROGRAM}
    assert f'Appliance start recorded in shadow mode: appliance={identity}' in caplog.text and SELECT not in caplog.text
    # The run is done: a later cycle with the same plan records and sends nothing more.
    cycle(appliances, home, plan(resource, NOW, NOW + hours(8), NOW + hours(1)), NOW + hours(1))
    assert home.commands == [] and appliances.shadow.view('appliances')['version'] == 1


def test_a_daily_appliance_in_shadow_mode_continues_with_its_next_window(directory):
    appliances, _ = shadowed(directory, repeat='daily')
    home = Machine()
    cycle(appliances, home, None, NOW)
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [] and len(appliances.devices()) == 1
    assert next(iter(appliances.devices().values()))['earliest_start_datetime'] == '2026-11-10T07:00:00+00:00'


def test_the_automatic_start_wins_over_shadow_mode(directory):
    appliances, _ = program(directory, auto=True, shadow=True)
    home = Machine()
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [(SELECT, PROGRAM)] and appliances.recorded == {} and appliances.started() == {run_id(appliances): NOW}


def test_without_the_release_shadow_mode_reports_the_hint_and_records_nothing_until_ready(directory):
    appliances, identity = shadowed(directory)
    home = Machine()
    home.states[RELEASE] = 'off'
    for minute in range(3):
        at = NOW + timedelta(minutes=minute)
        cycle(appliances, home, due(appliances, at), at)
    row = shown(appliances, NOW + timedelta(minutes=2), due(appliances, NOW))
    assert (row['hint'], row['state'], row['shadow_start']) == ('release_missing', 'due', None)
    assert appliances.held == {identity: 'release_missing'} and appliances.recorded == {}
    assert appliances.shadow.view('appliances')['version'] == 0
    home.states[RELEASE] = 'on'
    cycle(appliances, home, due(appliances, NOW + hours(1)), NOW + hours(1))
    assert appliances.recorded[identity]['at'] == (NOW + hours(1)).isoformat() and home.commands == []


def test_a_device_that_is_only_switched_off_counts_as_startable_in_shadow_mode_without_switching_it_on(directory):
    appliances, identity = shadowed(directory, power_switch=MAIN, state_entity='', state_ready=[], state_running=[])
    home = Machine()
    home.states[MAIN] = 'off'
    cycle(appliances, home, due(appliances, NOW), NOW)
    assert home.commands == [] and home.states[MAIN] == 'off'
    assert appliances.recorded[identity]['power_on'] is True


def test_a_shadow_switch_start_is_recorded_as_on_and_turning_shadow_mode_off_forgets_it(directory):
    appliances, identity = configured(directory, auto=False, shadow=True)
    from custom_components.eos_energiezentrale.energy.control.shadow import ShadowState
    appliances.shadow = ShadowState()
    home, resource = Home(), run_id(appliances)
    start = NOW + hours(2)
    cycle(appliances, home, plan(resource, start, start + hours(2), start - hours(.5)), start)
    assert home.commands == [] and appliances.shadow.last('appliances')['writes'] == {SWITCH: 'on'}
    assert appliances.recorded[identity]['program'] == ''
    appliances.configure({**appliances.row(identity)['config'], 'shadow': False}, start)
    assert appliances.recorded == {}


def phase_of(appliances):
    from custom_components.eos_energiezentrale.energy.control.appliances import phase
    return phase(appliances.rows[0])
