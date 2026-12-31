"""Kostal PLENTICORE: register profile, limits and grid charging over a local Modbus TCP emulator."""
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import timedelta
from itertools import count
from math import nan
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.const import DEFAULTS
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.energy.plugins import kostal_modbus as plugin
from custom_components.eos_energiezentrale.energy.plugins._transport import modbus_device
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import (
    BatteryCommand, BatteryNameplate, PowerSupplyReading, UnsupportedFeature,
)
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    GridChargeUnavailable, PluginParameterError, brief_device_failure,
)

from helpers.common import NOW, temporary_project_directory
from helpers.controller import ControllerCase
from helpers.kostal_modbus import MAX_CHARGE, MAX_DISCHARGE, SETPOINT, kostal

FREE, HOLD = BatteryCommand('limits', 9000, 9000), BatteryCommand('block_discharge', 9000, 0)
CHARGE = BatteryCommand('grid_charge', 4000)
HELD = [(MAX_CHARGE, 6000), (MAX_DISCHARGE, 0)]
FREED = [(MAX_CHARGE, 6000), (MAX_DISCHARGE, 6000)]
CHARGING, STOPPED = [(SETPOINT, -4000)], [(SETPOINT, 0)]
# The time limit of the inverter and the seconds added to it.
PAUSE = 65
LAG = 90


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, register):
    return sum(1 for _, start, _ in server.requests if start == register)


@contextmanager
def clocked(*args, **options):
    """A driver that may control, with a clock that only moves on demand."""
    now = [1000.]

    def wait(seconds):
        now[0] += seconds
        server.tick(seconds)
    with patch.object(plugin, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(modbus_device, 'monotonic', side_effect=lambda: now[0]), \
            patch.object(plugin, 'sleep', side_effect=wait, create=True) as slept, \
            kostal(*args, **{'remote_control': True, 'grid_charge_supported': True, **options}) as (driver, server):
        server.waits = slept

        def advance(seconds):
            now[0] += seconds
            server.tick(seconds)
            driver.read({}, NOW)
        driver.read({}, NOW)
        yield driver, server, advance


def sent(server, driver, command):
    server.writes.clear()
    driver.apply(command, {})
    return list(server.writes)


def run(server, driver, advance, command, seconds, cycle=5):
    """Repeat a command every few seconds, as control does; the writes with the second they were sent in."""
    writes = []
    for second in range(0, seconds, cycle):
        writes += [(second, *item) for item in sent(server, driver, command)]
        advance(cycle)
    return writes


def refusal(driver, command=None):
    """The error of a command, or of the release."""
    with pytest.raises(ModbusError) as failure:
        driver.apply(command, {}) if command else driver.release({})
    return failure.value


GIVE_BACK = pytest.mark.parametrize('command', [HOLD, FREE, None], ids=['block', 'full power', 'release'])


def give(driver, command):
    driver.apply(command, {}) if command else driver.release({})


def restarted(driver, **options):
    """The driver after a restart of Home Assistant, with the mark control kept."""
    again = BATTERY_DRIVERS['kostal_modbus'](None, {'host': '127.0.0.1', 'port': driver.client.port, **options})
    again.limits_held, again.held_settings = driver.limits_held, dict(driver.held_settings)
    return again


# Reading

@pytest.mark.parametrize('order', [0, 1], ids=['low word first', 'high word first'])
def test_a_plenticore_reports_battery_pv_grid_ac_and_house_in_either_byte_order(order):
    with kostal({5: order}, solar=0, house=1700) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (50, 0, 1700)
        assert watts(value) == {'solar': 0, 'inverter_ac': 1700, 'grid': 0, 'house_total': 1700}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert not driver._source_problems and not server.writes


@pytest.mark.parametrize('solar,house,battery,expected', [
    (9000, 500, None, (6000, 0, 2500 + 500, -2500)), (0, 8000, None, (0, 6000, 6000, 2000)),
    # Charging from PV and the grid: the inverter takes AC power although the sun shines.
    (3000, 500, 6000, (6000, 0, -3000, 3500))])
def test_charging_import_and_export_keep_canonical_signs(solar, house, battery, expected):
    with kostal(solar=solar, house=house) as (driver, server):
        server.forced = battery
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge, watts(value)['inverter_ac'], watts(value)['grid']) == expected
        assert watts(value)['house_total'] == house and not driver._source_problems


@pytest.mark.parametrize('power,amps,volts,expected', [
    # The sign of the current is documented, that of the power is not: the current decides.
    (-2000, -5, 400, (2000, 0)), (2000, -5, 400, (2000, 0)), (-2000, 5, 400, (0, 2000)),
    # Too little current to tell a direction.
    (-100, .3, 400, (100, 0)),
    # The power is no number: current times voltage. Without the current nothing is certain.
    (-0x8000, -5, 400, (2000, 0)), (-0x8000, -.25, 400, (100, 0)),
    (-2000, nan, 400, (None, None)), (2000, -5, nan, (None, None))])
def test_the_battery_power_has_the_direction_of_the_battery_current(power, amps, volts, expected):
    with kostal({582: power & 0xFFFF}, {200: amps, 216: volts}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == expected
        assert ('battery_charge' in driver._source_problems) == (expected[0] is None)


def test_lasting_opposite_signs_are_logged_once_and_a_single_one_never(caplog):
    with kostal() as (driver, server):
        for conflicts, logged in ((1, 0), (2, 0), (3, 1), (4, 1)):
            for amps in (5,) * conflicts + (-6.25,):
                server.numbers = {200: amps}
                driver.read({}, NOW)
            assert len(caplog.records) == logged
        assert [record.getMessage().split(':')[0] for record in caplog.records] == ['kostal_modbus battery_power_sign']


def test_an_ac_power_against_the_direction_of_the_dc_side_is_no_reading():
    with kostal(numbers={172: -2500}, solar=9000) as (driver, _):
        value = driver.read({}, NOW)
        assert watts(value) == {'solar': 9000, 'inverter_ac': None, 'grid': -2500, 'house_total': None}
        assert driver._source_problems['inverter_ac']['reason'] == 'sign_conflict'


@pytest.mark.parametrize('solar,battery,grid', [(9000, 6000, None), (0, 0, 500)])
def test_a_meter_on_the_house_side_is_not_taken_for_the_grid_connection(solar, battery, grid):
    with kostal(solar=solar, house=500) as (driver, server):
        server.house_side, server.forced = True, battery
        value = driver.read({}, NOW)
        # Without AC power the house draws all it uses from the grid: both positions read the same.
        assert watts(value)['grid'] == grid
        assert (driver._source_problems.get('grid') or {}).get('reason') == (None if grid else 'meter_position')


def test_without_a_meter_there_is_no_grid_power():
    with kostal({1082: 0xFF}) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': 3000, 'inverter_ac': 500, 'grid': None, 'house_total': None}


@pytest.mark.parametrize('swapped', [False, True])
def test_the_supply_stated_last_goes_on_in_a_state_that_does_not_tell(swapped):
    with clocked() as (driver, server, _):
        told = None
        # Backup keeps the time of its report, and transitions renew nothing.
        for number, (state, mode, renewed) in enumerate((
                (6, 'grid', True), (7, 'grid', True), (0, 'grid', False), (18, 'grid', False), (10, 'grid', True),
                (17, 'backup', True), (0, 'backup', False), (10, 'backup', False), (6, 'grid', True))):
            now = NOW + timedelta(seconds=5 * number)
            server.words.update({56: 0, 57: state} if swapped else {56: state, 57: 0})
            supply = driver.read({}, now).power_supply
            told = now if renewed else told
            assert (supply.mode, supply.sample) == (mode, told)


@pytest.mark.parametrize('state,minutes,renewed', [(7, 1, True), (7, 3, False), (10, 1, True), (10, 600, True)])
def test_after_a_gap_only_an_inverter_that_delivers_nothing_is_still_on_the_grid(state, minutes, renewed):
    with clocked() as (driver, server, _):
        server.state = state
        now = NOW + timedelta(minutes=minutes)
        assert (driver.read({}, now).power_supply.sample == now) is renewed


def test_a_supply_that_is_no_longer_reported_gets_old_and_is_asked_for_again():
    with clocked() as (driver, server, _):
        server.errors[56] = 2
        for seconds, mode in ((5, 'grid'), (115, 'grid'), (125, 'unknown')):
            assert driver.read({}, NOW + timedelta(seconds=seconds)).power_supply.mode == mode
        assert not driver.telemetry_status and driver.read_diagnostics['failure'] is None
        server.errors[56] = 6
        with pytest.raises(ModbusError):
            driver.read({}, NOW)
        server.errors.clear()
        server.state = 17
        assert driver.read({}, NOW).power_supply.mode == 'backup'


def test_the_supply_is_still_known_after_an_interruption():
    with clocked() as (driver, server, advance):
        server.state = 10
        driver.client.close()
        advance(modbus_device.IDENTITY_RECHECK_S)
        assert driver.read({}, NOW).power_supply.mode == 'grid'


@pytest.mark.parametrize('state,errors', [(10, {}), (6, {56: 2})])
def test_without_a_state_that_tells_no_supply_is_claimed(state, errors):
    with kostal() as (driver, server):
        server.state, server.errors = state, errors
        assert driver.read({}, NOW).power_supply is None


@pytest.mark.parametrize('state', [0, 5, 7, 14, 18])
def test_a_first_state_that_tells_nothing_about_the_grid_is_unknown(state):
    with kostal() as (driver, server):
        server.state = state
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('unknown', NOW)
        server.state = 10
        assert driver.read({}, NOW).power_supply is None
        server.state = 6
        assert driver.read({}, NOW).power_supply == PowerSupplyReading('grid', NOW)


@contextmanager
def controlled():
    """``paused(state)``: whether a cycle in this state pauses the control."""
    with temporary_project_directory() as directory, clocked() as (driver, server, _):
        ha = Mock()
        config = Configuration({**DEFAULTS, 'wallbox_type': 'none'}, ha, directory)
        config.battery = driver
        app = Controller(ha, config)
        app.external_eos_polling = True
        app.sync_battery_limits = Mock()
        ha.states.return_value = ControllerCase.states(when=NOW)
        clock = count(1)

        def paused(state):
            server.state = state
            app.tick(NOW, next(clock))
            return app.backup_paused
        yield paused, driver, server


def test_only_backup_pauses_the_control():
    with controlled() as (paused, _, _):
        states = (10, 6, 10, 7, 0, 17, 0, 10, 6, 10)
        assert [paused(state) for state in states] == [False] * 5 + [True] * 3 + [False] * 2


def test_backup_pauses_the_control_although_a_measurement_fails():
    with controlled() as (paused, driver, server):
        assert not paused(6)
        server.errors[514] = 4
        assert not paused(6)
        assert paused(17)
        assert [row['code'] for row in driver.telemetry_status] == ['plugin_read_failed']
        # Without a new report the reading fails like any other.
        for server.state, now in ((0, NOW + timedelta(seconds=5)), (6, NOW)):
            with pytest.raises(ModbusError):
                driver.read({}, now)
        del server.errors[514]
        assert not paused(6)


def test_the_grid_meter_can_be_left_to_another_device():
    with kostal(grid_meter_enabled=False) as (driver, server):
        assert set(watts(driver.read({}, NOW))) == {'solar', 'inverter_ac'}
        assert not {'grid', 'house_total'} & set(driver.measurement_keys) and not asked(server, 252)


@pytest.mark.parametrize('words,numbers,missing', [
    ({514: 101}, {}, {'battery_soc'}), ({}, {252: nan}, {'grid', 'house_total'}),
    ({}, {172: nan}, {'inverter_ac', 'house_total'}), ({}, {1066: nan}, {'solar'})])
def test_a_value_that_is_no_reading_is_missing_and_named(words, numbers, missing):
    with kostal(words, numbers) as (driver, _):
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge}
        assert {key for key, item in reported.items() if item is None} == missing == set(driver._source_problems)


def test_more_export_than_the_inverter_delivers_gives_no_house_consumption():
    with kostal(numbers={252: -5000}) as (driver, _):
        assert watts(driver.read({}, NOW))['house_total'] is None
        assert {key: item['reason'] for key, item in driver._source_problems.items()} == {'house_total': 'out_of_range'}


def test_zero_at_night_is_a_reading():
    with kostal(solar=0, house=0) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == (0, 0) and watts(value)['solar'] == 0
        assert not driver._source_problems


@pytest.mark.parametrize('order', [0, 1])
def test_software_that_refuses_to_read_neighbours_in_one_request_is_asked_for_the_single_ones(order):
    with kostal({5: order}) as (driver, server):
        server.errors.update({(4, 2): 2, (514, 3): 2})
        for _ in range(3):
            value = driver.read({}, NOW)
            assert value.soc == 50 and watts(value)['solar'] == 3000
        assert sum(request[1:] == (514, 3) for request in server.requests) == 1


@pytest.mark.parametrize('battery,solar', [(4, 3000), (0, 3500)])
def test_older_software_without_a_sum_adds_the_pv_inputs(battery, solar):
    # The third input carries the battery if there is one.
    with kostal({588: battery}, {260: 1000, 270: 2000, 280: 500}) as (driver, server):
        server.errors[1066] = 2
        for _ in range(3):
            assert watts(driver.read({}, NOW))['solar'] == solar
        assert asked(server, 1066) == 1


@pytest.mark.parametrize('words,battery', [({588: 4}, True), ({588: 0, 589: 1}, True), ({588: 0}, False)])
def test_a_plenticore_without_a_battery_reports_none(words, battery):
    with kostal(words) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc is not None, value.charge is not None) == (battery, battery)
        assert watts(value)['solar'] == 3000


def test_a_battery_inverter_has_no_pv():
    with kostal(numbers={1066: nan}, solar=0, house=800) as (driver, server):
        server.battery_inverter = True
        assert watts(driver.read({}, NOW)) == {'solar': 0, 'inverter_ac': 800, 'grid': 0, 'house_total': 800}


@pytest.mark.parametrize('words', [{5: 2}, {535: 0x4142}, {768: 0x4142}])
def test_another_device_is_not_read(words):
    with kostal(words) as (driver, server):
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity' and not asked(server, 514)


@pytest.mark.parametrize('register', [535, 768])
def test_a_device_without_the_names_is_another_device(register):
    with kostal() as (driver, server):
        server.errors[register] = 2
        with pytest.raises(ModbusError) as failure:
            driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'


# Late, empty and lost answers

@pytest.mark.parametrize('lag', [8, 60])
def test_a_device_that_shows_its_commands_late_is_controlled_all_the_same(lag):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        server.lag = lag
        half, some = BatteryCommand('limits', 2000, 500), BatteryCommand('limits', 900, 900)
        for command, power in ((HOLD, 0), (half, -500), (some, -900), (HOLD, 0), (half, -500)):
            for _ in range(8):
                driver.apply(command, {})
                assert server.battery == power
                advance(5)
        driver.release({})
        advance(2 * PAUSE)
        for watts in (4000, 2500, 1000):
            for _ in range(8):
                driver.apply(BatteryCommand('grid_charge', watts), {})
                assert server.battery == watts
                advance(5)


def test_another_control_is_noticed_with_a_late_display_as_well():
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, BatteryCommand('limits', 2000, 500), 100)
        driver.apply(HOLD, {})
        # The former limit of this plugin, again long after it was replaced.
        run(server, driver, advance, HOLD, 100)
        server.command_of_another(MAX_DISCHARGE, 500)
        advance(15)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'forcible_foreign'


@pytest.mark.parametrize('order', [0, 1])
@pytest.mark.parametrize('register', [5, 535, 768, 588, 531, 1068, SETPOINT])
def test_an_empty_answer_neither_ends_control_nor_is_remembered(register, order):
    with clocked({5: order}, solar=5000) as (driver, server, advance):
        limited = BatteryCommand('limits', 2000, 1500)
        for number in range(1, 13):
            driver.connection.identified = None
            server.empty = {register: number % 2}
            with suppress(OSError):
                advance(15)
            server.empty = {register: number % 2}
            try:
                driver.apply(limited, {})
            except OSError as failure:
                assert brief_device_failure(failure), failure
            server.empty = {}
            driver.apply(limited, {})
            assert server.battery == 2000 and driver.read({}, NOW).charge == 2000


@pytest.mark.parametrize('register,missing', [
    (514, {'battery_soc'}), (200, {'battery'}), (172, {'inverter_ac', 'house_total'}),
    (1066, {'solar'}), (252, {'grid', 'house_total'})])
def test_an_empty_answer_is_no_measurement(register, missing):
    with kostal(solar=5000) as (driver, server):
        server.forced = 1500
        driver.read({}, NOW)
        server.empty = {register: 1}
        value = driver.read({}, NOW)
        reported = {**watts(value), 'battery_soc': value.soc, 'battery': value.charge}
        assert {key for key, item in reported.items() if item is None} == missing


def test_an_empty_answer_of_the_meter_is_noticed_at_night_as_well():
    with kostal(solar=0, house=1700) as (driver, server):
        server.allowed = [6000, 0]
        assert watts(driver.read({}, NOW))['grid'] == 1700
        server.empty = {252: 1}
        assert watts(driver.read({}, NOW))['grid'] is None


def test_an_inverter_without_a_battery_may_have_nothing_to_say_about_one():
    with kostal({588: 0, 1080: 0, 1082: 0}, dict.fromkeys((1068, 1076, 1078), 0)) as (driver, _):
        assert watts(driver.read({}, NOW))['grid'] is not None


def test_an_empty_answer_for_the_battery_power_is_replaced_by_current_and_voltage():
    with kostal(solar=5000) as (driver, server):
        driver.read({}, NOW)
        server.empty = {582: 1}
        assert driver.read({}, NOW).charge == 4500
        server.empty = {582: 1, 216: 1}
        assert driver.read({}, NOW).charge is None


@pytest.mark.parametrize('register,reason', [(588, None), (531, None), (1545, 'device_group')])
def test_an_empty_answer_at_first_sight_is_asked_again(register, reason):
    with kostal({1545: 1 if reason else 0}, {1078: nan}, remote_control=True) as (driver, server):
        server.empty = {register: 1}
        if reason is None:
            driver.apply(HOLD, {})
            assert driver.read({}, NOW).soc == 50 and server.writes[-1] == (MAX_DISCHARGE, 0)
            return
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == reason


def test_an_empty_answer_about_the_byte_order_alone_is_asked_again():
    with clocked({5: 1}, solar=0) as (driver, server, _):
        # This software refuses to read both words of the identity in one request.
        server.errors[(4, 2)], server.empty = 2, {5: 1}
        driver.connection.identified = None
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_what_an_inverter_said_about_itself_is_not_forgotten():
    with clocked({1545: 1}, {1078: nan}) as (driver, server, _):
        server.empty = {1545: 2, 588: 2, 531: 2}
        driver.connection.identified = None
        assert driver.read({}, NOW).soc == 50
        assert driver.power_limits({}) == (6000, 10000)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'device_group'


def test_a_restart_right_after_a_grid_charge_does_not_keep_the_battery_standing_still():
    with clocked(solar=3000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.release({})
        advance(5)
        again = restarted(driver, remote_control=True)
        for _ in range(0, PAUSE, 5):
            again.apply(HOLD, {})
            advance(5)
        # The setpoint of 0 W has ended before the first limit; every write would have kept it alive.
        again.apply(HOLD, {})
        assert server.commands == dict(HELD) and server.battery == 2500
        again.close()


@pytest.mark.parametrize('register', [MAX_CHARGE, MAX_DISCHARGE])
def test_a_refused_raise_does_not_end_control_and_the_other_limit_is_sent(register):
    with clocked(solar=0, house=3000) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 500, 500), {})
        server.refused[register] = 4
        other = MAX_CHARGE + MAX_DISCHARGE - register
        assert sent(server, driver, BatteryCommand('limits', 1000, 1000)) == [(other, 1000)]
        # Tried again with every repetition only. The former limit the device keeps showing is no other control.
        writes = run(server, driver, advance, BatteryCommand('limits', 1000, 1000), 120)
        assert [second for second, *_ in writes] == list(range(15, 120, 15))
        server.refused.clear()
        assert sent(server, driver, BatteryCommand('limits', 1000, 1000)) == [(MAX_CHARGE, 1000), (MAX_DISCHARGE, 1000)]


def test_a_refused_raise_from_a_block_is_no_other_control():
    with clocked(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused[MAX_DISCHARGE] = 4
        run(server, driver, advance, BatteryCommand('limits', 1000, 1000), 180)
        assert server.battery == 0


def test_limits_from_before_a_restart_shown_late_are_no_other_control():
    with clocked(solar=3000) as (driver, server, advance):
        server.lag = 35
        driver.apply(BatteryCommand('limits', 2000, 1500), {})
        advance(10)
        again = restarted(driver, remote_control=True)
        for _ in range(12):
            again.apply(BatteryCommand('limits', 1000, 1200), {})
            advance(5)
        assert server.battery == 1000
        # Later on another control is noticed again.
        run(server, again, advance, BatteryCommand('limits', 1000, 1200), 90)
        server.command_of_another(MAX_CHARGE, 3000)
        advance(40)
        with pytest.raises(ModbusError) as failure:
            again.apply(BatteryCommand('limits', 1000, 1200), {})
        assert failure.value.reason == 'forcible_foreign'
        again.close()


@pytest.mark.parametrize('lost,seconds', [((1000, 1200), 20), ((0, 1200), 20), (None, 70), (None, 62)],
                         ids=['the next one', 'one in between', 'none, but it expired', 'none, but it just expired'])
def test_a_command_shown_late_after_a_lost_or_expired_one_is_no_other_control(lost, seconds):
    with clocked(solar=3000) as (driver, server, advance):
        server.lag = 80
        driver.apply(BatteryCommand('limits', 2000 if lost == (0, 1200) else 0, 0), {})
        if lost:
            advance(20)
            server.refused[MAX_CHARGE] = 'landed'
            with pytest.raises(OSError):
                driver.apply(BatteryCommand('limits', *lost), {})
            server.refused.clear()
        advance(seconds)
        run(server, driver, advance, BatteryCommand('limits', 1000, 1200), 120)
        assert server.battery == 1000


def test_two_lost_answers_in_a_row_leave_all_three_powers_possible():
    with clocked(solar=3000) as (driver, server, advance):
        server.lag = 80
        for charge, seconds in ((0, 20), (1500, 5), (500, 5)):
            server.refused = {MAX_CHARGE: 'lost'} if charge else {}
            with suppress(OSError):
                driver.apply(BatteryCommand('limits', charge, 1200), {})
            advance(seconds)
        server.refused = {}
        run(server, driver, advance, BatteryCommand('limits', 1000, 1200), 120)


def test_a_repetition_with_a_lost_answer_does_not_make_the_own_charge_a_foreign_one():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(15)
        server.refused[SETPOINT] = 'landed'
        with pytest.raises(OSError):
            driver.apply(CHARGE, {})
        server.refused.clear()
        advance(5)
        assert sent(server, driver, CHARGE) == CHARGING


def test_the_power_of_a_lost_command_is_another_control_some_time_later():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(BatteryCommand('limits', 900, 900), {})
        server.refused[MAX_CHARGE] = 'lost'
        with pytest.raises(OSError):
            driver.apply(BatteryCommand('limits', 2900, 900), {})
        server.refused.clear()
        run(server, driver, advance, BatteryCommand('limits', 900, 900), LAG + 15)
        server.command_of_another(MAX_CHARGE, 2900)
        advance(15)
        assert refusal(driver, BatteryCommand('limits', 900, 900)).reason == 'forcible_foreign'


def test_a_command_from_before_a_restart_shown_long_after_it_is_no_other_control():
    with clocked(solar=3000, command_timeout_s=120) as (driver, server, advance):
        server.lag, server.timeout = 60, 120
        driver.apply(BatteryCommand('limits', 0, 0), {})
        again = restarted(driver, remote_control=True, command_timeout_s=120)
        advance(80)
        # Replaced only now, so it may be on display for as long again.
        run(server, again, advance, BatteryCommand('limits', 1000, 1200), 100)
        assert server.battery == 1000
        again.close()


def test_what_the_device_shows_without_a_command_proves_none():
    with clocked(solar=1000) as (driver, server, advance):
        server.lag = 60
        driver.apply(BatteryCommand('limits', 0, 0), {})
        advance(20)
        server.allowed = [3000, 3000]
        # The first command shows after this one, although the device has shown its power all the time.
        run(server, driver, advance, BatteryCommand('limits', 9000, 1200), 150)
    with clocked(solar=1000) as (driver, server, advance):
        server.lag = 60
        for command, seconds in ((HOLD, 100), (CHARGE, 20), (HOLD, 5), (BatteryCommand('grid_charge', 1000), 150)):
            run(server, driver, advance, command, seconds)


def test_the_display_of_a_full_battery_does_not_prove_a_limit_of_nothing():
    with clocked(solar=1000) as (driver, server, advance):
        server.lag = 60
        run(server, driver, advance, BatteryCommand('limits', 2000, 1500), 20)
        server.allowed = [0, 6000]
        for limits, seconds in (((0, 1500), 20), ((900, 1500), 150)):
            run(server, driver, advance, BatteryCommand('limits', *limits), seconds)


def test_an_empty_answer_does_not_prove_a_limit_of_nothing():
    with clocked(solar=1000) as (driver, server, advance):
        server.lag = 60
        run(server, driver, advance, BatteryCommand('limits', 2000, 1500), 20)
        driver.apply(BatteryCommand('limits', 0, 0), {})
        advance(15)
        server.empty = {SETPOINT: 2}
        run(server, driver, advance, BatteryCommand('limits', 0, 0), 150)


def test_the_limit_of_a_control_that_ended_before_is_no_other_control():
    with clocked(solar=3000) as (driver, server, advance):
        server.command_of_another(MAX_CHARGE, 3000)
        server.lag = 35
        advance(40)
        run(server, driver, advance, BatteryCommand('limits', 1000, 1200), 60)
        assert server.battery == 1000


def test_a_limit_replaced_long_after_it_was_sent_is_no_other_control():
    with clocked(solar=3000, command_timeout_s=120) as (driver, server, advance):
        server.lag, server.timeout = 60, 120
        advance(100)
        driver.apply(BatteryCommand('limits', 3000, 1500), {})
        advance(70)
        run(server, driver, advance, BatteryCommand('limits', 900, 900), 100)
        assert server.battery == 900


def test_a_battery_that_gets_full_is_no_other_control():
    with clocked(solar=5000) as (driver, server, advance):
        server.lag = 30
        driver.apply(HOLD, {})
        advance(5)
        server.allowed = [0, 6000]
        run(server, driver, advance, HOLD, 60)
        server.allowed = [6000, 6000]
        run(server, driver, advance, HOLD, 60)
        assert server.battery == 4500


def test_a_block_does_not_need_the_limit_it_leaves_open():
    with clocked(solar=0) as (driver, server, _):
        server.refused[MAX_CHARGE] = 4
        assert sent(server, driver, HOLD) == [(MAX_DISCHARGE, 0)] and server.battery == 0


def test_a_lost_raise_is_sent_again_at_once():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 500, 500), {})
        server.refused[MAX_CHARGE] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(BatteryCommand('limits', 1000, 1000), {})
        assert brief_device_failure(failure.value)
        server.refused.clear()
        assert len(sent(server, driver, BatteryCommand('limits', 1000, 1000))) == 2


def test_a_lost_release_is_sent_again():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(HOLD, {})
        server.refused[MAX_DISCHARGE] = 'lost'
        with pytest.raises(OSError):
            driver.release({})
        server.refused.clear()
        server.writes.clear()
        driver.release({})
        assert server.writes == FREED


def test_a_lost_end_of_a_charge_is_sent_again():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        server.refused[SETPOINT] = 'lost'
        with pytest.raises(OSError):
            driver.apply(HOLD, {})
        server.refused.clear()
        assert sent(server, driver, HOLD) == STOPPED and server.battery == 0


@pytest.mark.parametrize('command', [HOLD, BatteryCommand('limits', 0, 9000)])
def test_a_refused_restriction_is_reported_after_the_other_limit(command):
    with clocked(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 500, 500), {})
        register, other = (MAX_DISCHARGE, MAX_CHARGE) if command is HOLD else (MAX_CHARGE, MAX_DISCHARGE)
        server.refused[register] = 4
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.apply(command, {})
        assert failure.value.exception_code == 4 and server.writes == [(other, 6000)]


def test_a_former_wish_is_sent_again_after_a_change_that_was_carried_out_by_half():
    with clocked(solar=0) as (driver, server, _):
        former = BatteryCommand('limits', 500, 500)
        driver.apply(former, {})
        server.refused[MAX_DISCHARGE] = 4
        assert refusal(driver, BatteryCommand('limits', 1000, 0)).exception_code == 4
        server.refused.clear()
        assert sent(server, driver, former) == [(MAX_CHARGE, 500), (MAX_DISCHARGE, 500)]


def test_limits_the_device_does_not_take_back_end_on_their_own():
    with clocked(solar=0, house=1000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.refused.update({MAX_CHARGE: 4, MAX_DISCHARGE: 4})
        # A tighter limit than wished is no failure as long as it is in effect; the release is not done before its end.
        run(server, driver, advance, FREE, 30)
        for _ in range(30, 60, 5):
            assert refusal(driver).exception_code == 4 and server.battery == 0
            advance(5)
        advance(5)
        driver.release({})
        assert not server.writes and server.battery == -1000
        advance(LAG)
        assert driver.limits_held is False


def test_the_release_is_remembered_for_as_long_as_the_command_may_be_in_effect():
    with clocked(solar=0, command_timeout_s=120) as (driver, _, advance):
        driver.apply(HOLD, {})
        driver.release({})
        advance(120)
        assert driver.limits_held is True
        advance(5)
        assert driver.limits_held is False


def test_a_refused_command_does_not_undo_the_release_before():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        server.refused.update({MAX_CHARGE: 4, MAX_DISCHARGE: 4})
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        advance(100)
        assert driver.limits_held is False


def test_control_that_goes_on_after_a_release_has_to_be_given_back_again():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.release({})
        run(server, driver, advance, HOLD, 100)
        assert driver.limits_held is True
        server.writes.clear()
        driver.release({})
        assert server.writes == FREED


@pytest.mark.parametrize('held,after', [(None, True), (False, False)])
def test_a_refused_command_does_not_settle_an_unreadable_memory(held, after):
    with clocked(solar=0) as (driver, server, advance):
        driver.limits_held = held
        advance(PAUSE)
        server.refused[MAX_CHARGE] = server.refused[MAX_DISCHARGE] = 4
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        assert driver.limits_held is after


def test_a_busy_device_is_asked_again_for_a_grid_charge():
    with clocked(solar=0) as (driver, server, _):
        server.refused[SETPOINT] = 6
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value) and driver.grid_charge_available
        server.refused.clear()
        assert sent(server, driver, CHARGE) == CHARGING


# Setup

@pytest.mark.parametrize('words,numbers,solar,expected', [
    ({}, {}, 9000, (10240, 6000, 6000, True, True)),
    # The sun covers the house exactly: 0 W at the grid connection is a reading as well.
    ({}, {}, 500, (10240, 6000, 6000, True, True)),
    # The rating of the inverter caps what the battery allows.
    ({531: 40, 532: 2}, {1068: nan, 1076: 0}, 9000, (None, 4000, 4000, True, True)),
    ({531: 50000, 532: 0xFFFF}, {}, 9000, (10240, 5000, 5000, True, True)),
    # Full: what it allows at the moment says nothing. Cold: neither.
    ({}, {1076: 0}, 9000, (10240, 6000, 6000, True, True)),
    ({}, {1076: 900, 1078: 1200}, 9000, (10240, None, None, True, True)),
    ({}, {1076: 0, 1078: 0}, 9000, (10240, None, None, True, True)),
    # Too little AC power to tell where the meter sits.
    ({}, {172: 200, 252: 400}, 500, (10240, 6000, 6000, True, None))])
def test_the_setup_takes_size_and_powers_from_the_device(words, numbers, solar, expected):
    with kostal(words, numbers, solar=solar) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(*expected[:3], hybrid=expected[3], grid_meter=expected[4])
        assert not server.writes and not driver.client.connected


@pytest.mark.parametrize('missing', [{'errors': {106: 2}}, {'numbers': {116: nan}}])
def test_a_meter_whose_place_does_not_show_is_neither_proposed_nor_trusted_again(missing):
    with kostal(solar=9000) as (driver, server):
        server.house_side = True
        assert watts(driver.read({}, NOW))['grid'] is None
        vars(server).update(missing)
        assert watts(driver.read({}, NOW))['grid'] is None and 'grid' in driver._source_problems
    with kostal(solar=9000) as (driver, server):
        vars(server).update(missing)
        assert driver.nameplate().grid_meter is None


def test_the_setup_claims_neither_a_meter_on_the_house_side_nor_a_missing_battery():
    with kostal(solar=9000) as (driver, server):
        server.house_side = True
        assert driver.nameplate().grid_meter is None
        server.battery_inverter = True
        driver.connection.identified = None
        assert driver.nameplate().hybrid is False
    with kostal({588: 0}) as (driver, _):
        assert driver.nameplate() is None


@pytest.mark.parametrize('seconds,accepted', [(29, False), (30, True), (600, True), (601, False)])
def test_the_time_limit_has_a_range(seconds, accepted):
    parameters = {'host': '192.0.2.10', 'command_timeout_s': seconds}
    if accepted:
        BATTERY_DRIVERS['kostal_modbus'](None, parameters)
        return
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['kostal_modbus'](None, parameters)
    assert failure.value.parameter == 'command_timeout_s'


# Limits

def test_without_consent_nothing_is_written():
    with kostal() as (driver, server):
        assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge))
        with pytest.raises(UnsupportedFeature):
            driver.apply(HOLD, {})
        driver.release({})
        assert not server.writes


def test_full_power_needs_no_command():
    with clocked() as (driver, server, advance):
        assert run(server, driver, advance, FREE, 60) == [] and driver.limits_held is False
        driver.release({})
        assert not server.writes


def test_blocked_discharging_leaves_pv_charging_to_the_inverter_and_is_repeated():
    with clocked(solar=0, house=1000) as (driver, server, advance):
        assert run(server, driver, advance, HOLD, 45) == [(second, *item) for second in (0, 15, 30) for item in HELD]
        assert server.battery == 0
        server.solar = 4000
        assert server.battery == 3000


def test_the_repetition_follows_a_short_time_limit():
    with clocked(command_timeout_s=30) as (driver, server, advance):
        assert [second for second, *_ in run(server, driver, advance, HOLD, 15)] == [0, 0, 5, 5, 10, 10]


@pytest.mark.parametrize('cycle', [3, 5, 8, 11])
@pytest.mark.parametrize('timeout', [30, 60])
def test_one_lost_repetition_in_a_row_does_not_let_a_command_end(timeout, cycle):
    with clocked(solar=0, house=3000, command_timeout_s=timeout) as (driver, server, advance):
        server.timeout = timeout
        for number in range(40):
            requests = asked(server, MAX_CHARGE)
            with suppress(OSError):
                driver.apply(HOLD, {})
            if asked(server, MAX_CHARGE) > requests:
                # Every other one gets lost.
                server.refused = {} if server.refused else {MAX_CHARGE: 'lost', MAX_DISCHARGE: 'lost'}
            advance(cycle)
            assert server.battery == 0, number


def test_real_changes_of_a_limit_are_sent_at_once_and_small_ones_with_the_repetition():
    with clocked() as (driver, server, advance):
        def limits(charge, discharge):
            return sent(server, driver, BatteryCommand('limits', charge, discharge))
        assert limits(2000.9, 1500) == [(MAX_CHARGE, 2000), (MAX_DISCHARGE, 1500)]
        assert limits(2099, 1401) == []
        assert limits(2100, 1401) == [(MAX_CHARGE, 2100), (MAX_DISCHARGE, 1401)]
        assert limits(2100, 60) == [(MAX_CHARGE, 2100), (MAX_DISCHARGE, 60)]
        assert limits(2100, 0) == [(MAX_CHARGE, 2100), (MAX_DISCHARGE, 0)]
        advance(15)
        assert limits(2140, 0) == [(MAX_CHARGE, 2140), (MAX_DISCHARGE, 0)]


def test_a_battery_that_allows_almost_nothing_can_still_be_blocked():
    with clocked() as (driver, server, _):
        server.allowed = [6000, 50]
        assert sent(server, driver, HOLD) == HELD


@pytest.mark.parametrize('give_back', [lambda driver: driver.apply(FREE, {}), lambda driver: driver.release({})],
                         ids=['full power', 'release'])
def test_limits_are_given_back_at_once_and_only_once(give_back):
    with clocked() as (driver, server, advance):
        driver.apply(HOLD, {})
        assert driver.limits_held is True
        # The battery is cold by now: later it takes its former power again.
        server.allowed = [1000, 6000]
        advance(15)
        driver.apply(HOLD, {})
        server.writes.clear()
        for _ in range(3):
            give_back(driver)
            advance(5)
        assert server.writes == FREED
        # Remembered until the time limit is over and the device no longer shows them; a restart has to know.
        requests = len(server.requests)
        driver.release({})
        assert len(server.requests) == requests
        advance(70)
        assert driver.limits_held is True
        advance(10)
        assert driver.limits_held is False


def test_without_home_assistant_the_inverter_regulates_again():
    with clocked(solar=0, house=1000) as (driver, server, _):
        driver.apply(HOLD, {})
        assert server.battery == 0
        server.tick(60)
        assert server.battery == -1000


def test_limits_from_before_a_restart_are_given_back_also_when_control_was_switched_off():
    with clocked() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 0), {})
        again = restarted(driver)
        server.writes.clear()
        again.release({})
        assert server.writes == FREED
        again.close()


def test_limits_go_on_after_a_restart_without_a_pause():
    with clocked() as (driver, server, _):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=True)
        assert sent(server, again, HOLD) == HELD
        again.close()


def test_a_limit_without_effect_is_reported_and_one_that_works_again_is_not():
    with clocked(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.forced = -3000
        advance(1)
        run(server, driver, advance, HOLD, plugin.EFFECT_S)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'readback_mismatch'
        server.forced = None
        advance(5)
        driver.apply(HOLD, {})


@pytest.mark.parametrize('command,power,manager', [
    # Some devices go on discharging a little.
    (HOLD, -260, 0),
    # The inverter charges an empty battery itself.
    (BatteryCommand('limits', 0, 0), 2000, 2)])
def test_what_a_healthy_inverter_does_is_no_missing_effect(command, power, manager):
    with clocked({104: manager}) as (driver, server, advance):
        driver.apply(command, {})
        server.forced = power
        run(server, driver, advance, command, 2 * plugin.EFFECT_S)


@pytest.mark.parametrize('wish,expected', [
    (HOLD, HELD), (BatteryCommand('limits', 6000, 2000), [(MAX_CHARGE, 6000), (MAX_DISCHARGE, 2000)])],
    ids=['same wish', 'former wish'])
def test_a_lost_answer_is_brief_and_the_limits_are_sent_again(wish, expected):
    with clocked() as (driver, server, _):
        driver.apply(BatteryCommand('limits', 6000, 2000), {})
        server.refused[MAX_DISCHARGE] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(HOLD, {})
        assert brief_device_failure(failure.value)
        del server.refused[MAX_DISCHARGE]
        assert sent(server, driver, wish) == expected


def test_a_refused_first_limit_leaves_nothing_to_give_back():
    with clocked() as (driver, server, _):
        server.refused.update({MAX_CHARGE: 2, MAX_DISCHARGE: 2})
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})
        assert driver.limits_held is False
        driver.release({})
        assert not server.writes


# Conditions of control

@pytest.mark.parametrize('words,reason', [
    ({1080: 0}, 'external_control_off'), ({1080: 1}, 'external_control_off'), ({1545: 1}, 'device_group'),
    ({1545: 2}, 'device_group')])
def test_an_inverter_that_takes_no_commands_is_not_commanded(words, reason):
    with clocked(words) as (driver, server, _):
        for command in (HOLD, CHARGE):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {})
            assert failure.value.reason == reason
        assert driver.limits_held is False and not server.writes


@pytest.mark.parametrize('words,unknown', [({1080: 0x0200}, ()), ({1545: 0xFFFF}, ()), ({}, (1545,))])
def test_a_single_inverter_controlled_over_modbus_is_commanded(words, unknown):
    with clocked(words) as (driver, server, _):
        server.errors.update(dict.fromkeys(unknown, 2))
        driver.connection.identified = None
        assert sent(server, driver, HOLD) == HELD


def test_an_inverter_set_back_to_its_own_control_has_nothing_to_give_back():
    with clocked() as (driver, server, _):
        driver.apply(HOLD, {})
        server.mode = 0
        server.writes.clear()
        driver.release({})
        assert not server.writes and driver.limits_held is False


@pytest.mark.parametrize('numbers,refused', [({1078: nan}, None), ({}, 1068)])
def test_unknown_powers_of_the_battery_stop_control_before_anything_is_written(numbers, refused):
    with clocked({531: 0 if numbers else 10000}, numbers) as (driver, server, _):
        server.errors[refused] = 2
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'power_limits_invalid' and not server.writes
        assert driver.power_limits({}) is None


def test_a_full_battery_that_allows_no_charging_is_controlled_on():
    with clocked(solar=0) as (driver, server, _):
        server.allowed = [0, 6000]
        assert driver.power_limits({}) == (10000, 6000)
        assert sent(server, driver, HOLD) == [(MAX_CHARGE, 9000), (MAX_DISCHARGE, 0)]


@pytest.mark.parametrize('register,value', [(MAX_DISCHARGE, 3000), (MAX_CHARGE, 0)])
def test_limits_replaced_by_another_control_are_noticed_with_the_next_repetition(register, value):
    with clocked() as (driver, server, advance):
        driver.apply(HOLD, {})
        server.command_of_another(register, value)
        advance(5)
        driver.apply(HOLD, {})
        advance(10)
        with pytest.raises(ModbusError) as failure:
            driver.apply(HOLD, {})
        assert failure.value.reason == 'forcible_foreign'


@pytest.mark.parametrize('seconds,register,shown', [
    # The time limit in the device is shorter than entered; Home Assistant was busy for longer than it.
    (15, MAX_DISCHARGE, 6000), (60, MAX_DISCHARGE, 3000),
    # All its battery allows, or more. The inverter takes less than that, or shows no number.
    (15, MAX_DISCHARGE, 10000),
    (15, MAX_CHARGE, 4000), (15, MAX_CHARGE, nan)])
def test_values_of_the_device_itself_are_no_other_control(seconds, register, shown):
    with clocked() as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(seconds)
        server.command_of_another(register, shown)
        assert sent(server, driver, HOLD) == HELD


def test_a_battery_that_follows_a_foreign_setpoint_is_not_commanded():
    with clocked(solar=0) as (driver, server, advance):
        server.command_of_another(SETPOINT, -3000)
        advance(5)
        for command in (HOLD, CHARGE):
            with pytest.raises(ModbusError) as failure:
                driver.apply(command, {})
            assert failure.value.reason == 'forcible_foreign'
        driver.release({})
        assert not server.writes


def test_a_setpoint_the_battery_does_not_follow_is_a_leftover():
    with clocked(numbers={SETPOINT: -3000}, solar=0) as (driver, server, _):
        assert sent(server, driver, HOLD) == HELD


@pytest.mark.parametrize('seconds,watts', [(0, 3000), (60, 4000)], ids=['another power', 'the former one'])
def test_a_foreign_setpoint_after_an_own_charge_is_noticed(seconds, watts):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        advance(PAUSE)
        run(server, driver, advance, HOLD, seconds)
        server.command_of_another(SETPOINT, -watts)
        advance(5)
        with pytest.raises(ModbusError):
            driver.apply(HOLD, {})


@pytest.mark.parametrize('shown,foreign', [(2500, True), (-6000, True), (-3000, False), (0, False)])
def test_a_replaced_setpoint_ends_the_charge_with_the_cause(shown, foreign):
    # The device's own maximum or the end of the time limit is no other control.
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.command_of_another(SETPOINT, shown)
        advance(15)
        if not foreign:
            assert sent(server, driver, CHARGE) == CHARGING
            return
        with pytest.raises(ModbusError) as failure:
            driver.apply(CHARGE, {})
        assert failure.value.reason == 'forcible_foreign'


def test_an_inverter_that_does_not_show_its_commands_is_controlled_without_this_check():
    with clocked() as (driver, server, _):
        driver.connection.absent.add(SETPOINT)
        assert sent(server, driver, HOLD) == HELD


# Charging from the grid

def test_a_grid_charge_is_repeated_and_follows_real_changes():
    with clocked(solar=0) as (driver, server, advance):
        assert run(server, driver, advance, CHARGE, 45) == [(second, SETPOINT, -4000) for second in (0, 15, 30)]
        assert server.battery == 4000
        assert sent(server, driver, BatteryCommand('grid_charge', 9000)) == [(SETPOINT, -6000)]


def test_less_charging_power_counts_at_once_and_a_little_more_waits_for_the_repetition():
    with clocked(solar=0) as (driver, server, advance):
        assert sent(server, driver, CHARGE) == CHARGING
        assert sent(server, driver, BatteryCommand('grid_charge', 3990)) == [(SETPOINT, -3990)]
        assert sent(server, driver, BatteryCommand('grid_charge', 4080)) == []
        advance(plugin.RENEW_S)
        assert sent(server, driver, BatteryCommand('grid_charge', 4080)) == [(SETPOINT, -4080)]


@pytest.mark.parametrize('command,change,register,value', [
    (CHARGE, BatteryCommand('grid_charge', 3000), SETPOINT, 2500),
    (BatteryCommand('limits', 9000, 2000), BatteryCommand('limits', 9000, 1500), MAX_DISCHARGE, 5000)])
def test_another_control_is_noticed_before_a_change_as_well(command, change, register, value):
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, command, plugin.LAG_S + plugin.RENEW_S)
        driver.apply(command, {})
        advance(5)
        server.command_of_another(register, value)
        server.writes.clear()
        with pytest.raises(ModbusError) as failure:
            driver.apply(change, {})
        assert failure.value.reason == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('command,after', [(HOLD, HELD), (FREE, [])])
def test_a_grid_charge_ends_at_once_and_limits_follow_after_the_time_limit(command, after):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        writes = run(server, driver, advance, command, PAUSE + 5)
        assert writes == [(0, SETPOINT, 0), *((PAUSE, *item) for item in after)]
        # In between: the battery stands until the time limit, then the inverter regulates.
        assert server.battery == (0 if after else -1000)


@pytest.mark.parametrize('before,raised', [
    (HOLD, []), (BatteryCommand('limits', 5000, 0), []), (BatteryCommand('limits', 1000, 1000), [(MAX_CHARGE, 6000)])])
def test_a_grid_charge_follows_limits_at_once_and_none_of_them_caps_it(before, raised):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        driver.apply(before, {})
        advance(5)
        # Control counts the power from here on, so it has to flow from here on.
        assert sent(server, driver, CHARGE) == CHARGING + raised and server.battery == 4000
        assert run(server, driver, advance, CHARGE, 35) == [(15, *CHARGING[0]), (30, *CHARGING[0])]


def test_a_charge_that_is_still_capped_after_a_lost_answer_is_not_taken_for_a_success():
    with clocked(solar=0) as (driver, server, _):
        driver.apply(BatteryCommand('limits', 1000, 1000), {})
        server.refused[MAX_CHARGE] = 'lost'
        for _ in range(2):
            with pytest.raises(OSError):
                driver.apply(CHARGE, {})
            assert server.battery == 1000
        server.refused.clear()
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_change_of_mind_needs_no_pause():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        for _ in range(3):
            assert sent(server, driver, HOLD) == STOPPED and server.battery == 0
            advance(5)
            assert sent(server, driver, CHARGE) == CHARGING and server.battery == 4000


def test_everything_that_may_be_in_effect_is_kept_for_a_restart():
    with clocked(solar=0) as (driver, _, advance):
        limits = {'max_charge_power': 6000, 'max_discharge_power': 6000}
        driver.apply(HOLD, {})
        assert driver.held_settings == limits
        driver.apply(CHARGE, {})
        assert driver.held_settings == {'power_setpoint': 0, **limits}
        driver.apply(HOLD, {})
        advance(PAUSE)
        driver.apply(HOLD, {})
        assert driver.held_settings == limits


def test_a_charge_that_returns_after_a_refused_end_can_be_ended_later():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.refused[SETPOINT] = 4
        assert refusal(driver, HOLD).exception_code == 4
        server.refused.clear()
        advance(15)
        assert sent(server, driver, CHARGE) == CHARGING
        assert sent(server, driver, HOLD) == STOPPED


def test_the_pause_also_counts_after_a_release():
    with clocked(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.writes.clear()
        driver.release({})
        driver.release({})
        assert server.writes == STOPPED
        assert sent(server, driver, HOLD) == []
        advance(PAUSE)
        assert sent(server, driver, HOLD) == HELD


def test_a_grid_charge_from_before_a_restart_is_ended_before_limits_follow():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        again = restarted(driver, remote_control=True)
        assert sent(server, again, HOLD) == STOPPED
        assert sent(server, again, HOLD) == []
        advance(PAUSE)
        assert sent(server, again, HOLD) == HELD
        again.close()


@pytest.mark.parametrize('options', [{}, {'remote_control': True, 'grid_charge_supported': True}])
def test_a_grid_charge_from_before_a_restart_is_ended_by_the_release(options):
    with clocked(solar=0) as (driver, server, _):
        driver.apply(CHARGE, {})
        again = restarted(driver, **options)
        server.writes.clear()
        again.release({})
        assert server.writes == STOPPED
        again.close()


@pytest.mark.parametrize('held', [None, True], ids=['mark unreadable', 'mark without values'])
@pytest.mark.parametrize('command', [HOLD, FREE, CHARGE])
@pytest.mark.parametrize('before', [HOLD, BatteryCommand('limits', 1000, 1000), BatteryCommand('grid_charge', 5000)])
def test_what_may_be_in_effect_after_a_restart_is_neither_kept_alive_nor_guessed(before, command, held):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        driver.apply(before, {})
        advance(50)
        again = restarted(driver, remote_control=True, grid_charge_supported=True)
        again.limits_held, again.held_settings = held, {}
        if command is CHARGE:
            assert sent(server, again, command)[0] == CHARGING[0] and server.battery == 4000
        else:
            # Whatever it was: 0 W ends it, and nothing follows before the time limit is over.
            assert sent(server, again, command) == STOPPED and server.battery == 0
            assert run(server, again, advance, command, PAUSE) == []
            assert sent(server, again, command) == (HELD if command is HOLD else [])
        again.close()


@pytest.mark.parametrize('held,allowed', [(True, False), (True, True), (None, True), (None, False)])
def test_a_release_after_a_restart_ends_an_unknown_command(held, allowed):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(50)
        again = restarted(driver, remote_control=allowed)
        again.limits_held, again.held_settings = held, {}
        server.writes.clear()
        again.release({})
        # Without a mark and without consent nothing is written.
        assert server.writes == (STOPPED if held or allowed else [])
        advance(PAUSE)
        assert server.battery == -1000
        again.close()


@pytest.mark.parametrize('kept', [{}, {'max_charge_power': 6000, 'max_discharge_power': 6000}])
@pytest.mark.parametrize('released', [False, True])
def test_another_control_is_noticed_again_some_time_after_a_restart(released, kept):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=True)
        again.held_settings = kept
        with patch.object(driver, 'read', again.read):
            if released:
                advance(PAUSE)
                again.release({})
                advance(2 * LAG)
            run(server, again, advance, HOLD, PAUSE + LAG + 15)
            server.command_of_another(SETPOINT, -3000)
            advance(15)
            assert refusal(again, HOLD).reason == 'forcible_foreign'
        again.close()


def test_a_charge_from_before_a_restart_that_cannot_be_ended_is_no_other_control():
    with clocked(solar=0, command_timeout_s=600) as (driver, server, advance):
        server.timeout = 600
        driver.apply(CHARGE, {})
        again = restarted(driver, remote_control=True, grid_charge_supported=True, command_timeout_s=600)
        server.refused[SETPOINT] = 4
        for _ in range(0, 595, 35):
            assert refusal(again).exception_code == 4 and again.limits_held is True
            advance(35)
            again.read({}, NOW)
        advance(15)
        again.release({})
        assert server.battery < 0
        again.close()


@GIVE_BACK
def test_a_charge_that_cannot_be_ended_counts_until_its_time_limit_is_over(command):
    with clocked(solar=0, house=1000) as (driver, server, advance):
        driver.apply(CHARGE, {})
        server.refused[SETPOINT] = 4
        requests = asked(server, SETPOINT)
        for _ in range(0, 60, 5):
            assert refusal(driver, command).exception_code == 4 and server.battery == 4000
            advance(5)
        # Read each time, but written only once: that might keep it alive.
        assert sum(function == 16 for function, *_ in server.requests[-(asked(server, SETPOINT) - requests):]) <= 1
        advance(5)
        server.writes.clear()
        give(driver, command)
        assert server.writes == (HELD if command is HOLD else [])


@GIVE_BACK
@pytest.mark.parametrize('before,register,value', [
    (CHARGE, SETPOINT, 2500), (CHARGE, SETPOINT, -6000 + 101), (HOLD, MAX_DISCHARGE, 2900), (HOLD, SETPOINT, -3000)])
def test_the_command_of_another_control_is_not_overwritten_when_giving_back(before, register, value, command):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(before, {})
        server.command_of_another(register, value)
        advance(15)
        server.writes.clear()
        if command:
            assert refusal(driver, command).reason == 'forcible_foreign'
            # What control does next.
            driver.release({})
        else: driver.release({})
        assert not server.writes and driver.limits_held is False


def test_another_control_is_remembered_until_the_release():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.command_of_another(SETPOINT, -3000)
        advance(15)
        assert refusal(driver, HOLD).reason == 'forcible_foreign'
        # The battery does not follow it at this moment, so nothing would tell any more.
        server.forced = 0
        advance(1)
        server.writes.clear()
        driver.release({})
        assert not server.writes


def test_a_control_that_goes_on_with_its_limit_is_another_control():
    with clocked(solar=0) as (driver, server, advance):
        def overwritten():
            # It was there before the first command and is on display at every check.
            server.command_of_another(MAX_DISCHARGE, 2900)
            advance(5)
        overwritten()
        for _ in range(0, LAG, 5):
            driver.apply(HOLD, {})
            overwritten()
        assert refusal(driver, HOLD).reason == 'forcible_foreign'


def test_the_power_of_an_own_charge_long_ago_is_another_control():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(PAUSE + LAG + 5)
        server.command_of_another(SETPOINT, -4000)
        advance(5)
        assert refusal(driver, HOLD).reason == 'forcible_foreign'


@pytest.mark.parametrize('minutes,reason', [(5, 'readback_mismatch'), (15, 'forcible_foreign')])
def test_an_earlier_charge_that_shows_again_is_another_control_only_some_time_later(minutes, reason):
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, CHARGE, 20)
        run(server, driver, advance, HOLD, minutes * 60)
        server.command_of_another(SETPOINT, -4000)
        advance(15)
        assert refusal(driver, HOLD).reason == reason


def test_the_own_charge_shown_late_after_a_release_is_no_other_control():
    with clocked(solar=0) as (driver, server, advance):
        server.lag = 100
        driver.apply(CHARGE, {})
        server.refused[SETPOINT] = 4
        assert refusal(driver).exception_code == 4
        advance(LAG)
        driver.release({})
        driver.read({}, NOW)
        assert driver.limits_held is False
        advance(15)
        # The surplus happens to charge the battery with the power of the charge that has ended.
        server.solar = 4000 + server.house
        driver.read({}, NOW)
        driver.apply(HOLD, {})


def test_a_charge_that_ended_before_a_restart_and_is_shown_late_is_no_other_control():
    with clocked(solar=0) as (driver, server, advance):
        server.lag = 90
        run(server, driver, advance, CHARGE, 30)
        run(server, driver, advance, HOLD, PAUSE + 10)
        server.solar = 4000 + server.house
        again = restarted(driver, remote_control=True)
        again.read({}, NOW)
        assert server.display[SETPOINT] == -4000 and server.battery == 4000
        again.apply(HOLD, {})
        again.close()


def test_a_limit_replaced_during_a_charge_is_another_control():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        driver.apply(CHARGE, {})
        server.command_of_another(MAX_DISCHARGE, 2900)
        server.writes.clear()
        assert refusal(driver, HOLD).reason == 'forcible_foreign' and not server.writes


def test_a_setpoint_after_the_end_of_an_own_charge_is_another_control():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(PAUSE + 5)
        server.command_of_another(SETPOINT, -2700)
        advance(5)
        server.writes.clear()
        assert refusal(driver, CHARGE).reason == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('invalid,register,value', [
    (MAX_CHARGE, SETPOINT, -3000), (MAX_DISCHARGE, SETPOINT, -3000), (SETPOINT, MAX_DISCHARGE, 2900)])
def test_a_value_that_is_no_number_does_not_hide_another_control(invalid, register, value):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        server.numbers[invalid] = nan
        server.command_of_another(register, value)
        advance(15)
        server.writes.clear()
        assert refusal(driver, HOLD).reason == 'forcible_foreign' and not server.writes


@pytest.mark.parametrize('reason,words', [('device_group', {1545: 1}), ('device_identity', {535: 0x4142})])
def test_a_device_that_may_not_be_controlled_by_now_is_left_alone(reason, words):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        again = restarted(driver, remote_control=True)
        original, server.words = server.words, {**server.words, **words}
        server.writes.clear()
        for _ in range(3):
            assert refusal(again).reason == refusal(again, HOLD).reason == reason
            assert again.limits_held is True
        # What was in effect has ended by now.
        with patch.object(driver, 'read'):
            advance(PAUSE)
        again.release({})
        assert not server.writes and again.limits_held is False
        server.words = original
        again.close()


# Commands that are acknowledged, but not carried out

@pytest.mark.parametrize('before,after,register,former', [
    (BatteryCommand('limits', 2000, 1500), BatteryCommand('limits', 900, 900), MAX_DISCHARGE, 1500),
    (BatteryCommand('limits', 2000, 200), HOLD, MAX_DISCHARGE, 200),
    (CHARGE, BatteryCommand('grid_charge', 1000), SETPOINT, -4000)])
def test_a_reduction_that_is_not_carried_out_is_noticed_after_the_time_for_the_display(before, after, register, former):
    with clocked(solar=0) as (driver, server, advance):
        run(server, driver, advance, before, 30)
        # Only the display tells: the battery does what it should, as if by chance.
        server.deaf, server.forced = True, 1000 if before == CHARGE else None
        with patch.object(server, 'timeout', 9999), patch.object(plugin, 'EFFECT_S', 9999):
            run(server, driver, advance, after, LAG)
            assert server.display[register] == former
            assert refusal(driver, after).reason == 'readback_mismatch'
            # Sent again each time, and good again once it shows.
            server.deaf = False
            assert refusal(driver, after).reason == 'readback_mismatch'
            driver.apply(after, {})


def test_a_stop_that_is_not_carried_out_is_noticed():
    with clocked(solar=0, command_timeout_s=600) as (driver, server, advance):
        server.timeout, server.deaf = 600, False
        driver.apply(CHARGE, {})
        advance(5)
        server.deaf = True
        assert refusal(driver, HOLD).reason == 'readback_mismatch'
        # Without a display the battery tells.
        driver.connection.absent.add(SETPOINT)
        advance(plugin.EFFECT_S)
        assert refusal(driver, HOLD).reason == 'readback_mismatch'


def test_limits_that_never_show_are_noticed_and_one_expired_in_between_is_not():
    with clocked(solar=0, house=100) as (driver, server, advance):
        server.deaf = True
        run(server, driver, advance, HOLD, LAG)
        assert refusal(driver, HOLD).reason == 'readback_mismatch'
        server.deaf = False
        assert refusal(driver, HOLD).reason == 'readback_mismatch'
        run(server, driver, advance, HOLD, LAG)
        server.commands.clear()
        advance(15)
        assert sent(server, driver, HOLD) == HELD


def test_a_lost_answer_to_the_start_of_a_charge_still_lets_it_be_ended():
    with clocked(solar=0) as (driver, server, _):
        server.refused[SETPOINT] = 'lost'
        with pytest.raises(OSError) as failure:
            driver.apply(CHARGE, {})
        assert brief_device_failure(failure.value) and driver.limits_held is True
        del server.refused[SETPOINT]
        assert sent(server, driver, HOLD) == STOPPED


def test_a_refused_charge_is_no_failure_of_the_control_and_the_limits_stay():
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(PAUSE)
        server.refused[SETPOINT] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert dict(driver.held_settings) == {'max_charge_power': 6000, 'max_discharge_power': 6000}
        assert sent(server, driver, HOLD) == HELD


def test_a_refused_first_charge_leaves_nothing_behind():
    with clocked(solar=0) as (driver, server, advance):
        server.refused[SETPOINT] = 4
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert driver.limits_held is False and sent(server, driver, HOLD) == HELD  # Without a pause.
        # Another control is still noticed, also with the refused power.
        advance(15)
        server.command_of_another(SETPOINT, -4000)
        advance(5)
        assert refusal(driver, HOLD).reason == 'forcible_foreign'


@pytest.mark.parametrize('refused', [4, None])
def test_a_charge_the_device_no_longer_takes_is_ended_before_control_holds_it(refused):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(15)
        write = server.write
        server.write = lambda address, words: 4 if refused or any(words) else write(address, words)
        server.writes.clear()
        with pytest.raises(ModbusError if refused else GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert server.writes == ([] if refused else STOPPED)


@pytest.mark.parametrize('expired', [False, True])
def test_a_refused_limit_is_only_harmless_while_a_tighter_one_is_in_effect(expired):
    with clocked(solar=0, house=3000) as (driver, server, advance):
        driver.apply(HOLD, {})
        advance(62 if expired else 20)
        server.refused[MAX_DISCHARGE] = 4
        wish = BatteryCommand('limits', 9000, 500)
        for _ in range(3):
            if expired:
                assert refusal(driver, wish).exception_code == 4
            else:
                driver.apply(wish, {})
        assert server.battery == (-3000 if expired else 0)


def test_a_refused_block_is_reported_although_the_battery_allows_hardly_anything_right_now():
    with clocked(solar=0) as (driver, server, _):
        server.allowed, server.refused[MAX_DISCHARGE] = [6000, 50], 4
        assert refusal(driver, HOLD).exception_code == 4


@pytest.mark.parametrize('before,after,register,writes', [
    (HOLD, None, MAX_DISCHARGE, HELD), (HOLD, FREE, MAX_CHARGE, HELD), (CHARGE, HOLD, SETPOINT, CHARGING),
    (CHARGE, None, SETPOINT, CHARGING)])
def test_a_plan_that_returns_after_a_lost_answer_is_sent_again(before, after, register, writes):
    with clocked(solar=0) as (driver, server, _):
        driver.apply(before, {})
        server.refused[register] = 'landed'
        with pytest.raises(OSError):
            give(driver, after)
        server.refused.clear()
        assert sent(server, driver, before) == writes


def test_a_charge_without_effect_is_given_up_and_a_working_one_clears_the_count():
    with clocked(solar=0) as (driver, server, advance):
        def attempt():
            server.follows = False
            advance(PAUSE)
            with pytest.raises(GridChargeUnavailable):
                run(server, driver, advance, CHARGE, plugin.START_S + 15)
            assert server.writes == STOPPED and not driver.grid_charge_available
            server.writes.clear()
            with pytest.raises(GridChargeUnavailable):
                driver.apply(CHARGE, {})
            assert not server.writes  # Not tried again at once; control holds the charge meanwhile.
            advance(plugin.RETRY_S)
        for _ in range(3):
            for _ in range(plugin.ATTEMPTS - 1):
                attempt()
            assert driver.grid_charge_available
            server.follows = True
            run(server, driver, advance, CHARGE, 10)
            driver.apply(FREE, {})
        for _ in range(plugin.ATTEMPTS):
            attempt()
        assert not driver.grid_charge_available


@pytest.mark.parametrize('soc,watts,power', [(99, 4000, 20), (50, 100, 60), (50, 5000, 5400)])
def test_a_nearly_full_battery_a_small_order_and_a_little_more_are_no_failure(soc, watts, power):
    with clocked({514: soc}, solar=0) as (driver, server, advance):
        server.forced = power
        run(server, driver, advance, BatteryCommand('grid_charge', watts), 400)


def test_what_the_battery_did_before_a_charge_is_no_failure_of_it():
    with clocked(solar=0) as (driver, server, advance):
        server.forced = -3000
        run(server, driver, advance, HOLD, 115)
        run(server, driver, advance, CHARGE, 60)


@pytest.mark.parametrize('soc,watts,power', [(50, 200, 0), (50, 100, -200), (50, 4000, -3000), (99, 4000, -3000),
                                             (50, 1000, 4000)])
def test_every_charge_without_the_ordered_effect_is_given_up(soc, watts, power):
    with clocked({514: soc}, solar=0) as (driver, server, advance):
        server.forced = power
        with pytest.raises(GridChargeUnavailable):
            run(server, driver, advance, BatteryCommand('grid_charge', watts), 200)
        assert server.writes == STOPPED
        # Control holds the charge instead; what the battery did before is no failure of that.
        driver.apply(HOLD, {})
        for _ in range(plugin.ATTEMPTS - 1):
            advance(plugin.RETRY_S)
            assert driver.grid_charge_available
            with pytest.raises(GridChargeUnavailable):
                run(server, driver, advance, BatteryCommand('grid_charge', watts), 200)
        advance(plugin.RETRY_S)
        assert not driver.grid_charge_available


@pytest.mark.parametrize('options,inverter', [({'grid_charge_supported': False}, False), ({}, True)],
                         ids=['not allowed', 'PLENTICORE BI'])
def test_a_planned_grid_charge_is_declined_without_writing(options, inverter):
    with clocked(solar=0, **options) as (driver, server, _):
        server.battery_inverter = inverter
        driver.connection.identified = None
        with pytest.raises(GridChargeUnavailable):
            driver.apply(CHARGE, {})
        assert driver.features.grid_charge and not driver.grid_charge_available and not server.writes
        assert sent(server, driver, HOLD) == HELD


def test_a_tiny_grid_charge_holds_the_battery_instead():
    with clocked(solar=0) as (driver, server, _):
        assert sent(server, driver, BatteryCommand('grid_charge', 50)) == [(MAX_CHARGE, 50), (MAX_DISCHARGE, 0)]


@pytest.mark.parametrize('order', [0, 1])
def test_every_write_is_reported_in_watts_with_its_name(order):
    with clocked({5: order}, solar=0) as (driver, _, advance):
        reported = []
        driver.write_listener = lambda *item: reported.append(item)
        driver.apply(HOLD, {})
        advance(PAUSE)
        driver.apply(CHARGE, {})
        assert reported == [('max_charge_power', 6000), ('max_discharge_power', 0), ('power_setpoint', -4000)]


# PV inverter

@pytest.mark.parametrize('name,battery', [('PIKO IQ', 0), ('PLENTICORE plus', 0), ('PLENTICORE plus', 4)])
def test_the_pv_variant_reads_an_inverter_and_says_whether_it_has_a_battery(name, battery):
    data = name.encode().ljust(32, b'\0')
    words = {768 + index: int.from_bytes(data[2 * index:2 * index + 2]) for index in range(16)}
    with kostal({**words, 588: battery}, solar=3000, kind='inverter') as (driver, _):
        assert driver.has_storage() is bool(battery) and not driver.client.connected
        assert watts(driver.read({}, NOW))['solar'] == 3000
    if name == 'PIKO IQ':
        with kostal(words) as (driver, _), pytest.raises(ModbusError):
            driver.read({}, NOW)


# Less power counts as freed only once the inverter shows it or its battery follows

@contextmanager
def two_storages():
    """A site of two inverters with a common clock: ``step(command)`` is one cycle of control."""
    with clocked(solar=0) as (_, first, advance), kostal(solar=0) as (_, second):
        site = DeviceSite(None, [{
            'id': f'kostal{number}', 'name': f'Kostal {number}', 'kind': 'battery', 'plugin': 'kostal_modbus',
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True,
                           'grid_charge_supported': True, 'grid_meter_enabled': number == 0},
            'charge_w': 4000, 'discharge_w': 4000, 'capacity_wh': 10000}
            for number, server in enumerate((first, second))])

        def step(command):
            try:
                site.apply(replace(command, min_soc=10, max_soc=90), {})
                return None
            except OSError as failure:
                return failure
            finally:
                advance(5)
                second.tick(5)
        try:
            yield first, second, step
        finally:
            site.close()


def test_a_second_storage_only_gets_the_power_the_first_has_given_up():
    with two_storages() as (first, second, step):
        second.words[514] = 90
        assert step(CHARGE) is None and (first.battery, second.battery) == (4000, 0)
        # Full now, but it acknowledges the end of the charge without ending it.
        first.words[514], second.words[514], first.deaf, first.forced = 90, 50, True, 4000
        # As long as its time limit has not ended the charge.
        for _ in range(5):
            failure = step(CHARGE)
            assert failure.reason == 'readback_mismatch' and brief_device_failure(failure)
            assert second.battery <= 0
        first.deaf, first.forced = False, None
        for _ in range(20):
            step(CHARGE)
        assert first.battery <= 0 and second.battery == 4000


@pytest.mark.parametrize('lag,waits', [(0, 0), (2, 4)])
def test_a_reduction_waits_a_moment_for_the_inverter_to_show_it(lag, waits):
    with clocked(solar=0) as (driver, server, advance):
        # The battery needs longer than the display.
        server.lag, server.forced = lag, -3000
        assert sent(server, driver, HOLD) == HELD and server.waits.call_count == waits


@pytest.mark.parametrize('before,command,forced', [
    (CHARGE, HOLD, 4000), (CHARGE, FREE, 4000), (CHARGE, BatteryCommand('grid_charge', 1000), 4000),
    (None, HOLD, -2000), (BatteryCommand('limits', 3000, 3000), BatteryCommand('limits', 1000, 3000), 3000)])
def test_a_reduction_that_does_not_show_and_the_battery_does_not_follow_is_no_success(before, command, forced):
    with clocked(solar=0) as (driver, server, advance):
        if before:
            driver.apply(before, {})
            advance(5)
        server.deaf, server.forced = True, forced
        for _ in range(3):
            assert refusal(driver, command).reason == 'readback_mismatch'
            advance(5)
        server.deaf, server.forced = False, None
        # The end of a charge is not sent again, since that might prolong it: the time limit ends it.
        advance(PAUSE if before == CHARGE else 10)
        driver.apply(command, {})


@pytest.mark.parametrize('registers', [None, 2], ids=['shown late', 'not shown at all'])
def test_a_late_or_missing_display_is_no_failure_while_the_battery_follows(registers):
    with clocked(solar=6000) as (driver, server, advance):
        server.lag, server.allowed = 60, [6000, 6000]
        if registers:
            server.errors[SETPOINT, 8] = registers
        for command in (CHARGE, HOLD, FREE, BatteryCommand('limits', 2000, 2000), BatteryCommand('limits', 0, 0)):
            run(server, driver, advance, command, 90)
        assert not server.waits.called


@pytest.mark.parametrize('seconds', [62, 70], ids=['maybe over', 'over'])
def test_a_limit_that_expired_before_it_showed_is_not_awaited_any_more(seconds):
    with clocked(solar=0) as (driver, server, advance):
        server.lag = 80
        driver.apply(BatteryCommand('limits', 1000, 1000), {})
        advance(seconds)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_limit_that_had_not_shown_is_not_awaited_after_another_control_was_found():
    with clocked(solar=0) as (driver, server, advance):
        server.lag = 80
        driver.apply(BatteryCommand('limits', 1000, 1000), {})
        server.lag = 0
        # The limits of this plugin cap it as well.
        server.command_of_another(SETPOINT, -1000)
        advance(15)
        assert refusal(driver, BatteryCommand('limits', 1000, 1000)).reason == 'forcible_foreign'
        driver.release({})
        assert driver.limits_held is False
        server.command_of_another(SETPOINT, 0)
        advance(5)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


def test_a_limit_with_a_lost_answer_is_not_awaited_during_a_charge():
    with clocked(solar=0) as (driver, server, advance):
        server.lag = 80
        driver.apply(BatteryCommand('limits', 1000, 1000), {})
        advance(5)
        server.refused[MAX_DISCHARGE] = 'lost'
        with pytest.raises(OSError):
            driver.apply(BatteryCommand('limits', 1000, 500), {})
        server.refused.clear()
        advance(5)
        driver.apply(CHARGE, {})
        assert server.battery == 4000


@pytest.mark.parametrize('numbers', [{MAX_DISCHARGE: nan}, {200: nan}], ids=['limit', 'battery'])
def test_a_value_that_is_no_number_does_not_tell_that_the_battery_follows(numbers):
    with clocked(solar=0) as (driver, server, advance):
        server.numbers.update(numbers)
        server.deaf, server.forced = True, -2000
        assert refusal(driver, HOLD).reason == 'readback_mismatch'


def test_a_battery_that_does_not_stand_after_a_charge_is_noticed_also_with_a_long_time_limit():
    with clocked(solar=0, command_timeout_s=600) as (driver, server, advance):
        server.timeout = 600
        driver.apply(CHARGE, {})
        driver.apply(HOLD, {})
        server.forced = 2000
        advance(5)
        run(server, driver, advance, HOLD, plugin.EFFECT_S)
        assert refusal(driver, HOLD).reason == 'readback_mismatch'


def test_a_battery_a_little_beyond_a_high_limit_is_noticed():
    with clocked(solar=0) as (driver, server, advance):
        command = BatteryCommand('limits', 5000, 5000)
        driver.apply(command, {})
        server.forced = 5400
        advance(5)
        run(server, driver, advance, command, plugin.EFFECT_S)
        assert refusal(driver, command).reason == 'readback_mismatch'


def test_an_empty_answer_does_not_show_a_reduction():
    with clocked(solar=0) as (driver, server, advance):
        server.deaf, server.forced = True, -2000
        server.words = dict.fromkeys(range(SETPOINT, SETPOINT + 8), 0)
        assert refusal(driver, HOLD).reason == 'readback_mismatch'


def test_an_inverter_that_looks_after_its_battery_need_not_do_less():
    with clocked(solar=0) as (driver, server, advance):
        server.deaf, server.forced = True, 2000
        server.words[104] = 1
        run(server, driver, advance, BatteryCommand('limits', 0, 0), 30)


# Who may be written to

UNSUITED = {'group': {1545: 1}, 'maker': {535: 0x4142}, 'product': {768: 0x4142, 769: 0x4142, 770: 0x4142}}


@pytest.mark.parametrize('command', [HOLD, CHARGE, None])
@pytest.mark.parametrize('change', UNSUITED.values(), ids=UNSUITED)
def test_a_device_that_took_the_place_of_the_inverter_is_never_written_to(change, command):
    with clocked(solar=0) as (driver, server, advance):
        driver.apply(CHARGE, {})
        advance(5)
        server.words.update(change)
        driver.client.close()
        server.writes.clear()
        assert refusal(driver, command).reason in ('device_identity', 'device_group')
        assert not server.writes and driver.limits_held is True


def test_a_device_that_changes_in_the_middle_of_a_command_is_not_written_to():
    with clocked(solar=0) as (driver, server, advance):
        def change():
            server.words[1545] = 1
            driver.client.close()
        with patch.object(driver, '_check_shown', side_effect=change):
            assert refusal(driver, HOLD).reason == 'device_group'
        assert not server.writes and driver.limits_held is False
