"""Energy counters of device plugins: read rarely, optional, and never a reason to lose a measurement."""
from datetime import timedelta
import logging
import struct
from types import SimpleNamespace

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS, INVERTER_DRIVERS
from custom_components.eos_energiezentrale.energy.measurements.plugin_counters import fleet_counters, plugin_counters
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk import BatteryReading, Measurement, PluginContractError
from custom_components.eos_energiezentrale.energy.sdk.energy_counters import (
    COUNTER_INTERVAL_S, COUNTER_RETRY_MAX_S, COUNTER_RETRY_S, CounterPoll, checked_counters,
)

from helpers.common import NOW
from helpers import goe
from helpers.deye_modbus import deye
from helpers.fronius_modbus import inverter
from helpers.fronius_site import pv_only, site
from helpers.huawei_modbus import huawei
from helpers.nrgkick import api
from helpers.plugins import primary, storage
from helpers.sma_modbus import HYBRID, NAN, PV, STORAGE, UNSIGNED_NAN, sma
from helpers.victron_modbus import gx


def later(seconds):
    return NOW + timedelta(seconds=seconds)


def values(reading):
    return {key: item.value for key, item in reading.counters.items()}


def acc32(meter, address, value):
    meter[address], meter[address + 1] = value >> 16, value & 65535


def integer_meter(server, exported=5641723, imported=8453546, scale=0):
    meter = server.meters[200]
    acc32(meter, 40069 + 38, exported)
    acc32(meter, 40069 + 46, imported)
    meter[40069 + 54] = scale & 65535


# SDK ----------------------------------------------------------------------------------------

def test_only_declared_valid_and_fresh_counters_pass():
    good = Measurement(12.5, NOW)
    assert checked_counters({'car': good}, ('car',), NOW) == {'car': good}
    for item in (Measurement(-1, NOW), Measurement(float('nan'), NOW), Measurement(True, NOW), Measurement(None, None),
                 Measurement(5, None), Measurement(5, later(1)), Measurement(5, later(-600)),
                 Measurement(5, NOW.replace(tzinfo=None))):
        assert checked_counters({'car': item}, ('car',), NOW) == {}
    for undeclared in ({'solar': good}, {'car': 12.5}, [good]):
        with pytest.raises(PluginContractError):
            checked_counters(undeclared, ('car',), NOW)
    with pytest.raises(PluginContractError):
        checked_counters({'price': good}, ('price',), NOW)


def test_counters_are_asked_once_a_minute_and_later_again_after_a_failure(caplog):
    calls, poll = [], CounterPoll('box')

    def collect():
        calls.append(1)
        if len(calls) in (2, 3):
            raise TimeoutError('busy')
        return {'car': 10. + len(calls), 'heat': None}
    caplog.set_level(logging.INFO)
    assert poll.read(NOW, collect) == {'car': Measurement(11., NOW)}
    # In between the value keeps the time it was read at.
    assert poll.read(later(COUNTER_INTERVAL_S - 1), collect) == {'car': Measurement(11., NOW)}
    failed = COUNTER_INTERVAL_S
    assert poll.read(later(failed), collect) == {}
    assert poll.missed(later(failed)) and not poll.missed(later(failed + 5))
    assert poll.read(later(failed + COUNTER_INTERVAL_S - 1), collect) == {} and len(calls) == 2
    # A single failure is tried again with the next regular read, a second one in a row waits longer.
    failed += COUNTER_INTERVAL_S
    assert poll.read(later(failed), collect) == {} and len(calls) == 3
    assert poll.read(later(failed + COUNTER_RETRY_S - 1), collect) == {} and len(calls) == 3
    again = later(failed + COUNTER_RETRY_S)
    assert poll.read(again, collect) == {'car': Measurement(14., again)} and not poll.missed(again)
    messages = [record.getMessage() for record in caplog.records if 'Energy counters' in record.getMessage()]
    assert messages == ['Energy counters not readable: plugin=box exception=TimeoutError',
                        'Energy counters readable again: plugin=box']
    # A clock set back does not stop the counters.
    assert poll.read(NOW, collect)['car'].sample == NOW


def test_counters_that_never_answer_are_asked_once_an_hour_in_the_end_and_as_before_after_an_answer():
    calls, poll, silent = [], CounterPoll('box'), [True]

    def collect():
        calls.append(second)
        if silent[0]:
            raise TimeoutError('silent')
        return {'car': 1.}
    for second in range(0, 6 * 3600, 5):
        poll.read(later(second), collect)
    waits = [after - before for before, after in zip(calls, calls[1:])]
    assert waits[:4] == [COUNTER_INTERVAL_S, COUNTER_RETRY_S, 2 * COUNTER_RETRY_S, COUNTER_RETRY_MAX_S]
    assert set(waits[3:]) == {COUNTER_RETRY_MAX_S}
    silent[0], start = False, calls[-1] + COUNTER_RETRY_MAX_S
    del calls[:]
    for second in range(start, start + 2 * COUNTER_INTERVAL_S + 5, 5):
        poll.read(later(second), collect)
    silent[0] = True
    second = start + 3 * COUNTER_INTERVAL_S
    assert poll.read(later(second), collect) == {}
    second += COUNTER_INTERVAL_S
    assert poll.read(later(second - 5), collect) == {} and calls[-1] != second - 5
    poll.read(later(second), collect)
    assert calls[-1] == second


def test_counters_that_answer_only_now_and_then_cost_no_more_cycles_than_ones_that_never_answer():
    failed, poll, attempts = [], CounterPoll('box'), [0]

    def collect():
        attempts[0] += 1
        if attempts[0] % 2:
            failed.append(second)
            raise TimeoutError('busy')
        return {'car': 1.}
    for second in range(0, 6 * 3600, 5):
        poll.read(later(second), collect)
    # Every answer is followed by a failure: the pause grows all the same, up to the hour.
    assert len(failed) <= 6 * 3 and failed[1] - failed[0] == 2 * COUNTER_INTERVAL_S
    assert failed[3] - failed[2] >= 2 * COUNTER_RETRY_S


# NRGkick ------------------------------------------------------------------------------------

def test_nrgkick_reports_the_energy_of_its_life_not_of_the_last_charge():
    with api() as (driver, server):
        server.values['energy'] = {'total_charged_energy': 14187, 'charged_energy': 900}
        assert values(driver.read({}, NOW)) == {'car': 14.187}


@pytest.mark.parametrize('energy', [None, [], {}, {'total_charged_energy': None}, {'total_charged_energy': '14187'},
                                    {'total_charged_energy': -5}, {'charged_energy': 900}])
def test_nrgkick_without_a_usable_counter_is_still_measured_and_no_problem(energy):
    with api() as (driver, server):
        server.values['energy'] = energy
        reading = driver.read({}, NOW)
        assert reading.counters == {} and (reading.watts, reading.status) == (0, 'connected')
        assert driver.telemetry_status == []


# go-e -----------------------------------------------------------------------------------------

def test_goe_reports_the_energy_of_its_life_with_the_same_request():
    with goe.api() as (driver, server):
        server.data.update(eto=1234567, wh=900)
        assert values(driver.read({}, NOW)) == {'car': 1234.567}
        assert len(server.requests) == 1 and not server.writes


@pytest.mark.parametrize('total', [None, '1234', -5, True, [], float('nan')])
def test_goe_without_a_usable_counter_is_still_measured_and_no_problem(total):
    with goe.api() as (driver, server):
        server.data['eto'] = total
        reading = driver.read({}, NOW)
        assert reading.counters == {} and (reading.watts, reading.status) == (0, 'connected')
        assert driver.telemetry_status == []


# Huawei ---------------------------------------------------------------------------------------

def huawei_energy(server, **changes):
    found = {'solar': 1234567, 'charge': 300000, 'discharge': 280000, 'exported': 700000, 'imported': 500000, **changes}
    for address, key in ((32108, 'solar'), (37780, 'charge'), (37782, 'discharge'), (37119, 'exported'), (37121, 'imported')):
        acc32(server.registers, address, found[key] & 0xFFFFFFFF)


HUAWEI = {'solar': 12345.67, 'battery_charge': 3000, 'battery_discharge': 2800}


def test_huawei_reads_strings_storage_and_meter_once_a_minute():
    with huawei() as (driver, server, params):
        huawei_energy(server, exported=-700000)  # Some meters count the export negative.
        assert values(driver.read({}, NOW)) == {**HUAWEI, 'grid_import': 5000, 'grid_export': 7000}
        def asked():
            return sum(address in (32108, 37780, 37119) for _, _, address, _ in server.requests)
        assert asked() == 3
        driver.read({}, later(30))
        assert asked() == 3 and not server.writes
        turned = BATTERY_DRIVERS['huawei_modbus'](None, {**params, 'grid_meter_invert': True})
        assert values(turned.read({}, NOW))['grid_import'] == 7000
        plugin = INVERTER_DRIVERS['huawei_modbus'](None, {key: params[key] for key in ('host', 'port')})
        assert set(values(plugin.read({}, NOW))) == {'solar', 'grid_import', 'grid_export'} == set(plugin.counter_keys)


def test_huawei_without_a_meter_or_a_counter_keeps_the_others():
    with huawei() as (driver, server, _):
        huawei_energy(server, charge=0, discharge=0xFFFFFFFF, imported=0x7FFFFFFF)
        server.registers[37100] = 0
        reading = driver.read({}, NOW)
        assert values(reading) == {'solar': 12345.67} and reading.soc == 60.5
        server.registers[37100] = 1
        assert values(driver.read({}, later(60))) == {'solar': 12345.67, 'grid_export': 7000}
    with huawei(grid=False) as (driver, server, _):
        huawei_energy(server)
        assert values(driver.read({}, NOW)) == HUAWEI and set(driver.counter_keys) == set(HUAWEI)


def test_huawei_a_register_the_model_does_not_know_costs_only_its_own_counter():
    with huawei() as (driver, server, _):
        huawei_energy(server)
        original = driver.client.read
        def read(address, count, **options):
            if address == 32108:
                raise ModbusError('rejected', exception_code=2, reason='rejected')
            return original(address, count)
        driver.client.read = read
        reading = driver.read({}, NOW)
        assert values(reading) == {'battery_charge': 3000, 'battery_discharge': 2800, 'grid_import': 5000, 'grid_export': 7000}
        assert driver.telemetry_status == [] and driver.read_diagnostics['failure'] is None


# Deye -----------------------------------------------------------------------------------------

def deye_energy(server, **changes):
    found = {516: 30000, 518: 28000, 522: 50000, 524: 70000, 534: 1234567, **changes}
    for address, value in found.items():
        server.registers[int(address)], server.registers[int(address) + 1] = value & 65535, value >> 16


def test_deye_reads_all_its_counters_with_one_request_a_minute():
    with deye() as (driver, server, params):
        deye_energy(server)
        storage_only = {'battery_charge': 3000, 'battery_discharge': 2800}
        common = {'solar': 123456.7, 'grid_import': 5000, 'grid_export': 7000}
        assert values(driver.read({}, NOW)) == {**storage_only, **common}
        driver.read({}, later(30))
        assert sum(address == 516 for _, _, address, _ in server.requests) == 1 and not server.writes
        turned = BATTERY_DRIVERS['deye_modbus'](None, {**params, 'grid_meter_invert': True})
        assert values(turned.read({}, NOW))['grid_import'] == 7000
        plugin = INVERTER_DRIVERS['deye_modbus'](None, {key: params[key] for key in ('host', 'port')})
        assert values(plugin.read({}, NOW)) == common and set(plugin.counter_keys) == set(common)
    with deye(grid=False) as (driver, server, _):
        deye_energy(server, **{'516': 0, '534': 0xFFFFFFFF})
        assert values(driver.read({}, NOW)) == {'battery_discharge': 2800}


# SMA ------------------------------------------------------------------------------------------

def wide(address, value):
    return {address: value >> 32, address + 2: value & 0xFFFFFFFF}


def test_sma_reads_storage_and_meter_of_a_hybrid_but_not_its_mixed_yield():
    energy = {**wide(30513, 9000000), **wide(31397, 5000000000), **wide(31401, 4500000), 30581: 8000000, 30583: 6000000}
    with sma({**HYBRID, **energy}) as (driver, server):
        found = {'battery_charge': 5000000, 'battery_discharge': 4500, 'grid_import': 8000, 'grid_export': 6000}
        assert values(driver.read({}, NOW)) == found and set(driver.counter_keys) == set(found)
        before = len(server.requests)
        driver.read({}, later(30))
        assert not {31397, 30581} & {address for _, address, _ in server.requests[before:]} and not server.writes
    with sma({**HYBRID, **energy}, kind='inverter') as (driver, _):
        # The yield of a hybrid contains what its battery gave.
        assert values(driver.read({}, NOW)) == {'grid_import': 8000, 'grid_export': 6000}


def test_sma_pv_inverter_counts_its_yield_also_at_night_and_without_a_meter():
    with sma({**PV, 30773: NAN, 30775: NAN, 30961: NAN, 30201: 303, **wide(30513, 9000000)}, kind='inverter') as (driver, server):
        assert values(driver.read({}, NOW)) == {'solar': 9000}
        assert not any(address == 30581 for _, address, _ in server.requests)


@pytest.mark.parametrize('energy', [
    {}, {31397: UNSIGNED_NAN, 31399: UNSIGNED_NAN, 31401: 0, 31403: 0, 30581: UNSIGNED_NAN, 30583: NAN}])
def test_sma_without_counters_is_no_problem_and_not_asked_for_unknown_registers_again(energy):
    with sma({**STORAGE, **energy}) as (driver, server):
        for second in (0, 60, 120):
            reading = driver.read({}, later(second))
            assert reading.counters == {} and reading.soc == 60 and driver.telemetry_status == []
        assert driver.read_diagnostics['failure'] is None
        assert sum(address == 31397 for _, address, _ in server.requests) == (3 if energy else 1)


# Victron --------------------------------------------------------------------------------------

def test_victron_reads_the_counters_of_its_grid_meter_behind_the_given_unit():
    with gx(grid_meter_unit_id=30) as (driver, server, params):
        server.meters[30] = {}
        acc32(server.meters[30], 2634, 1234567)
        acc32(server.meters[30], 2636, 765432)
        assert driver.counter_keys == ('grid_import', 'grid_export')
        assert values(driver.read({}, NOW)) == {'grid_import': 12345.67, 'grid_export': 7654.32}
        assert not driver.meter.connected and not server.writes
        without = BATTERY_DRIVERS['victron_modbus'](None, {**params, 'grid_meter_unit_id': None})
        assert without.counter_keys == () and without.read({}, NOW).counters == {}
        for unit in (0, 248, 1.5):
            with pytest.raises(ValueError):
                BATTERY_DRIVERS['victron_modbus'](None, {**params, 'grid_meter_unit_id': unit})


def test_victron_a_wrong_unit_of_the_meter_costs_no_measurement():
    with gx(grid_meter_unit_id=31) as (driver, server, _):
        reading = driver.read({}, NOW)
        assert reading.counters == {} and reading.soc == 60 and reading.measurements['grid'].value == 1000
        assert driver.telemetry_status == [] and driver.read_diagnostics['failure'] is None
        assert not driver.meter.connected


@pytest.mark.parametrize('name', ['huawei', 'deye', 'sma'])
def test_a_counter_request_without_answer_costs_no_measurement(name):
    context = {'huawei': huawei, 'deye': deye, 'sma': sma}[name]()
    with context as parts:
        driver, server = parts[0], parts[1]
        original = driver.connection.client.read
        def read(address, count, **options):
            if address in (32108, 37119, 516, 31397, 30581):
                raise TimeoutError('busy')
            return original(address, count, **options)
        driver.connection.client.read = read
        reading = driver.read({}, NOW)
        assert reading.counters == {} and reading.soc is not None and reading.measurements['grid'].value is not None
        assert driver.telemetry_status == [] and driver.read_diagnostics['failure'] is None


@pytest.mark.parametrize('name', ['huawei', 'sma', 'deye'])
def test_counter_registers_that_stay_silent_cost_a_cycle_one_timeout_and_the_next_one_at_most_one_more(name):
    """The device answers for its power but not at all for a counter register. The transport waits its timeout,
    and would send a read once more; two blocks of counters would double that again."""
    context = {'huawei': huawei, 'deye': deye, 'sma': lambda: sma(dict(HYBRID))}[name]()
    with context as parts:
        driver = parts[0]
        client = driver.connection.client
        original, waited = client._exchange, []

        def exchange(function, payload):
            if struct.unpack('>HH', payload[:4])[0] in (32108, 37780, 37119, 516, 31397, 30581):
                client.close()
                waited.append(1)
                raise TimeoutError('Modbus response deadline exceeded')
            return original(function, payload)
        client._exchange = exchange
        for cycle, most in enumerate((1, 2, 2, 2)):
            reading = driver.read({}, later(5 * cycle))
            assert reading.soc is not None and reading.counters == {} and len(waited) <= most
        assert len(waited) == (1 if name == 'deye' else 2)
        assert driver.telemetry_status == [] and driver.read_diagnostics['failure'] is None


def test_one_missed_answer_costs_the_counters_a_minute_and_not_a_quarter_of_an_hour():
    with huawei() as (driver, server, _):
        huawei_energy(server)
        client = driver.connection.client
        original, missed = client._exchange, []

        def exchange(function, payload):
            if struct.unpack('>HH', payload[:4])[0] == 32108 and not missed:
                client.close()
                missed.append(1)
                raise TimeoutError('busy once')
            return original(function, payload)
        client._exchange = exchange
        without = [second for second in range(0, 1200, 5) if 'solar' not in values(driver.read({}, later(second)))]
        assert missed and without == list(range(0, COUNTER_INTERVAL_S, 5))


@pytest.mark.parametrize('name', ['fronius', 'victron'])
def test_a_grid_meter_that_stays_silent_for_its_counters_costs_a_cycle_one_timeout(name):
    with inverter() if name == 'fronius' else gx(grid_meter_unit_id=30) as parts:
        driver, server = parts[0], parts[1]
        if name == 'fronius':
            driver.backup = None
            integer_meter(server)
            client, address = driver.grid_client, 40107
        else:
            client, address = driver.meter, 2634
        original, waited = client._exchange, []

        def exchange(function, payload):
            if struct.unpack('>HH', payload[:4])[0] == address:
                client.close()
                waited.append(1)
                raise TimeoutError('Modbus response deadline exceeded')
            return original(function, payload)
        client._exchange = exchange
        for cycle in range(3):
            reading = driver.read({}, later(5 * cycle))
            assert not {'grid_import', 'grid_export'} & reading.counters.keys()
            assert reading.soc is not None and reading.measurements['grid'].value == 1000
        assert len(waited) == 1


# Fronius grid meter -------------------------------------------------------------------------

def test_fronius_reads_import_and_export_of_an_integer_meter_with_its_scale():
    with inverter() as (driver, server):
        integer_meter(server, exported=564172, imported=845354, scale=1)
        reading = driver.read({}, NOW)
        assert values(reading) == pytest.approx({'grid_import': 8453.54, 'grid_export': 5641.72})
        assert reading.counters['grid_import'].sample == NOW and not server.writes


def test_fronius_reads_a_float_meter_and_turns_both_counters_with_the_sign_of_the_meter():
    with inverter() as (driver, server):
        meter = server.meters[200]
        meter[40069], meter[40070] = 213, 124
        for offset, value in ((60, 5000.), (68, 9000.)):
            meter[40069 + offset], meter[40070 + offset] = struct.unpack('>HH', struct.pack('>f', value))
        driver.grid_invert = True
        assert values(driver.read({}, NOW)) == {'grid_import': 5, 'grid_export': 9}


def test_fronius_asks_the_counters_only_once_a_minute():
    with inverter() as (driver, server):
        integer_meter(server)
        def asked():
            return sum(address == 40107 for _, _, address, _ in server.requests)
        for second in range(0, 60, 5):
            driver.read({}, later(second))
        assert asked() == 1
        integer_meter(server, imported=8453600)
        assert values(driver.read({}, later(60)))['grid_import'] == 8453.6 and asked() == 2


@pytest.mark.parametrize('change', [
    lambda meter: None,                                # The accumulators are 0: not implemented.
    lambda meter: meter.update({40069 + 54: 0x8000}),  # No scale.
    lambda meter: meter.update({40070: 40}),           # A model without energy.
])
def test_a_meter_without_energy_keeps_its_power_and_is_no_problem(change):
    with inverter() as (driver, server):
        driver.backup = None  # Only the meter matters here.
        change(server.meters[200])
        reading = driver.read({}, NOW)
        assert reading.counters == {} and reading.measurements['grid'].value == 1000
        assert driver.telemetry_status == []


def test_a_failing_counter_read_costs_neither_grid_nor_storage_values():
    with inverter() as (driver, server):
        driver.backup = None
        integer_meter(server)
        original = driver.grid_client.read
        def read(address, count, **options):
            if address == 40107:
                raise TimeoutError('busy meter')
            return original(address, count)
        driver.grid_client.read = read
        reading = driver.read({}, NOW)
        assert reading.counters == {} and driver.telemetry_status == []
        assert (reading.measurements['grid'].value, reading.soc, reading.charge) == (1000, 55, 1500)


def test_without_a_reachable_or_enabled_meter_there_is_no_counter():
    with inverter() as (driver, server):
        integer_meter(server)
        assert driver.read({}, NOW).counters
        server.meters.clear()
        assert driver.read({}, later(20)).counters == {}
        params = {'host': '127.0.0.1', 'port': server.server_address[1], 'grid_meter_enabled': False}
        for registry in (BATTERY_DRIVERS, INVERTER_DRIVERS):
            assert not {'grid_import', 'grid_export'} & set(registry['fronius_modbus'](None, params).counter_keys)


def test_the_older_multi_inverter_setup_and_the_pv_inverter_read_the_same_meter():
    with site() as (driver, server, _, _):
        integer_meter(server)
        assert values(driver.read({}, NOW))['grid_import'] == 8453.546
    with inverter() as (_, server):
        pv_only(server)
        integer_meter(server)
        plugin = INVERTER_DRIVERS['fronius_modbus'](None, {'host': '127.0.0.1', 'port': server.server_address[1]})
        assert values(plugin.read({}, NOW)) == {'grid_import': 8453.546, 'grid_export': 5641.723}


# Fronius PV and storage ---------------------------------------------------------------------

def channels(server, *raw, scale=-2):
    """Lifetime energy of the DC channels of model 160: two strings, charging, discharging."""
    server.registers[40069 + 5] = scale & 65535
    for index, value in enumerate(raw):
        acc32(server.registers, 40079 + index * 20 + 12, value)


def test_fronius_reads_pv_and_storage_energy_along_with_the_power():
    with inverter() as (driver, server):
        driver.read({}, NOW)
        before = len(server.requests)
        driver.read({}, later(5))
        without = len(server.requests) - before
        # Values as a GEN24 gives them, above 2^31.
        channels(server, 2613865029, 1744505713, 822542235, 760667982)
        before = len(server.requests)
        reading = driver.read({}, later(65))
        found = values(reading)
        assert found == pytest.approx({'solar': 43583.70742, 'battery_charge': 8225.42235, 'battery_discharge': 7606.67982})
        assert reading.counters['solar'].sample == later(65)
        # Only the grid meter is asked for its counters (once a minute), the inverter for nothing more.
        assert len(server.requests) - before == without + 1 and not server.writes


def test_an_unused_string_is_no_missing_counter_and_a_storage_without_energy_has_none():
    with inverter() as (driver, server):
        channels(server, 500000, 0, 0, 0)
        assert values(driver.read({}, NOW)) == {'solar': 5}


@pytest.mark.parametrize('raw, scale', [((500000, 0, 7000, 6000), -2), ((500000, 0xFFFFFFFF, 7000, 6000), -2)])
def test_a_string_that_counted_before_and_shows_nothing_leaves_the_pv_unknown_not_smaller(raw, scale):
    with inverter() as (driver, server):
        channels(server, 500000, 300000, 7000, 6000)
        assert values(driver.read({}, NOW))['solar'] == 8
        channels(server, *raw, scale=scale)
        reading = driver.read({}, later(60))
        assert values(reading) == {'battery_charge': 0.07, 'battery_discharge': 0.06}
        assert reading.measurements['solar'].value == 2000


def test_without_a_scale_there_is_no_energy_but_the_power_stays():
    with inverter() as (driver, server):
        driver.backup = None
        channels(server, 500000, 300000, 7000, 6000, scale=0x8000)
        reading = driver.read({}, NOW)
        assert reading.counters == {} and (reading.charge, reading.measurements['solar'].value) == (1500, 2000)
        assert driver.telemetry_status == []


def test_a_fronius_pv_inverter_counts_its_strings_and_the_older_group_only_the_grid():
    with inverter() as (_, server):
        pv_only(server)
        channels(server, 500000, 300000)
        params = {'host': '127.0.0.1', 'port': server.server_address[1], 'grid_meter_enabled': False}
        plugin = INVERTER_DRIVERS['fronius_modbus'](None, params)
        assert plugin.counter_keys == ('solar',) and values(plugin.read({}, NOW)) == {'solar': 8}
        # Without the model of the strings there is only power.
        pv_only(server, mppt=False)
        plugin = INVERTER_DRIVERS['fronius_modbus'](None, params)
        assert plugin.read({}, NOW).counters == {}
    with site() as (driver, server, _, _):
        integer_meter(server)
        channels(server, 500000, 300000, 7000, 6000)
        assert driver.counter_keys == ('grid_import', 'grid_export')
        assert set(values(driver.read({}, NOW))) == {'grid_import', 'grid_export'}


# Several devices ----------------------------------------------------------------------------

def test_a_mixed_site_counts_the_grid_but_no_storage_that_has_no_counter():
    extra, ha = storage()
    with inverter() as (_, server):
        integer_meter(server)
        pool = DeviceSite(ha, [primary(server), extra])
        assert pool.counter_keys == ('grid_export', 'grid_import')
        reading = pool.read(ha.rows, NOW)
        assert values(reading) == {'grid_import': 8453.546, 'grid_export': 5641.723}
        found = plugin_counters(pool, reading)
        assert found['grid_import'][0] == f'modbus:127.0.0.1:{server.server_address[1]}:1'
        # A counter is no measurement: without it every device stays available.
        available = [device['available'] for device in pool.site_summary['devices']]
        server.meters[200][40069 + 54] = 0x8000
        without = DeviceSite(ha, [primary(server), extra])
        assert without.read(ha.rows, NOW).counters == {}
        assert [device['available'] for device in without.site_summary['devices']] == available == [True, True]


def test_wallboxes_are_summed_only_while_every_one_of_them_counts():
    def box(name, kwh, seconds=0, keys=('car',)):
        counters = {} if kwh is None else {'car': Measurement(kwh, later(-seconds))}
        return SimpleNamespace(counter_keys=keys, device_key=name), SimpleNamespace(counters=counters), ''
    assert fleet_counters([box('a', 10.), box('b', 5., 30)], {}, NOW) == {'car': ('a+b', Measurement(15., later(-30)))}
    # One is away for now: the sum is unknown, not smaller.
    assert fleet_counters([box('a', 10.), box('b', None)], {}, NOW) == {'car': ('a+b', None)}
    # One never counts: the fleet has no counter.
    assert fleet_counters([box('a', 10.), box('b', None, keys=())], {}, NOW) == {} == fleet_counters([], {}, NOW)


def test_a_plugin_without_counters_offers_none():
    assert plugin_counters(SimpleNamespace(), BatteryReading(50, 0, 0)) == {}
