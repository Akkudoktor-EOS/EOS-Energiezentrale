"""Measured SoC and power reach the EOS measurement store, so EOS never plans from an assumed 0 %."""
from datetime import timedelta
import json
from math import inf
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS, EOS_TIMEOUT_S
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryReading
from custom_components.eos_energiezentrale.energy.eos.measurements import (
    KEYS_INTERVAL_S, SYNC_INTERVAL_S, MeasurementSync, Sample, device_samples,
)
from custom_components.eos_energiezentrale.energy.sdk.issues import EOS_ISSUE_GRACE_S
from custom_components.eos_energiezentrale.energy.views.status import view_state
from helpers.common import NOW
from helpers.http import FixtureHandler, transport
import helpers.controller as requirements


class FakeEOS:
    """EOS measurement store: accepted keys and the values written to them."""

    def __init__(self, keys=('battery1-soc-factor', 'battery1-charge-power-w', 'battery1-discharge-power-w',
                             'ev1-soc-factor', 'ev1-charge-power-w')):
        self.keys = None if keys is None else frozenset(keys)
        self.writes = []
        self.calls = 0  # for values, also the failed ones
        self.key_reads = 0
        self.fail = None

    def measurement_keys(self):
        self.key_reads += 1
        return self.keys

    def put_measurements(self, values, when):
        self.calls += 1
        if self.fail:
            raise self.fail
        self.writes.extend((key, value, when) for key, value in values.items())


def test_samples_carry_the_soc_as_factor_and_skip_invalid_values():
    assert device_samples('battery1', soc=62.345, charge_w=1500, discharge_w=0) == [
        Sample('battery1-soc-factor', .6234), Sample('battery1-charge-power-w', 1500), Sample('battery1-discharge-power-w', 0)]
    # Missing, invalid or out-of-range values are never replaced by zero.
    for soc in (None, -1, 101, float('nan'), True):
        assert device_samples('ev1', soc=soc) == []
    assert device_samples('ev1', soc=50, charge_w=-5) == [Sample('ev1-soc-factor', .5)]
    assert device_samples('', soc=50) == []


def test_only_keys_eos_knows_are_sent_and_unknown_keys_are_reported_once(caplog):
    eos, sync = FakeEOS(keys=('battery1-soc-factor',)), MeasurementSync()
    samples = [Sample('battery1-soc-factor', .6), Sample('ev9-soc-factor', .4)]
    with caplog.at_level('INFO'):
        assert sync.sync(eos, samples, NOW, 0) is True
        sync.sync(eos, samples, NOW, 70)
    assert [key for key, *_ in eos.writes] == ['battery1-soc-factor', 'battery1-soc-factor']
    assert caplog.text.count('eos_measurement_keys_missing') == 1 and 'ev9-soc-factor' in caplog.text
    assert sync.diagnostics() == {'supported': True, 'keys': ['battery1-soc-factor'], 'missing': ['ev9-soc-factor'], 'sent_at': NOW.isoformat()}


def test_a_due_value_takes_all_known_values_to_eos_in_one_call():
    eos, sync = FakeEOS(), MeasurementSync()
    sync.sync(eos, [Sample('battery1-soc-factor', .6), Sample('battery1-charge-power-w', 1500)], NOW, 0)
    assert eos.calls == 1 and [key for key, *_ in eos.writes] == ['battery1-soc-factor', 'battery1-charge-power-w']
    eos.writes.clear()
    # Power changes every cycle; it is refreshed per interval, not per poll.
    assert sync.sync(eos, [Sample('battery1-soc-factor', .605), Sample('battery1-charge-power-w', 1700)], NOW, 5) is None
    # A SoC step of one percentage point goes at once, and the power with it.
    stepped = [Sample('battery1-soc-factor', .61), Sample('battery1-charge-power-w', 1700)]
    assert sync.sync(eos, stepped, NOW, 10) is True
    assert eos.writes == [('battery1-soc-factor', .61, NOW), ('battery1-charge-power-w', 1700, NOW)]
    eos.writes.clear()
    assert sync.sync(eos, stepped, NOW, 10 + SYNC_INTERVAL_S - 1) is None
    assert sync.sync(eos, stepped, NOW, 10 + SYNC_INTERVAL_S) is True
    assert [key for key, *_ in eos.writes] == ['battery1-soc-factor', 'battery1-charge-power-w']
    assert eos.calls == 3


def test_an_eos_without_measurement_api_is_left_alone_and_rechecked_later(caplog):
    eos, sync = FakeEOS(keys=None), MeasurementSync()
    with caplog.at_level('INFO'):
        assert sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, 0) is False
        assert sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, 60) is False
    assert eos.writes == [] and eos.key_reads == 1
    assert caplog.text.count('eos_measurements_unsupported') == 1
    eos.keys = frozenset({'battery1-soc-factor'})
    assert sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, KEYS_INTERVAL_S) is True


def test_a_failing_eos_is_retried_after_one_interval_not_every_cycle():
    eos, sync = FakeEOS(), MeasurementSync()
    eos.fail = TimeoutError('slow')
    with pytest.raises(TimeoutError):
        sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, 0)
    assert sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, 5) is None
    eos.fail = None
    assert sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, SYNC_INTERVAL_S) is True


@pytest.mark.parametrize('error', [
    ValueError('refused'), HTTPError('http://eos', 404, 'Not Found', None, None),
    TimeoutError('hangs'), URLError(ConnectionRefusedError())])
def test_a_call_eos_refuses_or_leaves_unanswered_is_repeated_whole_after_one_interval(error):
    eos, sync = FakeEOS(), MeasurementSync()
    samples = device_samples('battery1', soc=60, charge_w=1500, discharge_w=0) + device_samples('ev1', soc=40)
    eos.fail = error
    with pytest.raises(type(error)):
        sync.sync(eos, samples, NOW, 0)
    # One call, not one per value, and none again before the interval has passed.
    assert sync.sync(eos, samples, NOW, SYNC_INTERVAL_S - 1) is None
    assert eos.calls == 1
    eos.fail = None
    assert sync.sync(eos, samples, NOW, SYNC_INTERVAL_S) is True
    assert [key for key, *_ in eos.writes] == [sample.key for sample in samples]


class SlowSingleValueEOS(FakeEOS):
    """EOS that reads the whole stored series back after every single value (Akkudoktor-EOS/EOS#1833).

    A single value is stored at once, but the answer takes SINGLE_S, longer than the client waits.
    The call for several values reads nothing back and answers within BATCH_S.
    """
    SINGLE_S, BATCH_S = 16, 3

    def __init__(self):
        super().__init__()
        self.clock = 0
        self.stored = {}  # key -> clock at which EOS stored its latest value

    def put_measurements(self, values, when):
        self.stored.update(dict.fromkeys(values, self.clock))
        self.clock += self.BATCH_S

    def put_measurement(self, key, value, when):
        self.stored[key] = self.clock
        self.clock += min(self.SINGLE_S, EOS_TIMEOUT_S)
        if self.SINGLE_S > EOS_TIMEOUT_S:
            raise TimeoutError('no answer in time')


def test_battery_and_vehicle_soc_stay_fresh_in_an_eos_that_is_slow_for_single_values():
    eos, sync = SlowSingleValueEOS(), MeasurementSync()
    samples = (device_samples('battery1', soc=50, charge_w=1000, discharge_w=0)
               + device_samples('ev1', soc=60, charge_w=0))
    oldest = dict.fromkeys(('battery1-soc-factor', 'ev1-soc-factor'), 0)
    while eos.clock < 4 * 3600:
        started = eos.clock
        try:
            sync.sync(eos, samples, NOW + timedelta(seconds=started), started)
        except TimeoutError:
            pass
        eos.clock = max(eos.clock, started + 5)  # the coordinator runs a cycle every 5 s
        if eos.clock > 1800:  # after the start
            for key in oldest:
                oldest[key] = max(oldest[key], eos.clock - eos.stored.get(key, -inf))
    # EOS takes a value only while it is at most 300 s old (measurement_max_age_seconds); sent
    # together, no value gets older than two sync intervals.
    assert max(oldest.values()) < 2 * SYNC_INTERVAL_S < 300, oldest


@pytest.mark.parametrize('error', [TimeoutError('busy'), URLError(TimeoutError('busy'))])
def test_a_timeout_while_eos_calculates_postpones_the_values_until_the_run_ends(error):
    eos, sync = FakeEOS(), MeasurementSync()
    samples = [Sample('battery1-soc-factor', .6)]
    eos.fail = error
    # No failure: a busy EOS only delays the values.
    assert sync.sync(eos, samples, NOW, 0, calculating=True) is None
    assert eos.calls == 1
    # The busy EOS is asked again once per interval, not every control cycle.
    for clock in (15, SYNC_INTERVAL_S - 1):
        assert sync.sync(eos, samples, NOW, clock, calculating=True) is None
    assert eos.calls == 1
    for clock in (SYNC_INTERVAL_S, SYNC_INTERVAL_S + 15):
        assert sync.sync(eos, samples, NOW, clock, calculating=True) is None
    assert eos.calls == 2
    # The values follow as soon as the run ends, without waiting for the retry interval.
    eos.fail = None
    assert sync.sync(eos, samples, NOW, SYNC_INTERVAL_S + 20) is True
    assert eos.writes == [('battery1-soc-factor', .6, NOW)]


def test_a_long_calculation_leaves_no_gap_when_eos_answers_again_meanwhile():
    eos, sync = FakeEOS(), MeasurementSync()
    assert sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, 0) is True
    # EOS is blocked at the start of its run and answers again long before the run ends.
    eos.fail = TimeoutError('busy')
    assert sync.sync(eos, [Sample('battery1-soc-factor', .61)], NOW, 10, calculating=True) is None
    eos.fail = None
    later = NOW + timedelta(seconds=10 + SYNC_INTERVAL_S)
    assert sync.sync(eos, [Sample('battery1-soc-factor', .62)], later, 10 + SYNC_INTERVAL_S, calculating=True) is True
    assert eos.writes[-1] == ('battery1-soc-factor', .62, later)


def test_a_key_list_unanswered_while_eos_calculates_only_postpones_the_values():
    eos, sync = FakeEOS(), MeasurementSync()
    samples = [Sample('battery1-soc-factor', .6)]
    with patch.object(eos, 'measurement_keys', side_effect=TimeoutError('busy')) as keys:
        for clock in (0, SYNC_INTERVAL_S - 1):
            assert sync.sync(eos, samples, NOW, clock, calculating=True) is None
        assert keys.call_count == 1 and sync.supported is None
    assert sync.sync(eos, samples, NOW, SYNC_INTERVAL_S, calculating=True) is True
    assert eos.writes == [('battery1-soc-factor', .6, NOW)]


def test_a_timeout_after_the_run_or_another_error_during_it_remains_a_failure():
    eos, sync = FakeEOS(), MeasurementSync()
    samples = [Sample('battery1-soc-factor', .6)]
    eos.fail = TimeoutError('busy')
    assert sync.sync(eos, samples, NOW, 0, calculating=True) is None
    # Still no answer once EOS reports the run finished: now it counts.
    with pytest.raises(TimeoutError):
        sync.sync(eos, samples, NOW, 40)
    assert sync.sync(eos, samples, NOW, 45) is None
    sync = MeasurementSync()
    eos.fail = ValueError('Invalid EOS measurement')
    with pytest.raises(ValueError):
        sync.sync(eos, samples, NOW, 0, calculating=True)
    eos.fail = URLError(ConnectionRefusedError())
    with pytest.raises(URLError):
        sync.sync(eos, samples, NOW, SYNC_INTERVAL_S, calculating=True)


def test_a_responsive_eos_gets_the_values_during_a_calculation_as_usual():
    eos, sync = FakeEOS(), MeasurementSync()
    assert sync.sync(eos, [Sample('battery1-soc-factor', .6)], NOW, 0, calculating=True) is True
    assert eos.writes == [('battery1-soc-factor', .6, NOW)]


class MeasurementServer(FixtureHandler):
    def respond(self):
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        self.server.requests.append((self.command, self.path, json.loads(body) if body else None))
        if self.path == '/v1/measurement/keys' and self.server.keys is not None:
            payload = self.server.keys
        elif self.path == '/v1/measurement/dataframe' and self.command == 'PUT':
            payload = None
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    do_GET = do_PUT = respond


def test_the_client_sends_all_values_of_one_time_in_one_call():
    requests = []
    with transport(eos=(MeasurementServer, {'keys': ['battery1-soc-factor'], 'requests': requests})):
        client = EOS('http://eos')
        assert client.measurement_keys() == frozenset({'battery1-soc-factor'})
        client.put_measurements({'battery1-soc-factor': .62, 'ev1-charge-power-w': 3700}, NOW)
    method, path, body = requests[-1]
    assert (method, path) == ('PUT', '/v1/measurement/dataframe')
    assert body == {'data': {NOW.isoformat(): {'battery1-soc-factor': .62, 'ev1-charge-power-w': 3700.0}},
                    'dtypes': {}, 'tz': 'UTC', 'datetime_columns': []}
    with transport(eos=(MeasurementServer, {'keys': None, 'requests': []})):
        assert EOS('http://eos').measurement_keys() is None
    # Refused before any request: a missing or invalid value is never sent, and never as zero.
    for values in ({}, {'battery1-soc-factor': float('nan')}, {'battery1-soc-factor': None}, {1: .5}):
        with pytest.raises(ValueError):
            EOS('http://eos').put_measurements(values, NOW)
    with pytest.raises(ValueError):
        EOS('http://eos').put_measurements({'battery1-soc-factor': .5}, NOW.replace(tzinfo=None))


@pytest.fixture
def control():
    fixture = requirements.ControllerCase()
    fixture.setUp()
    fixture.config.eos = fixture.eos = FakeEOS()
    fixture.eos.plan = lambda: fixture.plan()
    fixture.eos.solution = lambda: {}
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def tick(control, second):
    now = NOW + timedelta(seconds=second)
    control.ha.states.return_value = control.states(soc=.4, when=now)
    control.app.tick(now, second)
    return control.app.snapshot(now)


def test_every_control_cycle_keeps_battery_and_vehicle_soc_current_in_eos(control):
    control.battery.read.return_value = BatteryReading(62, 1500, 0)
    control.box.read.return_value = requirements.wallbox(watts=3700, status='charging', enabled=True)
    tick(control, 0)
    written = {key: value for key, value, _ in control.eos.writes}
    assert written == {'battery1-soc-factor': .62, 'battery1-charge-power-w': 1500, 'battery1-discharge-power-w': 0,
                       'ev1-soc-factor': .4, 'ev1-charge-power-w': 3700}
    assert control.eos.calls == 1
    snapshot = tick(control, 5)
    assert snapshot['eos_measurements']['supported'] is True
    assert 'eos_measurements' not in control.app.errors


def test_a_missing_battery_soc_is_not_sent_and_a_failure_is_a_notice(control):
    control.battery.read.return_value = BatteryReading(None, None, None)
    tick(control, 0)
    assert not any(key.startswith('battery1') for key, *_ in control.eos.writes)
    control.eos.fail = TimeoutError('slow')
    snapshot = tick(control, SYNC_INTERVAL_S)
    assert control.app.errors['eos_measurements'] == 'TimeoutError'
    # A short timeout (EOS busy optimizing) is held back; a lasting one becomes a notice.
    assert not [row for row in view_state(snapshot, NOW)['notices'] if row['code'] == 'eos_measurements']
    snapshot = tick(control, SYNC_INTERVAL_S + EOS_ISSUE_GRACE_S)
    notices = view_state(snapshot, NOW)['notices']
    assert [(row['code'], row['severity'], row['message']) for row in notices if row['code'] == 'eos_measurements'] == [
        ('eos_measurements', 'warning', 'notice.eos_measurements')]
    control.eos.fail = None
    tick(control, 2 * SYNC_INTERVAL_S + EOS_ISSUE_GRACE_S)
    assert 'eos_measurements' not in control.app.errors


def test_a_fleet_vehicle_controller_does_not_send_the_shared_battery(control):
    control.config.battery = SimpleNamespace(meter_only=True, read=control.battery.read, ids={})
    control.app.soc = 40
    samples = control.app.eos_measurement_samples(BatteryReading(62, 0, 0), requirements.wallbox(watts=0))
    assert [sample.key for sample in samples] == ['ev1-soc-factor', 'ev1-charge-power-w']


def test_measurements_sent_while_eos_calculates_and_stops_answering_raise_no_notice(control):
    started = {'status': 'alive', 'energy-management': {'stage': 'OPTIMIZATION', 'start_datetime': NOW.isoformat()}}
    tick(control, 0)
    control.app.apply_eos_health(started, NOW + timedelta(seconds=SYNC_INTERVAL_S - 5))
    # A busy EOS answers neither the health check nor the measurement write.
    control.app.apply_eos_health(None, NOW + timedelta(seconds=SYNC_INTERVAL_S))
    control.eos.fail, control.eos.calls = TimeoutError('busy'), 0
    for second in range(SYNC_INTERVAL_S, SYNC_INTERVAL_S + 3 * EOS_ISSUE_GRACE_S, 30):
        snapshot = tick(control, second)
        assert 'eos_measurements' not in control.app.errors
        assert not [row for row in view_state(snapshot, NOW)['notices'] if row['code'] == 'eos_measurements']
    assert control.eos.calls == 3 * EOS_ISSUE_GRACE_S / SYNC_INTERVAL_S
    control.eos.fail = None
    finished = {'status': 'alive', 'energy-management': {'stage': 'IDLE', 'start_datetime': NOW.isoformat(),
                                                         'last_run_datetime': NOW.isoformat()}}
    end = SYNC_INTERVAL_S + 3 * EOS_ISSUE_GRACE_S
    control.app.apply_eos_health(finished, NOW + timedelta(seconds=end))
    control.eos.writes.clear()
    tick(control, end)
    assert 'battery1-soc-factor' in {key for key, *_ in control.eos.writes}


def test_meters_go_to_eos_with_their_own_time_only_under_keys_it_has_and_once_a_minute():
    eos, sync = FakeEOS(keys=('load', 'solar')), MeasurementSync()

    def send(clock, **meters):
        eos.writes.clear()
        result = sync.sync(eos, [], NOW + timedelta(seconds=clock), clock, meters={key: (NOW + timedelta(seconds=at), kwh) for key, (at, kwh) in meters.items()})
        return result, list(eos.writes)
    # The user left the grid to another meter: EOS has no key for it.
    assert send(0, load=(-120, 5.), solar=(-60, 7.), grid=(-60, 9.)) == (
        True, [('load', 5., NOW - timedelta(seconds=120)), ('solar', 7., NOW - timedelta(seconds=60))])
    assert send(5, load=(-120, 5.), solar=(-60, 7.)) == (None, [])
    assert send(30, load=(-90, 5.1), solar=(0, 7.1)) == (True, [('solar', 7.1, NOW)])
    assert sync.diagnostics()['keys'] == ['load', 'solar']


def test_a_meter_reading_eos_did_not_take_is_sent_again():
    eos, sync = FakeEOS(keys=('load',)), MeasurementSync()
    meters = {'load': (NOW, 5.)}
    eos.fail = URLError('down')
    with pytest.raises(URLError):
        sync.sync(eos, [], NOW, 0, meters=meters)
    eos.fail = None
    assert sync.sync(eos, [], NOW, SYNC_INTERVAL_S, meters=meters) is True
    assert eos.writes == [('load', 5., NOW)]
