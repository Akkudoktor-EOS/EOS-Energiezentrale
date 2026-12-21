"""A periodic full charge of EOS may exceed the maximum SoC set here."""
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from helpers.common import NOW, instruction
from helpers.controller import FleetCase, case, reading  # noqa: F401 (fixture)

PLAN = 'plan-ohmrakel42@1'


def solution(*soc, plan=PLAN):
    """An hourly solution from ``NOW`` on; ``soc`` are the planned percentages at the slot starts."""
    return {'algorithm': 'OHMRAKEL42', 'solution': {'data': {
        (NOW + timedelta(hours=hour)).isoformat(): {'battery1_soc_factor': value / 100} for hour, value in enumerate(soc)}},
        'native': {'energy_management_plan_id': plan, 'start_datetime': NOW.isoformat(), 'generated_at': NOW.isoformat(),
                   'interval_seconds': 3600, 'vehicle_ids': [], 'storage_limits': {}}}


def cycle(case, *soc, now_soc=90, confirmed=True, mode='FORCED_CHARGE', plan=PLAN, generated=NOW, maximum=90):
    """One control cycle with a storage at ``now_soc`` % and the plan ``soc``; returns the command."""
    case.config.daily.update(battery_max_soc=maximum)
    case.app.battery_limits_confirmed = case.app.battery_limits_request() if confirmed else None
    case.battery.driver.uses_dispatch_context = True
    case.battery.read.return_value = BatteryReading(now_soc, 0, 0)
    case.box.read.return_value = reading(sample=NOW)
    case.eos.solution = Mock(return_value=solution(*soc))
    case.eos.plan.return_value = {'id': plan, 'generated_at': generated.isoformat(), 'instructions': [
        instruction(NOW - timedelta(minutes=5), mode, 1.),
        {**instruction(NOW - timedelta(minutes=5), 'IDLE'), 'resource_id': 'ev1'}]}
    case.app.apply_eos_forecast(solution(*soc), NOW)
    case.app.set_armed(True)
    case.app.tick(NOW, 0)
    return case.battery.apply.call_args.args[0]


def test_a_due_full_charge_goes_on_above_the_maximum(case):
    command = cycle(case, 88, 95, 100, 98)
    assert (command.mode, command.charge_w, command.max_soc) == ('grid_charge', 4760, 100)


def test_pv_may_complete_the_full_charge(case):
    command = cycle(case, 88, 95, 100, 98, mode='NON_EXPORT')
    assert (command.mode, command.charge_w, command.max_soc) == ('block_discharge', 4760, 100)


def test_a_full_storage_is_kept_full_while_eos_holds_it(case):
    command = cycle(case, 100, 100, 100, now_soc=99.5, mode='NON_EXPORT')
    assert (command.charge_w, command.max_soc) == (4760, 100)


@pytest.mark.parametrize('soc, values', [
    ((85, 90, 90), {}),                                              # an ordinary plan
    ((90, 90, 95, 100), {}),                                         # the full charge starts in a later slot
    ((97, 93, 90), {}),                                              # discharging after a full charge
    ((88, 95, 100), {'confirmed': False}),                           # EOS may not know the maximum
    ((88, 95, 100), {'generated': NOW - timedelta(minutes=10)}),     # planned before EOS knew it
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
        case.app.eos_charge_slots = {'plan': None, 'slots': []}
        case.app.apply_eos_forecast(damaged, NOW)
        case.app.tick(NOW + timedelta(seconds=1), 1)
        assert case.battery.apply.call_args.args[0].max_soc == 90
