"""Solakon ONE: measurements over a local Modbus TCP emulator; nothing is ever written."""
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.failures import PluginParameterError

from helpers.common import NOW
from helpers.solakon_modbus import solakon


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, address):
    return sum(1 for _, start, _ in server.requests if start == address)


def test_battery_pv_ac_grid_and_house_are_read_in_canonical_units():
    with solakon() as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (55, 300, 0)
        assert watts(value) == {'solar': 900, 'inverter_ac': 500, 'grid': 250, 'house_total': 750}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not driver.telemetry_status


def test_a_negative_battery_power_is_discharging_and_a_negative_meter_is_export():
    with solakon() as (driver, server):
        server.long(39237, -700)
        server.long(39118, 0)
        server.long(39134, 680)
        server.long(38814, -1305)
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == (0, 700)
        assert watts(value) == {'solar': 0, 'inverter_ac': 680, 'grid': -130.5, 'house_total': 549.5}


def test_charging_from_the_grid_is_a_negative_ac_power():
    with solakon() as (driver, server):
        server.long(39134, -800)
        server.long(38814, 11000)
        assert watts(driver.read({}, NOW))['inverter_ac'] == -800
        assert watts(driver.read({}, NOW))['house_total'] == 300


@pytest.mark.parametrize('status,mode', [(0, 'grid'), (1, 'backup'), (0x10000, 'grid'), (0x10001, 'backup')])
def test_only_the_island_bit_means_backup_power(status, mode):
    with solakon() as (driver, server):
        server.long(39065, status)
        supply = driver.read({}, NOW).power_supply
        assert (supply.mode, supply.sample) == (mode, NOW)


def test_the_grid_is_only_read_when_its_meter_is_used():
    with solakon(grid_meter_enabled=False) as (driver, server):
        assert watts(driver.read({}, NOW)) == {'solar': 900, 'inverter_ac': 500}
        assert asked(server, 38801) == 0 and not driver._source_problems


def test_a_meter_that_is_not_connected_is_missing_never_zero():
    with solakon() as (driver, server):
        server.registers[38801] = 0
        server.long(38814, 0)
        value = driver.read({}, NOW)
        assert value.soc == 55
        assert watts(value) == {'solar': 900, 'inverter_ac': 500, 'grid': None, 'house_total': None}
        assert driver._source_problems['grid']['address'] == 38801


def test_a_failed_meter_request_keeps_battery_and_pv_and_recovers():
    with solakon() as (driver, server):
        server.errors[38801] = 4
        value = driver.read({}, NOW)
        assert value.soc == 55 and watts(value)['solar'] == 900 and watts(value)['grid'] is None
        assert driver._source_problems['grid']['address'] == 38801
        details = driver.telemetry_status[0]['details']
        assert (details['stage'], details['exception_code']) == ('grid', 4)
        server.errors.clear()
        assert watts(driver.read({}, NOW))['grid'] == 250 and not driver.telemetry_status


def test_an_implausible_house_sum_is_reported_not_shown():
    with solakon() as (driver, server):
        server.long(38814, -20000)
        value = driver.read({}, NOW)
        assert watts(value)['grid'] == -2000 and watts(value)['house_total'] is None
        assert driver._source_problems['house_total']['reason'] == 'out_of_range'


@pytest.mark.parametrize('change,missing', [
    (lambda server: server.registers.update({39424: 101}), {'battery_soc'}),
    (lambda server: server.registers.update({39424: 0xFFFF}), {'battery_soc'}),
    (lambda server: server.long(39237, 0x7FFFFFFF), {'battery_charge', 'battery_discharge'}),
    (lambda server: server.registers.update({39227: 0, 39424: 0}), {'battery_soc', 'battery_charge', 'battery_discharge'}),
    (lambda server: server.long(39118, -5), {'solar'}),
    (lambda server: server.long(39134, 0x7FFFFFFF), {'inverter_ac', 'house_total'}),
    (lambda server: server.long(38814, 0x7FFFFFFF), {'grid', 'house_total'})],
    ids=['soc-over-100', 'soc-not-set', 'battery-power', 'no-battery-voltage', 'pv', 'ac', 'grid'])
def test_an_invalid_value_is_missing_and_the_others_stay(change, missing):
    with solakon() as (driver, server):
        change(server)
        value = driver.read({}, NOW)
        found = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge,
                 'battery_discharge': value.discharge}
        assert {key for key, item in found.items() if item is None} == missing
        assert set(driver._source_problems) == missing


@pytest.mark.parametrize('address,stage', [(30000, 'identity'), (39063, 'inverter'), (39227, 'battery_power'),
                                           (39424, 'battery_soc')])
def test_a_rejected_block_names_its_registers_and_the_next_read_recovers(address, stage):
    with solakon() as (driver, server):
        server.errors[address] = 6
        with pytest.raises(ModbusError): driver.read({}, NOW)
        details = driver.telemetry_status[0]['details']
        assert (details['address'], details['stage'], details['exception_code']) == (address, stage, 6)
        server.errors.clear()
        assert driver.read({}, NOW).soc == 55 and not driver.telemetry_status


def test_a_timeout_is_an_error_without_the_address_of_the_device_in_the_log(caplog):
    with solakon() as (driver, _):
        with patch.object(driver.client, 'read', side_effect=TimeoutError('private-host')), \
                pytest.raises(TimeoutError):
            driver.read({}, NOW)
        assert 'private-host' not in caplog.text and '127.0.0.1' not in caplog.text


@pytest.mark.parametrize('model', ['WF3000M(800)', 'H3-10.0-Smart', ''])
def test_another_device_is_refused_before_its_values_are_read(model):
    with solakon(model) as (driver, server):
        with pytest.raises(ModbusError) as failure: driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'
        assert [address for _, address, _ in server.requests] == [30000]


def test_both_known_model_names_are_a_solakon_one():
    with solakon('WF2000M') as (driver, _):
        assert driver.read({}, NOW).soc == 55


def test_the_model_is_checked_once_and_again_on_a_later_connection():
    with solakon() as (driver, server):
        for _ in range(3): driver.read({}, NOW)
        driver.close()
        # A dropped connection opened again at once is the same device.
        driver.read({}, NOW)
        assert asked(server, 30000) == 1
        driver.close()
        server.name('WF3000M(800)')
        with patch.object(modbus_device, 'IDENTITY_RECHECK_S', 0), pytest.raises(ModbusError):
            driver.read({}, NOW)
        # A refused device is asked again, also over the same connection.
        with pytest.raises(ModbusError): driver.read({}, NOW)
        assert asked(server, 30000) == 3


@pytest.mark.parametrize('mode', ['limits', 'block_discharge', 'grid_charge', 'grid_discharge'])
def test_no_command_and_no_release_ever_reaches_the_device(mode):
    with solakon() as (driver, server):
        with pytest.raises(UnsupportedFeature): driver.apply(BatteryCommand(mode, 500, 500), {})
        driver.release({})
        assert server.requests == []


def test_reading_uses_only_read_requests_and_never_the_sunspec_block():
    with solakon() as (driver, server):
        driver.read({}, NOW)
        assert {function for function, _, _ in server.requests} == {3}
        assert all(address + count <= 40000 for _, address, count in server.requests)


@pytest.mark.parametrize('wrong,parameter', [({'host': 'http://private-host'}, 'host'), ({'port': 0}, 'port'),
                                             ({'port': 502.5}, 'port'), ({'unit_id': 248}, 'unit_id')])
def test_an_invalid_connection_names_its_field(wrong, parameter):
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['solakon_modbus'](None, {'host': 'solakon.local', **wrong})
    assert failure.value.parameter == parameter


def test_the_device_list_reads_a_solakon_as_storage_and_grid_source_without_control():
    with solakon() as (_, server):
        site = DeviceSite(None, [{'id': 'one', 'name': 'ONE', 'kind': 'battery', 'plugin': 'solakon_modbus',
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1]}, 'charge_w': 1200,
            'discharge_w': 800, 'capacity_wh': 2000, 'grid_source': True}])
        value = site.read({}, NOW)
        assert value.soc == 55 and watts(value)['house_total'] == 750
        assert value.power_supply.mode == 'grid'
        assert not any((site.features.charge_limit, site.features.discharge_limit, site.features.grid_charge,
                        site.features.grid_discharge))
        site.close()
