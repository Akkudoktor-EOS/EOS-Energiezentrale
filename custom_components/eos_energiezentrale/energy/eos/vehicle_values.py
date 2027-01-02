"""Charging values of a vehicle as EOS has them, for an EOS whose configuration is left as it is.

The integration takes these values over instead of writing its own. Only what is missing may be
added, and only after the user agreed (``flow/vehicle_values.py``). No network access here.
"""
from math import floor

from ..sdk.values import number
from .battery_profile import limits_patch, profiled

CAPACITY, POWER, RATES = 'capacity_wh', 'max_charge_power_w', 'charge_rates'
REQUIRED = (CAPACITY, POWER, RATES)
LIMITS = {CAPACITY: (100, 1000000), POWER: (1, 1000000)}
# Battery profile of a vehicle that is created in EOS; the setup of the integration uses the same.
NEW_PROFILE = 'generic-lfp'
MIN_CURRENT_A, VOLTAGE_V = 6, 230


def _positive(device, *keys):
    for key in keys:
        value = number(device.get(key))
        if value is not None and value > 0:
            return value
    return None


def vehicle_values(device):
    """``{capacity_wh, max_charge_power_w, charge_rates}`` of an EOS vehicle; None marks a missing value.

    Charge rates of only 0 count as missing: EOS could never charge the vehicle. Without any
    rates EOS uses its own steps, which is a valid setting (an empty tuple here)."""
    device = device if isinstance(device, dict) else None
    if device is None:
        return dict.fromkeys(REQUIRED)
    if profiled(device):
        adjustment = device.get('profile_adjustment') if isinstance(device.get('profile_adjustment'), dict) else {}
        capacity = _positive({**adjustment, **device}, 'effective_nominal_capacity_wh', 'nominal_capacity_wh')
        power = _positive({**adjustment, **device}, 'effective_max_charge_power_w', 'max_charge_power_w')
    else:
        capacity = _positive(device, 'capacity_wh', 'nominal_capacity_wh')
        power = _positive(device, 'max_charge_power_w')
    rates = device.get('charge_rates')
    if rates is None:
        rates = ()
    elif isinstance(rates, (list, tuple)) and any((number(rate) or 0) > 0 for rate in rates):
        rates = tuple(rates)
    else:
        rates = None
    return {CAPACITY: capacity, POWER: power, RATES: rates}


def missing_values(values):
    return tuple(key for key in REQUIRED if values.get(key) is None)


def charge_steps(maximum_w, max_current_a, phases):
    """Charge rates of whole amperes from 6 A up, relative to the power EOS plans with."""
    amps = (*range(MIN_CURRENT_A, floor(max_current_a) + 1), max_current_a)
    powers = {current * phases * VOLTAGE_V for current in amps}
    rates = {round(power / maximum_w, 9) for power in powers if power <= maximum_w * (1 + 1e-9)}
    # Less power than the lowest current: the charger can only be off or on.
    return [0., *sorted(rates)] if rates else [0., 1.]


def completion(device, resource, values):
    """The part of an EOS vehicle to write for the agreed ``values``: only what is missing, never a present value."""
    missing = missing_values(vehicle_values(device))
    wanted = {key: list(values[key]) if key == RATES else values[key] for key in missing if values.get(key) is not None}
    if not wanted:
        return {}
    base = device if isinstance(device, dict) else {'battery_profile': NEW_PROFILE}
    patch = limits_patch(base, wanted)
    if not isinstance(device, dict):
        patch = {'device_id': resource, 'battery_profile': NEW_PROFILE, **patch}
    return patch
