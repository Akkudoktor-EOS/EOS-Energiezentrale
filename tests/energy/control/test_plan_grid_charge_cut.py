"""A grid charge that is cut to nothing leaves PV charging on, as EOS plans it."""
import pytest

from custom_components.eos_energiezentrale.energy.model.domain import (
    Instruction, battery_command, within_import_limit,
)
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import NOW

SETTINGS = {'battery_min_soc': 10, 'battery_max_soc': 90, 'battery_charge_w': 10000, 'battery_discharge_w': 10000,
            'eos_charge_w': 10000, 'eos_discharge_w': 10000, 'eos_grid_charge_w': 10000,
            'grid_limit_w': 17250, 'allow_battery_export': True}


HOLD = BatteryCommand('block_discharge', 10000)


def charge(grid, soc=50, threshold=None, **settings):
    order = Instruction(NOW, 'FORCED_CHARGE', 1, native=True, peak_shaving_w=threshold)
    return battery_command(order, soc, {**SETTINGS, **settings}, False, grid, 0, 0)


def test_pv_may_charge_when_the_inverter_allows_no_grid_charge():
    assert charge(-5000, eos_grid_charge_w=0) == HOLD


def test_pv_may_charge_when_the_threshold_leaves_nothing_for_the_grid_charge():
    assert charge(2950, threshold=3000) == HOLD


@pytest.mark.parametrize('soc, discharge', [(50, 1000), (10, 0)])
def test_pv_may_charge_while_import_is_above_the_threshold(soc, discharge):
    assert charge(4000, soc=soc, threshold=3000) == BatteryCommand('limits', 10000, discharge)


@pytest.mark.parametrize('grid', [17300, None])
def test_pv_may_charge_when_the_import_limit_or_a_missing_reading_stops_the_grid_charge(grid):
    command = within_import_limit(BatteryCommand('grid_charge', 5000), 17250, grid, 0, 0, pv_charge_w=10000)
    assert command == HOLD


def test_a_full_storage_is_not_charged_from_pv_either():
    assert charge(-5000, soc=90) == BatteryCommand('limits')
