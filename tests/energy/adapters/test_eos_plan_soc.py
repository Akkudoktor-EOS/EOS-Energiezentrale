"""EOS.plan(): the devices EOS planned without a state of charge, named only by the solution of that run.

The recorded plan and solution of one run of an invented installation (``tests/fixtures/eos``).
"""
from email.message import Message
import json
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS, devices_without_soc
from helpers.common import FIXTURES

REQUEST = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
URL = 'http://eos:8503'
PLAN = URL + '/v1/energy-management/plan'
SOLUTION = URL + '/v1/energy-management/optimization/solution/OHMRAKEL42'


def load(name):
    return json.loads((FIXTURES / 'eos' / name).read_text(encoding='utf-8'))


def refused(url, code):
    return HTTPError(url, code, 'refused', Message(), None)


def warning(code, *devices):
    return {'code': code, 'message': 'planned as 0 %', 'devices': list(devices)}


class Server:
    """EOS with the recorded plan and solution. ``plans`` and ``solutions`` are given one after the
    other and the last one stays; an exception stands for a failed request."""

    def __init__(self, *warnings):
        self.plan = load('plan_OHMRAKEL42.json')
        self.solution = {**load('solution_OHMRAKEL42.json'), 'warnings': list(warnings)}
        self.plans, self.solutions = [self.plan], [self.solution]
        self.asked = []

    def __call__(self, url, **_):
        self.asked.append(url)
        queue = {PLAN: self.plans, SOLUTION: self.solutions}[url]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def solutions_read(self):
        return self.asked.count(SOLUTION)


@pytest.fixture
def server():
    eos = Server(warning('battery_soc_missing', 'battery1'), warning('vehicle_soc_missing', 'ev2'),
                 warning('vehicle_target_unreachable', 'ev1'))
    with patch(REQUEST, side_effect=eos):
        yield eos


def test_the_plan_names_the_devices_eos_planned_without_a_state_of_charge(server):
    plan = EOS(URL).plan()
    assert plan == {**server.plan, 'soc_missing': ['battery1', 'ev2']}


def test_each_plan_is_checked_once(server):
    client = EOS(URL)
    assert client.plan() == client.plan()
    assert server.solutions_read() == 1
    newer = {**server.plan, 'id': 'plan-ohmrakel42@next'}
    server.plans = [newer]
    server.solutions = [{**server.solution, 'energy_management_plan_id': newer['id'], 'warnings': []}]
    # A plan with nothing missing is returned as EOS answers it.
    assert client.plan() == newer and client.plan() == newer
    assert server.solutions_read() == 2


@pytest.mark.parametrize('code', [404, 422])
def test_an_eos_without_this_optimizer_names_no_device(server, code):
    server.solutions = [refused(SOLUTION, code)]
    client = EOS(URL)
    assert client.plan() == server.plan and client.plan() == server.plan
    assert server.solutions_read() == 1


@pytest.mark.parametrize('failure', [TimeoutError(), URLError(TimeoutError()), ConnectionResetError(), ValueError(),
                                     refused(SOLUTION, 500), refused(SOLUTION, 503)])
def test_without_an_answer_the_new_plan_counts_as_not_read(server, failure):
    server.solutions = [failure, server.solution]
    client = EOS(URL)
    with pytest.raises(type(failure)):
        client.plan()
    assert client.plan()['soc_missing'] == ['battery1', 'ev2']


def test_the_answers_of_two_runs_are_never_mixed(server):
    newer = {**server.plan, 'id': 'plan-ohmrakel42@next'}
    of_newer = {**server.solution, 'energy_management_plan_id': newer['id'], 'warnings': []}
    # A run ended between the two requests: the second attempt reads its plan.
    server.plans, server.solutions = [server.plan, newer], [of_newer]
    assert EOS(URL).plan() == newer
    server.plans = [server.plan]
    with pytest.raises(ValueError, match='different runs'):
        EOS(URL).plan()


def test_a_solution_without_a_plan_id_says_nothing_about_the_plan(server):
    server.solutions = [{**server.solution, 'energy_management_plan_id': None}]
    assert EOS(URL).plan() == server.plan


def test_a_plan_without_an_id_is_not_checked(server):
    server.plans = [{'generated_at': server.plan['generated_at'], 'instructions': []}]
    assert EOS(URL).plan() == server.plans[0]
    assert server.solutions_read() == 0


@pytest.mark.parametrize('solution', [None, {}, {'warnings': None}, {'warnings': 'x'}, {'warnings': ['x', 7]},
                                      {'warnings': [{'code': 'battery_soc_missing'}]},
                                      {'warnings': [{'code': 'battery_soc_missing', 'devices': 'battery1'}]},
                                      {'warnings': [{'code': 'battery_soc_missing', 'devices': [1, None]}]},
                                      {'warnings': [warning('thermal_not_planned', 'heatpump')]}])
def test_only_named_devices_of_the_two_codes_count(solution):
    assert devices_without_soc(solution) == []
