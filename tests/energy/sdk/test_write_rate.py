"""Writes of the inverter settings: counted per setting, shown and logged once above the limit."""
from datetime import datetime, timedelta, timezone
import logging
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.write_rate import WriteLimit, WriteRate

from helpers.common import NOW
from helpers.deye_modbus import deye
from helpers.fronius_site import site
from helpers.huawei_modbus import huawei
from helpers.victron_modbus import command, gx


def settings(rate, now):
    return {row['key']: row['today'] for row in rate.view(now)['settings']}


def test_the_day_is_the_local_one_and_the_hour_the_last_sixty_minutes():
    rate = WriteRate(WriteLimit('test'), 'test')
    rate.zone = lambda: ZoneInfo('Europe/Berlin')
    start = datetime(2026, 12, 6, 22, 30, tzinfo=timezone.utc)  # 23:30 local time.
    rate.count('mode', start)
    rate.count('mode', start + timedelta(minutes=20))
    view = rate.view(start + timedelta(minutes=20))
    assert (view['today'], view['hour'], view['since']) == (2, 2, start.isoformat())
    # After local midnight: a new day, the last 60 minutes still hold the second write.
    view = rate.view(start + timedelta(minutes=70))
    assert (view['today'], view['hour']) == (0, 1)
    assert view['days'] == {'2026-12-06': {'mode': 2}}
    assert rate.view(start + timedelta(minutes=81))['settings'] == []


def test_a_setting_over_the_limit_is_logged_once_per_day_and_a_transient_one_never(caplog):
    rate = WriteRate(WriteLimit('test', 2, frozenset({'power'})), 'deye_modbus')
    caplog.set_level(logging.WARNING)
    for index in range(5):
        for setting in ('power', 'mode'):
            rate.count(setting, NOW + timedelta(seconds=index))
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert messages[0].startswith('deye_modbus setting written 3 times today: setting=mode limit=2;')
    view = rate.view(NOW + timedelta(seconds=5))
    assert view['over_limit'] and rate.over_limit(NOW + timedelta(seconds=5))
    assert (view['today'], view['hour']) == (5, 5), 'only the settings with a limit are summed'
    assert [(row['key'], row['today'], row['transient'], row['over_limit']) for row in view['settings']] == [
        ('mode', 5, False, True), ('power', 5, True, False)]
    assert not rate.over_limit(NOW + timedelta(days=1))
    for index in range(3):
        rate.count('mode', NOW + timedelta(days=1, seconds=index))
    assert len(caplog.records) == 2


def test_only_transient_settings_never_slow_anything_down():
    rate = WriteRate(WriteLimit('test', 1, frozenset({'power'})), 'test')
    for _ in range(100):
        rate.count('power', NOW)
    assert not rate.over_limit(NOW) and not rate.view(NOW)['over_limit']


def test_entity_ids_are_never_counted():
    rate = WriteRate(WriteLimit('test'), 'test')
    for setting in ('number.private_inverter', 'Keller', '', None, 'x' * 41):
        rate.count(setting, NOW)
    assert rate.view(NOW)['settings'] == []


class Home:
    """A Home Assistant that answers every write with ``result``."""
    shadow = False
    time_zone = timezone.utc

    def __init__(self):
        self.result, self.sent = None, []
        self.rows = {'select.mode': {'state': 'Auto'}}

    def state(self, entity):
        return dict(self.rows.get(entity, {}))

    def set(self, entity, value):
        self.sent.append(entity)
        if self.result is not None:
            raise self.result


def release(home):
    driver = BATTERY_DRIVERS['fronius'](home, {'mode': 'select.mode'})
    home.rows['select.mode']['state'] = 'Charge from Grid'
    try:
        driver.release(home.states)
    except (OSError, ValueError):
        pass
    return settings(driver.write_rate, datetime.now(timezone.utc))


@pytest.mark.parametrize('result,shadow,counted', [
    (None, False, {'mode': 1}), (TimeoutError(), False, {'mode': 1}), (OSError(), False, {}), (None, True, {}),
], ids=['written', 'timeout', 'failed', 'shadow'])
def test_an_entity_write_counts_when_it_may_have_reached_the_device(monkeypatch, result, shadow, counted):
    from custom_components.eos_energiezentrale.energy.sdk import device_io
    monkeypatch.setattr(device_io, 'sleep', lambda _: None)
    home = Home()
    home.states = {'select.mode': {'state': 'Charge from Grid'}}
    home.result, home.shadow = result, shadow
    if result is None and not shadow:
        home.set = lambda entity, value: home.rows[entity].update(state=value)
    assert release(home) == counted


def test_deye_counts_its_remote_registers_without_a_limit():
    with deye() as (driver, server, _):
        driver.apply(BatteryCommand('grid_charge', 3000, 0), {})
        view = driver.write_rate.view(datetime.now(timezone.utc))
        # Entering remote mode sets the power twice: to zero first, then to the wanted value.
        assert {row['key']: row['today'] for row in view['settings']} == {
            'remote_timeout': 1, 'remote_side': 1, 'remote_strategy': 1, 'remote_power': 2, 'remote_mode': 1}
        assert all(row['transient'] for row in view['settings'])
        assert view['today'] == 0 and not view['over_limit']


def test_huawei_counts_each_acknowledged_register_once_and_the_forcible_start_without_a_limit():
    with huawei() as (driver, server, _):
        driver.apply(BatteryCommand('grid_charge', 3000, 0), {})
        rows = {row['key']: row for row in driver.write_rate.view(datetime.now(timezone.utc))['settings']}
        assert {key: row['today'] for key, row in rows.items()} == {
            'max_discharge_power': 1, 'max_charge_power': 1, 'forcible_charge_power': 1,
            'forcible_period': 1, 'forcible_command': 1}
        assert {key for key, row in rows.items() if row['transient']} == {'forcible_period', 'forcible_command'}


def test_victron_counts_only_what_differs_and_the_volatile_setpoint_has_no_limit():
    with gx() as (driver, server, _):
        driver.apply(command('limits', 5000, 3000), {})
        first = settings(driver.write_rate, datetime.now(timezone.utc))
        assert first and set(first.values()) == {1}
        driver.apply(command('limits', 5000, 3000), {})
        assert settings(driver.write_rate, datetime.now(timezone.utc)) == first
        transient = {row['key'] for row in driver.write_rate.view(datetime.now(timezone.utc))['settings']
                     if row['transient']}
        assert transient <= {'grid_setpoint_volatile'}


def test_fronius_modbus_counts_the_control_values_of_every_storage_of_a_site():
    with site(multiple_batteries=True) as (driver, _, _, _):
        driver.apply(BatteryCommand('limits', 1000, 1000, min_soc=5, max_soc=100, net_demand_w=500), {})
        storages = driver.write_rates()
        assert [name for name, _ in storages] == ['primary', 'garage']
        for _, storage in storages:
            rows = storage.write_rate.view(datetime.now(timezone.utc))['settings']
            assert rows and all(row['transient'] for row in rows)
