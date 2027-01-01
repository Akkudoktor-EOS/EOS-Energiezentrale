"""Growatt SPH hybrid inverters (SPH 3000...6000TL BL/BL-UP, SPH 4000...10000TL3 BH/BH-UP) over a Modbus TCP gateway.

Registers, units and the pause between two requests follow Growatt's "Inverter Modbus RTU Protocol II" (V1.24, V1.39);
the device codes and the remote control its "VPP Communication Protocol" (V2.03). The firmware names come from
https://github.com/wills106/homeassistant-solax-modbus (Apache 2.0); that a command is switched on last and what the
device shows afterwards from https://github.com/0xAHA/Growatt_ModbusTCP (MIT); evcc (MIT) reads the same registers.

Control (off by default) needs firmware with that remote control. Its only command is a battery power in percent of
the greatest one, so the user names the greatest powers. It has no limit for self-consumption: limits are left to the
device as long as its battery keeps them. Only beyond a limit does the plugin set the power, following the need of
the house, and it gives control back once the need is within the limits again.

Every start takes the same way, also after an interruption and from a charge from PV to one from the grid: check the
device, write a power of 0 and a new duration, and only once the device shows both switch remote control on, then
charging from the grid if asked for, and last the power. The release goes the other way: once the device shows the end
of the command, the switches are given back. The command itself is not stored and ends on its own ``DURATION_MIN``
after the last renewal, also when Home Assistant fails. Two switches are stored permanently: remote control and charging
from the grid. They are written only when needed, at most ``STORED_PER_DAY`` times a day, remembered across a restart
and given back by the release. The time windows of the device are never written.
"""
from dataclasses import replace
from math import floor
from time import monotonic
from typing import NamedTuple
from zlib import crc32

from ._transport.falling import Falling
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement, PluginField,
    PluginInfo, PluginParameterError, PowerSupplyReading, WriteDurability, parameters, plugin_operation,
)

# Holding registers: firmware and serial number as text; what the battery serves first; device code, only in newer
# firmware.
FIRMWARE, FIRMWARE_COUNT = 9, 3
SERIAL, SERIAL_COUNT = 23, 5
PRIORITY, LOAD_FIRST = 1044, 0
DEVICE_CODE = 30000
SPH_FIRMWARE = (b'RAA',b'RA1',b'YA1',b'SPH')
SPH_CODES = (3501,3502,3503,3504,3601)
# Remote control: version of the protocol (2.03 is 203) and the switch for all of it. Then the command: on or off, its
# duration in minutes, the battery power in percent (charging positive); charging from the grid (0 off, 1 PV first,
# 2 grid first); number of stored time periods. Since V2.03, what the device does outside of all that.
VERSION, AUTHORITY = 30099, 30100
REMOTE, DURATION, POWER, GRID_CHARGING, PERIODS, OUTSIDE = 30407, 30408, 30409, 30410, 30411, 30476
VERSIONS, OUTSIDE_SINCE = range(200,300), 203
SETTINGS = {AUTHORITY:'remote_mode',REMOTE:'power_setpoint_active',DURATION:'rate_timeout',POWER:'power_setpoint',
            GRID_CHARGING:'grid_charging'}
# Kept in permanent memory; Growatt marks the other three as "Not storage".
STORED = (GRID_CHARGING,AUTHORITY)
SWITCHES = (REMOTE,*STORED)
# Greatest value of each of them.
GREATEST = {GRID_CHARGING:2,AUTHORITY:1}
# Remembered for the release besides their former values: which device they are from, and whether another control was
# found to drive it.
DEVICE, FOREIGN = 'device', 'another_control'
# Input registers. Powers are numbers of 32 bits in 0.1 W, high word first, and never negative.
PV_POWER = 1
STATE, DISCHARGE, CHARGE, VOLTAGE, LEVEL, IMPORT, EXPORT, HOUSE = 1000, 1009, 1011, 1013, 1014, 1021, 1029, 1037
COUNT = HOUSE+2-STATE
# Working modes with the grid and without it, each with PV and battery or with the battery alone. While it waits, e.g.
# at night with an empty battery, the inverter does not supply the house alone, as that is a mode of its own: the last
# report stays in force. A self-test, a fault, an update or a mode not in the document may hide that the grid has gone.
SUPPLY = {5:'grid',6:'grid',7:'backup',8:'backup'}
WAITING, FAULT = 0, 3
# What a gateway may answer when it has nothing to say.
NO_FIGURE = 0xFFFF
EMPTY = {0,NO_FIGURE}
# Control takes no older report about the grid.
SUPPLY_MAX_AGE_S = 120
# The device answers, but only that it is busy: that tells nothing about what it can do. With the second one it has not
# carried out the request.
BUSY = (5,6)
# The device failed to do what was asked.
DEVICE_FAILURE = 4
# Growatt asks for at least 850 ms between two requests.
PAUSE_S = .85
# No inverter of this series is anywhere near; a greater number is no power.
MOST_W = 100000
# The meter fits when the consumption of the house follows from PV, battery and grid, but for losses and the moment
# between two requests: in W and as a share of the greatest of them.
BALANCE_W, BALANCE_SHARE = 300, .2
# Greatest charging and discharging power a user may name.
LEAST_RATING_W, MOST_RATING_W = 500, 50000

# The command ends this long after its last renewal; the timer of the device was seen to run up to a third longer.
# Longer than two of the slowest control cycles (120 s) and one of them missed.
DURATION_MIN = 6
# A start asks for the one of these that is not shown yet: only then does the display prove that it was taken.
START_MIN = (DURATION_MIN+1,DURATION_MIN+2)
OWN_MIN = (DURATION_MIN,*START_MIN)
# How often the command is renewed, and how often the plugin looks for another control while it has none.
RENEW_S = 120
# Without a renewal for this long the command may have ended: it starts anew.
LEASE_S = 300
# So long may a gateway take to show one step of a start, over several cycles of control.
SHOWN_S = 120
# Growatt's customer service takes 5 to 10 writes a day for harmless.
STORED_PER_DAY, DAY_S = 10, 86400
# Measurements of this cycle are good enough for its command.
FRESH_S = 5
# Smaller changes of the battery power wait for the next renewal.
STEP_W = 100
# Beyond a limit by more than this the plugin takes over. It gives control back after the need has been
# END_MARGIN_W within the limits for END_S.
TOLERANCE_W = 50
END_MARGIN_W, END_S = 200, 60
# A gateway may show a setting some minutes later: only after SETTLE_S is it taken for lost. A release waits a moment
# for it.
SETTLE_S, CONFIRM_S = 360, 3
# A display that follows a change within this time is not late.
PROMPT_S = 10
# A command the device did not keep is sent again, but only this often within an hour.
# The same goes for a former switch it refuses to take back.
LOST_S, ATTEMPTS = 3600, 3
# A power the device refused is asked for again with the next command, and after each further refusal this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# The battery power has to follow within this margin, in W and as a share of the command: the percentage refers to
# the powers the user named.
EFFECT_MARGIN_W, EFFECT_SHARE, EFFECT_S = 300, .2, 150
# A charge from the grid without effect is given up and tried again after a pause; after ATTEMPTS failures in a row only
# every LATE_S. An empty battery in standby may take none for hours.
START_S, RETRY_S, LATE_S = 180, 900, 6*3600
IDLE_W, FULL_SOC = 100, 95


def power(words,at=0):
    """A power in W; None when the registers hold none."""
    watts=(words[at]<<16 | words[at+1])/10
    return watts if watts<=MOST_W else None


def difference(first,second):
    return None if first is None or second is None else first-second


class Flow(NamedTuple):
    """One reading in W; charging the battery and import from the grid are positive, None is unknown."""
    soc: int | None
    battery: float | None
    grid: float | None
    house: float | None


class Command(NamedTuple):
    """The remote control as the device shows it. Remote control stays on when its time is over."""
    remote: int
    minutes: int
    percent: int
    grid_charging: int
    periods: int


class GrowattConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        # The last working mode, what the device last said about the grid and a fingerprint of its serial number; when
        # measurements were read last, by the clock of control.
        self.state=self.supply=self.device=self.now=None
        # The version of the remote control, and the last device that has named one.
        self.protocol=self.versed=None
        self.unanswered=0

    def _request(self,stage,address,count,action,sends=False):
        """A device that fails to answer a reading has not refused anything: control pauses instead of ending."""
        try: return super()._request(stage,address,count,action,sends)
        except ModbusError as error:
            if sends or error.exception_code!=DEVICE_FAILURE: raise
            failure=ModbusReadError(str(error),exception_code=DEVICE_FAILURE,reason='not_acknowledged')
            failure._plugin_failure_context=error._plugin_failure_context
            raise failure from error

    def identify(self):
        words=self.holdings(FIRMWARE,FIRMWARE_COUNT,'identity')
        firmware=b''.join(word.to_bytes(2,'big') for word in words)
        if not firmware.startswith(SPH_FIRMWARE) and self._device_code() not in SPH_CODES:
            if set(words)<=EMPTY: self.unread('identity',FIRMWARE,FIRMWARE_COUNT)
            self.fail('identity',FIRMWARE,'Expected a Growatt SPH hybrid inverter','device_identity',FIRMWARE_COUNT)
        # Another device may have another firmware as well.
        self.state=self.protocol=None
        self.device=self._fingerprint()

    def _device_code(self):
        """Older firmware refuses the register or does not answer at all."""
        try: return self.holdings(DEVICE_CODE,1,'identity')[0]
        except OSError as error:
            if getattr(error,'exception_code',None) in BUSY: raise
            return None

    def _fingerprint(self):
        """That of the serial number; None when the device names none."""
        try: serial=self.holdings(SERIAL,SERIAL_COUNT,'identity')
        except ModbusError as error:
            if not refused(error): raise
            self.diagnostics['failure']=None
            return None
        return None if set(serial)<=EMPTY else crc32(b''.join(word.to_bytes(2,'big') for word in serial))

    def confirm(self):
        """Before a command starts or anything is given back: which device answers right now. ``identity`` alone may be
        some minutes old."""
        self.identity()
        if self._fingerprint()!=self.device:
            self.identified=None
            self.identity()

    def flow(self):
        """One request for all that belongs together: the parts of a balance are then of the same moment."""
        self.identity()
        block=self.inputs(STATE,COUNT,'battery')
        if not any(block): self.unread('battery',STATE,COUNT)
        self.state=block[0]
        self._note_supply()
        discharge,charge,bought,sold,house=(
            power(block,register-STATE) for register in (DISCHARGE,CHARGE,IMPORT,EXPORT,HOUSE))
        soc,battery=block[LEVEL-STATE],difference(charge,discharge)
        # Both at once: the direction is not known.
        if battery is not None and min(charge,discharge)>=IDLE_W: battery=None
        # Without a battery both are 0; an empty one still has a voltage.
        if not soc and not block[VOLTAGE-STATE]: soc=battery=None
        elif soc>100: soc=None
        # A house always takes some power. Nothing at all means that the inverter has no meter.
        grid=difference(bought,sold) if bought or sold or house else None
        return Flow(soc,battery,grid,house if grid is not None else None)

    def on_backup(self):
        """Whether the inverter supplies the house without the grid, as far as it has said so."""
        return self.supply is not None and self.supply.mode=='backup'

    def _note_supply(self):
        """What the working mode says about the grid. It is noted here, whoever asks."""
        told,now=SUPPLY.get(self.state),self.now
        if told: self.supply=PowerSupplyReading(told,now)
        elif self.state==NO_FIGURE: self.supply=PowerSupplyReading('unknown',None)
        # Any other report keeps its time: backup power until a new one, and the grid where the mode may hide its loss.
        # Once that is too old, only a mode that says so tells of the grid again.
        elif self.state==WAITING and self.supply is not None and self.supply.mode=='grid':
            sample=self.supply.sample
            if sample is not None and (now-sample).total_seconds()<SUPPLY_MAX_AGE_S:
                self.supply=replace(self.supply,sample=now)

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.now=now
        flow=self.flow()
        # The sign of the inverter's own AC power is not documented; the balance of the house has it.
        values={'solar':power(self.inputs(PV_POWER,2,'solar')),'inverter_ac':difference(flow.house,flow.grid)}
        if self.grid: values.update(grid=flow.grid,house_total=flow.house)
        registers={'solar':PV_POWER,'inverter_ac':HOUSE,'grid':IMPORT,'house_total':HOUSE}
        for key,value in values.items():
            if value is None: self.problem(key,registers[key],2)
        if flow.soc is None: self.problem('battery_soc',LEVEL)
        if flow.battery is None:
            self.problem('battery_charge',CHARGE,2)
            self.problem('battery_discharge',DISCHARGE,2)
        return flow,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def version(self):
        """The version of the remote control; fails when the firmware has none."""
        if self.protocol is None:
            try: number=self.setting(VERSION) or self.setting(VERSION)
            except OSError as error:
                if getattr(error,'exception_code',None) in BUSY: raise
                # Older firmware may fail for want of a remote control, but not one that has named its version before.
                if isinstance(error,ModbusReadError) and (error.exception_code is None or self.versed): raise
                # Some firmware does not answer at all, unlike a device that is only out of reach for a moment.
                self.unanswered+=1
                if not refused(error) and self.unanswered<ATTEMPTS: raise
                number=None
            # A device that has named one before only has nothing to say right now.
            if number==0 and self.device is not None and self.device==self.versed:
                self.unread('remote_control',VERSION)
            if number not in VERSIONS:
                self.fail('remote_control',VERSION,'The firmware has no remote control','remote_control_missing')
            self.protocol,self.versed,self.unanswered=number,self.device,0
        return self.protocol

    def setting(self,address):
        stage=SETTINGS.get(address,'remote_control')
        value=self.holdings(address,1,stage)[0]
        if value==NO_FIGURE: self.unread(stage,address)
        return value

    def authority(self):
        """The switch for remote control, together with the version: that is never 0, so an answer of zeros is none."""
        version,value=self.holdings(VERSION,2,SETTINGS[AUTHORITY])
        if not version: version,value=self.holdings(VERSION,2,SETTINGS[AUTHORITY])
        if version not in VERSIONS or value>GREATEST[AUTHORITY]: self.unread(SETTINGS[AUTHORITY],AUTHORITY)
        return value

    def certain(self,address,count):
        """Registers of the remote control. A gateway may answer with zeros only: they count when asked for again, and
        only while the version is there."""
        words=self.holdings(address,count,SETTINGS[address] if count==1 else 'remote_control')
        if any(words): return words
        self.authority()
        return self.holdings(address,count,SETTINGS[address] if count==1 else 'remote_control')

    def command(self):
        """The command as the device shows it."""
        words=self.certain(REMOTE,PERIODS+1-REMOTE)
        if words[GRID_CHARGING-REMOTE]>GREATEST[GRID_CHARGING]: self.unread(SETTINGS[GRID_CHARGING],GRID_CHARGING)
        return Command(*words)._replace(percent=words[2]-65536 if words[2]>32767 else words[2])


class GrowattModbus(BatteryDriver):
    info=PluginInfo('growatt_modbus','Growatt SPH hybrid inverter / Modbus TCP gateway','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_max_charge_w','Greatest charging power of battery and inverter (W)','number',
                    required=False),
        PluginField('battery_max_discharge_w','Greatest discharging power of battery and inverter (W)','number',
                    required=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    write_durability=WriteDurability(volatile=frozenset(
        name for address,name in SETTINGS.items() if address not in STORED))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.enabled=values['remote_control']
        # Greatest charging and discharging power in W: 100 % of the command.
        self.most=tuple(self._rating(values,key) for key in ('battery_max_charge_w','battery_max_discharge_w'))
        self.connection=GrowattConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        # The last measurements with their time and device, and the last check before a command with its time and what
        # the device showed.
        self.latest=self.checked=None
        # Whether this device has given all that a command needs before.
        self.complete=False
        # The PV power read last. In a group of storages: whether the commands share a common need, whether that is a
        # surplus of PV to be stored, and since when the battery has not done its share without a command.
        self.solar=None
        self.shared=self.storing=False
        self.short_since=None
        # Switches: the value the device last acknowledged, and the one it last showed. When stored ones were written.
        self.sent={}
        self.shown={}
        self.stored=[]
        # When the device refused to take a former one back: (register, when).
        self.declined=[]
        # Changes the device has not shown yet: register -> [(when, value)]. Those from before the start are not known
        # (None).
        self.started_at=monotonic()
        self.steps={address:[(self.started_at,None)] for address in SWITCHES}
        # Whether a command of this plugin may run, and when it was renewed last (None: it has to be started anew).
        self.active,self.renewed_at=False,None
        # Whether the device may carry one out: from before it is sent until the device shows its end.
        self.begun=False
        # A start under way: the duration it asks for (None: there is none), when it was last gone on with, and which
        # register it waits for since when.
        self.minutes=self.continued=self.waiting=None
        # Its power in W as acknowledged (None: not known), and whether it is a charge from the grid.
        self.setpoint,self.charging=None,False
        # The percentages sent, with their time, and the command the device showed before.
        self.percents=[]
        self.before=None
        # Since when the need has been within the limits, and since when the battery has not followed.
        self.free_since=self.deviation=self.watched_at=None
        self.falling=Falling()
        # When the device did not keep a command; the greatest power in W it has taken in each direction.
        self.lost=[]
        self.taken={1:0,-1:0}
        # How often in a row it refused more in each direction, and when to ask again.
        self.refusals={1:(0,0),-1:(0,0)}
        # How often a release has written something again; whether nothing is left to be released.
        self.returns=0
        self.released=False
        self.failures=0
        self.retry_at=None

    def _rating(self,values,key):
        value=values[key]
        if value in (None,''):
            if self.enabled: raise PluginParameterError('Control needs the greatest powers of the battery',key)
            return None
        if not LEAST_RATING_W<=value<=MOST_RATING_W: raise PluginParameterError('Invalid battery power',key)
        return value

    def _written_register(self,address,words):
        value=words[0]
        if address==POWER: value=f'{value-65536 if value>32767 else value} %'
        self.written(SETTINGS[address],value)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        """Not while it would have to be switched on and off again beyond the writes of a day."""
        return (self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)
                and (bool(self._value(GRID_CHARGING)) or self._room(3)))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        try: flow,measurements=self.connection.read(now)
        except OSError as error: return supply_alone(self,error,self.connection.supply,now)
        self.latest,self.solar=(monotonic(),flow,self.connection.device),measurements['solar'].value
        soc,battery=flow.soc,flow.battery
        charge=max(0,battery) if battery is not None else None
        discharge=max(0,-battery) if battery is not None else None
        stamp=now if battery is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              self.connection.supply)

    def nameplate(self):
        """Whether the inverter measures the grid connection. Its registers name neither the size of the battery in a
        documented unit nor its greatest powers: the user is asked for them."""
        try:
            flow,measurements=self.connection.read(None)
            solar,meter=measurements['solar'].value,None
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            if self.connection.grid and flow.grid and None not in (solar,flow.battery,flow.house):
                parts=(solar,flow.battery,flow.grid,flow.house)
                error=abs(solar-flow.battery+flow.grid-flow.house)
                meter=error<=max(BALANCE_W,BALANCE_SHARE*max(map(abs,parts))) or None
            return BatteryNameplate(hybrid=True,grid_meter=meter)
        finally: self.client.close()

    def power_limits(self,states):
        """The device names none, so these are the ones of the user. Of a surplus this battery only gets what the PV of
        its own inverter gives: the other storages of a group take the rest."""
        if None in self.most: return None
        charge,discharge=self.most
        # Never nothing: a storage without a share would not learn that a charge from the grid has begun.
        if self.storing and self.solar is not None: charge=min(charge,max(1,self.solar))
        return charge,discharge

    # Switches

    def _see(self,address,value):
        """Note what the device shows for a switch, and which of the changes it has shown by now."""
        steps,now=self.steps[address],monotonic()
        while steps and (now-steps[0][0]>=SETTLE_S or steps[0][1] is None and self.limits_held is False): del steps[0]
        if (len(steps)>1 and steps[0][1] is None and now-steps[-1][0]<=PROMPT_S
                and value==steps[-1][1]!=self.shown.get(address,value)
                and value not in [earlier for _,earlier in steps[:-1]]):
            # A display that follows at once is not late, unless it may be about an earlier change to the same value:
            # nothing from before the start is still to be shown.
            for others in self.steps.values():
                if others and others[0][1] is None: del others[0]
            steps.clear()
        # One at a time and in their order: what is shown may be from an earlier change to the same value.
        elif steps and steps[0][1]==value: del steps[0]
        self.shown[address]=value

    def _look(self):
        """The command as the device shows it."""
        shown=self.connection.command()
        if self.renewed_at is not None and not shown.minutes:
            # The gateway answers with zeros, or the device has restarted: whatever it is, the command starts anew.
            self.renewed_at=None
            self.connection.unread(SETTINGS[DURATION],DURATION)
        self._see(REMOTE,shown.remote)
        self._see(GRID_CHARGING,shown.grid_charging)
        if self._is_off(REMOTE): self.begun=False
        return shown

    def _authority(self):
        self._see(AUTHORITY,self.connection.authority())
        return self.shown[AUTHORITY]

    def _value(self,address):
        """A switch as the device has it: as acknowledged last, once that has been shown as it is shown."""
        return self.sent[address] if self.steps[address] and address in self.sent else self.shown.get(address)

    def _is_off(self,address):
        """Whether the device shows a switch as off, and not from before its last change."""
        return self.shown.get(address)==0 and not self.steps[address]

    def _await(self,condition):
        """Read back until the device shows what it should, but only for a moment."""
        deadline=monotonic()+CONFIRM_S
        while not condition(self._look()):
            if monotonic()>=deadline: return False
        return True

    def _room(self,count):
        """Whether the stored switches may be written ``count`` more times today."""
        now=monotonic()
        self.stored=[moment for moment in self.stored if now-moment<DAY_S]
        return len(self.stored)+count<=STORED_PER_DAY

    def _set(self,address,value):
        """Write a switch. Without an answer it is not known which value is in effect."""
        steps=self.steps[address]
        former=list(steps)
        self.sent.pop(address,None)
        # The same value again is no change.
        if (steps[-1][1] if steps else self.shown.get(address))!=value: steps.append((monotonic(),value))
        if address in STORED:
            self.stored.append(monotonic())
            # A kept connection that turns out to be closed would send it a second time.
            self.client.close()
        try: self.connection.send(address,value,SETTINGS[address])
        except ModbusError as error:
            # The former value stays, and nothing was stored.
            if refused(error) or error.exception_code==BUSY[1]:
                steps[:]=former
                if address in STORED: self.stored.pop()
            raise
        self.sent[address]=value

    def _remember(self,address,value):
        """Mark the device before a command, and keep a stored switch as the user had it before its first change."""
        name,held=SETTINGS[address],self.held_settings
        self.released,self.returns=False,0
        # Unknown whether something was held: then the value may be ours and is not taken for the user's own.
        if not self.limits_held: self._mark({name:value} if self.limits_held is False else {})
        elif self._former() and name not in held: self.hold_limits(True,{**held,name:value})

    def _mark(self,settings):
        """From now on something is held at this device."""
        device=self.connection.device
        self.hold_limits(True,settings if device is None else {DEVICE:device,**settings})

    def _former(self):
        """The remembered values of the stored switches that are there and usable."""
        held=self.held_settings
        return {address:held[SETTINGS[address]] for address in STORED
                if 0<=held.get(SETTINGS[address],-1)<=GREATEST[address]}

    def _same_device(self):
        """Whether what is held is held at the device that answers at this address today."""
        held,present=self.held_settings.get(DEVICE),self.connection.device
        # It has a serial number, but does not name it right now: nothing may be written.
        if held is not None and present is None: self.connection.unread('identity',SERIAL,SERIAL_COUNT)
        return held is None or held==present

    def _switch(self,address,value):
        """Bring a stored switch to a value, unless it has it."""
        present=self._value(address)
        if present==value: return
        if not self._room(1):
            self.connection.fail(SETTINGS[address],address,'Written too often today','readback_mismatch')
        self._remember(address,present)
        self._set(address,value)

    def _may_repeat(self):
        """Whether something the device did not keep may be sent once more."""
        now=monotonic()
        self.lost=[moment for moment in self.lost if now-moment<LOST_S]
        if len(self.lost)>=ATTEMPTS-1: return False
        self.lost.append(now)
        return True

    # The command

    def _command(self,watts,charging=False,nearest=False):
        """Set the battery power and keep it alive; ``charging`` from the grid or to keep a limit.

        ``nearest`` is for a share of a common need: rounded down, all of them would leave a part of it to the grid.

        Returns whether the device has it. While a slow gateway does not show yet what has to come first, the battery
        rests or the inverter still regulates it, and the next command goes on from there."""
        now=monotonic()
        rating=self.most[0 if watts>0 else 1]
        percent=min(100,floor(100*abs(watts)/rating+(.5 if nearest else 0)))*(1 if watts>0 else -1)
        target=percent*rating/100
        # It may have ended meanwhile.
        if self.renewed_at is not None and now-self.renewed_at>=LEASE_S: self.renewed_at=None
        due=self.renewed_at is None or now-self.renewed_at>=RENEW_S
        # A small change waits for the next renewal. But the import limit may be what asks for a smaller charge, and in
        # a group what every storage leaves out adds up.
        if not due and charging==self.charging and self.setpoint is not None and (target==self.setpoint or (
                not self.shared and abs(target-self.setpoint)<STEP_W and 0 not in (target,self.setpoint)
                and not (charging and target<self.setpoint))): return True
        if not due: self._check_own(self._look())
        if (due or charging and not self._value(GRID_CHARGING)) and not self._renew(charging): return False
        ready=True
        # Only a charge may take power from the grid. Without charging the switch has no effect and stays.
        if charging: self._switch(GRID_CHARGING,self._value(GRID_CHARGING) or 1)
        elif percent>0 and not self._is_off(GRID_CHARGING):
            # The battery rests until the device shows that it takes nothing from the grid.
            self._set_power(0,0)
            self._switch(GRID_CHARGING,0)
            ready=self._await(lambda shown: self._is_off(GRID_CHARGING))
        if ready: self._set_power(percent,target)
        if charging!=self.charging: self.charging,self.deviation=charging,None
        return ready

    def _set_power(self,percent,watts):
        """Write the battery power, unless the device acknowledged just that before."""
        if watts==self.setpoint: return
        # Without an answer it is not known which one is in effect.
        before,self.setpoint=self.setpoint,None
        self.percents.append((monotonic(),percent))
        try: self.connection.send(POWER,percent & 0xFFFF,SETTINGS[POWER])
        except ModbusError as error:
            if refused(error):
                # The former power stays in effect.
                del self.percents[-1]
                self.setpoint=before
            raise
        self.setpoint=watts

    def _renew(self,charging):
        """Keep the command alive, or start it; returns whether it runs."""
        shown=self._survey(FRESH_S)
        # The switch for the grid is only for a battery shown at rest: with it, the power sent before for PV would
        # come from the grid.
        # Something else may have changed the duration: only a start proves that the device takes a new one.
        running=(self.renewed_at is not None and self._kept(shown) and shown.minutes in OWN_MIN
                 and bool(not charging or self._value(GRID_CHARGING)))
        # After half of what follows nothing counts as done or checked.
        self.renewed_at=self.checked=None
        if not running: return self._start(shown)
        self.connection.send(DURATION,DURATION_MIN,SETTINGS[DURATION])
        self._set(REMOTE,1)
        self.renewed_at=monotonic()
        return True

    def _start(self,shown):
        """The one way in which a command starts, also anew: the battery at rest, then a new duration, then remote
        control, each only after the device has shown the one before. So neither an older power nor one without an
        end can take effect, whatever the device does not carry out.

        Returns False until then; what is not shown yet is sent again with the next command."""
        now=monotonic()
        if self.minutes is None or now-self.continued>=2*RENEW_S:
            self.setpoint=self.waiting=None
            self.minutes=next(minutes for minutes in START_MIN if minutes!=shown.minutes)
        self.continued=now
        self._remember(AUTHORITY,self._value(AUTHORITY))
        if not self._value(AUTHORITY) and not self._is_off(REMOTE):
            # Together with this switch an older command would start.
            self._set(REMOTE,0)
            if shown.remote and not self._await(lambda shown: not shown.remote): return self._waits(REMOTE)
        self._switch(AUTHORITY,1)
        if shown.percent: self.setpoint=None
        self._set_power(0,0)
        if shown.percent and not self._await(lambda shown: not shown.percent): return self._waits(POWER)
        self.connection.send(DURATION,self.minutes,SETTINGS[DURATION])
        if not self._await(lambda shown: shown.minutes==self.minutes and not shown.percent):
            return self._waits(DURATION)
        self.active=self.begun=True
        self._set(REMOTE,1)
        self.renewed_at,self.minutes=monotonic(),None
        return True

    def _waits(self,address):
        """A start goes on with the next command, but fails once the display takes too long."""
        now=monotonic()
        if self.waiting is None or self.waiting[0]!=address: self.waiting=address,now
        if now-self.waiting[1]>=SHOWN_S:
            self.connection.fail(SETTINGS[address],address,'The device does not show what a command needs',
                                 'readback_mismatch',error=ModbusReadError)
        return False

    def _survey(self,max_age):
        """The one check before a command starts or goes on, and now and then without one: which device it is, whether
        it takes a command and whether something else drives the battery. Returns the command it shows."""
        now,connection=monotonic(),self.connection
        if self.checked is not None and now-self.checked[0]<max_age: return self.checked[1]
        connection.confirm()
        if not self._same_device(): self._start_over()
        # The command follows from the measurements: those of another inverter do not count.
        if self.latest[2]!=connection.device: connection.unread('identity',SERIAL,SERIAL_COUNT)
        version=connection.version()
        authority=self._authority()
        shown=self._look()
        self._check_own(shown)
        if not self.active or self.before is None: self.before=shown
        if not self.active:
            # Without the other switch this one has no effect.
            if shown.remote and authority:
                # It has just ended, and that may only be shown late. The switch is not stored, so it is written again.
                if self.steps[REMOTE] and self.steps[REMOTE][-1][1]==0: self._set(REMOTE,0)
                # From before a restart, from another address, or its end was not taken: it is replaced or ended.
                elif self._may_repeat():
                    if not self.limits_held: self._mark({})
                    self.active,self.released=True,False
                else: connection.fail('power_setpoint_active',REMOTE,'The device does not end the command',
                                      'readback_mismatch')
            # After a restart a slow gateway may not show a command yet that is still running.
            elif self.limits_held and not self.sent: self._set(REMOTE,0)
        if (shown.periods or connection.setting(PRIORITY)!=LOAD_FIRST
                or version>=OUTSIDE_SINCE and connection.setting(OUTSIDE)!=LOAD_FIRST):
            connection.fail('operating_mode',PRIORITY,'The inverter does not serve the house first','storage_mode')
        self.checked=(monotonic(),shown)
        return shown

    def _kept(self,shown):
        """Whether the device still has the command; gives up when it repeatedly has not."""
        # What it shows is in effect as soon as no change is left to be shown.
        lost=[address for address,value in self.sent.items() if not self.steps[address] and self.shown[address]!=value]
        if not lost and not self._overtaken(shown): return True
        # What it should show stays known: control tries again for a moment, and that must not count as a new start.
        if not self._may_repeat():
            self.connection.fail('power_setpoint',POWER,'The device does not keep the command','readback_mismatch')
        for address in lost: del self.sent[address]
        return False

    def _overtaken(self,shown):
        """Whether the device goes on showing an earlier power."""
        now=monotonic()
        moments,percents=zip(*self.percents)
        # When each of them was replaced by the next one; the last one is still in effect.
        replaced=dict(zip((self.before.percent,*percents),(*moments,now)))
        return now-replaced.get(shown.percent,now)>=SETTLE_S

    def _end(self):
        """Let the device regulate itself again."""
        if self.active:
            self._check_own(self._look())
            self._set(REMOTE,0)
        self._forget_command()
        # Whether it has ended is looked at with the next command.
        self.checked=None

    def _forget_command(self):
        self.active=self.charging=False
        self.setpoint=self.renewed_at=self.minutes=self.free_since=self.short_since=self.deviation=None

    def _check_own(self,shown):
        """Fail when the device shows the command of another control, before anything is written."""
        if self._foreign(shown) and self._value(AUTHORITY): self._refuse()
        self._clear()

    def _foreign(self,shown):
        """Whether the command the device shows is one of another control.

        Commands and the release ask here, so that both treat the same ones as their own."""
        now,percents,before=monotonic(),self.percents,self.before
        while len(percents)>1 and now-percents[1][0]>=LOST_S: del percents[0]
        if not shown.remote: return False
        # Where another control was found, only the last power of this plugin proves that it has gone.
        if FOREIGN in self.held_settings:
            return not percents or shown.percent!=percents[-1][1] or shown.minutes not in OWN_MIN
        known=shown.percent in [percent for _,percent in percents]
        # Others last longer or have no end. But something else may also have changed the end of a command of this
        # plugin: it has a power that was sent and that the device may still have.
        if not 0<shown.minutes<=OWN_MIN[-1]: return not (self.begun and known and not self._overtaken(shown))
        # The device may also have gone back to what it showed before the first command.
        if percents and now-self.started_at>=SETTLE_S: return not known and shown.percent!=before.percent
        # Nothing is known from before a restart.
        return not (shown.minutes in OWN_MIN or self.limits_held)

    def _refuse(self):
        """Leave the battery to another control, which stays known until the release is complete."""
        if self.limits_held and FOREIGN not in self.held_settings:
            self.hold_limits(True,{**self.held_settings,FOREIGN:1})
        self.connection.fail('power_setpoint',POWER,'The battery is driven by another control','forcible_foreign')

    def _clear(self):
        """Another control has ended."""
        if FOREIGN in self.held_settings:
            self.hold_limits(True,{key:value for key,value in self.held_settings.items() if key!=FOREIGN})

    def _watch(self,flow):
        """Note since when the battery power has not followed the command."""
        now,kind,target=monotonic(),None,self.setpoint
        # Nothing is known about a longer gap, e.g. an outage: the command may have ended meanwhile.
        if self.watched_at is not None and now-self.watched_at>2*RENEW_S: self.deviation=None
        self.watched_at=now
        if target is not None and self.renewed_at is not None:
            # The share is that of the direction asked for: the other one is wrong at any power.
            least,greatest=(max(EFFECT_MARGIN_W,EFFECT_SHARE*max(0,way*target)) for way in (-1,1))
            if not min(0,target)-least<=flow.battery<=max(0,target)+greatest: kind='excess'
            elif self.charging and target>0:
                if flow.battery>=min(IDLE_W,target/2): self.failures=0
                # A nearly full battery takes little power; that is no failure.
                elif flow.soc is None or flow.soc<FULL_SOC: kind='idle'
        if self.deviation is None or self.deviation[0]!=kind:
            self.deviation=(kind,now)
            self.falling.start(flow.battery)
        # Some inverters take minutes to come down.
        elif kind=='excess' and self.falling.goes_on(flow.battery): self.deviation=(kind,now)

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _charge(self,watts):
        """Charge the battery with ``watts``, from PV first and the rest from the grid."""
        message='The battery does not follow the charging command'
        if not self._deviates('idle',START_S) and not (self.charging and self._deviates('excess',EFFECT_S)):
            try:
                self._command(watts,charging=True)
                return
            except ModbusError as error:
                if not refused(error): raise
                message='The device refuses the charging command'
        # The battery rests, and control holds the charge until the next attempt.
        try: self._command(0)
        except ModbusError as error:
            if not refused(error): raise
            self._end()
        # That a battery does not take little power says nothing about more.
        if watts>EFFECT_MARGIN_W: self.failures+=1
        self.retry_at=monotonic()+(LATE_S if self.failures>=ATTEMPTS else RETRY_S)
        raise GridChargeUnavailable(message)

    def _limit(self,flow,incoming,outgoing,surplus):
        """Keep charging and discharging below the limits; ``surplus`` is what the house leaves over."""
        now=monotonic()
        if incoming>=self.most[0] and outgoing>=self.most[1]:
            return self._end() if self.active else None
        if self.active:
            free=-outgoing+END_MARGIN_W<=surplus<=incoming-END_MARGIN_W
            self.free_since=(self.free_since or now) if free else None
            if free and (self.charging or now-self.free_since>=END_S): return self._end()
        watts=max(-outgoing,min(incoming,surplus))
        if (not self.active and -outgoing-TOLERANCE_W<=flow.battery<=incoming+TOLERANCE_W
                and not self._falls_short(flow.battery,watts)): return
        wish,sign=abs(watts),1 if watts>0 else -1
        # A limit on discharging that leaves a part of the need open is never exceeded.
        nearest=self.shared and -surplus<=outgoing+1
        # When the device refuses it: the greatest power it took before, or none. The next command asks again.
        known,(tries,ask_at)=min(wish,self.taken[sign]),self.refusals[sign]
        asks=wish>known and now>=ask_at
        for amount in dict.fromkeys((wish if asks else known,known,0)):
            try:
                if not self._command(sign*amount,nearest=nearest): return
            except ModbusError as error:
                if not refused(error) or not amount: raise
                self.connection.diagnostics['failure']=None
            else: break
        if asks: self.refusals[sign]=(0,0) if amount==wish else (
            tries+1,now+min(REFUSED_MOST_S,REFUSED_STEP_S*tries))
        self.taken[sign]=amount if amount<wish else max(amount,self.taken[sign])
        if self._deviates('excess',EFFECT_S):
            if not self._may_repeat():
                self.connection.fail('power_setpoint',CHARGE,'The battery does not follow its power',
                                     'readback_mismatch',2)
            # The device may have acknowledged something without doing it: all is sent again with the next command.
            self.sent.clear()
            self.renewed_at=self.deviation=None

    def _falls_short(self,battery,share):
        """Whether the battery has not done its share of the need on its own for a while, e.g. as its inverter has no
        meter. The other storages keep to theirs, so the grid would have to make up for it."""
        now,missing=monotonic(),abs(share)-battery*(1 if share>0 else -1)
        self.short_since=(self.short_since or now) if self.shared and missing>=STEP_W else None
        return self.short_since is not None and now-self.short_since>=END_S

    def _measure(self):
        flow=self.connection.flow()
        self.latest=(monotonic(),flow,self.connection.device)

    @plugin_operation('apply')
    def _apply(self,command,states):
        self.shared=command.net_demand_w is not None
        self.storing=self.shared and command.net_demand_w<0 and command.mode!='grid_charge'
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        if self.latest is None or monotonic()-self.latest[0]>FRESH_S: self._measure()
        flow=self.latest[1]
        if connection.state==NO_FIGURE: connection.unread('state',STATE)
        if connection.state==FAULT: connection.fail('state',STATE,'The inverter reports a fault','storage_fault')
        if not self._same_device(): self._start_over()
        # Without the grid the device alone supplies the house; control pauses with the next reading.
        if connection.on_backup(): return self._end() if self.active else None
        # In a group of storages the need is this device's share of the common one.
        surplus=difference(flow.battery,flow.grid) if command.net_demand_w is None else -command.net_demand_w
        if flow.battery is None or surplus is None:
            # Only for a while, e.g. as the connection to the battery is down: control pauses.
            if self.complete: connection.unread('battery',STATE,COUNT)
            connection.fail('battery',STATE,'No battery power or no grid meter','telemetry_missing',COUNT)
        self.complete=True
        if not self.active: self._survey(RENEW_S)
        self._watch(flow)
        if command.mode=='grid_charge' and command.charge_w>=STEP_W:
            return self._charge(command.charge_w)
        discharge=command.discharge_w if command.mode=='limits' else 0
        self._limit(flow,command.charge_w,discharge,surplus)

    def _start_over(self):
        """Another inverter took this address: nothing that was sent or remembered is about it."""
        self._forget_command()
        for known in (self.sent,self.shown,self.percents,self.declined,*self.steps.values()): known.clear()
        self.checked=self.before=None
        self.hold_limits(False)

    # Release

    @plugin_operation('release')
    def _release(self,states):
        """End the command and give both stored switches back; without a command of this plugin nothing is written."""
        self.short_since=None
        if self.limits_held is False or self.released: return
        connection,own=self.connection,self._former()
        connection.confirm()
        if not self._same_device():
            connection.fail('identity',SERIAL,'The switches to be given back are those of another inverter',
                            'device_identity',SERIAL_COUNT)
        connection.version()
        self._authority()
        shown=self._look()
        # Unknown former values: Growatt's default is off for both.
        former={address:own.get(address,0) for address in STORED if not own or SETTINGS[address] in self.held_settings}
        if self._foreign(shown):
            # Another control drives the battery and is left alone. Switches of this plugin wait until it has ended.
            if self.limits_held and any(self.shown[address]!=value for address,value in former.items()): self._refuse()
            return self._end_release()
        # The mark cannot be read, and no command of this plugin is in effect.
        if self.limits_held is None and not shown.remote and not self.active and not self.sent:
            return self._end_release()
        # First the end of the command, unless that of another control has just ended. Until the device shows it, the
        # switch of the user could turn a charge from PV into one from the grid.
        if shown.remote or FOREIGN not in self.held_settings:
            if self.sent.get(REMOTE)!=0:
                self.active=True
                self._set(REMOTE,0)
            self._forget_command()
            self._await_former({REMOTE:0})
        # An own 1 for remote control was never changed.
        if former.get(AUTHORITY): del former[AUTHORITY]
        now=monotonic()
        self.declined=[(address,moment) for address,moment in self.declined if now-moment<LOST_S]
        pending=[address for address,value in former.items() if self.sent.get(address)!=value
                 and [other for other,_ in self.declined].count(address)<ATTEMPTS]
        # One write of the day is left for taking over again; the rest of the release waits until it is allowed.
        if pending and not self._room(len(pending)+1):
            connection.fail(SETTINGS[pending[0]],pending[0],'Written too often today','readback_mismatch')
        for address in pending:
            try: self._set(address,former[address])
            except ModbusError as error:
                if refused(error): self.declined.append((address,now))
                raise
        self._await_former(former)
        self._end_release()

    def _end_release(self):
        self._forget_command()
        self.begun=False
        # The powers sent stay known: a late display may go on showing them.
        for known in (self.sent,self.shown,self.declined,*self.steps.values()): known.clear()
        self.checked=None
        self.returns=0
        self.released=True
        if self.limits_held: self.hold_limits(False)

    def _await_former(self,former):
        """Until the device shows its former switches, they stay remembered and the release is not complete."""
        deadline=monotonic()+CONFIRM_S
        while True:
            self._look()
            if AUTHORITY in former: self._authority()
            late=[address for address,value in former.items() if self.steps[address] or self.shown[address]!=value]
            if not late: return
            if monotonic()>=deadline: break
        lost=[address for address in late if not self.steps[address]]
        # After that it is only reported: the user may have changed the switch meanwhile.
        if lost and self.returns<ATTEMPTS-1:
            self.returns+=1
            for address in lost: self.sent.pop(address,None)
        self.connection.fail(SETTINGS[late[0]],late[0],'The device does not show its former settings yet',
                             'readback_mismatch')


PLUGINS=(GrowattModbus,)
