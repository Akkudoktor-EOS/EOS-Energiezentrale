"""Measured SoC and power reach the EOS measurement store, so EOS never plans from an assumed 0 %."""
from datetime import timedelta
import json
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from custom_components.eos_energiezentrale.energy.adapters.eos_api import EOS
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryReading
from custom_components.eos_energiezentrale.energy.eos.measurements import (
    CALCULATING_TIMEOUT_S, KEYS_INTERVAL_S, SYNC_INTERVAL_S, MeasurementSync, Sample, device_samples, heat_samples,
)
from custom_components.eos_energiezentrale.energy.sdk.issues import EOS_ISSUE_GRACE_S
from custom_components.eos_energiezentrale.energy.sdk.states import reading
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
        self.attempts = []

    def measurement_keys(self, timeout=None):
        self.key_reads += 1
        return self.keys

    def put_measurement(self, key, value, when, timeout=None):
        self.attempts.append(timeout)
        if self.fail:
            raise self.fail
        self.writes.append((key, value, when))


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
            payload = {'data': {}, 'dtype': 'float64', 'tz': 'UTC'}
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


def test_a_fleet_vehicle_controller_does_not_send_the_shared_battery(control):
    control.config.battery = SimpleNamespace(meter_only=True, read=control.battery.read, ids={})
    control.app.soc = 40
    samples = control.app.eos_measurement_samples(BatteryReading(62, 0, 0), requirements.wallbox(watts=0))
    assert [sample.key for sample in samples] == ['ev1-soc-factor', 'ev1-charge-power-w']


def test_heat_pump_samples_carry_the_zone_temperatures_and_skip_implausible_values():
    assert heat_samples(room_c=21.234, outdoor_c=-3.5, electric_w=812.44) == [
        Sample('heatpump1-room-temperature-c', 21.23), Sample('heatpump1-outdoor-temperature-c', -3.5),
        Sample('heatpump1-electric-power-w', 812.4)]
    assert heat_samples(room_c=float('nan'), outdoor_c=90, electric_w=-1) == []
    assert heat_samples(room_c=True, outdoor_c=None) == []


def test_the_metered_heat_is_sent_also_when_negative_while_defrosting():
    assert heat_samples(thermal_w=5234.56) == [Sample('heatpump1-thermal-power-w', 5234.6)]
    assert heat_samples(thermal_w=-1500.0) == [Sample('heatpump1-thermal-power-w', -1500.0)]
    assert heat_samples(thermal_w=-60000.0) == heat_samples(thermal_w=float('inf')) == heat_samples(thermal_w=True) == []


@pytest.mark.parametrize(('value', 'unit', 'expected'), [('21.5', '°C', 21.5), ('68', '°F', 20), ('293.15', 'K', 20),
                                                        ('21', '%', None), ('21', None, None)])
def test_temperatures_are_read_in_celsius_and_unknown_units_are_unusable(value, unit, expected):
    states = {'sensor.room': {'state': value, 'attributes': {'unit_of_measurement': unit},
                              'last_reported': NOW.isoformat()}}
    result = reading(states, 'sensor.room', NOW, 'temperature', 3600)
    assert result == pytest.approx(expected) if expected is not None else result is None


def test_the_heating_zone_is_sent_to_eos_once_both_temperatures_are_configured(control):
    control.eos.keys |= {'heatpump1-room-temperature-c', 'heatpump1-outdoor-temperature-c', 'heatpump1-electric-power-w'}
    control.config.options.update(room_temperature_entity='sensor.room', outdoor_temperature_entity='sensor.outdoor')
    states = control.states

    def with_temperatures(**values):
        rows = states(**values)
        when = values.get('when', NOW)
        rows.update({'sensor.room': requirements.state(21.4, '°C', when), 'sensor.outdoor': requirements.state(23, '°F', when)})
        return rows

    control.states = with_temperatures
    snapshot = tick(control, 0)
    written = {key: value for key, value, _ in control.eos.writes}
    assert written['heatpump1-room-temperature-c'] == 21.4
    assert written['heatpump1-outdoor-temperature-c'] == -5
    assert written['heatpump1-electric-power-w'] == 1000
    assert snapshot['live']['room_temperature'] == 21.4


def test_the_heat_meter_in_kw_is_sent_in_watts_with_the_heating_zone(control):
    control.eos.keys |= {'heatpump1-room-temperature-c', 'heatpump1-outdoor-temperature-c', 'heatpump1-thermal-power-w'}
    control.config.options.update(room_temperature_entity='sensor.room', outdoor_temperature_entity='sensor.outdoor',
                                  heat_thermal_entity='sensor.heat_meter')
    states = control.states

    def with_meter(**values):
        rows = states(**values)
        when = values.get('when', NOW)
        rows.update({'sensor.room': requirements.state(21.4, '°C', when), 'sensor.outdoor': requirements.state(3, '°C', when),
                     'sensor.heat_meter': requirements.state(-1.25, 'kW', when)})
        return rows

    control.states = with_meter
    tick(control, 0)
    written = {key: value for key, value, _ in control.eos.writes}
    assert written['heatpump1-thermal-power-w'] == -1250


@pytest.mark.parametrize(('reported_s', 'sent'), [
    (20 * 60, True),         # unchanged for minutes: a heat meter that reports only on change
    (3 * 3600 + 60, False),  # beyond the hold no longer current
])
def test_an_unchanged_heat_meter_reading_holds_like_the_temperatures(control, reported_s, sent):
    control.eos.keys |= {'heatpump1-room-temperature-c', 'heatpump1-outdoor-temperature-c', 'heatpump1-thermal-power-w'}
    control.config.options.update(room_temperature_entity='sensor.room', outdoor_temperature_entity='sensor.outdoor',
                                  heat_thermal_entity='sensor.heat_meter')
    states = control.states

    def with_meter(**values):
        rows = states(**values)
        when = values.get('when', NOW)
        rows.update({'sensor.room': requirements.state(21.4, '°C', when), 'sensor.outdoor': requirements.state(3, '°C', when),
                     'sensor.heat_meter': requirements.state(4.7, 'kW', when - timedelta(seconds=reported_s))})
        return rows

    control.states = with_meter
    snapshot = tick(control, 0)
    written = {key: value for key, value, _ in control.eos.writes}
    assert (written.get('heatpump1-thermal-power-w') == 4700) is sent
    assert (snapshot['live']['heat_thermal'] == 4700) is sent


@pytest.mark.parametrize(('reported_s', 'state', 'sent'), [
    (2 * 3600, 21.9, True),            # unchanged for hours: a sensor that reports only on change
    (3 * 3600 + 60, 21.9, False),      # beyond the hold no longer current
    (0, 'unavailable', False),         # an invalid state ends the value at once
])
def test_an_unchanged_room_temperature_keeps_the_eos_history_without_gaps(control, reported_s, state, sent):
    control.eos.keys |= {'heatpump1-room-temperature-c', 'heatpump1-outdoor-temperature-c'}
    control.config.options.update(room_temperature_entity='sensor.room', outdoor_temperature_entity='sensor.outdoor')
    states = control.states

    def with_temperatures(**values):
        rows = states(**values)
        when = values.get('when', NOW)
        room = requirements.state(state, '°C', when - timedelta(seconds=reported_s))
        rows.update({'sensor.room': room, 'sensor.outdoor': requirements.state(3, '°C', when - timedelta(seconds=reported_s))})
        return rows

    control.states = with_temperatures
    tick(control, 0)
    written = {key for key, *_ in control.eos.writes}
    assert ('heatpump1-room-temperature-c' in written) is sent
    assert ('heatpump1-outdoor-temperature-c' in written) is (sent or state == 'unavailable')


@pytest.mark.parametrize(('valve', 'electric', 'heat'), [
    ('warmwasser', 0, 0),          # hot water priority: the zone gets no heat
    ('Heizen', 1000, 3000),        # heating: the measured values
    ('unavailable', 1000, 3000),   # unknown: no evidence of hot water, measured as before
])
def test_hot_water_charging_sends_no_zone_power_to_eos(control, valve, electric, heat):
    control.eos.keys |= {'heatpump1-room-temperature-c', 'heatpump1-outdoor-temperature-c',
                         'heatpump1-electric-power-w', 'heatpump1-thermal-power-w'}
    control.config.options.update(room_temperature_entity='sensor.room', outdoor_temperature_entity='sensor.outdoor',
                                  heat_thermal_entity='sensor.heat_meter', heat_dhw_entity='sensor.valve',
                                  heat_dhw_state='warmwasser')
    states = control.states

    def with_valve(**values):
        rows = states(**values)
        when = values.get('when', NOW)
        rows.update({'sensor.room': requirements.state(21.4, '°C', when), 'sensor.outdoor': requirements.state(3, '°C', when),
                     'sensor.heat_meter': requirements.state(3, 'kW', when),
                     'sensor.valve': {'state': valve, 'attributes': {}, 'last_reported': when.isoformat()}})
        return rows

    control.states = with_valve
    snapshot = tick(control, 0)
    written = {key: value for key, value, _ in control.eos.writes}
    assert (written['heatpump1-electric-power-w'], written['heatpump1-thermal-power-w']) == (electric, heat)
    assert written['heatpump1-room-temperature-c'] == 21.4
    assert snapshot['live']['heat_dhw'] is {'warmwasser': True, 'Heizen': False}.get(valve)


def test_without_both_temperatures_no_heat_pump_value_is_sent(control):
    control.eos.keys |= {'heatpump1-room-temperature-c', 'heatpump1-electric-power-w'}
    control.config.options.update(room_temperature_entity='sensor.room')
    tick(control, 0)
    assert not any(key.startswith('heatpump1') for key, *_ in control.eos.writes)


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
