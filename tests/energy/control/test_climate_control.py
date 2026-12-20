"""Heat area: climate devices follow the EOS plan; failures and hand changes first, then the normal course."""
from datetime import timedelta
import json
import logging

import pytest

from custom_components.eos_energiezentrale.energy.control.climate import (
    CONFIRM_S, COMMAND_GAP_S, FILE, RETRIES, RETRY_LONG_S, STARTUP_GRACE_S, ClimateControl,
)
from custom_components.eos_energiezentrale.energy.heating.climate_rules import DOWN_STEP_S
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError
from helpers.climate import FAN_MODES, FakeHA, climate, plan, sensor
from helpers.common import NOW

LIVING, ROOM, OCCUPANCY = 'climate.living', 'sensor.room', 'binary_sensor.occupancy'
BEDROOM, BEDROOM_ROOM = 'climate.bedroom', 'sensor.bedroom'
DEVICE = {'entity': LIVING, 'room_entity': ROOM, 'fan_high': 'Max'}


class Plant:
    """One control with its fake Home Assistant; ``cycle`` advances time by whole minutes."""

    def __init__(self, tmp_path, *, mode='on', devices=(DEVICE,), rows=None, ready=True):
        self.ha = FakeHA({LIVING: climate(), ROOM: sensor(20.4), **(rows or {})})
        self.control = ClimateControl(tmp_path, self.ha)
        self.control.set_devices([dict(device) for device in devices])
        self.control.set_mode(mode)
        self.minutes = 0
        self.thermal = plan(1000.0)
        self.fetched = NOW if ready else None

    def cycle(self, minutes=0, *, power=None, target=21.0, thermal='keep', fetch=True):
        """A cycle; a plan is fetched in every cycle that has one (``fetch=False``: EOS did not answer)."""
        self.minutes += minutes
        now = NOW + timedelta(minutes=self.minutes)
        if power is not None:
            self.thermal = plan(power, target, at=now)
        elif thermal != 'keep':
            self.thermal = thermal
        if fetch and self.fetched is not None:
            self.fetched = now
        return self.control.step(now, 1000.0 + self.minutes * 60, self.thermal, self.fetched, True)

    def device(self, index=0):
        return self.control.view['devices'][index]

    def services(self):
        return self.ha.services()


def test_a_missing_or_unavailable_entity_is_never_written_and_its_return_is_no_hand_change(tmp_path):
    plant = Plant(tmp_path)
    plant.cycle(power=1000.0)
    plant.ha.calls.clear()
    plant.ha.rows[LIVING] = {'state': 'unavailable', 'attributes': {}}
    assert plant.cycle(1, power=1000.0)['devices'][0]['status'] == 'unavailable'
    del plant.ha.rows[LIVING]
    assert plant.cycle(1, power=1000.0)['devices'][0]['status'] == 'unavailable'
    plant.ha.rows[LIVING] = climate(temperature=18.0, fan_mode='Min')  # reappears with other values
    plant.cycle(1, power=1000.0)
    assert plant.device()['status'] != 'manual'
    assert plant.ha.calls[0][0] == 'set_temperature'


def test_homeassistant_not_readable_writes_nothing_and_says_so(tmp_path, caplog):
    plant = Plant(tmp_path)
    plant.ha.unreadable = True
    with caplog.at_level(logging.WARNING):
        view = plant.cycle(power=1000.0)
    assert [device['status'] for device in view['devices']] == ['unreadable']
    assert plant.ha.calls == []
    assert 'climate_read_failed' in caplog.text


def test_an_outage_of_home_assistant_is_logged_once_and_its_end_too(tmp_path, caplog):
    plant = Plant(tmp_path)
    plant.ha.unreadable = True
    with caplog.at_level(logging.INFO):
        for minute in range(4):
            plant.cycle(minute, power=1000.0)
        assert caplog.text.count('climate_read_failed') == 1
        plant.ha.unreadable = False
        plant.cycle(5, power=1000.0)
        plant.cycle(6, power=1000.0)
    assert caplog.text.count('climate_read_failed') == 2
    assert caplog.text.count('readable again') == 1


@pytest.mark.parametrize('room', [
    {'state': 'unavailable', 'attributes': {'unit_of_measurement': '°C'}},
    {'state': 'unknown', 'attributes': {'unit_of_measurement': '°C'}},
    sensor(20.4, NOW - timedelta(hours=4)),
    sensor(20.4, unit='kWh'),
    sensor('warm'),
    None,
])
def test_planned_heat_without_a_valid_room_value_sets_the_manual_set_point(tmp_path, room):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=19.0)
    if room is None:
        del plant.ha.rows[ROOM]
    else:
        plant.ha.rows[ROOM] = room
    plant.cycle(power=1500.0)
    assert plant.device()['wanted']['reason'] == 'room_unknown'
    assert plant.services() == [('set_temperature', {'temperature': 21.0}), ('set_fan_mode', {'fan_mode': 'Max'})][:1] \
        or plant.services() == [('set_temperature', {'temperature': 21.0})]


def test_no_planned_heat_needs_no_room_value_and_holds_low_without_switching_off(tmp_path):
    plant = Plant(tmp_path)
    del plant.ha.rows[ROOM]
    plant.cycle(power=0.0)
    assert plant.services() == [('set_temperature', {'temperature': 16.0})]
    assert all(service != 'set_hvac_mode' for service, _ in plant.services())


@pytest.mark.parametrize('thermal', [[], None, plan(1000.0, at=NOW - timedelta(hours=3))])
def test_without_a_plan_the_manual_set_point_holds_and_the_device_is_never_switched_off(tmp_path, thermal):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=19.0)
    plant.cycle(thermal=thermal)
    assert plant.device()['wanted']['reason'] == 'no_plan'
    assert plant.services() == [('set_temperature', {'temperature': 21.0})]


def test_a_plan_older_than_the_allowed_age_is_no_plan(tmp_path):
    plant = Plant(tmp_path)
    plant.cycle(power=1500.0)
    assert plant.device()['wanted']['reason'] == 'plan_boost'
    plant.cycle(14, fetch=False)  # EOS stays silent, but 14 minutes are still within the allowed age
    assert plant.device()['plan_w'] == 1500
    plant.cycle(2, fetch=False)
    assert (plant.device()['plan_w'], plant.device()['wanted']['reason']) == (None, 'no_plan')


def test_the_allowed_plan_age_is_a_setting_of_the_device(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'plan_max_age_min': 60}])
    plant.cycle(power=1500.0)
    plant.cycle(45, fetch=False)
    assert plant.device()['plan_w'] == 1500


def test_nothing_is_written_while_the_first_plan_is_awaited_and_then_the_manual_set_point_holds(tmp_path):
    plant = Plant(tmp_path, ready=False)
    plant.ha.rows[LIVING] = climate(temperature=19.0)
    plant.cycle(thermal=[])
    assert (plant.device()['status'], plant.ha.calls) == ('starting', [])
    plant.cycle(STARTUP_GRACE_S // 60 + 1, thermal=[])
    assert plant.device()['wanted']['reason'] == 'no_plan'
    assert plant.services() == [('set_temperature', {'temperature': 21.0})]


def test_a_hand_change_pauses_the_device_and_nothing_is_written_meanwhile(tmp_path):
    plant = Plant(tmp_path)
    plant.cycle(power=1500.0)
    plant.cycle(1, power=1500.0)
    assert plant.device()['status'] == 'following'
    plant.ha.calls.clear()
    plant.ha.by_hand(LIVING, temperature=26.0)
    view = plant.cycle(1, power=1500.0)
    assert view['devices'][0]['status'] == 'manual'
    assert plant.device()['paused_until'] == (NOW + timedelta(minutes=plant.minutes + 60)).isoformat()
    plant.cycle(10, power=300.0)
    assert plant.ha.calls == []
    assert plant.device()['status'] == 'manual'


def test_control_resumes_after_the_pause_and_takes_the_device_back(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'manual_pause_min': 30}])
    plant.cycle(power=1500.0)
    plant.cycle(1, power=1500.0)
    plant.ha.by_hand(LIVING, temperature=26.0)
    plant.cycle(1, power=1500.0)
    plant.ha.calls.clear()
    plant.cycle(31, power=1500.0)
    assert plant.device()['status'] in ('sent', 'following')
    assert plant.services() == [('set_temperature', {'temperature': 24.0})]


def test_a_pause_of_zero_minutes_lasts_until_the_next_plan_change(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'manual_pause_min': 0}])
    plant.cycle(power=1500.0)
    plant.cycle(1, power=1500.0)
    plant.ha.by_hand(LIVING, fan_mode='Min')
    plant.cycle(1, power=1500.0)
    assert plant.device()['status'] == 'manual'
    # The plan block of the thermal rows ends ten minutes after its start in the helper.
    assert plant.device()['paused_until'] == plant.thermal[0]['end']


@pytest.mark.parametrize(('change', 'value'), [('state', 'off'), ('fan_mode', 'Min'), ('temperature', 26.0)])
def test_every_hand_change_of_mode_fan_or_set_point_pauses_the_device(tmp_path, change, value):
    plant = Plant(tmp_path)
    plant.cycle(power=1500.0)
    plant.cycle(1, power=1500.0)
    plant.ha.calls.clear()
    plant.ha.by_hand(LIVING, **{change: value})
    plant.cycle(1, power=1500.0)
    assert plant.device()['status'] == 'manual'
    plant.cycle(1, power=1500.0)
    assert plant.ha.calls == []


def test_the_integrations_own_commands_and_ongoing_sensor_updates_are_no_hand_change(tmp_path):
    plant = Plant(tmp_path)
    plant.cycle(power=1500.0)
    for minute in range(1, 6):
        plant.ha.rows[LIVING]['attributes']['current_temperature'] = 20.0 + minute / 10
        plant.ha.rows[LIVING]['context_id'] = 'internal'
        plant.cycle(1, power=1500.0)
        assert plant.device()['status'] == 'following'


def test_a_brand_device_that_reports_the_command_later_in_its_own_context_is_no_hand_change(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.echo = False
    plant.cycle(power=1500.0)
    assert plant.device()['status'] == 'sent'
    # The cloud reports the new set point a little later, with a context of its own.
    plant.ha.by_hand(LIVING, temperature=24.0)
    plant.cycle(1, power=1500.0)
    assert plant.device()['status'] == 'following'


def test_a_failed_service_call_is_visible_and_retried_not_repeated_at_once(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.error = OSError('device busy')
    plant.cycle(power=1500.0)
    assert plant.device()['status'] == 'failed'
    assert plant.device()['failure']['reason'] == 'service_failed'
    plant.ha.error = None
    plant.cycle(0, power=1500.0)
    assert plant.device()['status'] == 'pending'  # inside the confirmation time: no second attempt yet
    assert plant.ha.calls == []
    plant.cycle(CONFIRM_S // 60 + 1, power=1500.0)
    assert plant.services() == [('set_temperature', {'temperature': 24.0})]
    plant.cycle(1, power=1500.0)
    assert (plant.device()['status'], plant.device().get('failure')) == ('following', None)


def test_a_device_that_keeps_failing_is_tried_less_often_and_stays_visible(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.error = TimeoutError('no answer')
    for _ in range(RETRIES):
        plant.cycle(CONFIRM_S // 60 + 1, power=1500.0)
    attempts = len(plant.ha.calls)
    plant.ha.error = None
    plant.cycle(CONFIRM_S // 60 + 1, power=1500.0)
    assert plant.ha.calls == [] and attempts == 0
    assert plant.device()['status'] == 'failed'
    plant.cycle(RETRY_LONG_S // 60, power=1500.0)
    assert plant.services() == [('set_temperature', {'temperature': 24.0})]


def test_a_command_the_entity_does_not_show_is_unconfirmed_and_sent_again(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.echo = False
    plant.cycle(power=1500.0)
    assert plant.services() == [('set_temperature', {'temperature': 24.0})]
    plant.cycle(0, power=1500.0)
    assert plant.device()['status'] == 'pending' and len(plant.ha.calls) == 1
    plant.cycle(CONFIRM_S // 60 + 1, power=1500.0)
    assert len(plant.ha.calls) == 2


def test_a_fan_mode_the_entity_does_not_offer_is_left_alone_with_a_warning(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'fan_high': 'Turbo'}])
    plant.cycle(power=1500.0)
    assert plant.device()['warnings'] == ['fan_mode_unavailable']
    assert plant.services() == [('set_temperature', {'temperature': 24.0})]


def test_a_heating_mode_the_entity_does_not_offer_blocks_every_write(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'hvac_mode': 'heat_cool'}])
    plant.cycle(power=1500.0)
    assert (plant.device()['status'], plant.device()['warnings']) == ('unsupported', ['hvac_mode_unavailable'])
    assert plant.ha.calls == []


def test_a_unit_that_cannot_take_a_set_point_is_not_written(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(supported_features=2)
    plant.cycle(power=1500.0)
    assert (plant.device()['status'], plant.device()['warnings']) == ('unsupported', ['setpoint_unsupported'])
    assert plant.ha.calls == []


def two_devices(tmp_path, **kwargs):
    rows = {BEDROOM: climate(), BEDROOM_ROOM: sensor(19.0)}
    return Plant(tmp_path, rows=rows, devices=[DEVICE, {'entity': BEDROOM, 'room_entity': BEDROOM_ROOM, 'nominal_w': 2000}],
                 **kwargs)


def test_several_devices_are_independent_when_one_is_unavailable_or_fails(tmp_path):
    plant = two_devices(tmp_path)
    plant.ha.rows[LIVING] = {'state': 'unavailable', 'attributes': {}}
    plant.cycle(power=2000.0)
    assert [device['status'] for device in plant.control.view['devices']] == ['unavailable', 'sent']
    assert [call[2] for call in plant.ha.calls] == [BEDROOM]


def test_a_failing_device_does_not_stop_the_next_one(tmp_path):
    plant = two_devices(tmp_path)

    original = plant.ha.call_service

    def selective(domain, service, data):
        if data['entity_id'] == LIVING:
            raise OSError('busy')
        return original(domain, service, data)
    plant.ha.call_service = selective
    plant.cycle(power=2000.0)
    assert [device['status'] for device in plant.control.view['devices']] == ['failed', 'sent']


def test_the_plan_heat_is_shared_between_the_devices_by_rated_power(tmp_path):
    plant = two_devices(tmp_path)
    plant.cycle(power=3000.0)
    assert [device['plan_w'] for device in plant.control.view['devices']] == [1500, 1500]
    (tmp_path / 'b').mkdir()
    bigger = Plant(tmp_path / 'b', devices=[DEVICE, {'entity': BEDROOM, 'room_entity': BEDROOM_ROOM, 'nominal_w': 6000.0}],
                   rows={BEDROOM: climate(), BEDROOM_ROOM: sensor(19.0)})
    bigger.cycle(power=4000.0)
    assert [device['plan_w'] for device in bigger.control.view['devices']] == [1000, 3000]


def test_a_hand_change_pauses_only_that_device(tmp_path):
    plant = two_devices(tmp_path)
    plant.cycle(power=2000.0)
    plant.cycle(1, power=2000.0)
    plant.ha.calls.clear()
    plant.ha.by_hand(LIVING, temperature=27.0)
    plant.cycle(1, power=2000.0)
    assert [device['status'] for device in plant.control.view['devices']] == ['manual', 'following']
    plant.cycle(COMMAND_GAP_S // 60 + 1, power=4000.0)
    assert [call[2] for call in plant.ha.calls] == [BEDROOM]


def test_trial_operation_calculates_and_records_but_never_calls_a_service(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    plant.ha.rows[LIVING] = climate(state='off', temperature=18.0, fan_mode='Min')
    for minutes, power in ((0, 1500.0), (1, 300.0), (16, 0.0)):
        plant.cycle(minutes, power=power)
        assert plant.device()['status'] == 'shadow'
    plant.cycle(1, thermal=[])
    assert plant.device()['status'] == 'shadow'
    assert plant.ha.calls == []
    assert plant.device()['wanted']['reason'] == 'no_plan'


def test_trial_operation_shows_the_wanted_values_of_the_device(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    plant.cycle(power=1500.0)
    wanted = plant.device()['wanted']
    assert (wanted['setpoint_c'], wanted['fan_mode'], wanted['hvac_mode'], wanted['kind'], wanted['reason']) == \
        (24.0, 'Max', 'heat', 'plan', 'plan_boost')
    assert (plant.device()['plan_w'], plant.device()['room_c'], plant.device()['applied']) == (1500, 20.4, None)


def test_trial_operation_steps_down_like_the_real_one_without_ever_writing(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    plant.ha.rows[ROOM] = sensor(21.4)
    plant.cycle(power=1500.0, target=23.0)
    first = plant.device()['wanted']['setpoint_c']
    plant.cycle(1, power=300.0)
    assert plant.device()['wanted']['setpoint_c'] == first
    plant.cycle(DOWN_STEP_S // 60, power=300.0)
    assert plant.device()['wanted']['setpoint_c'] == first - 1
    assert plant.ha.calls == []


def test_the_off_mode_reads_no_device_and_writes_nothing(tmp_path):
    plant = Plant(tmp_path, mode='off')
    view = plant.cycle(power=1500.0)
    assert (view['mode'], view['devices'], plant.ha.calls) == ('off', [], [])
    assert plant.ha.reads == [[]]


def test_the_off_mode_still_reports_the_occupancy_for_eos(tmp_path):
    plant = Plant(tmp_path, mode='off', devices=[{**DEVICE, 'occupancy_entity': OCCUPANCY}], rows={OCCUPANCY: {'state': 'on'}})
    plant.cycle(power=1500.0)
    assert (plant.control.occupied, plant.ha.reads, plant.ha.calls) == (True, [[OCCUPANCY]], [])


def test_the_set_point_follows_the_thresholds_and_a_planned_heat_switches_an_off_unit_on(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(state='off', temperature=None, fan_mode='Auto')
    plant.cycle(power=1500.0)
    assert plant.services() == [('set_hvac_mode', {'hvac_mode': 'heat'}), ('set_temperature', {'temperature': 24.0}),
                                ('set_fan_mode', {'fan_mode': 'Max'})]
    plant.cycle(1, power=1500.0)
    assert (plant.device()['status'], plant.device()['applied']) == ('following', True)


def test_an_off_unit_stays_off_when_no_heat_is_planned(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(state='off', temperature=18.0)
    plant.cycle(power=0.0)
    plant.cycle(30, thermal=[])
    assert (plant.device()['status'], plant.ha.calls) == ('idle_off', [])


@pytest.mark.parametrize('state', ['cool', 'auto'])
def test_a_unit_in_another_mode_is_left_alone(tmp_path, state):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(state=state)
    plant.cycle(power=1500.0)
    assert (plant.device()['status'], plant.ha.calls) == ('other_mode', [])


@pytest.mark.parametrize(('power', 'room', 'setpoint'), [
    (0.0, 20.4, 16.0), (300.0, 20.4, 21.0), (900.0, 20.4, 23.0), (1500.0, 20.4, 24.0), (1500.0, 21.5, 22.0)])
def test_the_written_set_point_follows_the_planned_heat_and_the_room(tmp_path, power, room, setpoint):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=19.5)
    plant.ha.rows[ROOM] = sensor(room)
    plant.cycle(power=power)
    assert plant.services() == [('set_temperature', {'temperature': setpoint})]


def test_the_set_point_falls_by_one_kelvin_per_step_and_the_writes_are_spaced(tmp_path):
    plant = Plant(tmp_path)
    plant.cycle(power=1500.0)
    plant.ha.rows[ROOM] = sensor(21.4)
    plant.ha.calls.clear()
    plant.cycle(1, power=300.0, target=21.0)
    assert plant.ha.calls == []  # 24 K stays until the step interval passed
    plant.cycle(DOWN_STEP_S // 60, power=300.0, target=21.0)
    assert plant.services() == [('set_temperature', {'temperature': 23.0})]
    plant.cycle(DOWN_STEP_S // 60, power=300.0, target=21.0)
    plant.cycle(DOWN_STEP_S // 60, power=300.0, target=21.0)
    assert [data['temperature'] for _, data in plant.services()] == [23.0, 22.0]


def test_a_rising_set_point_is_written_at_once_but_two_writes_keep_their_distance(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=19.5)
    plant.cycle(power=300.0)
    assert plant.services() == [('set_temperature', {'temperature': 21.0})]
    plant.cycle(0, power=1500.0)
    assert plant.device()['status'] == 'waiting' and len(plant.ha.calls) == 1
    plant.cycle(COMMAND_GAP_S // 60 + 1, power=1500.0)
    assert plant.services()[-1] == ('set_temperature', {'temperature': 24.0})


def test_the_fan_is_quiet_while_the_room_is_occupied(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'fan_quiet': 'Min', 'occupancy_entity': OCCUPANCY}],
                  rows={OCCUPANCY: {'state': 'on'}})
    plant.cycle(power=1500.0)
    assert ('set_fan_mode', {'fan_mode': 'Min'}) in plant.services()
    plant.ha.rows[OCCUPANCY] = {'state': 'off'}
    plant.cycle(1, power=1500.0)
    assert plant.services()[-1] == ('set_fan_mode', {'fan_mode': 'Max'})
    assert plant.control.occupied is False


def test_an_unreadable_occupancy_sensor_keeps_the_fan_high_and_reports_no_presence(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'fan_quiet': 'Min', 'occupancy_entity': OCCUPANCY}],
                  rows={OCCUPANCY: {'state': 'unavailable'}})
    plant.cycle(power=1500.0)
    assert plant.device()['wanted']['fan_mode'] == 'Max'
    assert plant.control.occupied is None


def test_presence_is_true_when_any_sensor_reports_someone(tmp_path):
    rows = {OCCUPANCY: {'state': 'off'}, 'binary_sensor.bed': {'state': 'on'}, BEDROOM: climate(), BEDROOM_ROOM: sensor(19.0)}
    plant = Plant(tmp_path, rows=rows, devices=[
        {**DEVICE, 'occupancy_entity': OCCUPANCY}, {'entity': BEDROOM, 'room_entity': BEDROOM_ROOM, 'occupancy_entity': 'binary_sensor.bed'}])
    plant.cycle(power=1500.0)
    assert plant.control.occupied is True


def test_an_infrared_unit_repeats_its_last_command_at_the_set_interval(tmp_path):
    plant = Plant(tmp_path, devices=[{**DEVICE, 'repeat_min': 30}])
    plant.cycle(power=1500.0)
    plant.cycle(1, power=1500.0)
    assert len(plant.ha.calls) == 1
    plant.cycle(29, power=1500.0)
    assert plant.services()[1:] == [('set_temperature', {'temperature': 24.0}), ('set_fan_mode', {'fan_mode': 'Max'})]


def test_without_a_repeat_interval_nothing_is_sent_again_while_the_entity_shows_the_values(tmp_path):
    plant = Plant(tmp_path)
    plant.cycle(power=1500.0)
    for _ in range(5):
        plant.cycle(30, power=1500.0)
    assert len(plant.ha.calls) == 1


def test_the_mode_and_the_devices_are_kept_in_their_own_file_and_survive_a_restart(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    restored = ClimateControl(tmp_path, FakeHA({}))
    assert restored.mode == 'shadow' and [device['entity'] for device in restored.devices] == [LIVING]
    assert sorted(path.name for path in tmp_path.iterdir()) == [FILE]
    assert json.loads((tmp_path / FILE).read_text(encoding='utf-8'))['version'] == 1
    assert plant.control.storage_error is None


@pytest.mark.parametrize('content', ['{', '[]', '{"version": 2, "mode": "on", "devices": []}',
                                     '{"version": 1, "mode": "maybe", "devices": []}',
                                     '{"version": 1, "mode": "on", "devices": [{"entity": "switch.x"}]}',
                                     '{"version": 1, "mode": "on", "devices": [], "extra": 1}'])
def test_a_damaged_file_turns_the_area_off_and_is_not_overwritten(tmp_path, content):
    (tmp_path / FILE).write_text(content, encoding='utf-8')
    control = ClimateControl(tmp_path, FakeHA({}))
    assert (control.mode, control.devices, control.storage_error) == ('off', [], 'storage_invalid')
    assert (tmp_path / FILE).read_text(encoding='utf-8') == content
    assert control.step(NOW, 1.0, [], None, True)['storage_error'] is True


def test_an_invalid_mode_is_rejected_with_its_field(tmp_path):
    control = ClimateControl(tmp_path, FakeHA({}))
    with pytest.raises(BackendError) as caught:
        control.set_mode('auto')
    assert (caught.value.reason, caught.value.fields) == ('invalid_mode', ['mode'])
    assert not (tmp_path / FILE).exists()


def test_a_mode_that_cannot_be_saved_is_not_taken(tmp_path, monkeypatch):
    control = ClimateControl(tmp_path, FakeHA({}))
    monkeypatch.setattr(control.storage, 'save', lambda *args: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):
        control.set_mode('on')
    assert control.mode == 'off'


def test_switching_the_mode_forgets_what_the_other_mode_decided(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    plant.cycle(power=1500.0)
    plant.control.set_mode('on')
    plant.ha.rows[ROOM] = sensor(21.4)
    plant.cycle(1, power=300.0)
    # No simulated 24 K is held: the first real decision is the plan's own.
    assert plant.services() == [('set_temperature', {'temperature': 22.0})]


def test_changed_devices_drop_the_state_of_removed_ones_and_reject_duplicates(tmp_path):
    plant = Plant(tmp_path)
    with pytest.raises(BackendError):
        plant.control.set_devices([DEVICE, DEVICE])
    assert [device['entity'] for device in plant.control.devices] == [LIVING]
    plant.cycle(power=1500.0)
    plant.control.set_devices([])
    assert plant.control.runtime == {}


def test_the_choices_for_the_panel_list_the_heating_capable_units_and_the_sensor_default(tmp_path):
    plant = Plant(tmp_path)
    states = {**plant.ha.rows, 'climate.cooler': climate(), 'sensor.room': {**sensor(20.0), 'attributes': {
        'device_class': 'temperature', 'unit_of_measurement': '°C'}}}
    view = plant.control.load_view(states, {'room_temperature_entity': 'sensor.room'})
    assert [row['entity'] for row in view['candidates']['climate']] == ['climate.cooler', LIVING]
    assert [row['configured'] for row in view['candidates']['climate']] == [False, True]
    assert (view['defaults']['room_entity'], view['mode']) == ('sensor.room', 'on')
    assert FAN_MODES[-1] in view['candidates']['climate'][1]['fan_modes']


# The electrical plan power ------------------------------------------------------------------------------
def test_the_thresholds_are_measured_on_the_planned_electrical_power_not_on_the_heat(tmp_path):
    # EOS plans 3000 W of heat for 500 W of electrical input: the heat alone would be a boost.
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=19.5)
    plant.cycle(thermal=plan(3000.0, electric_w=500.0, at=NOW))
    assert plant.services() == [('set_temperature', {'temperature': 21.0})]           # plan_hold: floor(20.4) + 1 K
    assert (plant.device()['plan_w'], plant.device()['plan_basis']) == (500, 'electric')
    plant.cycle(COMMAND_GAP_S // 60 + 1, thermal=plan(3000.0, electric_w=1500.0, at=NOW + timedelta(minutes=3)))
    assert plant.services()[-1] == ('set_temperature', {'temperature': 24.0})         # plan_boost: floor(20.4) + 4 K
    assert plant.device()['wanted']['reason'] == 'plan_boost'


def test_without_the_electrical_series_the_heat_plan_decides_and_the_panel_says_so(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    plant.cycle(thermal=plan(1500.0, at=NOW))
    device = plant.device()
    assert (device['plan_w'], device['plan_basis'], device['wanted']['reason']) == (1500, 'heat', 'plan_boost')
    later = DOWN_STEP_S // 60 + 1                       # the set point falls only after the step interval
    plant.cycle(later, thermal=plan(1500.0, electric_w=100.0, at=NOW + timedelta(minutes=later)))
    assert (plant.device()['plan_basis'], plant.device()['wanted']['reason']) == ('electric', 'plan_down_step')
    plant.cycle(1, thermal=[])
    assert plant.device()['plan_basis'] is None


def test_the_electrical_plan_power_is_shared_between_the_devices_by_rated_power(tmp_path):
    plant = two_devices(tmp_path)
    plant.cycle(thermal=plan(9000.0, electric_w=3000.0, at=NOW))
    assert [(device['plan_w'], device['plan_basis']) for device in plant.control.view['devices']] == [(1500, 'electric')] * 2


def test_the_rated_power_default_for_new_devices_is_the_eos_heat_source_when_it_is_known(tmp_path):
    plant = Plant(tmp_path)
    states = dict(plant.ha.rows)
    for known in (1500, 1499.6, '2500'):
        view = plant.control.load_view(states, {}, known)
        assert view['defaults']['nominal_source'] == 'eos' and view['defaults']['device']['nominal_w'] == float(known)
    for unknown in (None, 0, -300, 299, 20001, 1e9, True, 'x', float('nan'), []):
        view = plant.control.load_view(states, {}, unknown)
        assert (view['defaults']['nominal_source'], view['defaults']['device']['nominal_w']) == ('default', 2000.0)
    assert plant.control.load_view(states, {})['defaults']['nominal_source'] == 'default'


# Comfort protection --------------------------------------------------------------------------------------
def cold(plant, minutes, room, *, power=0.0, minimum=20.0, target=21.0):
    """A cycle with the room at ``room`` and a plan of ``power`` whose room minimum is ``minimum``."""
    plant.ha.rows[ROOM] = sensor(room, at=NOW + timedelta(minutes=plant.minutes + minutes))
    return plant.cycle(minutes, thermal=plan(power, target, at=NOW + timedelta(minutes=plant.minutes + minutes), minimum_c=minimum))


def test_a_room_below_the_plan_minimum_is_heated_whatever_power_is_planned_and_released_above_it(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=16.0)
    cold(plant, 0, 20.5)
    assert plant.services() == [('set_temperature', {'temperature': 16.0})] or plant.services() == []
    plant.ha.calls.clear()
    # 19.7 K is below 20.0 - 0.2: heating with the reheat gap although the plan asks for no heat.
    cold(plant, 3, 19.7)
    assert plant.services() == [('set_temperature', {'temperature': 22.0})]
    device = plant.device()
    assert (device['protecting'], device['wanted']['reason'], device['wanted']['kind']) == (True, 'comfort_protection', 'plan')
    # Still protected between the limit and the minimum, even at 20.0 ...
    plant.ha.calls.clear()
    for room in (19.9, 19.99):
        cold(plant, 3, room)
        assert plant.device()['protecting'] is True
    assert plant.ha.calls == []
    cold(plant, 3, 20.0)
    assert plant.device()['protecting'] is True      # the minimum itself is not yet "above" it
    # ... and released when the room is above the minimum: back to the hold value.
    plant.ha.calls.clear()
    cold(plant, 3, 20.1)
    assert plant.device()['protecting'] is False and plant.device()['wanted']['reason'] == 'no_heat_planned'
    assert plant.services() == [('set_temperature', {'temperature': 16.0})]


def test_comfort_protection_switches_an_idle_unit_on(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(state='off', temperature=16.0)
    cold(plant, 0, 20.5)
    assert (plant.device()['status'], plant.ha.calls) == ('idle_off', [])           # warm enough: it stays off
    cold(plant, 3, 19.5)
    assert plant.services() == [('set_hvac_mode', {'hvac_mode': 'heat'}), ('set_temperature', {'temperature': 22.0})]


def test_a_room_hovering_at_the_limit_does_not_toggle_the_set_point(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=16.0)
    cold(plant, 0, 19.79)
    wrote = len(plant.ha.calls)
    for room in (19.81, 19.79, 19.95, 19.85, 19.9, 19.99, 19.82):
        cold(plant, 3, room)
        assert plant.device()['protecting'] is True and plant.device()['wanted']['setpoint_c'] == 22.0
    assert len(plant.ha.calls) == wrote


def test_trial_operation_records_the_protection_and_writes_nothing(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    view = cold(plant, 0, 19.5)['devices'][0]
    assert (view['status'], view['protecting'], view['wanted']['reason'], view['wanted']['setpoint_c']) == (
        'shadow', True, 'comfort_protection', 22.0)
    assert plant.ha.calls == []


def test_without_a_plan_the_manual_set_point_holds_even_in_a_cold_room(tmp_path):
    plant = Plant(tmp_path)
    plant.ha.rows[LIVING] = climate(temperature=16.0)
    cold(plant, 0, 19.0)
    plant.ha.calls.clear()
    plant.cycle(1, thermal=[])
    view = plant.device()
    assert (view['protecting'], view['wanted']['reason'], view['wanted']['setpoint_c']) == (False, 'no_plan', 21.0)


def test_a_plan_without_a_room_minimum_does_not_protect(tmp_path):
    plant = Plant(tmp_path, mode='shadow')
    rows = [{key: value for key, value in row.items() if key != 'room_min'} for row in plan(0.0, at=NOW)]
    plant.ha.rows[ROOM] = sensor(15.0)
    plant.cycle(thermal=rows)
    assert plant.device()['protecting'] is False and plant.device()['wanted']['reason'] == 'no_heat_planned'


def test_the_margin_is_a_setting_of_the_device(tmp_path):
    plant = Plant(tmp_path, mode='shadow', devices=[{**DEVICE, 'comfort_margin_k': 1.0}])
    assert cold(plant, 0, 19.1)['devices'][0]['protecting'] is False
    assert cold(plant, 1, 18.9)['devices'][0]['protecting'] is True


def test_the_protection_is_logged_with_the_reason_change_only_once(tmp_path, caplog):
    plant = Plant(tmp_path, mode='shadow')
    with caplog.at_level(logging.INFO):
        for room in (20.5, 19.5, 19.6, 19.7, 20.5):
            cold(plant, 1, room)
    reasons = [record.args[-1] for record in caplog.records if 'Climate device decision' in record.getMessage()]
    assert reasons == ['no_heat_planned', 'comfort_protection', 'no_heat_planned']
