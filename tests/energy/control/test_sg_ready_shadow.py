"""The controller recommends an SG-Ready state; it switches the relays only in operation control."""
from datetime import timedelta

import pytest

from helpers.common import NOW
import helpers.controller as requirements


@pytest.fixture
def control():
    fixture = requirements.ControllerCase()
    fixture.setUp()
    states = fixture.states

    def with_heat_pump(**values):
        rows = states(**values)
        when = values.get('when', NOW)
        rows.update({'sensor.room': requirements.state(21.4, '°C', when),
                     'sensor.outdoor': requirements.state(3, '°C', when),
                     'sensor.dhw': requirements.state(50, '°C', when),
                     'input_boolean.stove': {'state': fixture.stove, 'attributes': {}, 'last_updated': NOW.isoformat()}})
        return rows

    fixture.stove = 'off'
    fixture.states = with_heat_pump
    fixture.config.options.update(room_temperature_entity='sensor.room', outdoor_temperature_entity='sensor.outdoor',
                                  sg_dhw_temperature_entity='sensor.dhw', sg_block_request_entity='input_boolean.stove')
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def tick(control, minutes=0):
    now = NOW + timedelta(minutes=minutes)
    control.ha.states.return_value = control.states(soc=.4, when=now)
    control.app.tick(now, minutes * 60)
    return control.app.snapshot(now)


def test_switched_off_there_is_no_recommendation(control):
    control.stove = 'on'
    assert tick(control)['sg_ready'] is None


def test_the_stove_request_is_recommended_as_block_without_switching(control):
    control.config.options.update(sg_mode='shadow')
    control.stove = 'on'
    view = tick(control)['sg_ready']
    assert (view['mode'], view['state'], view['reason']) == ('shadow', 1, 'external_request')
    assert not any('stove' in str(call) for call in control.ha.set.call_args_list)
    control.stove = 'off'
    # Without an EOS heat plan the heat pump runs normally.
    assert tick(control, 1)['sg_ready']['reason'] == 'no_plan'


def test_the_configured_inputs_reach_the_diagnostics_even_when_switched_off(control):
    control.stove = 'on'
    rows = {row['key']: row for row in tick(control)['heat_inputs']}
    assert set(rows) == {'sg_block_request', 'sg_dhw_temperature'}
    assert rows['sg_block_request']['state'] is True and rows['sg_dhw_temperature']['value'] == 50


def heat_plan(now_w, rest_w=1000.0):
    rows = []
    for index in range(96):
        begin = NOW + timedelta(minutes=15 * index)
        rows.append({'time': begin.isoformat(), 'end': (begin + timedelta(minutes=15)).isoformat(),
                     'heat_planned': now_w if index == 0 else rest_w,
                     'room_min': 20.0, 'room_target': 21.0, 'room_max': 23.0})
    return rows


@pytest.fixture
def relays(control, monkeypatch):
    from custom_components.eos_energiezentrale.energy.heating import sg_ready
    monkeypatch.setattr(sg_ready, 'RELAY_CONFIRM_S', 0)
    rows = {'switch.sg0': 'off', 'switch.sg1': 'off'}
    stuck = set()

    def put(entity, value):
        if entity in rows and entity not in stuck:
            rows[entity] = 'on' if value else 'off'

    control.ha.state.side_effect = lambda entity: {'state': rows[entity]} if entity in rows else {}
    control.ha.set.side_effect = put
    control.config.options.update(sg_mode='control', sg_relay_sg0_entity='switch.sg0', sg_relay_sg1_entity='switch.sg1')
    # The EOS plan is not fetched here; the heat plan is given.
    control.app.update_eos = lambda now, clock: None
    control.app.thermal = heat_plan(4000.0)
    control.relays, control.stuck = rows, stuck
    return control


def test_with_control_enabled_a_planned_raise_closes_both_contacts(relays):
    relays.app.armed = True
    view = tick(relays)['sg_ready']
    assert (view['mode'], view['state'], view['relay_state'], view['relay_note']) == ('control', 4, 4, None)
    assert relays.relays == {'switch.sg0': 'on', 'switch.sg1': 'on'}


def test_without_control_permission_the_contacts_stay_normal(relays):
    view = tick(relays)['sg_ready']
    assert (view['state'], view['relay_state'], view['relay_note']) == (4, 2, 'control_paused')
    assert relays.relays == {'switch.sg0': 'off', 'switch.sg1': 'off'}


def test_switching_control_off_opens_the_contacts(relays):
    relays.app.armed = True
    tick(relays)
    relays.app.set_armed(False, persist=False)
    assert relays.relays == {'switch.sg0': 'off', 'switch.sg1': 'off'}


def test_an_unconfirmed_relay_is_a_notice_and_does_not_stop_other_control(relays):
    relays.app.armed = True
    relays.stuck.add('switch.sg0')
    data = tick(relays)
    assert data['errors']['sg_relay'] == 'DeviceConfirmationError'
    assert data['sg_ready']['relay_note'] == 'relay_fault'
    assert relays.app.armed
    relays.stuck.clear()
    data = tick(relays, 2)
    # Normal until the integration starts again; the notice stays.
    assert relays.relays == {'switch.sg0': 'off', 'switch.sg1': 'off'}
    assert data['errors']['sg_relay'] == 'DeviceConfirmationError'


def test_a_fleet_child_leaves_the_heat_pump_to_the_primary_controller(relays):
    relays.app.armed = True
    relays.app.heat_pump_owner = False
    assert tick(relays)['sg_ready'] is None
    assert relays.relays == {'switch.sg0': 'off', 'switch.sg1': 'off'}


@pytest.fixture
def flex(control):
    offer = {'state': 'available'}
    pressed = []

    def state(entity):
        if entity == 'sensor.wp_flex':
            return {'state': offer['state'], 'attributes': {'pausable': True}}
        return {}

    def press(entity, value):
        pressed.append(entity)
        offer['state'] = {'button.wp_start': 'running', 'button.wp_pause': 'paused',
                          'button.wp_resume': 'running'}[entity]

    control.ha.state.side_effect = state
    control.ha.set.side_effect = press
    control.config.options.update(sg_mode='control', sg_flex_state_entity='sensor.wp_flex', sg_flex_start_entity='button.wp_start',
                                  sg_flex_pause_entity='button.wp_pause', sg_flex_resume_entity='button.wp_resume')
    control.app.update_eos = lambda now, clock: None
    control.app.thermal = heat_plan(4000.0)
    control.offer, control.pressed = offer, pressed
    return control


def test_with_eebus_a_planned_raise_starts_the_offered_compressor_run(flex):
    flex.app.armed = True
    tick(flex)
    view = tick(flex, 1)['sg_ready']
    assert (view['state'], view['flex_state'], view['flex_offer'], view['flex_note']) == (4, 4, 'running', None)
    assert flex.pressed == ['button.wp_start']
    assert 'relay_state' not in view


def test_with_eebus_switching_control_off_pauses_the_own_run(flex):
    flex.app.armed = True
    tick(flex)
    tick(flex, 1)
    flex.app.set_armed(False, persist=False)
    tick(flex, 2)
    assert flex.pressed == ['button.wp_start', 'button.wp_pause']
    assert flex.offer['state'] == 'paused'


def test_an_unconfirmed_eebus_command_is_a_notice_and_does_not_stop_other_control(flex, monkeypatch):
    from custom_components.eos_energiezentrale.energy.heating import eebus_flex
    monkeypatch.setattr(eebus_flex, 'FLEX_CONFIRM_S', 30)
    flex.ha.set.side_effect = lambda entity, value: flex.pressed.append(entity)
    flex.app.armed = True
    tick(flex)
    data = tick(flex, 1)
    assert data['errors']['sg_flex'] == 'DeviceConfirmationError'
    assert data['sg_ready']['flex_note'] == 'flex_fault'
    assert flex.app.armed
    assert flex.pressed == ['button.wp_start']
