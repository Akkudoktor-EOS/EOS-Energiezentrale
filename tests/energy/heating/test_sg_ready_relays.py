"""SG-Ready relays: only normal and raise are switched, every command is confirmed, doubt means normal."""
import logging

import pytest

from custom_components.eos_energiezentrale.energy.heating import sg_ready
from custom_components.eos_energiezentrale.energy.heating.sg_ready import (
    NORMAL, RAISE, SgRelays, input_rows, validate_sg_options,
)
from helpers.common import NOW

RELAYS = {'sg_relay_sg0_entity': 'switch.sg0', 'sg_relay_sg1_entity': 'switch.sg1'}
CONTROL = {'sg_mode': 'control', **RELAYS}


class Relays:
    """Two relays; ``stuck`` relays accept the command but keep their state."""

    def __init__(self, sg0='off', sg1='off'):
        self.rows = {'switch.sg0': sg0, 'switch.sg1': sg1}
        self.stuck = set()
        self.history = []

    def state(self, entity):
        return {'entity_id': entity, 'state': self.rows[entity]} if self.rows[entity] is not None else {}

    def set(self, entity, value):
        self.history.append((entity, value, (self.rows['switch.sg0'], self.rows['switch.sg1'])))
        if entity not in self.stuck:
            self.rows[entity] = 'on' if value else 'off'


@pytest.fixture(autouse=True)
def fast_confirmation(monkeypatch):
    monkeypatch.setattr(sg_ready, 'RELAY_CONFIRM_S', 0)


def view(state, mode='control'):
    return {'mode': mode, 'state': state, 'reason': 'plan_raise' if state == RAISE else 'plan_normal'}


def test_a_raise_closes_sg_1_first_and_never_passes_the_block_state():
    relays, ha = SgRelays(), Relays()
    relays.sync(ha, CONTROL, view(RAISE), True, 0)
    assert [entity for entity, *_ in ha.history] == ['switch.sg1', 'switch.sg0']
    assert relays.view() == {'relay_state': RAISE, 'relay_note': None}
    relays.sync(ha, CONTROL, view(NORMAL), True, 5)
    # Back to normal SG_0 opens first; (closed, open) would be the block state 1.
    assert [entity for entity, value, _ in ha.history[2:]] == ['switch.sg0', 'switch.sg1']
    assert all(before != ('on', 'off') for *_, before in ha.history)
    assert ha.rows == {'switch.sg0': 'off', 'switch.sg1': 'off'}
    assert relays.view() == {'relay_state': NORMAL, 'relay_note': None}


def test_a_recommended_block_keeps_the_contacts_normal():
    relays, ha = SgRelays(), Relays()
    relays.sync(ha, CONTROL, view(1), True, 0)
    assert ha.history == []
    assert relays.view() == {'relay_state': NORMAL, 'relay_note': 'block_not_enabled'}


@pytest.mark.parametrize(('options', 'recommendation', 'allowed', 'note'), [
    (CONTROL, view(RAISE), False, 'control_paused'),
    ({'sg_mode': 'shadow', **RELAYS}, view(RAISE, 'shadow'), True, None),
    ({'sg_mode': 'off', **RELAYS}, None, True, None),
])
def test_without_control_configured_relays_are_opened(options, recommendation, allowed, note):
    # Relays left closed, e.g. from before a restart or a change of operation, are opened.
    relays, ha = SgRelays(), Relays('on', 'on')
    relays.sync(ha, options, recommendation, allowed, 0)
    assert ha.rows == {'switch.sg0': 'off', 'switch.sg1': 'off'}
    assert relays.view() == {'relay_state': NORMAL, 'relay_note': note}


def test_without_relays_nothing_is_switched_or_shown():
    relays, ha = SgRelays(), Relays('on', 'on')
    relays.sync(ha, {'sg_mode': 'shadow'}, view(RAISE, 'shadow'), True, 0)
    assert ha.history == [] and relays.view() == {}


def test_an_unavailable_relay_is_not_commanded_and_stays_visible():
    relays, ha = SgRelays(), Relays(sg1=None)
    relays.sync(ha, CONTROL, view(RAISE), True, 0)
    assert ha.history == []
    assert relays.view() == {'relay_state': None, 'relay_note': 'relay_unavailable'}


def test_an_unconfirmed_command_latches_normal_and_retries_once_a_minute(caplog):
    relays, ha = SgRelays(), Relays()
    ha.stuck.add('switch.sg0')
    with caplog.at_level(logging.INFO, logger=sg_ready.__name__), pytest.raises(ValueError):
        relays.sync(ha, CONTROL, view(RAISE), True, 0)
    assert relays.fault['exception'] == 'DeviceConfirmationError'
    # SG_1 is closed alone: state 3, never the block state.
    assert relays.view() == {'relay_state': 3, 'relay_note': 'relay_fault'}
    assert 'Heat pump SG-Ready relay command not confirmed: target=4 error=DeviceConfirmationError' in caplog.text
    ha.stuck.clear()
    relays.sync(ha, CONTROL, view(RAISE), True, 30)
    assert len(ha.history) == 2  # no new command before a minute
    relays.sync(ha, CONTROL, view(RAISE), True, 60)
    # The fault holds normal although raise is still recommended.
    assert ha.rows == {'switch.sg0': 'off', 'switch.sg1': 'off'}
    assert relays.view() == {'relay_state': NORMAL, 'relay_note': 'relay_fault'}


def test_a_forced_release_does_not_wait_for_the_retry():
    relays, ha = SgRelays(), Relays()
    ha.stuck.add('switch.sg0')
    with pytest.raises(ValueError):
        relays.sync(ha, CONTROL, view(RAISE), True, 0)
    ha.stuck.clear()
    relays.sync(ha, CONTROL, view(RAISE), False, 1, force=True)
    assert ha.rows == {'switch.sg0': 'off', 'switch.sg1': 'off'}


def test_relay_states_are_logged_on_change_only(caplog):
    relays, ha = SgRelays(), Relays()
    with caplog.at_level(logging.INFO, logger=sg_ready.__name__):
        relays.sync(ha, CONTROL, view(RAISE), True, 0)
        relays.sync(ha, CONTROL, view(RAISE), True, 5)
        relays.sync(ha, CONTROL, view(1), True, 10)
    assert [record.getMessage() for record in caplog.records] == [
        'Heat pump SG-Ready relays: state=4 note=none',
        'Heat pump SG-Ready relays: state=2 note=block_not_enabled']


@pytest.mark.parametrize('options', [
    {'sg_mode': 'control'},
    {'sg_mode': 'control', 'sg_relay_sg0_entity': 'switch.sg0'},
    {'sg_relay_sg0_entity': 'switch.sg0'},
    {'sg_relay_sg0_entity': 'switch.sg0', 'sg_relay_sg1_entity': 'switch.sg0'},
    {**RELAYS, 'sg_relay_sg1_entity': 'sensor.sg1'},
    {**RELAYS, 'sg_block_request_entity': 'switch.sg1'},
])
def test_invalid_relay_options_are_refused(options):
    with pytest.raises(ValueError):
        validate_sg_options(options)


def test_valid_relay_options_are_accepted():
    validate_sg_options(CONTROL)
    validate_sg_options({'sg_mode': 'shadow', 'sg_relay_sg0_entity': 'input_boolean.a', 'sg_relay_sg1_entity': 'switch.b'})


def test_the_relays_appear_in_the_diagnostics_inputs():
    states = {'switch.sg0': {'state': 'on', 'last_updated': NOW.isoformat()},
              'switch.sg1': {'state': 'unavailable', 'last_updated': NOW.isoformat()}}
    rows = {row['key']: row for row in input_rows(states, RELAYS, NOW)}
    assert (rows['sg_relay_sg0']['state'], rows['sg_relay_sg0']['available']) == (True, True)
    assert (rows['sg_relay_sg1']['state'], rows['sg_relay_sg1']['reason']) == (None, 'state_unavailable')
