"""E1: the energy meters of EOS as the plant check judges them."""
import pytest

from custom_components.eos_energiezentrale.energy.checks.items import INFO, WARNING, change_of, fine, unknown
from custom_components.eos_energiezentrale.energy.checks.meters import check_meters
from custom_components.eos_energiezentrale.energy.checks.report import with_meters

NAMES = ('solar', 'grid_import', 'grid_export', 'load')


def row(state='own', others=(), key='energiezentrale-x', available=True, own_sensor=False, learns=None, former=False):
    return {'state': state, 'others': list(others), 'key': key, 'source': 'x', 'available': available,
            'own_sensor': own_sensor, 'learns': learns, 'former': former}


def checked(**rows):
    """All four energies sent by the Energiezentrale and used by EOS, except for the named ones."""
    learns = {'load': True, 'solar': True}
    return check_meters({'status': 'ready', 'rows': {
        name: rows.get(name) or row(learns=learns.get(name)) for name in NAMES}})


def codes(items):
    return [(item.state, item.code, item.numbers.get('energies')) for item in items]


@pytest.mark.parametrize('meters, reason', (
    (None, 'meters_pending'), ({'status': 'external'}, 'meters_external'),
    ({'status': 'unreachable'}, 'meters_unreachable')))
def test_what_was_not_looked_at_is_not_in_order(meters, reason):
    assert check_meters(meters) == [unknown('E1', reason)]


@pytest.mark.parametrize('rows', (
    {}, {'load': row('accepted', ['east'], learns=True)}, {'solar': row('other', ['node_red'], learns=True)},
    # Only stored by EOS, or a forecast that cannot learn from a meter.
    {'grid_import': row('missing'), 'grid_export': row('missing')}, {'solar': row('missing', learns=None)},
    {'load': row(learns=None)}))
def test_one_meter_confirmed_ones_and_what_eos_has_no_use_for_are_in_order(rows):
    assert checked(**rows) == [fine('E1', 'meters_ok')]


@pytest.mark.parametrize('rows, code, severity, energies', (
    ({'load': row('parallel', ['a']), 'grid_import': row('parallel', ['b'])}, 'meters_double', WARNING, ['grid_import', 'load']),
    ({'load': row('parallel', ['a'], former=True)}, 'meters_mixed', WARNING, ['load']),
    ({'solar': row('outdated')}, 'meters_outdated', WARNING, ['solar']),
    ({'load': row('missing', learns=False), 'solar': row('missing', learns=True)}, 'meters_missing', INFO, ['load', 'solar']),
    ({'grid_export': row('other', ['sensor.a'], own_sensor=True)}, 'meters_own_sensor', INFO, ['grid_export']),
    ({'solar': row('other', ['node_red'], learns=False)}, 'meters_unused', INFO, ['solar'])))
def test_each_situation_has_its_finding(rows, code, severity, energies):
    [item] = checked(**rows)
    assert (item.state, item.code, item.severity, item.numbers['energies']) == ('finding', code, severity, energies)


def test_a_decision_comes_before_the_hint_that_eos_does_not_use_the_meter():
    assert codes(checked(load=row('parallel', ['a'], learns=False))) == [('finding', 'meters_double', ['load'])]
    [own, unused] = checked(load=row('other', ['sensor.a'], own_sensor=True, learns=False))
    assert (own.code, unused.code, unused.numbers['load_unused']) == ('meters_own_sensor', 'meters_unused', True)
    assert 'solar_unused' not in unused.numbers


def test_a_hidden_warning_returns_with_another_meter_but_not_with_another_order():
    def signature(others, key='energiezentrale-x'):
        [item] = checked(load=row('parallel', others, key))
        return item.signature
    first = signature(['sensor.private_name', 'b'])
    assert first == signature(['b', 'sensor.private_name'])
    assert len({first, signature(['b']), signature(['b', 'sensor.private_name'], 'energiezentrale-x-2')}) == 3
    # No name of the person's meters, and nothing that reads as the day of a change.
    assert 'private_name' not in first and change_of(first) == (first, None)


def test_a_value_missing_for_a_while_keeps_the_signature_and_settles_nothing():
    sensors = {name: row('other', [f'sensor.{name}'], own_sensor=True, learns=True) for name in ('load', 'solar')}
    [both] = checked(**sensors)
    # The card names what hiding it covers, also what is not measured now.
    [one] = checked(**{**sensors, 'load': {**sensors['load'], 'available': False}})
    assert one == both and both.numbers['energies'] == ['load', 'solar']
    [away] = checked(**{name: {**value, 'available': False} for name, value in sensors.items()})
    assert (away.state, away.code, away.numbers) == ('unknown', 'meters_unmeasured', {'held': [both.signature]})


def test_eos_waiting_for_a_value_that_is_not_measured_is_not_in_order():
    assert codes(checked(load=row(available=False, learns=True))) == [('unknown', 'meters_unmeasured', None)]
    # A house without PV has a key for it all the same; no forecast waits for it.
    assert checked(solar=row(available=False)) == [fine('E1', 'meters_ok')]


def test_without_a_forecast_that_learns_no_meter_is_needed():
    assert checked(load=row('missing'), solar=row('missing')) == [fine('E1', 'meters_unneeded')]


def test_judging_the_meters_anew_leaves_the_other_checks_alone():
    others = [fine('M1', 'measurements_ok'), unknown('A13', 'no_battery')]
    items = with_meters([*others, unknown('E1', 'meters_pending')], {'status': 'ready', 'rows': {'load': row('outdated')}})
    assert [(item.check, item.code) for item in items] == [
        ('E1', 'meters_outdated'), ('M1', 'measurements_ok'), ('A13', 'no_battery')]
