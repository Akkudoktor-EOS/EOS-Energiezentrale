"""Storage commands near a threshold: more import is covered at once, everything else waits."""
from functools import partial
from random import Random

import pytest

from custom_components.eos_energiezentrale.energy.control.storage_power import PeakShavingHold
from custom_components.eos_energiezentrale.energy.model.domain import (
    GRID_CHARGE_HOLD_S, Instruction, battery_command)
from helpers.common import NOW
from helpers.plant import Plant, STORAGE, writes


@pytest.fixture
def plant(tmp_path):
    def build(**options):
        built = Plant(tmp_path / 'site', **options)
        built.app.set_armed(True)
        return built
    return build


def test_peak_shaving_covers_more_import_at_once_and_less_after_the_hold_time():
    hold = PeakShavingHold()
    assert hold.permit(-500, clock=0) == 0
    assert hold.permit(1010, clock=5) == 1100
    assert hold.permit(1050, clock=10) == 1100
    assert hold.permit(1210, clock=15) == 1300
    assert hold.permit(300, clock=15 + GRID_CHARGE_HOLD_S - 1) == 1300
    assert hold.permit(300, clock=15 + GRID_CHARGE_HOLD_S) == 300
    assert hold.permit(-200, clock=20 + GRID_CHARGE_HOLD_S) == 300
    assert hold.permit(-200, clock=15 + 2 * GRID_CHARGE_HOLD_S) == 0


@pytest.mark.parametrize('house, amplitude', [(6000, 100), (6000, 300), (5000, 300), (5000, 800)])
@pytest.mark.parametrize('mode', ['NON_EXPORT', 'FORCED_CHARGE'])
def test_peak_shaving_writes_the_storage_only_a_few_times_per_hour(plant, mode, house, amplitude):
    site, random = plant(), Random(1)
    site.battery_plan, site.threshold = (mode, 1), 5000
    rows = site.run(3600, lambda: house + random.uniform(-amplitude, amplitude))
    # Without the hold time up to 720 limits (every cycle) and 356 modes per hour.
    assert len(writes(rows, STORAGE['discharge_limit'])) <= 40
    assert len(writes(rows, STORAGE['mode'])) <= 26


def test_peak_shaving_keeps_the_import_below_the_threshold(plant):
    site, random = plant(), Random(1)
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    rows = site.run(1800, lambda: 6000 + random.uniform(-300, 300))
    over = [row['grid'] for row in rows[1:] if row['grid'] > 5000]
    # Only in the cycle in which the load rises above everything seen before.
    assert len(over) <= 12 and max(over, default=0) <= 5600


@pytest.mark.parametrize('limit', [9970, 12000])
def test_grid_charging_after_a_discharge_is_not_cut_while_it_fits(plant, limit):
    """The meter shows the end of the discharge and the charging power in the same reading."""
    site = plant(grid_limit_w=limit)
    site.battery_plan = ('SELF_CONSUMPTION', 1)
    assert site.run(120, 5200)[-1]['discharge'] == 4760
    site.battery_plan = ('FORCED_CHARGE', 1)
    rows = site.run(120, 5200)
    assert [row['charge'] for row in rows[1:]] == [4760] * 23
    assert writes(rows, STORAGE['mode']) == ['Charge from Grid']


def test_grid_charging_after_a_discharge_is_cut_when_another_load_takes_the_import(plant):
    site = plant(grid_limit_w=12000)
    site.battery_plan = ('SELF_CONSUMPTION', 1)
    site.run(120, 5200)
    site.battery_plan = ('FORCED_CHARGE', 1)
    site.run(5, 5200)
    rows = site.run(60, 9000)
    assert rows[0]['grid'] > 12000
    assert all(row['grid'] <= 12000 for row in rows[1:])


class LatePlant(Plant):
    """The storage or the grid meter reports its power some cycles later than it changed."""
    late_storage = late_meter = 0

    def powers(self, house, pv):
        car, charge, discharge, grid = super().powers(house, pv)
        self.seen = [*getattr(self, 'seen', []), (charge, discharge, grid)]
        charge, seen, _ = self.seen[max(0, len(self.seen) - 1 - self.late_storage)]
        return car, charge, seen, self.seen[max(0, len(self.seen) - 1 - self.late_meter)][2]

    def discharged(self, cycles):
        """Mean power the storage really discharged with in the last ``cycles``."""
        return sum(discharge for _, discharge, _ in self.seen[-cycles:]) / cycles


@pytest.mark.parametrize('late', [{'late_storage': 1}, {'late_storage': 6}, {'late_meter': 1}])
@pytest.mark.parametrize('house, needed', [(4900, 0), (6000, 1000)])
def test_a_late_reading_does_not_keep_the_storage_discharging(tmp_path, late, house, needed):
    site = LatePlant(tmp_path / 'site')
    vars(site).update(late)
    site.app.set_armed(True)
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    site.run(60, 4900)
    site.run(30, 7000)
    site.run(3600, house)
    assert needed <= site.discharged(360) <= needed + 100


SETTINGS = {'battery_charge_w': 5000, 'battery_discharge_w': 5000, 'battery_min_soc': 10, 'battery_max_soc': 95,
            'grid_limit_w': 17250, 'allow_battery_export': True}


@pytest.fixture
def shave():
    """Commands of instructions with a threshold, on given readings and times."""
    hold = PeakShavingHold()

    def command(mode, factor, clock, grid, discharge=0, charge=0, soc=50, threshold=5000):
        order = Instruction(NOW, mode, factor, peak_shaving_w=threshold)
        hold.follow(order, SETTINGS['grid_limit_w'])
        sent = battery_command(order, soc, SETTINGS, False, grid, discharge, charge, partial(hold.permit, clock=clock))
        return sent.mode, sent.charge_w, sent.discharge_w
    return command


def test_a_forced_discharge_exports_no_more_than_planned_after_a_peak(shave):
    assert shave('FORCED_DISCHARGE', .2, 0, 9000) == ('grid_discharge', 0, 4000)
    # The house still needs the held power: it stays.
    assert shave('FORCED_DISCHARGE', .2, 5, 500, discharge=4000) == ('grid_discharge', 0, 4000)
    assert shave('FORCED_DISCHARGE', .2, 10, -3500, discharge=4000) == ('grid_discharge', 0, 1000)


def test_pv_is_stored_while_grid_charging_waits_for_the_end_of_peak_shaving(shave):
    assert shave('FORCED_CHARGE', 1, 0, 5050) == ('limits', 5000, 100)
    assert shave('FORCED_CHARGE', 1, 5, 4900) == ('limits', 5000, 100)
    assert shave('FORCED_CHARGE', 1, 10, -3000) == ('limits', 5000, 100)
    # The storage takes the surplus by now.
    assert shave('FORCED_CHARGE', 1, GRID_CHARGE_HOLD_S - 1, 0, charge=3000) == ('limits', 5000, 100)
    assert shave('FORCED_CHARGE', 1, GRID_CHARGE_HOLD_S, 0, charge=3000)[0] == 'grid_charge'


@pytest.mark.parametrize('after, threshold, allowed', [
    # The planned share of 20 % of 4760 W (written in steps of 10 W) is the upper bound; only the grid limit raises it.
    (('SELF_CONSUMPTION', .2), 5000, 950),
    (('NON_EXPORT', 1), 8000, 0),
    (('NON_EXPORT', 1), None, 0),
])
def test_a_new_instruction_or_threshold_ends_the_held_discharge(plant, after, threshold, allowed):
    site = plant()
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    assert site.run(30, 9000)[-1]['discharge'] == 4000
    site.battery_plan, site.threshold = after, threshold
    # The first cycle still shows the former command, the next one the new plan.
    assert {row['discharge'] for row in site.run(60, 4500)[1:]} == {allowed}
    # The former instruction returns within the hold time, its held power does not.
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    assert {row['discharge'] for row in site.run(60, 4500)[1:]} == {0}


def test_a_forced_discharge_follows_a_new_share_at_once(shave):
    assert shave('FORCED_DISCHARGE', .2, 0, 9000) == ('grid_discharge', 0, 4000)
    # The house still needs the held power, but the new instruction plans less.
    assert shave('FORCED_DISCHARGE', .1, 5, 500, discharge=4000) == ('grid_discharge', 0, 500)


def test_a_forced_discharge_does_not_jump_around_the_held_power(shave):
    shave('FORCED_DISCHARGE', .2, 0, 5000, threshold=2000)
    powers, discharge = [], 3000
    for cycle in range(1, 50):
        load = 2950 if cycle % 2 else 3050
        discharge = shave('FORCED_DISCHARGE', .2, cycle * 5, load - discharge, discharge=discharge, threshold=2000)[2]
        powers.append(discharge)
    # One step down, the peak above the threshold is covered, then the power stays.
    assert powers == [1000] + [1100] * 48


@pytest.mark.parametrize('house', [30, 460, 540])
def test_rounding_up_for_a_forced_discharge_exports_nothing(shave, house):
    assert shave('FORCED_DISCHARGE', .001, 0, house, threshold=10)[2] <= house


def test_a_load_around_the_pv_power_does_not_switch_the_charging_limit(plant):
    site, random = plant(), Random(1)
    site.battery_plan, site.threshold = ('FORCED_CHARGE', 1), 5000
    rows = []
    for _ in range(12):
        rows += site.run(5, 9000, 3000)
        rows += site.run(295, lambda: 3000 + random.uniform(-300, 300), 3000)
    # Decided anew in every cycle it was up to 182 per hour.
    assert len(writes(rows, STORAGE['pv_limit'])) <= 2
