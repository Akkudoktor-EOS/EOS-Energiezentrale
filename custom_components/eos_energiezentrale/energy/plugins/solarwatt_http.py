"""SOLARWATT EnergyManager and MyReserve over their web interfaces in the local network; only read, never written.

The EnergyManager lists all devices it knows at ``/rest/kiwigrid/wizard/devices``. A MyReserve with a LAN port or a
Power Gateway answers at port 8080 with its own values. Both send JSON over HTTP and ask for no password. SOLARWATT has
published neither interface; paths, fields and signs are those of evcc (MIT), https://github.com/evcc-io/evcc,
solarwatt-energymanager-py (MIT) with the answers of five managers,
https://github.com/Mas2112/solarwatt-energymanager-py, and ha-solarwatt-pdg (MIT),
https://github.com/gregor-autischer/ha-solarwatt-pdg. A battery that only has the class of a MyReserve:
https://community.home-assistant.io/t/restful-sensor-parse-incoming-data-array/630664.

No local command is known for these storages, so they cannot be controlled. The Vision three is a renamed FoxESS H3
Smart and is not read here. The Manager flex and the Manager rail have another interface.

If Home Assistant fails, nothing happens to the device.
"""
from http.client import HTTPException
import ipaddress
import json
from math import inf
from time import monotonic
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from ._transport.modbus_tcp import checked_host
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, HardwareAPIError, Measurement,
    NoRedirect, PluginField, PluginInfo, PluginParameterError, RequestDeadline, bounded, number, parameters,
)
from ..sdk.issues import TRANSIENT_HTTP_STATUSES
from ..sdk.measurements import SOURCES

# Socket inactivity and the whole exchange. The list of an EnergyManager grows with its devices.
TIMEOUT_S, DEADLINE_S, MAX_ANSWER = 8, 10, 4*1024*1024
# The device is asked no more often; within that time the last reading or failure stands.
PAUSE_S = 10
# Plausible values. Small negative PV powers are noise of the measurement; a house power that is reported as well
# differs by no more from the others.
MAX_W, NOISE_W = 100000, 100
RANGES = {'battery_soc': (0, 100), 'battery': (-MAX_W, MAX_W), 'solar': (-NOISE_W, MAX_W), 'grid': (-MAX_W, MAX_W)}
# Classes of the EnergyManager's devices: the whole site, and a battery, which usually has both.
SITE = ('com.kiwigrid.devices.location.Location',)
BATTERY = 'com.kiwigrid.devices.batteryconverter.BatteryConverter', 'com.kiwigrid.devices.solarwatt.MyReserve'


class SolarwattError(HardwareAPIError):
    """A failed request with a fixed cause, never an answer or address."""

    def __init__(self, message, reason=None):
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class SolarwattReadError(SolarwattError, DeviceReadError):
    """The device could not be read just now."""


def section(answer, key):
    """An object within another one; empty when it is missing or something else."""
    value = answer.get(key) if isinstance(answer, dict) else None
    return value if isinstance(value, dict) else {}


def combined(function, *parts):
    """A value out of several fields, None as soon as one of them is missing."""
    return None if None in parts else function(*parts)


def difference(plus, minus):
    """A power out of one value for each direction; infinite, and so implausible, when one of them cannot be right."""
    return inf if None in (bounded(plus, 0, MAX_W), bounded(minus, 0, MAX_W)) else plus-minus


class SolarwattHTTP(BatteryDriver):
    """What both devices have in common; ``values`` reads the answer of the one device."""
    path = ''
    ids = dict.fromkeys(('soc', 'charge_power', 'discharge_power', 'mode'), '')
    features = BatteryFeatures(False, False, False)

    def __init__(self, ha, params):
        values = parameters(self.configuration, params)
        try:
            host = checked_host(values['host'])
        except ValueError as error:
            raise PluginParameterError('Invalid address of the SOLARWATT device', 'host') from error
        port = values['port']
        if port != int(port) or not 1 <= port <= 65535:
            raise PluginParameterError('Invalid port of the SOLARWATT device', 'port')
        try:
            host = ipaddress.ip_address(host).compressed
        except ValueError:
            host = host.lower()
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{int(port)}/{self.path}"
        self.device_key = f'solarwatt:{host}:{int(port)}'
        self.measured = ('solar', *(('grid',) if values['grid_meter_enabled'] else ()))
        self.measurement_keys = (*BatteryDriver.measurement_keys, *self.measured)
        # Made by the first request: it loads certificates, which must not hold up Home Assistant.
        self.opener = None
        self.deadline = RequestDeadline('eos-solarwatt-request')
        self.known = False
        self.ask_at = -inf
        self.last = self.failure = None
        self._source_problems = {}

    def values(self, answer):
        """The values of ``RANGES`` in an answer, None for a missing one, and the house power if it is reported.

        None for the answer of another device."""
        raise NotImplementedError

    def _ask(self):
        """The answer of the device; None when it is none of a device like this one."""
        request = Request(self.url, headers={'Accept': 'application/json'})

        def exchange():
            self.opener = self.opener or build_opener(ProxyHandler({}), NoRedirect())
            with self.opener.open(request, timeout=TIMEOUT_S) as response:
                return response.read(MAX_ANSWER+1)
        try:
            raw = self.deadline.run(exchange, DEADLINE_S)
        except HTTPError as refusal:
            refusal.close()
            if refusal.code < 500 and refusal.code not in TRANSIENT_HTTP_STATUSES:
                return None
            raise SolarwattReadError('The SOLARWATT device refused a request', 'connection_closed') from refusal
        except (OSError, HTTPException) as error:
            raise SolarwattReadError('No answer of the SOLARWATT device') from error
        try:
            return None if len(raw) > MAX_ANSWER else json.loads(raw)
        except ValueError:
            return None

    def nameplate(self):
        """Whether the device measures the grid; size and powers of the battery it does not tell."""
        sent, power = self._plausible()
        grid, house = power['grid'], sent.get('house')
        # Exactly 0 W may also be a device without a meter, and a house power that is reported has to match.
        matches = house is None or combined(
            lambda solar, battery: abs(solar+grid-battery-house) <= NOISE_W, power['solar'], power['battery'])
        measured = 'grid' in self.measured and grid and matches
        return BatteryNameplate(hybrid=True, grid_meter=True if measured else None)

    def _read(self, states, now):
        clock = monotonic()
        if clock >= self.ask_at:
            self.ask_at = clock+PAUSE_S
            self.last = self.failure = None
            try:
                self.last = self._reading(now)
            except SolarwattError as error:
                self.failure = error
        if self.failure is not None:
            raise self.failure.with_traceback(None)
        return self.last

    def _plausible(self):
        """The values the device has sent, and those of them that can be right."""
        sent = self.values(self._ask())
        if sent is None:
            if self.known:
                raise SolarwattReadError('Unexpected answer of the SOLARWATT device', 'invalid_response')
            raise SolarwattError(f'Expected a {self.info.name}', 'device_identity')
        self.known = True
        plausible = {key: bounded(sent[key], *limits) for key, limits in RANGES.items()}
        # Nothing but zeros is the answer of a device without its measurements.
        if not any(plausible.values()):
            raise SolarwattReadError('Empty answer of the SOLARWATT device', 'invalid_response')
        return sent, plausible

    def _reading(self, now):
        self._source_problems = {}
        sent, plausible = self._plausible()
        for key in ('battery_soc', 'battery', *self.measured):
            if plausible[key] is None:
                for source in ('battery_charge', 'battery_discharge') if key == 'battery' else (key,):
                    self._source_problems[source] = {'reason': 'not_reported' if sent[key] is None else 'out_of_range',
                                                     'max_age_s': SOURCES[source][3] if source in SOURCES else 120}
        soc, battery = plausible['battery_soc'], plausible['battery']
        if plausible['solar'] is not None:
            plausible['solar'] = max(0, plausible['solar'])
        stamp = None if battery is None else now
        return BatteryReading(
            None if soc is None else round(soc, 1), None if battery is None else round(max(0, battery)),
            None if battery is None else round(max(0, -battery)), None if soc is None else now, stamp, stamp,
            {key: Measurement(None if plausible[key] is None else round(plausible[key]),
                              None if plausible[key] is None else now) for key in self.measured})

    def _apply(self, command, states):
        """Never reached: the features offer no command."""

    def _release(self, states):
        """Nothing was ever written."""


def fields(port):
    return (PluginField('host', 'Address of the device', 'text'),
            PluginField('port', 'HTTP port', 'number', default=port),
            PluginField('grid_meter_enabled', 'Provide common grid meter', 'boolean', default=True))


class SolarwattManager(SolarwattHTTP):
    info = PluginInfo('solarwatt_manager', 'SOLARWATT EnergyManager – local web interface', 'battery')
    configuration = fields(80)
    path = 'rest/kiwigrid/wizard/devices'

    def values(self, answer):
        items = section(answer, 'result').get('items')
        if not isinstance(items, list):
            return None

        def tags(classes):
            """The values of every device with one of these classes."""
            found = []
            for item in items:
                models = item.get('deviceModel') if isinstance(item, dict) else None
                if not isinstance(models, (list, type(None))):
                    raise SolarwattReadError('Unexpected answer of the SOLARWATT device', 'invalid_response')
                if any(isinstance(model, dict) and model.get('deviceClass') in classes for model in models or ()):
                    found.append(section(item, 'tagValues'))
            return found

        def value(device, tag):
            return number(section(device, tag).get('value'))
        site = next(iter(tags(SITE)), {})
        levels = [bounded(value(device, 'StateOfCharge'), 0, 100) for device in tags(BATTERY)]
        return {'battery_soc': sum(levels)/len(levels) if levels and None not in levels else None,
                'battery': combined(difference, value(site, 'PowerBuffered'), value(site, 'PowerReleased')),
                'solar': value(site, 'PowerProduced'),
                'grid': combined(difference, value(site, 'PowerIn'), value(site, 'PowerOut')),
                'house': value(site, 'PowerConsumed')}


class SolarwattGateway(SolarwattHTTP):
    info = PluginInfo('solarwatt_gateway', 'SOLARWATT MyReserve with a LAN port or a Power Gateway', 'battery')
    configuration = fields(8080)

    def values(self, answer):
        power, state = section(answer, 'FData'), section(answer, 'SData')
        if not power or not state:
            return None
        volts, amperes, pv_volts, pv_amperes, grid = (
            number(power.get(key)) for key in ('VBat', 'IBat', 'VPV', 'IPV', 'PGrid'))
        # Without a voltage the battery is switched off, and its other values mean nothing.
        present = volts is not None and volts > 0
        return {'battery_soc': number(state.get('SoC')) if present else None,
                # The device counts the discharge as positive.
                'battery': combined(lambda volt, ampere: -volt*ampere, volts, amperes) if present else None,
                # Two values below zero are no power.
                'solar': combined(lambda volt, ampere: inf if max(volt, ampere) < 0 else volt*ampere,
                                  pv_volts, pv_amperes),
                'grid': grid}


PLUGINS = (SolarwattManager, SolarwattGateway)
