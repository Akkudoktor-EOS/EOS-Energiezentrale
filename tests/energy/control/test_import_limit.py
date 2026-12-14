"""The grid import limit holds for storage charging and vehicles together."""
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.control.fleet import MeterOnlyBattery
from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from custom_components.eos_energiezentrale.energy.control.storage_power import StoragePower
from custom_components.eos_energiezentrale.energy.model.domain import (
    current_for_power, within_import_limit,
)
from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.vehicles.limits import current_steps
from helpers.common import NOW, instruction
from helpers.controller import case, reading  # noqa: F401 (fixture)

MONOTONIC = 'custom_components.eos_energiezentrale.energy.control.controller.monotonic'


@pytest.mark.parametrize('grid, charge, reserved, expected', [
    (12000, 0, 0, BatteryCommand('grid_charge', 4760)),
    (17000, 0, 0, BatteryCommand('grid_charge', 200)),
    # What the storage already draws is its own and stays available to it.
    (17000, 3000, 0, BatteryCommand('grid_charge', 3200)),
    (12000, 0, 3680, BatteryCommand('grid_charge', 1500)),
    (17240, 0, 0, BatteryCommand('limits')),
    (None, 0, 0, BatteryCommand('limits')),
])
def test_grid_charging_only_uses_what_other_loads_leave(grid, charge, reserved, expected):
    assert within_import_limit(BatteryCommand('grid_charge', 4760), 17250, grid, 0, charge, reserved) == expected


def test_other_commands_do_not_depend_on_the_import_limit():
    command = BatteryCommand('limits', 4760, 4760)
    assert within_import_limit(command, 17250, 20000, 0, 0) == command


def storage_cycle(case, seconds, grid, charge=0, sample=None):
    now = NOW + timedelta(seconds=seconds)
    case.ha.states.return_value = case.states(grid=grid, when=now)
    case.box.read.return_value = reading(sample=now)
    case.battery.read.return_value = BatteryReading(50, charge, 0, charge_sample=sample)
    case.eos.plan.return_value = {'generated_at': now.isoformat(), 'instructions': [
        instruction(NOW - timedelta(minutes=5), 'FORCED_CHARGE', 1.),
        {**instruction(NOW - timedelta(minutes=5), 'IDLE'), 'resource_id': 'ev1'}]}
    case.app.tick(now, seconds)
    return case.battery.apply.call_args.args[0]


def test_the_controller_keeps_storage_charging_within_the_import_limit(case):
    case.app.set_armed(True)
    assert storage_cycle(case, 0, 17000) == BatteryCommand('grid_charge', 200)
    # A load switched on meanwhile takes its power from the same limit.
    assert storage_cycle(case, 20, 17500, charge=200) == BatteryCommand('limits')


def test_storage_charging_only_rises_after_the_meter_shows_the_last_rise(case):
    case.app.set_armed(True)
    assert storage_cycle(case, 0, 17000).charge_w == 200
    # The storage already reports its power, the grid reading cannot contain it yet.
    assert storage_cycle(case, 5, 17000, charge=200).charge_w == 200
    assert storage_cycle(case, 10, 15000, charge=200).charge_w == 2400


def test_a_vehicle_leaves_room_for_storage_charging_under_way(case):
    case.config.options['grid_limit_w'] = 6000
    case.app.set_armed(True)
    assert storage_cycle(case, 0, 1000).charge_w == 4760
    case.config.daily = daily_settings({'fast': True, 'target_soc': 70}, 20)
    # The storage reports its power before the grid meter does.
    assert storage_cycle(case, 5, 1000, charge=4760).charge_w == 4760
    case.box.charge.assert_not_called()
    # Once the meter shows it, the vehicle gets what the storage leaves.
    case.config.options['grid_limit_w'] = 12000
    storage_cycle(case, 15, 5760, charge=4760)
    case.box.charge.assert_called()


def test_a_discharge_just_stopped_still_lowers_the_grid_reading():
    power, later = StoragePower(), NOW + timedelta(seconds=5)
    power.sending(BatteryCommand('grid_charge', 1000), NOW, NOW, 0, 4000)
    assert power.metered_discharge(0, later) == 4000
    assert power.metered_discharge(0, NOW + timedelta(seconds=10)) == 0


def test_a_command_stays_reserved_until_the_meter_shows_it(case):
    case.config.options['command_settle_s'] = 5
    case.app.begin_cycle(NOW)
    case.app.source_configuration['sources']['grid'] = {'sample': NOW.isoformat()}
    case.app.battery_call(Mock(), BatteryCommand('grid_charge', 4000), {})
    assert case.app.storage_increase(4000, NOW + timedelta(seconds=30)) == 4000
    case.app.source_configuration['sources']['grid'] = {'sample': (NOW + timedelta(seconds=30)).isoformat()}
    assert case.app.storage_increase(3000, NOW + timedelta(seconds=30)) == 0


@pytest.mark.parametrize('grid, expected', [(9000, BatteryCommand('limits')), (4000, None)])
def test_an_overload_ends_grid_charging_also_during_a_held_storage_reading(case, grid, expected):
    case.config.options['grid_limit_w'] = 5000
    case.app.set_armed(True)
    assert storage_cycle(case, 0, 1000).mode == 'grid_charge'
    case.battery.apply.reset_mock()
    case.battery.read.side_effect = TimeoutError()
    case.ha.states.return_value = case.states(grid=grid, when=NOW + timedelta(seconds=15))
    case.app.tick(NOW + timedelta(seconds=15), 15)
    assert 'battery_read' in case.app.read_hold
    assert [call.args[0] for call in case.battery.apply.call_args_list] == ([expected] if expected else [])


def test_a_storage_command_counts_from_when_it_was_sent(case):
    """Wallbox confirmations may take longer than the delay of the grid meter."""
    with patch(MONOTONIC, return_value=100.):
        case.app.begin_cycle(NOW)
    with patch(MONOTONIC, return_value=120.):
        case.app.battery_call(Mock(), BatteryCommand('grid_charge', 4000), {})
    case.app.source_configuration['sources']['grid'] = {'sample': (NOW + timedelta(seconds=15)).isoformat()}
    assert case.app.storage_increase(4000, NOW + timedelta(seconds=25)) == 4000


@pytest.mark.parametrize('maximum', [7, 11, 13, 16, 19, 32])
def test_every_charging_step_of_the_wizard_survives_its_factor(maximum):
    for rate in current_steps(maximum)[1:]:
        assert current_for_power(rate * maximum * 690, 3, 1, maximum) == round(rate * maximum)


def test_a_storage_reading_from_before_a_reduction_frees_no_import():
    power, stop = StoragePower(), NOW + timedelta(seconds=60)
    power.sending(BatteryCommand('grid_charge', 4000), NOW, NOW, 0, 0)
    power.confirmed(BatteryCommand('grid_charge', 4000), NOW)
    power.confirmed(BatteryCommand('limits'), stop)
    power.measured_at = stop
    # However new the grid reading is: the storage still shows its power from before.
    assert power.metered_charge(4000, stop + timedelta(seconds=90)) == 0
    power.measured_at = stop + timedelta(seconds=15)
    assert power.metered_charge(4000, stop + timedelta(seconds=15)) == 4000


@pytest.mark.parametrize('sample, charge_w', [(60, 3200), (20, 200)])
def test_storage_power_is_free_again_with_a_new_reading_of_the_storage(case, sample, charge_w):
    case.app.set_armed(True)
    storage_cycle(case, 0, 17000)
    assert storage_cycle(case, 20, 17500, charge=200) == BatteryCommand('limits')
    command = storage_cycle(case, 60, 17000, charge=3000, sample=NOW + timedelta(seconds=sample))
    assert command == BatteryCommand('grid_charge', charge_w)


def test_a_repeated_storage_command_counts_from_its_confirmation(case):
    case.app.begin_cycle(NOW)
    command = BatteryCommand('grid_charge', 4000)
    with pytest.raises(TimeoutError):
        case.app.battery_call(Mock(side_effect=TimeoutError()), command, {})
    later = NOW + timedelta(seconds=20)
    case.app.begin_cycle(later)
    case.app.battery_call(Mock(), command, {})
    # A grid reading between both attempts cannot contain the charging power.
    assert case.app.storage_power.metered_charge(4000, later) == 0
    assert case.app.storage_power.metered_charge(4000, later + timedelta(seconds=10)) == 4000


def test_a_repeated_command_counts_with_the_power_before_its_last_attempt():
    power, retry = StoragePower(), NOW + timedelta(seconds=15)
    for now, charge, discharge in ((NOW, 2000, 0), (retry, 500, 4000)):
        power.sending(BatteryCommand('grid_charge', 3000, 0), now, now, charge, discharge)
    power.confirmed(BatteryCommand('grid_charge', 3000, 0), retry)
    assert power.metered_charge(3000, retry) == 500
    assert power.metered_discharge(0, retry) == 4000


def test_a_wallbox_reading_from_before_a_stop_frees_no_import(case):
    case.app.begin_cycle(NOW)
    case.app.commanded_car_w = 7000
    case.app.begin_cycle(stop := NOW + timedelta(seconds=60))
    case.app.commanded_car_w = 0
    later = stop + timedelta(seconds=15)
    assert case.app.metered_car(reading(watts=7000, sample=stop), later) == 0
    assert case.app.metered_car(reading(watts=7000, sample=later), later) == 7000


def test_a_restarted_vehicle_is_reserved_like_a_new_release(case):
    case.config.daily = daily_settings({'fast': True, 'target_soc': 70}, 20)
    case.box.restarts = 0
    case.app.set_armed(True)
    storage_cycle(case, 0, 0)
    released = case.app.commanded_car_w
    assert released > 10000

    def cycle(seconds):
        now = NOW + timedelta(seconds=seconds)
        case.ha.states.return_value = case.states(grid=0, when=now)
        box = reading(enabled=True, amps=16, sample=now)
        case.box.read.return_value = box
        case.app.tick(now, seconds)
        return case.app.vehicle_increase(box, now)

    assert cycle(100) == 0
    def restart(*args):
        case.box.restarts += 1
        raise TimeoutError

    # Even unconfirmed, and also when control took over a wallbox that was already released.
    case.box.hold.side_effect, case.box.pause.side_effect = restart, TimeoutError()
    case.app.commanded_car_w = None
    assert cycle(120) == released


def test_a_start_without_an_answer_stays_reserved(case):
    case.config.daily = daily_settings({'fast': True, 'target_soc': 70}, 20)
    case.box.charge.side_effect = case.box.pause.side_effect = TimeoutError()
    case.app.set_armed(True)
    storage_cycle(case, 0, 0)
    assert case.app.errors['wallbox_stop'] == 'StopUnconfirmed'
    assert case.app.vehicle_increase(reading(), NOW + timedelta(seconds=5)) > 10000


def test_a_vehicle_command_counts_from_when_it_was_sent(case):
    """Home Assistant captures its states a little after the cycle began."""
    with patch(MONOTONIC, return_value=100.):
        case.app.begin_cycle(NOW)
    with patch(MONOTONIC, return_value=120.):
        assert case.app.command_time(NOW + timedelta(seconds=1)) == NOW + timedelta(seconds=20)


def test_a_vehicle_of_a_fleet_does_not_confirm_the_shared_storage(case):
    case.app.begin_cycle(NOW)
    case.app.battery_call(Mock(), BatteryCommand('grid_charge', 4000), {})
    case.app.battery_call(MeterOnlyBattery(Mock()).apply, BatteryCommand('grid_charge', 1000), {})
    assert case.app.storage_increase(0, NOW) == 4000


def test_a_rise_after_a_reduction_counts_as_not_measured_yet(case):
    for seconds, watts in ((0, 4000), (75, 1000), (90, 3000)):
        case.app.begin_cycle(NOW + timedelta(seconds=seconds))
        case.app.source_configuration['sources']['grid'] = {'sample': case.app.cycle_at.isoformat()}
        case.app.live = {'battery_charge': 1000}
        case.app.battery_call(Mock(), BatteryCommand('grid_charge', watts), {})
    assert case.app.storage_increase(1000, NOW + timedelta(seconds=90)) == 2000


def test_a_reduction_without_confirmation_keeps_its_reservation(case):
    case.app.begin_cycle(NOW)
    case.app.battery_call(Mock(), BatteryCommand('grid_charge', 4000), {})
    with pytest.raises(TimeoutError):
        case.app.battery_call(Mock(side_effect=TimeoutError()), BatteryCommand('limits'), {})
    assert case.app.storage_increase(0, NOW) == 4000
    case.app.battery_call(Mock(), BatteryCommand('limits'), {})
    assert case.app.storage_increase(0, NOW) == 0


def test_measurements_are_sent_to_eos_only_after_control(case):
    steps = []
    case.battery.apply.side_effect = lambda *_: steps.append('control')
    case.app.sync_eos_measurements = Mock(side_effect=lambda *_: steps.append('eos'))
    case.app.set_armed(True)
    storage_cycle(case, 0, 0)
    assert steps == ['control', 'eos']
