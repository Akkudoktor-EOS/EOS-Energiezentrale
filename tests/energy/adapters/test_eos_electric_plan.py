"""The electrical heat plan and the rated power from EOS: failures first, then the normal course.

EOS 0.4.1 publishes ``<source>_planned_electric_w`` in the general solution; the OHMRAKEL42 solution
names that solution in ``optimization_solution_id``. The heat plan must survive every failure of the
extra request.
"""
from datetime import datetime, timedelta, timezone
import logging
from urllib.error import HTTPError, URLError
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS

REQUEST = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
START = datetime(2026, 12, 9, 17, 30, tzinfo=timezone.utc)
RUN = 'optimization-ohmrakel42@run-1'
PATHS = {'plan': 'v1/energy-management/thermal-plan', 'ohmrakel': 'v1/energy-management/optimization/solution/OHMRAKEL42',
         'general': 'v1/energy-management/optimization/solution', 'config': 'v1/config'}


def ohmrakel(identity=RUN):
    return {'start_datetime': START.isoformat(), 'interval_seconds': 900, 'controls': {'heatpump1_heat_w': [3000.0] * 4},
            'optimization_solution_id': identity, 'warnings': []}


def general(identity=RUN, watts=(500.0, 900.0, 1500.0, 0.0)):
    return {'id': identity, 'prediction': {'data': {
        (START + timedelta(minutes=15 * k)).isoformat(): {'heatpump1_planned_electric_w': value}
        for k, value in enumerate(watts)}}}


class FakeEOS:
    """Routes by path; an Exception as an answer is raised. ``requested`` lists the paths asked for."""

    def __init__(self, **answers):
        self.answers = {'plan': [], 'ohmrakel': ohmrakel(), 'general': general(), 'config': {}, **answers}
        self.requested = []

    def __call__(self, url, **_):
        path = url.split('://', 1)[1].split('/', 1)[1]
        self.requested.append(path)
        name = next(name for name, value in PATHS.items() if value == path)
        answer = self.answers[name]
        if isinstance(answer, Exception):
            raise answer
        return answer


def http(code):
    return HTTPError('http://eos', code, 'error', {}, None)


def test_a_failing_electrical_request_leaves_the_heat_plan_and_is_logged_once_per_outage(caplog):
    eos = EOS('http://eos:8503')
    fake = FakeEOS(general=http(500))
    with patch(REQUEST, side_effect=fake), caplog.at_level(logging.WARNING):
        for _ in range(3):
            plan, solution = result = eos.thermal()
        assert (plan, solution['optimization_solution_id'], result.electric) == ([], RUN, None)
        assert caplog.text.count('eos_electric_plan') == 1 and 'HTTPError' in caplog.text
        # It is asked again every time (nothing was cached) and the end of the outage is a normal result.
        assert fake.requested.count(PATHS['general']) == 3
        fake.answers['general'] = general()
        assert eos.thermal().electric is not None
        # A new run and a new outage is logged again, once.
        fake.answers.update(ohmrakel=ohmrakel('optimization-ohmrakel42@run-2'), general=URLError('down'))
        eos.thermal(), eos.thermal()
    assert caplog.text.count('eos_electric_plan') == 2 and 'URLError' in caplog.text


@pytest.mark.parametrize('answer', [general(identity='optimization-ohmrakel42@run-2'), None, [], {'id': RUN},
                                    general(watts=(None, -1.0, 'x', None))])
def test_the_electrical_plan_of_another_run_or_without_the_column_is_none_but_the_pair_stays(answer):
    with patch(REQUEST, side_effect=FakeEOS(general=answer)):
        result = EOS('http://eos').thermal()
    assert result == ([], ohmrakel()) and result.electric is None


def test_without_a_name_for_the_general_solution_or_without_a_solution_nothing_more_is_requested():
    for answers in ({'ohmrakel': {**ohmrakel(), 'optimization_solution_id': None}}, {'ohmrakel': http(404)}):
        fake = FakeEOS(**answers)
        with patch(REQUEST, side_effect=fake):
            result = EOS('http://eos').thermal()
        assert result.electric is None and PATHS['general'] not in fake.requested


def test_the_electrical_plan_is_fetched_once_per_run_and_again_for_the_next_run():
    eos, fake = EOS('http://eos:8503'), FakeEOS()
    with patch(REQUEST, side_effect=fake):
        first, second = eos.thermal(), eos.thermal()
        assert first.electric == second.electric == {START + timedelta(minutes=15 * k): w for k, w in enumerate((500.0, 900.0, 1500.0, 0.0))}
        assert fake.requested.count(PATHS['general']) == 1
        fake.answers.update(ohmrakel=ohmrakel('optimization-ohmrakel42@run-2'), general=general('optimization-ohmrakel42@run-2', (1.0,) * 4))
        third = eos.thermal()
    assert set(third.electric.values()) == {1.0} and fake.requested.count(PATHS['general']) == 2


def test_an_eos_without_the_column_is_asked_once_per_run_too():
    eos, fake = EOS('http://eos:8503'), FakeEOS(general={'id': RUN, 'prediction': {'data': {START.isoformat(): {'other': 1.0}}}})
    with patch(REQUEST, side_effect=fake):
        assert eos.thermal().electric is None and eos.thermal().electric is None
    assert fake.requested.count(PATHS['general']) == 1


# The rated power ----------------------------------------------------------------------------------------
def configuration(power):
    return {'devices': {'heat_sources': {'heatpump1': {'max_electric_power_w': power, 'enabled': True}}}}


@pytest.mark.parametrize(('configured', 'expected'), [
    (configuration(1500), 1500.0), (configuration(1499.5), 1499.5), (configuration('2500'), 2500.0),
    (configuration(0), None), (configuration(-5), None), (configuration(True), None), (configuration('x'), None),
    (configuration(None), None), (configuration(5e6), None),
    ({}, None), ({'devices': {}}, None), ({'devices': {'heat_sources': {}}}, None), ({'devices': {'heat_sources': {'heatpump1': 'x'}}}, None),
    ({'devices': {'heat_sources': {'heatpump2': {'max_electric_power_w': 900}}}}, None), ([], None), (None, None),
])
def test_the_rated_power_is_the_maximum_electrical_input_of_the_eos_heat_source(configured, expected):
    with patch(REQUEST, side_effect=FakeEOS(config=configured)):
        assert EOS('http://eos').heat_source_power() == expected


def test_an_unreachable_eos_raises_for_the_rated_power_and_the_caller_decides():
    with patch(REQUEST, side_effect=FakeEOS(config=http(503))), pytest.raises(HTTPError):
        EOS('http://eos').heat_source_power()
