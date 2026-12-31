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
across a restart, and what is left of an own charge is ended first.
"""
import ipaddress
from math import ceil, floor
from time import monotonic
from typing import NamedTuple

from ._transport.command_record import CommandRecord
from ._transport.modbus_tcp import checked_host
from ._transport.rct_tcp import FLOAT, S32, TEXT, U16, U32, U8, Kind, RctError, RctTCP
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, WriteDurability,
    bounded, house_consumption, parameters, plugin_operation, report_plugin_read,
)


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
CHARGING = (SETPOINT, STRATEGY, GRID_POWER)
ORDER = (*CHARGING, *LIMITS)
POWERS = ('battery_max_charge_w', 'battery_max_discharge_w')

# Smallest current that has been reported to work; nobody has tried 0 A.
SMALLEST_A, LARGEST_A = .5, 100
# A limit that small was left by another control: the greatest power is given back then.
BLOCKED_A = 1
LARGEST_W = 20000
# All this plugin ever writes, with the lowest and highest value. Any other object is refused here: 0x8FC89B10 stores or
# deletes the parameters and starts tests of the battery, 0x9C8FE559 changes the answers for every client, nsm,
# grid_mon and frt belong to the protection of the grid. A lower limit of the state of charge above the present one made
# the device charge from the grid with full power, so that is never touched. The battery is never discharged by command.
WRITABLE = {CHARGE_CURRENT: (SMALLEST_A, LARGEST_A), DISCHARGE_CURRENT: (SMALLEST_A, LARGEST_A),
            SETPOINT: (-LARGEST_W, 0), STRATEGY: (0, 5), GRID_POWER: (0, 1)}
NAMES = {item.identifier: item.name for item in WRITABLE}
# Operating modes: the battery follows the setpoint; the device decides itself, as delivered.
EXTERNAL, INTERNAL = 2, 4
# States of the inverter: runs on the battery without the grid; feeds in. Only then a charge from the grid has worked.
# With the grid it is in the latter or takes power from it; the others, e.g. standby and checks, do not tell.
OFF_GRID, FEED_IN = 11, 13
ON_GRID = (9, FEED_IN)
# Battery states in which others command the device, too.
READY = (0, 1032, 2048)
DC, AC = '65', '64'  # Families in the serial number: with and without PV inputs.

# A reconnect is very likely the same device; it is identified again only after this time.
IDENTITY_RECHECK_S = 900
# Smaller changes of a limit or of the charging power are not worth a command.
STEP_W = 100
# What the device shows may be from before the last command until this time.
SETTLE_S = 360
# The settings cannot be read back for this long: that is reported.
UNREAD_S = 1800
# A raise the device swallowed is tried again after this time if the limit in effect does not hold back the battery,
# otherwise with the next command, and after each further failure this much later.
SWALLOWED_S = 60
SWALLOWED_STEP_S = 10
# Beyond a limit for longer, the limits are sent once more, then reported.
REPEAT_S, EFFECT_S = 60, 150
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up, tried again after a pause, but only this often in a row.
START_S = 180
RETRY_S = 900
ATTEMPTS = 3
IDLE_W = 100
NEARLY_FULL = 5


def unconfirmed(error):
    """The device answers, but does not show the value it was sent."""
    return error.reason == 'readback_mismatch'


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
        self.grid = values['grid_meter_enabled']
        self.measurement_keys = BatteryDriver.measurement_keys + ('solar', 'inverter_ac') + (
            ('grid', 'house_total') if self.grid else ())
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features = BatteryFeatures(self.enabled, self.enabled, self.enabled)
        self.grid_charge = self.enabled and values['grid_charge_supported']
        # Family of the device; the connection it was checked on and when.
        self.family = self.identified_on = self.identified_at = None
        # Whether it belongs to a network of devices; None until it has told that.
        self.grouped = None
        # What was sent, what of it the device has confirmed and still shows, and since when; the connection it was
        # sent on, and from when on it is compared with what the device shows.
        self.record = CommandRecord(SETTLE_S, lambda: monotonic(), lambda item, value: item.kind.pack(value))
        self.sent_on = None
        self.compare_at = None
        # Until when a limit the device did not raise is left alone, from which current on, and how often it failed.
        self.postponed = {}
        # The own settings are written, and the mark stays until the device has shown them for long enough.
        self.released = False
        # Whether the house has the grid, as the device told it last.
        self.supply = None
        # On which connection the limits were looked at, and whether one of them blocks the battery.
        self.looked = None
        # Power of a charge from the grid in effect.
        self.charging = None
        # Error fields the device has set, and whether it was asked for them since the present command began.
        self.faults, self.asked = set(), False
        # Last battery power, state of charge, voltage and inverter state.
        self.watts = self.soc = self.voltage = self.state = None
        # Since when the battery power does not follow the command, and whether the limits were sent once more
        # for that; attempts to charge without effect.
        self.deviation = None
        self.repeated = False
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

    # Requests

    def _request(self, item, action):
        self._operation_context = context = {'stage': item.name, 'address': item.identifier}
        try:
            return action()
        except OSError as error:
            self.read_diagnostics['failure'] = {**context, 'type': type(error).__name__,
                                                'reason': getattr(error, 'reason', None)}
            raise

    def _ask(self, item):
        """The value of an object, None when the device does not answer."""
        return self._request(item, lambda: self.client.read(item.identifier, item.kind))

    def _need(self, item):
        """The value of an object; a zero only counts when the device answers it twice."""
        value = self._ask(item)
        if value == 0:
            value = self._ask(item)
        if value is None:
            raise DeviceReadError(f'No answer for {item.name}')
        return value

    def _fail(self, item, message, reason):
        def refuse():
            raise RctError(message, reason=reason)
        self._request(item, refuse)

    def _command(self, item, value):
        """Write one object that may be written, until the device shows the value."""
        low, high = WRITABLE.get(item, (1, 0))
        if not low <= value <= high:
            raise ValueError(f'{item.name} must not be set to this value')
        self._request(item, lambda: self.client.write(item.identifier, item.kind, value))

    def _identify(self):
        """Check once per connection that this is a storage of its own with one battery."""
        if self.identified_at is not None and (self.identified_on == self.client.opened
                                               or monotonic() - self.identified_at < IDENTITY_RECHECK_S):
            return
        self.identified_at = None
        family = self._need(SERIAL)[2:4]
        if family not in (DC, AC):
            self._fail(SERIAL, 'Expected an RCT Power Storage', 'device_identity')
        if self._need(BATTERIES) != 1:
            self._fail(BATTERIES, 'Expected exactly one battery', 'device_identity')
        # A single zero may be an empty answer, and none at all does not take back what the device has told.
        network = self._ask(NETWORK) or self._ask(NETWORK)
        self.grouped = self.grouped if network is None else network != 0
        if self.grouped:
            # Answers of the other devices could arrive on the same connection.
            self._fail(NETWORK, 'Expected a device that is not part of a network', 'device_identity')
        self.family, self.identified_on, self.identified_at = family, self.client.opened, monotonic()

    # Reading

    def _read(self, states, now):
        self.read_diagnostics['failure'] = None
        self._source_problems.clear()
        self._identify()
        soc = self._need(SOC)
        self.voltage = bounded(self._ask(VOLTAGE), 40, 1000)
        if soc == 0 and self.voltage is None:
            raise DeviceReadError('Empty measurements')
        soc = bounded(soc * 100, 0, 100)
        watts = self._power(BATTERY)
        watts = None if watts is None else -watts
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
        self.state = self._ask(STATE)
        self.watts, self.soc = watts, soc
        self._watch()
        self._compare(now)
        stamp = now if watts is not None else None
        return BatteryReading(
            soc, None if watts is None else max(0, watts), None if watts is None else max(0, -watts),
            now if soc is not None else None, stamp, stamp,
            {key: Measurement(value, now if value is not None else None) for key, value in values.items()},
            power_supply=self._power_supply(now))

    def _power(self, item):
        return bounded(self._ask(item), -100000, 100000)

    @staticmethod
    def _sum(*values):
        return None if None in values else sum(values)

    def _power_supply(self, now):
        """Whether the house has the grid, as the device told it last.

        That goes on while a state tells nothing about the grid, e.g. standby: without it control would pause. Without
        an answer it only grows old.
        """
        island = self._ask(ISLAND)
        mode = self.supply and self.supply.mode
        if self.state == OFF_GRID or (island or 0) & 1:
            mode = 'backup'
        elif island is None or self.state is None:
            return self.supply
        elif self.state in ON_GRID:
            mode = 'grid'
        self.supply = mode and PowerSupplyReading(mode, now)
        return self.supply

    def nameplate(self):
        """What kind of storage it is; it does not say its usable size nor its greatest powers."""
        try:
            self._identify()
            # Without a sensor at the house connection there is no consumption of the house either.
            metered = bool(self._power(GRID)) and bool(self._power(LOAD))
            return BatteryNameplate(hybrid=self.family == DC, grid_meter=metered or None)
        finally:
            self.client.close()

    def power_limits(self, states):
        return None if None in self.maximum else self.maximum

    # What the battery does

    def _watch(self):
        """Note since when the battery power does not follow the command."""
        kind, watts = None, self.watts
        if watts is None or self.charging is None and self.voltage is None:
            # Nothing is known, neither good nor bad.
            return
        if self.charging is not None:
            if watts > self.charging + EFFECT_MARGIN_W:
                kind = 'excess'
            elif watts < IDLE_W:
                kind = 'idle'
            elif watts >= self.charging - EFFECT_MARGIN_W:
                self.failures = 0
        elif not self.released:
            charge, discharge = (self.record.sent.get(item, LARGEST_A) * self.voltage for item in LIMITS)
            if not -discharge - EFFECT_MARGIN_W <= watts <= charge + EFFECT_MARGIN_W:
                kind = 'excess'
        if kind is None:
            self.deviation, self.repeated = None, False
        elif self.deviation is None or self.deviation[0] != kind:
            self.deviation = (kind, monotonic())

    def _deviates(self, kind, seconds):
        """True when the battery power has not followed the command for this long."""
        return (self.deviation is not None and self.deviation[0] == kind
                and monotonic() - self.deviation[1] >= seconds)

    # Writing

    def _put(self, item, value):
        """Write one setting unless the device has confirmed this value already."""
        if self.compare_at is None and self.record.sent.get(item) != value:
            self.compare_at = monotonic() + SETTLE_S
        self.record.put(item, value, self._command)

    def _check_faults(self, item, value):
        """No new command while the device reports an error; asked once, and only if the command changes something."""
        if self.asked or self.record.sent.get(item) == value:
            return
        for field in FAULTS:
            bits = self._ask(field) or self._ask(field)
            if bits is not None:
                (self.faults.add if bits else self.faults.discard)(field)
        if self.faults:
            self._fail(FAULTS[0], 'The device reports an error', 'storage_fault')
        self.asked = True

    def _restore(self, values, again=False):
        """Write every setting even if one fails, then look at all of them once more."""
        failure = None
        for item, value in values.items():
            if again:
                self.record.sent.pop(item, None)
            try:
                self._put(item, value)
            except RctError as error:
                if not unconfirmed(error):
                    raise
                failure = error
        if failure is not None:
            raise failure
        for item, value in values.items():
            if not self._request(item, lambda: self.client.shows(item.identifier, item.kind, value)):
                self.record.sent.pop(item)
                self._fail(item, 'The device does not keep its own settings', 'readback_mismatch')

    def _compare(self, now):
        """Look whether the device still has what it confirmed; an earlier value of this plugin is replaced again.

        Right after a command it may show a value from before, which confirms nothing. Any value that is not from
        this plugin was set by the user or another control. After a release the mark ends here.
        """
        due, record = self.compare_at, self.record
        if due is None or monotonic() < due:
            return
        try:
            drives = self._drives(self._need(STRATEGY)) if self.released else None
            if drives == 'other' and self._own_charge:
                self._forget_charge()
            late, again = record.compare({item: self._need(item) for item in record.open})
            if (self._own_charge and self.charging is None and STRATEGY in record.sent
                    and not record.open.intersection(CHARGING)):
                # Its end is proven: from now on "External" is from another control.
                self._forget_charge()
            # A running charge is looked at with every command.
            if self.charging is not None:
                late = [item for item in late if item in LIMITS]
            self._note(any(record.tries.get(item, 0) >= ATTEMPTS for item in late), now)
            # After a release nothing is sent, nor counted as sent, while something else drives the battery.
            if drives in (None, 'own'):
                # After a release not for ever: the user may have set this value meanwhile.
                given_up = {item for item in late if self.released and record.tries.get(item, 0) >= ATTEMPTS}
                for item in late:
                    if item not in given_up:
                        # Written again with the next command, after a release now.
                        record.retry(item)
                if self.released:
                    self._send_again(record.open - record.sent.keys() - given_up)
            if self.released and not record.open:
                self._forget()
                return
            self.compare_at = again
        except OSError:
            # The measurements are complete; compared again with later ones.
            self.read_diagnostics['failure'] = None
            if monotonic() - due >= UNREAD_S:
                self._note(True, now)

    def _send_again(self, items):
        """After a release: what was not carried out, and what got no answer."""
        for item in sorted(items, key=ORDER.index):
            try:
                self._put(item, self._given_back()[item])
            except RctError as error:
                if not unconfirmed(error):
                    raise

    def _note(self, failing, now):
        """One notice while the device goes on showing an earlier command of this plugin."""
        error = HardwareAPIError('The device does not show its settings',
                                 reason='settings_unconfirmed') if failing else None
        report_plugin_read(self, error=error, group='readback', context={'stage': 'readback'} if failing else {},
                           scope=getattr(self, 'diagnostic_scope', 'plugin/battery') + '/readback',
                           include_partial=False, failure_code='plugin_operation_failed', now=now, brief=False)

    def _remember(self, own, **charge):
        """Mark the device before the first command, with what the release gives back (currents in mA)."""
        if self.limits_held is False:
            # Falls the device back to those of the user, the commands are not in effect either.
            self.record.start({item: self._need(item) for item in LIMITS})
        self.hold_limits(True, {**{item.name: round(amps * 1000) for item, amps in own.items()}, **charge})

    def _voltage(self):
        voltage = self.voltage or bounded(self._need(VOLTAGE), 40, 1000)
        if voltage is None:
            raise DeviceReadError('No valid battery voltage')
        return voltage

    def _own_limits(self):
        """The largest currents of the device without this plugin (A)."""
        if self.limits_held is not False:
            # Without the remembered values (their file is unreadable) what the device shows may be our own command.
            found = {item: self.held_settings.get(item.name, 0) / 1000 for item in LIMITS}
        else:
            found = {item: self._need(item) for item in LIMITS}
        return {item: found[item] if BLOCKED_A < found[item] <= LARGEST_A else self._greatest(key, watts)
                for item, key, watts in zip(LIMITS, POWERS, self.maximum)}

    def _greatest(self, key, watts):
        """The current (A) for the greatest power the user has entered."""
        if watts is None:
            raise PluginParameterError('The release needs the greatest powers of the battery', key)
        return min(LARGEST_A, ceil(watts / self._voltage() * 10) / 10)

    # Charging from the grid

    @property
    def _own_charge(self):
        """A charge of this plugin runs or its end is not confirmed yet; also from before a restart."""
        return STRATEGY.name in self.held_settings

    @property
    def _remembered(self):
        """Whether it is known what the device had before the first command, and so whether a charge was running."""
        return all(item.name in self.held_settings for item in LIMITS)

    def _given_back(self):
        """All that the release writes, with the end of a charge."""
        if not self._own_charge:
            return self._own_limits()
        # "External" is never the mode of the user: the battery would rest for good.
        strategy = self.held_settings[STRATEGY.name]
        if strategy == EXTERNAL or not 0 <= strategy <= WRITABLE[STRATEGY][1]:
            strategy = INTERNAL
        return {SETPOINT: 0, STRATEGY: strategy, GRID_POWER: 1 if self.held_settings.get(GRID_POWER.name) == 1 else 0,
                **self._own_limits()}

    @property
    def grid_charge_available(self):
        return (self.grid_charge and (self.retry_at is None or monotonic() >= self.retry_at)
                and (self.charging is not None or self.state in (None, FEED_IN)))

    def _drives(self, strategy):
        """Who drives the battery by "External": None, 'own', 'other', or 'unknown' if a charge may be our own."""
        if strategy != EXTERNAL:
            return None
        if self.limits_held is not False and not self._remembered:
            return 'unknown'
        return 'own' if self._own_charge and self.record.knows(SETPOINT, self._need(SETPOINT)) else 'other'

    def _check_access(self):
        """The one check before anything is sent: by a command, by the release and after a restart.

        What another control has set is never written over, and what nobody can tell is left as it is; the mark stays.
        Returns the operating mode in effect.
        """
        strategy = self._need(STRATEGY)
        drives = self._drives(strategy)
        if drives == 'unknown':
            self._fail(STRATEGY, 'Unknown whose charge is running', 'power_limits_invalid')
        if drives == 'other':
            # It may have changed any setting.
            self.record.sent.clear()
            if self._own_charge:
                self._forget_charge()
            self._fail(STRATEGY, 'The battery is driven by another control', 'forcible_foreign')
        if self.grouped is None:
            raise DeviceReadError('Unknown whether the device is part of a network')
        return strategy

    def _check_strategy(self):
        """End what is left of an own charge; refuse to command a battery that something else drives."""
        strategy = self._check_access()
        if self.charging is not None or not self._own_charge:
            return strategy
        if STRATEGY not in self.record.sent:
            # From before a restart, or its end was not carried out.
            self._stop_charging()
        elif strategy == EXTERNAL:
            # Not back in the mode of the user yet, or it only shows late.
            self._restore({STRATEGY: self.record.sent[STRATEGY]}, again=True)
        else:
            # What else the device has not carried out of the end, above all the permission to charge from the grid.
            values = self._given_back()
            self._restore({item: values[item] for item in CHARGING if item not in self.record.sent})
        return self.record.sent[STRATEGY]

    def _charge(self, watts, strategy):
        """Charge the battery with ``watts``, from PV first and the rest from the grid."""
        # A charge is never started or raised by what is known from before.
        if self.charging is None or watts > self.charging:
            self.state = self._ask(STATE) if self.charging is None else self._need(STATE)
        if self.charging is None:
            if self.state != FEED_IN or self._need(BATTERY_STATUS) not in READY:
                raise GridChargeUnavailable('The battery is not ready for a charge from the grid')
            self._check_faults(STRATEGY, EXTERNAL)
            grid_power = self.held_settings[GRID_POWER.name] if self._own_charge else self._need(GRID_POWER)
            self._remember(self._own_limits(), **{STRATEGY.name: strategy, GRID_POWER.name: grid_power})
            self.record.saw(SETPOINT, self._need(SETPOINT))
        else:
            self._judge_charge(strategy)
            # Less at once: the import limit may be what asks for it.
            if 0 <= watts - self.charging < STEP_W:
                watts = self.charging
            self._check_faults(SETPOINT, -watts)
            if self._need(SETPOINT) != self.record.sent.get(SETPOINT):
                # An earlier one of this plugin: the device has only seemed to take the last.
                self.record.sent.pop(SETPOINT, None)
        # From here on the device may charge, even if its answer gets lost.
        self.charging, self.released = watts, False
        try:
            for item, value in ((CHARGE_CURRENT, self._own_limits()[CHARGE_CURRENT]), (SETPOINT, -watts),
                                (GRID_POWER, 1), (STRATEGY, EXTERNAL)):
                self._put(item, value)
        except RctError as error:
            if not unconfirmed(error):
                raise
            self._give_up_charging('The device does not take the charging command')

    def _judge_charge(self, strategy):
        """End a charge that was ended at the device or that the battery does not follow."""
        if strategy != EXTERNAL and self.record.sent.get(STRATEGY) == EXTERNAL:
            self._give_up_charging('The charge was ended at the device')
        if self.state not in (None, FEED_IN) or self._deviates('excess', REPEAT_S):
            self._give_up_charging('The battery does not follow the charging command')
        if self._deviates('idle', START_S):
            # A nearly full battery takes little power, but it does not discharge.
            highest = (bounded(self._ask(SOC_MAX), 0, 1) or 1) * 100
            if self.soc is None or self.soc < highest - NEARLY_FULL or (self.watts or 0) < -IDLE_W:
                self._give_up_charging('The battery does not follow the charging command')
            self.deviation = None

    def _give_up_charging(self, message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures += 1
        self.retry_at = monotonic() + RETRY_S
        if self.failures >= ATTEMPTS:
            self.grid_charge = False
        self._stop_charging()
        raise GridChargeUnavailable(message)

    def _stop_charging(self):
        """Give back the operating mode; the charge stays marked until the device has shown that for long enough."""
        self.charging = self.deviation = None
        values = self._given_back()
        # With a setpoint of this plugin that mode is ours, also if the device has never confirmed it.
        self.record.saw(STRATEGY, EXTERNAL)
        self._restore({item: values[item] for item in CHARGING})

    def _forget_charge(self):
        self.charging = self.deviation = None
        self.record.drop(*CHARGING)
        self._remember(self._own_limits())

    # Limits

    def _limit(self, charge, discharge):
        """Set the limits in W; unchanged ones and small changes are not sent."""
        wanted = tuple(zip(LIMITS, (charge, discharge), self.maximum))
        if (self.limits_held is False or self.released) and all(watts >= most for _, watts, most in wanted):
            if self.released or not self._left_blocked():
                return
        own, voltage = self._own_limits(), self._voltage()
        if not self.limits_held:
            self._remember(own)
        self.released = False
        if self._deviates('excess', REPEAT_S) and not self.repeated:
            for item in LIMITS:
                self.record.sent.pop(item, None)
            self.repeated = True
        failure = None
        for item, watts, most in wanted:
            amps = own[item] if watts >= most else min(own[item], max(SMALLEST_A, floor(watts / voltage * 10) / 10))
            before = self.record.sent.get(item)
            if before is not None and amps not in (SMALLEST_A, own[item]) and abs(amps - before) * voltage < STEP_W:
                continue
            # From which current on this is a rise; without a confirmed value only the full one is.
            until, rise, tries = self.postponed.get(item, (0, own[item], 0))
            if before is not None:
                rise = before + .05
            if amps >= rise and monotonic() < until:
                continue
            self._check_faults(item, amps)
            try:
                self._put(item, amps)
                self.postponed.pop(item, None)
            except RctError as error:
                if not unconfirmed(error):
                    raise
                if amps >= rise:
                    # The battery stays limited further than asked for. That can wait only if the limit in effect does
                    # not hold it back.
                    held_back = self._holds_back(item, before)
                    pause = min(SWALLOWED_S, tries * SWALLOWED_STEP_S) if held_back else SWALLOWED_S
                    self.postponed[item] = (monotonic() + pause, rise, tries + 1)
                else:
                    failure = error
        if failure is not None:
            raise failure

    def _holds_back(self, item, amps):
        """Whether the battery needs all of a limit; an unknown one may be any."""
        if amps is None or self.watts is None:
            return True
        return (self.watts if item == CHARGE_CURRENT else -self.watts) > amps * self._voltage() - EFFECT_MARGIN_W

    def _left_blocked(self):
        """Whether another control, or this plugin under another address, left a limit that blocks the battery."""
        if self.looked is None or self.looked[0] != self.client.opened:
            self.looked = self.client.opened, any(self._need(item) <= BLOCKED_A for item in LIMITS)
        return self.looked[1]

    def _give_back(self):
        """End an own charge and write back what the device had before."""
        if self.limits_held is None:
            # The marks cannot be read. Limits as large as the user has entered need no release; others may be the
            # user's own.
            if self._need(STRATEGY) != EXTERNAL and None not in self.maximum and all(
                    self._need(item) >= self._greatest(key, watts)
                    for item, key, watts in zip(LIMITS, POWERS, self.maximum)):
                self.hold_limits(False)
                return
            self._fail(CHARGE_CURRENT, 'Unknown whether limits are still set', 'power_limits_invalid')
        self._check_access()
        if self._own_charge:
            self._stop_charging()
        self._restore(self._own_limits())
        self.released, self.deviation = True, None
        if self.compare_at is None:
            self.compare_at = monotonic()

    def _forget(self):
        """The device has its own settings again."""
        self.hold_limits(False)
        self.record.sent.clear()
        self.released, self.looked, self.compare_at = False, None, None

    @plugin_operation('apply')
    def _apply(self, command, states):
        self._identify()
        self.asked = False
        if self.sent_on != self.client.opened:
            # The inverter may have restarted and lost the commands.
            for item, value in tuple(self.record.sent.items()):
                if not self._request(item, lambda: self.client.shows(item.identifier, item.kind, value)):
                    del self.record.sent[item]
            self.sent_on = self.client.opened
        strategy = self._check_strategy()
        charge = floor(min(self.maximum[0], command.charge_w))
        if command.mode == 'grid_charge':
            if not self.grid_charge_available:
                raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
            if charge >= STEP_W:
                return self._charge(charge, strategy)
        if self.charging is not None:
            self._stop_charging()
        blocked = command.mode in ('block_discharge', 'grid_charge')
        self._limit(charge, 0 if blocked else floor(min(self.maximum[1], command.discharge_w)))
        if self._deviates('excess', EFFECT_S):
            self._fail(BATTERY, 'The battery power stays beyond the limits', 'readback_mismatch')

    @plugin_operation('release')
    def _release(self, states):
        """Back to the settings of the user; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.released:
            return
        self._identify()
        self._give_back()


PLUGINS = (RctPower,)
