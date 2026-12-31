"""Charging values EOS has for a vehicle: taken over, completed only where they are missing."""
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS
from custom_components.eos_energiezentrale.energy.eos.vehicle_values import charge_steps, missing_values, vehicle_values
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError
from helpers.eos_setup import Backend

REQUEST = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
FULL = {'device_id': 'e-auto', 'capacity_wh': 60000, 'max_charge_power_w': 11040, 'charge_rates': [0., .5, 1.]}
AGREED = {'capacity_wh': 50000, 'max_charge_power_w': 3680., 'charge_rates': [0., 1.]}


@pytest.mark.parametrize('device, missing', [
    (FULL, ()),
    ({**FULL, 'charge_rates': None}, ()),  # EOS uses its own steps.
    ({**FULL, 'charge_rates': [0.]}, ('charge_rates',)),
    ({**FULL, 'charge_rates': []}, ('charge_rates',)),
    ({**FULL, 'max_charge_power_w': 0}, ('max_charge_power_w',)),
    ({'battery_profile': 'generic-nmc', 'effective_nominal_capacity_wh': 60000, 'effective_max_charge_power_w': 11000}, ()),
    ({'battery_profile': 'generic-nmc', 'profile_adjustment': None}, ('capacity_wh', 'max_charge_power_w')),
    (None, ('capacity_wh', 'max_charge_power_w', 'charge_rates')),
])
def test_missing_values_are_recognized(device, missing):
    assert missing_values(vehicle_values(device)) == missing


@pytest.mark.parametrize('maximum, current, phases, steps', [
    (11040, 16, 3, [0., .375, .4375, .5, .5625, .625, .6875, .75, .8125, .875, .9375, 1.]),
    (2760, 16, 1, [0., .5, .583333333, .666666667, .75, .833333333, .916666667, 1.]),  # Never above the power of EOS.
    (1000, 16, 1, [0., 1.]),
])
def test_charge_steps_are_relative_to_the_power_of_eos(maximum, current, phases, steps):
    assert charge_steps(maximum, current, phases) == steps


@pytest.fixture
def backend():
    backend = Backend()
    with patch(REQUEST, side_effect=backend.request):
        yield backend


def client(**modes):
    return EOS('http://eos:8503', None, **{'external': True, 'vehicle_goals': True, **modes})


def puts(backend):
    return [(path, payload) for method, path, payload in backend.calls if method == 'PUT']


def test_only_the_missing_value_is_written_and_the_configuration_is_saved(backend):
    backend.current['devices']['electric_vehicles'] = {'e-auto': {**FULL, 'charge_rates': [0.]}, 'other': {'capacity_wh': 1}}
    client().complete_vehicle('e-auto', AGREED)
    assert puts(backend) == [('/v1/config', {'devices': {'electric_vehicles': {'e-auto': {'charge_rates': [0., 1.]}}}}),
                             ('/v1/config/file', None)]
    assert backend.current['devices']['electric_vehicles'] == {'e-auto': {**FULL, 'charge_rates': [0., 1.]}, 'other': {'capacity_wh': 1}}


def test_a_vehicle_eos_does_not_know_is_created_with_the_agreed_values(backend):
    client().complete_vehicle('ev1', AGREED)
    assert client().vehicle_values('ev1') == {**AGREED, 'charge_rates': (0., 1.)}


def test_reading_writes_nothing(backend):
    backend.current['devices']['electric_vehicles'] = {'e-auto': FULL}
    assert client().vehicle_values('e-auto')['max_charge_power_w'] == 11040
    assert puts(backend) == []


def test_values_eos_does_not_take_over_are_reported_and_not_saved(backend):
    backend.confirm_limits = False
    with pytest.raises(BackendError) as refused:
        client().complete_vehicle('ev1', AGREED)
    assert refused.value.reason == 'effective_limits_unavailable' and not backend.saved


def test_a_failed_save_can_be_repeated(backend):
    backend.fail_save = True
    with pytest.raises(BackendError) as refused:
        client().complete_vehicle('ev1', AGREED)
    assert refused.value.reason == 'setup_save_failed'
    backend.fail_save = False
    client().complete_vehicle('ev1', AGREED)
    assert backend.saved


def test_a_rejected_write_is_no_unreachable_eos(backend):
    def request(url, method='GET', **values):
        if method == 'PUT':
            raise HTTPError(url, 422, 'invalid', {}, BytesIO(b'{}'))
        return backend.request(url, method, **values)
    with patch(REQUEST, side_effect=request), pytest.raises(BackendError):
        client().complete_vehicle('ev1', AGREED)


def test_without_vehicle_goals_nothing_can_be_added(backend):
    with pytest.raises(BackendError) as refused:
        client(vehicle_goals=False).complete_vehicle('ev1', AGREED)
    assert refused.value.reason == 'eos_external_planning' and backend.calls == []


def test_with_goals_limits_and_appliances_are_still_refused():
    eos = client()
    with patch(REQUEST) as request:
        for call in (lambda: eos.set_battery_limits('battery1', 20, 90), lambda: eos.set_home_appliances((), {}),
                     lambda: eos.set_vehicle_charging_limits('ev1', 11000, 4140, (0., 1.), True)):
            with pytest.raises(BackendError) as refused:
                call()
            assert refused.value.reason == 'eos_external_planning'
    request.assert_not_called()
