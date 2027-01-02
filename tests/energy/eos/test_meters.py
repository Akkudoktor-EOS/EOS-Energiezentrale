"""Who sends EOS an energy: what its configuration says and what each choice changes."""
import pytest

from custom_components.eos_energiezentrale.energy.eos.meters import (
    KEEP, KEYS, LEAVE, SEND, OwnMeters, adapter_reads, default_choice, learning, meter_keys, meter_patch, meter_states, unsendable,
)

OWN = OwnMeters(meter_keys(), frozenset(KEYS))
LOAD, HOUSE = KEYS['load'], KEYS['house']
HEAT = {'devices': {'heat_sources': {'heat': {'enabled': True}}}}


def eos(keys=(), entities=(), adapter=True, **more):
    return {'measurement': {'load_emr_keys': list(keys)}, 'adapter': {
        'provider': ['HomeAssistant'] if adapter else [], 'homeassistant': {'load_emr_entity_ids': list(entities)}}, **more}


@pytest.mark.parametrize('configuration, state, others, choice', [
    ({}, 'missing', [], SEND),
    ({'measurement': None, 'adapter': None, 'devices': None}, 'missing', [], SEND),
    (eos([LOAD]), 'own', [], SEND),
    (eos([LOAD + '-2']), 'outdated', [], SEND),
    (eos([LOAD, LOAD + '-2']), 'outdated', [], SEND),
    (eos(['node_red']), 'other', ['node_red'], LEAVE),
    (eos([], ['sensor.house']), 'other', ['sensor.house'], LEAVE),
    # EOS enters what its adapter reads in the keys: that is one meter, not two.
    (eos(['sensor.house'], ['sensor.house']), 'other', ['sensor.house'], LEAVE),
    # Without an answer both stay: no meter is removed for the user.
    (eos([LOAD], ['sensor.house']), 'parallel', ['sensor.house'], LEAVE),
    (eos([LOAD + '-2', 'node_red']), 'parallel', ['node_red'], LEAVE),
    # An adapter that is off reads nothing, and what it entered in the keys while it was on gets no values.
    (eos([LOAD], ['sensor.house'], adapter=False), 'own', [], SEND),
    (eos(['sensor.house'], ['sensor.house'], adapter=False), 'missing', [], SEND),
    (eos(['sensor.house', 'node_red'], ['sensor.house'], adapter=False), 'other', ['node_red'], LEAVE),
    (eos([HOUSE], **HEAT), 'own', [], SEND),
    (eos([LOAD], **HEAT), 'outdated', [], SEND)])
def test_the_configuration_of_eos_says_who_sends_an_energy(configuration, state, others, choice):
    row = meter_states(configuration, OWN)['load']
    assert (row['state'], row['others'], default_choice(row)) == (state, others, choice)


def test_accepted_meters_are_asked_about_again_only_when_they_change():
    own = OwnMeters(OWN.keys, OWN.measured, {'load': ['east']})
    assert meter_states(eos([LOAD, 'east']), own)['load']['state'] == 'accepted'
    assert meter_states(eos(['east', LOAD]), own)['load']['state'] == 'accepted'
    assert meter_states(eos([LOAD, 'east', 'west']), own)['load']['state'] == 'parallel'
    assert meter_states(eos([LOAD, 'west']), own)['load']['state'] == 'parallel'
    # EOS waits for a former key of the Energiezentrale, which gets no values any more.
    assert meter_states(eos([LOAD + '-2', 'east']), own)['load']['state'] == 'parallel'


def test_leaving_meters_side_by_side_renews_a_former_own_key():
    former = eos(['east', LOAD + '-2', 'sensor.house'], ['sensor.house'])
    assert meter_patch(former, OWN, {'load': LEAVE}) == {'measurement': {'load_emr_keys': [LOAD, 'east', 'sensor.house']}}
    # The accepted meters stay accepted with the new key.
    renewed = eos([LOAD, 'east', 'sensor.house'], ['sensor.house'])
    own = OwnMeters(OWN.keys, OWN.measured, {'load': ['east', 'sensor.house']})
    assert meter_states(renewed, own)['load']['state'] == 'accepted'
    # Nothing is written while the key is the current one, a single meter from elsewhere stays alone, and a
    # former key alone is only renewed by sending.
    for configuration in (eos(['east', LOAD]), eos(['east']), eos([LOAD + '-2'])):
        assert meter_patch(configuration, OWN, {'load': LEAVE}) == {}


def test_the_lists_of_an_adapter_that_is_off_are_left_alone():
    # Nothing reads them, so nothing can enter them again; they are the user's.
    off = eos([], ['sensor.house'], adapter=False)
    assert meter_patch(off, OWN, {'load': SEND}) == {'measurement': {'load_emr_keys': [LOAD]}}
    assert meter_patch(eos([LOAD], ['sensor.house'], adapter=False), OWN, {'load': SEND}) == {}
    # The key it left behind makes room for the value the Energiezentrale sends; the list of the adapter stays.
    assert meter_patch(eos(['sensor.house'], ['sensor.house'], adapter=False), OWN, {'load': SEND}) == {
        'measurement': {'load_emr_keys': [LOAD]}}


def test_a_former_key_nothing_fills_any_more_goes_when_the_meters_are_left():
    own = OwnMeters(meter_keys(heat_measured=False), frozenset({'load'}))
    planned = eos([LOAD, 'node_red'], **HEAT)
    assert meter_states(planned, own)['load']['state'] == 'parallel'
    assert meter_patch(planned, own, {'load': LEAVE}) == {'measurement': {'load_emr_keys': ['node_red']}}
    assert meter_states(eos(['node_red'], **HEAT), own)['load']['state'] == 'other'


def test_a_value_that_is_not_measured_cannot_replace_a_meter():
    silent = OwnMeters(OWN.keys, frozenset({'solar'}))
    for configuration, refused in ((eos(['node_red']), ['load']), (eos([LOAD, 'node_red']), ['load']),
                                   (eos([LOAD + '-2']), []), (eos(), [])):
        assert unsendable(meter_states(configuration, silent), {'load': SEND, 'solar': SEND}) == refused
    assert unsendable(meter_states(eos([LOAD, 'node_red']), silent), {'load': KEEP}) == []
    assert unsendable(meter_states(eos(['node_red']), OWN), {'load': SEND}) == []


@pytest.mark.parametrize('choice, keys, entities', [
    (SEND, [LOAD], []), (KEEP, ['node_red', 'sensor.house'], ['sensor.house']), (LEAVE, None, None)])
def test_a_choice_leaves_one_meter_and_the_adapter_cannot_bring_the_other_back(choice, keys, entities):
    configuration = eos(['node_red', 'sensor.house', LOAD], ['sensor.house'])
    patch = meter_patch(configuration, OWN, {'load': choice})
    assert patch.get('measurement', {}).get('load_emr_keys') == keys
    assert patch.get('adapter', {}).get('homeassistant', {}).get('load_emr_entity_ids') == ([] if choice == SEND else None)
    assert adapter_reads(configuration, patch) is (choice != SEND)


def test_keeping_others_never_leaves_an_energy_without_a_meter():
    assert meter_patch(eos([LOAD]), OWN, {'load': KEEP}) == {}


def test_a_heat_pump_eos_plans_without_a_measured_power_takes_the_own_load_back():
    own = OwnMeters(meter_keys(heat_measured=False), frozenset({'load'}))
    row = meter_states(eos([LOAD], **HEAT), own)['load']
    assert row['key'] is None and not row['available']
    assert meter_patch(eos([LOAD], **HEAT), own, {'load': SEND}) == {'measurement': {'load_emr_keys': []}}
    # Nothing better than the meter from elsewhere.
    assert meter_patch(eos(['node_red'], **HEAT), own, {'load': SEND}) == {}


def test_other_sources_and_another_meter_of_the_user_are_another_key():
    assert meter_keys(lambda name: 3 if name == 'solar' else 1)['solar'] == KEYS['solar'] + '-3'
    one, two = meter_keys(load_meter='sensor.one'), meter_keys(load_meter='sensor.two')
    assert one['load'] == one['house'] != two['load'] and 'sensor' not in one['load']


@pytest.mark.parametrize('load, pv, expected', [
    ({'provider': 'LoadAkkudoktorAdjusted'}, {'provider': 'PVForecastAkkudoktor', 'akkudoktor': {'calibration_enabled': True}}, (True, True)),
    ({'provider': 'LoadAkkudoktor'}, {'provider': 'PVForecastAkkudoktor', 'akkudoktor': {'calibration_enabled': False}}, (False, False)),
    # An EOS that cannot learn yet, and forecasts that never do.
    ({'provider': 'LoadAkkudoktor', 'providers': ['LoadAkkudoktor']}, {'provider': 'PVForecastAkkudoktor', 'akkudoktor': {}}, (None, None)),
    ({'provider': 'LoadVrm'}, {'provider': 'PVForecastVrm', 'akkudoktor': {'calibration_enabled': True}}, (None, None)),
    (None, {'provider': 'PVForecastAkkudoktor', 'akkudoktor': None}, (None, None)),
])
def test_whether_a_forecast_of_eos_learns_from_its_meter(load, pv, expected):
    configuration = {'load': load, 'pvforecast': pv}
    assert learning(configuration) == dict(zip(('load', 'solar'), expected))
    rows = meter_states(configuration, OWN)
    assert (rows['load']['learns'], rows['solar']['learns'], rows['grid_import']['learns']) == (*expected, None)


@pytest.mark.parametrize('keys, former', [
    (['node_red', LOAD + '-2'], True), (['node_red', LOAD], False), (['node_red', LOAD, LOAD + '-2'], False), (['node_red'], False)])
def test_a_former_key_next_to_another_meter_is_told_apart(keys, former):
    assert meter_states(eos(keys), OWN)['load']['former'] is former
