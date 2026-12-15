"""EEBus compressor flexibility: raise starts an offered run, anything else pauses only own runs, every command is confirmed."""
import pytest

from custom_components.eos_energiezentrale.energy.heating.eebus_flex import (
    FLEX_CONFIRM_S, NORMAL, RAISE, EebusFlex, validate_flex_options,
)
from custom_components.eos_energiezentrale.energy.heating.sg_ready import validate_sg_options
from custom_components.eos_energiezentrale.energy.sdk.device_io import DeviceConfirmationError

FLEX = {'sg_flex_state_entity': 'sensor.wp_optional_consumption', 'sg_flex_start_entity': 'button.wp_start',
        'sg_flex_pause_entity': 'button.wp_pause', 'sg_flex_resume_entity': 'button.wp_resume'}
CONTROL = {'sg_mode': 'control', **FLEX}


class Bridge:
    """Offer sensor and buttons of an EEBus bridge; ``lazy`` presses are accepted but never confirmed."""

    TRANSITIONS = {('button.wp_start', 'available'): 'running', ('button.wp_pause', 'running'): 'paused',
                   ('button.wp_resume', 'paused'): 'running'}

    def __init__(self, offer='available', **attributes):
        self.offer = offer
        self.attributes = {'pausable': True, 'min_run_s': 0, 'min_pause_s': 0, 'power_w': 2400} | attributes
        self.lazy = False
        self.pressed = []

    def state(self, entity):
        assert entity == FLEX['sg_flex_state_entity']
        return {'state': self.offer, 'attributes': dict(self.attributes)} if self.offer is not None else {}

    def set(self, entity, value):
        assert value is True
        self.pressed.append(entity.split('_')[-1])
        if not self.lazy:
            self.offer = self.TRANSITIONS.get((entity, self.offer), self.offer)


def view(state, mode='control'):
    return {'mode': mode, 'state': state, 'reason': 'plan_raise' if state == RAISE else 'plan_normal'}


def cycle(flex, bridge, state, clock, allowed=True, options=CONTROL):
    flex.sync(bridge, options, view(state), allowed, clock)
    return flex.view()


def test_a_raise_starts_the_offered_run_and_normal_pauses_it_again():
    flex, bridge = EebusFlex(), Bridge()
    assert cycle(flex, bridge, RAISE, 0) == {'flex_state': NORMAL, 'flex_offer': 'available', 'flex_note': 'flex_pending'}
    # The confirmation is read in the next cycle; only then is the run the integration's own.
    assert cycle(flex, bridge, RAISE, 5) == {'flex_state': RAISE, 'flex_offer': 'running', 'flex_note': None}
    cycle(flex, bridge, NORMAL, 10)
    assert cycle(flex, bridge, NORMAL, 15) == {'flex_state': NORMAL, 'flex_offer': 'paused', 'flex_note': None}
    cycle(flex, bridge, RAISE, 20)
    assert cycle(flex, bridge, RAISE, 25)['flex_state'] == RAISE
    assert bridge.pressed == ['start', 'pause', 'resume']
    assert flex.fault is None


def test_the_heat_pumps_minimum_run_and_pause_times_are_kept():
    flex, bridge = EebusFlex(), Bridge(min_run_s=600, min_pause_s=300)
    cycle(flex, bridge, RAISE, 0)
    cycle(flex, bridge, RAISE, 5)
    assert cycle(flex, bridge, NORMAL, 300)['flex_note'] == 'flex_min_run'
    cycle(flex, bridge, NORMAL, 605)
    cycle(flex, bridge, NORMAL, 610)
    assert cycle(flex, bridge, RAISE, 700)['flex_note'] == 'flex_min_pause'
    cycle(flex, bridge, RAISE, 910)
    assert bridge.pressed == ['start', 'pause', 'resume']


def test_a_run_that_cannot_be_paused_keeps_running():
    flex, bridge = EebusFlex(), Bridge(pausable=False)
    cycle(flex, bridge, RAISE, 0)
    cycle(flex, bridge, RAISE, 5)
    assert cycle(flex, bridge, NORMAL, 10)['flex_note'] == 'flex_not_pausable'
    assert bridge.pressed == ['start']


@pytest.mark.parametrize('offer', ['running', 'paused', 'scheduled'])
def test_a_run_started_by_someone_else_is_left_alone(offer):
    flex, bridge = EebusFlex(), Bridge(offer)
    cycle(flex, bridge, NORMAL, 0)
    cycle(flex, bridge, RAISE, 5)
    assert bridge.pressed == []
    assert flex.view()['flex_state'] == NORMAL


@pytest.mark.parametrize('offer', ['none', 'completed', 'stopped'])
def test_without_an_offer_a_raise_starts_nothing(offer):
    flex, bridge = EebusFlex(), Bridge(offer)
    assert cycle(flex, bridge, RAISE, 0) == {'flex_state': NORMAL, 'flex_offer': offer, 'flex_note': 'flex_no_offer'}
    assert bridge.pressed == []


@pytest.mark.parametrize('offer', [None, 'unavailable', 'unknown', 'something'])
def test_an_unknown_offer_is_shown_and_never_commanded(offer):
    flex, bridge = EebusFlex(), Bridge(offer)
    assert cycle(flex, bridge, RAISE, 0) == {'flex_state': None, 'flex_offer': None, 'flex_note': 'flex_unavailable'}
    assert bridge.pressed == []


@pytest.mark.parametrize('allowed, mode, state, note', [
    (False, 'control', RAISE, 'control_paused'), (True, 'shadow', RAISE, None), (True, 'control', 1, 'block_not_enabled')])
def test_without_permission_in_shadow_operation_or_for_a_block_nothing_starts(allowed, mode, state, note):
    flex, bridge = EebusFlex(), Bridge()
    flex.sync(bridge, CONTROL, view(state, mode), allowed, 0)
    assert bridge.pressed == []
    assert flex.view() == {'flex_state': NORMAL, 'flex_offer': 'available', 'flex_note': note}


def test_losing_control_permission_pauses_the_own_run():
    flex, bridge = EebusFlex(), Bridge()
    cycle(flex, bridge, RAISE, 0)
    cycle(flex, bridge, RAISE, 5)
    cycle(flex, bridge, RAISE, 10, allowed=False)
    assert bridge.pressed == ['start', 'pause'] and bridge.offer == 'paused'


def test_an_unconfirmed_command_latches_a_fault_and_only_pauses_afterwards(caplog):
    flex, bridge = EebusFlex(), Bridge()
    bridge.lazy = True
    cycle(flex, bridge, RAISE, 0)
    # Waiting for the confirmation sends nothing else.
    assert cycle(flex, bridge, RAISE, FLEX_CONFIRM_S - 1)['flex_note'] == 'flex_pending'
    with pytest.raises(DeviceConfirmationError):
        cycle(flex, bridge, RAISE, FLEX_CONFIRM_S)
    assert flex.fault['exception'] == 'DeviceConfirmationError'
    assert 'flexibility command not confirmed: action=start' in caplog.text
    bridge.lazy = False
    assert cycle(flex, bridge, RAISE, FLEX_CONFIRM_S + 5)['flex_note'] == 'flex_fault'
    assert bridge.pressed == ['start']


def test_a_run_that_starts_only_after_the_timeout_is_not_taken_as_own():
    flex, bridge = EebusFlex(), Bridge()
    bridge.lazy = True
    cycle(flex, bridge, RAISE, 0)
    with pytest.raises(DeviceConfirmationError):
        cycle(flex, bridge, RAISE, FLEX_CONFIRM_S)
    # The heat pump started after all; the run is not recognised as own, so it is left alone.
    bridge.offer, bridge.lazy = 'running', False
    cycle(flex, bridge, RAISE, FLEX_CONFIRM_S + 5)
    assert bridge.pressed == ['start']
    assert flex.view()['flex_note'] == 'flex_fault'


def test_a_failing_button_press_latches_a_fault():
    class Refusing(Bridge):
        def set(self, entity, value):
            raise RuntimeError('service failed')
    flex = EebusFlex()
    with pytest.raises(RuntimeError):
        cycle(flex, Refusing(), RAISE, 0)
    assert flex.fault['exception'] == 'RuntimeError'
    assert flex.view()['flex_note'] == 'flex_fault'


def test_without_configured_entities_there_is_nothing_to_show():
    flex = EebusFlex()
    flex.sync(Bridge(), {'sg_mode': 'control'}, view(RAISE), True, 0)
    assert flex.view() == {}


@pytest.mark.parametrize('change', [
    {'sg_flex_pause_entity': ''}, {'sg_flex_state_entity': 'button.wp_state'}, {'sg_flex_start_entity': 'switch.wp_start'},
    {'sg_flex_resume_entity': 'button.wp_pause'}, {'sg_flex_start_entity': 'button.x; rm'}, {'sg_flex_start_entity': None}])
def test_incomplete_or_wrong_entities_are_rejected(change):
    with pytest.raises(ValueError):
        validate_flex_options({**FLEX, **change})


def test_control_runs_with_eebus_alone_but_not_together_with_relays():
    validate_sg_options(CONTROL)
    assert validate_flex_options({}) is False
    with pytest.raises(ValueError, match='either'):
        validate_sg_options({**CONTROL, 'sg_relay_sg0_entity': 'switch.sg0', 'sg_relay_sg1_entity': 'switch.sg1'})
    with pytest.raises(ValueError, match='relays or EEBus'):
        validate_sg_options({'sg_mode': 'control'})
