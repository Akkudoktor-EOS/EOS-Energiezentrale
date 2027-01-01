"""Storage commands near a threshold: more import is covered at once, everything else waits."""
from datetime import timedelta
from functools import partial
import json
from random import Random
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
from custom_components.eos_energiezentrale.energy.control.storage_power import PeakShavingHold
from custom_components.eos_energiezentrale.energy.model.domain import (
    GRID_CHARGE_HOLD_S, Instruction, battery_command)
from helpers.common import DEFAULTS, instruction, NOW, temporary_project_directory
from helpers.controller import definitions, LocalHA
from helpers.plant import Plant, RATED_W, STORAGE, writes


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


def test_peak_shaving_only_follows_what_the_readings_prove():
    hold = PeakShavingHold()
    # 300 W are needed for certain, up to 1500 W are possible as long as the readings disagree.
    assert hold.permit(300, 1500, clock=0) == 300
    assert hold.permit(1000, 1500, clock=5) == 1000
    assert hold.permit(-500, 800, clock=5 + GRID_CHARGE_HOLD_S) == 800
    assert hold.permit(-500, 2000, clock=5 + 2 * GRID_CHARGE_HOLD_S) == 800
    assert hold.permit(-500, -400, clock=5 + 2 * GRID_CHARGE_HOLD_S) == 0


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
    # In the cycle in which the load rises above everything seen before, and up to 10 s longer if
    # the storage has just changed its power: until then the meter may not show that change.
    assert len(over) <= 14 and max(over, default=0) <= 5600


@pytest.mark.parametrize('threshold', [None, 4000, 5000, 8000])
def test_the_mode_peak_shaving_holds_its_value_with_any_threshold(plant, threshold):
    """The mode covers import above the grid limit, also below a higher threshold of EOS."""
    site, random = plant(grid_limit_w=5000), Random(1)
    site.battery_plan, site.threshold = ('PEAK_SHAVING', 1), threshold
    rows = site.run(1800, lambda: 6000 + random.uniform(-300, 300))
    assert len(writes(rows, STORAGE['discharge_limit'])) <= 20
    covered = min(threshold or 5000, 5000)
    # As in test_peak_shaving_keeps_the_import_below_the_threshold.
    assert sum(row['grid'] > covered for row in rows[1:]) <= 14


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


GRID, STORED = 'grid_entity', (STORAGE['charge_power'], STORAGE['discharge_power'])


@pytest.fixture(params=[(5, 5), (10, 5), (15, 5), (40, 5), (5, 15), (10, 15)], ids='meter {0[0]} s, storage {0[1]} s'.format)
def slow_plant(plant, request):
    """A site whose grid meter and storage report only every few seconds."""
    def build(**options):
        site = plant(**options)
        meter, storage = request.param
        site.report_every_s = {site.options[GRID]: meter, **dict.fromkeys(STORED, storage)}
        return site
    return build


@pytest.mark.parametrize('mode, factor, options', [
    ('NON_EXPORT', 1, {}), ('FORCED_CHARGE', .4, {}), ('PEAK_SHAVING', 1, {'grid_limit_w': 5000})])
def test_slow_readings_do_not_raise_the_discharge_above_the_need(slow_plant, mode, factor, options):
    site = slow_plant(**options)
    site.battery_plan, site.threshold = (mode, factor), None if options else 5000
    site.run(60, 3000)
    rows = site.run(600, 6000)
    assert max(row['discharge'] for row in rows) == 1000
    assert {row['grid'] for row in rows[8:]} == {5000}


@pytest.mark.parametrize('late_meter, storage', [(1, 5), (2, 5), (2, 15)])
def test_a_late_meter_does_not_raise_the_discharge_above_the_need(tmp_path, late_meter, storage):
    site = LatePlant(tmp_path / 'site')
    site.late_meter, site.report_every_s = late_meter, dict.fromkeys(STORED, storage)
    site.app.set_armed(True)
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    site.run(60, 3000)
    site.run(120, 6000)
    site.run(120, 6300)
    # The first readings show what the storage did before it was controlled.
    controlled = [discharge for _, discharge, _ in site.seen[12:]]
    assert max(controlled) == controlled[-1] == 1300


def test_peak_shaving_goes_on_when_the_system_clock_is_set_back(plant):
    site = plant()
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    site.run(120, 6000)
    site.clock_offset = -60
    # The load rises by 100 W every 30 s; each step is covered in the next cycle.
    rows = site.run(300, lambda: 6000 + 100 * ((site.seconds - 120) // 30))
    assert max(row['grid'] for row in rows) <= 5100


def test_short_peaks_do_not_discharge_more_with_a_slow_meter(slow_plant):
    site = slow_plant()
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    rows = [row for _ in range(3) for row in site.run(30, 6000) + site.run(570, 3000)]
    # Each peak holds its 1000 W for 300 s and up to one report of the meter longer.
    assert sum(row['discharge'] for row in rows) * 5 <= 3 * 1000 * (GRID_CHARGE_HOLD_S + 40)


def test_a_load_that_falls_with_the_end_of_peak_shaving_does_not_start_it_again(slow_plant):
    site = slow_plant()
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    site.run(60, 3000)
    site.run(60, 6000)
    load, rows = 4700, []
    for _ in range(120):
        rows.append(site.step(load))
        if 'Block Discharging' in writes(rows[-1:], STORAGE['mode']):
            load = 4550
    assert load == 4550 and writes(rows, STORAGE['mode']) == ['Block Discharging']


def test_peak_shaving_starts_anew_after_control_was_switched_off(plant):
    site = plant()
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 3000
    assert site.run(30, 7000)[-1]['discharge'] == 4000
    site.app.set_armed(False)
    site.run(15, 2000)
    site.app.set_armed(True)
    # The first cycle still shows what the storage does on its own.
    assert {row['discharge'] for row in site.run(60, 2000)[1:]} == {0}


def test_peak_shaving_in_shadow_mode_counts_what_the_storage_does_on_its_own(tmp_path):
    """The storage does not follow the recorded commands: its own discharge covers the house."""
    site = Plant(tmp_path / 'site')
    site.app.set_control(battery='shadow')
    site.battery_plan, site.threshold = ('NON_EXPORT', 1), 5000
    site.run(60, 4000)
    # The storage discharges 4760 W by itself, so the grid shows 1240 W; without it, it would be 6000 W.
    rows = site.run(60, 6000)
    assert {(row['discharge'], row['grid']) for row in rows} == {(RATED_W, 6000 - RATED_W)}
    command = site.app.shadow.view('battery')['commands'][0]
    assert float(command['writes'][STORAGE['discharge_limit']]) == 1000
    # Switched on, the value found in shadow mode does not count: 4500 W need no discharge.
    site.app.set_control(battery=True)
    assert {row['discharge'] for row in site.run(60, 4500)[1:]} == {0}


@pytest.fixture
def fleet():
    """Two vehicles on one storage; ``cycle`` returns the storage command for these readings."""
    with temporary_project_directory() as directory:
        options = {**DEFAULTS, 'vehicles': json.dumps(definitions()), 'heat_entity': '', 'phase_wait_s': 10}
        ha = LocalHA(options)
        app = create_controller(ha, options, directory)
        app.config.eos = Mock()
        app.config.eos.solution.return_value = {}
        app.battery_driver.apply, app.battery_driver.release = Mock(), Mock()
        ha.rows[options['pv_entity']]['state'] = '0'

        def cycle(seconds, grid, discharge, *, grid_age=0, threshold=5000):
            now = NOW + timedelta(seconds=seconds)
            for entity, row in ha.rows.items():
                reported = now - timedelta(seconds=grid_age if entity == options[GRID] else 0)
                row['last_reported'] = row['last_updated'] = reported.isoformat()
            ha.rows[options[GRID]]['state'] = str(grid)
            ha.rows[STORAGE['discharge_power']]['state'] = str(discharge)
            app.config.eos.plan.return_value = {
                'generated_at': now.isoformat(), 'id': 'plan-ohmrakel42@test', 'instructions': [
                    {**instruction(NOW, 'NON_EXPORT'), 'peak_shaving_threshold_w': threshold},
                    *({**instruction(NOW, 'IDLE', 0), 'resource_id': row['resource']} for row in definitions())]}
            app.tick(now, seconds)
            return app.battery_driver.apply.call_args.args[0]
        cycle.app = app
        app.set_armed(True)
        yield cycle


def test_a_fleet_covers_a_peak_with_the_power_it_needs_and_holds_it(fleet):
    assert fleet(0, 3000, 0).mode == 'block_discharge'
    assert fleet(5, 6000, 0).discharge_w == 1000
    # The storage already discharges, the grid reading is still the one before.
    assert fleet(10, 6000, 1000, grid_age=5).discharge_w == 1000
    assert fleet(20, 5000, 1000).discharge_w == 1000
    assert fleet(25, 3000, 1000).discharge_w == 1000
    assert fleet(5 + GRID_CHARGE_HOLD_S, 3000, 1000).mode == 'block_discharge'


def test_a_grid_reading_older_than_every_storage_reading_does_not_count_a_new_discharge(fleet):
    # A grid reading counts for almost 45 s; until the next one the discharge stays.
    assert [fleet(age, 6000, 1000 if age else 0, grid_age=age + 4).discharge_w
            for age in range(0, 41, 5)] == [1000] * 9


def test_a_fleet_starts_peak_shaving_anew_after_control_was_switched_off(fleet):
    fleet(0, 3000, 0)
    assert fleet(5, 6000, 0).discharge_w == 1000
    fleet.app.set_armed(False)
    fleet.app.set_armed(True)
    assert fleet(10, 3000, 0).mode == 'block_discharge'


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


class ExportPlant(Plant):
    """A site whose storage may also discharge to the grid."""
    EXPORT = 'number.grid_discharge'

    def __init__(self, directory, **options):
        super().__init__(directory, allow_battery_export=True,
                         battery_parameters=json.dumps({**STORAGE, 'grid_discharge': self.EXPORT}), **options)
        self.ha.put(self.EXPORT, 0, 'W', min=0, max=RATED_W, step=10)
        self.app.set_armed(True)

    def powers(self, house, pv):
        if self.value(STORAGE['mode']) != 'Discharge to Grid':
            return super().powers(house, pv)
        discharge = self.value(self.EXPORT)
        return 0, 0, discharge, house - pv - discharge


@pytest.mark.parametrize('meter, storage', [(5, 5), (10, 5), (15, 15)])
@pytest.mark.parametrize('before, after, threshold', [(1500, 4500, 500), (3000, 6000, 2000)])
def test_a_forced_discharge_keeps_its_rise_after_a_load_step(tmp_path, before, after, threshold, meter, storage):
    site = ExportPlant(tmp_path / 'site')
    site.report_every_s = {site.options[GRID]: meter, **dict.fromkeys(STORED, storage)}
    site.battery_plan, site.threshold = ('FORCED_DISCHARGE', .2), threshold
    site.run(120, before)
    rows = site.run(300, after)
    assert {row['discharge'] for row in rows[4:]} == {4000}
    assert len(writes(rows, site.EXPORT)) == 1
    # Afterwards it exports no more than planned, at most until the readings show its rise.
    assert {row['discharge'] for row in site.run(60, 500)[4:]} == {950}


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
