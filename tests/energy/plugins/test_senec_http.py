"""SENEC.Home V2, V2.1 and V3: measurements over a local emulator of the web interface; nothing is ever written."""
from contextlib import contextmanager
import json
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import senec_http as plugin
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, BatteryNameplate, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.failures import DeviceReadError, PluginParameterError
from custom_components.eos_energiezentrale.energy.sdk.issues import failure_details, transient_failure

from helpers.common import NOW
from helpers.senec import ENERGY, fl, senec


@contextmanager
def clocked(**options):
    """A driver whose clock only moves on demand; ``read`` first waits the given seconds."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), senec(**options) as (driver, server):
        def read(seconds=plugin.PAUSE_S):
            now[0] += seconds
            return driver.read({}, NOW)
        yield driver, server, read


def powers(reading):
    return {key: item.value for key, item in reading.measurements.items()}


def test_a_reading_has_the_signs_of_the_energiezentrale():
    with clocked() as (driver, server, read):
        reading = read()
        assert (reading.soc, reading.charge, reading.discharge) == (55.2, 2000, 0)
        assert powers(reading) == {'solar': 3000, 'grid': -400, 'house_total': 600}
        assert {reading.soc_sample, reading.charge_sample, reading.discharge_sample} == {NOW}
        assert driver.provides_site_consumption
        server.sections['ENERGY'].update(GUI_BAT_DATA_POWER=fl(-1500), GUI_GRID_POW=fl(900))
        reading = read()
        assert (reading.charge, reading.discharge, powers(reading)['grid']) == (0, 1500, 900)


def test_a_published_record_of_a_v2_1_is_understood():
    with clocked(kind=15) as (_, server, read):
        server.sections['ENERGY'].update(
            GUI_GRID_POW='fl_C50FCD99', GUI_INVERTER_POWER='fl_4514A000', GUI_BAT_DATA_POWER='fl_C0AB4E3C')
        reading = read()
    assert (reading.discharge, powers(reading)['grid'], powers(reading)['solar']) == (5, -2301, 2378)


def test_without_the_grid_meter_grid_and_house_are_left_to_others():
    with clocked(grid_meter_enabled=False) as (driver, _, read):
        assert powers(read()) == {'solar': 3000} and not driver.provides_site_consumption


@pytest.mark.parametrize('raw, reason', [
    ('VARIABLE_NOT_FOUND', 'not_reported'), (None, 'not_reported'), (5, 'not_reported'), ('fl_12', 'not_reported'),
    ('st_12', 'not_reported'), ('fl_7FC00000', 'out_of_range'), (fl(-200000), 'out_of_range'),
])
@pytest.mark.parametrize('field, missing', [
    ('GUI_BAT_DATA_FUEL_CHARGE', {'battery_soc'}), ('GUI_BAT_DATA_POWER', {'battery_charge', 'battery_discharge'}),
    ('GUI_INVERTER_POWER', {'solar'}), ('GUI_HOUSE_POW', {'house_total'}), ('GUI_GRID_POW', {'grid'}),
])
def test_a_field_without_a_plausible_value_is_missing_and_says_why(field, missing, raw, reason):
    with clocked() as (driver, server, read):
        server.sections['ENERGY'][field] = raw
        reading = read()
        values = {'battery_soc': reading.soc, 'battery_charge': reading.charge, 'battery_discharge': reading.discharge,
                  **powers(reading)}
        assert {key for key, value in values.items() if value is None} == missing
        problems = {key: (problem['reason'], problem['max_age_s']) for key, problem in driver._source_problems.items()}
        # As long as each source counts in sdk/measurements.py.
        assert problems == {key: (reason, 45 if key in ('solar', 'grid') else 120) for key in missing}
        server.sections['ENERGY'][field] = fl(50)
        read()
        assert driver._source_problems == {}


@pytest.mark.parametrize('field, value, missing', [
    ('GUI_BAT_DATA_FUEL_CHARGE', 120, 'battery_soc'), ('GUI_INVERTER_POWER', -300, 'solar'),
    ('GUI_HOUSE_POW', -300, 'house_total')])
def test_an_impossible_value_is_missing(field, value, missing):
    with clocked() as (driver, server, read):
        server.sections['ENERGY'][field] = fl(value)
        read()
        assert {key: problem['reason'] for key, problem in driver._source_problems.items()} == {missing: 'out_of_range'}


def test_noise_below_zero_is_no_power():
    with clocked() as (_, server, read):
        server.sections['ENERGY'].update(GUI_INVERTER_POWER=fl(-3), GUI_HOUSE_POW=fl(-8))
        assert powers(read()) == {'solar': 0, 'grid': -400, 'house_total': 0}


@pytest.mark.parametrize('fault', [
    'lost', 503, 429, 404, '<html></html>', '[]', '{"ENERGY": 5}', 'zeros', 'nan', 'long'])
def test_a_failed_request_is_brief_and_followed_by_a_new_session(fault):
    with clocked() as (_, server, read):
        read()
        if fault in ('zeros', 'nan'):
            server.sections['ENERGY'] = dict.fromkeys(ENERGY, fl(0))
            if fault == 'nan':
                server.sections['ENERGY'].update(GUI_HOUSE_POW='fl_7FC00000', GUI_INVERTER_POWER=fl(-200000))
        elif fault == 'long':
            # Complete at the limit of what is read, but the answer goes on.
            server.fault = json.dumps({'ENERGY': server.sections['ENERGY']}).ljust(plugin.MAX_ANSWER + 1) + 'x'
        else:
            server.fault = fault
        with pytest.raises(DeviceReadError):
            read()
        server.fault, server.requests[:] = None, []
        server.sections['ENERGY'] = {key: fl(value) for key, value in ENERGY.items()}
        assert read().soc == 55.2
        assert [list(request) for request in server.requests] == [['FACTORY'], ['ENERGY']]


@pytest.mark.parametrize('fault', ['lost', 503, 404])
def test_a_device_that_fails_is_asked_no_more_often_and_the_failure_stands(fault):
    with clocked() as (_, server, read):
        read()
        server.requests.clear()
        server.fault = fault
        for seconds in (10, 4, 4):
            with pytest.raises(DeviceReadError):
                read(seconds)
        assert len(server.requests) == 1
        server.fault = None
        assert read(2).soc == 55.2


@pytest.mark.parametrize('status', [408, 409, 423, 429, 503])
def test_a_temporary_refusal_keeps_its_status_from_the_first_request_on(status):
    with clocked() as (_, server, read):
        server.fault = status
        with pytest.raises(DeviceReadError) as caught:
            read()
        details = failure_details(caught.value)
        assert details['http_status'] == status and transient_failure(details)


def test_the_device_is_asked_for_its_type_now_and_then_and_for_values_only_every_few_seconds():
    with clocked() as (_, server, read):
        read()
        server.sections['ENERGY']['GUI_BAT_DATA_FUEL_CHARGE'] = fl(90)
        assert (read(plugin.PAUSE_S-1).soc, read(1).soc) == (55.2, 90)
        server.requests.clear()
        for _ in range(90):
            read(10)
        asked = [list(request)[0] for request in server.requests]
        assert (asked.count('FACTORY'), asked.count('ENERGY')) == (1, 90)


@pytest.mark.parametrize('fault', [404, '<html></html>', '{}', '{"FACTORY": {}}', '{"FACTORY": {"SYS_TYPE": "st_V2"}}'])
def test_a_device_that_does_not_say_its_type_is_refused_and_asked_again_only_after_minutes(fault):
    """As far as known a P4, V4 or E4 serves the same empty page at every address.

    A system before the V2 bears a request only every few minutes."""
    with clocked() as (_, server, read):
        server.fault = fault
        for seconds in (10, 60, 59):
            with pytest.raises(plugin.SenecError) as caught:
                read(seconds)
            assert caught.value.reason == 'device_identity'
        assert [list(request) for request in server.requests] == [['FACTORY']]
        server.fault = None
        assert read(1).soc == 55.2


def test_a_device_that_just_starts_is_not_taken_for_another_one():
    with clocked() as (_, server, read):
        server.fault = 503
        with pytest.raises(DeviceReadError):
            read()


def test_a_system_before_the_v2_is_asked_only_once():
    with clocked(kind=4) as (_, server, read):
        for _ in range(3):
            with pytest.raises(plugin.SenecError) as caught:
                read()
            assert caught.value.reason == 'device_identity'
        assert len(server.requests) == 1


@pytest.mark.parametrize('parameter, value', [
    ('host', 'a b'), ('host', 'https://192.0.2.10'), ('port', 0), ('port', 1.5)])
def test_an_invalid_address_is_refused(parameter, value):
    with pytest.raises(PluginParameterError) as caught:
        BATTERY_DRIVERS['senec_http'](None, {'host': '192.0.2.10', parameter: value})
    assert caught.value.parameter == parameter


def test_the_same_address_is_the_same_device():
    keys = {BATTERY_DRIVERS['senec_http'](None, {'host': host}).device_key for host in ('2001:DB8::1', '2001:db8:0::1')}
    assert keys == {'senec:2001:db8::1:443'}


@pytest.mark.parametrize('grid, house, options, meter', [
    (-400, 600, {}, True), (0.5, 600, {}, True), (0, 600, {}, None), (-400, 0, {}, None), (999999, 600, {}, None),
    (-400, 600, {'grid_meter_enabled': False}, None),
])
def test_the_device_says_whether_it_measures_the_house(grid, house, options, meter):
    with senec(**options) as (driver, server):
        server.sections['ENERGY'].update({plugin.GRID: fl(grid), plugin.HOUSE: fl(house)})
        assert driver.nameplate() == BatteryNameplate(grid_meter=meter)


def test_there_is_no_control():
    with senec() as (driver, server):
        for command in (BatteryCommand('limits', 1000, 0), BatteryCommand('grid_charge', 1000)):
            with pytest.raises(UnsupportedFeature):
                driver.apply(command, {})
        driver.release({})
        assert server.requests == []
