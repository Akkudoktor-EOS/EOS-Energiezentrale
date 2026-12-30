"""The pools the pages suggest entities from never hold the entities of this integration itself."""
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.eos_energiezentrale.const import DOMAIN
from custom_components.eos_energiezentrale.flow import device_pages
from custom_components.eos_energiezentrale.flow.device_pages import CAR_PLATFORMS, HINTS, best_entity, candidates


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
    assert suggested_power('battery_power', 'Battery Rated Power', 'Batterie Nennleistung') is None


def test_usual_names_of_pv_and_ac_power_are_still_suggested():
    for name in ('PV Power', 'PV1 Power', 'Solar Power', 'DC Power', 'MPPT DC Power', 'PV Generated Power'):
        assert suggested_power('solar', name) == name.lower().replace(' ', '_')
    for name in ('AC Power', 'Inverter Power', 'Active Power', 'Wechselrichter Leistung'):
        assert suggested_power('inverter_ac', name) == name.lower().replace(' ', '_')
    assert suggested_power('battery_power', 'Battery Rated Power', 'Battery Power') == 'battery_power'
