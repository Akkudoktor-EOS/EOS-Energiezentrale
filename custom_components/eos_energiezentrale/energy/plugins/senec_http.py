"""SENEC.Home V2, V2.1 and V3 over the web interface of the device in the local network; only read, never written.

The device answers ``POST /lala.cgi`` over HTTPS with a certificate of its own: every field that is sent empty comes
back filled, as ``<type>_<hex>``. SENEC has not published this interface; fields, signs and the first request, which
starts a session, are those of evcc (MIT), https://github.com/evcc-io/evcc, senec-mqtt-gateway (Apache-2.0),
https://github.com/mschmiedel/senec-mqtt-gateway, and ha-senec-v3 (Apache-2.0), https://github.com/marq24/ha-senec-v3.

The interface can only start and stop a charge at a power the device chooses. It has no limit for the discharge, so
the storage cannot be controlled. SENEC.Home P4, V4 and E4 have no local interface at all.

If Home Assistant fails, nothing happens to the device.
"""
from http.client import HTTPException
import ipaddress
import json
from math import inf
import ssl
import struct
from time import monotonic
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request, build_opener

from ._transport.modbus_tcp import checked_host
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, HardwareAPIError, Measurement,
    NoRedirect, PluginField, PluginInfo, PluginParameterError, RequestDeadline, bounded, parameters,
)
from ..sdk.issues import TRANSIENT_HTTP_STATUSES

# Socket inactivity and the whole exchange, with a new encrypted connection for each request.
TIMEOUT_S, DEADLINE_S, MAX_ANSWER = 8, 10, 65536
# The device is asked no more often; within that time the last reading or failure stands.
PAUSE_S = 10
# The same for a device that does not say what it is: a system before the V2 bears a request only every few minutes.
UNKNOWN_PAUSE_S = 120
# How often the device is asked again what it is, which also renews its session.
IDENTITY_MAX_AGE_S = 900
# SYS_TYPE of the first V2, as listed by ha-senec-v3. The systems before it must be asked only every few minutes, so
# they are left alone.
FIRST_V2 = 9
IDENTITY = ('SYS_TYPE', 'COUNTRY', 'DEVICE_ID')
# Section ENERGY: import positive, PV, charging positive, state of charge in %, house.
GRID, SOLAR, BATTERY, SOC, HOUSE = (
    'GUI_GRID_POW', 'GUI_INVERTER_POWER', 'GUI_BAT_DATA_POWER', 'GUI_BAT_DATA_FUEL_CHARGE', 'GUI_HOUSE_POW')
# Plausible values. Small negative PV and house powers are noise of the measurement.
MAX_W, NOISE_W = 100000, 100
RANGES = {GRID: (-MAX_W, MAX_W), SOLAR: (-NOISE_W, MAX_W), BATTERY: (-MAX_W, MAX_W), SOC: (0, 100),
          HOUSE: (-NOISE_W, MAX_W)}


class SenecError(HardwareAPIError):
    """A failed request with a fixed cause, never an answer or address."""

    def __init__(self, message, reason=None):
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class SenecReadError(SenecError, DeviceReadError):
    """The device could not be read just now."""


def decoded(value):
    """The number in a field like ``fl_43708000`` or ``u8_09``; None for a text or a field the firmware lacks."""
    kind, _, digits = value.partition('_') if isinstance(value, str) else ('', '', '')
    try:
        if kind == 'fl':
            return struct.unpack('>f', bytes.fromhex(digits))[0]
        return int(digits, 16) if kind in ('u1', 'u3', 'u8') else None
    except (ValueError, struct.error):
        return None


class SenecAPI:
    def __init__(self, host, port):
        self.url = f"https://{f'[{host}]' if ':' in host else host}:{port}/lala.cgi"
        self.deadline = RequestDeadline('eos-senec-request')
        self.opener = None

    def start(self):
        """Forget the session; the next request opens a new one."""
        # The device signs its certificate itself, so there is nothing to check it against.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        self.opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=context), HTTPCookieProcessor())

    def ask(self, section, fields):
        """The fields of one section as the device sends them; None when the answer comes from another device."""
        request = Request(self.url, data=json.dumps({section: dict.fromkeys(fields, '')}).encode(),
                          headers={'Accept': 'application/json', 'Content-Type': 'application/json'}, method='POST')

        def exchange():
            with self.opener.open(request, timeout=TIMEOUT_S) as response:
                return response.read(MAX_ANSWER+1)
        try:
            raw = self.deadline.run(exchange, DEADLINE_S)
        except HTTPError as refusal:
            refusal.close()
            if refusal.code < 500 and refusal.code not in TRANSIENT_HTTP_STATUSES:
                return None
            raise SenecReadError('The SENEC system refused a request', 'connection_closed') from refusal
        except (OSError, HTTPException) as error:
            raise SenecReadError('No answer of the SENEC system') from error
        if len(raw) > MAX_ANSWER:
            return None
        try:
            answer = json.loads(raw)
        except ValueError:
            return None
        values = answer.get(section) if isinstance(answer, dict) else None
        return values if isinstance(values, dict) else None


class SenecHTTP(BatteryDriver):
    info = PluginInfo('senec_http', 'SENEC.Home V2, V2.1, V3 – local web interface', 'battery')
    configuration = (
        PluginField('host', 'Address of the SENEC system', 'text'),
        PluginField('port', 'HTTPS port', 'number', default=443),
        PluginField('grid_meter_enabled', 'Provide common grid meter', 'boolean', default=True),
    )
    ids = dict.fromkeys(('soc', 'charge_power', 'discharge_power', 'mode'), '')
    features = BatteryFeatures(False, False, False)

    def __init__(self, ha, params):
        values = parameters(self.configuration, params)
        try:
            host = checked_host(values['host'])
        except ValueError as error:
            raise PluginParameterError('Invalid address of the SENEC system', 'host') from error
        port = values['port']
        if port != int(port) or not 1 <= port <= 65535:
            raise PluginParameterError('Invalid port of the SENEC system', 'port')
        try:
            host = ipaddress.ip_address(host).compressed
        except ValueError:
            host = host.lower()
        self.api = SenecAPI(host, int(port))
        self.device_key = f'senec:{host}:{int(port)}'
        self.provides_site_consumption = values['grid_meter_enabled']
        self.measured = {'solar': SOLAR,
                         **({'grid': GRID, 'house_total': HOUSE} if values['grid_meter_enabled'] else {})}
        self.measurement_keys = (*BatteryDriver.measurement_keys, *self.measured)
        self.identified_at = self.ask_at = -inf
        self.too_old = False
        self.last = self.failure = None
        self._source_problems = {}

    def _identify(self):
        kind = None
        if not self.too_old:
            self.api.start()
            answer = self.api.ask('FACTORY', IDENTITY)
            kind = None if answer is None else decoded(answer.get('SYS_TYPE'))
            self.too_old = kind is not None and kind < FIRST_V2
        if kind is None or self.too_old:
            self.ask_at = monotonic()+UNKNOWN_PAUSE_S
            raise SenecError('Expected a SENEC.Home V2, V2.1 or V3', 'device_identity')
        self.identified_at = monotonic()

    def _values(self):
        """All values as the device sends them, and those of them that are plausible."""
        if monotonic()-self.identified_at >= IDENTITY_MAX_AGE_S:
            self._identify()
        since, self.identified_at = self.identified_at, -inf
        answer = self.api.ask('ENERGY', (GRID, SOLAR, BATTERY, SOC, HOUSE))
        if answer is None:
            raise SenecReadError('No values of the SENEC system', 'invalid_response')
        values = {key: decoded(answer.get(key)) for key in (GRID, SOLAR, BATTERY, SOC, HOUSE)}
        plausible = {key: bounded(value, *RANGES[key]) for key, value in values.items()}
        # Nothing but zeros is the answer of a device without its measurements.
        if not any(plausible.values()):
            raise SenecReadError('Empty answer of the SENEC system', 'invalid_response')
        # After any failure the device is asked again what it is, with a new session.
        self.identified_at = since
        return values, plausible

    def _read(self, states, now):
        clock = monotonic()
        if clock >= self.ask_at:
            self.ask_at = clock+PAUSE_S
            self.last = self.failure = None
            try:
                self.last = self._reading(now)
            except SenecError as error:
                self.failure = error
        if self.failure is not None:
            raise self.failure.with_traceback(None)
        return self.last

    def _reading(self, now):
        self._source_problems = {}
        values, plausible = self._values()

        def value(field, *keys):
            if plausible[field] is None:
                for key in keys:
                    self._source_problems[key] = {'reason': 'not_reported' if values[field] is None else 'out_of_range',
                                                  'max_age_s': 45 if key in ('solar', 'grid') else 120}
            return plausible[field]

        soc = value(SOC, 'battery_soc')
        battery = value(BATTERY, 'battery_charge', 'battery_discharge')
        measured = {key: value(field, key) for key, field in self.measured.items()}
        for key in {'solar', 'house_total'} & set(measured):
            measured[key] = None if measured[key] is None else max(0, measured[key])
        stamp = None if battery is None else now
        return BatteryReading(
            None if soc is None else round(soc, 1), None if battery is None else round(max(0, battery)),
            None if battery is None else round(max(0, -battery)), None if soc is None else now, stamp, stamp,
            {key: Measurement(None if number is None else round(number), None if number is None else now)
             for key, number in measured.items()})

    def nameplate(self):
        """The device does not say its size here; it has a grid meter when it shows a grid power and a house load."""
        _, plausible = self._values()
        metered = self.provides_site_consumption and plausible[GRID] and plausible[HOUSE]
        return BatteryNameplate(grid_meter=True if metered else None)

    def _apply(self, command, states):
        """Never reached: the features offer no command."""

    def _release(self, states):
        """Nothing was ever written."""


PLUGINS = (SenecHTTP,)
