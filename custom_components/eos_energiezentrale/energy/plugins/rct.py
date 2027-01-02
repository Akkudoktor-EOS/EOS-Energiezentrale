"""RCT Power Storage DC and AC over the maker's own protocol on TCP port 8899.

Objects, units and signs are those of the "RCT Power Serial Communication Protocol" V1.14 of the maker. How the
settings act follows reports of users and the MIT licensed projects https://github.com/evcc-io/evcc (meter/rct.go),
https://github.com/aruttkamp/ioBroker.rct and https://github.com/abbe79/rct-stream; no code of them is used.

Control (off by default) leaves the operating mode chosen by the user alone and only lowers the largest charging and
discharging current of the battery converter. The device does not say its greatest powers, so the user enters them.
Charging from the grid (off by default as well) needs the operating mode "External".

Known faults of the device: it swallows some of several commands, so each is read back and all are read once more at
the end of a release. Nothing expires in it: the last command stays when Home Assistant fails, until control returns
or the inverter restarts, because it keeps commands in RAM only. What the device had before is therefore remembered
across a restart, see ``KeptSettings``, and what is left of an own charge is ended first.
"""
from dataclasses import replace
import ipaddress
from math import ceil, floor, inf
from time import monotonic
from typing import NamedTuple
from zlib import crc32

from ._transport.group_share import allowed, with_room
from ._transport.kept_charge import ChargeSettings
from ._transport.kept_settings import LATE_S
from ._transport.modbus_device import supply_alone
from ._transport.modbus_tcp import checked_host
from ._transport.rct_tcp import FLOAT, S32, TEXT, U16, U32, U8, Kind, RctError, RctTCP
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, WriteDurability, bounded,
    house_consumption, parameters, plugin_operation,
)
from ..sdk.power_supply import MAX_AGE


class Item(NamedTuple):
    """An object of the device."""
    name: str
    identifier: int
    kind: Kind = FLOAT


SERIAL = Item('serial_number', 0x7924ABD9, TEXT)
BATTERIES = Item('battery_count', 0x663F1452, U8)
NETWORK = Item('network_mode', 0x0BA16A10, U8)
SOC, SOC_MAX = Item('battery_soc', 0x959930BF), Item('soc_max', 0x97997C93)  # 0 to 1
VOLTAGE = Item('battery_voltage', 0x65EED11B)
BATTERY = Item('battery_power', 0x400F015B)  # Positive while discharging.
PV = (Item('solar', 0xDB11855B), Item('solar', 0x0CB5D21B))
GRID = Item('grid', 0x91617C58)
# Consumption of the house minus what a generator at the S0 input delivers.
LOAD, EXTERNAL_POWER = Item('house_total', 0x1AC87AA0), Item('external_power', 0xE96F1844)
STATE = Item('inverter_state', 0x5F33284E, U8)
ISLAND = Item('grid_state', 0x3623D82A, U16)
# Largest currents the battery itself allows at the moment, for charging and discharging.
ALLOWED = (Item('charge_current_allowed', 0x1E5FCA70), Item('discharge_current_allowed', 0xDF0A735C))
BATTERY_STATUS = Item('battery_status', 0x0DE3D20D, S32)
# Bit fields of errors; 0 without one.
FAULTS = tuple(Item('fault', identifier, U32) for identifier in (0x37F9D5CA, 0x234B4736, 0x3B7FCD47, 0x7F813D73))

CHARGE_CURRENT = Item('max_charge_current', 0xB0FA4D23)
DISCHARGE_CURRENT = Item('max_discharge_current', 0xC642B9D6)
STRATEGY = Item('operating_mode', 0xF168B748, U8)
SETPOINT = Item('power_setpoint', 0xBD008E29)
GRID_POWER = Item('grid_charging', 0x36A9E9A6, U8)
LIMITS = (CHARGE_CURRENT, DISCHARGE_CURRENT)
# What a charge from the grid sets besides, in the order in which it is taken back.
OF_A_CHARGE = (SETPOINT, STRATEGY, GRID_POWER)
POWERS = ('battery_max_charge_w', 'battery_max_discharge_w')

# Smallest current that has been reported to work; nobody has tried 0 A.
SMALLEST_A, LARGEST_A = .5, 100
# A limit that small blocks the battery. It is not the user's if something else has set it beside a limit.
BLOCKED_MA = 1000
LARGEST_W = 20000
# All this plugin ever writes, with the lowest and highest value. Any other object is refused here: 0x8FC89B10 stores or
# deletes the parameters and starts tests of the battery, 0x9C8FE559 changes the answers for every client, nsm,
# grid_mon and frt belong to the protection of the grid. A lower limit of the state of charge above the present one made
# the device charge from the grid with full power, so that is never touched. The battery is never discharged by command.
WRITABLE = {CHARGE_CURRENT: (SMALLEST_A, LARGEST_A), DISCHARGE_CURRENT: (SMALLEST_A, LARGEST_A),
            SETPOINT: (-LARGEST_W, 0), STRATEGY: (0, 5), GRID_POWER: (0, 1)}
NAMES = {item.identifier: item.name for item in WRITABLE}
# Operating mode in which the battery follows the setpoint; as delivered it is 4, in which the device decides itself.
EXTERNAL = 2
# States of the inverter: runs on the battery without the grid; feeds in. Only then a charge from the grid has worked.
# With the grid it is in the latter or takes power from it.
OFF_GRID, FEED_IN = 11, 13
ON_GRID = (9, FEED_IN)
# Standby and waiting for enough power: the grid is as told before, because backup has a state and a flag of its own.
# But a report that has expired does not come back by that: control has paused, and only a new one ends it. The other
# states are checks and the way into another one; they tell nothing.
RESTING = (0, 2, 6)
# Battery states in which others command the device, too.
READY = (0, 1032, 2048)
DC, AC = '65', '64'  # Families in the serial number: with and without PV inputs.

# A reconnect is very likely the same device; it is identified again only after this time.
IDENTITY_RECHECK_S = 900
# Smaller changes of a limit or of the charging power are not worth a command.
STEP_W = 100
# What the device shows may be from before the last command until this time.
SETTLE_S = 360
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up and tried again after a pause; after this many in a row only a few
# times a day (LATE_S): an inverter in standby with an empty battery does not charge, but one that is awake later does.
START_S = 180
RETRY_S = 900
ATTEMPTS = 3
IDLE_W = 100
NEARLY_FULL = 5
# Every setpoint of a charge of this plugin lies this fraction of a watt above a whole one: that tells it from others
# after a restart.
MARK_W = .25
# Settings are compared as whole numbers: currents in mA, the setpoint in quarters of a watt.
SCALE = {CHARGE_CURRENT: 1000, DISCHARGE_CURRENT: 1000, SETPOINT: 4}
MARK = round(MARK_W * SCALE[SETPOINT])


class RctReadError(RctError, DeviceReadError):
    """No answer, or one without content. Nothing was sent; the next request may work again."""

    def __init__(self, message):
        super().__init__(message, reason='invalid_response')


def quarters(watts):
    """A setpoint as a whole number. One between two quarters of a watt never looks like one of this plugin."""
    number = floor(watts * 4)
    return number if number == watts * 4 or number % 4 != MARK else number + 1


class RctSettings(ChargeSettings):
    """What this plugin changes: the largest currents, and for a charge from the grid the mode "External"."""
    # The order in which they are written: the end of a charge and the block of the discharge come first.
    SETTINGS = {item: item.name for item in (*OF_A_CHARGE, DISCHARGE_CURRENT, CHARGE_CURRENT)}
    RANGES = {SETPOINT: range(-4 * 10**6, 4 * 10**6 + 1), STRATEGY: range(6), GRID_POWER: range(2),
              **dict.fromkeys(LIMITS, range(round(SMALLEST_A * 1000), LARGEST_A * 1000 + 1))}
    SWITCH, CHARGING, CHARGES, LIMIT = STRATEGY, EXTERNAL, OF_A_CHARGE, CHARGE_CURRENT
    POWERS = (SETPOINT, CHARGE_CURRENT)
    STAGE = 'battery_limits'
    SETTLE_S = SETTLE_S

    # The connection on which the settings were compared last, and the setpoint before a charge.
    opened = former = None

    def valid(self, own):
        # "External" is never the mode of the user: the battery would rest for good.
        return own[STRATEGY] != EXTERNAL

    def read(self, since):
        words = {item: self.connection.need(item) for item in self.SETTINGS}
        if not any(words.values()):
            # A busy device answers like that; no storage is set to two currents of 0 A.
            self.connection.unread(self.STAGE, CHARGE_CURRENT)
        mode, setpoint = words[STRATEGY], quarters(words[SETPOINT])
        self.look(mode == EXTERNAL)
        if not (self.driver.limits_held and self.known(SETPOINT, setpoint)):
            # Without that mode it has no effect, whoever has set it.
            if mode != EXTERNAL:
                self.former, setpoint = setpoint, 0
            elif setpoint == self.former:
                setpoint = 0  # Fallen back, no sign of another control.
        currents = {item: round(words[item] * SCALE[item]) for item in LIMITS}
        # A current this plugin cannot write counts as the nearest it can.
        return {STRATEGY: mode, SETPOINT: setpoint, GRID_POWER: int(words[GRID_POWER] == 1), **{
            item: min(max(current, self.RANGES[item][0]), self.RANGES[item][-1]) for item, current in currents.items()}}

    def glance(self):
        """What is kept of the settings is not enough once the device is driven otherwise."""
        if self.shown is not None:
            mode = self.connection.need(STRATEGY)
            if mode != self.shown[STRATEGY] or (
                    mode == EXTERNAL and quarters(self.connection.need(SETPOINT)) != self.shown[SETPOINT]):
                self.shown = None

    def put(self, words):
        (item, word), = words.items()
        self.shown = None
        self.connection.command(item, word / SCALE[item] if item in SCALE else word)
        if item == STRATEGY:
            # The device has shown it.
            self.look(word == EXTERNAL)

    def declined(self, error):
        return False  # It never refuses a command, and one it does not show may take effect later.

    def possible(self, item, word, own):
        if item in LIMITS:
            return word <= own[item]
        if item == SETPOINT:
            # At 0 the battery rests: that is what is left when the end of a charge was interrupted.
            return word == 0 or word % 4 == MARK
        return self.charge and word == (EXTERNAL if item == STRATEGY else 1)

    def device(self, since):
        self.connection.identify(since)
        self.check_access(since)
        return self.connection.device

    def blocked(self, shown):
        return next((item for item in LIMITS if shown[item] <= BLOCKED_MA), None)

    def adopt(self, own, foreign, shown):
        # Nor is a limit that blocks the battery one of the user.
        return super().adopt(own, {item: word for item, word in foreign.items()
                                   if item not in LIMITS or word > BLOCKED_MA}, shown)

    def check_access(self, since):
        """What another control has set is never written over, and what nobody can tell is left as it is."""
        shown = self._shown(since)
        self.taken = False
        if shown[STRATEGY] == EXTERNAL:
            # Without any mark a charge of this plugin is still told by its power.
            if shown[SETPOINT] % 4 == MARK if self.driver.limits_held is False else not self._usable():
                self._fail(STRATEGY, 'Unknown what was set before the charge', 'battery_limits_invalid')
            if not (self.charge and self.known(SETPOINT, shown[SETPOINT])):
                self.foreign()
                self._fail(STRATEGY, 'The battery is driven by another control', 'forcible_foreign')
        self.connection.check_network()

    def command(self, check, want, charging=False):
        def wanted(own):
            self._lost()
            return want(own)
        super().command(check, wanted, charging)

    def give_back(self):
        # The device swallows some of several commands: all are looked at once more, also those it has confirmed.
        for attempt in range(3):
            self._shown(self.lately() + self.MAX_AGE_S)
            lost = self._lost()
            if attempt and not lost:
                return
            if attempt < 2:
                super().give_back()
        self._fail(lost[0], 'The device does not keep its own settings', 'readback_mismatch')

    # Internal

    def _lost(self):
        """Settings that show an earlier value or the user's again, although each was shown once it was sent.

        They count as unknown from now on. A charge that ends is none of them.
        """
        own = self.own()
        lost = [item for item, setting in self.settings.items()
                if self.shown[item] != setting.sent and self.shown[item] in (own[item], *setting.maybe)
                and not (item == STRATEGY and setting.sent == EXTERNAL)]
        self.settings.update({item: replace(self.settings[item], sent=None) for item in lost})
        return lost

    def _compare(self, since, assume=False):
        if self.opened != self.connection.client.opened:
            # The inverter may have restarted and lost every command, see ``_lost``.
            self.opened, self.shown = self.connection.client.opened, None
        return super()._compare(since, assume)

    def _waits(self, item, word, clock):
        return False  # The device keeps commands in RAM only.


class RctPower(BatteryDriver):
    info = PluginInfo('rct', 'RCT Power Storage / local network', 'battery')
    configuration = (
        PluginField('host', 'Inverter host / IP', 'text'),
        PluginField('port', 'TCP port', 'number', default=8899),
        PluginField('grid_meter_enabled', 'Provide common grid meter', 'boolean', default=True),
        PluginField('remote_control', 'Enable battery control', 'boolean', default=False),
        PluginField('battery_max_charge_w', 'Highest charging power (W)', 'number', required=False),
        PluginField('battery_max_discharge_w', 'Highest discharging power (W)', 'number', required=False),
        PluginField('grid_charge_supported', 'Allow charging from the grid', 'boolean', default=False),
    )
    ids = dict.fromkeys(('soc', 'charge_power', 'discharge_power', 'mode'), '')
    write_durability = WriteDurability(
        maker='RCT Power', volatile=frozenset(NAMES.values()),
        source_url='https://aceflex.de/wp-content/uploads/2023/06/RCT-Power-Storage-DC-8-10_Manual.pdf')

    def __init__(self, ha, params):
        values = parameters(self.configuration, params)
        try:
            host = checked_host(values['host'])
        except ValueError as error:
            raise PluginParameterError('Invalid host', 'host') from error
        if values['port'] != int(values['port']) or not 1 <= values['port'] <= 65535:
            raise PluginParameterError('Invalid port', 'port')
        self.enabled = values['remote_control']
        for key in POWERS:
            if values[key] in (None, ''):
                if self.enabled:
                    raise PluginParameterError('Control needs the greatest powers of the battery', key)
            elif not 500 <= values[key] <= LARGEST_W:
                raise PluginParameterError('Invalid battery power', key)
        self.maximum = tuple(values[key] or None for key in POWERS)
        self.client = RctTCP(host, int(values['port']))
        self.client.on_write = lambda identifier, value: self.written(NAMES[identifier], value)
        self.read_diagnostics = {'failure': None}
        self._source_problems = {}
        # The device measures the house itself, with what a generator at the S0 input delivers.
        self.grid = self.provides_site_consumption = values['grid_meter_enabled']
        self.measurement_keys = BatteryDriver.measurement_keys + ('solar', 'inverter_ac') + (
            ('grid', 'house_total') if self.grid else ())
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features = BatteryFeatures(self.enabled, self.enabled, self.enabled)
        self.grid_charge = self.enabled and values['grid_charge_supported']
        # Family of the device and a fingerprint of its serial number, and when that was read last; the connection the
        # device was checked on and when.
        self.family = self.device = self.identified_on = self.identified_at = None
        self.numbered_at = -inf
        # Whether it belongs to a network of devices; None until it has told that.
        self.grouped = None
        self.limits = RctSettings(self, self)
        # Whether the house has the grid, as the device told it last, and when; what it has told when asked last.
        self.told = self.supply = self.report = None
        # Error fields the device has set.
        self.faults = set()
        # Last battery power, state of charge, voltage and inverter state.
        self.watts = self.soc = self.voltage = self.state = None
        # Since when a charge has no effect; attempts without one, and when the next is allowed.
        self.idle_since = None
        self.failures = 0
        self.retry_at = None

    @property
    def device_key(self):
        host = self.client.host.lower()
        try:
            host = ipaddress.ip_address(host).compressed
        except ValueError:
            pass
        return f'rct:{host}:{self.client.port}'

    def close(self):
        self.client.close()

    # Requests, and what ``KeptSettings`` needs of a connection

    @property
    def diagnostics(self):
        return self.read_diagnostics

    def _request(self, item, action):
        self._operation_context = context = {'stage': item.name, 'address': item.identifier}
        try:
            return action()
        except OSError as error:
            # Raised again after other requests, it still names its own.
            error._plugin_failure_context = context
            self.read_diagnostics['failure'] = {**context, 'type': type(error).__name__,
                                                'reason': getattr(error, 'reason', None)}
            raise

    def _ask(self, item):
        """The value of an object, None when the device does not answer."""
        return self._request(item, lambda: self.client.read(item.identifier, item.kind))

    def _sure(self, item):
        """The value of an object; a zero only counts when the device answers it twice, and no answer is no zero."""
        value = self._ask(item)
        return self._ask(item) if value == 0 else value

    def need(self, item):
        value = self._sure(item)
        if value is None:
            self.unread(item.name, item)
        return value

    def unread(self, stage, item):
        def refuse():
            raise RctReadError(f'No answer for {item.name}')
        self._request(item, refuse)

    def fail(self, stage, item, message, reason):
        def refuse():
            raise RctError(message, reason=reason)
        self._request(item, refuse)

    def command(self, item, value):
        """Write one object that may be written, until the device shows the value."""
        low, high = WRITABLE.get(item, (1, 0))
        if not low <= value <= high:
            raise ValueError(f'{item.name} must not be set to this value')
        self._request(item, lambda: self.client.write(item.identifier, item.kind, value))

    def identify(self, since=-inf):
        """Check once per connection that this is a storage of its own with one battery.

        Its serial number is read again if that was last done before ``since``.
        """
        known = self.identified_at is not None and (self.identified_on == self.client.opened
                                                    or monotonic() - self.identified_at < IDENTITY_RECHECK_S)
        if known and self.numbered_at >= since:
            return
        serial = self.need(SERIAL)
        device, self.numbered_at = crc32(serial.encode()), monotonic()
        if known and device == self.device:
            return
        self.identified_at = None
        family = serial[2:4]
        if family not in (DC, AC):
            self.fail('identity', SERIAL, 'Expected an RCT Power Storage', 'device_identity')
        batteries = self.need(BATTERIES)
        if not batteries and device == self.device:
            # It had one: only the connection to it is lost.
            self.unread('identity', BATTERIES)
        if batteries != 1:
            self.fail('identity', BATTERIES, 'Expected exactly one battery', 'device_identity')
        if device != self.device:
            # What another one has told about a network is not about this one.
            self.device, self.grouped = device, None
        self._ask_network()
        self.family, self.identified_on, self.identified_at = family, self.client.opened, monotonic()

    def _ask_network(self):
        # No answer does not take back what the device has told.
        network = self._sure(NETWORK)
        self.grouped = self.grouped if network is None else network != 0
        if self.grouped:
            # Answers of the other devices could arrive on the same connection.
            self.fail('identity', NETWORK, 'Expected a device that is not part of a network', 'device_identity')

    def check_network(self):
        if self.grouped is None:
            self._ask_network()
        if self.grouped is None:
            self.unread('identity', NETWORK)

    # Reading

    def _read(self, states, now):
        self.read_diagnostics['failure'] = None
        self._source_problems.clear()
        try:
            self.identify()
            # First of all: backup must arrive even if a measurement fails after that.
            told = self._ask_grid()
            if told == 'as before':
                fresh = self.supply is not None and (now - self.supply.sample).total_seconds() < MAX_AGE
                told = self.supply.mode if fresh else None
            if told is not None:
                self.supply = PowerSupplyReading(told, now)
            return self._measure(now)
        except OSError as error:
            self.limits.confirm(now)
            return supply_alone(self, error, self.supply, now)

    def _measure(self, now):
        soc, watts = self._ask_battery()
        # A Power Storage AC has no PV inputs.
        solar = 0 if self.family == AC else self._sum(*(self._power(item) for item in PV))
        grid, load, external = (self._power(item) for item in (GRID, LOAD, EXTERNAL_POWER))
        # Balance at the grid connection; the maker does not say the sign of the AC power itself.
        values = {'solar': solar, 'inverter_ac': None if load is None or grid is None else load - grid}
        if self.grid:
            values.update(grid=grid, house_total=house_consumption(load, external))
        for key, value in {**values, 'battery_soc': soc, 'battery_charge': watts, 'battery_discharge': watts}.items():
            if value is None:
                self._source_problems[key] = {'reason': 'not_reported', 'max_age_s': 120, 'stage': key}
        self._watch()
        self.limits.confirm(now)
        stamp = now if watts is not None else None
        return BatteryReading(
            soc, None if watts is None else max(0, watts), None if watts is None else max(0, -watts),
            now if soc is not None else None, stamp, stamp,
            {key: Measurement(value, now if value is not None else None) for key, value in values.items()},
            power_supply=self.supply)

    def _ask_battery(self):
        """Measure state of charge (%) and power of the battery (W, charging positive)."""
        soc = self.need(SOC)
        self.voltage = bounded(self._ask(VOLTAGE), 40, 1000)
        if soc == 0 and self.voltage is None:
            self.unread('telemetry', SOC)
        watts = self._power(BATTERY)
        self.soc, self.watts = bounded(soc * 100, 0, 100), None if watts is None else -watts
        return self.soc, self.watts

    def _power(self, item):
        return bounded(self._ask(item), -100000, 100000)

    @staticmethod
    def _sum(*values):
        return None if None in values else sum(values)

    def _ask_grid(self):
        """Ask the state of the inverter; returns 'grid', 'backup', 'as before' or None for nothing.

        Without an answer, during a check and on the way into another state the last report only grows old.
        """
        self.report, self.state = None, self._ask(STATE)
        # That is enough: the connection may break before the next answer.
        island = None if self.state == OFF_GRID else self._ask(ISLAND)
        if self.state == OFF_GRID or (island or 0) & 1:
            self.report = self.told = 'backup'
        elif island is None or self.state not in (*ON_GRID, *RESTING):
            pass
        elif self.state in RESTING:
            self.report = 'as before'
        else:
            self.report = self.told = 'grid'
        return self.report

    def nameplate(self):
        """What kind of storage it is; it does not say its usable size nor its greatest powers."""
        try:
            self.identify()
            # Without a sensor at the house connection there is no consumption of the house either.
            metered = self.grid and bool(self._power(GRID)) and bool(self._power(LOAD))
            return BatteryNameplate(hybrid=self.family == DC, grid_meter=metered or None)
        finally:
            self.client.close()

    def power_limits(self, states):
        return None if None in self.maximum else self.maximum

    # What the battery does

    @property
    def charging(self):
        """Power of the charge from the grid as the device has confirmed it (W); None without one."""
        sent = self.limits.settings[SETPOINT].sent if self.limits.on else None
        return (MARK - sent) // 4 if sent else None

    def _watch(self):
        """Note since when the battery power does not follow the command."""
        limits, charging, watts = self.limits, self.charging, self.watts
        if watts is None or (charging if limits.on else self.voltage) is None:
            # Nothing is known, neither good nor bad.
            return
        excess = idle = False
        if limits.on:
            excess, idle = watts > charging + EFFECT_MARGIN_W, watts < min(IDLE_W, charging / 2)
            if not (excess or idle) and watts >= charging - EFFECT_MARGIN_W:
                self.failures = 0
        elif not limits.returned():
            excess = any(limit is not None and power > limit * self.voltage / 1000 + EFFECT_MARGIN_W
                         for limit, power in ((limits.limit(CHARGE_CURRENT), watts),
                                              (limits.limit(DISCHARGE_CURRENT), -watts)))
        limits.watch(excess, watts)
        self.idle_since = (self.idle_since or monotonic()) if idle else None

    # Before writing

    def _check(self, since, sending):
        """The one check before a command: nobody else drives the battery, and the house has the grid.

        Before something is sent, the measurements are fresh and complete and the device reports no error.
        """
        self.identify()
        if sending:
            self._ask_grid()
        self._check_supply()
        self.limits.glance()
        self.limits.check_access(since)
        if not sending:
            return
        if None in (*self._ask_battery(), self.voltage):
            self.unread('telemetry', BATTERY)
        for field in FAULTS:
            bits = self._sure(field)
            if bits is not None:
                (self.faults.add if bits else self.faults.discard)(field)
        if self.faults:
            self.fail('fault', FAULTS[0], 'The device reports an error', 'storage_fault')

    def _check_supply(self):
        # Control pauses by itself as soon as it reads that.
        if self.told == 'backup':
            raise DeviceReadError('The house runs on backup power')

    def _check_charge(self, since, sending):
        """Never started or raised by a state from before, nor without the word of the device that it has the grid."""
        self._check(since, sending)
        if not sending:
            return
        if self.limits.on and self.state is None:
            self.unread('telemetry', STATE)
        if self.state != FEED_IN or not self.limits.on and (
                self.report != 'grid' or self.need(BATTERY_STATUS) not in READY):
            raise GridChargeUnavailable('The battery is not ready for a charge from the grid')
        if self.report != 'grid':
            self.unread('telemetry', ISLAND)
        # 0 A for both is no reading.
        if not self.limits.on and self._sure(ALLOWED[0]) == 0 and self._ask(ALLOWED[1]):
            raise GridChargeUnavailable('The battery takes nothing at the moment, e.g. in the cold')

    def _voltage(self):
        voltage = self.voltage or bounded(self.need(VOLTAGE), 40, 1000)
        if voltage is None:
            self.unread('telemetry', VOLTAGE)
        return voltage

    def greatest(self, item):
        """The current (mA) for the greatest power the user has entered."""
        return min(LARGEST_A * 1000, ceil(self.maximum[LIMITS.index(item)] / self._voltage() * 10) * 100)

    # Charging from the grid

    @property
    def grid_charge_available(self):
        return (self.grid_charge and (self.retry_at is None or monotonic() >= self.retry_at)
                and (self.limits.on or self.state in (None, FEED_IN)))

    def _check_grid_charge(self):
        if not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')

    def _charge(self, watts):
        """Charge the battery with ``watts``, from PV first and the rest from the grid."""
        limits = self.limits

        def wanted(own):
            # With what was just read: the user may have ended the charge.
            if limits.on and limits.over:
                raise GridChargeUnavailable('The charge was ended at the device')
            # The limit of the user counts as well; its power wanders with the voltage.
            most, sent = own[CHARGE_CURRENT] * self._voltage() / 1000, limits.settings[SETPOINT].sent
            power = min(watts, floor(most))
            if sent:
                now = (MARK - sent) // 4
                # Less at once: the import limit may be what asks for it.
                if 0 <= power - now < STEP_W or power < watts and abs(now - most) < STEP_W:
                    power = now
            words = {SETPOINT: MARK - 4 * power, GRID_POWER: 1, CHARGE_CURRENT: own[CHARGE_CURRENT]}
            # The mode comes last: with it the power takes effect, which the device shows by then.
            ready = limits.on or all(limits.settings[item].sent == word for item, word in words.items())
            return {**words, **({STRATEGY: EXTERNAL} if ready else {})}
        self._judge_charge()
        try:
            for _ in range(1 if limits.on else 2):
                limits.command(self._check_charge, wanted, charging=True)
        except GridChargeUnavailable as error:
            if limits.charge:
                self._give_up_charging(str(error))
            raise
        except RctError as error:
            if error.reason == 'readback_mismatch':
                self._give_up_charging('The device does not take the charging command')
            raise

    def _judge_charge(self):
        """End a charge that the battery does not follow or that the inverter has left the state for."""
        if self.limits.on and self.state not in (None, FEED_IN):
            self._give_up_charging('The battery is not ready for a charge from the grid')
        if self.idle_since is None or monotonic() - self.idle_since < START_S:
            return
        # A nearly full battery takes little power, but it does not discharge.
        highest = (bounded(self._ask(SOC_MAX), 0, 1) or 1) * 100
        if self.soc is None or self.soc < highest - NEARLY_FULL or (self.watts or 0) < -IDLE_W:
            self._give_up_charging('The battery does not follow the charging command')
        self.idle_since = None

    def _give_up_charging(self, message):
        """Control holds the charge instead until the next attempt."""
        self.failures += 1
        self.retry_at = monotonic() + (LATE_S if self.failures >= ATTEMPTS else RETRY_S)
        self.idle_since = None
        self.limits.watch(False)
        self.limits.end()
        raise GridChargeUnavailable(message)

    # Commands

    @plugin_operation('apply')
    def _apply(self, command, states):
        limits = self.limits
        self.identify()
        if self.told == 'backup':
            self._give_back()
        self._check_supply()
        charge, discharge, shared = allowed(command)
        if shared:
            before = limits.limit(CHARGE_CURRENT)
            charge = with_room(charge, before and before * self._voltage() / 1000)
        watts = {CHARGE_CURRENT: floor(min(self.maximum[0], charge)),
                 DISCHARGE_CURRENT: floor(min(self.maximum[1], discharge))}
        if command.mode == 'grid_charge':
            if not self.grid_charge_available:
                # The cause comes first, e.g. another control.
                self._check(limits.lately(), False)
                self._check_grid_charge()
            if watts[CHARGE_CURRENT] >= STEP_W:
                return self._charge(watts[CHARGE_CURRENT])
        if limits.on:
            limits.watch(False)

        def wanted(own):
            words = {item: own[item] for item in LIMITS}
            for item, most in zip(LIMITS, self.maximum):
                if watts[item] >= most:
                    continue
                voltage, smallest = self._voltage(), limits.RANGES[item][0]
                current = min(own[item], max(smallest, floor(watts[item] / voltage * 10) * 100))
                before = limits.settings[item].sent
                small = (before is not None and current not in (smallest, own[item])
                         and abs(current - before) * voltage / 1000 < STEP_W)
                words[item] = before if small else current
            return words
        limits.command(self._check, wanted)

    @plugin_operation('release')
    def _release(self, states):
        """Back to the settings of the user; without a command of this plugin nothing is written."""
        self._give_back()

    def _give_back(self):
        limits = self.limits
        if limits.returned():
            return
        self.identify()
        self.idle_since = None
        limits.watch(False)
        if self.limits_held is None and None not in self.maximum:
            # The marks cannot be read. Limits as large as the user has entered need no release; others may be the
            # user's own.
            shown = limits.read(inf)
            if shown[STRATEGY] != EXTERNAL and all(shown[item] >= self.greatest(item) for item in LIMITS):
                return self.hold_limits(False)
        limits.give_back()


PLUGINS = (RctPower,)
