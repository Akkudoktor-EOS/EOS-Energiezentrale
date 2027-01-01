"""Anker SOLIX storages: measurements, resting and releasing over a local Modbus TCP emulator."""
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import anker_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import kept_settings, modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    DeviceReadError, GridChargeUnavailable, PluginParameterError, brief_device_failure, pauses_control,
)

from helpers.anker_modbus import MODE, POWER, anker, restarted
from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.storage_group import storage_group

SETTLE_S = plugin.AnkerSettings.SETTLE_S
FREE, REST = BatteryCommand('limits', 2500, 2500), BatteryCommand('limits')
HOLD = BatteryCommand('block_discharge', 2500, 0)
RESTED, FREED = [(MODE, 3), (POWER, 0)], [(POWER, 0), (MODE, 0)]
CONTROL = {'remote_control': True, 'battery_max_charge_w': 2500, 'battery_max_discharge_w': 2500}


def needing(watts, command=HOLD):
    """The command with what the house needs beyond its PV power."""
    return BatteryCommand(command.mode, command.charge_w, command.discharge_w, net_demand_w=watts)


@contextmanager
def controlled(model='max_ac', **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]
    options = {'grid_meter_enabled': False, **CONTROL, **options}
    with anker(model, **options) as (driver, server):
        rig = SimpleNamespace(driver=driver, server=server)

        def send(command, later=6):
            """The command ``later`` seconds after the last action, so that nothing read before counts any more."""
            outage(later)
            server.writes.clear()
            rig.driver.apply(command, {})
            return list(server.writes)

        def release(later=6):
            outage(later)
            server.writes.clear()
            rig.driver.release({})
            return list(server.writes)

        def wait(seconds, command=None, step=30):
            """Let time pass with a reading every ``step`` seconds, and the command again."""
            for _ in range(0, seconds, step):
                now[0] += step
                server.tick(step)
                rig.driver.read({}, NOW)
                if command is not None:
                    rig.driver.apply(command, {})

        def outage(seconds):
            now[0] += seconds
            server.tick(seconds)

        def restart(**changed):
            rig.driver = restarted(server, rig.driver, **{'grid_meter_enabled': False, **CONTROL, **changed})
            return rig.driver

        rig.send, rig.release, rig.wait, rig.restart, rig.outage = send, release, wait, restart, outage
        with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
                patch.object(kept_settings, 'monotonic', side_effect=lambda: now[0]):
            yield rig
        rig.driver.close()


# Settings

@pytest.mark.parametrize('field', ['battery_max_charge_w', 'battery_max_discharge_w'])
def test_the_control_needs_the_powers_of_the_battery(field):
    def built(value, control=True):
        return BATTERY_DRIVERS['anker_modbus'](None, {**CONTROL, 'host': 'anker.local', 'remote_control': control,
                                                      field: value})
    assert built(100) and built(15000) and built(None, False).power_limits({}) is None
    for wrong in (None, '', 0, 99, 15001):
        with pytest.raises(PluginParameterError) as failure:
            built(wrong)
        assert failure.value.parameter == field


def test_without_control_nothing_is_offered_or_written():
    with anker(need=600) as (driver, server):
        defaults = {field.key: field.default for field in driver.configuration}
        assert not defaults['remote_control']
        assert driver.read({}, NOW).discharge == 600 and driver.power_limits({}) is None
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        driver.release({})
        assert not server.writes


# Reading

@pytest.mark.parametrize('model,solar', [('max_ac', 0), ('solarbank_4', 900), ('x1', 900)])
@pytest.mark.parametrize('need,charge,discharge,grid', [(900, 0, 900, 0), (-800, 800, 0, 0), (3000, 0, 2500, 500)])
def test_the_powers_have_the_word_order_of_the_model_and_the_common_signs(model, solar, need, charge, discharge, grid):
    with anker(model, need=3000, solar=solar, soc=63) as (driver, server):
        driver.read({}, NOW)
        server.need = need
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (63, charge, discharge)
        measured = {key: item.value for key, item in value.measurements.items()}
        assert measured == {'solar': solar, 'inverter_ac': solar + discharge - charge, 'grid': grid,
                            'house_total': need + solar if need + solar >= 0 else None}
        assert {item.sample for item in value.measurements.values() if item.value is not None} == {NOW}
        assert not driver._source_problems and value.soc_sample == value.charge_sample == NOW


def test_standby_and_a_fault_say_nothing_new_about_the_grid():
    with anker() as (driver, server):
        # State of the storage, what counts then, and how many seconds old this report is.
        for turn, (state, supply, age) in enumerate((
                (3, None, 0), (7, 'unknown', None), (3, 'unknown', None),
                (1, 'grid', 0), (3, 'grid', 0), (4, 'grid', 50), (2, 'backup', 0),
                (3, 'backup', 50), (4, 'backup', 100), (3, 'unknown', None), (2, 'backup', 0), (1, 'grid', 0),
                # A state that is not documented may be a power cut.
                (7, 'unknown', None), (3, 'unknown', None), (1, 'grid', 0))):
            server.state = state
            # Also when the storage is identified again.
            driver.connection.identified = None
            now = NOW + timedelta(seconds=50 * turn)
            reading = driver.read({}, now).power_supply
            reported = None if age is None else now - timedelta(seconds=age)
            assert (reading and (reading.mode, reading.sample)) == (supply and (supply, reported))


@pytest.mark.parametrize('state,gap,supply,age', [
    (3, 110, 'grid', 0), (4, 110, 'grid', 110),
    # Anker does not say that a storage without the grid is never in standby.
    (3, 130, 'unknown', None), (4, 130, 'unknown', None), (1, 130, 'grid', 0)])
def test_standby_only_confirms_a_grid_that_was_reported_shortly_before(state, gap, supply, age):
    with anker() as (driver, server):
        driver.read({}, NOW)
        server.state = state
        for seconds in (gap, gap + 5):
            now = NOW + timedelta(seconds=seconds)
            reading = driver.read({}, now).power_supply
            if state == 4 and age is not None:
                age = seconds
            assert (reading.mode, reading.sample) == (supply, None if age is None else now - timedelta(seconds=age))


def test_a_power_cut_is_reported_although_a_measurement_fails():
    with anker('x1') as (driver, server):
        driver.read({}, NOW)
        server.errors[10183] = 6
        with pytest.raises(ModbusError):
            driver.read({}, NOW + timedelta(seconds=5))
        server.state, now = 2, NOW + timedelta(seconds=10)
        value = driver.read({}, now)
        assert value.soc is None and (value.power_supply.mode, value.power_supply.sample) == ('backup', now)


def test_only_a_power_cut_pauses_the_control_until_the_grid_is_reported_again():
    with temporary_project_directory() as directory, anker() as (driver, server):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        # The whole way of the reading, as with a storage that was set up.
        config.battery = DeviceSite(ha, [{
            'id': 'anker', 'name': 'Anker', 'kind': 'battery', 'plugin': 'anker_modbus', 'capacity_wh': 7000,
            'charge_w': 2500, 'discharge_w': 2500, 'grid_source': True,
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1]}}])
        app = Controller(ha, config)
        app.external_eos_polling, app.sync_battery_limits = True, Mock()
        paused = []
        for minute, state in enumerate((3, 1, 3, 3, 3, 4, 2, 3, 3, 3, 4, 1)):
            server.state, now = state, NOW + timedelta(minutes=minute)
            ha.states.return_value = ControllerCase.states(when=now)
            app.tick(now, 60 * minute)
            paused.append(app.backup_paused)
        config.battery.close()
        assert paused == [False] * 6 + [True] * 5 + [False]


def test_the_power_dock_is_read_but_not_controlled():
    with controlled('power_dock', need=300, solar=200) as rig:
        value = rig.driver.read({}, NOW)
        assert (value.discharge, value.measurements['solar'].value) == (300, 200)
        with pytest.raises(ModbusError) as failure:
            rig.send(FREE)
        assert failure.value.reason == 'device_identity' and not rig.server.writes


def test_the_grid_power_is_missing_until_the_device_has_shown_a_meter():
    with anker(need=3000) as (driver, server):
        # An impossible value does not show a meter either.
        for server.metered, impossible in ((True, 200000), (False, None)):
            server.forced = impossible and -impossible
            value = driver.read({}, NOW)
            assert value.measurements['grid'].value is None and value.measurements['house_total'].value is None
            assert 'grid' in driver._source_problems
        assert set(driver._source_problems) == {'grid'}
        server.metered = True
        assert driver.read({}, NOW).measurements['grid'].value == 500
        server.need = 400
        for empty in (0, 1):
            # The meter stays known when the storage is identified again.
            server.stale[10090], driver.connection.identified = empty, None
            if empty:
                with pytest.raises(DeviceReadError):
                    driver.read({}, NOW)
            assert driver.read({}, NOW).measurements['grid'].value == 0 and not driver._source_problems
        server.model, driver.connection.identified = 'solarbank_4', None
        assert driver.read({}, NOW).measurements['grid'].value is None


def test_a_storage_without_pv_inputs_has_no_pv_power_whatever_its_register_says():
    with anker('max_ac', solar=500) as (driver, _):
        assert driver.read({}, NOW).measurements['solar'].value == 0


def test_without_the_grid_meter_no_grid_power_is_reported():
    with anker(need=3000, grid_meter_enabled=False) as (driver, _):
        assert set(driver.read({}, NOW).measurements) == {'solar', 'inverter_ac'} and not driver._source_problems


@pytest.mark.parametrize('change,missing', [
    ({'soc': 101}, {'battery_soc'}),
    ({'forced': 200000}, {'battery_charge', 'battery_discharge', 'inverter_ac', 'grid'})])
def test_an_impossible_value_is_missing_and_named(change, missing):
    with anker(need=3000) as (driver, server):
        vars(server).update(change)
        value = driver.read({}, NOW)
        assert set(driver._source_problems) == missing
        assert (value.soc is None) == ('battery_soc' in missing)
        assert (value.charge is None) == ('battery_charge' in missing)


@pytest.mark.parametrize('register', [10090, 10000])
def test_an_answer_of_zeros_is_a_brief_failure(register):
    with anker(need=100) as (driver, server):
        server.stale[register] = 1
        with pytest.raises(DeviceReadError) as failure:
            driver.read({}, NOW)
        assert brief_device_failure(failure.value)
        assert driver.read({}, NOW).discharge == 100


@pytest.mark.parametrize('model,refused', [('smart_plug', None), ('max_ac', 2)])
def test_another_device_is_not_read(model, refused):
    with anker(model) as (driver, server):
        server.errors[10090] = refused
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


@pytest.mark.parametrize('model,hybrid', [('max_ac', False), ('solarbank_4', True), ('x1', None), ('power_dock', None)])
@pytest.mark.parametrize('need,metered', [(3000, True), (0, None)])
def test_the_storage_says_its_size_and_whether_it_measures_the_grid_but_no_power(model, hybrid, need, metered):
    with anker(model, need=need) as (driver, _):
        plate = driver.nameplate()
        assert (plate.capacity_wh, plate.hybrid, plate.grid_meter) == (7200, hybrid, metered)
        assert plate.charge_w is None and plate.discharge_w is None


# Resting and releasing

@pytest.mark.parametrize('model', ['max_ac', 'solarbank_4', 'x1'])
def test_the_storage_rests_while_it_must_not_discharge_and_then_regulates_itself_again(model):
    with controlled(model, need=600) as rig:
        assert not rig.send(FREE) and rig.driver.limits_held is False
        assert rig.driver.power_limits({}) == (2500, 2500)
        assert rig.send(HOLD) == RESTED and rig.server.battery == 0
        assert rig.driver.held_settings['work_mode'] == 0
        rig.wait(900, HOLD)
        assert rig.server.writes == RESTED
        assert rig.send(FREE) == FREED and rig.server.battery == 600
        rig.wait(900, FREE)
        assert rig.server.writes == FREED and rig.driver.limits_held is False


@pytest.mark.parametrize('model', ['max_ac', 'solarbank_4'])
def test_a_power_from_another_control_never_takes_effect(model):
    with controlled(model, need=300, power=-1500) as rig:
        # The mode would put it into effect at once, and stay without an answer.
        rig.server.refused[MODE] = 'landed'
        assert not rig.send(FREE)
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'forcible_foreign' and rig.server.settings[MODE] == 0
        # Nothing was written, so there is nothing to be given back either.
        assert not rig.release() and rig.server.battery == 300


def test_a_power_set_between_two_rests_does_not_take_effect_either():
    with controlled(need=300) as rig:
        rig.send(HOLD)
        rig.send(FREE)
        rig.server.settings[POWER] = 700
        rig.server.history[POWER] = [(0, 700)]
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'forcible_foreign'
        assert not rig.release() and rig.server.settings == {MODE: 0, POWER: 700}


def test_the_x1_gets_0_w_before_the_mode_that_puts_a_power_into_effect():
    with controlled('x1', need=300, power=-1500) as rig:
        assert rig.send(HOLD) == RESTED[1:] + RESTED and rig.server.battery == 0
        assert rig.send(FREE) == FREED
        rig.wait(900, FREE)
        rig.server.set(POWER, -1500)
        rig.server.refused[POWER] = 'ignored'
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'readback_mismatch' and rig.server.battery == 300


@pytest.mark.parametrize('command,need,free', [
    (HOLD, -1000, True), (HOLD, 1000, False), (HOLD, None, False),
    # From a rest only with a clear surplus or demand.
    (HOLD, -200, False), (HOLD, -201, True), (BatteryCommand('block_discharge', 2500, 2500), 1000, False),
    (BatteryCommand('limits', 0, 2500), 1000, True), (BatteryCommand('limits', 0, 2500), -1000, False),
    (BatteryCommand('limits', 0, 2500), 200, False),
    # A limit in between holds as long as the storage would not exceed it.
    (BatteryCommand('limits', 2500, 700), 800, True), (BatteryCommand('limits', 2500, 700), 801, False),
    (BatteryCommand('limits', 2500, 10), 110, True),
    (BatteryCommand('limits', 700, 2500), -800, True), (BatteryCommand('limits', 700, 2500), -801, False),
    (BatteryCommand('limits', 2400, 2400), -9000, True), (BatteryCommand('limits', 2399, 2399), -9000, False),
    (BatteryCommand('limits', 2400, 2400), None, True), (BatteryCommand('limits', 2399, 2500), None, False),
    (BatteryCommand('limits', 0, 700), 500, True), (BatteryCommand('limits', 0, 700), 900, False),
    (BatteryCommand('limits', 0, 2400), 500, True),
    (REST, 1000, False), (REST, -1000, False), (REST, 0, False)])
def test_a_limit_becomes_the_state_that_stays_within_it(command, need, free):
    with controlled() as rig:
        rig.send(REST)
        # A storage on its own is read before every command.
        rig.driver.read({}, NOW)
        assert rig.send(needing(need, command)) == (FREED if free else [])


@pytest.mark.parametrize('command', [REST, BatteryCommand('block_discharge', 100), BatteryCommand('limits', 0, 100),
                                     BatteryCommand('limits', 100, 0)])
def test_a_block_holds_without_a_known_demand_and_for_the_smallest_battery(command):
    with controlled(battery_max_charge_w=100, battery_max_discharge_w=100) as rig:
        assert rig.send(command) == RESTED


def test_a_storage_that_regulates_itself_goes_on_until_it_would_break_the_limit():
    with controlled() as rig:
        assert not rig.send(needing(-1)) and rig.send(needing(0)) == RESTED


@pytest.mark.parametrize('limited', [BatteryCommand('block_discharge', 2500, 2500),
                                     BatteryCommand('limits', 2500, 700)])
def test_a_rest_starts_at_once_but_ends_at_most_every_ten_minutes(limited):
    with controlled() as rig:
        # The time does not count from a command that has ended no rest.
        rig.send(FREE)
        rig.send(HOLD)
        assert rig.send(needing(-1000)) == FREED and not rig.send(needing(-1000)) and rig.send(needing(500)) == RESTED
        rig.wait(plugin.CHANGE_S - 60, needing(-1000, limited))
        assert rig.server.writes == RESTED
        rig.wait(60, needing(-1000))
        assert rig.server.writes == RESTED + FREED


def test_a_release_without_a_rest_does_not_make_the_next_one_last():
    with controlled() as rig:
        rig.send(FREE)
        rig.release()
        rig.send(HOLD)
        assert rig.send(needing(-1000)) == FREED


def test_nearly_the_whole_discharge_does_not_wait_for_the_end_of_a_rest():
    with controlled() as rig:
        for _ in range(3):
            rig.send(HOLD)
            assert rig.send(BatteryCommand('limits', 2500, 2450)) == FREED


def test_a_release_ends_a_rest_as_well():
    with controlled() as rig:
        rig.send(HOLD)
        rig.release()
        assert rig.send(HOLD) == RESTED and not rig.send(needing(-1000))
        rig.wait(plugin.CHANGE_S, needing(-1000))
        assert rig.server.writes == FREED


def test_the_storage_is_asked_once_for_a_reading_and_its_command():
    with controlled() as rig:
        rig.send(HOLD)
        rig.outage(6)
        rig.server.requests.clear()
        rig.driver.read({}, NOW)
        assert not rig.send(HOLD, later=0)
        assert [sum(register == first for _, register, _ in rig.server.requests) for first in (10090, 10060)] == [1, 1]


@pytest.mark.parametrize('command', [FREE, needing(500, BatteryCommand('limits', 0, 2500))])
def test_a_battery_that_may_discharge_freely_never_waits_for_the_end_of_its_rest(command):
    with controlled(need=500) as rig:
        for _ in range(3):
            assert rig.send(HOLD) == RESTED
            # The control counts on this power as soon as the command has returned.
            assert rig.send(command) == FREED and rig.server.battery == 500


def supporting(need, charge=0, discharge=2500, required=450):
    """The battery has to cover what the PV power lacks for the car."""
    return BatteryCommand('limits', charge, discharge, net_demand_w=need, required_discharge_w=required)


# The car does not draw its power yet, nothing is known of the demand, or the house needs a little more than is allowed.
@pytest.mark.parametrize('command', [supporting(-930), supporting(None), supporting(850, discharge=700)])
@pytest.mark.parametrize('before', [FREE, HOLD])
def test_for_a_car_the_storage_only_has_to_regulate_itself(before, command):
    with controlled(need=450) as rig:
        rig.send(before)
        assert rig.send(command) == FREED * (before is HOLD) and rig.server.battery == 450


@pytest.mark.parametrize('before', [FREE, HOLD])
def test_a_discharge_that_is_needed_but_not_possible_is_refused(before):
    with controlled(need=400) as rig:
        rig.send(before)
        settings = dict(rig.server.settings)
        with pytest.raises(ModbusError) as failure:
            rig.send(supporting(9000, discharge=2600, required=2501))
        assert failure.value.reason == 'not_acknowledged'
        assert not rig.server.writes and rig.server.settings == settings


@pytest.mark.parametrize('command', [supporting(450), supporting(20, discharge=700),
                                     supporting(-930, 2500), supporting(-930, 2500, 700)])
def test_a_discharge_that_is_needed_never_waits_for_the_end_of_a_rest(command):
    with controlled(need=450) as rig:
        for _ in range(3):
            assert rig.send(HOLD) == RESTED
            assert rig.send(command) == FREED and rig.server.battery == 450
            rig.wait(60)
        rig.send(HOLD)
        rig.server.refused[MODE] = {0: 4}
        with pytest.raises(ModbusError) as failure:
            rig.send(command)
        assert failure.value.reason == 'not_acknowledged'


def test_a_planned_charge_from_the_grid_is_refused_without_a_request():
    with controlled() as rig:
        assert rig.driver.features.grid_charge and not rig.driver.grid_charge_available
        with pytest.raises(GridChargeUnavailable):
            rig.send(BatteryCommand('grid_charge', 1500))
        assert not rig.server.requests


def test_a_storage_with_a_fault_gets_no_command_and_control_only_pauses():
    with controlled() as rig:
        rig.server.state = plugin.FAULT
        rig.driver.read({}, NOW)
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert pauses_control(failure.value) and not rig.server.writes
        assert str(failure.value) == 'The storage reports a fault'


def test_what_the_storage_does_is_asked_right_before_a_command():
    with controlled(need=400) as rig:
        rig.driver.read({}, NOW)
        rig.server.state = 4
        with pytest.raises(DeviceReadError, match='fault'):
            rig.send(HOLD)
        assert rig.driver.limits_held is False
        rig.server.state, rig.server.stale[10000] = 1, 1
        with pytest.raises(DeviceReadError):
            rig.send(HOLD)
        assert not rig.server.writes and rig.send(FREE) == []


@pytest.mark.parametrize('known', [False, True])
def test_in_a_state_that_is_not_documented_the_storage_gets_no_command(known):
    with controlled(need=400) as rig:
        if known:
            rig.driver.read({}, NOW)
        rig.server.state = 7
        for command in (HOLD, FREE):
            with pytest.raises(DeviceReadError):
                rig.send(command)
        # Control pauses for such a report.
        supply = rig.driver.read({}, NOW).power_supply
        assert (supply.mode, supply.sample) == ('unknown', None) and not rig.server.writes


def test_without_the_grid_the_storage_goes_on_supplying_the_house():
    with controlled(need=400) as rig:
        rig.driver.read({}, NOW)
        for command in (HOLD, FREE, HOLD):
            rig.send(command)
        rig.server.state = 2
        # Right after the start of the rest, before control has read it.
        assert rig.send(HOLD) == FREED and rig.server.battery == 400
        rig.server.state = 3
        assert not rig.send(HOLD)
        assert rig.driver.read({}, NOW).power_supply.mode == 'backup'
        rig.server.state = 1
        assert rig.send(HOLD) == RESTED


def test_a_storage_without_the_grid_does_not_rest_before_the_first_reading_either():
    with controlled(need=400) as rig:
        rig.server.state = 2
        assert not rig.send(HOLD)


def test_a_release_before_the_first_reading_tells_nothing_about_the_grid():
    with controlled() as rig:
        rig.send(HOLD)
        rig.restart()
        rig.release()
        rig.server.state = 3
        assert rig.driver.read({}, NOW).power_supply is None


# Another control

@pytest.mark.parametrize('model,mode,power,reason', [
    ('max_ac', 3, 0, 'forcible_foreign'), ('x1', 3, -800, 'forcible_foreign'), ('max_ac', 1, 0, 'storage_mode'),
    ('max_ac', 20, 0, 'storage_mode'), ('x1', 16, 0, 'storage_mode'), ('x1', 20, 0, None), ('max_ac', 0, 0, None)])
def test_only_a_storage_that_regulates_itself_is_commanded(model, mode, power, reason):
    with controlled(model, mode=mode, power=power) as rig:
        if reason is None:
            assert not rig.send(FREE) and rig.send(HOLD) == RESTED and rig.release() == FREED
            return
        for command in (FREE, HOLD):
            with pytest.raises(ModbusError) as failure:
                rig.send(command)
            assert failure.value.reason == reason
        assert not rig.release() and not rig.server.writes


@pytest.mark.parametrize('mode,power,command,reason', [
    (3, 700, HOLD, 'forcible_foreign'), (3, 700, FREE, 'forcible_foreign'), (1, 0, HOLD, 'forcible_foreign'),
    # Chosen in the app after the end of the rest.
    (1, 0, FREE, 'storage_mode')])
def test_another_control_is_noticed_at_once_and_left_alone(mode, power, command, reason):
    with controlled() as rig:
        rig.send(HOLD)
        rig.send(command)
        rig.server.set(MODE, mode)
        rig.server.set(POWER, power)
        with pytest.raises(ModbusError) as failure:
            rig.send(command)
        assert failure.value.reason == reason and not rig.release()
        rig.wait(900)
        assert not rig.server.writes and rig.driver.limits_held is False
        assert rig.server.settings == {MODE: mode, POWER: power}


def test_a_mode_chosen_in_the_app_before_it_is_shown_is_given_back():
    with controlled() as rig:
        rig.server.lag = 60
        rig.server.set(MODE, 1)
        rig.send(HOLD, later=30)
        rig.outage(30)
        with pytest.raises(ModbusError):
            rig.send(HOLD)
        rig.server.lag = 0
        assert rig.release() == [(POWER, 0), (MODE, 1)]
        rig.wait(900)
        assert rig.server.settings[MODE] == 1 and rig.driver.limits_held is False


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('power', [700, -1500])
def test_a_storage_taken_over_is_not_touched_by_the_release_either(power, restart):
    with controlled('x1', power=-1500) as rig:
        rig.send(HOLD)
        if restart:
            rig.restart()
        # Also with the power that was set before the rest.
        rig.server.set(POWER, power)
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'forcible_foreign' and rig.driver.limits_held is False
        # The other control rests the storage at the moment.
        rig.server.set(POWER, 0)
        rig.server.requests.clear()
        assert not rig.release() and not rig.server.requests and rig.server.settings == {MODE: 3, POWER: 0}


def test_another_control_is_noticed_with_the_next_reading():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.set(POWER, 700)
        rig.wait(30)
        assert rig.driver.limits_held is False
        rig.server.set(POWER, 0)
        assert not rig.release() and rig.server.settings[MODE] == 3


@pytest.mark.parametrize('model', ['max_ac', 'x1'])
@pytest.mark.parametrize('restart', [False, True])
def test_a_release_leaves_a_storage_to_the_control_that_has_taken_it_over(model, restart):
    with controlled(model, power=-1500 * (model == 'x1')) as rig:
        rig.send(HOLD)
        if restart:
            rig.restart()
        # The amount of before, but the other direction.
        rig.server.set(POWER, 1500)
        assert not rig.release() and rig.driver.limits_held is False
        rig.wait(900)
        assert not rig.server.writes and rig.server.settings == {MODE: 3, POWER: 1500}


def test_another_control_that_rests_the_storage_during_the_release_keeps_it():
    with controlled() as rig:
        rig.send(HOLD)
        with patch.object(rig.driver.connection, 'settings', side_effect=[(3, 700), (3, 0), (3, 0)]):
            assert not rig.release()
        assert rig.driver.limits_held is False and rig.server.settings == {MODE: 3, POWER: 0}


def test_a_notice_about_the_release_ends_when_another_control_takes_over():
    for act in (lambda rig: rig.wait(30), lambda rig: rig.release()):
        with controlled() as rig:
            rig.send(HOLD)
            rig.server.refused[MODE] = 'ignored'
            rig.release()
            rig.wait((kept_settings.REPEATS + 2) * SETTLE_S)
            assert rig.driver.telemetry_status and rig.driver.limits_held
            rig.server.set(POWER, 700)
            act(rig)
            rig.wait(30)
            assert not rig.driver.telemetry_status and rig.driver.limits_held is False


def test_another_control_that_takes_over_during_a_command_ends_the_notice_too():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.refused[MODE] = 'ignored'
        rig.release()
        rig.wait((kept_settings.REPEATS + 2) * SETTLE_S)
        assert rig.driver.telemetry_status
        rig.server.set(POWER, 700)
        with pytest.raises(ModbusError) as failure:
            rig.send(FREE)
        assert failure.value.reason == 'forcible_foreign'
        assert not [notice for notice in rig.driver.telemetry_status if notice['scope'].endswith('/readback')]


# No values at all, or those of another plugin whose storage had this address before.
@pytest.mark.parametrize('kept', [{}, {'work_mode': 0}, {'work_mode': 0, 'power_setpoint': 0}])
@pytest.mark.parametrize('mode,power', [(3, 0), (3, -1500), (1, 0)])
def test_without_the_storage_it_belongs_to_a_mark_releases_nothing(kept, mode, power):
    with controlled(mode=mode, power=power) as rig:
        rig.driver.hold_limits(True, kept)
        for _ in range(3):
            with pytest.raises(ModbusError) as failure:
                rig.release()
            assert failure.value.reason == 'power_limits_invalid' and not rig.server.writes
            assert rig.driver.limits_held and rig.driver.held_settings == kept
            rig.wait(SETTLE_S)
        assert not rig.server.writes and rig.server.settings == {MODE: mode, POWER: power}
        # The user chooses self-consumption in the app: there is nothing to be given back any more.
        rig.server.set(MODE, 0)
        assert not rig.release() and rig.driver.limits_held
        rig.wait(SETTLE_S - 30)
        assert rig.driver.limits_held and rig.driver.held_settings == kept
        rig.wait(30)
        assert rig.driver.limits_held is False and not rig.server.writes


@pytest.mark.parametrize('held', [True, None])
def test_a_rest_from_before_that_is_shown_late_is_not_missed_without_remembered_values(held):
    with controlled(need=400) as rig:
        rig.server.lag = 300
        rig.server.set(MODE, 3)
        rig.driver.limits_held = held
        # Shown is still the self-consumption from before the rest.
        assert not rig.release()
        rig.wait(270)
        assert rig.driver.limits_held is held and not rig.driver.telemetry_status
        rig.wait(60)
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        rig.wait(600)
        assert rig.driver.limits_held is held and not rig.server.writes and rig.server.battery == 0
        # The user chooses self-consumption in the app.
        rig.server.set(MODE, 0)
        rig.wait(300 + SETTLE_S - 30)
        assert rig.driver.limits_held is held
        rig.wait(60)
        assert rig.driver.limits_held is False and not rig.driver.telemetry_status and not rig.server.writes


def test_without_a_release_a_reading_does_not_look_for_a_rest_from_before():
    with controlled(mode=3) as rig:
        rig.driver.limits_held = True
        rig.wait(SETTLE_S + 60)
        assert not rig.driver.telemetry_status and rig.driver.limits_held


def test_a_reading_without_an_answer_does_not_end_the_mark_nor_the_look_for_a_rest():
    with controlled(need=400) as rig:
        rig.driver.limits_held = True
        rig.release()
        rig.server.errors[10060] = 4
        rig.wait(SETTLE_S + 60)
        assert rig.driver.limits_held and rig.driver.read_diagnostics['failure'] is None
        assert not rig.driver.telemetry_status
        rig.server.errors.clear()
        rig.wait(30)
        assert rig.driver.limits_held is False


def test_at_a_new_address_a_rest_from_before_is_not_taken_for_a_setting_of_the_user():
    with controlled(mode=3) as rig:
        for command in (HOLD, FREE):
            with pytest.raises(ModbusError) as failure:
                rig.send(command)
            assert failure.value.reason == 'forcible_foreign' and not rig.server.writes
        assert not rig.release() and rig.driver.limits_held is False and rig.server.settings == {MODE: 3, POWER: 0}


def test_only_a_storage_that_may_be_controlled_says_that_nothing_is_left_to_be_released():
    with controlled() as rig:
        rig.driver.limits_held, rig.server.model = None, 'power_dock'
        with pytest.raises(ModbusError) as failure:
            rig.release()
        assert failure.value.reason == 'device_identity' and rig.driver.limits_held is None
        rig.server.model = 'max_ac'
        assert not rig.release() and rig.driver.limits_held is None
        rig.wait(SETTLE_S)
        assert rig.driver.limits_held is False and not rig.server.writes


@pytest.mark.parametrize('command', [HOLD, FREE])
@pytest.mark.parametrize('held', [True, None])
def test_a_command_without_remembered_values_begins_anew_unless_the_storage_is_blocked(held, command):
    with controlled(mode=3) as rig:
        rig.driver.limits_held = held
        for power in (0, -1500):
            rig.server.set(POWER, power)
            with pytest.raises(ModbusError) as failure:
                rig.send(command)
            assert failure.value.reason == 'power_limits_invalid' and not rig.server.writes
            assert rig.driver.limits_held is held
        rig.server.set(POWER, 0)
        rig.server.set(MODE, 0)
        assert rig.send(command) == (RESTED if command is HOLD else []) and rig.release() == FREED * (command is HOLD)
        rig.wait(900)
        assert rig.driver.limits_held is False


def test_the_mark_of_another_brand_at_this_address_ends_without_a_write():
    with controlled(mode=3, remote_control=False) as rig:
        rig.driver.hold_limits(True, {'work_mode': 0, 'device': 1234})
        with pytest.raises(ModbusError) as failure:
            rig.release()
        assert failure.value.reason == 'device_identity'
        rig.wait(SETTLE_S - 60)
        assert rig.driver.limits_held
        with pytest.raises(ModbusError):
            rig.release()
        rig.wait(90)
        assert not rig.release() and rig.driver.limits_held is False and rig.server.settings[MODE] == 3


@pytest.mark.parametrize('lag', [60, 300])
def test_settings_shown_late_are_not_taken_for_another_control(lag):
    with controlled(need=400) as rig:
        rig.server.lag = lag
        for command in (HOLD, FREE, HOLD):
            rig.send(command)
            rig.wait(plugin.CHANGE_S, command, step=10)
            assert rig.server.battery == (0 if command is HOLD else 400)
            assert len(rig.server.writes) == 2
        rig.restart()
        rig.wait(20, HOLD, step=10)
        rig.release()
        rig.wait(900, step=10)
        assert rig.server.battery == 400 and rig.driver.limits_held is False


def test_single_empty_answers_are_not_a_mode():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.stale[10060] = plugin.DOUBTS - 1
        for _ in range(plugin.DOUBTS - 1):
            with pytest.raises(DeviceReadError):
                rig.send(HOLD)
        assert not rig.send(HOLD)


def test_empty_answers_are_no_proof_of_a_release():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.set(MODE, 3)
        rig.server.stale[10060] = 10**6
        rig.wait(kept_settings.UNREAD_S + 60)
        assert rig.driver.limits_held and [notice['details']['reason'] for notice in rig.driver.telemetry_status] == [
            'settings_unconfirmed']
        rig.server.stale.clear()
        rig.wait(900)
        assert rig.server.settings[MODE] == 0 and rig.driver.limits_held is False


def test_a_storage_without_a_clock_is_controlled_nevertheless():
    with controlled() as rig:
        rig.server.clock = 0
        for _ in range(plugin.DOUBTS - 1):
            with pytest.raises(DeviceReadError):
                rig.send(FREE)
        assert not rig.send(FREE) and rig.send(HOLD) == RESTED
        rig.wait(SETTLE_S, HOLD)
        rig.release()
        rig.wait(900)
        assert rig.driver.limits_held is False


def test_whether_a_storage_has_a_clock_is_judged_for_each_storage():
    with controlled() as rig:
        rig.send(FREE)
        rig.server.model, rig.server.clock, rig.driver.connection.identified = 'solarbank_4', 0, None
        for _ in range(plugin.DOUBTS - 1):
            with pytest.raises(DeviceReadError):
                rig.send(FREE)
        assert not rig.send(FREE)


# Lost, refused and ignored commands

@pytest.mark.parametrize('fault', ['lost', 'landed', 6])
@pytest.mark.parametrize('register', [MODE, POWER])
def test_a_command_without_an_answer_is_sent_again(fault, register):
    with controlled(need=300) as rig:
        for action in (lambda: rig.send(HOLD), rig.release):
            rig.server.refused[register] = fault
            with pytest.raises(ModbusError) as failure:
                action()
            assert brief_device_failure(failure.value) and rig.driver.limits_held
            rig.server.refused.clear()
            action()
        assert rig.server.battery == 300 and rig.server.settings == {MODE: 0, POWER: 0}


def test_after_a_lost_answer_neither_a_rest_nor_its_end_counts_as_done():
    def unanswered(command):
        rig.server.refused[MODE] = 'landed'
        with pytest.raises(ModbusError) as failure:
            rig.send(command)
        assert failure.value.reason == 'connection_closed'
        rig.server.refused.clear()

    with controlled(need=300) as rig:
        unanswered(HOLD)
        assert rig.release() == FREED and rig.server.battery == 300
        unanswered(HOLD)
        # Not known to rest, so its end does not wait.
        assert rig.send(needing(-1000)) == FREED and rig.send(HOLD) == RESTED
        rig.wait(plugin.CHANGE_S)
        unanswered(FREE)
        assert rig.send(HOLD) == RESTED and rig.server.battery == 0


@pytest.mark.parametrize('fault,reason', [(4, 'forcible_foreign'), (6, 'rejected'), ('lost', 'connection_closed')])
def test_an_earlier_power_does_not_take_effect_when_the_storage_does_not_take_0_w(fault, reason):
    with controlled('x1', need=300, power=-1500) as rig:
        rig.server.refused[POWER] = fault
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == reason
        assert rig.server.battery == 300 and rig.server.settings[MODE] == 0
        rig.server.refused.clear()
        assert rig.send(HOLD) == RESTED[1:] + RESTED


@pytest.mark.parametrize('code', [4, 6])
def test_a_rest_whose_mode_is_refused_needs_no_release(code):
    with controlled(need=300) as rig:
        rig.server.refused[MODE] = code
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'rejected' and not rig.driver.resting and not rig.server.writes
        rig.server.refused.clear()
        assert rig.release() == ([] if code == 4 else FREED[1:]) and rig.server.battery == 300


def test_a_storage_that_has_0_w_set_already_rests_even_if_it_does_not_take_them_again():
    with controlled(need=300) as rig:
        rig.server.refused[POWER] = 4
        assert rig.send(HOLD) == [(MODE, 3)] and rig.server.battery == 0


@pytest.mark.parametrize('end,reason', [(lambda rig: rig.send(FREE), 'not_acknowledged'),
                                        (lambda rig: rig.release(), 'rejected')])
def test_a_refused_end_of_a_rest_stays_unconfirmed(end, reason):
    with controlled(need=300) as rig:
        rig.send(HOLD)
        rig.server.refused[MODE] = {0: 4}
        for _ in range(3):
            with pytest.raises(ModbusError) as failure:
                end(rig)
            assert failure.value.reason == reason and rig.driver.limits_held and not rig.server.battery
        rig.server.refused.clear()
        assert end(rig) == FREED and rig.server.battery == 300


def test_a_refused_release_does_not_count_as_the_last_end_of_a_rest():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.refused[MODE] = {0: 4}
        with pytest.raises(ModbusError):
            rig.release()
        rig.server.refused.clear()
        # So the next one does not wait for it.
        assert rig.send(needing(-1000)) == FREED


@pytest.mark.parametrize('restart', [False, True])
def test_a_second_rest_that_is_refused_does_not_hide_the_first_one_without_an_answer(restart):
    with controlled(need=300) as rig:
        for fault in ('landed', 4):
            rig.server.refused[MODE] = fault
            with pytest.raises(ModbusError):
                rig.send(HOLD)
        assert rig.server.battery == 0
        rig.server.refused.clear()
        if restart:
            rig.restart()
        assert rig.release() == FREED and rig.server.battery == 300


def test_only_the_end_of_a_known_rest_may_be_refused_without_a_failure():
    with controlled() as rig:
        rig.server.refused[MODE] = 'landed'
        with pytest.raises(ModbusError):
            rig.send(HOLD)
        # Not known to rest.
        rig.server.refused[MODE] = 4
        with pytest.raises(ModbusError) as failure:
            rig.send(needing(-1000))
        assert failure.value.reason == 'rejected'
        rig.server.refused[MODE] = 'ignored'
        rig.server.set(MODE, 0)
        rig.send(HOLD)
        rig.wait(SETTLE_S)
        rig.server.refused[MODE] = 4
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'rejected'


def test_a_refused_end_of_a_rest_that_may_go_on_is_tried_again_soon_and_then_less_often():
    surplus = needing(-1000)
    with controlled() as rig:
        for _ in range(2):
            rig.send(HOLD)
            rig.wait(plugin.CHANGE_S)
            rig.server.refused[MODE] = {0: 4}
            tries = []
            for second in range(0, 600, 5):
                if (POWER, 0) in rig.send(surplus, later=0):
                    tries.append(second)
                rig.wait(5, step=5)
            assert [later - earlier for earlier, later in zip(tries, tries[1:])][:8] == [5, 10, 20, 30, 40, 50, 60, 60]
            rig.server.refused.clear()
            rig.wait(60, surplus)
            assert rig.server.settings[MODE] == 0
        rig.send(HOLD)
        rig.server.refused[MODE] = {0: 4}
        with pytest.raises(ModbusError):
            rig.release()


def test_a_rest_that_is_acknowledged_without_effect_is_sent_again_a_few_times_and_reported():
    with controlled() as rig:
        for _ in range(2):
            rig.server.refused[MODE] = 'ignored'
            rig.send(HOLD)
            rig.wait(kept_settings.REPEATS * (SETTLE_S + 30), HOLD)
            sent = [write for write in rig.server.writes if write[0] == MODE]
            assert sent == RESTED[:1] * (kept_settings.REPEATS + 1) and not rig.driver.telemetry_status
            rig.wait(SETTLE_S + 30, HOLD)
            (notice,) = rig.driver.telemetry_status
            assert notice['details']['reason'] == 'settings_unconfirmed'
            rig.wait(kept_settings.LATE_S - 1800, HOLD, step=600)
            assert [write for write in rig.server.writes if write[0] == MODE] == sent
            rig.server.refused.clear()
            rig.wait(3600, HOLD, step=600)
            assert rig.server.settings == {MODE: 3, POWER: 0} and not rig.driver.telemetry_status
            rig.send(FREE)
            rig.wait(900, FREE)


def test_the_end_of_a_rest_has_its_own_repetitions():
    with controlled(need=100) as rig:
        rig.server.refused[MODE] = 'ignored'
        rig.send(HOLD)
        rig.wait((kept_settings.REPEATS + 1) * (SETTLE_S + 30), HOLD)
        rig.server.refused.clear()
        rig.server.set(MODE, 3)
        rig.server.refused[MODE] = 'ignored'
        rig.release()
        rig.wait(kept_settings.REPEATS * (SETTLE_S + 30))
        assert rig.server.writes == FREED * (kept_settings.REPEATS + 1)


def test_a_release_whose_repetition_arrives_without_an_answer_is_done():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.refused[MODE] = 'ignored'
        rig.release()
        rig.server.refused[MODE] = 'landed'
        rig.wait(3 * SETTLE_S)
        # The second one of the mode comes from the connection, which was closed instead of an answer.
        assert rig.server.writes == FREED * 2 + FREED[1:] and rig.server.battery == 400
        assert not rig.driver.telemetry_status and rig.driver.limits_held is False


def test_a_release_without_effect_is_sent_again_a_few_times_only():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.refused[MODE] = 'ignored'
        rig.release()
        rig.wait(kept_settings.REPEATS * (SETTLE_S + 60))
        assert rig.server.writes == FREED * (kept_settings.REPEATS + 1) and not rig.driver.telemetry_status
        rig.server.refused.clear()
        rig.wait(SETTLE_S)
        rig.server.requests.clear()
        rig.wait(600, step=10)
        # The settings are read with the measurements, not more often.
        assert sum(register == 10060 for _, register, _ in rig.server.requests) == 60
        rig.wait(kept_settings.LATE_S + 3600, step=600)
        assert rig.server.writes == FREED * (kept_settings.REPEATS + 1) and rig.driver.limits_held
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        # Ended by the user in the app.
        rig.server.set(MODE, 0)
        rig.wait(120)
        assert not rig.driver.telemetry_status and rig.driver.limits_held is False


@pytest.mark.parametrize('fault', ['lost', 4])
def test_a_release_that_cannot_be_confirmed_does_not_end_the_measurements(fault):
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.refused[MODE] = 'ignored'
        rig.release()
        rig.server.refused[MODE] = fault
        for _ in range(100):
            rig.wait(30)
            assert rig.driver.read_diagnostics['failure'] is None
        rig.server.refused.clear()
        rig.server.errors[10060] = 'lost'
        rig.wait(120)
        rig.server.errors.clear()
        assert rig.driver.limits_held
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']


def test_the_end_of_a_rest_is_seen_while_the_measurements_are_missing():
    with controlled('x1', need=400) as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.errors[10183] = 6
        for _ in range(SETTLE_S // 30 + 2):
            with pytest.raises(OSError):
                rig.wait(30)
        assert rig.driver.limits_held is False
        # The reason of the missing measurements stays.
        assert rig.driver.read_diagnostics['failure']['address'] == 10183


def test_a_release_that_cannot_be_confirmed_for_half_an_hour_is_reported():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.errors[10060] = 'lost'
        for _ in range(kept_settings.UNREAD_S // 30 - 1):
            rig.wait(30)
            # Asking again does not start the time anew.
            rig.release(later=0)
        assert not rig.driver.telemetry_status
        rig.wait(60)
        assert [notice['details']['reason'] for notice in rig.driver.telemetry_status] == ['settings_unconfirmed']
        rig.server.errors.clear()
        rig.wait(60)
        assert not rig.driver.telemetry_status and rig.driver.limits_held is False


@pytest.mark.parametrize('power', [301, -301])
def test_a_battery_that_does_not_rest_is_told_once_more_and_then_reported(power):
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.forced = power
        rig.wait(kept_settings.REPEAT_S + 60, HOLD, step=15)
        assert rig.server.writes == RESTED * 2
        with pytest.raises(ModbusError) as failure:
            rig.wait(60, HOLD, step=15)
        assert failure.value.reason == 'readback_mismatch'


# Seen on an inverter of another maker: the battery power comes down by 8 W/s.
@pytest.mark.parametrize('model', ['max_ac', 'solarbank_4', 'x1'])
@pytest.mark.parametrize('start', [2500, -2500])
def test_a_battery_that_comes_to_rest_slowly_is_waited_for(model, start):
    with controlled(model, need=400) as rig:
        written = rig.send(HOLD)
        for second in range(0, 330, 10):
            rest = max(0, abs(start) - 8 * second)
            rig.server.forced = rest if start > 0 else -rest
            rig.wait(10, HOLD, step=10)
        # Nothing is told once more.
        assert rig.server.forced == 0 and written == RESTED and rig.server.writes == RESTED


@pytest.mark.parametrize('power', [2000, -2000])
def test_a_battery_whose_power_only_goes_up_and_down_does_not_rest(power):
    with controlled(need=400) as rig:
        rig.send(HOLD)
        begin = rig.server.now
        with pytest.raises(ModbusError) as failure:
            for turn in range(60):
                rig.server.forced = power + (200 if turn % 2 else -200)
                rig.wait(10, HOLD, step=10)
        assert failure.value.reason == 'readback_mismatch'
        assert rig.server.now - begin <= kept_settings.EFFECT_S + 20


@pytest.mark.parametrize('power', [1000, -1000])
@pytest.mark.parametrize('impossible', [{'forced': 200000}, {'solar': -5}])
def test_a_value_that_is_missing_once_does_not_hide_a_battery_that_does_not_rest(impossible, power):
    with controlled('solarbank_4', need=400) as rig:
        rig.send(HOLD)
        with pytest.raises(ModbusError) as failure:
            for turn in range(kept_settings.EFFECT_S // 15 + 2):
                rig.server.forced, rig.server.solar = power, 0
                if turn % 3 == 2:
                    vars(rig.server).update(impossible)
                rig.wait(15, HOLD, step=15)
        assert failure.value.reason == 'readback_mismatch'


@pytest.mark.parametrize('forced,reported', [(1000, True), (-1000, False), (200000, False)])
def test_without_the_pv_power_only_a_discharge_shows_that_the_battery_does_not_rest(forced, reported):
    with controlled('solarbank_4', solar=-5, need=400) as rig:
        rig.send(HOLD)
        rig.server.forced = forced
        with pytest.raises(ModbusError) if reported else nullcontext():
            rig.wait(600, HOLD)


@pytest.mark.parametrize('model,solar,forced', [('max_ac', 0, 300), ('max_ac', 0, -300), ('solarbank_4', 900, None),
                                                ('x1', 900, None)])
def test_small_powers_and_the_own_pv_inputs_do_not_count_as_a_battery_that_does_not_rest(model, solar, forced):
    with controlled(model, solar=solar, need=100) as rig:
        rig.send(HOLD)
        rig.server.forced = forced
        rig.wait(600, HOLD)
        assert rig.server.writes == RESTED


@pytest.mark.parametrize('model,reported', [('x1', True), ('solarbank_4', False)])
def test_only_a_solarbank_may_charge_from_its_pv_inputs_while_it_rests(model, reported):
    with controlled(model, solar=1400, need=100) as rig:
        rig.send(HOLD)
        rig.server.forced = -900
        with pytest.raises(ModbusError) if reported else nullcontext():
            rig.wait(600, HOLD)


def test_the_power_from_before_a_rest_does_not_count_as_one_that_does_not_rest():
    with controlled(need=400) as rig:
        rig.send(FREE)
        rig.wait(300)
        assert rig.send(HOLD) == RESTED


def test_the_end_of_a_rest_does_not_fail_because_the_battery_does_not_rest():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.forced = 1000
        rig.wait(kept_settings.EFFECT_S + 60)
        assert rig.send(FREE) == FREED


def test_another_storage_under_the_same_address_gets_no_release():
    with controlled() as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.model, former = 'solarbank_4', dict(rig.driver.held_settings)
        # Its settings do not say anything about the storage that was to be released either.
        rig.wait(SETTLE_S - 30)
        assert rig.server.writes == FREED and rig.driver.held_settings == former
        rig.restart()
        for _ in range(2):
            with pytest.raises(ModbusError) as failure:
                rig.release()
            assert failure.value.reason == 'device_identity' and rig.driver.limits_held and not rig.server.writes
        rig.server.model = 'max_ac'
        assert rig.release() == FREED[1:]


def test_a_storage_that_was_exchanged_ends_the_release_of_the_former_one():
    with controlled() as rig:
        rig.send(HOLD)
        rig.release()
        rig.server.model = 'solarbank_4'
        rig.wait(SETTLE_S + 60)
        assert rig.server.writes == FREED and rig.driver.limits_held is False


def test_a_storage_that_replaces_another_one_is_controlled_from_the_start():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.server.model = 'solarbank_4'
        for _ in range(2):
            with pytest.raises(ModbusError) as failure:
                rig.send(HOLD)
            assert failure.value.reason == 'device_identity' and rig.driver.limits_held
        # A former one that is back counts anew.
        rig.server.model = 'max_ac'
        assert not rig.send(HOLD)
        rig.server.model = 'solarbank_4'
        rig.wait(SETTLE_S + 60)
        # It rests as well, but not at a command to this one.
        with pytest.raises(ModbusError) as failure:
            rig.send(HOLD)
        assert failure.value.reason == 'forcible_foreign' and rig.driver.limits_held is False
        rig.server.set(MODE, 0)
        assert rig.send(HOLD) == RESTED and rig.send(FREE) == FREED


# Restart and outage

def test_a_device_that_is_only_read_gets_no_release_under_the_address_of_a_storage():
    with controlled() as rig:
        rig.send(HOLD)
        rig.server.model, rig.driver.connection.identified = 'power_dock', None
        for _ in range(2):
            with pytest.raises(ModbusError) as failure:
                rig.release()
            assert failure.value.reason == 'device_identity' and not rig.server.writes and rig.driver.limits_held
        rig.server.model, rig.driver.connection.identified = 'max_ac', None
        assert rig.release() == FREED
        rig.server.set(MODE, 3)
        rig.server.model, rig.driver.connection.identified = 'power_dock', None
        rig.wait(kept_settings.UNREAD_S + 60)
        assert rig.server.writes == FREED and rig.driver.limits_held and rig.driver.telemetry_status


@pytest.mark.parametrize('command,written', [(HOLD, RESTED), (FREE, FREED), (None, FREED)])
def test_after_a_restart_a_rest_is_sent_again_or_ended_at_once(command, written):
    with controlled(need=400) as rig:
        rig.send(FREE)
        rig.send(HOLD)
        rig.restart()
        assert (rig.release() if command is None else rig.send(command)) == written
        rig.wait(900, command)
        assert rig.driver.limits_held is (command is HOLD) and rig.server.battery == (0 if command is HOLD else 400)


def test_a_rest_is_ended_after_control_was_switched_off():
    with controlled(need=400) as rig:
        rig.send(HOLD)
        rig.restart(remote_control=False, battery_max_charge_w=None, battery_max_discharge_w=None)
        assert rig.release() == FREED and rig.server.battery == 400
        assert not rig.release()


@pytest.mark.parametrize('model,battery', [('max_ac', 0), ('x1', 400)])
def test_without_commands_only_the_x1_regulates_itself_again(model, battery):
    with controlled(model, need=400) as rig:
        rig.send(HOLD)
        rig.outage(3600)
        assert rig.server.battery == battery
        rig.wait(60, HOLD)
        assert rig.server.battery == 0


def test_the_write_monitor_gets_the_name_and_value_of_every_write():
    for model in ('max_ac', 'x1'):
        with controlled(model) as rig:
            written = []
            rig.driver.write_listener = lambda setting, value: written.append((setting, value))
            rig.send(HOLD)
            rig.release()
            rig.driver.client.on_write(POWER, rig.server.pair(-1500))
            assert written == [('work_mode', 3), ('power_setpoint', 0), ('power_setpoint', 0), ('work_mode', 0),
                               ('power_setpoint', -1500)]


# In a group, and with a car

def shared(most, need, mode='limits', charge=0, demand=None):
    """What a group sends to one of its storages: the share of the demand, but the whole surplus."""
    return BatteryCommand(mode, charge, most, net_demand_w=need if demand is None else demand)


@contextmanager
def together(count=2, **options):
    """``count`` equal storages at one meter, driven by the whole controller."""
    with ExitStack() as stack:
        devices = [stack.enter_context(anker(grid_meter_enabled=False, **CONTROL)) for _ in range(count)]
        yield stack.enter_context(storage_group(
            'anker_modbus', devices, lambda server: server.battery,
            lambda server, watts: setattr(server, 'need', watts),
            modules=(plugin, modbus_device, kept_settings), parameters=CONTROL, most=2500, **options))


def test_a_share_is_known_by_the_rest_before_it_that_is_not_followed_by_a_reading():
    with controlled(need=1000) as rig:
        # The first rest is carried out, and ended at once.
        assert rig.send(REST) == RESTED and rig.send(shared(500, 500)) == FREED
        for command in (shared(700, 1500), shared(500, 500), shared(0, -900, charge=450), shared(60, 60)):
            rig.driver.read({}, NOW)
            assert not rig.send(REST) and not rig.send(command) and rig.server.battery == 1000
        # Without a new direction the group sends only the shares.
        rig.driver.read({}, NOW)
        assert not rig.send(shared(700, 1500))


def test_a_rest_the_plan_asks_for_is_carried_out_in_a_group_too():
    with controlled(need=1000) as rig:
        rig.send(REST)
        rig.send(shared(500, 500))
        rig.driver.read({}, NOW)
        assert not rig.send(needing(900, REST)) and rig.send(needing(900, REST)) == RESTED
        for _ in range(3):
            rig.driver.read({}, NOW)
            assert not rig.send(needing(900, REST)) and rig.server.battery == 0
        # It ends with the next share, without a wait although it is not the first one.
        for _ in range(3):
            assert not rig.send(REST) and rig.send(shared(500, 500)) == FREED
            assert not rig.send(REST) and rig.send(REST) == RESTED
            rig.driver.read({}, NOW)


def test_the_rest_before_the_first_share_ends_whatever_the_house_needs():
    with controlled() as rig:
        # Not long ago a rest was ended.
        rig.send(HOLD)
        rig.release()
        rig.driver.read({}, NOW)
        assert rig.send(REST) == RESTED and rig.send(shared(0, -50, charge=25)) == FREED


def test_a_surplus_after_a_block_waits_in_a_group_too():
    with controlled() as rig:
        rig.send(REST)
        rig.send(shared(500, 500))
        for _ in range(2):
            rig.driver.read({}, NOW)
            rig.send(HOLD)
            rig.driver.read({}, NOW)
            rig.send(REST)
            rig.send(shared(0, -900, charge=450))
            assert rig.driver.resting
            # A car that waits for the battery does not.
            rig.driver.read({}, NOW)
            assert rig.send(shared(500, -800)) == FREED


def test_a_house_that_needs_exactly_nothing_changes_nothing_in_a_group():
    with controlled(need=1000) as rig:
        rig.send(REST)
        rig.send(shared(500, 500))
        nothing = needing(0, REST)
        rig.driver.read({}, NOW)
        assert not rig.send(nothing) and not rig.send(nothing)
        rig.driver.read({}, NOW)
        rig.send(needing(900, REST))
        rig.send(needing(900, REST))
        for _ in range(8):
            rig.driver.read({}, NOW)
            rig.wait(10, step=10)
            rig.send(nothing)
            assert rig.driver.resting and rig.server.battery == 0


def test_an_unconfirmed_rest_is_sent_again_also_while_the_house_needs_nothing():
    with controlled() as rig:
        rig.send(REST)
        rig.send(shared(500, 500))
        rig.wait(SETTLE_S + 60, FREE)
        rig.server.refused[MODE] = 'ignored'
        rig.server.writes.clear()
        for need in [900] + [0] * (SETTLE_S // 30 + 2):
            rig.wait(30)
            rig.driver.apply(needing(need, REST), {})
            rig.driver.apply(needing(need, REST), {})
        assert rig.server.writes.count((MODE, 3)) == 2


def test_a_share_that_may_be_gone_again_with_the_next_command_waits():
    with controlled() as rig:
        rig.send(REST)
        rig.send(shared(500, 500))
        rig.send(HOLD)
        assert not rig.send(shared(plugin.SHARE_W - 1, plugin.SHARE_W - 1))
        rig.wait(plugin.CHANGE_S - 60, shared(20, 20))
        assert rig.driver.resting and rig.send(shared(plugin.SHARE_W, plugin.SHARE_W)) == FREED


def test_in_a_group_a_block_of_the_discharge_holds():
    with controlled(need=1000) as rig:
        rig.send(REST)
        rig.send(shared(500, 500))
        for command in (HOLD, shared(2500, 500, 'block_discharge', 2500), shared(0, 500)):
            for share, power in ((command, 0), (shared(500, 500), 1000)):
                rig.driver.read({}, NOW)
                rig.send(REST)
                rig.send(share)
                assert rig.server.battery == power


def test_a_storage_on_its_own_is_never_taken_for_one_of_a_group():
    with controlled(need=1000) as rig:
        for command in (REST, needing(1000, BatteryCommand('limits', 2500, 700)), HOLD, REST, FREE, REST):
            rig.driver.read({}, NOW)
            rig.send(command)
        rig.release()
        rig.send(needing(1000, BatteryCommand('limits', 2500, 700)))
        assert not rig.driver.grouped


@pytest.mark.parametrize('house,pv,exported', [
    (250, 0, 0), (1000, 0, 0), (5000, 0, 0), (300, 700, 0), (300, 1500, 0), (300, 4000, 0), (500, 6000, 42)])
def test_two_storages_are_never_worse_than_without_control(house, pv, exported):
    with together() as group:
        group.run(300, house, pv)
        assert group.imported < 2 and group.exported < exported + 2 and max(group.writes) <= 4


def test_two_storages_follow_every_change_without_a_write():
    with together() as group:
        for house, pv in ((250, 0), (300, 4000), (5000, 0), (2000, 1990), (2000, 2010), (700, 3000), (3000, 500)) * 2:
            group.run(60, house, pv)
        assert group.imported < 5 and group.exported < 5 and max(group.writes) <= 4


@pytest.mark.parametrize('mode,charging', [('NON_EXPORT', True), ('IDLE', False)])
def test_two_storages_keep_what_the_plan_blocks(mode, charging):
    with together(mode=mode) as group:
        group.run(60, 1000)
        assert group.powers == [0, 0]
        group.run(900, 300, 2300)
        assert group.powers == ([-1000, -1000] if charging else [0, 0])
        group.run(60, 1000)
        assert group.powers == [0, 0]


@pytest.mark.parametrize('count', [1, 2])
def test_a_car_goes_on_charging_with_the_support_of_the_battery(count):
    with together(count, car=True) as group:
        group.run(900, 300, 1100)
        assert group.app.armed and group.starts == 1 and group.box['on']
        assert group.charged > 300 and group.imported < 2 and max(group.writes) <= 4


@pytest.mark.parametrize('count', [1, 2])
def test_a_short_fault_only_pauses_control(count):
    with together(count, mode='NON_EXPORT') as group:
        group.tolerant = True
        group.run(60, 800)
        group.servers[0].state = plugin.FAULT
        group.run(60, 800)
        assert not group.app.armed and set(group.failures) == {'invalid_response'}
        group.servers[0].state = 1
        group.run(90, 800)
        assert group.app.armed and group.powers == [0] * count
