"""A grid charge that is cut to nothing leaves PV charging on, as EOS plans it."""
import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
from custom_components.eos_energiezentrale.energy.model.domain import (
    Instruction, battery_command, within_import_limit,
)
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import DEFAULTS, NOW, instruction, temporary_project_directory
from helpers.controller import LocalHA, definitions
from helpers.deye_modbus import deye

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


def test_pv_may_charge_when_the_import_limit_stops_the_grid_charge():
    command = within_import_limit(BatteryCommand('grid_charge', 5000), 17250, 17300, 0, 0, pv_charge_w=10000)
    assert command == HOLD


@pytest.mark.parametrize('readings', [(None, 0, 0), (0, None, 0), (0, 0, None)])
def test_without_a_grid_or_storage_reading_the_storage_is_not_charged_at_all(readings):
    command = within_import_limit(BatteryCommand('grid_charge', 5000), 17250, *readings, pv_charge_w=10000)
    assert command == BatteryCommand('limits')
    order = Instruction(NOW, 'FORCED_CHARGE', 1, native=True)
    assert battery_command(order, 50, {**SETTINGS, 'eos_grid_charge_w': 0}, False, *readings) == BatteryCommand('limits')


class Site:
    """Storage control over a Deye without its own meter, which needs the common grid reading."""

    def __init__(self, directory, driver, vehicles):
        rows = definitions()[:vehicles]
        self.options = {**DEFAULTS, 'vehicles': json.dumps(rows), 'heat_entity': '', 'phase_wait_s': 10}
        self.ha = LocalHA(self.options)
        self.ha.rows[self.options['pv_entity']]['state'] = '0'
        self.app = create_controller(self.ha, self.options, directory)
        self.app.config.eos = Mock()
        self.app.config.eos.solution.return_value = {}
        self.plan = [instruction(NOW, 'FORCED_CHARGE', 1)] + [
            {**instruction(NOW), 'resource_id': row['resource']} for row in rows]
        self.plan_id = None
        self.commands = []
        storage = self.app.battery_driver

        def apply(command, states):
            self.commands.append(command)
            # The storage sees the common grid reading of this cycle, as battery_dispatch passes it on.
            grid = self.app.live['grid']
            driver.apply(replace(command, net_demand_w=grid), {})
        storage.apply, storage.release = apply, Mock()
        self.app.set_control(battery=True, vehicle=False)

    def cycle(self, seconds, grid):
        now = NOW + timedelta(seconds=seconds)
        self.ha.rows[self.options['grid_entity']]['state'] = str(grid)
        for row in self.ha.rows.values():
            row['last_reported'] = row['last_updated'] = now.isoformat()
        self.app.config.eos.plan.return_value = {
            'id': self.plan_id, 'generated_at': now.isoformat(), 'instructions': self.plan}
        self.app.tick(now, seconds)  # A command the storage refuses raises here.
        return self.commands[-1]


@pytest.fixture
def site():
    with temporary_project_directory() as directory, deye(grid=False) as (driver, _, _):
        sites = []

        def create(vehicles):
            sites.append(Site(directory, driver, vehicles))
            return sites[-1]
        yield create
        for created in sites:
            created.app.close_resources()


@pytest.mark.parametrize('vehicles', [1, 2])
def test_a_missing_grid_reading_keeps_a_storage_without_its_own_meter_in_control(site, vehicles):
    installed = site(vehicles)
    assert installed.cycle(0, 1000).mode == 'grid_charge'
    held = installed.cycle(60, 'unavailable')
    assert (held.mode, held.charge_w, held.discharge_w) == ('limits', 0, 0)
    assert installed.app.armed


@pytest.mark.parametrize('vehicles', [1, 2])
def test_a_grid_charge_carries_the_import_limit_with_one_and_several_vehicles(site, vehicles):
    installed = site(vehicles)
    installed.app.battery_driver.uses_dispatch_context = True
    limit = float(installed.options['grid_limit_w'])
    assert [installed.cycle(seconds, grid).grid_target_w for seconds, grid in ((0, 600), (20, 900))] == [limit, limit]


@pytest.mark.parametrize('vehicles', [1, 2])
def test_a_grid_charge_carries_the_lower_threshold_with_one_and_several_vehicles(site, vehicles):
    installed = site(vehicles)
    installed.app.battery_driver.uses_dispatch_context = True
    installed.plan_id = 'plan-ohmrakel42@1'
    installed.plan[0]['peak_shaving_threshold_w'] = 3000
    command = installed.cycle(0, 600)
    assert (command.mode, command.grid_target_w) == ('grid_charge', 3000)


def test_a_missing_wallbox_reading_leaves_pv_charging_on_with_several_vehicles(site):
    installed = site(2)
    installed.app.set_control(battery=True, vehicle=True)
    assert installed.cycle(0, 1000).mode == 'grid_charge'
    installed.ha.rows[definitions()[1]['wallbox_parameters']['power']]['state'] = 'unavailable'
    held = installed.cycle(60, -3000)
    assert (held.mode, held.charge_w, held.discharge_w) == ('block_discharge', DEFAULTS['battery_charge_w'], 0)


def test_a_full_storage_is_not_charged_from_pv_either():
    assert charge(-5000, soc=90) == BatteryCommand('limits')
