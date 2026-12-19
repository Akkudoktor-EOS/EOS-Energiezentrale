"""Plausibility of the synthetic household and the EOS stand-in behind the documentation screenshots."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import sys

import pytest

from custom_components.eos_energiezentrale.energy.adapters.history import forecast_rows
from helpers.common import ROOT

TOOLS = ROOT / 'tools' / 'screenshots'


def load(name):
    if str(TOOLS) not in sys.path:
        sys.path.insert(0, str(TOOLS))
    spec = importlib.util.spec_from_file_location(name, TOOLS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


model = load('model')
fake_eos = load('fake_eos')
START = datetime(2026, 4, 20, tzinfo=model.ZONE).astimezone(timezone.utc)
END = START + timedelta(days=4)


def balance_error(row):
    supply = row['solar'] + max(0, row['grid']) + row['battery_discharge']
    demand = row['house'] + row['heat'] + row['car'] + row['battery_charge'] + max(0, -row['grid'])
    return abs(supply - demand)


@pytest.fixture(scope='module')
def rows():
    return list(model.simulate(START, END))


def test_every_step_satisfies_the_ac_balance_and_the_device_limits(rows):
    assert max(balance_error(row) for row in rows) < 0.2
    for row in rows:
        assert model.BATTERY_MIN - 1e-6 <= row['battery_soc'] <= model.BATTERY_MAX + 1e-6
        assert 0 <= row['car_soc'] <= 100
        assert row['solar'] <= model.INVERTER_W
        assert row['battery_charge'] <= model.BATTERY_W and row['battery_discharge'] <= model.BATTERY_W
        assert not (row['battery_charge'] and row['battery_discharge'])
        assert row['car'] == 0 or row['car_connected']
        assert row['house_total'] == pytest.approx(row['house'] + row['heat'] + row['car'], abs=0.2)


def test_the_soc_follows_the_stored_energy_with_losses(rows):
    hours = model.STEP.total_seconds() / 3600
    for before, after in zip(rows, rows[1:]):
        stored = (before['battery_charge'] * model.BATTERY_EFFICIENCY
                  - before['battery_discharge'] / model.BATTERY_EFFICIENCY) * hours
        assert (after['battery_soc'] - before['battery_soc']) * model.BATTERY_WH / 100 == pytest.approx(stored, abs=3)


def test_the_household_is_reproducible_and_seasonal(rows):
    assert list(model.simulate(START, END)) == rows
    noon = [row for row in rows if datetime.fromisoformat(row['time']).astimezone(model.ZONE).hour == 13]
    night = [row for row in rows if datetime.fromisoformat(row['time']).astimezone(model.ZONE).hour == 2]
    assert min(row['solar'] for row in noon) > 1000
    assert max(row['solar'] for row in night) == 0
    daily_pv = sum(row['solar'] for row in rows) * model.STEP.total_seconds() / 3600 / 4000
    assert 15 < daily_pv < 60  # kWh per day of a 9.9 kWp system in late April


def test_a_controlled_step_keeps_the_balance_under_every_storage_mode():
    moment = datetime(2026, 4, 23, 10, 40, tzinfo=timezone.utc)
    for battery in (('auto', 0, 0, 0), ('limits', 1000, 500, 0), ('block', 5000, 0, 0), ('grid', 0, 0, 3000)):
        state = model.State(battery_wh=model.BATTERY_WH * 0.5)
        row = model.controlled_step(state, moment, car_w=3680, battery=battery)
        assert balance_error(row) < 0.2
        if battery[0] in ('block', 'grid'):
            assert row['battery_discharge'] == 0
        if battery[0] == 'limits':
            assert row['battery_charge'] <= 1000 and row['battery_discharge'] <= 500


def test_the_eos_stand_in_answers_in_the_eos_0_4_format_the_integration_reads():
    state = model.State(battery_wh=model.BATTERY_WH * 0.6, car_wh=model.CAR_WH * 0.4)
    now = datetime(2026, 4, 23, 10, 40, tzinfo=timezone.utc)
    eos = fake_eos.EOS(lambda: state, lambda: now)
    solution = eos.solution(now)
    assert solution['start_solution_datetime'] is None and 0 < solution['first_slot_fraction'] <= 1
    health = eos.health(now)
    # The integration completes the start from /v1/health, as for EOS 0.4.
    start = datetime.fromisoformat(health['energy-management']['start_datetime'].replace('Z', '+00:00'))
    assert start.astimezone(model.ZONE).hour == solution['start_hour']
    rows = forecast_rows({**solution, 'start_solution_datetime': start.isoformat(),
                          'start_timezone': 'Europe/Berlin'}, now)
    assert len(rows) >= 24
    first = rows[0]
    assert first['solar'] == pytest.approx(model.pv_power(now.astimezone(model.ZONE), model.day_of(now.date()), True), rel=0.15)
    assert first['battery_soc'] == pytest.approx(60, abs=0.01)
    plan = eos.plan(now)
    assert {item['resource_id'] for item in plan['instructions']} == {'battery1', 'ev1'}
    assert datetime.fromisoformat(plan['generated_at']) <= now


def test_the_eos_stand_in_plans_the_car_to_its_goal_before_departure():
    state = model.State(car_wh=model.CAR_WH * 0.3)
    now = datetime(2026, 4, 23, 15, 0, tzinfo=timezone.utc)
    eos = fake_eos.EOS(lambda: deepcopy(state), lambda: now)
    departure = datetime(2026, 4, 24, 7, 15, tzinfo=model.ZONE)
    eos.handle('PUT', '/v1/config/devices/electric_vehicles', {'ev1': {
        **eos.config['devices']['electric_vehicles']['ev1'], 'min_soc_percentage': 80,
        'min_soc_deadline_datetime': departure.isoformat()}})
    slots = eos.forecast(now)
    before = [slot for slot in slots if slot['time'] < departure]
    assert any(slot['car_mode'] == 'GRID_SUPPORT_IMPORT' for slot in before)
    assert before[-1]['first']['car_soc'] >= 79
