"""sonnenBatterie over its local JSON API v2, without Home Assistant entities.

Reads the state of charge and the battery, PV, grid and house power from ``/api/v2/status``, which needs no token.
With a token and ``remote_control`` (off by default) it keeps the battery from discharging or at rest and, with
``grid_charge_supported``, charges it from the grid.

- No discharge: the backup reserve ``EM_USOC`` is set to 100 %, PV still charges. The device keeps that setting, so
  the user's value is remembered (``hold_limits``) and given back by the release, also after a restart.
- Rest and grid charging: a power setpoint, repeated every ``RENEW_S``. Without a repetition the device returns to
  its own regulation after 30 s, also when Home Assistant fails. In manual mode the setpoint would stay for good, so
  nothing is written in that mode.
- The device has no power limits: while the battery would exceed one, it rests.
- In a group of storages each device goes on regulating itself and only rests while the group allots it nothing.
- Not controlled: a device in sonnen's virtual power plant, which refuses setpoints, and the sonnenBatterie 10
  hybrid, which PV charges whatever the setpoint says.

Sources: sonnenBatterie API 1.0.0, the description each device serves itself (``/api/doc.html``), names and values
only; evcc (MIT), https://github.com/evcc-io/evcc, and reports of owners in its issues.
"""
from datetime import timedelta
from http.client import HTTPException
import ipaddress
import json
import logging
from math import floor, inf
import re
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from ._transport.falling import Falling
from ._transport.kept_settings import KeptSettings
from ._transport.modbus_device import supply_alone
from ._transport.modbus_tcp import checked_host
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, NoRedirect, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading,
    RequestDeadline, WriteDurability, bounded, number, parameters, plugin_operation,
)
from ..sdk.issues import TRANSIENT_HTTP_STATUSES

_LOGGER = logging.getLogger(__name__)

# Socket inactivity and the whole exchange; an answer is a few kilobytes.
TIMEOUT_S, DEADLINE_S, MAX_ANSWER = 3, 5, 65536
# The same time stamp for this long: the device repeats an old answer.
STALE_S = 60
MAX_W = 100000
# Above this the direction of the battery power must fit the device's own charging and discharging flags.
FLAG_W = 300
# The house power the device reports may differ from the others by this much.
MATCH_W = 300

# Operating modes in which a setpoint ends on its own: self-consumption, time of use, optimization.
AUTOMATIC = ('2', '10', '11')
RESERVE, RATED = 'EM_USOC', 'IC_InverterMaxPower_w'
SUPPLY = {'OnGrid': 'grid', 'OffGrid': 'backup'}
# Names of the settings in the write monitor, and of the value remembered for the release.
SETTINGS = BACKUP_RESERVE, SETPOINT = 'backup_reserve', 'battery_setpoint'
# A full reserve keeps the battery from discharging. The device refuses 1 to 4 %.
FULL, SMALLEST_RESERVE = 100, 5
SETTINGS_MAX_AGE_S = 60
# A device that tells the state of its parts may leave it out for this long.
STATES_MAX_AGE_S = 300
# A measurement of the current control cycle; an older one is read again before a command.
SAMPLE_MAX_AGE_S = 15
# The device drops a setpoint after 30 s; a charge may go on for a little longer. The control cycles of a real system
# are 2.6 to 11 s apart, so a repetition every 10 s would often wait for 20 s.
RENEW_S, SETPOINT_S, CHARGE_ENDS_S = 8, 30, 35
MANUAL = '1'
# Smaller powers count as none; smaller changes of a setpoint wait for its next repetition.
STEP_W = 100
# A battery that charges with more than this part above its setpoint, and STEP_W, does not follow it.
ABOVE = .1
FLOW_MARGIN_W = 50
# Rest because of a limit lasts at least this long, so that it does not flap with the house load.
REST_MIN_S = 60
# A vehicle that is supported draws power some time after its release and control then waits 30 s for the battery. A
# rest would run out too late for that: this long after a support none begins while PV gives more than the house needs.
SUPPORT_S = 300
# The reserve is a stored setting: it is filled again only this long after it was given back. A setpoint of 0 W
# blocks the discharge until then.
RESERVE_PAUSE_S = 900
# A battery that refills its reserve from the grid may do so this long; one that does not follow a setpoint has failed
# after the second time. Both begin anew while its power comes down, which by 8 W/s takes 63 s for ``FALL_W``. The
# effect of the reserve is watched by ``KeptSettings``.
EFFECT_W, REFILL_S, EFFECT_S = 300, 75, 120
# A charge without effect is given up and tried again later, after some in a row much later: the battery may be too
# cold. A nearly full one takes little power.
START_S, IDLE_W, FULL_SOC = 60, 100, 98
RETRY_S, ATTEMPTS, LATE_RETRY_S = 900, 3, 6*3600
PV_VOLTAGE_V, DAYLIGHT_W = 50, 300

# States in which the device reports a fault of its battery, its inverter or itself.
FAULTS = {'statebms': 'error', 'stateinverter': 'error', 'statecorecontrolmodule': 'critical error'}

# Causes that do not pass on their own.
LASTING = frozenset({'access_denied', 'device_identity', 'read_only_device'})


class SonnenError(HardwareAPIError):
    """A failed request, or a state that forbids a command: a fixed cause, never an answer, address or token."""

    #: Whether a command may have arrived although its answer is missing.
    delivered = False

    def __init__(self, message, reason=None):
        super().__init__(message)
        if reason is not None:
            self.reason = reason


class SonnenReadError(SonnenError, DeviceReadError):
    """The device could not be read just now; no command was sent."""


def _cause(status, answer):
    """The fixed cause of a refused request."""
    if status == 403 and b'VPP' in answer:
        return 'read_only_device'
    if status in (401, 403):
        return 'access_denied'
    if status == 404:
        return 'device_identity'
    # The interface restarts now and then, or is busy.
    return 'connection_closed' if status >= 500 or status in TRANSIENT_HTTP_STATUSES else 'rejected'


class SonnenAPI:
    def __init__(self, host, port, token):
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{port}/api/v2/"
        self.token = token
        self.opener = None
        self.deadline = RequestDeadline('eos-sonnen-request')

    def send(self, method, path, form=None):
        # The status needs no token, so a wrong one leaves the measurements alone.
        headers = {'Accept': 'application/json',
                   **({'Auth-Token': self.token} if self.token and path != 'status' else {})}
        request = Request(self.url+path, data=None if form is None else urlencode(form).encode(), headers=headers,
                          method=method)
        started = []

        def exchange():
            if self.opener is None:
                self.opener = build_opener(ProxyHandler({}), NoRedirect())
            started.append(True)
            try:
                with self.opener.open(request, timeout=TIMEOUT_S) as response:
                    return response.status, response.read(MAX_ANSWER+1)
            except HTTPError as refusal:
                with refusal:
                    return refusal.code, refusal.read(MAX_ANSWER+1)
        try:
            status, raw = self.deadline.run(exchange, DEADLINE_S)
            if 200 <= status < 300:
                if len(raw) > MAX_ANSWER:
                    raise ValueError('Oversized answer')
                answer = json.loads(raw) if raw.strip() or method == 'GET' else None
                if answer is False or isinstance(answer, dict) and 'error' in answer:
                    raise SonnenError('The sonnenBatterie refused a request', 'rejected')
                return answer
        except SonnenError:
            raise
        except (OSError, HTTPException, ValueError, TypeError) as error:
            unreadable = 'invalid_response' if method == 'GET' else 'not_acknowledged'
            failure = SonnenError('No valid answer of the sonnenBatterie',
                                  unreadable if isinstance(error, ValueError) else None)
            # Not when the request before it still blocked it, or without a connection.
            failure.delivered = bool(started) and not isinstance(error, URLError)
            raise failure from None
        failure = SonnenError('The sonnenBatterie refused a request', _cause(status, raw))
        failure.delivered = status >= 500  # Failed, which does not say how far it has come.
        # For the diagnosis only the status, without the address.
        raise failure from HTTPError('', status, '', None, None)

    def get(self, path):
        """A JSON object of the device; anything that can pass on its own is a short read failure."""
        try:
            answer = self.send('GET', path)
        except SonnenError as error:
            if error.reason in LASTING:
                raise
            raise SonnenReadError(str(error), error.reason) from error
        if not isinstance(answer, dict):
            raise SonnenReadError('Unexpected answer of the sonnenBatterie', 'invalid_response')
        return answer


def _whole(value, low, high):
    """An integer the device gives as a number or as a text."""
    value = bounded(number(value), low, high)
    return None if value is None or value != int(value) else int(value)


class BackupReserve(KeptSettings):
    """The backup reserve in %: a full one keeps the battery from discharging while PV still charges it.

    It is its own connection. The device tells no serial number, and no reading comes without a reserve.
    """
    SETTINGS = {RESERVE: BACKUP_RESERVE}
    RANGES = {RESERVE: range(FULL+1)}
    BLOCKS = {RESERVE: (FULL,)}
    STAGE = 'backup_reserve'

    def __init__(self, driver):
        super().__init__(driver, self)
        self.diagnostics = {}

    def fail(self, stage, address, message, reason):
        # One that may be a block left behind is at 100 %.
        raise SonnenError(message, 'backup_reserve_full' if reason == f'{self.STAGE}_invalid' else reason)

    def read(self, since):
        self.driver._settings(since)
        return {RESERVE: self.driver.reserve}

    def write(self, words):
        value, delivered = words[RESERVE], True
        try:
            answer = self.driver.api.send('PUT', 'configurations', words)
        except SonnenError as error:
            delivered = error.delivered
            raise
        finally:
            if delivered:
                self.driver.written(BACKUP_RESERVE, value)
                if value != FULL:
                    self.driver.given_back_at = monotonic()
        if isinstance(answer, dict) and _whole(answer.get(RESERVE, value), 0, FULL) != value:
            failure = SonnenError('The sonnenBatterie did not take the backup reserve', 'readback_mismatch')
            failure.delivered = True
            raise failure

    def refused(self, error):
        return not getattr(error, 'delivered', True)

    def possible(self, address, word, own):
        return word == FULL

    def prove(self, since):
        if not self.driver.limits_held:
            # A device of the virtual power plant refuses this one, before its reserve is changed.
            self.driver._command(0)


class SonnenHTTPv2(BatteryDriver):
    info = PluginInfo('sonnen_http_v2', 'sonnenBatterie – local JSON API v2', 'battery')
    provides_site_consumption = True
    # The support a vehicle needs ends a rest.
    uses_dispatch_context = True
    # sonnen: outside the manual mode a setpoint only lasts as long as the timer of the remote command.
    write_durability = WriteDurability(maker='sonnen', volatile=frozenset({SETPOINT}))
    configuration = (
        PluginField('host', 'Address of the sonnenBatterie', 'text'),
        PluginField('port', 'HTTP port', 'number', default=80),
        PluginField('grid_meter_enabled', 'Provide common grid meter', 'boolean', default=True),
        PluginField('remote_control', 'Control the battery', 'boolean', default=False),
        PluginField('api_token', 'API token, needed for control (empty when editing: unchanged)', 'password',
                    required=False, default=''),
        PluginField('grid_charge_supported', 'Allow charging from the grid', 'boolean', default=False),
        PluginField('battery_charge_power', 'Highest charging power of the battery (W)', 'number', required=False),
        PluginField('battery_discharge_power', 'Highest discharging power of the battery (W)', 'number',
                    required=False),
    )

    def __init__(self, ha, params):
        values = parameters(self.configuration, params)
        try:
            host = checked_host(values['host'])
        except ValueError as error:
            raise PluginParameterError('Invalid address of the sonnenBatterie', 'host') from error
        port = values['port']
        if port != int(port) or not 1 <= port <= 65535:
            raise PluginParameterError('Invalid port of the sonnenBatterie', 'port')
        token = (values['api_token'] or '').strip()
        if token and not re.fullmatch(r'[!-~]+', token) or values['remote_control'] and not token:
            raise PluginParameterError('Control needs the API token of the sonnenBatterie', 'api_token')
        try:
            host = ipaddress.ip_address(host).compressed
        except ValueError:
            host = host.lower()
        # The highest charging and discharging power of the storage. The device tells only that of its inverter, and
        # only with the token: the setup would go on with an estimate, which may be a limit the battery rests for.
        self.highest = []
        for key in ('battery_charge_power', 'battery_discharge_power'):
            if values['remote_control'] and bounded(values[key], EFFECT_W, MAX_W) is None:
                raise PluginParameterError('Control needs the highest powers of the battery', key)
            self.highest.append(values[key])
        self.api = SonnenAPI(host, int(port), token)
        self.device_key = f'sonnen:{host}:{int(port)}'
        enabled = values['remote_control']
        self.grid_charge = enabled and values['grid_charge_supported']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features = BatteryFeatures(enabled, enabled, enabled)
        self.ids = dict.fromkeys(('soc', 'charge_power', 'discharge_power', 'mode'), '')
        self.measurement_keys = (*BatteryDriver.measurement_keys, 'inverter_ac',
                                 *(('solar', 'grid', 'house_total') if values['grid_meter_enabled'] else ()))
        self.stamp = (None, 0)
        # Last status: when, the power the house needs beyond PV, and the operating mode.
        self.sampled_at = -inf
        self.solar = self.need = self.mode = self.battery = self.soc = None
        # How long ago the device gave the last answer for the first time.
        self.age = 0
        # Grid or backup operation as the last answer tells it, and as last reported by the device.
        self.told = self.supply = None
        # Backup operation, until the device reports the grid again.
        self.island = False
        # Last settings: when, the reserve and the rated power.
        self.settings_at = -inf
        self.reserve = self.rated = None
        # PV strings on the device itself; None until it could be seen in daylight, and when that was last asked.
        self.hybrid, self.strings_at = None, -inf
        # Parts with a fault as last reported by the device.
        self.faults = set()
        self.states_at = None  # When it last named one; None: never.
        # What this plugin commands: None (nothing yet), 'free', 'rest', 'block' or 'charge'.
        self.state = None
        self.setpoint = None
        # A grid charge may go on until its end is acknowledged or seen; when it was last sent.
        self.charging, self.charge_at = False, -inf
        self.rest_until = 0
        self.supported_at = -inf  # When a vehicle was last supported.
        # Whether this is one storage of a group, and whether the house needed power when its last share was nothing.
        self.grouped, self.nothing = False, None
        self.limits = BackupReserve(self)
        self.given_back_at = None
        self.refills = False
        # What has been noted in the log.
        self.noted = set()
        # Since when the battery does not follow, as (kind, time), or since its power has last come down.
        self.deviation, self.falling = None, Falling()
        self.retry_at, self.failures = 0, 0
        self._source_problems = {}

    # Reading

    def _status(self):
        self.told, self.age = None, 0
        data = self.api.get('status')
        clock = monotonic()
        values = {key: bounded(number(data.get(key)), -MAX_W, MAX_W)
                  for key in ('USOC', 'Pac_total_W', 'Production_W', 'Consumption_W', 'GridFeedIn_W')}
        if data.get('Timestamp') is None or data['Timestamp'] != self.stamp[0]:
            self.stamp = (data.get('Timestamp'), clock)
        elif clock-self.stamp[1] >= STALE_S:
            raise SonnenReadError('The sonnenBatterie repeats an old answer', 'invalid_response')
        self.age = clock-self.stamp[1]
        word = data.get('SystemStatus')
        self.told = SUPPLY.get(word) if isinstance(word, str) else None
        if self.told:
            self.island = self.told == 'backup'
        soc, power = bounded(values['USOC'], 0, 100), values['Pac_total_W']  # Positive: discharging.
        # Without one of them it is no v2 answer; nothing but zeros is one of a device that just starts.
        if soc is None or power is None or not any(values.values()):
            raise SonnenReadError('Incomplete answer of the sonnenBatterie', 'invalid_response')
        flags = [data.get(key) for key in ('BatteryDischarging', 'BatteryCharging')]
        # Seen from the grid side a hybrid may give PV power as well: then the battery power is unknown.
        conflict = abs(power) > FLAG_W and all(type(flag) is bool for flag in flags) and flags != [power > 0, power < 0]
        self.battery = None if conflict else -power
        solar, house = values['Production_W'], values['Consumption_W']
        self.solar = None if solar is None else max(0, solar)
        self.need = None if solar is None or house is None else house-self.solar
        self.soc = soc
        self.mode = None if data.get('OperatingMode') is None else str(data['OperatingMode'])
        self.sampled_at = clock
        if self.charging and self.mode not in AUTOMATIC and (self.battery is None or self.battery >= IDLE_W):
            # In manual mode a setpoint does not run out: the time begins once the battery has stopped charging.
            self.charge_at = clock
        if clock-self.charge_at >= CHARGE_ENDS_S:
            self.charging = False
        return values

    def nameplate(self):
        """Whether the device measures the grid; its size and power need the token, which comes later."""
        values = self._status()
        output, solar, feed, house = (values[key] for key in (
            'Pac_total_W', 'Production_W', 'GridFeedIn_W', 'Consumption_W'))
        # Exactly 0 W may also be a device without a meter, and the house power has to match.
        matches = None not in (solar, house) and feed and abs(solar+output-feed-house) <= MATCH_W
        return BatteryNameplate(grid_meter=True if matches and 'grid' in self.measurement_keys else None)

    def _report_supply(self, seen):
        """Note grid or backup operation; the maker knows no other word, so without one the last report expires."""
        if self.told:
            self.supply = PowerSupplyReading(self.told, seen)

    def _read(self, states, now):
        try:
            return self._measured(now)
        finally:
            self.limits.confirm(now)

    def _measured(self, now):
        self._source_problems = {}
        try:
            values = self._status()
        except SonnenError as error:
            seen = now-timedelta(seconds=self.age)
            self._report_supply(seen)
            return supply_alone(self, error, self.supply, seen)
        # An answer the device repeats is as old as when it came first.
        seen = now-timedelta(seconds=self.age)
        self._report_supply(seen)
        battery, soc = self.battery, values['USOC']
        if battery is None:
            for key in ('battery_charge', 'battery_discharge'):
                self._source_problems[key] = {'reason': 'sign_conflict', 'max_age_s': 120}
        self._watch(battery, soc)
        grid, house = values['GridFeedIn_W'], values['Consumption_W']
        measured = {'inverter_ac': values['Pac_total_W'], 'solar': self.solar, 'grid': None if grid is None else 0-grid,
                    'house_total': None if house is None else max(0, house)}
        return BatteryReading(
            soc, None if battery is None else max(0, battery), None if battery is None else max(0, 0-battery),
            seen, seen, seen,
            {key: Measurement(measured[key], seen) for key in self.measurement_keys if key in measured},
            power_supply=self.supply)

    def _settings(self, since):
        """The reserve, the rated power and any fault, read at ``since`` or later."""
        if self.settings_at >= since:
            return
        asked = monotonic()
        data = self.api.get('configurations')
        reserve = _whole(data.get(RESERVE), 0, FULL)
        if reserve is None:
            raise SonnenReadError('The sonnenBatterie does not say its backup reserve', 'invalid_response')
        self.rated = bounded(number(data.get(RATED)), 500, MAX_W) or self.rated
        # A smaller one could not be written back.
        self.reserve = SMALLEST_RESERVE if 0 < reserve < SMALLEST_RESERVE else reserve
        self.settings_at = asked
        try:
            states = self.api.get('latestdata').get('ic_status')
        except SonnenError:
            states = None  # Not every version has it.
        for key, fault in FAULTS.items():
            # A part that is not named keeps the fault it has reported.
            if isinstance(states, dict) and isinstance(states.get(key), str):
                (self.faults.add if states[key] == fault else self.faults.discard)(key)
                self.states_at = asked

    def _strings(self, since):
        """In daylight, whether PV hangs on the device itself; without an answer it is asked again."""
        if self.hybrid is None and (self.solar or 0) >= DAYLIGHT_W and self.strings_at < since:
            self.strings_at = monotonic()
            try:
                inverter = self.api.get('inverter')
            except SonnenError:
                return
            volts = [bounded(number(inverter.get(key)), 0, 2000) for key in ('upv', 'upv1', 'upv2', 'upv3', 'upv4')]
            volts = [volt for volt in volts if volt is not None]
            self.hybrid = max(volts) >= PV_VOLTAGE_V if volts else None

    def power_limits(self, states):
        """Asked before every command to a group of storages, and never of a single one."""
        self.grouped = True
        return self._most() if None not in self.highest else None

    def _most(self):
        return tuple(min(self.rated or watts, watts) for watts in self.highest)

    @property
    def grid_charge_available(self):
        return self.grid_charge and monotonic() >= self.retry_at

    # Watching the effect

    def _note(self, name, message, *values):
        """Write to the log once what is easily overlooked and does not end control."""
        if name not in self.noted:
            self.noted.add(name)
            _LOGGER.warning('sonnen_http_v2 %s: '+message, name, *values)

    def _from_grid(self, battery):
        """The part of a charging power that is more than the surplus of PV."""
        return battery-max(0, 0-(self.need or 0))

    def _watch(self, battery, soc):
        """Note since when the battery power (positive: charging) does not follow the command."""
        self.limits.watch(None if battery is None else self.state == 'block' and battery <= -EFFECT_W,
                          battery)
        if battery is None or self.state == 'block' and battery > 0 and self.need is None:
            return  # That does not tell whether it follows.
        kind = None
        watts, at = self.setpoint or (0, -inf)
        if self.mode == MANUAL:
            # There an own charge does not run out, and after a restart nothing else would tell of it.
            kind = 'manual' if self.features.charge_limit and self._from_grid(battery) >= EFFECT_W else None
        elif self.state == 'block':
            kind = 'refill' if self._from_grid(battery) >= EFFECT_W else None
        # Without a repetition the setpoint has run out: the device regulates itself.
        elif monotonic()-at < SETPOINT_S:
            if self.state == 'charge':
                # Nearly full it may take little, but it never discharges.
                if battery <= -IDLE_W or battery < IDLE_W and soc < FULL_SOC:
                    kind = 'idle'
                elif battery >= IDLE_W:
                    self.failures = 0
                    kind = 'excess' if battery > watts*(1+ABOVE)+STEP_W else None
            elif self.state == 'rest' and abs(battery) >= EFFECT_W:
                kind = 'excess'
            if kind == 'excess' and battery > 0 and self._from_grid(battery) < EFFECT_W:
                kind = 'pv'  # That costs nothing, and an owner reports it of a 10 performance.
        if kind is None:
            self.deviation = None
        elif self.deviation is None or self.deviation[0] != kind or kind != 'idle' and self.falling.goes_on(battery):
            self.deviation = (kind, monotonic())
            self.falling.start(battery)
        if self._deviates('manual', EFFECT_S):
            self._note('charges_in_manual_mode', 'the battery charges with %d W and goes on until somebody ends that '
                       'at the device', battery)
        if self._deviates('pv', EFFECT_S):
            self._note('pv_charges_on', 'PV charges the battery with %d W although it is told to take %d W',
                       battery, watts)

    def _deviates(self, kind, seconds):
        return (self.deviation is not None and self.deviation[0] == kind
                and monotonic()-self.deviation[1] >= seconds)

    def _enter(self, state):
        if state != self.state:
            self.state, self.deviation = state, None

    def _keep_reserve(self, full=None):
        """Fill the reserve or give it back; None: leave it, but fail if somebody else has changed it.

        After a restart it is given back all the same: the device may still show the one from before it was filled.
        """
        def wanted(own):
            if own[RESERVE] == FULL:
                self.limits.shown = None  # Asked again as soon as the user has corrected it.
                raise SonnenError('The backup reserve of the sonnenBatterie is at 100 %', 'backup_reserve_full')
            setting = self.limits.settings[RESERVE]
            if full is None and (setting.sent is not None or setting.unanswered is not None):
                return {}
            return {RESERVE: FULL} if full else own
        self.limits.command(self._ready, wanted)

    # Setpoints

    def _command(self, watts):
        """Send a setpoint in W (positive: charging) when it is new or due again."""
        now = monotonic()
        if self.setpoint is not None:
            last, at = self.setpoint
            # Less is due at once: the limit of the grid connection may be what asks for it.
            if 0 <= watts-last < STEP_W and (watts > 0) == (last > 0) and now-at < RENEW_S:
                return
        self.setpoint, delivered = None, True
        try:
            self.api.send('POST', f"setpoint/{'charge' if watts else 'discharge'}/{watts}")
        except SonnenError as error:
            delivered = error.delivered
            raise
        finally:
            if delivered:
                self.written(SETPOINT, watts)
            if delivered and watts:
                self.charging, self.charge_at = True, now
        self.setpoint = watts, now
        self.charging = watts > 0

    def _rest(self):
        self._command(0)
        self._enter('rest')

    def _end_charge(self):
        """End a grid charge at once; without an acknowledgement it goes on and the command has failed."""
        if self.charging:
            self._check_mode()
        if self.charging:
            self._command(0)

    def _free(self, state='free'):
        """The device regulates itself: a setpoint of 0 W runs out."""
        self._end_charge()
        self._enter(state)

    def _drop_charge(self):
        try:
            self._free()
        except SonnenError:
            pass  # The command that control sends instead ends it, or fails as well.

    def _charge(self, watts):
        """Charge with ``watts`` from PV and the grid; the device ends that on its own."""
        watts = min(watts, floor(self._most()[0]))
        if self._deviates('idle', START_S):
            self._drop_charge()
            self._give_up_charging('The battery does not follow the charging command')
        self._enter('charge')  # Before the answer: without one the charge may run all the same.
        try:
            self._command(watts)
        except SonnenError as error:
            if error.reason not in ('rejected', 'connection_closed'):
                raise
            self._drop_charge()
            self._give_up_charging('The device refuses to charge from the grid')

    def _give_up_charging(self, message):
        """Control holds the charge instead until the next attempt."""
        self.failures += 1
        self.retry_at = monotonic()+(RETRY_S if self.failures < ATTEMPTS else LATE_RETRY_S)
        raise GridChargeUnavailable(message)

    # Commands

    def _check_mode(self):
        if monotonic()-self.sampled_at >= SAMPLE_MAX_AGE_S:
            self._status()
        if self.mode is None:
            raise SonnenReadError('The sonnenBatterie does not tell its operating mode', 'invalid_response')
        if self.mode not in AUTOMATIC:
            raise SonnenError('The sonnenBatterie is in no automatic mode', 'automatic_mode_off')

    def _ready(self, since):
        """Fail while the battery must not be commanded, with settings read at ``since`` or later."""
        self._check_mode()
        if self.island:
            # Seen only now: the next reading pauses control.
            raise SonnenReadError('The sonnenBatterie supplies an island')
        self._settings(since)
        self._strings(since)
        if self.hybrid:
            raise SonnenError('A sonnenBatterie with PV strings of its own is only read', 'read_only_device')
        if self.faults:
            raise SonnenError('The sonnenBatterie reports a fault', 'storage_fault')
        if self.states_at is not None and monotonic()-self.states_at >= STATES_MAX_AGE_S:
            raise SonnenReadError('The sonnenBatterie does not tell its state any more', 'invalid_response')

    def _partial(self, charge, discharge):
        """Those of the two limits that the storage could exceed, by whether they are for charging."""
        return {charging: limit for charging, limit, most in zip((True, False), (charge, discharge), self._most())
                if limit < most-STEP_W and not (charging and self.soc >= 100)}

    def _exceeds(self, limits):
        """True while the battery, left to itself, would exceed one of ``limits``."""
        if self.need is None:
            return bool(limits)
        # What the house asks of it, and what it does while it regulates itself: it may also charge its reserve.
        powers = [0-self.need, *([self.battery] if self.battery and self.state not in ('rest', 'charge') else ())]
        return any(abs(power) > limits.get(power > 0, inf)+FLOW_MARGIN_W for power in powers)

    @plugin_operation('apply')
    def _apply(self, command, states):
        if command.mode == 'grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        self._ready(monotonic()-SETTINGS_MAX_AGE_S)
        charge = floor(command.charge_w)
        discharge = floor(command.discharge_w) if command.mode == 'limits' else 0
        if command.mode == 'grid_charge' and charge >= STEP_W:
            self._keep_reserve()
            self._charge(charge)
            return self._check_effect()
        if command.required_discharge_w > 0:
            self._support()
        supported = monotonic()-self.supported_at < SUPPORT_S
        if self.grouped:
            self._share(command.charge_w, command.discharge_w, command.net_demand_w, supported)
        elif charge < STEP_W and discharge < STEP_W and not supported:
            self._keep_reserve()
            self._rest()
        else:
            self._end_charge()
            if self._deviates('refill', REFILL_S):
                self.refills = True
                self._note('reserve_refills', 'the battery fills its backup reserve from the grid')
            block = discharge < STEP_W <= charge and not self.refills and (
                self.given_back_at is None or monotonic()-self.given_back_at >= RESERVE_PAUSE_S)
            self._keep_reserve(block)
            state = 'block' if block else 'free'
            limits = self._partial(MAX_W if supported else charge, MAX_W if block else discharge)
            if self._exceeds(limits):
                self.rest_until = monotonic()+REST_MIN_S
                if min(limits.values()) >= STEP_W:
                    # Perhaps a maximum power below the highest one in the settings of the storage.
                    self._note('rests_above_limit', 'the battery rests while it would exceed %d W charging or %d W '
                               'discharging', charge, discharge)
            if limits and monotonic() < self.rest_until:
                self._rest()
            else:
                self._free(state)
        self._check_effect()

    def _support(self):
        """A vehicle needs the battery: it regulates itself, even if it charges until the vehicle draws power."""
        self.supported_at, self.rest_until = monotonic(), 0

    def _share(self, charge, discharge, demand, supported):
        """Follow the share of a group, which is cut to the ``demand`` of the house: in one direction at most.

        A device that regulates itself at the common grid connection takes part by itself, whatever its share is. It
        only rests without one, by a setpoint: with every cloud that changes, which would wear the reserve.
        """
        nothing, before = not charge and not discharge, self.nothing
        self.nothing = (demand or 0) > 0 if nothing else None
        if self.nothing not in (None, before):
            # Sent to all storages before the direction changes; the share follows at once.
            return self._end_charge()
        if demand is None:
            # Not cut to it: the device knows the power of the house itself, but not its share of that.
            rests = self.need is None or not (discharge if self.need > 0 else charge)
        elif nothing:
            # A full battery takes nothing anyway. At 0 W none gets a share.
            rests = demand > 0 or not supported and self.soc < 100 if demand else self.state == 'rest'
        else:
            if demand > self._partial(MAX_W, discharge).get(False, inf)+FLOW_MARGIN_W:
                self.rest_until = monotonic()+REST_MIN_S
            elif discharge > max(0, demand)+1:
                self._support()  # More than the house needs: that is for a vehicle.
            rests = monotonic() < self.rest_until
        if rests:
            self._keep_reserve()
            return self._rest()
        self._keep_reserve(False)
        self._free()

    def _check_effect(self):
        if self._deviates('excess', EFFECT_S):
            raise SonnenError('The battery does not follow the command', 'readback_mismatch')

    @plugin_operation('release')
    def _release(self, states):
        """Back to the device's own regulation; without a command of this plugin nothing is written."""
        failure = None
        try:
            self._free()
        except SonnenError as error:
            failure = error  # The reserve does not wait for that.
        if self.limits_held is not False and self.limits.own()[RESERVE] not in self.limits.RANGES[RESERVE]:
            # The remembered reserve is lost, but this plugin sets no other one than 100 %.
            self._settings(monotonic())
            if self.reserve == FULL:
                raise SonnenError('The backup reserve of the user is not known', 'backup_reserve_full')
            self.hold_limits(False)
        self.limits.give_back()
        if failure is not None:
            raise failure


PLUGINS = (SonnenHTTPv2,)
