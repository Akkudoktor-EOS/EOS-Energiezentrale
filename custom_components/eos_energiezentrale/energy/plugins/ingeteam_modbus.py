"""INGECON SUN STORAGE 1Play: measurements over Modbus TCP, control through the web interface of the inverter.

Addresses are those on the wire: 30001 or 40001 less than the number in the maker's document. Measurements follow
Ingeteam's register lists of the 1Play TL M and of the older 1Play TL without M, which use the same addresses for
different values. Settings, request and effect follow the register map the inverter serves itself and two projects
under Apache-2.0: https://github.com/solideus/Ingeteam-iss-homeassistant (web interface) and
https://github.com/scresp0/ingeteam-solar-manager (measurements at a plant).

Control (off by default, TL M only) leaves self-consumption to the inverter and only changes settings of its web
interface, with a user who has installer rights; Modbus only reads them back. A smallest state of charge of 95 %
keeps the battery from discharging, the largest charging current limits charging. The inverter keeps both until they
are changed, so the values it had before are remembered across a restart and written back by the release. The effect
of its discharging current has not been measured: while the battery would exceed such a limit, discharging is
blocked. Charging from the grid is not offered.
"""
from base64 import b64encode
from dataclasses import dataclass, replace
from http.client import HTTPException
import json
import logging
from math import floor
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from ._transport.modbus_device import ModbusDevice, connection_fields
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, DeviceReadError, GridChargeUnavailable, HardwareAPIError,
    Measurement, NoRedirect, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, RequestDeadline,
    bounded, house_consumption, parameters, partial_read_failure, plugin_operation, report_plugin_read,
)

_LOGGER = logging.getLogger(__name__)

# Ingeteam asks for at most ten registers in one request and at least a second between two.
PAUSE_S = 1
WEB_PORT = 80
# Socket inactivity and the whole exchange with the web interface; an answer is a few hundred bytes.
WEB_TIMEOUT_S, WEB_DEADLINE_S, MAX_ANSWER = 5, 10, 65536

# Input registers of both series: date and time. A mains frequency (0.01 Hz) tells the series apart.
CLOCK, CLOCK_COUNT = 0, 6
MAINS = range(4500, 6501)
# TL M: operating time to state of the inverter; PV and AC power; external meter and loads; frequencies of loads and
# grid.
UPTIME, STATUS, INVERTER, METERS, GRID = 6, 15, 28, 69, 71
FREQUENCIES = 45
# TL without M: PV power; frequencies of loads and grid.
OLD_SOLAR, OLD_FREQUENCIES = 25, 28
# First register, number of registers and the place of the battery state among them; voltage, power and state of
# charge are at the same places in both series.
BATTERY, OLD_BATTERY = (17, 10, 9), (14, 8, 7)
VOLTAGE, POWER, LEVEL = 0, 2, 3
DISCHARGING, CHARGING = 1, (2, 3)
# The battery does not answer, or none is set up: its values mean nothing.
NO_BATTERY = (6, 7)
SUPPLY = {2: 'backup', 3: 'grid', 4: 'grid'}
# Stopped, loads bypassed to the grid, emergency charge from the grid: in these the inverter supplies no island, for
# that it has a state of its own. They renew a report of grid operation; starting, waiting for the grid, an emergency
# charge from PV and faults do not.
NO_ISLAND = (0, 6, 8)
# The inverter is locked until a reset, or in its error mode.
FAULTS = (9, 10)

# Holding registers: largest charging current in A, smallest state of charge and the one from which on the battery
# discharges again, in %.
CURRENT, LOWEST, RESUME = 86, 125, 130
# Their names in the write monitor, and in the values remembered for the release.
SETTINGS = {CURRENT: 'max_charge_current', LOWEST: 'lowest_soc', RESUME: 'discharge_resume_soc'}
RANGES = {CURRENT: range(1, 67), LOWEST: range(101), RESUME: range(101)}
# Operating mode and state of charge levels; schedules; options (bit 14 of the first: peak shaving) and schedules.
MODE, MODE_COUNT, SCHEDULES, OPTIONS = 122, 10, 100, 132
SELF_CONSUMPTION = 1
# Bits of the schedules that charge from the grid, discharge, or charge from PV at fixed times.
SCHEDULE_BITS, MORE_SCHEDULE_BITS, PEAK_SHAVING = 0x7C60, 0x0006, 1 << 14
# The inverter wants three to five points between the two.
BLOCKED = {LOWEST: 95, RESUME: 98}
# Nobody has measured what 0 A does.
SMALLEST_A = 1

# With a second between two requests this takes several; before a takeover and a write they are read anew.
SETTINGS_MAX_AGE_S = 300
# A command uses the measurements of the same control cycle; older ones are read again.
SAMPLE_MAX_AGE_S = 15
# Powers up to FLOW_W count as none; the battery may exceed a limit by MARGIN_W before that counts.
FLOW_W, MARGIN_W = 100, 300
# These are stored settings. Less current is sent at once, more only from STEP_A on and after RAISE_S; discharging
# blocked for a power limit stays blocked for PARTIAL_S.
STEP_A, RAISE_S, PARTIAL_S = 2, 300, 1800
# Seconds of a flow beyond a limit until it is sent once more, then reported.
REPEAT_S, EFFECT_S = 75, 150
# An owner has seen writes that were acknowledged and not carried out. If the inverter still shows an earlier value
# after SETTLE_S, it is written again this often, then with a notice and, while it limits, only a few times a day.
SETTLE_S = 300
REPEATS, LATE_S = 3, 6*3600
# The settings cannot be read for this long after the return: that is reported.
UNREAD_S = 1800

# Causes that do not pass on their own.
LASTING = frozenset({'access_denied', 'device_identity', 'rejected'})


def supply_alone(driver, error, supply, now):
    """The reading when a measurement fails after the device has just said that it is not on the grid.

    Control bridges a failed reading with the last one, but a report that pauses it must arrive all the same.
    Without such a report the failure is raised.
    """
    if supply is None or supply.mode == 'grid' or supply.sample != now:
        raise error
    partial_read_failure(driver, error, 'battery')
    return BatteryReading(None, None, None, power_supply=supply)


class WebError(HardwareAPIError):
    """A failed request to the web interface: a fixed cause, never an answer, address, user or password."""

    def __init__(self, message, reason=None, delivered=False):
        super().__init__(message)
        if reason is not None:
            self.reason = reason
        #: Whether the inverter may have carried out the request nevertheless.
        self.delivered = delivered


class WebReadError(WebError, DeviceReadError):
    """The web interface could not be read just now; no command was sent."""


class WebInterface:
    """Settings of the inverter through the requests of its own web pages."""

    def __init__(self, host, unit, user, password):
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{WEB_PORT}/inverter/holding/"
        self.unit, self.user = unit, user
        self.authorization = 'Basic '+b64encode(f'{user}:{password}'.encode('latin-1')).decode()
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.deadline = RequestDeadline('eos-ingeteam-request')

    def _post(self, action, payload):
        # The web pages send JSON with this content type.
        headers = {'Accept': 'application/json', 'Authorization': self.authorization,
                   'Content-Type': 'application/x-www-form-urlencoded'}
        request = Request(f'{self.url}{action}/{self.unit}', json.dumps(payload, separators=(',', ':')).encode(),
                          headers)
        started = []

        def exchange():
            started.append(True)
            try:
                with self.opener.open(request, timeout=WEB_TIMEOUT_S) as response:
                    return response.status, response.read(MAX_ANSWER+1)
            except HTTPError as refusal:
                refusal.close()
                return refusal.code, b''
        try:
            status, raw = self.deadline.run(exchange, WEB_DEADLINE_S)
            if 200 <= status < 300:
                answer = json.loads(raw)
                if not isinstance(answer, dict):
                    raise ValueError('Unexpected answer')
                return answer
        except (OSError, HTTPException, ValueError) as error:
            # Without a connection, or behind a request that is still open, nothing was sent.
            raise WebError('No valid answer of the web interface',
                           'not_acknowledged' if isinstance(error, ValueError) else None,
                           bool(started) and not isinstance(error, URLError)) from None
        if status >= 500:
            raise WebError('The web interface has failed', 'connection_closed', True)
        raise WebError('The web interface has refused a request',
                       {401: 'access_denied', 403: 'access_denied', 404: 'device_identity'}.get(status, 'rejected'))

    def read(self, addresses):
        """The settings as the web pages show them; one that is missing is left out."""
        try:
            answer = self._post('read', [{'address': address, 'length': 1} for address in addresses])
            fields = [field for block in answer['Data'] for field in block['data']]
            return {field['address']: field['value'] for field in fields}
        except WebError as error:
            if error.reason in LASTING:
                raise
            raise WebReadError(str(error), error.reason) from error
        except (KeyError, TypeError):
            raise WebReadError('Unexpected answer of the web interface', 'invalid_response') from None

    def write(self, words):
        """Change several settings in one request."""
        answer = self._post('write', {
            'Values': [{'address': address, 'startbit': 0, 'value': word} for address, word in words.items()],
            'metadata': {'user': self.user, 'host': 'home-assistant'}})
        result = answer.get('result')
        done = [isinstance(field, dict) and field.get('success') for field in result] if isinstance(
            result, list) else [None]
        if done and all(success is True for success in done):
            return
        if done and all(success is False for success in done):
            raise WebError('The inverter has refused a setting', 'rejected')
        raise WebError('The inverter has not confirmed every setting', 'not_acknowledged', True)


def s16(word):
    return word-(1 << 16) if word >> 15 else word


@dataclass(frozen=True)
class Look:
    """The battery as last measured: when, state of charge in %, power in W (charging positive), voltage in V."""
    at: float
    soc: float | None
    watts: float | None
    volts: float | None


class IngeteamConnection(ModbusDevice):
    def __init__(self, values):
        super().__init__(values, pause=PAUSE_S)
        self.web = None
        if values['web_user'] and values['web_password']:
            self.web = WebInterface(self.client.host, self.client.unit, values['web_user'], values['web_password'])
        # The series without M: other registers, and only read.
        self.old = False
        self.settings = {}
        self.look = None
        self.fault = False
        # Grid or backup operation as last reported by the inverter.
        self.supply = None

    def identify(self):
        clock = self.inputs(CLOCK, CLOCK_COUNT, 'identity')
        if not any(clock):
            self.unread('identity', CLOCK, CLOCK_COUNT)
        # The year is left out: nothing says what an inverter without a set clock shows there.
        plausible = all(low <= word <= high for word, (low, high) in zip(
            clock[1:], ((1, 12), (1, 31), (0, 23), (0, 59), (0, 59))))
        if plausible:
            loads, *_, grid = self.inputs(FREQUENCIES, 6, 'identity')
            old_loads, *_, old_grid = self.inputs(OLD_FREQUENCIES, 9, 'identity')
            self.old = loads not in MAINS and grid not in MAINS
            if not self.old or old_loads in MAINS or old_grid in MAINS:
                return
            if loads <= 1 and grid <= 1:
                # No frequency, or a digital input or output of the other series: the inverter stands still.
                self.unread('identity', FREQUENCIES, 6)
        self.fail('identity', CLOCK, 'Expected an INGECON SUN STORAGE 1Play', 'device_identity', CLOCK_COUNT)

    # Settings

    def block(self, address, count, stage, max_age):
        """Holding registers that rarely change, asked again only when they are older than ``max_age``."""
        known = self.settings.get(address)
        if known is not None and monotonic()-known[1] < max_age:
            return known[0]
        words = self.holdings(address, count, stage)
        # The largest current and the levels are never all zero, the bits of the other blocks may be.
        if address in (CURRENT, MODE) and not any(words):
            self.unread(stage, address, count)
        self.settings[address] = words, monotonic()
        return words

    def levels(self, max_age):
        """The settings this plugin changes, as the inverter shows them."""
        levels = self.block(MODE, MODE_COUNT, 'battery_settings', max_age)
        return {CURRENT: self.block(CURRENT, 1, 'battery_settings', max_age)[0],
                LOWEST: levels[LOWEST-MODE], RESUME: levels[RESUME-MODE]}

    def check_mode(self, max_age):
        """Only self-consumption without a program of the user may be limited; returns whether peak shaving is on."""
        if self.block(MODE, MODE_COUNT, 'battery_settings', max_age)[0] != SELF_CONSUMPTION:
            self.settings.clear()  # Asked again as soon as the user has corrected it.
            self.fail('operating_mode', MODE, 'The inverter does not regulate self-consumption', 'storage_mode')
        schedules = self.block(SCHEDULES, 1, 'schedules', max_age)[0]
        options, more = self.block(OPTIONS, 2, 'schedules', max_age)
        if schedules & SCHEDULE_BITS or more & MORE_SCHEDULE_BITS:
            self.settings.clear()
            self.fail('schedules', SCHEDULES, 'A schedule of the inverter is active', 'forcible_foreign')
        return bool(options & PEAK_SHAVING)

    def _web(self, stage, addresses, action):
        if self.web is None:
            self.fail(stage, min(addresses), 'No user of the web interface', 'access_denied', error=WebError)
        return self._request(stage, min(addresses), len(addresses), lambda: action(self.web))

    def check_web(self, levels):
        """The web interface accepts the user and belongs to the same inverter."""
        shown = self._web('web_interface', levels, lambda web: web.read(levels))
        if shown != levels:
            self.fail('web_interface', CURRENT, 'The web interface shows other settings than Modbus', 'device_identity')

    def write_settings(self, words):
        self._web('battery_settings', words, lambda web: web.write(words))

    # Measurements

    def status(self):
        """State of the inverter, read with its operating time, which is never zero; None for an empty answer."""
        words = self.inputs(UPTIME, STATUS+1-UPTIME, 'inverter_status')
        if not any(words):
            return None
        self.fault = words[-1] in FAULTS
        return words[-1]

    def battery(self):
        first, count, state = OLD_BATTERY if self.old else BATTERY
        words = self.inputs(first, count, 'battery')
        if not any(words):
            self.unread('battery', first, count)
        volts = bounded(words[VOLTAGE]/10, 10, 1000)
        soc, watts = bounded(words[LEVEL], 0, 100), bounded(0-s16(words[POWER]), -30000, 30000)
        if words[state] in NO_BATTERY or volts is None:
            soc = watts = volts = None
        elif self.old and watts is not None:
            # The sign of this series is not documented, its state is.
            watts = {DISCHARGING: -abs(watts), **dict.fromkeys(CHARGING, abs(watts))}.get(
                words[state], None if abs(watts) > FLOW_W else 0)
        self.look = Look(monotonic(), soc, watts, volts)
        return self.look

    def _powers(self):
        """PV, AC, grid and house power in W, as far as the inverter tells them."""
        if self.old:
            return {'solar': bounded(self.inputs(OLD_SOLAR, 1, 'solar')[0], 0, 30000)}
        words = self.inputs(INVERTER, 10, 'inverter')
        values = {'solar': bounded(words[5]+words[8], 0, 30000), 'inverter_ac': bounded(s16(words[9]), -30000, 30000)}
        if self.grid:
            meters = self.optional(self.inputs, METERS, 10, 'meters')
            # An older firmware does not know the loads yet.
            meters = meters or [*[0]*(GRID-METERS), *(self.optional(self.inputs, GRID, 1, 'grid') or [0]), 0]
            # Voltage, frequency and power zero: there is no external meter.
            grid = bounded(s16(meters[GRID-METERS]), -30000, 30000) if any(meters[:3]) else None
            values.update(grid=grid, house_total=bounded(meters[-1], 1, 30000)
                          or house_consumption(values['inverter_ac'], grid))
        return values

    def report_supply(self, now):
        """Note grid or backup operation; without a report the last one keeps its time and so becomes unknown."""
        if self.old:
            return
        status = self.status()
        told = SUPPLY.get(status)
        if told:
            self.supply = PowerSupplyReading(told, now)
        elif status in NO_ISLAND and self.supply is not None and self.supply.mode == 'grid':
            self.supply = replace(self.supply, sample=now)

    def read(self, keys, now):
        look, values = self.battery(), self._powers()
        values = {key: values.get(key) for key in keys}
        battery = dict(zip(BatteryDriver.measurement_keys, (look.soc, look.watts, look.watts)))
        for key, value in {**battery, **values}.items():
            if value is None:
                self.problem(key, {'grid': GRID, 'house_total': METERS}.get(key, INVERTER) if key in values
                             else BATTERY[0])
        return look, {key: Measurement(value, now if value is not None else None) for key, value in values.items()}


class IngeteamModbus(BatteryDriver):
    info = PluginInfo('ingeteam_modbus', 'INGECON SUN STORAGE 1Play / Modbus TCP', 'battery')
    configuration = connection_fields(1)+(
        PluginField('remote_control', 'Enable battery control', 'boolean', default=False),
        PluginField('web_user', 'User of the web interface with installer rights', 'text', required=False, default=''),
        PluginField('web_password', 'Password of that user (empty when editing: unchanged)', 'password',
                    required=False, default=''),
        PluginField('battery_charge_power', 'Highest charging power of the battery (W)', 'number', required=False),
        PluginField('battery_discharge_power', 'Highest discharging power of the battery (W)', 'number',
                    required=False),
    )
    ids = dict.fromkeys(('soc', 'charge_power', 'discharge_power', 'mode'), '')

    def __init__(self, ha, params):
        values = parameters(self.configuration, params)
        self.enabled = values['remote_control']
        for key in ('web_user', 'web_password'):
            values[key] = value = values[key] or ''
            usable = value.isprintable() and all(ord(letter) < 256 for letter in value)
            if not usable or self.enabled and not value or key == 'web_user' and ':' in value:
                raise PluginParameterError('Control needs a user of the web interface', key)
        self.connection = IngeteamConnection(values)
        self.connection.owner = self
        self.read_diagnostics = self.connection.diagnostics
        self._source_problems = self.connection.problems
        self.client = self.connection.client
        self.powers = ('solar', 'inverter_ac')+(('grid', 'house_total') if self.connection.grid else ())
        self.measurement_keys = BatteryDriver.measurement_keys+self.powers
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features = BatteryFeatures(self.enabled, self.enabled, self.enabled)
        # The device does not tell them: only the user knows from which power on there is nothing to limit.
        self.highest = []
        for key in ('battery_charge_power', 'battery_discharge_power'):
            if self.enabled and bounded(values[key], FLOW_W, 100000) is None:
                raise PluginParameterError('The highest powers of the battery are required', key)
            self.highest.append(values[key])
        # Settings in the device as acknowledged, or as read before the first command, and all it may still show.
        self.sent = {}
        self.ours = {address: set() for address in SETTINGS}
        # True: marked before a restart, so any value may be one of this plugin.
        self.inherited = False
        # When a setting was last written, and how often again because the device showed an earlier one.
        self.written_at = None
        self.repeats = 0
        # Whether the web interface has been compared with Modbus since the takeover or the start.
        self.compared = False
        # When the charging current was last written.
        self.current_at = 0
        # Until when discharging stays blocked because the battery has exceeded a power limit.
        self.blocked_until = 0
        self.noted = False
        self.peak_shaving = False
        # Since when the battery passes a limit, and whether that was sent once more for it.
        self.excess_since = None
        self.repeated = False

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return False

    def power_limits(self, states):
        return tuple(self.highest) if self.enabled else None

    def close(self):
        self.client.close()

    def _read(self, states, now):
        connection = self.connection
        connection.diagnostics['failure'] = None
        connection.problems.clear()
        connection.identity()
        connection.report_supply(now)
        try:
            look, measurements = connection.read(self.powers, now)
        except OSError as error:
            return supply_alone(self, error, connection.supply, now)
        self._watch(look)
        self._confirm(now)
        stamp = now if look.watts is not None else None
        charge, discharge = (None, None) if stamp is None else (max(0, look.watts), max(0, 0-look.watts))
        return BatteryReading(look.soc, charge, discharge, now if look.soc is not None else None, stamp, stamp,
                              measurements, power_supply=connection.supply)

    # Watching the effect

    def _limited(self, address):
        """The value of this plugin in the device; None while it is the user's own or unknown."""
        value = self.sent.get(address)
        return None if value == self.held_settings.get(SETTINGS[address]) else value

    def _watch(self, look):
        """Note since when the battery goes on charging or discharging beyond a limit of this plugin."""
        if None in (look.soc, look.watts):
            return  # That does not tell whether it does.
        beyond = False
        if self.limits_held:
            amps, lowest = self._limited(CURRENT), self._limited(LOWEST)
            beyond = (amps is not None and look.watts > (amps+1)*look.volts+MARGIN_W
                      # Down to that state of charge the battery goes on; peak shaving passes the block.
                      or lowest is not None and look.soc < lowest-1 and look.watts < -MARGIN_W
                      and not self.peak_shaving)
        if not beyond:
            self.excess_since, self.repeated = None, False
        elif self.excess_since is None:
            self.excess_since = monotonic()

    def _exceeded(self, seconds):
        return self.excess_since is not None and monotonic()-self.excess_since >= seconds

    # The settings of the user

    def _returned(self):
        """True when the last settings sent are the user's own."""
        return all(self.sent.get(address) == self.held_settings.get(name, -1) for address, name in SETTINGS.items())

    def _confirm(self, now):
        """Compare the settings of the device with those sent; clear the mark once it shows the own ones again.

        An earlier value of this plugin may be shown late, or the last one was acknowledged without effect: it is
        written again. Such a value must not be taken for the user's. A third value was set by somebody else.
        """
        clock = monotonic()
        # An unknown one is written by the next command.
        if not self.limits_held or len(self.sent) < len(SETTINGS):
            return
        settled = clock-self.written_at-SETTLE_S
        if settled <= 0:
            return
        sent = dict(self.sent)
        try:
            shown = self._shown(min(SETTINGS_MAX_AGE_S, settled))
            late = {address: sent[address] for address, word in shown.items() if word != sent[address]
                    and (self.inherited or word in self.ours[address]
                         or word == self.held_settings.get(SETTINGS[address]))}
            # A notice only ends with a confirmation.
            if not late or self.repeats >= REPEATS:
                self._note(late, now)
            if late:
                # After the return only the few times: a later change by the user must not be undone.
                if self.repeats < REPEATS or not self._returned() and clock-self.written_at >= LATE_S:
                    self.repeats = min(self.repeats+1, REPEATS)
                    self._write(late)
                return
        except OSError:
            # The measurements are complete; the settings are compared again with the next ones.
            self.connection.diagnostics['failure'] = None
            self.sent = sent
            # With control on, the next command reports it.
            if self._returned() and clock-self.written_at >= UNREAD_S:
                self._note(True, now)
            return
        if self._returned():
            for values in self.ours.values():
                values.clear()
            self.inherited = self.compared = False
            self.hold_limits(False)

    def _note(self, failing, now):
        """One notice while a setting stays unconfirmed; it ends when it is confirmed."""
        error = HardwareAPIError('The inverter does not show the settings sent',
                                 reason='settings_unconfirmed') if failing else None
        report_plugin_read(self, error=error, group='readback', context={'stage': 'readback'} if failing else {},
                           scope=getattr(self, 'diagnostic_scope', 'plugin/battery')+'/readback',
                           include_partial=False, failure_code='plugin_operation_failed', now=now, brief=False)

    def _shown(self, max_age):
        """The settings the device shows; an answer that cannot be true is none."""
        words = self.connection.levels(max_age)
        if any(words[address] not in values for address, values in RANGES.items()):
            self.connection.unread('battery_settings', MODE, MODE_COUNT)
        return words

    def _own_settings(self, max_age, release=False):
        """The settings of the user: the remembered ones, else those the device shows.

        A value that neither the user had before nor this plugin has set belongs to somebody else: it stays, and
        control ends if it replaces a limit.
        """
        own = self.connection.levels(max_age) if self.limits_held is False else {
            address: self.held_settings.get(name) for address, name in SETTINGS.items()}
        # Without a usable mark the device may show values of this plugin: they must not become the user's.
        if any(own[address] not in values for address, values in RANGES.items()) or own[LOWEST] > own[RESUME]:
            self.connection.fail('battery_settings', LOWEST, 'No usable settings of the user',
                                 'battery_settings_invalid')
        if self.limits_held is False:
            self.sent = dict(own)
            return own
        if not self.sent and not any(self.ours.values()):
            self.inherited = True
        foreign = {address: word for address, word in self._shown(max_age).items()
                   if self._foreign(address, word, own[address])}
        if foreign:
            limited = [address for address in foreign if self.sent.get(address, own[address]) != own[address]]
            if LOWEST in foreign and RESUME not in foreign:
                # The other level still is that of the block; the inverter wants a distance between the two.
                own[RESUME] = min(100, foreign[LOWEST]+own[RESUME]-own[LOWEST])
            own.update(foreign)
            self.sent.update(foreign)
            self.written_at = self.written_at or monotonic()  # From then on it is compared, also after a restart.
            self.hold_limits(True, {SETTINGS[address]: word for address, word in own.items()})
            if limited and not release:
                self.connection.fail('battery_settings', limited[0], 'Something else changes the settings',
                                     'forcible_foreign')
        return own

    def _foreign(self, address, word, own):
        """Whether a value shown by the device was set neither by the user before nor by this plugin."""
        if word in self.ours[address] or word in (own, self.sent.get(address)):
            return False
        # From before a restart it may have been any current up to the user's own, or the block.
        return not self.inherited or (word > own if address == CURRENT else word != max(own, BLOCKED[address]))

    def _write(self, words):
        """Write settings; without an acknowledgement they are unknown and written again by the next command."""
        before = {address: self.sent.pop(address, None) for address in words}
        self.written_at = monotonic()
        if CURRENT in words:
            self.current_at = self.written_at
        new = {address: word for address, word in words.items() if word not in self.ours[address]}
        for address, word in new.items():
            self.ours[address].add(word)
        delivered = True
        try:
            self.connection.write_settings(words)
        except WebError as error:
            delivered = error.delivered
            if not delivered:
                self.sent.update({address: word for address, word in before.items() if word is not None})
                for address, word in new.items():
                    self.ours[address].discard(word)
            raise
        finally:
            if delivered:
                for address, word in words.items():
                    self.written(SETTINGS[address], word)
        self.sent.update(words)

    # Commands

    def _look(self):
        """The battery in this control cycle."""
        look = self.connection.look
        if look is None or monotonic()-look.at >= SAMPLE_MAX_AGE_S:
            self.connection.status()
            look = self.connection.battery()
        if None in (look.soc, look.watts):
            self.connection.fail('battery', BATTERY[0], 'No state of the battery', 'telemetry_missing', BATTERY[1])
        if self.connection.fault:
            self.connection.fail('inverter_status', STATUS, 'The inverter reports a fault', 'storage_fault')
        return look

    def _check_series(self):
        self.connection.identity()
        if self.connection.old:
            self.connection.fail('identity', CLOCK, 'The series without M is only read', 'read_only_device')

    def _discharge_blocked(self, watts, look):
        """Whether to block discharging, of which ``watts`` are allowed."""
        clock = monotonic()
        if not FLOW_W <= watts < self.highest[1]-FLOW_W:
            self.blocked_until = 0
            return watts < FLOW_W
        if 0-look.watts > watts+MARGIN_W:
            self.blocked_until = clock+PARTIAL_S
            if not self.noted:
                # Easily overlooked: a maximum power below the highest one in the settings of the storage.
                self.noted = True
                _LOGGER.warning('ingeteam_modbus blocks_above_limit: discharging is blocked for %d min whenever the '
                                'battery exceeds the %d W allowed', PARTIAL_S//60, watts)
        return clock < self.blocked_until

    def _amps(self, watts, own, look):
        """The charging current for a power, never more than the user's own."""
        amps = min(own, max(SMALLEST_A, floor(watts/look.volts)))
        before = self.sent.get(CURRENT)
        if before is not None and before < amps and (
                amps-before < STEP_A or monotonic()-self.current_at < RAISE_S):
            return before
        return amps

    @plugin_operation('apply')
    def _apply(self, command, states):
        if command.mode == 'grid_charge':
            raise GridChargeUnavailable('Charging from the grid is not offered')
        self._check_series()
        look = self._look()
        blocked = self._discharge_blocked(
            0 if command.mode == 'block_discharge' else floor(command.discharge_w), look)
        limited = command.charge_w < self.highest[0]-FLOW_W
        repeat = self._exceeded(REPEAT_S) and not self.repeated
        # No write relies on settings of up to a minute ago: the user or another control may have changed them since.
        for max_age in SETTINGS_MAX_AGE_S, SAMPLE_MAX_AGE_S:
            self.peak_shaving = self.connection.check_mode(max_age)
            own = self._own_settings(max_age)
            words = dict(own)
            if limited:
                words[CURRENT] = self._amps(command.charge_w, own[CURRENT], look)
            if blocked:
                words.update({address: max(own[address], level) for address, level in BLOCKED.items()})
            words = {address: word for address, word in words.items()
                     if word != self.sent.get(address) or repeat and word != own[address]}
            if not words:
                break
        self._send(words, own)
        self.repeated = self.repeated or repeat
        if self._exceeded(EFFECT_S):
            self.connection.fail('battery_settings', BATTERY[0]+POWER, 'The battery passes the limit',
                                 'readback_mismatch')

    def _send(self, words, own):
        """Write what is new, both levels together, after the user's settings are remembered."""
        if not words:
            return
        if words.keys() & BLOCKED.keys():
            words = {address: words.get(address, self.sent.get(address)) for address in SETTINGS
                     if address in words or address in BLOCKED}
        self._compare_web()
        self.hold_limits(True, {SETTINGS[address]: word for address, word in own.items()})
        self.repeats = 0
        self._write(words)

    def _compare_web(self):
        if not self.compared:
            self.connection.check_web(self.connection.levels(SAMPLE_MAX_AGE_S))
            self.compared = True

    @plugin_operation('release')
    def _release(self, states):
        """Back to the user's settings; without a command of this plugin nothing is written."""
        if self.limits_held is False or self._returned():
            return
        self._check_series()
        own = self._own_settings(SAMPLE_MAX_AGE_S, release=True)
        # Not skipped because the device shows them already: it may show old values.
        words = {address: word for address, word in own.items() if self.sent.get(address) != word}
        if words:
            self._compare_web()
            self.repeats = 0
            self._write(words)


PLUGINS = (IngeteamModbus,)
