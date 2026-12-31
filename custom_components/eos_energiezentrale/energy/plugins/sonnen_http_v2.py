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
- Not controlled: a device in sonnen's virtual power plant, which refuses setpoints, and the sonnenBatterie 10
  hybrid, which PV charges whatever the setpoint says.

Sources: sonnenBatterie API 1.0.0, the description each device serves itself (``/api/doc.html``), names and values
only; evcc (MIT), https://github.com/evcc-io/evcc, and reports of owners in its issues.
"""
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

from ._transport.modbus_tcp import checked_host
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, DeviceReadError, GridChargeUnavailable, HardwareAPIError,
    Measurement, NoRedirect, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, RequestDeadline,
    WriteDurability, bounded, number, parameters, partial_read_failure, plugin_operation, report_plugin_read,
)

_LOGGER = logging.getLogger(__name__)

# Socket inactivity and the whole exchange; an answer is a few kilobytes.
TIMEOUT_S, DEADLINE_S, MAX_ANSWER = 3, 5, 65536
# The same time stamp for this long: the device repeats an old answer.
STALE_S = 60
MAX_W = 100000
# Above this the direction of the battery power must fit the device's own charging and discharging flags.
FLAG_W = 300

# Operating modes in which a setpoint ends on its own: self-consumption, time of use, optimization.
AUTOMATIC = ('2', '10', '11')
RESERVE, RATED = 'EM_USOC', 'IC_InverterMaxPower_w'
SUPPLY = {'OnGrid': 'grid', 'OffGrid': 'backup'}
# Names of the settings in the write monitor, and of the value remembered for the release.
SETTINGS = BACKUP_RESERVE, SETPOINT = 'backup_reserve', 'battery_setpoint'
# A full reserve keeps the battery from discharging. The device refuses 1 to 4 %.
FULL, SMALLEST_RESERVE = 100, 5
SETTINGS_MAX_AGE_S = 60
# A measurement of the current control cycle; an older one is read again before a command.
SAMPLE_MAX_AGE_S = 15
# The device drops a setpoint after 30 s; a charge may go on for a little longer. The control cycles of a real system
# are 2.6 to 11 s apart, so a repetition every 10 s would often wait for 20 s.
RENEW_S, SETPOINT_S, CHARGE_ENDS_S = 8, 30, 35
# Smaller powers count as none; smaller changes of a setpoint wait for its next repetition.
STEP_W = 100
# A battery that charges with more than this part above its setpoint, and STEP_W, does not follow it.
ABOVE = .1
FLOW_MARGIN_W = 50
# Rest because of a limit lasts at least this long, so that it does not flap with the house load.
REST_MIN_S = 60
# The reserve is a stored setting: it is filled again only this long after it was given back. A setpoint of 0 W
# blocks the discharge until then.
RESERVE_PAUSE_S = 900
# The device may show a written reserve late. If it still shows the former one after that time, the write may not
# have been carried out: it is repeated this often, then with a notice and, while it is filled, a few times a day.
SETTLE_S = 300
REPEATS, LATE_S = 3, 6*3600
# The settings cannot be read for this long after the return: that is reported.
UNREAD_S = 1800
# The battery does not follow: seconds until the command is repeated, and until it counts as failed.
EFFECT_W, REPEAT_S, EFFECT_S = 300, 60, 120
# A charge without effect is given up and tried again later; a nearly full battery takes little power.
START_S, IDLE_W, FULL_SOC = 60, 100, 98
RETRY_S, ATTEMPTS = 900, 3
PV_VOLTAGE_V, DAYLIGHT_W = 50, 300

# States in which the device reports a fault of its battery, its inverter or itself.
FAULTS = {'statebms': 'error', 'stateinverter': 'error', 'statecorecontrolmodule': 'critical error'}

# Causes that do not pass on their own.
LASTING = frozenset({'access_denied', 'device_identity', 'read_only_device'})


def supply_alone(driver, error, supply, now):
    """The reading when a measurement fails after the device has just said that it is not on the grid.

    Control bridges a failed reading with the last one, but a report that pauses it must arrive all the same.
    Without such a report the failure is raised.
    """
    if supply is None or supply.mode == 'grid' or supply.sample != now:
        raise error
    partial_read_failure(driver, error, 'battery')
    return BatteryReading(None, None, None, power_supply=supply)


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
    # The interface restarts now and then.
    return 'connection_closed' if status >= 500 else 'rejected'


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
        raise failure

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


class SonnenHTTPv2(BatteryDriver):
    info = PluginInfo('sonnen_http_v2', 'sonnenBatterie – local JSON API v2', 'battery')
    provides_site_consumption = True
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
        self.solar = self.need = self.mode = None
        # Grid or backup operation as the last answer tells it, and as last reported by the device.
        self.told = self.supply = None
        # Last settings: when, the reserve and the rated power.
        self.settings_at = -inf
        self.reserve = self.rated = None
        # PV strings on the device itself; None until it could be seen in daylight.
        self.hybrid = None
        # A fault as last reported by the device.
        self.fault = False
        # What this plugin commands: None (nothing yet), 'free', 'rest', 'block' or 'charge'.
        self.state = None
        self.setpoint = None
        # Until when a grid charge can go on; it counts as ended only after that or once its end is acknowledged.
        self.charging_until = 0
        self.rest_until = 0
        # Reserve the device has acknowledged; None: unknown, or none sent. How often it was written again.
        self.sent = self.sent_at = None
        self.repeats = 0
        self.given_back_at = None
        self.repeated = self.refills = self.limit_noted = False
        # Since when the battery does not follow, as (kind, time).
        self.deviation = None
        self.retry_at, self.failures = 0, 0
        self._source_problems = {}

    # Reading

    def _status(self):
        self.told = None
        data = self.api.get('status')
        clock = monotonic()
        values = {key: bounded(number(data.get(key)), -MAX_W, MAX_W)
                  for key in ('USOC', 'Pac_total_W', 'Production_W', 'Consumption_W', 'GridFeedIn_W')}
        if data.get('Timestamp') is None or data['Timestamp'] != self.stamp[0]:
            self.stamp = (data.get('Timestamp'), clock)
        elif clock-self.stamp[1] >= STALE_S:
            raise SonnenReadError('The sonnenBatterie repeats an old answer', 'invalid_response')
        self.told = SUPPLY.get(data.get('SystemStatus'))
        # Without one of them it is no v2 answer; nothing but zeros is one of a device that just starts.
        if values['USOC'] is None or values['Pac_total_W'] is None or not any(values.values()):
            raise SonnenReadError('Incomplete answer of the sonnenBatterie', 'invalid_response')
        solar, house = values['Production_W'], values['Consumption_W']
        self.solar = None if solar is None else max(0, solar)
        self.need = None if solar is None or house is None else house-self.solar
        self.mode = str(data.get('OperatingMode'))
        self.sampled_at = clock
        return data, values

    def _report_supply(self, now):
        """Note grid or backup operation; the maker knows no other word, so without one the last report expires."""
        if self.told:
            self.supply = PowerSupplyReading(self.told, now)

    def _read(self, states, now):
        self._source_problems = {}
        try:
            data, values = self._status()
        except SonnenError as error:
            self._report_supply(now)
            return supply_alone(self, error, self.supply, now)
        self._report_supply(now)
        power = values['Pac_total_W']  # Positive: discharging.
        flags = [data.get(key) for key in ('BatteryDischarging', 'BatteryCharging')]
        if abs(power) > FLAG_W and all(type(flag) is bool for flag in flags) and flags != [power > 0, power < 0]:
            # Seen from the grid side a hybrid may give PV power as well: then the battery power is unknown.
            for key in ('battery_charge', 'battery_discharge'):
                self._source_problems[key] = {'reason': 'sign_conflict', 'max_age_s': 120}
            battery = None
        else:
            battery = -power
        soc = bounded(values['USOC'], 0, 100)
        self._watch(battery, soc)
        self._confirm(now)
        grid, house = values['GridFeedIn_W'], values['Consumption_W']
        measured = {'inverter_ac': power, 'solar': self.solar, 'grid': None if grid is None else 0-grid,
                    'house_total': None if house is None else max(0, house)}
        return BatteryReading(
            soc, None if battery is None else max(0, battery), None if battery is None else max(0, 0-battery),
            now, now, now, {key: Measurement(measured[key], now) for key in self.measurement_keys if key in measured},
            power_supply=self.supply)

    def _settings(self):
        """The reserve and the rated power; in daylight also whether PV hangs on the device itself."""
        data = self.api.get('configurations')
        reserve = _whole(data.get(RESERVE), 0, FULL)
        if reserve is None:
            raise SonnenReadError('The sonnenBatterie does not say its backup reserve', 'invalid_response')
        self.rated = bounded(number(data.get(RATED)), 500, MAX_W) or self.rated
        # A smaller one could not be written back.
        self.reserve = SMALLEST_RESERVE if 0 < reserve < SMALLEST_RESERVE else reserve
        self.settings_at = monotonic()
        try:
            states = self.api.get('latestdata').get('ic_status')
        except SonnenError:
            states = None  # Not every version has it; a fault once reported stays until the device says otherwise.
        if isinstance(states, dict):
            self.fault = any(states.get(key) == fault for key, fault in FAULTS.items())
        if self.hybrid is None and (self.solar or 0) >= DAYLIGHT_W:
            try:
                inverter = self.api.get('inverter')
            except SonnenError:
                return  # Asked again with the next settings.
            self.hybrid = any(bounded(number(inverter.get(key)), PV_VOLTAGE_V, 2000) is not None
                              for key in ('upv', 'upv1', 'upv2', 'upv3', 'upv4'))

    def power_limits(self, states):
        return None if self.rated is None else (self.rated, self.rated)

    @property
    def grid_charge_available(self):
        return self.grid_charge and monotonic() >= self.retry_at

    # Watching the effect

    def _watch(self, battery, soc):
        """Note since when the battery power (positive: charging) does not follow the command."""
        if battery is None or self.state == 'block' and battery > 0 and self.need is None:
            return  # That does not tell whether it follows.
        kind = None
        watts, at = self.setpoint or (0, -inf)
        # Without a repetition the setpoint has run out: the device regulates itself.
        if self.state == 'block' or monotonic()-at < SETPOINT_S:
            if self.state == 'charge':
                # Nearly full it may take little, but it never discharges.
                if battery <= -IDLE_W or battery < IDLE_W and soc < FULL_SOC:
                    kind = 'idle'
                elif battery >= IDLE_W:
                    self.failures = 0
                    kind = 'excess' if battery > watts*(1+ABOVE)+STEP_W else None
            elif self.state in ('rest', 'block') and battery <= -EFFECT_W:
                kind = 'discharge'
            elif battery >= EFFECT_W:
                kind = 'excess' if self.state == 'rest' else 'refill' if self.need >= 0 else None
        if kind is None:
            self.deviation, self.repeated = None, False
        elif self.deviation is None or self.deviation[0] != kind:
            self.deviation = (kind, monotonic())

    def _deviates(self, kind, seconds):
        return (self.deviation is not None and self.deviation[0] == kind
                and monotonic()-self.deviation[1] >= seconds)

    def _enter(self, state):
        if state != self.state:
            self.state, self.deviation, self.repeated = state, None, False

    # The backup reserve

    def _own_reserve(self):
        """The reserve of the user: the remembered one, else the present one unless that may be ours."""
        own = _whole(self.held_settings.get(BACKUP_RESERVE), 0, FULL) if self.limits_held else None
        if own is None:
            self._settings()
            own = self.reserve
            if own == FULL:
                raise SonnenError('The backup reserve of the sonnenBatterie is at 100 %', 'backup_reserve_full')
        return own

    def _write_reserve(self, value):
        self.sent = None
        try:
            answer = self.api.send('PUT', 'configurations', {RESERVE: value})
        except SonnenError as error:
            if error.delivered:
                self.written(BACKUP_RESERVE, value)
            raise
        self.written(BACKUP_RESERVE, value)
        if isinstance(answer, dict) and _whole(answer.get(RESERVE, value), 0, FULL) != value:
            raise SonnenError('The sonnenBatterie did not take the backup reserve', 'readback_mismatch')
        self.sent, self.sent_at = value, monotonic()

    def _foreign_reserve(self):
        """True when somebody else has changed the reserve that this plugin has filled; it then keeps its value."""
        own = _whole(self.held_settings.get(BACKUP_RESERVE), 0, FULL)
        if not self.limits_held or own is None or self.reserve in (FULL, own):
            return False
        # Neither value of this plugin, so not a late display: it belongs to whoever has set it.
        filled, self.sent = self.sent == FULL, None
        self.hold_limits(False)
        return filled

    def _check_reserve(self, max_age):
        if monotonic()-self.settings_at >= max_age:
            self._settings()
        if self._foreign_reserve():
            raise SonnenError('Something else changes the backup reserve', 'forcible_foreign')

    def _fill_reserve(self):
        """Keep the battery from discharging; PV still charges it."""
        if self.sent == FULL and self._deviates('discharge', REPEAT_S) and not self.repeated:
            self.repeated, self.sent = True, None
        if self.sent == FULL:
            return
        self._check_reserve(SAMPLE_MAX_AGE_S)
        own = self._own_reserve()
        if not self.limits_held:
            # A device of the virtual power plant refuses this one, before its reserve is changed.
            self._command(0)
        self.hold_limits(True, {BACKUP_RESERVE: own})
        self.repeats = 0
        self._write_reserve(FULL)

    def _give_back(self):
        """Write the reserve of the user back; not skipped because the device shows it already."""
        if self.limits_held is False or self.sent not in (None, FULL):
            return
        self._check_reserve(SAMPLE_MAX_AGE_S)
        if not self.limits_held:
            return
        self.repeats = 0
        self._write_reserve(self._own_reserve())
        self.given_back_at = monotonic()

    def _confirm(self, now):
        """Compare the reserve of the device with the one sent; clear the mark once it shows the user's again."""
        clock = monotonic()
        if not self.limits_held or self.sent is None or clock-self.sent_at < SETTLE_S:
            return
        sent = self.sent
        try:
            if self.settings_at-self.sent_at < SETTLE_S or clock-self.settings_at >= SETTINGS_MAX_AGE_S:
                self._settings()
            # A third value is somebody else's.
            late = self.reserve == (self._own_reserve() if sent == FULL else FULL)
            # A notice only ends with a confirmation.
            if not late or self.repeats >= REPEATS:
                self._note(late, now)
            if late:
                # After the return only the few times: the user may have filled the reserve meanwhile.
                if self.repeats < REPEATS or sent == FULL and clock-self.sent_at >= LATE_S:
                    self.repeats, self.sent_at = min(self.repeats+1, REPEATS), clock
                    self._write_reserve(sent)
                return
        except SonnenError:
            # The measurements are complete; the reserve is asked for again with the next ones.
            self.sent = sent
            if sent != FULL and clock-self.sent_at >= UNREAD_S:
                self._note(True, now)
            return
        if sent != FULL:
            self.sent = None
            self.hold_limits(False)

    def _note(self, failing, now):
        """One notice while the reserve stays unconfirmed; it ends when it is confirmed."""
        error = HardwareAPIError('The sonnenBatterie does not show the backup reserve sent',
                                 reason='settings_unconfirmed') if failing else None
        report_plugin_read(self, error=error, group='readback', context={'stage': 'readback'} if failing else {},
                           scope=getattr(self, 'diagnostic_scope', 'plugin/battery')+'/readback',
                           include_partial=False, failure_code='plugin_operation_failed', now=now, brief=False)

    # Setpoints

    def _command(self, watts):
        """Send a setpoint in W (positive: charging) when it is new or due again."""
        now = monotonic()
        if self.setpoint is not None:
            last, at = self.setpoint
            # Less is due at once: the limit of the grid connection may be what asks for it.
            if 0 <= watts-last < STEP_W and (watts > 0) == (last > 0) and now-at < RENEW_S:
                return
        self.setpoint = None
        try:
            self.api.send('POST', f"setpoint/{'charge' if watts else 'discharge'}/{watts}")
        except SonnenError as error:
            if error.delivered:
                self.written(SETPOINT, watts)
                if watts:
                    self.charging_until = now+CHARGE_ENDS_S
            raise
        self.written(SETPOINT, watts)
        self.setpoint = watts, now
        self.charging_until = now+CHARGE_ENDS_S if watts else 0

    def _rest(self):
        self._command(0)
        self._enter('rest')

    def _end_charge(self):
        """End a grid charge at once; without an acknowledgement it goes on and the command has failed."""
        if monotonic() < self.charging_until:
            self._check_mode()
            self._command(0)

    def _free(self, state='free'):
        """The device regulates itself: a setpoint of 0 W runs out."""
        self._end_charge()
        self.setpoint = None
        self._enter(state)

    def _drop_charge(self):
        try:
            self._free()
        except SonnenError:
            pass  # The command that control sends instead ends it, or fails as well.

    def _charge(self, watts):
        """Charge with ``watts`` from PV and the grid; the device ends that on its own."""
        watts = min(watts, floor(self.rated or watts))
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
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures += 1
        self.retry_at = monotonic()+RETRY_S
        if self.failures >= ATTEMPTS:
            self.grid_charge = False
        raise GridChargeUnavailable(message)

    # Commands

    def _check_mode(self):
        if monotonic()-self.sampled_at >= SAMPLE_MAX_AGE_S:
            self._status()
        if self.mode not in AUTOMATIC:
            raise SonnenError('The sonnenBatterie is in no automatic mode', 'automatic_mode_off')

    def _check_device(self, max_age):
        """For every write, also those of a release: a device this plugin may change, and nobody else's reserve."""
        if monotonic()-self.sampled_at >= SAMPLE_MAX_AGE_S:
            self._status()  # Its PV power tells when to ask for PV strings.
        self._check_reserve(max_age)
        if self.hybrid:
            raise SonnenError('A sonnenBatterie with PV strings of its own is only read', 'read_only_device')

    def _ready(self):
        """Fresh values, and none of the states in which the battery must not be commanded."""
        self._check_mode()
        self._check_device(SETTINGS_MAX_AGE_S)
        if self.fault:
            raise SonnenError('The sonnenBatterie reports a fault', 'storage_fault')
        if not self.limits_held and self.reserve == FULL:
            self._own_reserve()

    def _exceeds(self, charge, discharge):
        """True while the battery, left to itself, would exceed a limit; it covers only what the house needs."""
        if self.need is None:
            return self._partial(min(charge, discharge))
        limit = discharge if self.need > 0 else charge
        return self._partial(limit) and abs(self.need) > limit+FLOW_MARGIN_W

    def _partial(self, watts):
        return self.rated is None or watts < self.rated-STEP_W

    @plugin_operation('apply')
    def _apply(self, command, states):
        if command.mode == 'grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        self._ready()
        charge = floor(command.charge_w)
        discharge = floor(command.discharge_w) if command.mode == 'limits' else 0
        if command.mode == 'grid_charge' and charge >= STEP_W:
            self._charge(charge)
            return self._check_effect()
        if charge < STEP_W and discharge < STEP_W:
            self._rest()
        else:
            self._end_charge()
            if self._deviates('refill', REPEAT_S):
                self.refills = True
                _LOGGER.warning('sonnen_http_v2 reserve_refills: the battery fills its backup reserve from the grid')
            state = 'free'
            if discharge >= STEP_W or self.refills:
                self._give_back()
            elif (self.sent == FULL or self.given_back_at is None
                  or monotonic()-self.given_back_at >= RESERVE_PAUSE_S):
                self._fill_reserve()
                state = 'block'
            limits = charge, MAX_W if state == 'block' else discharge
            if self._exceeds(*limits):
                self.rest_until = monotonic()+REST_MIN_S
                if min(limits) >= STEP_W and not self.limit_noted:
                    # Easily overlooked: a maximum power below the rated one in the settings of the storage.
                    self.limit_noted = True
                    _LOGGER.warning('sonnen_http_v2 rests_above_limit: the battery rests while it would exceed '
                                    '%d W charging or %d W discharging', charge, discharge)
            if monotonic() < self.rest_until and self._partial(min(limits)):
                self._rest()
            else:
                self._free(state)
        self._check_effect()

    def _check_effect(self):
        if self._deviates('discharge', EFFECT_S) or self._deviates('excess', EFFECT_S):
            raise SonnenError('The battery does not follow the command', 'readback_mismatch')

    @plugin_operation('release')
    def _release(self, states):
        """Back to the device's own regulation; without a command of this plugin nothing is written."""
        failure = None
        try:
            self._free()
        except SonnenError as error:
            failure = error  # The reserve does not wait for that.
        if self.limits_held is not False and self.sent in (None, FULL):
            try:
                self._check_device(SAMPLE_MAX_AGE_S)
            except SonnenError as error:
                if error.reason != 'forcible_foreign':
                    raise
            if self.limits_held is None:
                # The remembered mark cannot be read. This plugin sets no other reserve than 100 %.
                self._own_reserve()
                self.hold_limits(False)
            self._give_back()
        if failure is not None:
            raise failure


PLUGINS = (SonnenHTTPv2,)
