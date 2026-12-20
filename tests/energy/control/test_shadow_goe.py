"""Shadow mode (Probebetrieb) of the vehicle area with the go-e wallbox, a plugin with a transport of its own.

The plugin asks its area adapter before every write of its own; while the area is in shadow mode
the wanted state is recorded and nothing is sent, awaited or recovered.
"""
from contextlib import contextmanager
from datetime import timedelta
import json
from threading import Thread
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import WALLBOX_DRIVERS
from custom_components.eos_energiezentrale.energy.control.shadow import AreaAdapter, ShadowState
from custom_components.eos_energiezentrale.energy.plugins import goe_http_v2
from helpers.common import NOW, temporary_project_directory
from helpers.goe import API
from helpers.shadow import ShadowSite


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """A confirmation or a recovery pause that is awaited for real would sleep: never in these tests."""
    monkeypatch.setattr(goe_http_v2, 'sleep', Mock(side_effect=AssertionError('waited')))


@contextmanager
def box(**params):
    """A go-e charger on loopback and a driver whose area adapter is in shadow mode (``state.areas``)."""
    with API() as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        state = ShadowState({'vehicle'})
        url = f'http://127.0.0.1:{server.server_port}'
        driver = WALLBOX_DRIVERS['goe_http_v2'](AreaAdapter(Mock(), 'vehicle', state), {'url': url, **params})
        try:
            yield driver, server, state
        finally:
            server.shutdown()
            thread.join(timeout=2)


def sets(server):
    return [path for path in server.requests if path.startswith('/api/set')]


def test_shadow_vehicle_area_is_available_with_a_go_e_wallbox(directory):
    site = ShadowSite(directory, wallbox_type='goe_http_v2', wallbox_parameters=json.dumps({'url': 'http://127.0.0.1:9'}))
    view = site.app.snapshot(NOW)['shadow']['vehicle']
    assert view['available'] is True and view['direct'] is False
    site.app.set_control(vehicle='shadow')
    assert site.app.shadow_domains() == {'vehicle'}


def test_a_charge_in_shadow_mode_records_the_wanted_state_and_sends_nothing():
    with box() as (driver, server, state):
        sample = driver.read({}, NOW)
        driver.charge(10, sample)
        state.close('vehicle', NOW)
        assert sets(server) == [] and server.writes == []
        assert state.last('vehicle')['writes'] == {'goe.amp': '10', 'goe.frc': '2'}
        # The box was not touched; the same wish in the next cycle is one counted entry.
        driver.charge(10, sample)
        state.close('vehicle', NOW + timedelta(seconds=30))
        assert state.view('vehicle')['commands'][0]['count'] == 2 and len(state.view('vehicle')['commands']) == 1


def test_a_stop_in_shadow_mode_records_frc_1():
    with box() as (driver, server, state):
        driver.pause(driver.read({}, NOW))
        state.close('vehicle', NOW)
        assert state.last('vehicle')['writes'] == {'goe.frc': '1'} and sets(server) == []


def test_a_phase_change_in_shadow_mode_is_recorded_without_waiting():
    with box(phase_switching=True) as (driver, server, state):
        sample = driver.read({}, NOW)
        assert driver.phase(1, sample) is True
        state.close('vehicle', NOW)
        assert state.last('vehicle')['writes'] == {'goe.psm': '1'}
        assert sets(server) == [] and driver.phase_requested is None


def test_no_recovery_in_shadow_mode():
    with box(simulate_unplugging=True) as (driver, server, state):
        server.data.update(frc=2, alw=True, car=4)
        sample = driver.read({}, NOW)
        driver.stalled_since = goe_http_v2.monotonic() - 10 * goe_http_v2.STALLED_RESTART_S
        driver.hold(8, sample)
        driver.charge(8, sample)
        state.close('vehicle', NOW)
        assert sets(server) == [] and driver.unplug_attempts == 0 and driver.restarts == 0
        assert set(state.last('vehicle')['writes']) == {'goe.amp', 'goe.frc'}


def test_leaving_shadow_mode_sends_real_requests_from_the_read_back():
    with box() as (driver, server, state):
        sample = driver.read({}, NOW)
        driver.charge(10, sample)
        assert server.writes == []
        state.areas = set()
        driver.charge(10, driver.read({}, NOW))
        assert server.writes == [{'amp': 10}, {'frc': 2}]
        assert server.data['frc'] == 2 and server.data['amp'] == 10


def test_a_driver_without_an_area_adapter_always_sends():
    with box() as (driver, server, state):
        driver.ha = None
        driver.charge(10, driver.read({}, NOW))
        assert server.writes == [{'amp': 10}, {'frc': 2}]
