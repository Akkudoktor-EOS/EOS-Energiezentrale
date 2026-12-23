"""Storage commands near a threshold: more import is covered at once, everything else waits."""
from random import Random

import pytest

from custom_components.eos_energiezentrale.energy.control.storage_power import PeakShavingHold
from custom_components.eos_energiezentrale.energy.model.domain import GRID_CHARGE_HOLD_S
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
    assert hold.permit(-500, 0) == 0
    assert hold.permit(1010, 5) == 1100
    assert hold.permit(1050, 10) == 1100
    assert hold.permit(1210, 15) == 1300
    assert hold.permit(300, 15 + GRID_CHARGE_HOLD_S - 1) == 1300
    assert hold.permit(300, 15 + GRID_CHARGE_HOLD_S) == 300
    assert hold.permit(-200, 20 + GRID_CHARGE_HOLD_S) == 300
    assert hold.permit(-200, 15 + 2 * GRID_CHARGE_HOLD_S) == 0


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
