"""INGECON SUN STORAGE 1Play: measurements over Modbus TCP, control through the web interface of the inverter.

Addresses are those on the wire: 30001 or 40001 less than the number in the maker's document. Measurements follow
Ingeteam's register lists of the 1Play TL M and of the older 1Play TL without M, which use the same addresses for
different values. Settings, request and effect follow the register map the inverter serves itself and two projects
under Apache-2.0: https://github.com/solideus/Ingeteam-iss-homeassistant (web interface) and
https://github.com/scresp0/ingeteam-solar-manager (measurements at a plant).

Control (off by default, TL M only) leaves self-consumption to the inverter and only changes settings of its web
interface, with a user who has installer rights; Modbus only reads them back. A smallest state of charge of 95 %
keeps the battery from discharging, the largest charging current limits charging. The inverter keeps both until they
are changed (see ``_transport/kept_settings.py``). The effect of its discharging current has not been measured: while
the battery would exceed such a limit, discharging is blocked. Charging from the grid is not offered. In a group of
storages every inverter goes on regulating itself and is only limited while the group allots it nothing.
"""
from base64 import b64encode
from dataclasses import dataclass, replace
from http.client import HTTPException
import json
import logging
from math import floor, inf
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from zlib import crc32

from ._transport.kept_settings import KeptSettings
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, supply_alone
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, NoRedirect, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading,
    RequestDeadline, bounded, house_consumption, parameters, plugin_operation,
)
from ..sdk.issues import TRANSIENT_HTTP_STATUSES

_LOGGER = logging.getLogger(__name__)

# Ingeteam asks for at most ten registers in one request and at least a second between two.
PAUSE_S = 1
WEB_PORT = 80
# Socket inactivity and the whole exchange with the web interface; an answer is a few hundred bytes.
WEB_TIMEOUT_S, WEB_DEADLINE_S, MAX_ANSWER = 5, 10, 65536
# A refused user is not logged in again for this long: the inverter might lock one who fails again and again.
REFUSED_S = 300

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
# Operating mode and state of charge levels; schedules; options (bit 14 of the first: peak shaving) and schedules.
MODE, MODE_COUNT, SCHEDULES, OPTIONS = 122, 10, 100, 132
SELF_CONSUMPTION = 1
# Bits of the schedules that charge from the grid, discharge, or charge from PV at fixed times.
SCHEDULE_BITS, MORE_SCHEDULE_BITS, PEAK_SHAVING = 0x7C60, 0x0006, 1 << 14
# The inverter wants three to five points between the two.
BLOCKED = {LOWEST: 95, RESUME: 98}
# Nobody has measured what 0 A does.
SMALLEST_A = 1

# A command uses the measurements of the same control cycle; older ones are read again.
SAMPLE_MAX_AGE_S = 15
# The inverter may leave out its state for this long.
STATE_MAX_AGE_S = 120
# Powers up to FLOW_W count as none; the battery may exceed a limit by MARGIN_W before that counts.
FLOW_W, MARGIN_W = 100, 300
# These are stored settings. Less current is sent at once, more only from STEP_A on and after RAISE_S; discharging
# blocked for a power limit stays blocked for PARTIAL_S.
STEP_A, RAISE_S, PARTIAL_S = 2, 300, 1800

# Causes that do not pass on their own.
LASTING = frozenset({'access_denied', 'device_identity', 'rejected'})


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
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{WEB_PORT}/"
        self.unit, self.user = unit, user
        self.authorization = 'Basic '+b64encode(f'{user}:{password}'.encode('latin-1')).decode()
        # Made by the first request: it loads certificates, which must not hold up Home Assistant.
        self.opener = None
        self.deadline = RequestDeadline('eos-ingeteam-request')
        # When the user was last refused; new credentials come with a new object.
        self.refused_at = -inf

    def _ask(self, path, payload=None):
        if monotonic()-self.refused_at < REFUSED_S:
            raise WebError('The web interface has refused the user', 'access_denied')
        # The web pages send JSON with this content type.
        headers = {'Accept': 'application/json', 'Authorization': self.authorization,
                   'Content-Type': 'application/x-www-form-urlencoded'}
        request = Request(f'{self.url}{path}', None if payload is None else json.dumps(
            payload, separators=(',', ':')).encode(), headers)
        started = []

        def exchange():
            started.append(True)
            self.opener = self.opener or build_opener(ProxyHandler({}), NoRedirect())
            try:
                with self.opener.open(request, timeout=WEB_TIMEOUT_S) as response:
                    return response.status, response.read(MAX_ANSWER+1)
            except HTTPError as refusal:
                refusal.close()
                return refusal.code, b''
        try:
            status, raw = self.deadline.run(exchange, WEB_DEADLINE_S)
            if 200 <= status < 300:
                return json.loads(raw)
        except (OSError, HTTPException, ValueError) as error:
            # Without a connection, or behind a request that is still open, nothing was sent.
            raise WebError('No valid answer of the web interface',
                           'not_acknowledged' if isinstance(error, ValueError) else None,
                           bool(started) and not isinstance(error, URLError)) from None
        if status >= 500 or status in TRANSIENT_HTTP_STATUSES:
            raise WebError('The web interface has failed or is busy', 'connection_closed', status >= 500)
        if status in (401, 403):
            self.refused_at = monotonic()
        raise WebError('The web interface has refused a request',
                       {401: 'access_denied', 403: 'access_denied', 404: 'device_identity'}.get(status, 'rejected'))

    def _get(self, take, path, payload=None):
        """What ``take`` finds in an answer; nothing is sent that changes the inverter."""
        try:
            return take(self._ask(path, payload))
        except WebError as error:
            if error.reason in LASTING:
                raise
            raise WebReadError(str(error), error.reason) from error
        except (KeyError, TypeError):
            raise WebReadError('Unexpected answer of the web interface', 'invalid_response') from None

    def serial(self):
        """The serial number of the inverter's communication board, which the web interface runs on."""
        return self._get(lambda answer: str(answer['SerialNumber'] or '').strip(), 'system/info/device')

    def read(self, addresses):
        """The settings as the web pages show them; one that is missing is left out."""
        return self._get(lambda answer: {field['address']: field['value'] for block in answer['Data']
                                         for field in block['data']},
                         f'inverter/holding/read/{self.unit}',
                         [{'address': address, 'length': 1} for address in addresses])

    def write(self, words):
        """Change several settings in one request."""
        answer = self._ask(f'inverter/holding/write/{self.unit}', {
            'Values': [{'address': address, 'startbit': 0, 'value': word} for address, word in words.items()],
            'metadata': {'user': self.user, 'host': 'home-assistant'}})
        done, missing = [], list(words)
        try:
            for field in answer['result']:
                # Every register exactly once; where the answer does not name them their number has to do.
                missing.remove(field.get('address', missing[0]))
                done.append(field['success'])
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            missing = words
        if not missing and all(success is True for success in done):
            return
        if not missing and all(success is False for success in done):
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
    missing: bool = False  # It does not answer the inverter, or none is set up.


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
        self.number = None  # From the serial number, and when it was asked for.
        self.state = None  # The state of the inverter as last told, and when.
        # Grid or backup operation as last reported by the inverter; the series without M does not tell it.
        self.supply = PowerSupplyReading('unknown', None)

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

    def serial(self, since):
        """A number of its own for every inverter, read at ``since`` or later."""
        if self.number is None or self.number[1] < since:
            asked = monotonic()
            text = self._web('identity', (CLOCK,), lambda web: web.serial())
            if not text:
                self.unread('identity', CLOCK)
            known, self.number = self.number, (crc32(text.encode()), asked)
            if known is not None and known[0] != self.number[0]:
                # What the former inverter is and shows says nothing about its successor: the next command asks anew.
                self.identified = self.state = self.look = None
                self.unread('identity', CLOCK)
        return self.number[0]

    def check_series(self):
        self.identity()
        if self.old:
            self.fail('identity', CLOCK, 'The series without M is only read', 'read_only_device')

    # Settings

    def block(self, address, count, stage, since):
        """Holding registers that rarely change, asked again only when they were read before ``since``."""
        known = self.settings.get(address)
        if known is not None and known[1] >= since:
            return known[0]
        words = self.holdings(address, count, stage)
        # The operating mode and its levels are never all zero, the bits of the other blocks may be.
        if address == MODE and not any(words) or not all(
                word in BatterySettings.RANGES.get(register, (word,)) for register, word in enumerate(words, address)):
            self.unread(stage, address, count)
        self.settings[address] = words, monotonic()
        return words

    def levels(self, since):
        """The settings this plugin changes, as the inverter shows them."""
        levels = self.block(MODE, MODE_COUNT, 'battery_settings', since)
        return {CURRENT: self.block(CURRENT, 1, 'battery_settings', since)[0],
                LOWEST: levels[LOWEST-MODE], RESUME: levels[RESUME-MODE]}

    def check_mode(self, since):
        """Only self-consumption without a program of the user may be limited; returns whether peak shaving is on."""
        if self.block(MODE, MODE_COUNT, 'battery_settings', since)[0] != SELF_CONSUMPTION:
            self.settings.clear()  # Asked again as soon as the user has corrected it.
            self.fail('operating_mode', MODE, 'The inverter does not regulate self-consumption', 'storage_mode')
        schedules = self.block(SCHEDULES, 1, 'schedules', since)[0]
        options, more = self.block(OPTIONS, 2, 'schedules', since)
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
        asked = monotonic()
        words = self.inputs(UPTIME, STATUS+1-UPTIME, 'inverter_status')
        if not any(words):
            return None
        self.state = words[-1], asked
        return words[-1]

    def check_status(self):
        """Fail for a fault, an island, or an inverter that does not tell its state any more."""
        if self.state is None or monotonic()-self.state[1] >= SAMPLE_MAX_AGE_S:
            self.status()
        if self.state is None or monotonic()-self.state[1] >= STATE_MAX_AGE_S:
            self.unread('inverter_status', STATUS)
        if self.state[0] in FAULTS:
            self.fail('inverter_status', STATUS, 'The inverter reports a fault', 'storage_fault')
        if SUPPLY.get(self.state[0]) == 'backup':
            # Seen only now: the next reading pauses control.
            self.fail('inverter_status', STATUS, 'The inverter supplies an island', None, error=ModbusReadError)

    def battery(self):
        first, count, state = OLD_BATTERY if self.old else BATTERY
        words = self.inputs(first, count, 'battery')
        if not any(words):
            self.unread('battery', first, count)
        volts = bounded(words[VOLTAGE]/10, 10, 1000)
        soc, watts = bounded(words[LEVEL], 0, 100), bounded(0-s16(words[POWER]), -30000, 30000)
        missing = words[state] in NO_BATTERY
        if missing or volts is None:
            soc = watts = volts = None
        elif self.old and watts is not None:
            # The sign of this series is not documented, its state is.
            watts = {DISCHARGING: -abs(watts), **dict.fromkeys(CHARGING, abs(watts))}.get(
                words[state], None if abs(watts) > FLOW_W else 0)
        self.look = Look(monotonic(), soc, watts, volts, missing)
        return self.look

    def powers(self):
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
        """Grid or backup operation; without a report the last one keeps its time and so becomes unknown."""
        if self.old:
            return None
        status = self.status()
        told = SUPPLY.get(status)
        if told:
            self.supply = PowerSupplyReading(told, now)
        elif status in NO_ISLAND and self.supply.mode == 'grid':
            self.supply = replace(self.supply, sample=now)
        return self.supply

    def read(self, keys, now):
        look, values = self.battery(), self.powers()
        values = {key: values.get(key) for key in keys}
        battery = dict(zip(BatteryDriver.measurement_keys, (look.soc, look.watts, look.watts)))
        for key, value in {**battery, **values}.items():
            if value is None:
                self.problem(key, {'grid': GRID, 'house_total': METERS}.get(key, INVERTER) if key in values
                             else BATTERY[0])
        return look, {key: Measurement(value, now if value is not None else None) for key, value in values.items()}


class BatterySettings(KeptSettings):
    """Largest charging current in A, smallest state of charge and the one from which on it discharges again, in %."""
    SETTINGS = {CURRENT: 'max_charge_current', LOWEST: 'lowest_soc', RESUME: 'discharge_resume_soc'}
    RANGES = {CURRENT: range(1, 67), LOWEST: range(101), RESUME: range(101)}
    BLOCKS = {CURRENT: (SMALLEST_A,), **{address: (level,) for address, level in BLOCKED.items()}}
    GROUPS = (CURRENT,), (LOWEST, RESUME)
    STAGE = 'battery_settings'
    # With a second between two requests a look at all of them takes several.
    MAX_AGE_S = 300

    def read(self, since):
        return self.connection.levels(since)

    def write(self, words):
        delivered = True
        try:
            self.connection.write_settings(words)
        except WebError as error:
            delivered = error.delivered
            raise
        finally:
            if delivered:
                for address, word in words.items():
                    self.driver.written(self.SETTINGS[address], word)

    def refused(self, error):
        return not getattr(error, 'delivered', True)

    def possible(self, address, word, own):
        """Any current up to the user's own, or the block."""
        return word <= own[CURRENT] if address == CURRENT else word == max(own[address], BLOCKED[address])

    def valid(self, own):
        """A block that is there without anything remembered, e.g. at a new address, is not the user's own setting."""
        return own[LOWEST] <= own[RESUME] and not any(own[address] in words for address, words in self.BLOCKS.items())

    def _invalid(self, own):
        self.shown = None  # Asked again as soon as the user has corrected it.
        super()._invalid(own)

    def device(self, since):
        return self.connection.serial(since)

    def prove(self, since):
        self.connection.check_series()
        self.connection.check_web(self.read(since))

    def adopt(self, own, foreign, shown):
        result = super().adopt(own, foreign, shown)
        if LOWEST in foreign and RESUME not in foreign and own[RESUME] not in (
                shown[RESUME], self.settings[RESUME].sent):
            # The other level still is that of the block; the inverter wants a distance between the two.
            result[RESUME] = min(100, foreign[LOWEST]+own[RESUME]-own[LOWEST])
        return result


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
    measures_consumption = True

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
        self.limits = BatterySettings(self, self.connection)
        # Until when discharging stays blocked because the battery has exceeded a power limit.
        self.blocked_until = 0
        self.noted = False
        self.nothing = None  # Whether the house needed power when the last share in a group was nothing.
        self.peak_shaving = False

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

    def nameplate(self):
        """Whether the inverter measures the grid; size and powers of the battery it does not tell."""
        connection = self.connection
        try:
            connection.identity()
            powers = connection.powers()
            # Without a power at the grid, or with a house power that does not match, the meter is not claimed.
            matches = bool(powers.get('grid')) and None not in powers.values() and abs(
                powers['house_total']-powers['inverter_ac']-powers['grid']) <= MARGIN_W
            return BatteryNameplate(hybrid=True, grid_meter=True if matches else None)
        finally:
            self.client.close()

    def _read(self, states, now):
        try:
            return self._measured(now)
        finally:
            self.limits.confirm(now)

    def _measured(self, now):
        connection = self.connection
        connection.diagnostics['failure'] = None
        connection.problems.clear()
        connection.identity()
        # The series without M tells only its PV power.
        powers = ('solar',) if connection.old else self.powers
        self.measurement_keys = BatteryDriver.measurement_keys+powers
        supply = connection.report_supply(now)
        try:
            look, measurements = connection.read(powers, now)
        except OSError as error:
            return supply_alone(self, error, supply, now)
        self._watch(look)
        stamp = now if look.watts is not None else None
        charge, discharge = (None, None) if stamp is None else (max(0, look.watts), max(0, 0-look.watts))
        return BatteryReading(look.soc, charge, discharge, now if look.soc is not None else None, stamp, stamp,
                              measurements, power_supply=supply)

    def _watch(self, look):
        """Note whether the battery charges or discharges beyond a limit of this plugin."""
        amps, lowest = self.limits.limit(CURRENT), self.limits.limit(LOWEST)
        self.limits.watch(None if None in (look.soc, look.watts) else (
            amps is not None and look.watts > (amps+1)*look.volts+MARGIN_W
            # Down to that state of charge the battery goes on; peak shaving passes the block.
            or lowest is not None and look.soc < lowest-1 and look.watts < -MARGIN_W and not self.peak_shaving),
            look.watts)

    # Commands

    def _look(self):
        """The battery in this control cycle."""
        look = self.connection.look
        if look is None or monotonic()-look.at >= SAMPLE_MAX_AGE_S:
            look = self.connection.battery()
        if look.missing:
            self.connection.fail('battery', BATTERY[0], 'The inverter has no battery', 'storage_fault', BATTERY[1])
        if None in (look.soc, look.watts):
            self.connection.unread('battery', *BATTERY[:2])
        return look

    def _discharge_blocked(self, watts, flow):
        """Whether to block discharging, of which ``watts`` are allowed and ``flow`` are asked for."""
        clock = monotonic()
        if not FLOW_W <= watts < self.highest[1]-FLOW_W:
            self.blocked_until = 0
            return watts < FLOW_W
        if flow > watts+MARGIN_W:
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
        before = self.limits.settings[CURRENT]
        if before.sent is not None and before.sent < amps and (
                amps-before.sent < STEP_A or monotonic()-before.at < RAISE_S):
            return before.sent
        return amps

    def _share(self, charge, discharge, demand):
        """What the share of a group allows: charging, discharging and how much of that the house asks for, in W.

        The group cuts a share to the ``demand`` of the house, in one direction at most. That says whether the battery
        may go that way, not how far: only for discharging the part of the demand comes with it. None: nothing is said
        about this direction, and as the settings are stored, they stay.
        """
        most_in, most_out = self.highest
        if demand is None:
            # Not cut to it: a zero is one of the plan.
            return most_in if charge else 0, most_out if discharge else 0, 0
        if discharge:
            return None, max(discharge, FLOW_W), demand
        if charge:
            return most_in, None, 0
        return None if demand >= 0 else 0, None if demand <= 0 else 0, 0

    def _check(self, since):
        self.connection.check_series()
        self.peak_shaving = self.connection.check_mode(since)

    @plugin_operation('apply')
    def _apply(self, command, states):
        if command.mode == 'grid_charge':
            raise GridChargeUnavailable('Charging from the grid is not offered')
        charge, discharge = command.charge_w, 0 if command.mode == 'block_discharge' else floor(command.discharge_w)
        share = None
        if command.min_soc is not None:
            # Only a group tells it. Before the direction changes all storages get nothing; the share follows at once.
            demand, before = command.net_demand_w, self.nothing
            self.nothing = None if charge or discharge else (demand or 0) > 0
            if self.nothing not in (None, before):
                return
            share = self._share(charge, discharge, demand)

        def wanted(own):
            self.connection.check_status()
            look, words = self._look(), dict(own)
            most_in, most_out, flow = share or (charge, discharge, 0-look.watts)
            if most_in is None:
                words[CURRENT] = self.limits.limit(CURRENT) or own[CURRENT]
            elif most_in < self.highest[0]-FLOW_W:
                words[CURRENT] = self._amps(most_in, own[CURRENT], look)
            if (self.limits.limit(LOWEST) is not None if most_out is None else self._discharge_blocked(most_out, flow)):
                words.update({address: max(own[address], level) for address, level in BLOCKED.items()})
            return words
        self.limits.command(self._check, wanted)

    @plugin_operation('release')
    def _release(self, states):
        """Back to the user's settings; without a command of this plugin nothing is written."""
        self.limits.give_back()


PLUGINS = (IngeteamModbus,)
