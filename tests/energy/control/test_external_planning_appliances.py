"""Appliances of an EOS that another tool plans: runs follow the RUN instructions of the plan, nothing is created."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.control.appliances import Appliances, validate
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError

ZONE = ZoneInfo('Europe/Berlin')
NOW = datetime(2026, 11, 9, 9, tzinfo=timezone.utc)
SWITCH, RESOURCE = 'switch.dishwasher', 'dishwasher_plan'
CONFIG = {'name': 'Dishwasher', 'kind': 'dishwasher', 'entity': SWITCH, 'energy_wh': 500, 'duration_min': 15,
          'auto': True, 'plan_resource': RESOURCE}


def minutes(value):
    return timedelta(minutes=value)


def plan(generated, *runs, resource=RESOURCE):
    """A plan generated at ``generated`` with a RUN at each given start (OFF 15 minutes later)."""
    rows = [(generated - minutes(1), 'OFF')]
    for start in runs:
        rows += [(start, 'RUN'), (start + minutes(15), 'OFF')]
    return {'id': 'plan-ohmrakel42@1', 'generated_at': generated.isoformat(), 'valid_until': (generated + minutes(55)).isoformat(),
            'instructions': [{'id': f'{resource}@{index}', 'type': 'DDBCInstruction', 'resource_id': resource,
                              'execution_time': when.isoformat(), 'operation_mode_id': mode, 'operation_mode_factor': 1.0}
                             for index, (when, mode) in enumerate(rows)]}


class Home:
    def __init__(self):
        self.states, self.commands = {SWITCH: 'off'}, []

    def state(self, entity):
        return {'state': self.states.get(entity, 'unknown'), 'attributes': {}}

    def execute(self, appliances):
        for command in appliances.take_commands():
            self.commands.append(command.on)
            self.states[command.entity] = 'on' if command.on else 'off'
            appliances.command_done(command, None)


def cycle(appliances, home, current, now):
    appliances.tick(home, current, now)
    home.execute(appliances)
    appliances.tick(home, current, now)


@pytest.fixture
def setup(tmp_path):
    appliances = Appliances(tmp_path, ZONE)
    appliances.load()
    appliances.external = True
    appliances.configure(CONFIG, NOW)
    return appliances, Home()


def run(appliances):
    return appliances.rows[0]['run']


def test_a_planned_run_starts_at_its_time_exactly_once(setup):
    appliances, home = setup
    start = NOW + minutes(10)
    current = plan(NOW, start)
    cycle(appliances, home, current, NOW)
    # The run is the planned one, under the id of the plan; nothing is switched before its time.
    assert (run(appliances)['id'], run(appliances)['earliest']) == (RESOURCE, start.isoformat())
    assert run(appliances)['deadline'] == (start + minutes(15)).isoformat()
    assert home.commands == []
    cycle(appliances, home, current, NOW + minutes(9))
    assert home.commands == []
    cycle(appliances, home, current, start)
    assert home.commands == [True]
    # The device ends it by its time; the same plan never starts it again.
    for offset in range(1, 40):
        cycle(appliances, home, current, start + minutes(offset))
    assert home.commands == [True, False]
    assert appliances.rows[0]['run'] is None
    assert appliances.devices() == {}


def test_a_later_start_moves_the_run(setup):
    appliances, home = setup
    cycle(appliances, home, plan(NOW, NOW + minutes(10)), NOW)
    later = NOW + minutes(30)
    cycle(appliances, home, plan(NOW + minutes(2), later), NOW + minutes(2))
    assert run(appliances)['earliest'] == later.isoformat()
    cycle(appliances, home, plan(NOW + minutes(2), later), NOW + minutes(12))
    assert home.commands == []
    cycle(appliances, home, plan(NOW + minutes(2), later), later)
    assert home.commands == [True]


def test_a_plan_without_the_resource_withdraws_the_run_before_its_start(setup, caplog):
    appliances, home = setup
    start = NOW + minutes(10)
    cycle(appliances, home, plan(NOW, start), NOW)
    assert run(appliances) is not None
    with caplog.at_level('INFO'):
        cycle(appliances, home, plan(NOW + minutes(1), resource='other'), NOW + minutes(1))
    assert run(appliances) is None
    assert appliances.rows[0]['missed'] is None
    assert any('withdrawn' in record.message for record in caplog.records)
    cycle(appliances, home, plan(NOW + minutes(1), resource='other'), start)
    assert home.commands == []


def test_an_unusable_plan_leaves_the_run_as_it_is(setup):
    appliances, home = setup
    cycle(appliances, home, plan(NOW, NOW + minutes(10)), NOW)
    cycle(appliances, home, None, NOW + minutes(1))
    assert run(appliances) is not None


def test_a_new_plan_after_the_run_orders_a_new_one(setup):
    appliances, home = setup
    start = NOW + minutes(5)
    current = plan(NOW, start, NOW + minutes(40))
    for offset in range(0, 30):
        cycle(appliances, home, current, NOW + minutes(offset))
    assert home.commands == [True, False]
    # The second RUN of the old plan is not taken: it was made before the first run ended.
    assert appliances.rows[0]['run'] is None
    newer = plan(NOW + minutes(25), NOW + minutes(45))
    cycle(appliances, home, newer, NOW + minutes(26))
    assert run(appliances)['earliest'] == (NOW + minutes(45)).isoformat()
    cycle(appliances, home, newer, NOW + minutes(45))
    assert home.commands == [True, False, True]


def test_a_run_that_started_is_not_moved_by_the_plan(setup):
    appliances, home = setup
    start = NOW + minutes(1)
    cycle(appliances, home, plan(NOW, start), start)
    assert home.commands == [True]
    cycle(appliances, home, plan(start + minutes(1), resource='other'), start + minutes(2))
    assert run(appliances)['phase'] == 'running'


def test_without_a_plan_resource_nothing_starts_and_the_panel_says_why(tmp_path):
    appliances = Appliances(tmp_path, ZONE)
    appliances.load()
    appliances.external = True
    appliances.configure({**CONFIG, 'plan_resource': ''}, NOW)
    home = Home()
    cycle(appliances, home, plan(NOW, NOW + minutes(1)), NOW + minutes(1))
    assert home.commands == []
    assert appliances.view(None, NOW)[0]['hint'] == 'plan_resource_missing'


def test_requests_and_daily_windows_create_no_runs(setup):
    appliances, home = setup
    with pytest.raises(BackendError) as refused:
        appliances.schedule('dishwasher', NOW)
    assert refused.value.reason == 'eos_external_planning'
    appliances.configure({**CONFIG, 'id': 'dishwasher', 'repeat': 'daily', 'window_start': '08:00', 'window_end': '18:00'}, NOW)
    cycle(appliances, home, None, NOW)
    assert run(appliances) is None


def test_devices_registered_in_eos_stay_empty(setup):
    appliances, home = setup
    cycle(appliances, home, plan(NOW, NOW + minutes(5)), NOW)
    # The run exists for control but is not an EOS device: nothing is written to EOS.
    assert run(appliances) is not None and appliances.published == []


@pytest.mark.parametrize('value', ['', 'a', 'Pv_akku-1.x', 'a' * 64])
def test_plan_resource_accepts_ids_of_eos(value):
    assert validate({**CONFIG, 'plan_resource': value})['plan_resource'] == value


@pytest.mark.parametrize('value', ['_a', 'a b', 'a/b', 'a' * 65, '-x', 5, None])
def test_plan_resource_refuses_other_text(value):
    with pytest.raises(BackendError) as refused:
        validate({**CONFIG, 'plan_resource': value})
    assert refused.value.fields == ['plan_resource']


def test_a_client_without_the_field_keeps_it_and_two_appliances_cannot_share_it(setup):
    appliances, _ = setup
    saved = {key: value for key, value in CONFIG.items() if key != 'plan_resource'}
    appliances.configure({**saved, 'id': 'dishwasher'}, NOW)
    assert appliances.rows[0]['config']['plan_resource'] == RESOURCE
    with pytest.raises(BackendError) as refused:
        appliances.configure({**CONFIG, 'name': 'Other', 'entity': 'switch.other'}, NOW)
    assert refused.value.fields == ['plan_resource']


def test_own_mode_still_registers_runs_in_eos(tmp_path):
    appliances = Appliances(tmp_path, ZONE)
    appliances.load()
    appliances.configure({**CONFIG, 'window_start': '00:00', 'window_end': '00:00'}, NOW)
    appliances.schedule('dishwasher', NOW)
    assert run(appliances)['id'].startswith('dishwasher_') and len(appliances.devices()) == 1


def test_a_shadow_start_of_a_planned_run_is_recorded_once(setup):
    appliances, home = setup
    appliances.configure({**CONFIG, 'id': appliances.rows[0]['config']['id'], 'auto': False, 'shadow': True}, NOW)
    start = NOW + minutes(10)
    current = plan(NOW, start)
    # Within the grace time after the start the same plan must not order the recorded run again.
    for offset in range(0, 16):
        cycle(appliances, home, current, start + minutes(offset) - minutes(1))
    assert home.commands == []
    assert appliances.recorded[appliances.rows[0]['config']['id']]['at'] == start.isoformat()
    assert run(appliances) is None
