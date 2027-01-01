"""The pools the pages suggest entities from never hold the entities of this integration itself."""
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.eos_energiezentrale.const import DOMAIN
from custom_components.eos_energiezentrale.flow import device_pages
from custom_components.eos_energiezentrale.flow.device_pages import (
    CAR_PLATFORMS, HINTS, best_entity, candidates, suggest_fields,
)


def entry(entity_id, platform, device_class=None, unit=None, name=''):
    """A row of the entity registry with what the pools read."""
    return SimpleNamespace(entity_id=entity_id, platform=platform, device_id=None, device_class=None,
                           original_device_class=device_class, unit_of_measurement=unit, name=None, original_name=name,
                           entity_category=None)


def home(*rows, states=()):
    """A Home Assistant with these registry rows and, besides them, states of entities without a registry row."""
    entities = {row.entity_id: row for row in rows}
    registry = SimpleNamespace(entities=entities, async_get=entities.get)
    hass = SimpleNamespace(states=SimpleNamespace(async_entity_ids=lambda: [*entities, *states], get=lambda entity_id: None))
    return hass, patch.object(device_pages.er, 'async_get', return_value=registry)


OWN_SOC = entry('sensor.ez_tesla_car_soc', DOMAIN, 'battery', '%', 'Tesla Ladestand')
OWN_POWER = entry('sensor.ez_tesla_car', DOMAIN, 'power', 'kW', 'Tesla Ladeleistung')
OTHER_SOC = entry('sensor.tesla_ladestand', 'mqtt', 'battery', '%', 'Ladestand')


def test_the_sensors_of_this_integration_are_no_candidates():
    hass, registry = home(OWN_SOC, OWN_POWER, OTHER_SOC, states=['input_number.helper', 'sensor.ez_tesla_car_soc'])
    with registry:
        # The state of an own entity is there too: left out as well. A helper without a registry row stays.
        assert candidates(hass) == ['input_number.helper', 'sensor.tesla_ladestand']


def test_the_entities_of_the_integrations_asked_for_are_taken_when_there_are_any():
    car = entry('sensor.id3_battery', sorted(CAR_PLATFORMS)[0], 'battery', '%', 'ID.3 Battery')
    hass, registry = home(OWN_SOC, OTHER_SOC, car)
    with registry:
        assert candidates(hass, CAR_PLATFORMS) == ['sensor.id3_battery']
    hass, registry = home(OWN_SOC, OTHER_SOC)
    with registry:
        # None of them: all the others, still without the own ones.
        assert candidates(hass, CAR_PLATFORMS) == ['sensor.tesla_ladestand']


def test_an_own_sensor_is_never_the_best_entity_even_when_it_is_the_only_one_that_fits():
    hass, registry = home(OWN_SOC, OTHER_SOC)
    pool = ['sensor.ez_tesla_car_soc', 'sensor.tesla_ladestand']
    with registry:
        assert best_entity(hass, HINTS['soc'], ('sensor',), pool) == 'sensor.tesla_ladestand'
        assert best_entity(hass, HINTS['soc'], ('sensor',), pool[:1]) is None


def test_a_wallbox_status_is_never_the_state_of_something_else():
    backup = entry('sensor.backup_backup_manager_state', 'backup', 'enum', None, 'Backup-Manager-Zustand')
    sun = entry('sensor.sun_state', 'sun', 'enum', None, 'Sonnenstand')
    named = entry('sensor.ladestation_garage_zustand', 'template', None, None, 'Ladestation Zustand')
    on_device = SimpleNamespace(**{**vars(entry('sensor.box_state', 'mqtt', 'enum', None, 'Box State')), 'device_id': 'box'})
    pool = ['sensor.backup_backup_manager_state', 'sensor.sun_state']

    def status(hass, pool, own=device_pages.Affinity()):
        return best_entity(hass, HINTS['status'], ('sensor', 'input_select'), pool, own=own, key='status', kind='wallbox')

    hass, registry = home(backup, sun, named, on_device)
    with registry:
        # A fresh Home Assistant has states of its own: no wallbox status among them, so nothing is suggested.
        assert status(hass, pool) is None
        # A state named after a charging point, or on the device of the wallbox's other entities, is one.
        assert status(hass, [*pool, 'sensor.ladestation_garage_zustand']) == 'sensor.ladestation_garage_zustand'
        assert status(hass, [*pool, 'sensor.box_state'], device_pages.Affinity(devices=frozenset({'box'}))) == 'sensor.box_state'
        assert status(hass, [*pool, 'sensor.box_state']) is None
        # Without a kind the hint alone decides, as for any other field.
        assert best_entity(hass, HINTS['status'], ('sensor',), pool[:1]) == 'sensor.backup_backup_manager_state'


def power(name):
    return entry('sensor.sh10rt_' + name.lower().replace(' ', '_'), 'modbus_local', 'power', 'W', 'SH10RT ' + name)


def suggested_power(key, *names, kind='battery'):
    rows = [power(name) for name in names]
    hass, registry = home(*rows)
    with registry:
        found = best_entity(hass, HINTS[key], ('sensor',), sorted(row.entity_id for row in rows), key=key, kind=kind)
    return found and found.removeprefix('sensor.sh10rt_')


def test_a_hybrid_inverter_is_suggested_its_pv_and_ac_power_never_a_rating_or_the_meter():
    names = ('BDC Rated Power', 'Battery Power', 'Meter Active Power', 'Meter Phase A Active Power', 'Phase A Active Power',
             'Load Power', 'Nominal Active Power', 'Total Active Power', 'Total DC Power')
    assert suggested_power('solar', *names) == 'total_dc_power'
    assert suggested_power('inverter_ac', *names) == 'total_active_power'


def test_without_a_fitting_sensor_nothing_is_suggested_for_pv_and_ac_power():
    assert suggested_power('solar', 'BDC Rated Power', 'BDC Power', 'Battery DC Power', 'PV Nominal Power') is None
    assert suggested_power('inverter_ac', 'Meter Active Power', 'Rated Active Power', 'Phase B Active Power') is None
    assert suggested_power('inverter_ac', 'Inverter DC Power') is None
    assert suggested_power('battery_power', 'Battery Rated Power', 'Batterie Nennleistung') is None


def test_usual_names_of_pv_and_ac_power_are_still_suggested():
    for name in ('PV Power', 'PV1 Power', 'Solar Power', 'DC Power', 'MPPT DC Power', 'PV Generated Power'):
        assert suggested_power('solar', name) == name.lower().replace(' ', '_')
    for name in ('AC Power', 'Inverter Power', 'Active Power', 'Wechselrichter Leistung'):
        assert suggested_power('inverter_ac', name) == name.lower().replace(' ', '_')
    assert suggested_power('battery_power', 'Battery Rated Power', 'Battery Power') == 'battery_power'


def suggested_on(device, *names, prefix=None, renamed=None, kind='battery'):
    """What the pages suggest for the empty fields of a hybrid storage whose sensors are all on one device."""
    prefix = prefix or device.lower().replace(' ', '_').replace('-', '_') + '_'
    rows = [SimpleNamespace(**{**vars(entry('sensor.' + prefix + name.lower().replace(' ', '_'), 'modbus_local', 'power', 'W',
                                            f'{device} {name}')), 'device_id': 'inverter'}) for name in names]
    hass, registry = home(*rows)
    devices = SimpleNamespace(async_get={'inverter': SimpleNamespace(name=device, name_by_user=renamed)}.get)
    fields = [SimpleNamespace(key=key, kind='entity', domains=('sensor',)) for key in ('battery_power', 'solar', 'inverter_ac')]
    with registry, patch.object(device_pages.dr, 'async_get', return_value=devices):
        found = suggest_fields(hass, fields, {}, sorted(row.entity_id for row in rows), kind=kind)
    return {key: value.removeprefix('sensor.' + prefix) for key, value in found.items()}


def test_the_sum_wins_over_one_string_whatever_the_names_say_besides():
    names = ('PV1 DC Power', 'PV2 DC Power', 'Total DC Power', 'Battery Power')
    assert suggested_on('SH10RT', *names, 'Total Active Power') == {
        'battery_power': 'battery_power', 'solar': 'total_dc_power', 'inverter_ac': 'total_active_power'}
    # The sum of the DC side is no AC power, however the device is called.
    assert suggested_on('Inverter', *names, 'Power') == {
        'battery_power': 'battery_power', 'solar': 'total_dc_power', 'inverter_ac': 'power'}
    assert suggested_on('SH10RT', 'PV1 DC Power', 'PV2 DC Power', 'Gesamt PV Leistung')['solar'] == 'gesamt_pv_leistung'
    assert suggested_on('SH10RT', 'PV Power', 'Total PV Power')['solar'] == 'total_pv_power'
    # Without the word, the value of no single string is the sum.
    for strings in (('PV1 Power', 'PV2 Power'), ('PV Power 1', 'PV Power 2'), ('DC1 Power', 'DC2 Power')):
        assert suggested_on('SH10RT', 'Battery Power', *strings, 'PV Power')['solar'] == 'pv_power', strings
    # A word more in common with the sensors in use does not outweigh the sum of the same device.
    assert suggested_on('SH10RT', 'DC Battery Power', 'DC PV1 Power', 'Total PV Power')['solar'] == 'total_pv_power'


def test_the_sum_of_something_else_is_no_ac_power():
    for other in ('Total Backup Active Power', 'Total EPS Active Power', 'Total Battery Active Power', 'Total BDC Active Power',
                  'Total Consumption Active Power'):
        assert suggested_on('SH10RT', 'Active Power', other)['inverter_ac'] == 'active_power', other
        assert 'inverter_ac' not in suggested_on('SH10RT', other), other


def test_the_name_of_the_device_does_not_say_what_a_sensor_measures():
    for device in ('PV-Wechselrichter', 'Solaranlage', 'Photovoltaik', 'PV Inverter'):
        for battery in ('BDC Power', 'Battery DC Power'):
            assert 'solar' not in suggested_on(device, 'Battery Power', battery, 'AC Power'), (device, battery)
        assert suggested_on(device, 'BDC Power', 'Battery Power', 'PV Power', 'AC Power') == {
            'battery_power': 'battery_power', 'solar': 'pv_power', 'inverter_ac': 'ac_power'}, device
    # A storage in the name of the device costs its PV and AC power nothing.
    assert suggested_on('Speicher', 'Battery Power', 'PV Power', 'AC Power') == {
        'battery_power': 'battery_power', 'solar': 'pv_power', 'inverter_ac': 'ac_power'}
    # Renamed by the user: the ids still start with the first name. An umlaut is dropped in an id, not in a name.
    assert suggested_on('PV Speicher', 'PV Power', 'BDC Power', renamed='Keller') == {
        'battery_power': 'bdc_power', 'solar': 'pv_power'}
    # The name the Fronius integration gives its device.
    assert suggested_on('SolarNet', 'Power battery', 'Power photovoltaics') == {
        'battery_power': 'power_battery', 'solar': 'power_photovoltaics'}
    assert suggested_on('Süd Speicher', 'BDC Power', 'PV Power', prefix='sud_speicher_')['solar'] == 'pv_power'
    # DC power alone is the battery's on a storage.
    assert 'solar' not in suggested_on('Speicher', 'Battery Power', 'DC Power')
    assert suggested_on('SH10RT', 'Battery Power', 'DC Power')['solar'] == 'dc_power'


def test_a_prefix_that_is_not_the_name_of_the_device_suggests_rather_nothing_than_the_battery():
    for prefix in ('pv_wechselrichter_', 'solaranlage_'):
        found = suggested_on('SH10RT', 'Battery Power', 'BDC Power', 'Battery DC Power', 'AC Power', prefix=prefix)
        assert ('solar' in found, found['inverter_ac']) == (False, 'ac_power'), prefix


def test_a_three_phase_inverter_has_an_ac_power_and_one_phase_of_it_is_none():
    for device, prefix in (('Deye 3-Phase Inverter', None), ('Deye 3 Phase', None), ('Deye', 'deye_3_phase_inverter_')):
        assert suggested_on(device, 'AC Power', 'PV Power', prefix=prefix) == {
            'solar': 'pv_power', 'inverter_ac': 'ac_power'}, device
    for phase in ('Phase A Active Power', 'Active Power Phase 3', 'L2 Active Power'):
        assert 'inverter_ac' not in suggested_on('Deye 3-Phase Inverter', phase), phase
    assert suggested_on('SH10RT', '3 Phase Active Power') == {'inverter_ac': '3_phase_active_power'}


def test_the_ac_power_of_a_pv_inverter_without_a_device_is_still_suggested():
    for name in ('PV AC Power', 'PV Inverter Power', 'Solar Wechselrichter Leistung'):
        assert suggested_power('inverter_ac', name, kind='inverter') == name.lower().replace(' ', '_')
