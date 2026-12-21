"""PV charging goes on during a planned grid charge, as EOS (OHMRAKEL42) plans it."""
import pytest

from custom_components.eos_energiezentrale.energy.model.domain import Instruction, battery_command
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import NOW

SETTINGS = {'battery_min_soc': 10, 'battery_max_soc': 90, 'battery_charge_w': 10000, 'battery_discharge_w': 10000,
            'eos_charge_w': 10000, 'eos_discharge_w': 10000, 'eos_grid_charge_w': 10000,
            'grid_limit_w': 17250, 'allow_battery_export': True}


def charge(factor, grid, discharge=0, charging=0, soc=50, native=True, threshold=None, **settings):
    order = Instruction(NOW, 'FORCED_CHARGE', factor, native=native, peak_shaving_w=threshold)
    return battery_command(order, soc, {**SETTINGS, **settings}, False, grid, discharge, charging)


@pytest.mark.parametrize('grid, charging, expected', [
    (-5000, 0, 6500),      # 5 kW PV and 30 % of the 5 kW left
    (1500, 6500, 6500),    # The same surplus once the storage charges: nothing changes any more.
    (4000, 0, 3000),       # No surplus: 30 % of the rated power
    (-12000, 0, 10000),    # PV alone fills the storage at full power.
])
def test_the_grid_charge_comes_on_top_of_the_pv_surplus(grid, charging, expected):
    assert charge(.3, grid, charging=charging) == BatteryCommand('grid_charge', expected)


def test_the_inverter_limit_for_grid_charging_applies_to_the_grid_part_only():
    assert charge(1, -5000, eos_grid_charge_w=3000).charge_w == 8000


def test_the_local_charging_power_limits_the_sum():
    assert charge(.3, -5000, battery_charge_w=6000).charge_w == 6000


def test_no_grid_charge_is_forced_when_the_inverter_allows_none():
    assert charge(1, -5000, eos_grid_charge_w=0).mode != 'grid_charge'


def test_a_slightly_varying_surplus_keeps_the_command():
    assert {charge(.3, -surplus).charge_w for surplus in (5000, 5040, 5090)} == {6500}


def test_the_import_stays_below_the_threshold():
    # 5 kW surplus and at most 1 kW from the grid
    assert charge(.3, -5000, threshold=1000) == BatteryCommand('grid_charge', 6000)


def test_older_optimizers_keep_their_meaning():
    assert charge(.3, -5000, native=False).charge_w == 3000
