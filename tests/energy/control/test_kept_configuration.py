"""The EOS configuration is kept: only the vehicle goal and its state of charge are sent, on request."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS
from custom_components.eos_energiezentrale.energy.adapters.goal_records import GoalRecords
from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from custom_components.eos_energiezentrale.energy.eos.measurements import MeasurementSync, device_samples
from custom_components.eos_energiezentrale.energy.views.status import view_state
from helpers.common import NOW
from helpers.controller import case, reading  # noqa: F401 (fixture)

VALUES = {'capacity_wh': 60000, 'max_charge_power_w': 11040, 'charge_rates': (0., .5, 1.)}
NEVER = ('set_battery_limits', 'set_vehicle_charging_limits', 'set_home_appliances')


def keep(case, goals=True, values=VALUES):
    for name in NEVER if goals else (*NEVER, 'set_vehicle_goal', 'put_measurements'):
        setattr(case.eos, name, Mock(side_effect=AssertionError(f'{name} must not be called')))
    case.eos.vehicle_values = Mock(return_value=values)
    case.eos.measurement_keys.return_value = frozenset({'battery1-soc-factor', 'ev1-soc-factor'})
    case.config.options.update(eos_planning='keep', eos_vehicle_goals=goals)
    case.config.daily = daily_settings({'schedule': 'once', 'departure': (NOW + timedelta(hours=8)).isoformat(),
                                        'target_soc': 80}, 20)
    case.app.set_armed(True)


def run(case, seconds, planned=True):
    view = None
    for offset in seconds:
        now = NOW + timedelta(seconds=offset)
        case.ha.states.return_value = case.states(when=now)
        case.box.read.return_value = replace(reading(), sample=now)
        plan = case.plan(now, 'FORCED_CHARGE', .5)
        if not planned:
            plan['instructions'] = plan['instructions'][:1]  # Only the storage.
        case.eos.plan.return_value = plan
        case.app.tick(now, offset)
        view = view_state(case.app.snapshot(now), now)
    return view


def codes(view):
    return {notice['code']: notice for notice in view['notices']}


def test_the_goal_and_only_the_vehicle_soc_are_sent(case):
    keep(case)
    view = run(case, range(0, 300, 15))
    resource, target, departure = case.eos.set_vehicle_goal.call_args.args
    assert resource == 'ev1' and target == case.config.daily['target_soc'] and departure is not None
    sent = {key for call in case.eos.put_measurements.call_args_list for key in call.args[0]}
    assert sent and all(key.startswith('ev1-') for key in sent)
    case.box.charge.assert_called()
    assert view['eos_planning'] == 'keep' and view['errors'] == {} and view['vehicle_planning'] is None
    assert 'eos_configuration_kept' in codes(view)


@pytest.mark.parametrize(('goals', 'sent'), ((True, True), (False, None)))
def test_the_real_client_lets_the_vehicle_soc_through_only_with_the_goal_option(goals, sent):
    eos = EOS('http://eos:8503', external=True, vehicle_goals=goals)
    with patch('custom_components.eos_energiezentrale.energy.adapters.eos_api.request', return_value=['ev1-soc-factor']) as request:
        assert MeasurementSync().sync(eos, device_samples('ev1', soc=40), NOW, 0) is sent
    written = [call.kwargs['payload']['data'] for call in request.call_args_list if call.kwargs.get('method') == 'PUT']
    assert written == ([{NOW.isoformat(): {'ev1-soc-factor': .4}}] if goals else [])


def test_the_capacity_of_eos_is_used(case):
    keep(case)
    run(case, (0,))
    assert case.app.config.options['capacity_wh'] == 60000


def test_without_the_goal_option_nothing_is_written(case):
    keep(case, goals=False)
    view = run(case, range(0, 300, 15))
    assert view['errors'] == {}
    case.eos.vehicle_values.assert_not_called()


def test_without_the_goal_option_a_plan_without_the_car_is_complete(case):
    keep(case, goals=False)
    view = run(case, range(0, 900, 15), planned=False)
    assert view['errors'] == {} and 'eos_plan_incomplete' not in codes(view)


@pytest.mark.parametrize('missing', sorted(VALUES))
def test_incomplete_values_pause_the_plan_and_are_named_until_they_are_there(case, missing):
    keep(case, values={**VALUES, missing: None})
    view = run(case, range(0, 200, 15))
    case.eos.set_vehicle_goal.assert_not_called()
    case.box.charge.assert_not_called()
    assert view['vehicle_planning'] == 'limits_pending'
    assert codes(view)['vehicle_limits']['message'] == 'notice.vehicle_values_missing'
    case.eos.vehicle_values.return_value = VALUES
    view = run(case, range(200, 500, 15))
    case.eos.set_vehicle_goal.assert_called()
    assert 'vehicle_limits' not in codes(view)


@pytest.mark.parametrize(('values', 'charged'), ((dict.fromkeys(VALUES), False), (VALUES, True)))
def test_only_a_complete_vehicle_without_a_plan_is_charged_by_the_replacement(case, values, charged):
    keep(case, values=values)
    run(case, range(0, 1500, 15), planned=False)
    assert case.box.charge.called is charged


@pytest.mark.parametrize(('values', 'charged'), ((dict.fromkeys(VALUES), False), (VALUES, True)))
def test_as_late_as_possible_waits_for_the_values_of_eos_too(case, values, charged):
    keep(case, values=values)
    case.config.daily = daily_settings({'charge_plans': [{
        'id': 'work', 'schedule': 'once', 'target_soc': 80, 'late': True,
        'departure': (NOW + timedelta(hours=1)).isoformat()}]}, 20)
    run(case, range(0, 200, 15), planned=False)
    assert case.box.charge.called is charged


def test_a_failed_read_keeps_the_last_values(case):
    keep(case)
    run(case, range(0, 300, 15))
    case.eos.vehicle_values.side_effect = TimeoutError()
    run(case, range(300, 420, 15))
    assert case.app.eos_vehicle == VALUES


def test_a_wallbox_weaker_than_eos_assumes_is_named_with_both_powers(case):
    keep(case, values={**VALUES, 'max_charge_power_w': 22000})
    notice = codes(run(case, range(0, 60, 15)))['vehicle_power_below_eos']
    assert notice['powers_w']['eos'] == 22000 and 0 < notice['powers_w']['wallbox'] < 22000


def test_an_equal_wallbox_is_no_notice(case):
    keep(case, values={**VALUES, 'max_charge_power_w': 3000})
    assert 'vehicle_power_below_eos' not in codes(run(case, range(0, 60, 15)))


def test_without_the_goal_option_the_car_does_not_follow_the_plan(case):
    keep(case, goals=False)
    view = run(case, range(0, 300, 15))
    case.box.charge.assert_not_called()
    assert view['vehicle_planning'] is None


def test_fast_charging_needs_no_goal_option(case):
    keep(case, goals=False)
    case.config.daily = {**case.config.daily, 'fast': True}
    run(case, range(0, 60, 15))
    case.box.charge.assert_called()


def test_other_limits_of_the_wallbox_keep_a_valid_plan(case):
    keep(case)
    assert run(case, range(0, 300, 15))['vehicle_planning'] is None
    now = NOW + timedelta(seconds=300)
    case.ha.states.return_value = case.states(when=now)
    case.box.read.return_value = replace(reading(), sample=now, maximum=10)
    case.app.tick(now, 300)
    assert case.app.vehicle_profile[0] == 6900
    assert case.app.vehicle_planning_state(now) is None


def test_other_values_of_eos_need_a_newer_plan(case):
    keep(case)
    run(case, range(0, 300, 15))
    now = NOW + timedelta(seconds=300)
    case.app.apply_eos_vehicle(dict(VALUES), now)
    assert case.app.vehicle_plan_ready(now)
    case.app.apply_eos_vehicle({**VALUES, 'max_charge_power_w': 22080}, now)
    assert not case.app.vehicle_plan_ready(now)


class VehicleInEOS:
    """An EOS with one vehicle that takes what is written."""
    def __init__(self, maximum):
        self.vehicle = {'device_id': 'ev1', 'min_soc_percentage': 20, 'max_soc_percentage': maximum}

    def request(self, url, *, method='GET', payload=None, **_):
        if method == 'PUT':
            self.vehicle = dict(payload['ev1'])
        return {'devices': {'electric_vehicles': {'ev1': dict(self.vehicle)}}}


@pytest.mark.parametrize(('external', 'maximum', 'goals', 'expected'), (
    (True, 90, (70, 0), (90, 90)),
    (True, 60, (80, 95, 0), (80, 95, 60)),
    (True, 60, (80, 50), (80, 60)),
    (True, None, (70, 0), (None, None)),
    (False, 90, (70, 0), (70, 0)),
))
def test_the_highest_soc_of_eos_is_kept_and_only_raised_for_a_higher_goal(external, maximum, goals, expected):
    backend, found = VehicleInEOS(maximum), []
    eos = EOS('http://eos:8503', external=external, vehicle_goals=True)
    with patch('custom_components.eos_energiezentrale.energy.adapters.eos_api.request', backend.request):
        for goal in goals:
            eos.set_vehicle_goal('ev1', goal, NOW if goal else None)
            assert backend.vehicle['min_soc_percentage'] == goal
            found.append(backend.vehicle['max_soc_percentage'])
    assert tuple(found) == expected


def test_a_highest_soc_changed_in_eos_meanwhile_counts():
    backend = VehicleInEOS(60)
    eos = EOS('http://eos:8503', external=True, vehicle_goals=True)
    with patch('custom_components.eos_energiezentrale.energy.adapters.eos_api.request', backend.request):
        eos.set_vehicle_goal('ev1', 80, NOW)
        backend.vehicle['max_soc_percentage'] = 100
        eos.set_vehicle_goal('ev1', 0, None)
    assert backend.vehicle['max_soc_percentage'] == 100


def client(tmp_path, external=True):
    return EOS('http://eos:8503', external=external, vehicle_goals=True,
               goal_records=GoalRecords(tmp_path / 'vehicle_goals.json'))


@pytest.mark.parametrize('applied', (True, False))
def test_a_lost_answer_and_a_restart_do_not_lose_the_highest_soc(tmp_path, applied):
    backend = VehicleInEOS(60)

    def late(url, *, method='GET', **arguments):
        if method == 'PUT':
            if applied:
                backend.request(url, method=method, **arguments)
            raise TimeoutError
        return backend.request(url, method=method, **arguments)
    target = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
    with patch(target, late), pytest.raises(TimeoutError):
        client(tmp_path).set_vehicle_goal('ev1', 80, NOW)
    with patch(target, backend.request):
        client(tmp_path).set_vehicle_goal('ev1', 80, NOW)
        assert backend.vehicle['max_soc_percentage'] == 80
        assert client(tmp_path).release_vehicle_goal('ev1') is True
        assert (backend.vehicle['min_soc_percentage'], backend.vehicle['max_soc_percentage']) == (0, 60)
        assert client(tmp_path).release_vehicle_goal('ev1') is False


@pytest.mark.parametrize('goal', (80, 0))
def test_leaving_the_default_mode_lets_eos_plan_the_car_again(tmp_path, goal):
    backend = VehicleInEOS(90)
    with patch('custom_components.eos_energiezentrale.energy.adapters.eos_api.request', backend.request):
        client(tmp_path, external=False).set_vehicle_goal('ev1', goal, NOW if goal else None)
        assert client(tmp_path, external=False).release_vehicle_goal('ev1') is True
    assert (backend.vehicle['min_soc_percentage'], backend.vehicle['max_soc_percentage']) == (0, 100)


def test_a_goal_of_somebody_else_is_never_removed(tmp_path):
    backend = VehicleInEOS(90)
    (tmp_path / 'vehicle_goals.json').write_text('[broken', encoding='utf-8')
    with patch('custom_components.eos_energiezentrale.energy.adapters.eos_api.request', backend.request):
        assert client(tmp_path).release_vehicle_goal('ev1') is False
    assert backend.vehicle['min_soc_percentage'] == 20


def test_the_capacity_of_eos_counts_for_the_own_car_of_each_wallbox(case):
    keep(case)
    case.app.car_profiles = {'vehicle': {}, 'second': {}}
    case.app.apply_eos_vehicle(dict(VALUES), NOW)
    assert case.app.config.options['capacity_wh'] == 60000
    case.app.assigned_car = 'second'
    case.app.apply_eos_vehicle({**VALUES, 'capacity_wh': 41000}, NOW)
    assert case.app.config.options['capacity_wh'] == 60000
    case.app.assignment_point, case.app.assigned_car = 'vehicle', 'second'
    case.app.car_profiles = {'vehicle': {'capacity_wh': 77000}, 'second': {'capacity_wh': 41000}}
    case.app.apply_eos_vehicle(dict(VALUES), NOW)
    case.app.apply_car('second')
    case.app.apply_car('vehicle')
    assert case.app.config.options['capacity_wh'] == 60000


@pytest.mark.parametrize('applied', (True, False))
def test_a_second_raise_without_an_answer_keeps_the_first_highest_soc(tmp_path, applied):
    backend = VehicleInEOS(60)

    def late(url, *, method='GET', **arguments):
        if method != 'PUT' or applied:
            answer = backend.request(url, method=method, **arguments)
        if method == 'PUT':
            raise TimeoutError
        return answer
    target = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
    with patch(target, backend.request):
        client(tmp_path).set_vehicle_goal('ev1', 80, NOW)
    for target_soc in (90, 91 if applied else 90):
        with patch(target, late), pytest.raises(TimeoutError):
            client(tmp_path).set_vehicle_goal('ev1', target_soc, NOW)
    with patch(target, backend.request):
        client(tmp_path).set_vehicle_goal('ev1', 90, NOW)
        assert backend.vehicle['max_soc_percentage'] == 90
        client(tmp_path).set_vehicle_goal('ev1', 0, None)
    assert backend.vehicle['max_soc_percentage'] == 60


def test_leaving_the_default_mode_resets_the_limit_of_an_absent_car(tmp_path):
    backend = VehicleInEOS(90)
    with patch('custom_components.eos_energiezentrale.energy.adapters.eos_api.request', backend.request):
        eos = client(tmp_path, external=False)
        eos.set_vehicle_charging_limits('ev1', 11040, 4140, (0., 1.), True)
        assert eos.release_vehicle_goal('ev1') is False and backend.vehicle['max_soc_percentage'] == 90
        eos.set_vehicle_charging_limits('ev1', 11040, 4140, (0.,), False)
        eos.set_vehicle_charging_limits('ev1', 11040, 4140, (0., 1.), True)
        assert backend.vehicle['max_soc_percentage'] == 0
        assert client(tmp_path, external=False).release_vehicle_goal('ev1') is True
    assert backend.vehicle['max_soc_percentage'] == 100


def test_a_removed_vehicle_gets_its_former_limit_back(tmp_path):
    backend = VehicleInEOS(60)
    with patch('custom_components.eos_energiezentrale.energy.adapters.eos_api.request', backend.request):
        client(tmp_path).set_vehicle_goal('ev1', 80, NOW)
        assert client(tmp_path).release_vehicle_goals({'ev1'}) == {} and backend.vehicle['max_soc_percentage'] == 80
        assert client(tmp_path).release_vehicle_goals({'ev2'}) == {}
    assert (backend.vehicle['min_soc_percentage'], backend.vehicle['max_soc_percentage']) == (0, 60)


@pytest.mark.parametrize(('answer', 'failed'), ((TimeoutError(), ['ev1']), ([{'devices': {'electric_vehicles': {}}}], [])))
def test_a_goal_is_remembered_until_it_or_its_vehicle_is_gone(tmp_path, answer, failed):
    target = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
    with patch(target, VehicleInEOS(60).request):
        client(tmp_path).set_vehicle_goal('ev1', 80, NOW)
    with patch(target, side_effect=answer):
        assert list(client(tmp_path).release_vehicle_goals()) == failed
    assert client(tmp_path).goal_records.names('http://eos:8503') == failed


def test_values_lost_while_charging_end_the_planned_charge(case):
    keep(case)
    run(case, range(0, 300, 15))
    case.box.charge.assert_called()
    case.eos.vehicle_values.return_value = {**VALUES, 'charge_rates': None}
    for offset in range(300, 450, 15):
        now = NOW + timedelta(seconds=offset)
        case.ha.states.return_value = case.states(when=now)
        case.box.read.return_value = replace(reading(), sample=now, enabled=True, watts=3000, status='charging')
        case.eos.plan.return_value = case.plan(now, 'FORCED_CHARGE', .5)
        if offset == 375:
            case.box.charge.reset_mock()
        case.app.tick(now, offset)
    case.box.charge.assert_not_called()
