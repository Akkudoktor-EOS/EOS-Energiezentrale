"""EOS planned a device without its state of charge, as 0 %: the integration does not follow that
plan for it while it knows the state of charge itself.

The real controller over a fake Home Assistant and a mocked EOS; every cycle fetches the plan and
controls. A plan names such devices in ``soc_missing`` as ``EOS.plan()`` adds it, see
test_eos_plan_soc.py.
"""
from datetime import timedelta
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS
from custom_components.eos_energiezentrale.energy.control.plan_fallback import FALLBACK_AFTER_S
from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from custom_components.eos_energiezentrale.energy.views.status import view_state
from helpers.common import NOW, instruction, temporary_project_directory
from helpers.controller import FleetCase
from helpers.shadow import ShadowSite

SOC, MODE = Fronius.defaults['soc'], Fronius.defaults['mode']
GRID_CHARGE = 'Charge from Grid'
REQUEST = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
URL = 'http://eos:8503'


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


class Site(ShadowSite):
    """A storage and a wallbox. ``answer`` gives the plan EOS answers at the time of a cycle."""

    def __init__(self, directory, **options):
        super().__init__(directory, **options)
        self.storage, self.vehicle = self.options['battery_resource'], self.options['vehicle_resource']
        self.answer = self.planned('NON_EXPORT')
        self.app.config.eos.plan.side_effect = lambda: self.answer(self.now)
        self.app.set_control(battery=True)

    def planned(self, mode, car='IDLE', missing=()):
        def answer(now):
            when = NOW - timedelta(minutes=5)
            plan = {'id': 'plan@' + now.isoformat(), 'generated_at': now.isoformat(), 'instructions': [
                instruction(when, mode), {**instruction(when, car), 'resource_id': self.vehicle}]}
            return {**plan, 'soc_missing': list(missing)} if missing else plan
        return answer

    def empty(self):
        """What EOS plans for a storage it takes for empty: charge from the grid."""
        return self.planned('FORCED_CHARGE', missing=[self.storage])

    def cycle(self, seconds, soc=80):
        self.now = NOW + timedelta(seconds=seconds)
        self.ha.refresh(self.now)
        self.ha.rows[SOC]['state'] = str(soc)
        self.app.tick(self.now, seconds)
        # Like the coordinator, which publishes after every cycle: a short failure shows later.
        self.view()

    def run(self, start, end, step=15, **values):
        """Cycles every ``step`` seconds, returning the mode of the storage order in each."""
        modes = []
        for seconds in range(start, end, step):
            self.cycle(seconds, **values)
            modes.append(self.app.live['battery_mode'])
        return modes

    def inverter_mode(self):
        return self.ha.rows[MODE]['state']

    def grid_charge_commands(self):
        return [value for entity, value in self.ha.writes if (entity, value) == (MODE, GRID_CHARGE)]

    def view(self):
        return view_state(self.app.snapshot(self.now), self.now)

    def messages(self):
        return {notice['message'] for notice in self.view()['notices']}

    def eos_notices(self):
        return [notice for notice in self.view()['notices'] if notice['code'] in ('eos', 'eos_cached')]


def test_the_storage_keeps_its_last_plan_for_an_hour_and_then_the_failsafe_applies(directory):
    site = Site(directory)
    assert set(site.run(0, 60)) == {'NON_EXPORT'}
    # EOS plans without the state of charge from now on. The last good plan is from second 45.
    site.answer = site.empty()
    assert set(site.run(60, 3645, step=60)) == {'NON_EXPORT'}
    assert not site.grid_charge_commands()
    # Household appliances and the forecast still take the newest plan.
    assert site.app.plan['id'] == 'plan@' + site.now.isoformat()
    view = site.view()
    assert list(view['eos_cache']) == [site.storage] and view['control_status'] == 'cached_eos'
    # EOS does answer: the notice names the cause, not an outage.
    notice = next(item for item in view['notices'] if item['code'] == 'eos')
    assert notice['message'] == 'notice.eos_plan_without_soc' and notice['details']['reason'] == 'plan_without_soc'
    assert 'notice.eos_cached' not in site.messages()
    assert set(site.run(3660, 3720)) == {None}
    assert site.app.live['battery_failsafe'] == 'plan_expired' and not site.grid_charge_commands()
    assert site.view()['eos_cache'] == {}


def test_the_next_plan_with_the_state_of_charge_counts_at_once(directory):
    site = Site(directory)
    site.run(0, 60)
    site.answer = site.empty()
    site.run(60, 600)
    site.answer = site.planned('SELF_CONSUMPTION')
    site.cycle(600)
    assert site.app.live['battery_mode'] == 'SELF_CONSUMPTION' and site.app.live['battery_failsafe'] == 'off'
    assert site.eos_notices() == []


def test_after_a_restart_the_storage_starts_in_its_failsafe_and_the_vehicle_on_its_plan(directory):
    site = Site(directory)
    site.app.set_control(vehicle=True)
    site.answer = site.planned('FORCED_CHARGE', car='GRID_SUPPORT_IMPORT', missing=[site.storage])
    assert site.app.restore_pending
    assert set(site.run(0, 120)) == {None}
    assert not site.app.restore_pending and site.app.live['car_mode'] == 'GRID_SUPPORT_IMPORT'
    assert site.app.live['battery_failsafe'] == 'plan_expired' and not site.grid_charge_commands()
    assert 'notice.eos_plan_without_soc' in site.messages()
    site.answer = site.planned('NON_EXPORT')
    site.cycle(120)
    assert site.app.live['battery_mode'] == 'NON_EXPORT' and site.app.live['battery_failsafe'] == 'off'
    assert site.view()['control_status'] == 'active'


def test_after_a_restart_control_still_waits_without_any_plan(directory):
    site = Site(directory)
    site.app.config.eos.plan.side_effect = TimeoutError()
    site.run(0, 120)
    assert site.app.restore_pending and site.view()['control_status'] == 'waiting'


def test_a_plan_taken_while_the_soc_was_unreadable_stops_counting_once_it_is_readable(directory):
    site = Site(directory)
    site.run(0, 60)
    # The sensor fails for long: nothing is known here and the plan counts as before.
    site.answer = site.empty()
    site.run(60, 600, soc='unavailable')
    assert site.app.live['battery_failsafe'] == 'soc_unknown' and site.inverter_mode() == GRID_CHARGE
    # The first cycle with a reading does not follow it any more.
    site.cycle(600)
    assert site.app.live['battery_mode'] is None and site.app.live['battery_failsafe'] == 'plan_expired'
    assert site.inverter_mode() != GRID_CHARGE


def test_an_externally_planned_eos_is_treated_the_same(directory):
    site = Site(directory, eos_planning='external')
    site.run(0, 60)
    site.answer = site.empty()
    assert set(site.run(60, 600)) == {'NON_EXPORT'}
    assert 'notice.eos_plan_without_soc' in site.messages()


@pytest.mark.parametrize('storage_missing', [False, True])
def test_an_externally_planned_vehicle_still_follows_its_plan(directory, storage_missing):
    # Its goal lives in the other tool, there is no fallback here, and no value is sent to EOS.
    site = Site(directory, eos_planning='external')
    site.app.set_control(vehicle=True)
    site.answer = site.planned('NON_EXPORT', car='GRID_SUPPORT_IMPORT',
                               missing=[site.vehicle, *[site.storage] * storage_missing])
    site.run(0, 2400)
    assert site.app.soc == pytest.approx(40)
    assert site.app.live['car_mode'] == 'GRID_SUPPORT_IMPORT' and site.app.commanded_car_w > 0
    assert ('notice.eos_plan_without_soc' in site.messages()) is storage_missing


def test_a_vehicle_keeps_its_last_plan_for_five_minutes_while_the_storage_takes_the_new_one(directory):
    site = Site(directory)
    site.answer = site.planned('NON_EXPORT', car='GRID_SUPPORT_IMPORT')
    site.run(0, 60)
    assert site.app.soc == pytest.approx(40)
    site.answer = site.planned('SELF_CONSUMPTION', car='IDLE', missing=[site.vehicle])
    site.cycle(60)
    assert (site.app.live['battery_mode'], site.app.live['car_mode']) == ('SELF_CONSUMPTION', 'GRID_SUPPORT_IMPORT')
    site.run(75, 360)
    assert site.app.live['car_mode'] == 'GRID_SUPPORT_IMPORT'
    site.cycle(360)
    assert (site.app.live['battery_mode'], site.app.live['car_mode']) == ('SELF_CONSUMPTION', None)


def test_a_vehicle_with_a_goal_then_charges_on_its_own_fallback(directory):
    site = Site(directory)
    goal = {'id': 'work', 'schedule': 'once', 'target_soc': 80,
            'departure': (NOW + timedelta(hours=12)).isoformat()}
    site.app.config.daily = daily_settings({**site.app.config.daily, 'charge_plans': [goal]},
                                           site.options['regulation_interval_s'])
    site.app.set_control(vehicle=True)
    site.run(0, 60)
    site.answer = site.planned('NON_EXPORT', missing=[site.vehicle])
    site.run(60, 60 + FALLBACK_AFTER_S)
    assert site.app.live['plan_fallback'] == 'off'
    site.run(60 + FALLBACK_AFTER_S, 120 + FALLBACK_AFTER_S)
    assert site.app.live['plan_fallback'] == 'charge'


def test_a_vehicle_without_a_state_of_charge_source_is_followed_as_before(directory):
    site = Site(directory, car_soc_entity='')
    site.answer = site.planned('NON_EXPORT', car='GRID_SUPPORT_IMPORT', missing=[site.vehicle])
    site.run(0, 60)
    assert site.app.soc is None and site.app.live['car_mode'] == 'GRID_SUPPORT_IMPORT'
    assert 'eos' not in site.app.errors and 'notice.eos_plan_without_soc' not in site.messages()


@pytest.mark.parametrize(('minutes', 'vehicle_planned', 'reason'), (
    (120, True, 'plan_stale'), (0, False, 'plan_incomplete'), (0, True, 'plan_without_soc')))
def test_an_older_plan_and_a_missing_instruction_are_named_first(directory, minutes, vehicle_planned, reason):
    site = Site(directory)
    site.cycle(0)
    candidate = site.empty()(NOW - timedelta(minutes=minutes))
    if not vehicle_planned:
        candidate['instructions'] = candidate['instructions'][:1]
    site.app.apply_eos_plan(candidate, NOW)
    assert [notice['details']['reason'] for notice in site.eos_notices()] == [reason]


def eos_server(site, solution):
    """Answers of EOS for the real client: the plan of ``site.answer`` and ``solution()``."""
    def request(url, **_):
        if url.endswith('/v1/energy-management/plan'):
            return site.answer(site.now)
        answer = solution()
        if isinstance(answer, Exception):
            raise answer
        return answer
    return request


@pytest.mark.parametrize('code', [404, 422])
def test_an_eos_with_the_genetic_optimizer_is_followed_as_before(directory, code):
    site = Site(directory)
    with patch(REQUEST, side_effect=eos_server(site, lambda: HTTPError(URL, code, 'no', Message(), None))):
        site.app.config.eos.plan.side_effect = EOS(URL).plan
        assert set(site.run(0, 60)) == {'NON_EXPORT'}
    assert site.eos_notices() == []


@pytest.mark.parametrize('failure', [TimeoutError(), HTTPError(URL, 500, 'error', Message(), None)])
def test_a_new_plan_waits_while_its_solution_is_unanswered(directory, failure):
    site = Site(directory)
    silent = []

    def solution():
        return failure if silent else {'energy_management_plan_id': site.answer(site.now)['id'], 'warnings': []}

    with patch(REQUEST, side_effect=eos_server(site, solution)):
        site.app.config.eos.plan.side_effect = EOS(URL).plan
        site.run(0, 60)
        silent.append(True)
        site.answer = site.planned('SELF_CONSUMPTION')
        # Like a plan request without an answer: the storage follows its last plan.
        assert set(site.run(60, 600)) == {'NON_EXPORT'}
        assert [notice['code'] for notice in site.eos_notices()] == ['eos_cached']
        silent.clear()
        site.cycle(600)
    assert site.app.live['battery_mode'] == 'SELF_CONSUMPTION' and site.eos_notices() == []


class FleetWithoutSoc(FleetCase):
    @staticmethod
    def plan(seconds, battery, cars, missing=()):
        when = NOW - timedelta(minutes=5)
        result = {'id': f'plan@{seconds}', 'generated_at': (NOW + timedelta(seconds=seconds)).isoformat(),
                  'instructions': [instruction(when, battery),
                                   *({**instruction(when, mode), 'resource_id': car}
                                     for car, mode in zip(('ev1', 'ev2'), cars))]}
        return {**result, 'soc_missing': list(missing)} if missing else result

    @staticmethod
    def car_modes(app):
        return {child.config.options['vehicle_resource']: child.live['car_mode'] for _, child, _ in app.controllers}

    def test_only_the_vehicle_eos_planned_without_its_state_of_charge_keeps_its_last_plan(self):
        app, _, _, _ = self.setup_fleet()
        plan = self.plan

        def modes():
            return self.car_modes(app)

        app.set_armed(True)
        app.config.eos.plan.return_value = plan(0, 'NON_EXPORT', ('NON_EXPORT', 'NON_EXPORT'))
        app.tick(NOW, 0)
        self.assertEqual([child.soc for _, child, _ in app.controllers], [40, 40])
        app.config.eos.plan.return_value = plan(15, 'SELF_CONSUMPTION', ('IDLE', 'IDLE'), missing=['ev2'])
        app.tick(NOW + timedelta(seconds=15), 15)
        self.assertEqual(app.live['battery_mode'], 'SELF_CONSUMPTION')
        self.assertEqual(modes(), {'ev1': 'IDLE', 'ev2': 'NON_EXPORT'})
        # Refused at second 15: the last plan of ev2 counts for five minutes.
        app.tick(NOW + timedelta(seconds=270), 270)
        self.assertEqual(modes(), {'ev1': 'IDLE', 'ev2': 'NON_EXPORT'})
        app.tick(NOW + timedelta(seconds=315), 315)
        self.assertEqual(modes(), {'ev1': 'IDLE', 'ev2': None})

    def test_externally_planned_vehicles_take_the_newest_plan_without_their_state_of_charge(self):
        app, _, _, _ = self.setup_fleet(eos_planning='external')
        app.set_armed(True)
        for seconds, mode in ((0, 'NON_EXPORT'), (15, 'IDLE')):
            app.config.eos.plan.return_value = self.plan(seconds, 'NON_EXPORT', (mode, mode), missing=['ev1', 'ev2'])
            app.tick(NOW + timedelta(seconds=seconds), seconds)
            self.assertEqual([child.soc for _, child, _ in app.controllers], [40, 40])
            self.assertEqual(self.car_modes(app), {'ev1': mode, 'ev2': mode})
