"""When a vehicle that stops just below 100 % counts as full, and when no longer."""
from dataclasses import replace
from datetime import timedelta

import pytest

from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from helpers.common import NOW
import helpers.controller as requirements

IDLE = requirements.wallbox(enabled=True)
CHARGING = requirements.wallbox(watts=7000, status='charging', enabled=True, amps=10)
AWAY = requirements.wallbox(watts=None, status='unavailable')


class Plant:
    """PV charging to 100 %; the vehicle reported 99 %."""

    def __init__(self, case):
        self.case, self.second, self.grid = case, 0, -7000
        self.report(.99)
        case.config.daily = daily_settings({'pv': True, 'pv_target_soc': 100}, 20)
        case.app.set_armed(True)

    def report(self, soc):
        self.soc, self.reported = soc, NOW + timedelta(seconds=self.second)

    def run(self, box, seconds, step=10):
        """Cycles of ``step`` seconds with one wallbox reading (an exception: it cannot be read); the SoC afterwards."""
        for _ in range(seconds // step):
            now = NOW + timedelta(seconds=self.second)
            states = self.case.states(soc=self.soc, grid=self.grid, when=now)
            states['sensor.soc']['last_updated'] = self.reported.isoformat()
            self.case.ha.states.return_value = states
            failed = isinstance(box, Exception)
            self.case.box.read.side_effect = box if failed else None
            if not failed:
                self.case.box.read.return_value = replace(box, sample=now)
            requirements.operate(self.case.app, second=self.second)
            self.second += step
        return self.case.app.soc


@pytest.fixture
def plant():
    case = requirements.ControllerCase()
    case.setUp()
    try:
        yield Plant(case)
    finally:
        case.doCleanups()


def test_two_minutes_without_power_make_a_released_vehicle_full(plant):
    assert plant.run(IDLE, 120) == 99
    assert plant.run(IDLE, 10) == 100


def test_a_vehicle_that_was_not_released_or_is_woken_up_is_not_full(plant):
    assert plant.run(replace(IDLE, enabled=False), 300) == 99
    assert plant.run(replace(IDLE, status='wakeup'), 300) == 99


@pytest.mark.parametrize('away', [AWAY, requirements.wallbox(watts=None, status='disconnected')])
def test_a_full_vehicle_that_comes_back_with_less_charges_again(plant, away):
    assert plant.run(IDLE, 200) == 100
    plant.run(away, 200)
    plant.report(.6)
    assert plant.run(away, 20) == 60
    plant.case.box.charge.reset_mock()
    assert plant.run(replace(IDLE, enabled=False), 300) == 60
    plant.case.box.charge.assert_called()


def test_a_full_vehicle_that_charges_again_is_not_full(plant):
    assert plant.run(IDLE, 200) == 100
    assert plant.run(CHARGING, 20) == pytest.approx(99)


def test_readings_held_over_a_failure_do_not_count_as_time_without_power(plant):
    plant.run(IDLE, 10)
    plant.run(OSError('offline'), 110)
    assert plant.run(IDLE, 20) == 99
    plant.case.box.pause.reset_mock()
    assert plant.run(CHARGING, 60) == pytest.approx(99)
    plant.case.box.pause.assert_not_called()


def test_a_failure_of_the_wallbox_keeps_a_full_vehicle_full(plant):
    assert plant.run(IDLE, 200) == 100
    assert plant.run(OSError('offline'), 60) == 100
    assert plant.run(replace(IDLE, enabled=False), 60) == 100


def test_a_release_the_wallbox_ends_by_itself_counts_as_charging_ended(plant):
    plant.run(CHARGING, 60)
    assert plant.run(replace(IDLE, enabled=False), 120) == pytest.approx(99)
    assert plant.run(replace(IDLE, enabled=False), 20) == 100
    plant.case.box.charge.reset_mock()
    plant.run(replace(IDLE, enabled=False), 120)
    plant.case.box.charge.assert_not_called()


def test_a_release_control_ended_does_not_make_a_vehicle_full(plant):
    plant.run(CHARGING, 60)
    plant.case.config.daily = daily_settings({'pv': False, 'pv_target_soc': 100}, 20)
    assert plant.run(replace(IDLE, enabled=False), 600) == pytest.approx(99)


@pytest.mark.parametrize('box', [replace(IDLE, watts=40), replace(IDLE, status='wakeup')],
                         ids=['standby power', 'woken up'])
def test_after_an_hour_of_release_every_vehicle_is_full(plant, box):
    assert plant.run(box, 3600, step=30) == pytest.approx(99)
    plant.case.box.pause.assert_not_called()
    assert plant.run(box, 60, step=30) == 100
    plant.case.box.pause.assert_called()
    # Its standby power does not start charging again; a lower report does.
    plant.case.box.charge.reset_mock()
    assert plant.run(replace(box, enabled=False), 600, step=30) == 100
    plant.case.box.charge.assert_not_called()
    plant.report(.9)
    assert plant.run(replace(IDLE, enabled=False), 30, step=30) == 90


def test_time_without_a_release_does_not_count_towards_the_hour(plant):
    plant.case.config.daily = daily_settings({'pv': False, 'pv_target_soc': 100}, 20)
    assert plant.run(replace(IDLE, enabled=False), 7200, step=60) == 99


OFF = replace(IDLE, enabled=False)


def test_a_stop_by_control_after_a_failure_does_not_make_a_vehicle_full(plant):
    """Control switches off over a failure and pauses the wallbox; switched on again it charges on."""
    plant.run(CHARGING, 60)
    plant.case.battery.read.side_effect = ValueError('broken')
    plant.run(CHARGING, 120)
    plant.case.battery.read.side_effect = None
    plant.case.box.pause.assert_called()
    assert not plant.case.app.armed
    assert plant.run(OFF, 600) == pytest.approx(99, abs=.5)
    plant.case.app.set_armed(True)
    plant.case.box.charge.reset_mock()
    assert plant.run(OFF, 300) == pytest.approx(99, abs=.5)
    plant.case.box.charge.assert_called()


@pytest.mark.parametrize('gone', [AWAY, OSError('offline')], ids=['unavailable', 'read failed'])
@pytest.mark.parametrize('before', [CHARGING, OFF], ids=['released', 'not released'])
def test_time_without_a_wallbox_reading_does_not_count_towards_the_hour(plant, before, gone):
    plant.run(before, 60)
    plant.run(gone, 3900, step=30)
    assert plant.run(CHARGING, 120) == pytest.approx(99, abs=.5)


@pytest.mark.parametrize('reason', ['load_management', 'access_control', 'min_pause', 'charger_logic'])
def test_a_wallbox_that_makes_the_vehicle_wait_does_not_make_it_full(plant, reason):
    plant.case.box.idle_reason.return_value = reason
    assert plant.run(IDLE, 600) == 99
    plant.case.box.pause.assert_not_called()
    # The notice names the cause meanwhile.
    assert plant.case.app.vehicle_idle.active() == reason
    plant.case.box.idle_reason.return_value = 'vehicle_complete'
    assert plant.run(IDLE, 130) == 100


def test_a_wallbox_that_makes_the_vehicle_wait_for_an_hour_ends_the_release(plant):
    plant.case.box.idle_reason.return_value = 'charger_logic'
    assert plant.run(IDLE, 3600, step=30) == 99
    assert plant.run(IDLE, 60, step=30) == 100


def test_a_failing_explanation_of_the_wallbox_changes_nothing(plant):
    plant.case.box.idle_reason.side_effect = RuntimeError('driver')
    assert plant.run(IDLE, 130) == 100


def test_a_wallbox_that_never_turns_on_is_asked_for_an_hour_at_most(plant):
    assert plant.run(OFF, 3000, step=30) == 99
    assert plant.run(OFF, 750, step=30) == 100  # The PV start takes a moment first.


def test_a_phase_switch_by_control_is_no_time_without_power(plant):
    """The vehicle needs a while to start again after the switch: the two minutes begin with the new release."""
    plant.case.config.daily = daily_settings({'pv': True, 'pv_target_soc': 100, 'phase_auto': True}, 20)
    plant.case.box.phase.return_value = False
    plant.run(CHARGING, 60)
    plant.grid = 4500  # Of 7 kW only 2.5 kW are left: enough for one phase.
    plant.run(CHARGING, 90)
    plant.case.box.phase.assert_called()
    plant.grid = -2500
    assert plant.run(OFF, 90) == pytest.approx(99, abs=.5)
    plant.case.box.phase.return_value = True
    plant.case.box.charge.reset_mock()
    plant.run(replace(OFF, phases=1), 10)
    plant.case.box.charge.assert_called()
    plant.case.box.pause.reset_mock()
    assert plant.run(replace(IDLE, phases=1), 110) == pytest.approx(99, abs=.5)
    plant.case.box.pause.assert_not_called()
    assert plant.run(replace(IDLE, phases=1), 30) == 100
