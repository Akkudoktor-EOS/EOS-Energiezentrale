"""EOS planned by another tool: the controller only reads the plan and writes nothing to EOS."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from custom_components.eos_energiezentrale.energy.eos.setup import EOSSetup
from custom_components.eos_energiezentrale.energy.eos import guided
from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError
from custom_components.eos_energiezentrale.energy.views.status import view_state
from helpers.common import NOW, instruction
from helpers.controller import case, reading, state, tick  # noqa: F401 (fixture)

WRITES = ('put_measurement', 'set_battery_limits', 'set_vehicle_charging_limits', 'set_vehicle_goal', 'set_home_appliances')


def external(case, mode='FORCED_CHARGE', factor=.5, vehicle_soc=True):
    """An EOS that fails the test on any write; its plan orders the vehicle without any goal."""
    for name in WRITES:
        setattr(case.eos, name, Mock(side_effect=AssertionError(f'{name} must not be called')))
    case.eos.measurement_keys.return_value = frozenset({'battery1-soc-factor', 'ev1-soc-factor'})
    case.config.options['eos_planning'] = 'external'
    if not vehicle_soc:
        case.config.options['car_soc_entity'] = ''
    case.mode, case.factor = mode, factor
    case.app.set_armed(True)


def run_cycles(case, seconds, box, soc=True):
    view = None
    for offset in seconds:
        now = NOW + timedelta(seconds=offset)
        states = case.states(when=now)
        if not soc:
            states.pop('sensor.soc')
        case.ha.states.return_value = states
        case.box.read.return_value = replace(box, sample=now)
        case.eos.plan.return_value = case.plan(now, case.mode, case.factor)
        case.app.tick(now, offset)
        view = view_state(case.app.snapshot(now), now)
    return view


def test_a_simulated_day_with_battery_vehicle_and_plan_writes_nothing(case):
    external(case)
    view = run_cycles(case, range(0, 3600, 60), reading())
    # The plan is read (polled) all along and no write is attempted: a write would have failed the test.
    assert case.eos.plan.call_count > 10
    assert case.app.errors.get('eos_measurements') is None and view['errors'] == {}
    assert 'eos_planning' in view and view['eos_planning'] == 'external'


def test_the_vehicle_charges_from_a_forced_charge_instruction_without_goal_or_confirmation(case):
    external(case)
    view = run_cycles(case, range(0, 300, 15), reading())
    case.box.charge.assert_called()
    assert view['vehicle_planning'] is None
    assert view['control_status'] == 'active'
    assert view['battery_limits_status'] == 'unmanaged'
    assert not {'goal', 'battery_limits', 'vehicle_limits'} & set(view['errors'])


def test_own_mode_still_writes_measurements_and_limits_to_eos(case):
    case.eos.measurement_keys.return_value = frozenset({'battery1-soc-factor', 'ev1-soc-factor'})
    case.app.set_armed(True)
    view = None
    for offset in range(0, 60, 15):
        now = NOW + timedelta(seconds=offset)
        case.ha.states.return_value = case.states(when=now)
        case.box.read.return_value = replace(reading(), sample=now)
        case.app.tick(now, offset)
        view = view_state(case.app.snapshot(now), now)
    assert view['eos_planning'] == 'own'
    assert case.eos.put_measurement.called and case.eos.set_vehicle_charging_limits.called


def test_the_vehicle_charges_by_plan_without_any_vehicle_soc(case):
    external(case, vehicle_soc=False)
    run_cycles(case, range(0, 300, 15), reading(), soc=False)
    case.box.charge.assert_called()


def test_non_export_charges_from_pv_without_the_goal_guard(case):
    external(case, mode='NON_EXPORT', factor=1)
    # The vehicle is above the local goal; it does not matter, the goal lives in the other tool.
    case.config.daily = daily_settings({'target_soc': 30}, 20)
    spy = case.app.control_vehicle = Mock(wraps=case.app.control_vehicle)
    run_cycles(case, range(0, 300, 15), reading())
    assert any(call.args[3] is True for call in spy.call_args_list)  # the PV flag


def test_without_a_plan_the_vehicle_waits_for_the_plan_not_for_a_goal(case):
    external(case)
    assert case.app.vehicle_plan_ready(NOW) is False
    assert case.app.vehicle_planning_state(NOW) == 'plan_pending'


def test_late_charging_and_the_fallback_are_off(case):
    external(case)
    case.app.late_decision = Mock(side_effect=AssertionError('late charging belongs to the other tool'))
    spy = case.app.fallback_decision = Mock(wraps=case.app.fallback_decision)
    run_cycles(case, range(0, 60, 15), reading())
    assert spy.call_args_list and all(call.args[3] is False for call in spy.call_args_list)
    assert case.app.live['late_charging']['state'] == 'off' and case.app.live['plan_fallback'] == 'off'


def test_the_status_says_the_plan_is_only_read(case):
    external(case)
    view = run_cycles(case, [0], reading())
    notice = next(item for item in view['notices'] if item['code'] == 'eos_external_planning')
    assert (notice['severity'], notice['message']) == ('info', 'notice.eos_external_planning')


def test_the_client_refuses_every_write_when_it_is_told_the_eos_is_external():
    eos = EOS('http://eos:8503', external=True)
    calls = (lambda: eos.put_measurement('k', 1.0, NOW), lambda: eos.set_battery_limits('b', 10, 90),
             lambda: eos.set_vehicle_charging_limits('v', 3000, 1500, (1,), True),
             lambda: eos.set_vehicle_goal('v', 80, NOW), lambda: eos.set_home_appliances(set(), {}))
    for call in calls:
        with pytest.raises(BackendError) as refused:
            call()
        assert refused.value.reason == 'eos_external_planning'


def test_the_guided_setup_is_refused_before_anything_is_read_or_written():
    eos = EOS('http://eos:8503', external=True)
    setup = EOSSetup(eos)
    hardware = []
    # The heat pump history is written to EOS too.
    history = {'room': [(NOW, 21.0)], 'outdoor': [(NOW, 5.0)]}
    for call in (lambda: setup.preview({}, hardware), lambda: setup.apply('token', hardware),
                 lambda: setup.send_heat_history(history, NOW - timedelta(hours=1), NOW)):
        with pytest.raises(BackendError) as refused:
            call()
        assert refused.value.reason == 'eos_external_planning'
    result = guided.run(setup, eos.url, hardware, {}, {})
    assert result['valid'] is False and result['reasons'] == ['eos_external_planning']
