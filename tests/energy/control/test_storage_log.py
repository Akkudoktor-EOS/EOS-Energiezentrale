"""The log shows what the storage is commanded and why planned grid charging is cut."""
import logging
import re
from datetime import timedelta

import pytest

from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from custom_components.eos_energiezentrale.energy.sdk.failures import GridChargeUnavailable
from helpers.common import NOW, instruction
from helpers.controller import FleetCase, case, reading  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def info(caplog):
    caplog.set_level(logging.INFO, logger='custom_components.eos_energiezentrale')


def lines(caplog):
    """The fields of every storage line."""
    return [dict(re.findall(r'(\w+)=(\S+)', record.getMessage())) for record in caplog.records
            if record.getMessage().startswith('Storage control:')]


def cycle(case, seconds, house, charge=0, soc=50, mode='FORCED_CHARGE'):
    now = NOW + timedelta(seconds=seconds)
    case.ha.states.return_value = case.states(grid=house + charge, when=now)
    case.box.read.return_value = reading(sample=now)
    case.battery.read.return_value = BatteryReading(soc, charge, 0, charge_sample=now)
    case.eos.plan.return_value = {'generated_at': now.isoformat(), 'instructions': [
        instruction(NOW - timedelta(minutes=5), mode, 1.),
        {**instruction(NOW - timedelta(minutes=5), 'IDLE'), 'resource_id': 'ev1'}]}
    case.app.tick(now, seconds)


def test_an_uncut_grid_charge_is_logged_once(case, caplog):
    case.app.set_armed(True)
    for seconds in (0, 70, 140):
        cycle(case, seconds, 1000)
    assert lines(caplog) == [{'order': 'FORCED_CHARGE', 'mode': 'grid_charge', 'charge': 'allowed',
                              'discharge': 'blocked', 'cut': 'none', 'appliance_reserve': 'False', 'shadow': 'False'}]


def test_the_log_tells_the_import_limit_from_the_hold_time_after_it(case, caplog):
    case.app.set_armed(True)
    cycle(case, 0, 1000)
    charge = case.battery.apply.call_args.args[0].charge_w
    cycle(case, 70, 17250, charge)
    cycle(case, 140, 1000)
    assert [(line['mode'], line['charge'], line['cut']) for line in lines(caplog)] == [
        ('grid_charge', 'allowed', 'none'), ('limits', 'blocked', 'import_limit'),
        ('limits', 'blocked', 'import_limit_hold')]


def test_a_reserved_appliance_start_is_named_with_the_cut(case, caplog):
    case.app.set_armed(True)
    case.app.appliance_reserve_w = 17000
    cycle(case, 0, 1000)
    assert [(line['cut'], line['appliance_reserve']) for line in lines(caplog)] == [('import_limit', 'True')]


def test_a_full_storage_is_not_blamed_on_the_import_limit(case, caplog):
    case.app.set_armed(True)
    cycle(case, 0, 1000, soc=100)
    assert [(line['charge'], line['cut']) for line in lines(caplog)] == [('blocked', 'max_soc')]


def test_a_storage_refusing_the_grid_charge_is_named(case, caplog):
    case.app.set_armed(True)
    case.battery.apply.side_effect = lambda command, states: (
        (_ for _ in ()).throw(GridChargeUnavailable('refused')) if command.mode == 'grid_charge' else None)
    cycle(case, 0, 1000)
    assert [(line['mode'], line['cut']) for line in lines(caplog)] == [('block_discharge', 'refused_by_storage')]


def test_changes_near_the_limit_give_at_most_one_line_a_minute_and_end_with_the_last_state(case, caplog):
    case.app.set_armed(True)
    for index in range(8):  # EOS plans are read every 15 s: each cycle sees the changed order.
        cycle(case, index * 20, 1000, mode='FORCED_CHARGE' if index % 2 else 'IDLE')
    assert [line['order'] for line in lines(caplog)] == ['IDLE', 'FORCED_CHARGE', 'IDLE']
    cycle(case, 200, 1000, mode='FORCED_CHARGE')
    assert [line['order'] for line in lines(caplog)][3:] == ['FORCED_CHARGE']


def test_no_measured_or_commanded_power_reaches_the_log(case, caplog):
    case.app.set_armed(True)
    cycle(case, 0, 16013)
    record = next(record for record in caplog.records if record.getMessage().startswith('Storage control:'))
    assert not re.search(r'\d', record.getMessage())


def test_a_storage_that_is_not_controlled_is_not_logged(case, caplog):
    case.app.set_armed(False)
    cycle(case, 0, 1000)
    assert lines(caplog) == []


class TestFleetStorageLog(FleetCase):
    def test_the_shared_storage_is_logged_once_for_all_vehicles(self):
        app, ha, opts, _ = self.setup_fleet()
        app.set_armed(True)
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            app.tick(NOW, 0)
        found = [line for line in logs.output if 'Storage control:' in line]
        self.assertEqual(len(found), 1, logs.output)
        self.assertIn('order=NON_EXPORT mode=block_discharge', found[0])
