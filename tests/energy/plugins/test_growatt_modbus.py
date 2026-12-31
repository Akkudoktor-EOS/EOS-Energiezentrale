"""Growatt SPH inverters: register profile over a local Modbus TCP emulator. The plugin only reads."""
import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite, DuplicateDevice
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryFeatures, UnsupportedFeature,
)

from helpers.common import NOW
from helpers.growatt_modbus import DEVICE_CODE, LEVEL, STATE, VOLTAGE, growatt, words


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


@pytest.mark.parametrize('solar,battery,house,ac,grid', [
    (3000, 2000, 500, 1000, -500), (0, -700, 1700, 700, 1000), (0, 4000, 1000, -4000, 5000), (0, 0, 300.5, 0, 300.5),
    (9000, -1000, 200, 10000, -9800)], ids=['surplus', 'evening', 'grid charging', 'night', 'more than one word'])
def test_every_power_has_the_common_sign(solar, battery, house, ac, grid):
    with growatt(solar, battery, house) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, max(0, battery), max(0, -battery))
        assert watts(value) == {'solar': solar, 'inverter_ac': ac, 'grid': grid, 'house_total': house}
        assert not driver._source_problems


def test_the_inverter_gets_its_pause_between_two_requests_and_few_of_them():
    with growatt() as (driver, server):
        for _ in range(3):
            driver.read({}, NOW)
        # Firmware once, then two blocks each time.
        assert server.functions == [3] + 3 * [4, 4]


@pytest.mark.parametrize('state,supply', [(5, 'grid'), (6, 'grid'), (0, 'grid'), (7, 'backup'), (8, 'backup')])
def test_backup_operation_is_reported(state, supply):
    with growatt() as (driver, server):
        server.inputs[STATE] = state
        assert driver.read({}, NOW).power_supply.mode == supply


BATTERY = {'battery_soc', 'battery_charge', 'battery_discharge'}


@pytest.mark.parametrize('registers,soc,missing', [
    ({LEVEL: 0, VOLTAGE: 0}, None, BATTERY), ({LEVEL: 0}, 0, set()), ({LEVEL: 101}, None, {'battery_soc'}),
    ({1011: 0xFFFF, 1012: 0xFFFF}, 50, BATTERY - {'battery_soc'}), ({1: 0xFFFF, 2: 0xFFFF}, 50, {'solar'}),
    (dict(zip((1021, 1022), words(-300))), 50, {'grid', 'inverter_ac', 'house_total'})],
    ids=['no battery', 'empty battery', 'level', 'battery power', 'pv power', 'negative import'])
def test_a_value_that_cannot_be_is_missing_and_the_rest_is_still_read(registers, soc, missing):
    with growatt() as (driver, server):
        server.inputs.update(registers)
        value = driver.read({}, NOW)
        assert value.soc == soc and (value.charge is None) == ('battery_charge' in missing)
        assert {key for key, item in watts(value).items() if item is None} == missing - BATTERY
        assert set(driver._source_problems) == missing


def test_without_a_meter_grid_and_house_are_unknown_instead_of_zero():
    with growatt(meter=False) as (driver, server):
        value = driver.read({}, NOW)
        assert watts(value) == {'solar': 3000, 'inverter_ac': None, 'grid': None, 'house_total': None}
        assert (value.soc, value.charge) == (50, 2000)
        server.meter = True
        server.balance(3000, 2000, 500)
        assert watts(driver.read({}, NOW))['grid'] == -500 and not driver._source_problems


def test_the_grid_meter_can_be_left_to_another_device():
    with growatt(grid_meter_enabled=False) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 3000, 'inverter_ac': 1000}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)


@pytest.mark.parametrize('name,code', [('RAA0', None), ('RA1.0', None), ('YA1.0', None), ('SPH', None), ('ZZ9', 3504),
                                       ('ZZ9', 3601)])
def test_the_sph_series_is_recognized_by_firmware_or_device_code(name, code):
    with growatt(name=name, code=code) as (driver, _):
        assert driver.read({}, NOW).soc == 50


@pytest.mark.parametrize('name,code', [('RH1.0', 3735), ('AL1.0', None), ('', 0)], ids=['SPA', 'MIN TL-XH', 'nothing'])
@pytest.mark.parametrize('error', [None, 'silent', 2])
def test_another_inverter_is_not_read(name, code, error):
    with growatt(name=name, code=code) as (driver, server):
        if error is not None:
            server.errors[DEVICE_CODE] = error
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and 4 not in server.functions


def test_the_same_inverter_cannot_be_added_twice():
    rows = [{'id': key, 'name': key, 'kind': 'battery', 'plugin': 'growatt_modbus', 'capacity_wh': 10000,
             'parameters': {'host': host}} for key, host in (('a', 'hybrid.local'), ('b', 'HYBRID.local'))]
    with pytest.raises(DuplicateDevice):
        DeviceSite(None, rows)


def test_the_inverter_is_never_written_and_offers_no_control():
    with growatt() as (driver, server):
        assert driver.features == BatteryFeatures(False, False, False)
        for mode in ('limits', 'block_discharge', 'grid_charge', 'grid_discharge'):
            with pytest.raises(UnsupportedFeature):
                driver.apply(BatteryCommand(mode, 1000, 1000), {})
        driver.release({})
        assert not server.functions and not driver.limits_held
        assert not {'remote_control', 'grid_charge_supported'} & {field.key for field in driver.configuration}
