"""Einspeisesperre: no grid export while the feed-in price is negative."""
from collections import Counter
from dataclasses import replace
from datetime import timedelta
import logging
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.export_block import (
    EXPORT_BLOCK_LEAD_S, ExportBlock, valid_tariff,
)
from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.sanitiser import battery_command
from custom_components.eos_energiezentrale.energy.views.status import view_state
from custom_components.eos_energiezentrale.flow.validation import validate_options

from helpers.common import DEFAULTS, NOW, temporary_project_directory
from helpers.controller import FleetCase
from helpers.shadow import ShadowSite
from helpers.solarassistant import Rig, entity, normal_day

SELECT = 'solar_export_when_battery_full'
BLOCK_START = NOW + timedelta(hours=4)


def slots(negative, start=NOW - timedelta(hours=1), count=96, minutes=15, missing=()):
    """A feed-in series of 15-minute slots; ``negative`` and ``missing`` are slot numbers."""
    rows = []
    for number in range(count):
        if number in missing:
            continue
        begin = start + timedelta(minutes=minutes * number)
        rows.append({'time': begin.isoformat(), 'end': (begin + timedelta(minutes=minutes)).isoformat(),
                     'price_ct': -3.5 if number in negative else 6.0})
    return {'series': rows}


def block_with(tariff):
    block = ExportBlock()
    block.store(tariff)
    return block


# Slot 20 starts at NOW + 4 h: four negative slots, 16:00 to 17:00 of the day of the tests.
DAY = slots(range(20, 24))


def decided(block, now, unknown='allow', supported=True):
    return block.decide(now, unknown == 'block', supported)


# 1 and 7: a day with a block; the lead and the end ---------------------------------------------------

def test_a_day_with_a_negative_block_costs_exactly_two_writes_of_the_pv_export_select():
    block, times = block_with(DAY), []
    states = {}

    def setup(rig):
        rig.ha.rows[entity(SELECT)]['state'] = 'Enabled'
        original = rig.ha.set
        rig.ha.set = lambda entity_id, value: (times.append((rig.now, entity_id, value)), original(entity_id, value))[1]

    def guard(now, command):
        states[now] = decided(block, now)
        return block.guard(command)

    rig, writes = normal_day(guard=guard, setup=setup)
    baseline, base_writes = normal_day()
    selects = [(when, value) for when, entity_id, value in times if entity_id == entity(SELECT)]
    assert [value for _, value in selects] == ['Disabled', 'Enabled']
    assert BLOCK_START - timedelta(seconds=EXPORT_BLOCK_LEAD_S) <= selects[0][0] <= BLOCK_START
    # The select goes back at the first cycle after the block ended (17:00 and one cycle).
    assert BLOCK_START + timedelta(hours=1) <= selects[1][0] <= BLOCK_START + timedelta(hours=1, seconds=20)
    # Nothing else costs a write: the same day without the block writes the same other settings.
    rest = Counter({key: count for key, count in writes.items() if key != SELECT})
    assert rest == Counter({key: count for key, count in base_writes.items() if key != SELECT})
    assert writes[SELECT] == 2
    assert set(states.values()) == {'off', 'negative_price'}


def test_the_block_starts_within_the_lead_before_a_negative_slot_and_ends_at_the_first_other_slot():
    block = block_with(DAY)
    assert decided(block, BLOCK_START - timedelta(seconds=EXPORT_BLOCK_LEAD_S + 1)) == 'off'
    assert decided(block, BLOCK_START - timedelta(seconds=EXPORT_BLOCK_LEAD_S - 1)) == 'negative_price'
    assert decided(block, BLOCK_START + timedelta(hours=1) - timedelta(seconds=1)) == 'negative_price'
    assert decided(block, BLOCK_START + timedelta(hours=1)) == 'off'


# 2: a plugin without export control ----------------------------------------------------------------

def test_a_plugin_without_export_control_only_shows_that_it_cannot_block(directory):
    assert ShadowSite(directory).app.control_battery_driver().features.export_control is False
    block = block_with(DAY)
    command = BatteryCommand('limits', 1000, 1000)
    assert decided(block, BLOCK_START, supported=False) == 'unsupported'
    assert block.guard(command) is command


def test_a_driver_without_export_control_refuses_a_blocked_command_as_a_guard():
    driver = Rig().driver
    driver.features = replace(driver.features, export_control=False)
    with pytest.raises(UnsupportedFeature):
        driver.apply(BatteryCommand('limits', export_allowed=False), {})
    with pytest.raises(Exception):
        battery_command(BatteryCommand('limits', export_allowed='no'))


class SiteCase:
    """A shadow-mode site whose storage is declared able to block export."""

    def __init__(self, directory, supported=True, **options):
        self.site = ShadowSite(directory, **options)
        self.app = self.site.app
        self.driver = self.app.control_battery_driver()
        self.driver.features = replace(self.driver.features, export_control=supported)
        self.sent = []
        apply = self.driver.apply
        self.driver.apply = lambda command, states: (self.sent.append(command), apply(command, states))[1]

    def feedin(self, tariff):
        self.app.config.eos.feedin_accounting.return_value = tariff

    def tick(self, seconds):
        return self.site.tick(seconds)


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


# 3: shadow mode ------------------------------------------------------------------------------------

def test_shadow_mode_shows_the_blocked_command_and_writes_nothing(directory):
    case = SiteCase(directory)
    case.feedin(slots(range(0, 96), start=NOW - timedelta(hours=1)))
    case.app.set_control(battery='shadow')
    case.tick(0)
    case.tick(134)
    assert case.sent and all(command.export_allowed is False for command in case.sent)
    assert case.site.ha.writes == []
    assert case.app.live['export_block'] == 'negative_price'
    assert 'export_allowed=False' in case.site.commands('battery')[0]['mode']


# 4: unknown price ----------------------------------------------------------------------------------

@pytest.mark.parametrize('option, blocked', [('allow', False), ('block', True)])
def test_an_unknown_price_blocks_only_by_option(option, blocked):
    # A gap of one slot: no row covers the time.
    block = block_with(slots((), missing={20}))
    assert decided(block, BLOCK_START + timedelta(minutes=5), unknown=option) == ('price_unknown' if blocked else 'off')
    # With the block the switches are two: at the lead before the gap and at its end.
    states = [decided(block, NOW + timedelta(minutes=minute), unknown=option) for minute in range(0, 600, 5)]
    changes = sum(1 for first, second in zip(states, states[1:]) if first != second)
    assert changes == (2 if blocked else 0)


def test_without_any_answer_the_price_is_unknown():
    block = ExportBlock()
    assert decided(block, NOW) == 'off' and decided(block, NOW, unknown='block') == 'price_unknown'


def test_a_failed_read_keeps_the_cached_series_while_it_covers_the_time(directory, caplog):
    case = SiteCase(directory)
    app = case.app
    app.apply_feedin(slots(range(20, 24)), NOW)
    with caplog.at_level(logging.WARNING):
        app.apply_feedin(None, NOW, OSError('down'))
        app.apply_feedin({'unexpected': 1}, NOW)
    assert app.export_block.price_at(BLOCK_START) == -3.5
    assert 'OSError' in caplog.text


def test_the_tariff_is_read_at_the_start_and_then_every_five_minutes_while_the_storage_is_controlled(directory):
    case = SiteCase(directory)
    case.feedin({'constant_ct': 7})
    case.tick(0)
    assert case.app.config.eos.feedin_accounting.call_count == 0, 'the storage is not controlled yet'
    case.app.set_control(battery='shadow')
    case.tick(10)
    case.tick(120)
    assert case.app.config.eos.feedin_accounting.call_count == 1
    case.tick(310)
    assert case.app.config.eos.feedin_accounting.call_count == 2


# 5: constant tariffs -------------------------------------------------------------------------------

@pytest.mark.parametrize('value, state', [(8.0, 'off'), (0.0, 'off'), (-2.0, 'negative_price')])
def test_a_constant_tariff_blocks_only_when_negative(value, state):
    block = block_with({'constant_ct': value})
    assert all(decided(block, NOW + timedelta(hours=hour)) == state for hour in range(30))


def test_an_invalid_tariff_is_not_kept():
    assert valid_tariff({'constant_ct': 'x'}) is None and valid_tariff({'series': 3}) is None
    with pytest.raises(ValueError):
        ExportBlock().store({'constant_ct': None})


# 6: a planned export during a block ----------------------------------------------------------------

def test_a_planned_battery_export_becomes_limits_during_a_block():
    block = block_with({'constant_ct': -1})
    decided(block, NOW)
    guarded = block.guard(BatteryCommand('grid_discharge', 0, 3000))
    assert (guarded.mode, guarded.discharge_w, guarded.export_allowed) == ('limits', 3000, False)
    assert block.guard(None) is None
    grid_charge = block.guard(BatteryCommand('grid_charge', 2000))
    assert grid_charge.mode == 'grid_charge' and grid_charge.export_allowed is False
    decided(block_with({'constant_ct': 1}), NOW)
    assert ExportBlock().guard(BatteryCommand('grid_discharge', 0, 3000)).mode == 'grid_discharge'


# 8: the fleet --------------------------------------------------------------------------------------

class FleetBlock(FleetCase):
    def test_the_fleet_applies_the_block_to_the_shared_storage_and_its_vehicles_share_the_state(self):
        app, _, _, _ = self.setup_fleet()
        app.battery_driver.features = replace(app.battery_driver.features, export_control=True)
        app.config.eos.feedin_accounting.return_value = {'constant_ct': -4.0}
        app.set_armed(True)
        app.tick(NOW, 0)
        app.tick(NOW + timedelta(seconds=20), 20)
        commands = [call.args[0] for call in app.battery_driver.apply.call_args_list]
        assert commands and all(command.export_allowed is False for command in commands)
        assert all(child.export_block is app.export_block for _, child, _ in app.controllers)
        assert app.live['export_block'] == 'negative_price'
        app.battery_driver.apply.reset_mock()
        app.config.eos.feedin_accounting.return_value = {'constant_ct': 4.0}
        app.last_feedin_fetch = -1000
        app.tick(NOW + timedelta(seconds=40), 40)
        assert app.battery_driver.apply.call_args_list
        assert all(call.args[0].export_allowed is True for call in app.battery_driver.apply.call_args_list)
        assert app.live['export_block'] == 'off'


# Notices -------------------------------------------------------------------------------------------

@pytest.mark.parametrize('supported, option, price, reason', [
    (True, 'allow', -1, 'negative_price'), (False, 'allow', -1, 'unsupported'), (True, 'block', None, 'price_unknown')])
def test_the_block_is_shown_as_an_info_notice(directory, supported, option, price, reason):
    case = SiteCase(directory, supported, export_block_unknown_price=option)
    case.feedin({'constant_ct': price} if price is not None else {'series': []})
    case.app.set_control(battery='shadow')
    case.tick(0)
    state = case.app.snapshot(NOW)
    assert state['live']['export_block'] == reason
    notices = [notice for notice in view_state(state, NOW)['notices'] if notice['code'] == 'export_block']
    assert [(notice['message'], notice['severity']) for notice in notices] == [(f'notice.export_block_{reason}', 'info')]


def test_no_notice_without_a_block(directory):
    case = SiteCase(directory)
    case.feedin({'constant_ct': 5})
    case.app.set_control(battery='shadow')
    case.tick(0)
    assert case.app.live['export_block'] == 'off'
    assert not [notice for notice in view_state(case.app.snapshot(NOW), NOW)['notices'] if notice['code'] == 'export_block']


def test_the_state_is_logged_once_per_change(directory, caplog):
    case = SiteCase(directory)
    case.feedin({'constant_ct': -1})
    case.app.set_control(battery='shadow')
    with caplog.at_level(logging.INFO):
        for seconds in (0, 20, 40):
            case.tick(seconds)
    assert caplog.text.count('Export block: state=negative_price') == 1


# 9: the option -------------------------------------------------------------------------------------

def test_the_option_is_validated_and_defaults_to_allow():
    assert DEFAULTS['export_block_unknown_price'] == 'allow'
    assert validate_options({**DEFAULTS, 'export_block_unknown_price': 'block'}) is None
    with pytest.raises(ValueError):
        validate_options({**DEFAULTS, 'export_block_unknown_price': 'yes'})
    legacy = {key: value for key, value in DEFAULTS.items() if key != 'export_block_unknown_price'}
    assert validate_options(legacy) is None
