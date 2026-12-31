"""SOLARWATT EnergyManager and MyReserve: measurements over a local emulator; nothing is ever written."""
from contextlib import contextmanager
import json
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import solarwatt_http as plugin
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import DeviceReadError, PluginParameterError
from custom_components.eos_energiezentrale.energy.sdk.issues import failure_details, transient_failure

from helpers.common import NOW
from helpers.solarwatt import ANSWERS, GATEWAY, MANAGER, MYRESERVE, item, listed, single, solarwatt

BOTH = pytest.mark.parametrize('device', [MANAGER, GATEWAY])


@contextmanager
def clocked(device, **options):
    """A driver whose clock only moves on demand; ``read`` first waits the given seconds."""
    now = [1000.]
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            solarwatt(device, **options) as (driver, server):
        def read(seconds=plugin.PAUSE_S):
            now[0] += seconds
            return driver.read({}, NOW)
        yield driver, server, read


def values(reading):
    """State of charge, charge, discharge, PV and grid power."""
    return (reading.soc, reading.charge, reading.discharge,
            *(reading.measurements[key].value for key in ('solar', 'grid') if key in reading.measurements))


@pytest.mark.parametrize('device, answer, expected', [
    (MANAGER, listed(), (55, 2000, 0, 3000, -400)),
    (MANAGER, listed(PowerIn=900, PowerOut=0, PowerBuffered=0, PowerReleased=1500), (55, 0, 1500, 3000, 900)),
    # Texts instead of numbers, and the mean of two batteries.
    (MANAGER, listed('40', '61', PowerProduced='12.6'), (50.5, 2000, 0, 13, -400)),
    # The published record of a real device: it discharges with 10.4 A at 89.9 V.
    (GATEWAY, single(), (55, 0, 935, 1877, 2725)),
    (GATEWAY, single(IBat=-20, PGrid=-300), (55, 1798, 0, 1877, -300)),
])
def test_a_reading_has_the_signs_of_the_energiezentrale(device, answer, expected):
    with clocked(device) as (_, server, read):
        server.content = answer
        reading = read()
        assert values(reading) == expected
        assert {reading.soc_sample, reading.charge_sample, reading.discharge_sample} == {NOW}


@BOTH
def test_without_the_grid_meter_the_grid_is_left_to_others(device):
    with clocked(device, grid_meter_enabled=False) as (driver, server, read):
        server.content = {MANAGER: listed(PowerIn=None), GATEWAY: single(PGrid=None)}[device]
        assert list(read().measurements) == ['solar'] and driver._source_problems == {}


SOC, BATTERY, SOLAR, GRID = {'battery_soc'}, {'battery_charge', 'battery_discharge'}, {'solar'}, {'grid'}


@pytest.mark.parametrize('device, answer, missing, reason', [
    (MANAGER, listed(None), SOC, 'not_reported'), (MANAGER, listed(50, ''), SOC, 'not_reported'),
    (MANAGER, listed(50, 130), SOC, 'not_reported'), (MANAGER, listed(PowerReleased=None), BATTERY, 'not_reported'),
    (MANAGER, listed(PowerBuffered='NaN'), BATTERY, 'not_reported'),
    (MANAGER, listed(PowerBuffered=200000), BATTERY, 'out_of_range'),
    (MANAGER, listed(PowerProduced=-300), SOLAR, 'out_of_range'),
    (MANAGER, listed(PowerOut=None), GRID, 'not_reported'),
    # Each direction has a value of its own, which is never negative.
    (MANAGER, listed(PowerIn=-3000, PowerOut=0), GRID, 'out_of_range'),
    (MANAGER, listed(PowerIn=3000, PowerOut=-400), GRID, 'out_of_range'),
    (MANAGER, listed(PowerIn=150000, PowerOut=149000), GRID, 'out_of_range'),
    (MANAGER, listed(PowerBuffered=-2000), BATTERY, 'out_of_range'),
    (MANAGER, listed(PowerReleased=-2000), BATTERY, 'out_of_range'),
    (GATEWAY, single(None), SOC, 'not_reported'), (GATEWAY, single(120), SOC, 'out_of_range'),
    (GATEWAY, single(VBat=0), SOC | BATTERY, 'not_reported'),
    (GATEWAY, single(VBat=None), SOC | BATTERY, 'not_reported'),
    (GATEWAY, single(IBat=None), BATTERY, 'not_reported'), (GATEWAY, single(IBat=5000), BATTERY, 'out_of_range'),
    (GATEWAY, single(VPV=-400, IPV=-4), SOLAR, 'out_of_range'), (GATEWAY, single(IPV=None), SOLAR, 'not_reported'),
    (GATEWAY, single(PGrid='?'), GRID, 'not_reported'),
])
def test_a_value_the_device_does_not_have_is_missing_and_says_why(device, answer, missing, reason):
    with clocked(device) as (driver, server, read):
        whole, server.content = server.content, answer
        reading = read()
        found = dict(zip(('battery_soc', 'battery_charge', 'battery_discharge', 'solar', 'grid'), values(reading)))
        assert {key for key, value in found.items() if value is None} == missing
        stamps = (reading.soc_sample, reading.charge_sample, reading.discharge_sample,
                  *(reading.measurements[key].sample for key in ('solar', 'grid')))
        assert dict(zip(found, stamps)) == {key: None if key in missing else NOW for key in found}
        problems = {key: (problem['reason'], problem['max_age_s']) for key, problem in driver._source_problems.items()}
        # As long as each source counts in sdk/measurements.py.
        assert problems == {key: (reason, 45 if key in ('solar', 'grid') else 120) for key in missing}
        server.content = whole
        read()
        assert driver._source_problems == {}


@pytest.mark.parametrize('kinds', [[MYRESERVE], [MYRESERVE[:1]], [MYRESERVE[1:]], [MYRESERVE[:1], MYRESERVE[1:]]])
def test_a_battery_is_known_by_either_of_its_classes_and_counts_once(kinds):
    with clocked(MANAGER) as (_, server, read):
        server.content['result']['items'][2:] = [
            item(*MYRESERVE, StateOfCharge=40), *(item(*kind, StateOfCharge=70) for kind in kinds)]
        assert read().soc == (55 if len(kinds) == 1 else 60)


@pytest.mark.parametrize('models', [1, True, 'com.kiwigrid', {'deviceClass': 'made-up'}])
def test_a_list_with_an_unreadable_device_is_a_failed_reading(models):
    with clocked(MANAGER) as (_, server, read):
        server.content['result']['items'].append({'deviceModel': models})
        for seconds in plugin.PAUSE_S, 1:
            with pytest.raises(DeviceReadError) as caught:
                read(seconds)
            assert caught.value.reason == 'invalid_response'
        server.content['result']['items'][-1] = {'deviceModel': [1, None]}
        assert read().soc == 55


def test_an_energy_manager_without_a_battery_reports_no_state_of_charge():
    with clocked(MANAGER) as (_, server, read):
        del server.content['result']['items'][2]
        assert read().soc is None


def test_noise_below_zero_is_no_pv_power():
    with clocked(GATEWAY) as (_, server, read):
        server.content = single(IPV=-.01)
        assert read().measurements['solar'].value == 0


@pytest.mark.parametrize('device, empty', [
    (MANAGER, listed(0, PowerOut=0, PowerProduced=0, PowerBuffered=0)), (MANAGER, {'result': {'items': []}}),
    # An impossible value beside zeros is no measurement either.
    (MANAGER, listed(0, PowerOut=0, PowerProduced=-500, PowerBuffered=0)),
    (GATEWAY, single(0, VPV=0, PGrid=0, IBat=0))])
def test_an_answer_without_measurements_is_no_reading(device, empty):
    with clocked(device) as (_, server, read):
        whole, server.content = server.content, empty
        with pytest.raises(DeviceReadError):
            read()
        server.content = whole
        assert read().soc == 55


FOREIGN = [302, 404, '<html></html>', '[]', '5', '{}', '{"result": {"items": 5}}',
           '{"FData": {"PGrid": 1}, "SData": []}', '{"FData": 5, "SData": {"SoC": 5}}']


@BOTH
@pytest.mark.parametrize('fault', FOREIGN)
def test_another_device_is_refused_and_a_known_one_only_failed_briefly(device, fault):
    with clocked(device) as (_, server, read):
        server.fault = fault
        with pytest.raises(plugin.SolarwattError) as caught:
            read()
        assert caught.value.reason == 'device_identity' and not isinstance(caught.value, DeviceReadError)
        server.fault = None
        assert read().soc == 55
        server.fault = fault
        with pytest.raises(DeviceReadError) as caught:
            read()
        assert caught.value.reason == 'invalid_response'


@BOTH
def test_the_other_solarwatt_device_is_refused(device):
    with clocked(device) as (_, server, read):
        server.content = ANSWERS[{MANAGER: GATEWAY, GATEWAY: MANAGER}[device]]()
        with pytest.raises(plugin.SolarwattError) as caught:
            read()
        assert caught.value.reason == 'device_identity'


def test_an_answer_that_goes_on_after_the_limit_is_not_taken():
    with clocked(GATEWAY) as (_, server, read), patch.object(plugin, 'MAX_ANSWER', 1000):
        body = json.dumps(server.content)
        # Complete at the limit of what is read, but the answer goes on.
        server.fault = body.ljust(1001) + 'x'
        with pytest.raises(plugin.SolarwattError):
            read()
        server.fault = body.ljust(1000)
        assert read().soc == 55


def test_the_long_list_of_an_energy_manager_is_read():
    with clocked(MANAGER) as (_, server, read):
        server.content['result']['items'][:0] = [{'guid': 'made-up', 'text': 'x'*1000}]*1000
        assert read().soc == 55


@pytest.mark.parametrize('fault', ['lost', 503, 404])
def test_a_device_that_fails_is_asked_no_more_often_and_the_failure_stands(fault):
    with clocked(MANAGER) as (_, server, read):
        read()
        server.requests, server.fault = 0, fault
        for seconds in (10, 4, 4):
            with pytest.raises(DeviceReadError):
                read(seconds)
        assert server.requests == 1
        server.fault = None
        assert read(2).soc == 55


@pytest.mark.parametrize('status', [408, 409, 423, 429, 503])
def test_a_temporary_refusal_keeps_its_status_from_the_first_request_on(status):
    with clocked(GATEWAY) as (_, server, read):
        server.fault = status
        with pytest.raises(DeviceReadError) as caught:
            read()
        details = failure_details(caught.value)
        assert details['http_status'] == status and transient_failure(details)


def test_the_device_is_asked_only_every_few_seconds():
    with clocked(GATEWAY) as (_, server, read):
        read()
        server.content = single(90)
        assert (read(plugin.PAUSE_S-1).soc, read(1).soc, server.requests) == (55, 90, 2)


@pytest.mark.parametrize('device, answer, options, measures', [
    (MANAGER, listed(), {}, True), (GATEWAY, single(), {}, True),
    (MANAGER, listed(), {'grid_meter_enabled': False}, None), (GATEWAY, single(), {'grid_meter_enabled': False}, None),
    # No power at the grid connection, an impossible one, a consumption that does not match or cannot be compared.
    (MANAGER, listed(PowerOut=0, PowerConsumed=1000), {}, None), (GATEWAY, single(PGrid=0), {}, None),
    (GATEWAY, single(PGrid=200000), {}, None),
    (MANAGER, listed(PowerConsumed=750), {}, None), (MANAGER, listed(PowerConsumed=450), {}, None),
    (MANAGER, listed(PowerProduced=None), {}, None),
    # An older manager rounds, or does not tell the consumption.
    (MANAGER, listed(PowerConsumed=608), {}, True), (MANAGER, listed(PowerConsumed=None), {}, True)])
def test_the_setup_learns_whether_the_device_measures_the_grid(device, answer, options, measures):
    with solarwatt(device, **options) as (driver, server):
        server.content = answer
        assert driver.nameplate() == BatteryNameplate(hybrid=True, grid_meter=measures)


@BOTH
def test_the_certificates_are_loaded_by_the_first_request(device):
    with patch.object(plugin, 'build_opener', wraps=plugin.build_opener) as built, clocked(device) as (_, _, read):
        built.assert_not_called()
        read()
        read()
        built.assert_called_once()


def test_pv_of_other_devices_adds_to_that_of_a_myreserve():
    """The house consumption follows from PV, grid and battery, so the plugin does not report one of its own."""
    with clocked(GATEWAY) as (driver, _, _), clocked(MANAGER) as (other, _, _):
        site = DeviceSite(None, [{
            'id': name, 'name': name, 'kind': 'battery', 'plugin': GATEWAY, 'grid_source': name == 'one',
            'capacity_wh': 5000, 'charge_w': 3000, 'discharge_w': 3000,
            'parameters': {'host': '192.0.2.4', 'port': port}} for port, name in enumerate(('one', 'two'), 1)])
        site.devices = site.batteries = [(row, used) for (row, _), used in zip(site.devices, (driver, other))]
        site.grid_sources = site.devices[:1]
        reading = site.read({}, NOW)
        assert {key: item.value for key, item in reading.measurements.items()} == {'solar': 4877, 'grid': 2725}


@BOTH
@pytest.mark.parametrize('parameter, value', [
    ('host', 'a b'), ('host', 'http://192.0.2.10'), ('port', 0), ('port', 1.5)])
def test_an_invalid_address_is_refused(device, parameter, value):
    with pytest.raises(PluginParameterError) as caught:
        BATTERY_DRIVERS[device](None, {'host': '192.0.2.10', parameter: value})
    assert caught.value.parameter == parameter


def test_the_same_address_is_the_same_device_and_each_device_has_its_port():
    keys = {device: {BATTERY_DRIVERS[device](None, {'host': host}).device_key
                     for host in ('2001:DB8::1', '2001:db8:0::1')} for device in (MANAGER, GATEWAY)}
    assert keys == {MANAGER: {'solarwatt:2001:db8::1:80'}, GATEWAY: {'solarwatt:2001:db8::1:8080'}}


@BOTH
def test_there_is_no_control(device):
    with solarwatt(device) as (driver, server):
        for command in (BatteryCommand('limits', 1000, 0), BatteryCommand('grid_charge', 1000)):
            with pytest.raises(UnsupportedFeature):
                driver.apply(command, {})
        driver.release({})
        assert server.requests == 0
