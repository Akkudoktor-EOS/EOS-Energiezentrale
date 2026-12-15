"""Digital twin of heat pump, building and hot water cylinder (normal operation against SG-Ready)."""
import logging

import pytest

from custom_components.eos_energiezentrale.energy.heating import twin as module
from custom_components.eos_energiezentrale.energy.heating.presets import profile
from custom_components.eos_energiezentrale.energy.heating.sg_ready import BLOCK, NORMAL, RAISE
from custom_components.eos_energiezentrale.energy.heating.twin import HeatTwin, checked_config, validate_twin_options

CONFIG = {
    'room_model': {'room_loss_per_hour': .05, 'room_mass_exchange_per_hour': .5, 'mass_capacity_ratio': 10.,
                   'heat_gain_kelvin_per_kwh': 1.},
    'curve': {'design_outdoor_temperature_c': -14, 'heating_limit_outdoor_temperature_c': 16,
              'min_flow_temperature_c': 34, 'max_flow_temperature_c': 53, 'reference_room_temperature_c': 21,
              'room_target_correction_gain': 1},
    'cop_points': profile('wolf_cha07')['cop_points'], 'comfort': [20, 21, 23], 'max_electric_w': 4800, 'standby_w': 20,
}
# Without a cylinder model unless a test sets one.
OPTIONS = {'sg_twin_dhw_volume_l': 0}
STEP = 300


def inputs(**changes):
    return {'outdoor_c': 2., 'heat_w': 400., 'dhw_active': False, 'dhw_c': None, 'sg_mode': 'shadow',
            'sg_state': NORMAL, **changes}


def run(model, steps, options=OPTIONS, config=CONFIG, **changes):
    """Energy of both twins over ``steps`` five-minute steps [kWh] and the last result."""
    energy, result = {'normal': 0., 'optimized': 0.}, None
    for _ in range(steps):
        result = model.step(config, options, inputs(**changes), STEP)
        for name in energy:
            energy[name] += result[name + '_w'] * STEP / 3.6e6
    return energy, result


@pytest.mark.parametrize(('change', 'reason'), [
    ({'room_model': None}, 'room_model_missing'),
    ({'curve': {**CONFIG['curve'], 'heating_limit_outdoor_temperature_c': -20}}, 'curve_missing'),
    ({'cop_points': []}, 'profile_unsupported'),
    ({'cop_points': [{'outdoor_temperature_c': 2, 'delivery_temperature_c': 35, 'cop': 0}]}, 'profile_unsupported'),
    ({'comfort': [22, 21, 23]}, 'comfort_missing'),
    ({'max_electric_w': None}, 'power_missing'),
])
def test_incomplete_eos_values_name_what_is_missing(change, reason):
    assert checked_config({**CONFIG, **change}) == {'reason': reason}
    assert checked_config({'reason': 'heat_pump_disabled'}) == {'reason': 'heat_pump_disabled'}
    assert checked_config(None) == {'reason': 'config_unavailable'}


def test_the_normal_twin_holds_the_comfort_target_and_needs_more_input_when_colder():
    model = HeatTwin()
    mild, _ = run(model, 48, outdoor_c=8.)
    cold, _ = run(model, 48, outdoor_c=-5.)
    assert model.view()['normal']['room_c'] == pytest.approx(21., abs=.01)
    assert cold['normal'] > mild['normal'] > 0
    # Without an SG-Ready request the optimized twin is the normal one.
    assert cold['optimized'] == pytest.approx(cold['normal'])


def test_above_the_heating_limit_only_the_standby_input_remains():
    _, result = run(HeatTwin(), 12, outdoor_c=18.)
    assert result['normal_w'] == pytest.approx(CONFIG['standby_w'])


def test_a_raise_stores_heat_in_the_building_that_saves_input_afterwards():
    model = HeatTwin()
    run(model, 24)
    raised, _ = run(model, 12, sg_state=RAISE)
    assert model.view()['optimized']['room_c'] == pytest.approx(22., abs=.01)
    assert raised['optimized'] > raised['normal']
    after, _ = run(model, 12, sg_state=NORMAL)
    # The building gives the stored heat back: the optimized twin needs less until it is used up.
    assert after['optimized'] < after['normal']
    assert model.view()['optimized']['room_c'] >= 21. - 1e-6


def test_the_raise_never_exceeds_the_comfort_maximum():
    model = HeatTwin()
    run(model, 24, options={**OPTIONS, 'sg_twin_raise_k': 3.}, sg_state=RAISE)
    assert model.view()['optimized']['room_c'] == pytest.approx(23., abs=.01)


def test_a_block_stops_the_compressor_and_holds_the_room_above_its_comfort_minimum():
    # A light building that cools quickly.
    light = {**CONFIG, 'room_model': {**CONFIG['room_model'], 'room_loss_per_hour': .1, 'mass_capacity_ratio': 1.}}
    model = HeatTwin()
    run(model, 12, config=light)
    _, result = run(model, 1, config=light, sg_state=BLOCK, outdoor_c=-10.)
    assert result['optimized_w'] == pytest.approx(CONFIG['standby_w'])
    rooms = []
    for _ in range(48):
        _, result = run(model, 1, config=light, sg_state=BLOCK, outdoor_c=-10.)
        rooms.append(model.view()['optimized']['room_c'])
    # The room is protected: the twin heats again before it falls below the comfort minimum.
    # The room is held at its protection limit above the comfort minimum, not heated back to the target.
    assert min(rooms) == pytest.approx(20. + module.ROOM_MARGIN_K, abs=.01)
    assert rooms[-1] == pytest.approx(20. + module.ROOM_MARGIN_K, abs=.01)
    assert result['optimized_w'] > CONFIG['standby_w']


CYLINDER = {'sg_twin_dhw_volume_l': 200, 'sg_twin_dhw_target_c': 50, 'sg_twin_dhw_hysteresis_k': 5,
            'sg_twin_dhw_raise_c': 55, 'sg_twin_dhw_loss_w_k': 0, 'sg_dhw_min_c': 45}


def drawn(model, steps, start, end, **changes):
    """Measured cylinder falling linearly from ``start`` to ``end`` without a charge."""
    energy, result = {'normal': 0., 'optimized': 0.}, None
    for index in range(1, steps + 1):
        result = model.step(CONFIG, CYLINDER, inputs(dhw_c=start + (end - start) * index / steps, **changes), STEP)
        for name in energy:
            energy[name] += result[name + '_w'] * STEP / 3.6e6
    return energy, result


def test_draws_are_estimated_from_the_measured_cylinder_and_charged_at_the_hysteresis():
    model = HeatTwin()
    model.step(CONFIG, CYLINDER, inputs(dhw_c=50.), STEP)
    drawn(model, 12, 50., 47.)
    # 3 K of 200 l drawn: both twins' cylinders fell as much, no charge above the hysteresis.
    assert model.view()['normal']['dhw_c'] == pytest.approx(47., abs=.01)
    assert not model.view()['normal']['charging']
    charged = 0.
    for index in range(1, 13):
        result = model.step(CONFIG, CYLINDER, inputs(dhw_c=47. - 3 * index / 12), STEP)
        charged += result['normal_dhw_w'] * STEP / 3.6e6
        if result['normal_dhw_w'] > 0:
            # Hot water priority: the zone is not heated while the cylinder charges at full share.
            assert result['normal_w'] <= result['normal_dhw_w'] + CONFIG['standby_w'] + 1e-6 or not (
                model.view()['normal']['charging'])
    # Below 45 °C the cylinder is charged back to its set point.
    assert charged > 0 and model.view()['normal']['dhw_c'] == pytest.approx(50., abs=.01)
    assert not model.view()['normal']['charging']


def test_state_four_charges_hot_water_to_the_raised_set_point():
    model = HeatTwin()
    model.step(CONFIG, CYLINDER, inputs(dhw_c=50.), STEP)
    drawn(model, 6, 50., 49.)
    for _ in range(24):
        model.step(CONFIG, CYLINDER, inputs(dhw_c=49., sg_state=RAISE), STEP)
    assert model.view()['optimized']['dhw_c'] == pytest.approx(55., abs=.01)
    assert model.view()['normal']['dhw_c'] == pytest.approx(49., abs=.01)


def test_a_block_holds_hot_water_only_above_its_minimum():
    model = HeatTwin()
    model.step(CONFIG, CYLINDER, inputs(dhw_c=46.), STEP)
    drawn(model, 6, 46., 44.5, sg_state=BLOCK)
    # Below the minimum of 45 °C hot water is charged despite the block.
    assert model.view()['optimized']['charging']


def test_without_a_cylinder_model_both_twins_take_the_measured_hot_water_input():
    model = HeatTwin()
    _, result = run(model, 1, heat_w=2500., dhw_active=True, sg_state=RAISE)
    assert result['normal_dhw_w'] == result['optimized_dhw_w'] == 2500.
    # Hot water priority: no zone heating while it charges.
    assert result['normal_w'] == pytest.approx(2500. + CONFIG['standby_w'])


def test_the_heating_input_is_calibrated_by_normal_operation_only():
    model = HeatTwin()
    _, result = run(model, 12, outdoor_c=-5.)
    assert not result['calibrated'] and model.view()['factor'] is None
    twin_w = result['normal_space_w']
    # The real heat pump needs half as much again as the twin above standby.
    run(model, 288, outdoor_c=-5., heat_w=twin_w * 1.5 + CONFIG['standby_w'])
    assert model.factor() == pytest.approx(1.5, rel=.02)
    _, result = run(model, 1, outdoor_c=-5.)
    assert result['calibrated'] and result['normal_w'] == pytest.approx(result['normal_space_w'] * result['factor']
                                                                        + CONFIG['standby_w'])
    # In control operation the real heat pump is optimized and does not calibrate the twin.
    before = dict(model.calibration)
    run(model, 12, outdoor_c=-5., heat_w=0., sg_mode='control')
    assert model.calibration == before


@pytest.mark.parametrize(('change', 'reason'), [
    ({'sg_mode': 'off'}, 'sg_off'), ({'outdoor_c': None}, 'outdoor_unknown'), ({'heat_w': None}, 'heat_unknown'),
])
def test_missing_inputs_leave_the_step_out_and_log_each_change_once(change, reason, caplog):
    model = HeatTwin()
    run(model, 1)
    with caplog.at_level(logging.INFO, logger=module.__name__):
        assert model.step(CONFIG, OPTIONS, inputs(**change), STEP) is None
        assert model.step(CONFIG, OPTIONS, inputs(**change), STEP) is None
        run(model, 1)
    assert model.view()['status'] == 'ready'
    assert [record.getMessage() for record in caplog.records] == [
        f'Heat pump twin: status={reason}', 'Heat pump twin: status=ready']


def test_missing_eos_values_make_the_twin_unavailable():
    model = HeatTwin()
    assert model.step({'reason': 'profile_unsupported'}, OPTIONS, inputs(), STEP) is None
    assert model.view()['status'] == 'unavailable' and model.view()['reason'] == 'profile_unsupported'


def test_the_state_survives_a_restart_and_a_changed_building_starts_again():
    model = HeatTwin()
    run(model, 12, sg_state=RAISE)
    restored = HeatTwin(model.state())
    assert restored.state() == model.state()
    assert restored.step(CONFIG, OPTIONS, inputs(), STEP) == model.step(CONFIG, OPTIONS, inputs(), STEP)
    changed = {**CONFIG, 'comfort': [19, 20, 22]}
    restored.step(changed, OPTIONS, inputs(), STEP)
    assert restored.view()['optimized']['room_c'] == pytest.approx(20., abs=.01)


@pytest.mark.parametrize('options', [
    {'sg_twin_raise_k': 4}, {'sg_twin_dhw_volume_l': -1}, {'sg_twin_dhw_hysteresis_k': 0},
    {'sg_twin_dhw_loss_w_k': True}, {'sg_twin_dhw_target_c': 55, 'sg_twin_dhw_raise_c': 50},
])
def test_invalid_twin_options_are_refused(options):
    with pytest.raises(ValueError):
        validate_twin_options(options)
    validate_twin_options({})


def test_an_external_block_request_blocks_both_twins_and_pauses_the_calibration():
    model = HeatTwin()
    run(model, 12, outdoor_c=-5.)
    before = dict(model.calibration)
    _, result = run(model, 1, outdoor_c=-5., external_block=True, sg_state=BLOCK)
    # The request blocked the heat pump before the Energiezentrale too: no saving from it.
    assert result['normal_w'] == result['optimized_w'] == pytest.approx(CONFIG['standby_w'])
    assert model.calibration == before


def stove(model, options, steps=6):
    """The measured cylinder rises by 1 K per step while the stove's block request is active."""
    for index in range(1, steps + 1):
        model.step(CONFIG, options, inputs(dhw_c=50. + index, external_block=True, sg_state=BLOCK), STEP)


def test_with_a_heating_block_source_a_cylinder_rise_goes_into_both_twins():
    model = HeatTwin()
    options = {**CYLINDER, 'sg_twin_block_is_heat': True}
    model.step(CONFIG, options, inputs(dhw_c=50.), STEP)
    stove(model, options)
    assert model.view()['normal']['dhw_c'] == pytest.approx(56., abs=.01)
    assert model.view()['optimized']['dhw_c'] == pytest.approx(56., abs=.01)
    # Nothing is carried as a negative draw: a later drop is a draw at once.
    assert model.draw['balance_kwh'] == 0
    model.step(CONFIG, options, inputs(dhw_c=55.), STEP)
    assert model.view()['normal']['dhw_c'] == pytest.approx(55., abs=.01)


def test_without_a_heating_block_source_a_cylinder_rise_is_carried_against_later_draws():
    model = HeatTwin()
    model.step(CONFIG, CYLINDER, inputs(dhw_c=50.), STEP)
    stove(model, CYLINDER)
    assert model.view()['normal']['dhw_c'] == pytest.approx(50., abs=.01)
    assert model.draw['balance_kwh'] == pytest.approx(-6 * 200 * module.KWH_PER_LITRE_K)


def test_the_heating_block_option_must_be_a_switch():
    with pytest.raises(ValueError):
        validate_twin_options({'sg_twin_block_is_heat': 'yes'})
    validate_twin_options({'sg_twin_block_is_heat': True})
