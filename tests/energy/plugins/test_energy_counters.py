"""Energy counters of device plugins: read rarely, optional, and never a reason to lose a measurement."""
from datetime import timedelta
import logging
import struct
from types import SimpleNamespace

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS, INVERTER_DRIVERS
from custom_components.eos_energiezentrale.energy.measurements.plugin_counters import fleet_counters, plugin_counters
from custom_components.eos_energiezentrale.energy.sdk import BatteryReading, Measurement, PluginContractError
from custom_components.eos_energiezentrale.energy.sdk.energy_counters import (
    COUNTER_INTERVAL_S, COUNTER_RETRY_S, CounterPoll, checked_counters,
)

from helpers.common import NOW
from helpers.fronius_modbus import inverter
from helpers.fronius_site import pv_only, site
from helpers.nrgkick import api
from helpers.plugins import primary, storage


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
    assert poll.read(later(failed + COUNTER_RETRY_S - 1), collect) == {} and len(calls) == 2
    assert poll.read(later(failed + COUNTER_RETRY_S), collect) == {}
    again = later(failed + 2 * COUNTER_RETRY_S)
    assert poll.read(again, collect) == {'car': Measurement(14., again)}
    messages = [record.getMessage() for record in caplog.records if 'Energy counters' in record.getMessage()]
    assert messages == ['Energy counters not readable: plugin=box exception=TimeoutError',
                        'Energy counters readable again: plugin=box']
    # A clock set back does not stop the counters.
    assert poll.read(NOW, collect)['car'].sample == NOW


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
        def read(address, count):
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
