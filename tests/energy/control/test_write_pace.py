"""Planned storage powers change once per quarter-hour; protection and switching act at once."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.eos_energiezentrale.energy.control.write_pace import PowerPace, SocLimits
from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryDriver, BatteryFeatures, PluginInfo,
)

from helpers.common import instruction, NOW
from helpers.controller import case, FleetCase, reading, tick  # noqa: F401 - ``case`` is a fixture

SETTINGS = (5000, 5000, 10, 100)
ORDER = SimpleNamespace(peak_shaving_w=None, mode='SELF_CONSUMPTION')


class Store(BatteryDriver):
    """A storage that records its commands."""
    info = PluginInfo('fake_store', 'Fake store', 'battery')
    configuration = ()
    features = BatteryFeatures()

    def __init__(self, ha=None, params=None):
        self.ids = {}
        self.commands = []

    def _read(self, states, now):
        return BatteryReading(50, 0, 0, now, now, now)

    def _apply(self, command, states):
        self.commands.append(command)

    def _release(self, states):
        pass


def paced(pace, command, seconds, order=ORDER, settings=SETTINGS, driver=None):
    return pace.apply(command, order, settings, NOW + timedelta(seconds=seconds), driver or Store())


def changes(commands):
    powers = [(command.charge_w, command.discharge_w) for command in commands]
    return sum(first != second for first, second in zip(powers, powers[1:]))


def test_a_target_following_a_measured_value_changes_at_most_four_times_an_hour():
    pace = PowerPace()
    sent = [paced(pace, BatteryCommand('limits', 1000 + seconds, 2000 + seconds % 700), seconds)
            for seconds in range(0, 3600, 5)]
    assert changes(sent) == 3, 'four quarter-hours, the first command of each'
    assert sent[0].charge_w == 1000 and sent[180].charge_w == 1900


@pytest.mark.parametrize('change', [
    dict(command=BatteryCommand('block_discharge', 3000)),
    dict(command=BatteryCommand('limits', 3000, 2000, export_allowed=False)),
    dict(command=BatteryCommand('limits', 0, 2000)),
    dict(command=BatteryCommand('limits', 3000, 0)),
    dict(settings=(4000, 5000, 10, 100)),
    dict(settings=(5000, 5000, 20, 100)),
], ids=['mode', 'export', 'charge-to-zero', 'discharge-to-zero', 'power-setting', 'soc-limit'])
def test_switching_and_the_users_settings_act_at_once(change):
    pace = PowerPace()
    paced(pace, BatteryCommand('limits', 3000, 2000), 0)
    command = change.get('command', BatteryCommand('limits', 2500, 1500))
    assert paced(pace, command, 5, settings=change.get('settings', SETTINGS)) == command
    # ... and back again, also from zero.
    assert paced(pace, BatteryCommand('limits', 2800, 1800), 10) == BatteryCommand('limits', 2800, 1800)


@pytest.mark.parametrize('order', [
    SimpleNamespace(peak_shaving_w=3000, mode='SELF_CONSUMPTION'), SimpleNamespace(peak_shaving_w=None, mode='PEAK_SHAVING'),
    None,
], ids=['threshold', 'mode', 'no-order'])
def test_peak_shaving_is_never_held(order):
    pace = PowerPace()
    paced(pace, BatteryCommand('limits', 3000, 2000), 0)
    command = BatteryCommand('limits', 2500, 1500)
    assert paced(pace, command, 5, order=order) == command
    assert paced(pace, replace(command, charge_w=2600), 10) == replace(command, charge_w=2600)


def test_a_setting_over_its_daily_limit_slows_the_powers_to_once_an_hour():
    store = Store()
    for _ in range(49):
        store.write_rate.count('max_charge_current', NOW)
    pace = PowerPace()
    sent = [paced(pace, BatteryCommand('limits', 1000 + seconds, 2000), seconds, driver=store)
            for seconds in range(0, 7200, 5)]
    assert changes(sent) == 1, 'two hours, the first command of each'


def test_a_reached_soc_limit_holds_until_the_soc_is_two_points_away():
    limits = SocLimits()
    steps = [(99.9, 99.9), (100, 100), (99.9, 100), (98.1, 100), (98, 98), (99, 99),
             (10.5, 10.5), (10, 10), (9, 9), (11.9, 10), (12, 12), (11, 11)]
    assert [limits.apply(soc, 10, 100) for soc, _ in steps] == [expected for _, expected in steps]
    limits.apply(100, 10, 100)
    assert limits.apply(None, 10, 100) is None, 'an unknown SoC stays unknown'
    assert limits.apply(99, 10, 100) == 100
    assert limits.apply(99, 10, 99.5) == 99, 'a changed limit of the user counts at once'


@pytest.mark.parametrize('limit,moving,power', [(100, 99.9, 'charge_w'), (10, 10.1, 'discharge_w')], ids=['full', 'empty'])
def test_a_soc_moving_around_a_limit_does_not_switch_the_storage_on_and_off(case, limit, moving, power):
    store = planned_store(case)
    case.eos.plan.return_value['instructions'][0] = instruction(NOW - timedelta(minutes=5), 'SELF_CONSUMPTION', 1)
    case.config.options.update(battery_charge_w=5000, battery_discharge_w=5000)
    case.config.daily.update(battery_min_soc=10, battery_max_soc=100)

    def sent(step, soc):
        store._read = lambda states, now: BatteryReading(soc, 0, 0, now, now, now)
        case.eos.plan.return_value['generated_at'] = (NOW + timedelta(seconds=step * 60)).isoformat()
        tick(case, step * 60, reading())
        return getattr(store.commands[-1], power)

    assert sent(0, 50) == 5000
    assert {sent(step, moving if step % 2 else limit) for step in range(2, 62)} == {0}
    assert sent(62, 50) == 5000


def planned_store(case):
    """The controller case with a fake storage and a planned grid charge."""
    store = Store()
    case.config.battery = store
    case.app.set_armed(True)
    case.eos.plan.return_value = case.plan()
    case.eos.plan.return_value['instructions'][0] = instruction(NOW - timedelta(minutes=5), 'FORCED_CHARGE', 1)
    return store


def test_an_import_limit_cut_acts_at_once_while_a_power_is_held(case):
    store = planned_store(case)
    case.config.options.update(grid_limit_w=20000, battery_charge_w=5000)
    tick(case, 0, reading())
    first = store.commands[-1]
    assert (first.mode, first.charge_w) == ('grid_charge', 5000)
    case.config.options['grid_limit_w'] = 3000
    tick(case, 20, reading())
    cut = store.commands[-1]
    assert cut.mode == 'grid_charge' and cut.charge_w == 3000
    # The limit is free again: the rise still waits 300 s after the cut, as without the hold.
    case.config.options['grid_limit_w'] = 20000
    tick(case, 40, reading())
    assert store.commands[-1].charge_w == 3000
    tick(case, 340, reading())
    assert store.commands[-1].charge_w == 5000


def test_the_controller_sends_the_held_power_and_shows_the_writes(case):
    store = planned_store(case)
    case.config.options.update(grid_limit_w=20000, battery_charge_w=5000)
    tick(case, 0, reading())
    # A smaller planned power of the same plan waits for the next quarter-hour.
    case.eos.plan.return_value['instructions'][0] = instruction(NOW - timedelta(minutes=5), 'FORCED_CHARGE', .5)
    case.eos.plan.return_value['generated_at'] = (NOW + timedelta(seconds=20)).isoformat()
    tick(case, 20, reading())
    assert store.commands[-1].charge_w == 5000
    writes = case.app.snapshot(NOW + timedelta(seconds=20))['battery_writes']
    assert [(row['name'], row['plugin'], row['settings']) for row in writes] == [('', 'fake_store', [])]
    case.eos.plan.return_value['generated_at'] = (NOW + timedelta(seconds=900)).isoformat()
    tick(case, 900, reading())
    assert store.commands[-1].charge_w == 2500


def test_a_storage_that_cannot_be_controlled_shows_no_writes(case):
    store = Store()
    store.features = BatteryFeatures(False, False, False)
    case.config.battery = store
    assert case.app.snapshot(NOW)['battery_writes'] == []


class FleetWrites(FleetCase):
    def test_the_fleet_snapshot_shows_the_writes_of_the_shared_storage(self):
        app, _, _, _ = self.setup_fleet()
        app.tick(NOW, 0)
        app.battery_driver.write_rate.count('mode', NOW)
        writes = app.snapshot(NOW)['battery_writes']
        self.assertEqual([(row['plugin'], row['today']) for row in writes], [('fronius', 1)])
