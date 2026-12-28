"""Appliance runs in the EOS configuration: only own devices are written, changed or removed."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS
from custom_components.eos_energiezentrale.energy.sdk.failures import BackendError

REQUEST = 'custom_components.eos_energiezentrale.energy.adapters.eos_api.request'
RUN = {'device_id': 'dishwasher_1', 'deadline_datetime': '2026-11-09T17:00:00+00:00', 'load_profile_power_w': [600.0]}
FOREIGN = {'device_id': 'pool', 'consumption_wh': 900, 'measurement_keys': ['pool.run_started_at'], 'effective_num_cycles': 1}


class FakeEOS:
    """The device configuration of an EOS that applies writes unless it ignores them."""

    def __init__(self, devices, *, ignoring=False, **settings):
        self.devices, self.ignoring, self.writes, self.settings = devices, ignoring, [], settings

    def __call__(self, url, method='GET', payload=None, **_):
        if method == 'GET':
            return {**deepcopy(self.settings), 'devices': deepcopy(self.devices)}
        key = url.rsplit('/', 1)[1]
        self.writes.append(key)
        if not self.ignoring:
            self.devices[key] = deepcopy(payload)
            if key == 'home_appliances' and 'dishwasher_1' in payload:
                # EOS answers in its own timezone.
                self.devices[key]['dishwasher_1']['deadline_datetime'] = '2026-11-09T18:00:00+01:00'
        return {}


def write(eos, owned, desired):
    with patch(REQUEST, side_effect=eos):
        EOS('http://eos').set_home_appliances(owned, desired)


def test_a_run_is_added_once_and_removed_without_touching_other_appliances():
    eos = FakeEOS({'home_appliances': {'pool': FOREIGN}, 'max_home_appliances': None})
    for _ in range(2):
        write(eos, {'dishwasher_1'}, {'dishwasher_1': RUN})
    assert eos.writes == ['home_appliances'] and set(eos.devices['home_appliances']) == {'pool', 'dishwasher_1'}
    # Values EOS computes are not sent back as configuration.
    assert eos.devices['home_appliances']['pool'] == {'device_id': 'pool', 'consumption_wh': 900}
    write(eos, {'dishwasher_1'}, {})
    assert set(eos.devices['home_appliances']) == {'pool'}


def test_the_limit_is_raised_first_because_eos_would_refuse_the_whole_plan():
    eos = FakeEOS({'home_appliances': {'pool': FOREIGN}, 'max_home_appliances': 1})
    write(eos, set(), {'dishwasher_1': RUN})
    assert eos.writes == ['max_home_appliances', 'home_appliances'] and eos.devices['max_home_appliances'] == 2


def test_a_limit_lowered_later_is_raised_again_although_the_runs_already_match():
    eos = FakeEOS({'home_appliances': {'pool': FOREIGN, 'dishwasher_1': RUN}, 'max_home_appliances': 1})
    write(eos, {'dishwasher_1'}, {'dishwasher_1': RUN})
    assert eos.devices['max_home_appliances'] == 2
    # Without an own run the limit is none of this integration's business.
    eos = FakeEOS({'home_appliances': {'pool': FOREIGN}, 'max_home_appliances': 0})
    write(eos, {'dishwasher_1'}, {})
    assert eos.writes == []


def half_hour(earliest, deadline):
    return {'device_id': 'sauna_1', 'earliest_start_datetime': earliest, 'deadline_datetime': deadline,
            'load_profile_power_w': [3000.0, 3000.0], 'load_profile_interval_seconds': 900}


def grid(timezone='Europe/Berlin', interval=900):
    return {'general': {'timezone': timezone}, 'optimization': {'interval_sec': interval}}


# EOS starts runs only on its planning grid. UTC is one hour behind Berlin and five and a half behind India.
@pytest.mark.parametrize('timezone, interval, earliest, deadline, written', [
    # 18:10 to 18:40 holds no quarter hour from which half an hour still fits.
    ('Europe/Berlin', 900, '2026-11-09T17:10:00+00:00', '2026-11-09T17:40:00+00:00', '2026-11-09T17:00:00+00:00'),
    ('Europe/Berlin', 900, '2026-11-09T17:00:00+00:00', '2026-11-09T17:30:00+00:00', None),
    ('Europe/Berlin', 900, '2026-11-09T17:10:00+00:00', '2026-11-09T17:45:00+00:00', None),
    # 18:30 to 19:00 holds no full hour from which half an hour still fits.
    ('Europe/Berlin', 3600, '2026-11-09T17:30:00+00:00', '2026-11-09T18:00:00+00:00', '2026-11-09T17:00:00+00:00'),
    # Full hours in India are half hours in UTC.
    ('Asia/Kolkata', 3600, '2026-11-09T12:30:00+00:00', '2026-11-09T13:00:00+00:00', None),
    ('Asia/Kolkata', 3600, '2026-11-09T13:00:00+00:00', '2026-11-09T13:30:00+00:00', '2026-11-09T12:30:00+00:00'),
])
def test_a_run_eos_could_not_start_is_written_from_the_grid_point_before(timezone, interval, earliest, deadline, written):
    eos = FakeEOS({'home_appliances': {}}, **grid(timezone, interval))
    run = half_hour(earliest, deadline)
    write(eos, {'sauna_1'}, {'sauna_1': run})
    assert eos.devices['home_appliances']['sauna_1'] == {**run, 'earliest_start_datetime': written or earliest}


@pytest.mark.parametrize('settings', [
    {}, {'general': {'timezone': 'Europe/Berlin'}}, {'optimization': {'interval_sec': 900}},
    grid('Nowhere/City'), grid(interval=600),
])
def test_without_a_known_grid_a_run_is_written_as_it_is(settings):
    eos = FakeEOS({'home_appliances': {}}, **settings)
    run = half_hour('2026-11-09T17:10:00+00:00', '2026-11-09T17:40:00+00:00')
    write(eos, {'sauna_1'}, {'sauna_1': run})
    assert eos.devices['home_appliances']['sauna_1'] == run


def test_a_run_moved_to_the_grid_is_not_written_again():
    eos = FakeEOS({'home_appliances': {}}, **grid())
    for _ in range(2):
        write(eos, {'sauna_1'}, {'sauna_1': half_hour('2026-11-09T17:10:00+00:00', '2026-11-09T17:40:00+00:00')})
    assert eos.writes == ['home_appliances']


@pytest.mark.parametrize('devices, ignoring, reason', [
    ({}, False, 'appliances_unsupported'), ({'home_appliances': {}}, True, 'settings_unconfirmed')])
def test_an_eos_without_appliances_or_confirmation_is_reported(devices, ignoring, reason):
    with pytest.raises(BackendError) as failure:
        write(FakeEOS(devices, ignoring=ignoring), set(), {'dishwasher_1': RUN})
    assert failure.value.reason == reason
