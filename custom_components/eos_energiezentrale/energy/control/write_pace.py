"""Planned storage powers change once per quarter-hour, to spare the memory of the inverter.

EOS plans in quarter-hours and the fast regulation is the job of the inverter. The powers of a storage
command often follow measured values, which would write a new setting in almost every cycle. Protection
(import limit, PV support, export guard) acts after this, at once and on top of the held powers.
"""
from dataclasses import replace

from ..sdk.contracts import BatteryDriver

SLOT_S = 900
#: While a setting of the storage was written more often than its daily limit.
OVER_LIMIT_SLOT_S = 3600
#: A reached SoC limit holds until the SoC is this many percentage points away from it.
SOC_RELEASE = 2
CONTROLS = ('charge_limit', 'discharge_limit', 'grid_charge', 'grid_discharge')


def _storages(driver):
    """(name, driver) of every storage that can be controlled."""
    if not isinstance(driver, BatteryDriver):
        return []
    return [(name, storage) for name, storage in driver.write_rates()
            if any(getattr(getattr(storage, 'features', None), key, False) is True for key in CONTROLS)]


def storage_writes(driver, now):
    """``battery_writes`` of the snapshot: one entry per controllable storage."""
    return [{'name': name or '', 'plugin': storage.info.identifier, **storage.write_rate.view(now)}
            for name, storage in _storages(driver)]


class SocLimits:
    """Hold a reached SoC limit: a SoC moving around it would switch the storage on and off all the time.

    A limit always acts at once; only the return waits until the SoC is ``SOC_RELEASE`` points away.
    """

    def __init__(self):
        self.reached = None

    def apply(self, soc, minimum, maximum):
        """The SoC for the storage command: the limit itself while it is held."""
        if soc is None or minimum is None or maximum is None:
            return soc
        if soc >= maximum:
            self.reached = ('max', maximum)
        elif soc <= minimum:
            self.reached = ('min', minimum)
        elif self.reached == ('max', maximum) and soc > maximum - SOC_RELEASE:
            return maximum
        elif self.reached == ('min', minimum) and soc < minimum + SOC_RELEASE:
            return minimum
        else:
            self.reached = None
        return soc


class PowerPace:
    """Hold the powers of the storage command within a quarter-hour of the clock.

    A change of the mode, of the export permission, of a power from or to 0 and of the user's own settings
    is adopted at once. Peak shaving follows the measured import on purpose and is never held.
    """

    def __init__(self):
        self.held = None

    def reset(self):
        self.held = None

    def apply(self, command, order, settings, now, driver):
        """``command`` with the powers to send; ``settings`` are the user's power and SoC settings."""
        if (command is None or order is None or order.peak_shaving_w is not None or order.mode == 'PEAK_SHAVING'):
            self.reset()
            return command
        key = (command.mode, command.export_allowed, command.charge_w == 0, command.discharge_w == 0, settings)
        slot = (OVER_LIMIT_SLOT_S if any(storage.write_rate.over_limit(now) for _, storage in _storages(driver))
                else SLOT_S)
        if self.held is not None:
            held_key, at, charge_w, discharge_w = self.held
            if key == held_key and now.timestamp() // slot == at.timestamp() // slot:
                return replace(command, charge_w=charge_w, discharge_w=discharge_w)
        self.held = (key, now, command.charge_w, command.discharge_w)
        return command
