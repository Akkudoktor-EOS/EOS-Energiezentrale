"""Koyoe hybrid inverters: measurements over a local emulator of the RS485 gateway; nothing is ever written."""
import pytest
from helpers.common import NOW
from helpers.koyoe_modbus import VALUES, koyoe

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import koyoe_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import (
    ModbusError,
)
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand,
    BatteryNameplate,
    UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError,
    PluginParameterError,
    brief_device_failure,
)


def powers(reading):
    """Battery (output positive) and all other powers of a reading."""
    battery = None if reading.discharge is None else reading.discharge - reading.charge
    return {'battery': battery, **{key: item.value for key, item in reading.measurements.items()}}


def test_a_reading_has_the_scales_and_signs_of_the_energiezentrale():
    with koyoe() as (driver, _):
        reading = driver.read({}, NOW)
    assert reading.soc == 55.2
    assert powers(reading) == {'battery': 2100, 'solar': 3000, 'inverter_ac': 4900, 'grid': 400, 'house_total': 5300}
    assert {reading.soc_sample, reading.charge_sample, reading.discharge_sample} == {NOW}


@pytest.mark.parametrize('current,sign,battery', [
    (50, 'discharging_positive', 2100), (65486, 'discharging_positive', -2100),
    (50, 'charging_positive', -2100), (65486, 'charging_positive', 2100),
])
def test_the_user_says_which_way_the_battery_power_counts(current, sign, battery):
    with koyoe(battery_power_sign=sign) as (driver, server):
        server.values[30301] = [current]
        assert powers(driver.read({}, NOW))['battery'] == battery


@pytest.mark.parametrize('words,sign,grid', [
    ([0, 400], 'import_positive', 400), ([65535, 65136], 'import_positive', -400),
    ([0, 400], 'export_positive', -400), ([65535, 65136], 'export_positive', 400),
])
def test_the_user_says_which_way_the_grid_power_counts(words, sign, grid):
    with koyoe(grid_power_sign=sign) as (driver, server):
        server.values[30167] = words
        assert powers(driver.read({}, NOW))['grid'] == grid


@pytest.mark.parametrize('ac', [[0, 1500], [65535, 64036]])
@pytest.mark.parametrize('pv,current,expected', [(0, 40, 1500), (0, 65496, -1500), (3300, 65496, 1500)])
def test_the_ac_power_goes_the_way_pv_and_battery_say(ac, pv, current, expected):
    with koyoe() as (driver, server):
        server.values.update({30163: [0, pv], 30301: [current], 30181: ac})
        assert powers(driver.read({}, NOW))['inverter_ac'] == expected


@pytest.mark.parametrize('address,words,missing', [
    (30303, [65535], {'battery_soc'}), (30302, [65535], {'battery_charge', 'battery_discharge'}),
    (30302, [0], {'battery_soc', 'battery_charge', 'battery_discharge'}), (30163, [65535, 65535], {'solar'}),
    (30167, [32767, 65535], {'grid'}), (30181, [32767, 65535], {'inverter_ac'}),
    (30214, [65535, 65535], {'house_total'}), (30301, [900], {'battery_charge', 'battery_discharge'}),
    (30301, [601], {'battery_charge', 'battery_discharge'}), (30301, [64935], {'battery_charge', 'battery_discharge'}),
    (30302, [1499], {'battery_charge', 'battery_discharge'}), (30302, [7501], {'battery_charge', 'battery_discharge'}),
    (30163, [0, 60001], {'solar'}), (30181, [0, 30001], {'inverter_ac'}), (30181, [65535, 35535], {'inverter_ac'}),
    (30167, [1, 34465], {'grid'}), (30214, [1, 34465], {'house_total'}),
    # The word for "not available" and a register this inverter does not have.
    *((address, [*[0] * high, 65535], {key}) for address, high, key in (
        (30163, 1, 'solar'), (30167, 1, 'grid'), (30181, 1, 'inverter_ac'), (30214, 1, 'house_total'))),
    *((address, None, keys) for address, keys in (
        (30302, {'battery_charge', 'battery_discharge'}), (30301, {'battery_charge', 'battery_discharge'}),
        (30163, {'solar'}), (30167, {'grid'}), (30181, {'inverter_ac'}), (30214, {'house_total'}))),
])
def test_a_value_the_inverter_does_not_have_is_missing_and_named(address, words, missing):
    with koyoe() as (driver, server):
        driver.read({}, NOW)
        server.values[address] = words
        reading = driver.read({}, NOW)
        problems = driver.connection.problems
        assert set(problems) == missing
        # The register that is to blame, and whether it said nothing or something impossible.
        said_nothing = words is None or words[-1] == 65535 and words[0] in (0, 65535) and words != [32767, 65535]
        assert {(problem['address'], problem['reason']) for problem in problems.values()} == {
            (address, 'not_reported' if said_nothing else 'out_of_range')}
        assert {key: problem['max_age_s'] for key, problem in problems.items()} == {
            key: 45 if key in ('solar', 'grid') else 120 for key in missing}
        assert driver.connection.diagnostics['failure'] is None
        server.values.update(VALUES)
        driver.connection.absent.clear()
        driver.read({}, NOW)
        assert not driver.connection.problems
    assert (reading.soc is None) == ('battery_soc' in missing)
    assert (reading.charge is None) == ('battery_charge' in missing)
    # Without PV or battery the direction of the AC power is not known.
    unknown = missing | ({'inverter_ac'} if missing & {'solar', 'battery_charge'} else set())
    assert {key for key, item in reading.measurements.items() if item.value is None} == unknown - {
        'battery_soc', 'battery_charge', 'battery_discharge'}


@pytest.mark.parametrize('unknown', [30163, 30301])
def test_no_ac_power_needs_no_direction(unknown):
    with koyoe() as (driver, server):
        server.values.update({30181: [0, 0], unknown: None})
        assert powers(driver.read({}, NOW))['inverter_ac'] == 0


@pytest.mark.parametrize('pv,battery,ac,expected', [
    # Charging takes nearly all of the PV power and the losses the rest: the inverter draws from the grid.
    (2120, -2100, 100, -100),
    # Night, battery empty: it draws what it needs for itself, at any size.
    (0, 0, 30, -30), (0, 0, 300, -300),
    # Measured a little more than PV and battery give: still an output.
    (1500, 0, 1520, 1520), (3000, -2400, 400, 400),
    # Neither fits better, or only the assumed losses say that it draws.
    (2400, -2100, 200, None), (2100, -1900, 150, None), (10000, -9500, 200, None), (2120, -2100, 101, None),
    # The same with a power so small that the direction hardly matters.
    (2350, -2100, 100, 100),
])
def test_the_ac_power_counts_the_losses_and_is_not_guessed(pv, battery, ac, expected):
    assert plugin.ac_power(ac, pv, battery) == plugin.ac_power(-ac, pv, battery) == expected


def test_a_power_of_minus_one_watt_is_a_value():
    with koyoe() as (driver, server):
        server.values[30167] = [65535, 65535]
        assert powers(driver.read({}, NOW))['grid'] == -1


@pytest.mark.parametrize('charge, soc', [(0, 0), (138, 55.2)])
def test_a_missing_voltage_alone_is_no_empty_answer(charge, soc):
    with koyoe() as (driver, server):
        server.values.update({30303: [charge], 30302: None})
        assert driver.read({}, NOW).soc == soc


def test_a_state_of_charge_refused_once_is_asked_for_again():
    with koyoe() as (driver, server):
        driver.read({}, NOW)
        server.values[30303] = None
        reading = driver.read({}, NOW)
        assert reading.soc is None and powers(reading)['battery'] == 2100
        assert set(driver.connection.problems) == {'battery_soc'}
        server.values.update(VALUES)
        assert driver.read({}, NOW).soc == 55.2


@pytest.mark.parametrize('grid,house,meter', [
    ([0, 400], [0, 5300], True), ([65535, 65136], [0, 5300], True), ([0, 0], [0, 5300], None), ([0, 400], [0, 0], None),
    (None, [0, 5300], None), ([0, 400], [65535, 65535], None),
    # Values that are not taken as a measurement later either.
    ([32767, 65535], [0, 5300], None), ([0, 400], [32767, 65535], None),
])
def test_the_inverter_says_whether_it_measures_the_house(grid, house, meter):
    with koyoe() as (driver, server):
        server.values.update({30167: grid, 30214: house})
        assert driver.nameplate() == BatteryNameplate(hybrid=True, grid_meter=meter)
        assert not driver.connection.client.connected
    with koyoe(grid_meter_enabled=False) as (driver, _):
        assert driver.nameplate().grid_meter is None


def test_an_empty_battery_is_not_a_missing_one():
    with koyoe() as (driver, server):
        server.values[30303] = [0]
        assert driver.read({}, NOW).soc == 0


def test_without_its_grid_meter_only_the_values_of_the_inverter_are_read():
    with koyoe(grid_meter_enabled=False) as (driver, server):
        assert set(powers(driver.read({}, NOW))) == {'battery', 'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys)
        assert not {30167, 30214} & {address for _, address, _ in server.requests}


@pytest.mark.parametrize('change', [{30303: [251]}, {30303: None}, {30146: [100]}, {30146: [7000]}, {30146: None}])
def test_another_device_is_refused_and_the_register_named(change):
    with koyoe() as (driver, server):
        server.values.update(change)
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'
        assert not brief_device_failure(failure.value)
        assert driver.connection.diagnostics['failure']['address'] == next(iter(change))


def test_a_power_cut_is_no_other_device():
    with koyoe() as (driver, server):
        server.values[30146] = [0]
        assert driver.read({}, NOW).soc == 55.2
    with koyoe() as (driver, server):
        # Nor with an empty battery, which has a voltage all the same.
        server.values.update({30303: [0], 30146: [0]})
        assert driver.read({}, NOW).soc == 0


@pytest.mark.parametrize('voltage', [[0], [65535], None])
def test_an_empty_answer_is_a_brief_failure(voltage):
    with koyoe() as (driver, server):
        server.values.update({30303: [0], 30146: [0], 30302: voltage})
        with pytest.raises(DeviceReadError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)
        server.values.update(VALUES)
        assert driver.read({}, NOW).soc == 55.2
        # The identity is known by now: an answer of nothing but zeros is no measurement all the same.
        server.values.update({address: [0] * len(words) for address, words in VALUES.items()})
        with pytest.raises(DeviceReadError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value) and not driver.connection.problems


def test_a_gateway_without_its_inverter_is_a_brief_failure():
    with koyoe(unit=1) as (driver, _):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)


def test_the_plugin_is_only_read():
    with koyoe() as (driver, server):
        driver.read({}, NOW)
        for command in (BatteryCommand('limits', 1000, 1000), BatteryCommand('block_discharge', 1000, 0),
                        BatteryCommand('grid_charge', 1000)):
            with pytest.raises(UnsupportedFeature):
                driver.apply(command, {})
        driver.release({})
        assert {function for function, _, _ in server.requests} == {3}


def test_the_inverter_gets_half_a_second_between_two_requests():
    driver = BATTERY_DRIVERS['koyoe_modbus'](None, {
        'host': '192.0.2.10', 'battery_power_sign': 'charging_positive', 'grid_power_sign': 'import_positive'})
    client = driver.connection.client
    assert (client.pause, driver.device_key) == (0.5, 'modbus:192.0.2.10:502:247')


@pytest.mark.parametrize('field', ['battery_power_sign', 'grid_power_sign'])
def test_the_setup_has_to_say_both_directions(field):
    given = {'host': '192.0.2.10', 'battery_power_sign': 'charging_positive', 'grid_power_sign': 'import_positive'}
    with pytest.raises(PluginParameterError):
        BATTERY_DRIVERS['koyoe_modbus'](None, {**given, field: ''})
    del given[field]
    with pytest.raises(PluginParameterError):
        BATTERY_DRIVERS['koyoe_modbus'](None, given)
