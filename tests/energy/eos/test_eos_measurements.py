"""Measured SoC and power reach the EOS measurement store, so EOS never plans from an assumed 0 %."""
from collections import Counter
from datetime import timedelta
import json
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryReading
from custom_components.eos_energiezentrale.energy.eos.measurements import (
    CALCULATING_TIMEOUT_S, KEYS_INTERVAL_S, COUNTER_GAP_S, LOAD_METER_KEY, SYNC_INTERVAL_S, LoadCounter, MeasurementSync, Sample,
    base_load, device_samples, meter_reading,
)
from custom_components.eos_energiezentrale.energy.sdk.http import MAX_RESPONSE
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
        self.key_reads = 0
        self.fail = None
        self.refused = ()
        self.silent = ()  # keys whose request always times out
        self.attempts = []

    def measurement_keys(self, timeout=None):
        self.key_reads += 1
        return self.keys

    def put_measurement(self, key, value, when, timeout=None):
        self.attempts.append(timeout)
        if self.fail:
            raise self.fail
        if key in self.silent:
            raise TimeoutError('hangs')
        if key in self.refused:
            raise ValueError('Antwort zu groß')
        self.writes.append((key, value, when))


def test_samples_carry_the_soc_as_factor_and_skip_invalid_values():
    assert device_samples('battery1', soc=62.345, charge_w=1500, discharge_w=0) == [
        Sample('battery1-soc-factor', .6234), Sample('battery1-charge-power-w', 1500), Sample('battery1-discharge-power-w', 0)]
    # Missing, invalid or out-of-range values are never replaced by zero.
    for soc in (None, -1, 101, float('nan'), True):
        assert device_samples('ev1', soc=soc) == []
    assert device_samples('ev1', soc=50, charge_w=-5) == [Sample('ev1-soc-factor', .5)]
    assert device_samples('', soc=50) == []


def meter(state, unit='kWh'):
    return {'sensor.meter': {'state': str(state), 'attributes': {'unit_of_measurement': unit}}}


def test_a_meter_is_read_in_kwh_and_only_with_a_valid_reading():
    assert [meter_reading(meter(*row), 'sensor.meter') for row in (('3029.5', 'kWh'), ('3029500', 'Wh'), ('3.5', 'MWh'))
            ] == pytest.approx([3029.5, 3029.5, 3500])
    # A power, a missing unit or a sensor that is not available is no meter reading, and never zero.
    for row in (('500', 'W'), ('500', None), ('unavailable', 'kWh'), ('unknown', 'kWh'), ('nan', 'kWh'), ('-1', 'kWh')):
        assert meter_reading(meter(*row), 'sensor.meter') is None
    assert meter_reading({}, 'sensor.meter') is None


def counted(counter, second, watts, states=None, entity=''):
    samples = counter.samples(states or {}, entity, watts, NOW + timedelta(seconds=second))
    assert all(sample.key == LOAD_METER_KEY for sample in samples)
    return samples[0].value if samples else None


def test_the_power_of_the_house_is_added_up_to_kwh():
    counter = LoadCounter()
    assert counted(counter, 0, 1200) == 0
    readings = [counted(counter, second, 1200) for second in range(20, 3601, 20)]
    assert readings == sorted(readings) and readings[-1] == pytest.approx(1.2)
    # Between two powers their mean counts.
    assert counted(counter, 3660, 0) == pytest.approx(1.21)


def test_a_gap_starts_the_counter_again_instead_of_counting_no_consumption():
    counter = LoadCounter()
    for second in (0, 60, 120):
        before = counted(counter, second, 3000)
    # A short dropout is bridged; nothing is sent while the consumption is unknown.
    assert counted(counter, 180, None) is None
    assert counted(counter, 240, 3000) == pytest.approx(before + .1)
    # EOS leaves out the hour in which the counter falls.
    assert counted(counter, 240 + COUNTER_GAP_S + 1, 3000) == 0
    # A clock that was set back is no negative consumption.
    counted(counter, 600, 3000)
    assert counted(counter, 500, 3000) == 0


def test_a_chosen_meter_counts_from_the_start_and_wins_over_the_power():
    counter = LoadCounter()
    assert [counted(counter, second, 9999, meter(reading), 'sensor.meter')
            for second, reading in ((0, 4925), (60, 4925.5), (120, 4926))] == pytest.approx([0, .5, 1])
    # Without a reading nothing is sent: the power has another count.
    assert counted(counter, 180, 9999, meter('unavailable'), 'sensor.meter') is None
    assert counted(counter, 7200, 9999, meter(4928), 'sensor.meter') == pytest.approx(3)
    # The meter was replaced or starts again every day.
    assert [counted(counter, second, 9999, meter(reading), 'sensor.meter')
            for second, reading in ((7260, .2), (7320, .7))] == pytest.approx([0, .5])


def test_a_meter_that_is_briefly_zero_does_not_count_its_whole_reading():
    counter = LoadCounter()
    assert [counted(counter, second, None, meter(reading), 'sensor.meter')
            for second, reading in ((0, 4925), (60, 4926), (120, 0), (180, 4926), (240, 4926.5))
            ] == pytest.approx([0, 1, 0, 0, .5])


def test_the_load_for_eos_is_without_the_cars_it_plans_itself():
    def balance(total, car):
        return {'house_total': total, 'consumers': {'car': car}}
    assert base_load(balance(5500, 3700)) == 1800 and base_load(balance(1500, 0)) == 1500
    assert base_load(balance(None, 0)) is None
    # A car that charges without a reading must not end up in the load; an unused mobile wallbox does not matter.
    assert base_load(balance(5500, None)) is None and base_load(balance(1500, None), unread_car_w=0) == 1500
    assert base_load(balance(5500, None), unread_car_w=3700) == 1800
    # PV into a storage that is not set up looks like consumption; the house sensor contradicts it.
    assert base_load({**balance(3000, 0), 'deviation_since': NOW.isoformat()}) is None


def test_only_keys_eos_knows_are_sent_and_unknown_keys_are_reported_once(caplog):
    eos, sync = FakeEOS(keys=('battery1-soc-factor',)), MeasurementSync()
    samples = [Sample('battery1-soc-factor', .6), Sample('ev9-soc-factor', .4)]
    with caplog.at_level('INFO'):
        assert sync.sync(eos, samples, NOW, 0) is True
        sync.sync(eos, samples, NOW, 70)
    assert [key for key, *_ in eos.writes] == ['battery1-soc-factor', 'battery1-soc-factor']
    assert caplog.text.count('eos_measurement_keys_missing') == 1 and 'ev9-soc-factor' in caplog.text
    assert sync.diagnostics() == {'supported': True, 'keys': ['battery1-soc-factor'], 'missing': ['ev9-soc-factor'], 'sent_at': NOW.isoformat()}


def test_a_missing_key_is_reported_once_although_its_value_comes_and_goes(caplog):
    eos, sync = FakeEOS(keys=('battery1-soc-factor',)), MeasurementSync()
    battery, load = Sample('battery1-soc-factor', .6), Sample(LOAD_METER_KEY, 0)
    with caplog.at_level('INFO'):
        for second in range(0, 160, 20):
            sync.sync(eos, [battery, load] if second % 40 == 0 else [battery], NOW, second)
        assert caplog.text.count('eos_measurement_keys_missing') == 1
        # The setup entered the key: it is sent and no longer missing. Another unknown key is reported.
        eos.keys = frozenset({'battery1-soc-factor', LOAD_METER_KEY})
        sync.sync(eos, [battery, load], NOW, KEYS_INTERVAL_S)
        assert LOAD_METER_KEY in [key for key, *_ in eos.writes] and sync.diagnostics()['missing'] == []
        sync.sync(eos, [battery, load, Sample('ev9-soc-factor', .4)], NOW, KEYS_INTERVAL_S + 20)
    assert caplog.text.count('eos_measurement_keys_missing') == 2


def test_values_are_refreshed_every_interval_and_a_soc_change_is_sent_at_once():
    eos, sync = FakeEOS(), MeasurementSync()
    sync.sync(eos, [Sample('battery1-soc-factor', .6), Sample('battery1-charge-power-w', 1500)], NOW, 0)
    eos.writes.clear()
    # Power changes every cycle; it is refreshed per interval, not per poll.
    assert sync.sync(eos, [Sample('battery1-soc-factor', .605), Sample('battery1-charge-power-w', 1700)], NOW, 5) is None
    assert sync.sync(eos, [Sample('battery1-soc-factor', .61), Sample('battery1-charge-power-w', 1700)], NOW, 10) is True
    assert eos.writes == [('battery1-soc-factor', .61, NOW)]
    sync.sync(eos, [Sample('battery1-soc-factor', .61), Sample('battery1-charge-power-w', 1700)], NOW, SYNC_INTERVAL_S)
    assert [key for key, *_ in eos.writes] == ['battery1-soc-factor', 'battery1-charge-power-w']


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


def test_a_refused_key_does_not_keep_the_others_from_eos():
    eos, sync = FakeEOS(), MeasurementSync()
    samples = [Sample('battery1-soc-factor', .6), Sample('ev1-soc-factor', .4)]
    eos.refused = ('battery1-soc-factor',)
    with pytest.raises(ValueError):
        sync.sync(eos, samples, NOW, 0)
    assert eos.writes == [('ev1-soc-factor', .4, NOW)]
    # The refused value follows with the next attempt.
    eos.refused = ()
    sync.sync(eos, samples, NOW, SYNC_INTERVAL_S)
    assert ('battery1-soc-factor', .6, NOW) in eos.writes


def test_a_refused_key_waits_alone_while_a_soc_step_still_goes_at_once():
    eos, sync = FakeEOS(), MeasurementSync()
    eos.refused = ('battery1-charge-power-w',)
    with pytest.raises(ValueError):
        sync.sync(eos, [Sample('battery1-soc-factor', .6), Sample('battery1-charge-power-w', 1500)], NOW, 0)
    eos.writes.clear()
    stepped = [Sample('battery1-soc-factor', .62), Sample('battery1-charge-power-w', 1500)]
    # Nothing is done yet: the refusal stays a notice.
    assert sync.sync(eos, stepped, NOW, 5) is None
    assert eos.writes == [('battery1-soc-factor', .62, NOW)]
    assert len(eos.attempts) == 3  # The refused key was not asked again.
    eos.refused = ()
    assert sync.sync(eos, stepped, NOW, SYNC_INTERVAL_S) is True
    assert [key for key, *_ in eos.writes] == ['battery1-soc-factor', 'battery1-charge-power-w']


@pytest.mark.parametrize('error', [TimeoutError('hangs'), URLError(ConnectionRefusedError())])
def test_an_eos_that_does_not_answer_is_asked_once_not_once_per_value(error):
    eos, sync = FakeEOS(), MeasurementSync()
    eos.fail = error
    with pytest.raises(type(error)):
        sync.sync(eos, device_samples('battery1', soc=60, charge_w=1500, discharge_w=0), NOW, 0)
    assert len(eos.attempts) == 1


@pytest.mark.parametrize('silent', [('battery1-soc-factor',), ('battery1-soc-factor', 'battery1-charge-power-w')])
def test_a_key_eos_never_answers_in_time_does_not_keep_the_others_from_eos(silent):
    eos, sync = FakeEOS(), MeasurementSync()
    eos.silent = silent
    samples = device_samples('battery1', soc=60, charge_w=1500, discharge_w=0) + device_samples('ev1', soc=40, charge_w=0)
    for clock in range(0, 600, 10):
        try:
            sync.sync(eos, samples, NOW, clock)
        except TimeoutError:
            pass
    # Ten attempts, each ended by one request without an answer; each silent key costs the others one of them.
    assert len(eos.attempts) - len(eos.writes) == 10
    assert Counter(key for key, *_ in eos.writes) == {
        sample.key: 10 - len(silent) for sample in samples if sample.key not in silent}
    eos.silent = ()
    eos.writes.clear()
    assert sync.sync(eos, samples, NOW, 600) is True
    assert {key for key, *_ in eos.writes} == {sample.key for sample in samples}


@pytest.mark.parametrize('error', [TimeoutError('busy'), URLError(TimeoutError('busy'))])
def test_a_timeout_while_eos_calculates_postpones_the_values_until_the_run_ends(error):
    eos, sync = FakeEOS(), MeasurementSync()
    samples = [Sample('battery1-soc-factor', .6)]
    eos.fail = error
    # No failure: a busy EOS only delays the values, with a short wait instead of the EOS timeout.
    assert sync.sync(eos, samples, NOW, 0, calculating=True) is None
    assert eos.attempts == [CALCULATING_TIMEOUT_S]
    # Nothing is retried against the busy EOS while the calculation lasts.
    assert sync.sync(eos, samples, NOW, 30, calculating=True) is None
    assert sync.sync(eos, samples, NOW, 90, calculating=True) is None
    assert eos.attempts == [CALCULATING_TIMEOUT_S]
    # The values follow as soon as the run ends, without waiting for the retry interval.
    eos.fail = None
    assert sync.sync(eos, samples, NOW, 95) is True
    assert eos.attempts[-1] is None and eos.writes == [('battery1-soc-factor', .6, NOW)]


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
        self.server.requests.append((self.command, self.path))
        if self.path == '/v1/measurement/keys' and self.server.keys is not None:
            payload = self.server.keys
        elif self.path.startswith('/v1/measurement/value?') and self.command == 'PUT':
            # EOS answers with the whole stored series of the key: more than the client accepts after months.
            payload = {'data': {str(index): .5 for index in range(MAX_RESPONSE // 10)}, 'dtype': 'float64', 'tz': 'UTC'}
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    do_GET = do_PUT = respond


def test_the_client_uses_the_eos_measurement_api():
    requests = []
    with transport(eos=(MeasurementServer, {'keys': ['battery1-soc-factor'], 'requests': requests})):
        client = EOS('http://eos')
        assert client.measurement_keys() == frozenset({'battery1-soc-factor'})
        client.put_measurement('battery1-soc-factor', .62, NOW, timeout=CALCULATING_TIMEOUT_S)
    method, path = requests[-1]
    query = parse_qs(urlsplit(path).query)
    assert method == 'PUT' and urlsplit(path).path == '/v1/measurement/value'
    assert query == {'key': ['battery1-soc-factor'], 'value': ['0.62'], 'datetime': [NOW.isoformat()]}
    with transport(eos=(MeasurementServer, {'keys': None, 'requests': []})):
        assert EOS('http://eos').measurement_keys() is None
    with pytest.raises(ValueError):
        EOS('http://eos').put_measurement('battery1-soc-factor', float('nan'), NOW)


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


def load_readings(control):
    return [value for key, value, _ in control.eos.writes if key == LOAD_METER_KEY]


def test_the_control_cycle_counts_the_house_without_the_car_and_sends_it_every_minute(control):
    control.eos.keys |= {LOAD_METER_KEY}
    # PV 7000 W, grid 0 W, 1500 W into the storage and 3700 W into the car: 1800 W for the house.
    control.battery.read.return_value = BatteryReading(62, 1500, 0)
    control.box.read.return_value = requirements.wallbox(watts=3700, status='charging', enabled=True)
    def run(first, last, house):
        for second in range(first, last + 1, 20):
            now = NOW + timedelta(seconds=second)
            control.ha.states.return_value = {**control.states(soc=.4, when=now), 'sensor.house': requirements.state(house, when=now)}
            control.app.tick(now, second)
    run(0, 180, house=5500)
    assert load_readings(control) == [0, .03, .06, .09]
    # The house sensor contradicts the balance: which one is right is unknown, so nothing is counted.
    run(200, 600, house=2500)
    assert load_readings(control) == [0, .03, .06, .09]
    run(620, 680, house=5500)
    assert load_readings(control)[4:] == [0, .03]


def test_a_chosen_meter_replaces_the_counted_power(control):
    control.eos.keys |= {LOAD_METER_KEY}
    control.config.options['house_energy_entity'] = 'sensor.meter'
    for second, reading in ((0, 100.5), (20, 100.6), (SYNC_INTERVAL_S, 100.7), (2 * SYNC_INTERVAL_S, 'unavailable')):
        now = NOW + timedelta(seconds=second)
        control.ha.states.return_value = {**control.states(soc=.4, when=now), **meter(reading)}
        control.app.tick(now, second)
    assert load_readings(control) == [0, .2]


def test_a_fleet_vehicle_controller_does_not_count_the_house(control):
    control.eos.keys |= {LOAD_METER_KEY}
    control.config.battery = SimpleNamespace(meter_only=True, read=control.battery.read, ids={})
    tick(control, 0)
    assert load_readings(control) == []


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
    control.eos.fail = TimeoutError('busy')
    for second in range(SYNC_INTERVAL_S, SYNC_INTERVAL_S + 3 * EOS_ISSUE_GRACE_S, 30):
        snapshot = tick(control, second)
        assert 'eos_measurements' not in control.app.errors
        assert not [row for row in view_state(snapshot, NOW)['notices'] if row['code'] == 'eos_measurements']
    assert control.eos.attempts.count(CALCULATING_TIMEOUT_S) == 1
    control.eos.fail = None
    finished = {'status': 'alive', 'energy-management': {'stage': 'IDLE', 'start_datetime': NOW.isoformat(),
                                                         'last_run_datetime': NOW.isoformat()}}
    end = SYNC_INTERVAL_S + 3 * EOS_ISSUE_GRACE_S
    control.app.apply_eos_health(finished, NOW + timedelta(seconds=end))
    control.eos.writes.clear()
    tick(control, end)
    assert 'battery1-soc-factor' in {key for key, *_ in control.eos.writes}
