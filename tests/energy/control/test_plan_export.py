"""A planned export comes on top of the house load, as EOS (OHMRAKEL42) plans it."""
import pytest

from custom_components.eos_energiezentrale.energy.model.domain import Instruction, battery_command
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import NOW

SETTINGS = {'battery_min_soc': 10, 'battery_max_soc': 90, 'battery_charge_w': 10000, 'battery_discharge_w': 10000,
            'eos_charge_w': 10000, 'eos_discharge_w': 10000, 'eos_grid_charge_w': 10000,
            'grid_limit_w': 17250, 'allow_battery_export': True}


def export(factor, grid, discharge=0, charge=0, soc=60, native=True, **settings):
    order = Instruction(NOW, 'GRID_SUPPORT_EXPORT', factor, native=native)
    return battery_command(order, soc, {**SETTINGS, **settings}, False, grid, discharge, charge)


@pytest.mark.parametrize('grid, discharge, expected', [
    (4000, 0, 6500),        # 4 kW house and 2.5 kW export instead of 1.5 kW import
    (-2500, 6500, 6500),    # The same house once the storage delivers: nothing changes any more.
    (-3000, 0, 2500),       # PV already covers the house: only the export comes from the storage.
    (9000, 0, 10000),       # Together at most the rated power.
])
def test_the_storage_covers_the_house_and_exports_the_planned_share(grid, discharge, expected):
    assert export(.25, grid, discharge) == BatteryCommand('grid_discharge', 0, expected)


def test_the_power_eos_planned_with_and_the_local_setting_both_limit_the_sum():
    assert export(.5, 4000, eos_discharge_w=5000).discharge_w == 5000
    assert export(.5, 4000, battery_discharge_w=3000).discharge_w == 3000


def test_a_slightly_varying_house_load_keeps_the_command():
    assert {export(.25, house).discharge_w for house in (3910, 3950, 3990, 4000)} == {6500}


def test_without_a_measurement_only_the_planned_export_is_delivered():
    assert export(.25, None) == BatteryCommand('grid_discharge', 0, 2500)


def test_an_empty_storage_exports_nothing():
    assert export(.25, 4000, soc=10) == BatteryCommand('limits')


def test_older_optimizers_keep_their_meaning():
    assert export(.25, 4000, native=False).discharge_w == 2500
