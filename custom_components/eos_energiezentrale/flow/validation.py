"""Commissioning validation shared by configuration flow and setup."""
import json
from zoneinfo import ZoneInfo

from ..const import LANGUAGES
from ..energy.sdk.environment import EnvironmentNameRefused, environment_name, may_save, name_problem
from ..energy.sdk.states import ENTITY
from ..energy.adapters.eos_api import EOS, EOS_TIMEOUT_S, eos_timeout
from ..energy.adapters.influx import Influx
from ..energy.sdk.values import number
from ..energy.control.drivers import WALLBOX_DRIVERS
from ..energy.sdk.planning import EOS_PLANNING_OPTION, EOS_PLANNINGS
from ..energy.sdk.measurements import GRID_SIGN_OPTION, GRID_SIGNS, SENSOR_OPTIONS
from ..energy.control.resources import validate_resources


def validate_options(options, stored=None):
    """``stored``: the saved options, given by a form; a variable newly named there needs the prefix ``EOS_``."""
    from ..energy.sdk.power_supply import validate_supply_options
    validate_supply_options(options)
    name = options.get("vehicle_name", "E-Auto")
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 60
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ValueError("Vehicle name must contain 1 to 60 printable characters")
    weather = options.get("weather_entity", "")
    if not isinstance(weather, str) or (weather and (not ENTITY.fullmatch(weather) or not weather.startswith("weather."))):
        raise ValueError("Invalid weather entity")
    env_name = options.get("influx_password_env", "")
    if env_name and options.get("influx_password"):
        raise ValueError("Choose either a password or an external secret")
    if stored is not None and not may_save(env_name, stored.get("influx_password_env", "")):
        raise EnvironmentNameRefused("Environment variable name without the prefix EOS_", "influx_password_env")
    if not isinstance(env_name, str) or (env_name and not environment_name(env_name)):
        raise ValueError("Invalid external secret name")
    ZoneInfo(options["timezone"])
    EOS(options["eos_url"])
    eos_timeout(options.get("eos_timeout_s", EOS_TIMEOUT_S))
    Influx(options["influx_url"], options["influx_database"], options["influx_user"], options["influx_password"])
    for key in ("pv_entity", "grid_entity", "house_entity", "heat_entity", "price_entity", "co2_entity", "car_soc_entity", "car_range_entity", "heat_load_entity"):
        if key in SENSOR_OPTIONS and options.get(key, "") == "":
            continue
        if not isinstance(options[key], str) or not ENTITY.fullmatch(options[key]) or not options[key].startswith("sensor."):
            raise ValueError("Invalid source entity")
    if options["language"] not in LANGUAGES or options["car_soc_scale"] not in {"factor", "percent"}:
        raise ValueError("Invalid language or SoC unit")
    if options.get("heat_load_scale","percent") not in {"percent","factor"}:
        raise ValueError("Invalid heat pump load scale")
    if options.get(GRID_SIGN_OPTION, GRID_SIGNS[0]) not in GRID_SIGNS:
        raise ValueError("Invalid grid power sign")
    if options.get(EOS_PLANNING_OPTION, EOS_PLANNINGS[0]) not in EOS_PLANNINGS:
        raise ValueError("Invalid EOS planning mode")
    peak = number(options.get("pv_peak_w",10000))
    if peak is None or not 1<=peak<=1000000:
        raise ValueError("Invalid PV reference power")
    if not 0 <= options["battery_min_soc"] < options["battery_max_soc"] <= 100:
        raise ValueError("Invalid battery limits")
    validate_resources(options)
    if type(options["allow_battery_export"]) is not bool:
        raise ValueError("Invalid export permission")
    if options.get("export_block_unknown_price", "allow") not in ("allow", "block"):
        raise ValueError("Invalid export block option")
    for key, low, high in (("display_transition_s",0,120),("sensor_alignment_s",1,60),("command_settle_s",5,300),("display_hold_s",60,86400),("battery_soc_hold_h",0,48),("capacity_wh", 1000, 300000), ("charging_efficiency", .1, 1),
                           ("grid_limit_w", 1380, 100000), ("max_current_a", 6, 32),
                           ("phase_wait_s", 10, 600), ("regulation_interval_s", 5, 120),
                           ("battery_charge_w", 0, 50000), ("battery_discharge_w", 0, 50000),
                           ("vehicle_match_window_s", 30, 3600)):
        value = number(options.get(key, {"vehicle_match_window_s": 300, "battery_soc_hold_h": 12}[key]) if key in ("vehicle_match_window_s", "battery_soc_hold_h") else options[key])
        if type(options.get(key)) is bool or value is None or not low <= value <= high:
            raise ValueError("Invalid technical limit")
    # 1 for a vehicle with a single-phase on-board charger, otherwise 3.
    if type(options.get("max_phases", 3)) is not int or options.get("max_phases", 3) not in (1, 3):
        raise ValueError("Invalid technical limit")
    from ..energy.control.devices import battery_driver
    battery_driver(options,None)
    for kind, registry in (("wallbox", WALLBOX_DRIVERS),):
        if options[kind + "_type"] not in registry:
            raise ValueError("Unsupported hardware")
        registry[options[kind + "_type"]](None, json.loads(options[kind + "_parameters"]))

    from ..energy.control.fleet import vehicle_options
    for _, values in vehicle_options(options):
        validate_options(values)


def environment_name_notices(options):
    """Stored variable names that older versions accepted, for the start: one notice each, without name or value."""
    from ..energy.control.fleet import vehicle_options
    rows = [('history', None, 'influx_password_env', options.get('influx_password_env', ''))]
    for values in [row for _, row in vehicle_options(options)] or [options]:
        factory = WALLBOX_DRIVERS.get(values.get('wallbox_type'))
        if factory is None:
            continue
        parameters = json.loads(values.get('wallbox_parameters') or '{}')
        rows.extend(('vehicle', factory.info.identifier, field.key, parameters.get(field.key, field.default))
                    for field in factory.configuration if field.key.endswith('_env'))
    codes = {'no_prefix': 'environment_name_without_prefix', 'forbidden': 'environment_name_not_read'}
    return [{'id': f'{parameter}_{index}', 'code': codes[problem], 'scope': 'configuration/' + scope,
             'plugin': plugin, 'details': {'parameter': parameter}}
            for index, (scope, plugin, parameter, name) in enumerate(rows) if (problem := name_problem(name))]
