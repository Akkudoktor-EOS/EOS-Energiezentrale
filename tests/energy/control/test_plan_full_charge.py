"""A periodic full charge of EOS may exceed the maximum SoC set here."""
from datetime import timedelta
import logging
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from helpers.common import NOW, instruction
from helpers.controller import FleetCase, case, reading  # noqa: F401 (fixture)

PLAN = 'plan-ohmrakel42@1'


def solution(*soc, plan=PLAN, started=NOW):
    """An hourly solution from ``NOW`` on; ``soc`` are the planned percentages at the slot starts.

    ``started`` is the begin of the EOS run, None for a solution that does not name it.
    """
    return {'algorithm': 'OHMRAKEL42', 'solution': {'data': {
        (NOW + timedelta(hours=hour)).isoformat(): {'battery1_soc_factor': value / 100} for hour, value in enumerate(soc)}},
        'native': {'energy_management_plan_id': plan, 'start_datetime': NOW.isoformat(), 'generated_at': NOW.isoformat(),
                   'interval_seconds': 3600, 'vehicle_ids': [], 'storage_limits': {},
                   **({'observation_datetime': started.isoformat()} if started else {})}}


def cycle(case, *soc, now_soc=90, confirmed=True, mode='FORCED_CHARGE', plan=PLAN, started=NOW, maximum=90):
    """One control cycle with a storage at ``now_soc`` % and the plan ``soc``; returns the command."""
    case.config.daily.update(battery_max_soc=maximum)
    case.app.battery_limits_confirmed = case.app.battery_limits_request() if confirmed else None
    case.battery.driver.uses_dispatch_context = True
    case.battery.read.return_value = BatteryReading(now_soc, 0, 0)
    case.box.read.return_value = reading(sample=NOW)
    case.eos.solution = Mock(return_value=solution(*soc, started=started))
    case.eos.plan.return_value = {'id': plan, 'generated_at': NOW.isoformat(), 'instructions': [
        instruction(NOW - timedelta(minutes=5), mode, 1.),
        {**instruction(NOW - timedelta(minutes=5), 'IDLE'), 'resource_id': 'ev1'}]}
    case.app.apply_eos_forecast(solution(*soc, started=started), NOW)
    case.app.set_armed(True)
    case.app.tick(NOW, 0)
    return case.battery.apply.call_args.args[0]


def test_a_due_full_charge_goes_on_above_the_maximum(case):
    command = cycle(case, 88, 95, 100, 98)
    assert (command.mode, command.charge_w, command.max_soc) == ('grid_charge', 4760, 100)
    # The raised maximum does not displace the import limit for a storage that regulates the grid itself.
    assert command.grid_target_w == case.config.options['grid_limit_w']


def test_pv_may_complete_the_full_charge(case):
    command = cycle(case, 88, 95, 100, 98, mode='NON_EXPORT')
    assert (command.mode, command.charge_w, command.max_soc) == ('block_discharge', 4760, 100)


def test_a_full_storage_is_kept_full_while_eos_holds_it(case):
    command = cycle(case, 100, 100, 100, now_soc=99.5, mode='NON_EXPORT')
    assert (command.charge_w, command.max_soc) == (4760, 100)


@pytest.mark.parametrize('target, now_soc', [(95, 94), (98, 97)])
def test_a_full_charge_with_a_lower_target_is_held_too(case, target, now_soc):
    """EOS keeps charging until the full charge is reported as done (full_charge_completion)."""
    command = cycle(case, target, target, target, now_soc=now_soc)
    assert (command.mode, command.charge_w, command.max_soc) == ('grid_charge', 4760, target)
    assert cycle(case, target, target, target, now_soc=target).charge_w == 0


@pytest.mark.parametrize('soc, values', [
    ((95, 95, 95), {'mode': 'NON_EXPORT'}),                          # only resting above the maximum
    ((95, 95, 95), {'mode': 'SELF_CONSUMPTION'}),
    ((95, 95, 95), {'confirmed': False}),                            # held, but EOS may not know the maximum
    ((90, 90, 90), {}),                                              # held at the maximum
    ((85, 90, 90), {}),                                              # an ordinary plan
    ((90, 90, 95, 100), {}),                                         # the full charge starts in a later slot
    ((97, 93, 90), {}),                                              # discharging after a full charge
    ((88, 95, 100), {'confirmed': False}),                           # EOS may not know the maximum
    ((88, 95, 100), {'started': NOW - timedelta(seconds=1)}),        # the run began before EOS knew it
    ((88, 95, 100), {'started': None}),                              # the begin of the run is unknown
    ((88, 95, 100), {'plan': 'plan-ohmrakel42@2'}),                  # the solution belongs to another plan
    ((88, 95, 100), {'plan': None}),
])
def test_otherwise_the_maximum_stays_the_limit(case, soc, values):
    command = cycle(case, *soc, **values)
    assert (command.charge_w, command.max_soc) == (0, 90)


class TestSeveralVehicles(FleetCase):
    def test_the_shared_storage_follows_the_full_charge_too(self):
        app, ha, _, _ = self.setup_fleet()
        app.config.daily.update(battery_max_soc=60)  # The storage reports 60 %.
        app.battery_limits_confirmed = app.battery_limits_request()
        app.config.eos.plan.return_value.update(id=PLAN)
        app.config.eos.solution.return_value = solution(60, 80, 100)
        app.set_armed(True)
        app.tick(NOW, 0)
        app.apply_eos_forecast(solution(60, 80, 100), NOW)
        app.tick(NOW + timedelta(seconds=20), 20)
        assert app.battery_driver.apply.call_args.args[0].charge_w == 4760
        assert app.storage_log.logged is not None and 'max_soc' not in app.storage_log.logged
        app.apply_eos_forecast(solution(60, 60, 60), NOW)
        app.tick(NOW + timedelta(seconds=40), 40)
        assert app.battery_driver.apply.call_args.args[0].charge_w == 0


def test_a_lowered_maximum_applies_at_once(case):
    assert cycle(case, 88, 95, 100).max_soc == 100
    # EOS has not confirmed the new maximum yet.
    assert cycle(case, 88, 95, 100, maximum=80, confirmed=False).max_soc == 80


def test_a_damaged_solution_never_raises_the_maximum(case):
    for damaged in ({}, {'algorithm': 'OHMRAKEL42', 'native': None}, {'algorithm': 'OHMRAKEL42', 'native': {
            'interval_seconds': 'x', 'energy_management_plan_id': PLAN}}):
        assert cycle(case, 88, 95, 100).max_soc == 100
        case.app.eos_charge_slots = {'plan': None, 'started': None, 'slots': []}
        case.app.apply_eos_forecast(damaged, NOW)
        case.app.tick(NOW + timedelta(seconds=1), 1)
        assert case.battery.apply.call_args.args[0].max_soc == 90


def new_plan(case, number, when, mode='FORCED_CHARGE'):
    case.app.apply_eos_plan({'id': f'plan-ohmrakel42@{number}', 'generated_at': when.isoformat(), 'instructions': [
        instruction(NOW - timedelta(minutes=5), mode, 1.),
        {**instruction(NOW - timedelta(minutes=5), 'IDLE'), 'resource_id': 'ev1'}]}, when)


def new_solution(case, number, when, *soc, started=None):
    case.app.apply_eos_forecast(solution(*soc, plan=f'plan-ohmrakel42@{number}', started=started or when), when)


def later(case, seconds, now_soc):
    """The command ``seconds`` after ``NOW``, with fresh readings."""
    now = NOW + timedelta(seconds=seconds)
    case.ha.states.return_value = case.states(when=now)
    case.battery.read.return_value = BatteryReading(now_soc, 0, 0, now, now, now)
    case.box.read.return_value = reading(sample=now)
    case.app.tick(now, seconds)
    return case.battery.apply.call_args.args[0]


def polled(case, *soc, **values):
    """As ``cycle``, but plan and solution arrive on their own afterwards, as in Home Assistant."""
    case.app.external_eos_polling = True
    new_plan(case, 1, NOW, values.get('mode', 'FORCED_CHARGE'))
    return cycle(case, *soc, **values)


@pytest.mark.parametrize('first, second', [(new_plan, new_solution), (new_solution, new_plan)])
def test_new_plans_do_not_interrupt_the_full_charge(case, first, second):
    """Plan and solution are read separately, so for a moment they belong to different runs."""
    assert polled(case, 88, 95, 100, 98, now_soc=94).mode == 'grid_charge'
    for number, start in enumerate(range(300, 1500, 300), 2):
        for seconds, change in ((start - 10, None), (start, first), (start + 10, second)):
            when = NOW + timedelta(seconds=seconds)
            if change:
                change(case, number, when, *((88, 95, 100, 98) if change is new_solution else ()))
            command = later(case, seconds, 94)
            assert (command.mode, command.charge_w, command.max_soc) == ('grid_charge', 4760, 100)


def test_a_new_plan_without_its_solution_ends_the_full_charge_after_two_minutes(case):
    polled(case, 88, 95, 100, now_soc=94)
    new_plan(case, 2, NOW + timedelta(seconds=10))
    assert [later(case, seconds, 94).max_soc for seconds in (10, 60, 120, 121, 130)] == [100, 100, 100, 90, 90]


def test_a_new_plan_never_extends_the_slot_of_the_full_charge(case):
    polled(case, 88, 95, 95, now_soc=94)
    new_plan(case, 1, NOW + timedelta(minutes=59))
    assert later(case, 3590, 94).max_soc == 95
    new_plan(case, 2, NOW + timedelta(seconds=3595))
    assert later(case, 3595, 94).max_soc == 95
    assert later(case, 3600, 94).max_soc == 90


def test_a_run_from_before_eos_was_corrected_no_longer_raises_the_maximum(case):
    """EOS held another maximum, e.g. changed there: its plan may exceed the setting only for that."""
    polled(case, 88, 95, 100, now_soc=94)
    case.app.config.battery_limits_managed = True
    for seconds, corrected, expected in ((60, False, 100), (120, True, 90)):
        case.eos.set_battery_limits.return_value = corrected
        case.app.sync_battery_limits(NOW + timedelta(seconds=seconds), seconds, force=True)
        assert later(case, seconds, 94).max_soc == expected
    new_plan(case, 2, NOW + timedelta(seconds=130))
    new_solution(case, 2, NOW + timedelta(seconds=130), 88, 95, 100)
    assert later(case, 130, 94).max_soc == 100


@pytest.mark.parametrize('gap', ['write unconfirmed', 'maximum changed and restored'])
def test_a_gap_in_the_confirmation_counts_also_while_control_is_off(case, gap):
    """No control cycle sees the gap; a run from within it must not raise the maximum afterwards."""
    polled(case, 88, 90, 90, now_soc=88)
    case.app.config.battery_limits_managed = True
    case.app.set_armed(False)
    sync, answer = case.app.sync_battery_limits, case.eos.set_battery_limits
    when = NOW + timedelta(seconds=10)
    if gap == 'write unconfirmed':
        answer.side_effect = ConnectionResetError()  # EOS held 100 %, the read after the write failed.
        sync(NOW + timedelta(seconds=20), 20, force=True)
        answer.side_effect = None
    else:
        case.config.daily.update(battery_max_soc=100)
        answer.return_value = True
        sync(NOW + timedelta(seconds=5), 5, force=True)
        case.config.daily.update(battery_max_soc=90)
    new_plan(case, 2, when)
    new_solution(case, 2, when, 88, 95, 100)
    answer.return_value = False
    sync(NOW + timedelta(seconds=30), 30, force=True)
    case.app.set_armed(True)
    command = later(case, 40, 92)
    assert (command.charge_w, command.max_soc) == (0, 90)
    new_plan(case, 3, NOW + timedelta(seconds=50))
    new_solution(case, 3, NOW + timedelta(seconds=50), 88, 95, 100)
    assert later(case, 50, 92).max_soc == 100


def test_the_solution_of_the_new_plan_decides_at_once(case):
    polled(case, 88, 95, 100, now_soc=94)
    when = NOW + timedelta(seconds=10)
    new_plan(case, 2, when)
    assert later(case, 10, 94).max_soc == 100
    new_solution(case, 2, when, 88, 90, 90)
    assert later(case, 20, 94).max_soc == 90


def test_a_run_begun_before_the_maximum_was_lowered_does_not_raise_it(case):
    """EOS reads the limits at the begin of a run; the plan is only generated at its end."""
    polled(case, 80, 90, 90, now_soc=82, mode='NON_EXPORT')
    case.config.daily.update(battery_max_soc=80)
    case.app.battery_limits_confirmed = case.app.battery_limits_request()
    assert later(case, 10, 82).max_soc == 80
    when = NOW + timedelta(seconds=60)
    new_plan(case, 2, when, 'NON_EXPORT')
    new_solution(case, 2, when, 80, 90, 90, started=NOW + timedelta(seconds=5))
    command = later(case, 60, 82)
    assert (command.charge_w, command.max_soc) == (0, 80)


def test_lowering_the_maximum_ends_the_full_charge_while_the_solution_is_missing(case):
    polled(case, 88, 95, 100, now_soc=94)
    new_plan(case, 2, NOW + timedelta(seconds=10))
    assert later(case, 10, 94).max_soc == 100
    case.config.daily.update(battery_max_soc=80)
    case.app.battery_limits_confirmed = case.app.battery_limits_request()
    assert later(case, 20, 94).max_soc == 80


def test_a_lost_confirmation_ends_the_full_charge_until_eos_plans_with_the_next_one(case):
    polled(case, 88, 95, 100, now_soc=94)
    case.app.battery_limits_confirmed = None
    assert later(case, 10, 94).max_soc == 90
    new_plan(case, 2, NOW + timedelta(seconds=20))
    new_solution(case, 2, NOW + timedelta(seconds=20), 88, 95, 100)
    assert later(case, 20, 94).max_soc == 90
    # Confirmed again: EOS made this plan before.
    case.app.battery_limits_confirmed = case.app.battery_limits_request()
    assert later(case, 30, 94).max_soc == 90
    new_plan(case, 3, NOW + timedelta(seconds=40))
    new_solution(case, 3, NOW + timedelta(seconds=40), 88, 95, 100)
    assert later(case, 40, 94).max_soc == 100


def test_the_log_names_no_cut_during_the_full_charge(case, caplog):
    caplog.set_level(logging.INFO)
    assert polled(case, 88, 95, 100, 98, now_soc=94).mode == 'grid_charge'
    assert 'mode=grid_charge charge=allowed discharge=blocked cut=none' in caplog.text


def test_the_log_names_the_import_limit_that_cuts_the_full_charge(case, caplog):
    caplog.set_level(logging.INFO)
    case.config.options['grid_limit_w'] = 1
    polled(case, 88, 95, 100, 98, now_soc=94)
    assert 'cut=import_limit' in caplog.text


def test_the_log_names_the_maximum_without_a_full_charge(case, caplog):
    caplog.set_level(logging.INFO)
    polled(case, 88, 90, 90, now_soc=94)
    assert 'cut=max_soc' in caplog.text
