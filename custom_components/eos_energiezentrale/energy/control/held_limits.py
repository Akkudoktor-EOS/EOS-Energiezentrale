"""Storage devices that still hold limits set by this installation, kept across restarts.

A plugin marks its device before the first limit is written and clears the mark once a release is
complete (``BatteryDriver.hold_limits``). The file changes only then, not with every command. It is
forced onto the medium before the device is commanded, so it also survives a power cut. A plugin may
add the settings the device had before, so that a release after a restart can write them back.
"""
from functools import partial
import json
import logging
from types import MappingProxyType

from ..adapters.storage import save_json
from ..sdk.contracts import BatteryDriver
from .devices import DeviceSite

_LOGGER = logging.getLogger(__name__)
FILE = 'held_limits.json'


def _drivers(battery):
    if isinstance(battery, DeviceSite):
        return [driver for _, driver in battery.batteries]
    return [battery] if isinstance(battery, BatteryDriver) else []


def _settings(stored):
    """The settings per device of the file; an unusable entry is dropped, its mark stays."""
    if not isinstance(stored, dict):
        return {}
    return {key: values for key, values in stored.items() if isinstance(values, dict)
            and all(isinstance(name, str) and type(value) is int for name, value in values.items())}


class HeldLimits:
    """The marks by device key. A file that cannot be read or stored never stops control."""

    def __init__(self, directory, battery):
        self.path = directory / FILE
        self.devices, self.settled, self.settings = set(), set(), {}
        # What the last access to the file failed with, for the notice; None while it is up to date.
        self.problem = None
        self.unreadable = False
        try:
            content = json.loads(self.path.read_text(encoding='utf-8'))
            stored = content['devices']
            if not isinstance(stored, list) or not all(isinstance(key, str) for key in stored):
                raise ValueError('Invalid device list')
            self.devices = set(stored)
            self.settings = _settings(content.get('settings'))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.unreadable = True
            self._failed('unreadable', error)
        self.watched = []
        for driver in _drivers(battery):
            key = getattr(driver, 'device_key', None)
            if isinstance(key, str):
                driver.limits_held = self.held(key)
                driver.held_settings = MappingProxyType(dict(self.settings.get(key, {})) if key in self.devices else {})
                driver.held_listener = partial(self.mark, key)
                self.watched.append(key)

    def held(self, key):
        """True or False, None if unknown because the file could not be read."""
        if key in self.devices:
            return True
        return None if self.unreadable and key not in self.settled else False

    def pending(self):
        """A configured device holds limits that were not given back."""
        return any(self.held(key) for key in self.watched)

    def mark(self, key, held, settings=MappingProxyType({})):
        """Store the mark if it changed or the last attempt failed. Never raises."""
        settings = dict(settings) if held else {}
        if self.held(key) is held and self.settings.get(key, {}) == settings and self.problem is None:
            return
        self.settled.add(key)
        self.devices = self.devices | {key} if held else self.devices - {key}
        self.settings = {**{name: values for name, values in self.settings.items() if name != key},
                         **({key: settings} if settings else {})}
        content = {'devices': sorted(self.devices)}
        if self.settings:
            content['settings'] = {name: self.settings[name] for name in sorted(self.settings)}
        try:
            save_json(self.path, content, durable=True)
        except OSError as error:
            self._failed('not_stored', error)
        else:
            if self.problem is not None:
                _LOGGER.info('held_limits stored')
            self.problem = None

    def _failed(self, state, error):
        if self.problem is None:
            _LOGGER.warning('held_limits %s: %s', state, type(error).__name__)
        self.problem = type(error).__name__
