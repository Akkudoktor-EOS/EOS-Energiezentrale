"""Growatt SPH hybrid inverters (SPH 3000...6000TL BL/BL-UP, SPH 4000...10000TL3 BH/BH-UP) over a Modbus TCP gateway.

Registers, units and the pause between two requests follow Growatt's "Inverter Modbus RTU Protocol II" (V1.24, V1.39);
the device codes and the remote control its "VPP Communication Protocol" (V2.03). The firmware names come from
https://github.com/wills106/homeassistant-solax-modbus (Apache 2.0); the order in which a command is written and what
the device shows afterwards from https://github.com/0xAHA/Growatt_ModbusTCP (MIT); evcc (MIT) reads the same registers.

Control (off by default) needs firmware with that remote control. Its only command is a battery power in percent of
the greatest one, so the user names the greatest powers. It has no limit for self-consumption: limits are left to the
device as long as its battery keeps them. Only beyond a limit does the plugin set the power, following the need of
the house, and it gives control back once the need is within the limits again.

The command itself is not stored and ends on its own ``DURATION_MIN`` after the last renewal, also when Home Assistant
fails. Two switches are stored permanently: remote control and charging from the grid. They are written only when
needed, at most ``STORED_PER_DAY`` times a day, remembered across a restart and given back by the release. The time
windows of the device are never written.
"""
from dataclasses import replace
from math import floor
from time import monotonic
from typing import NamedTuple
from zlib import crc32

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, GridChargeUnavailable, Measurement, PluginField, PluginInfo,
    PluginParameterError, PowerSupplyReading, WriteDurability, parameters, plugin_operation,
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
# Greatest value of each of them.
GREATEST = {GRID_CHARGING:2,AUTHORITY:1}
# Remembered for the release besides their former values: which device they are from, and whether another control was
# found to drive it.
DEVICE, FOREIGN = 'device', 'another_control'
# Input registers. Powers are numbers of 32 bits in 0.1 W, high word first, and never negative.
PV_POWER = 1
STATE, DISCHARGE, CHARGE, VOLTAGE, LEVEL, IMPORT, EXPORT, HOUSE = 1000, 1009, 1011, 1013, 1014, 1021, 1029, 1037
COUNT = HOUSE+2-STATE
# Working modes with the grid and without it, each with PV and battery or with the battery alone. The others, e.g.
# waiting or a fault, do not tell. No mode at all is not even that.
SUPPLY = {5:'grid',6:'grid',7:'backup',8:'backup'}
FAULT, NO_MODE = 3, 0xFFFF
# Growatt asks for at least 850 ms between two requests.
PAUSE_S = .85
# No inverter of this series is anywhere near; a greater number is no power.
MOST_W = 100000
# Greatest charging and discharging power a user may name.
LEAST_RATING_W, MOST_RATING_W = 500, 50000

# The command ends this long after its last renewal; the timer of the device was seen to run up to a third longer.
# Longer than two of the slowest control cycles (120 s) and one of them missed.
DURATION_MIN = 6
# How often the command is renewed, and how often the plugin looks for another control while it has none.
RENEW_S = 120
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
# A command the device did not keep is sent again, but only this often within an hour.
LOST_S, ATTEMPTS = 3600, 3
# A power the device refused is asked for again with the next command, and after each further refusal this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# The battery power has to follow within this margin, in W and as a share of the command: the percentage refers to
# the powers the user named.
EFFECT_MARGIN_W, EFFECT_SHARE, EFFECT_S = 300, .2, 150
# A charge from the grid without effect is given up, tried again after a pause, but only ATTEMPTS times in a row.
START_S, RETRY_S = 180, 900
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
        # The last working mode, what the device last said about the grid and a fingerprint of its serial number.
        self.state=self.supply=self.device=None
        self.protocol=None
        self.unanswered=0

    def identify(self):
        words=self.holdings(FIRMWARE,FIRMWARE_COUNT,'identity')
        firmware=b''.join(word.to_bytes(2,'big') for word in words)
        if not firmware.startswith(SPH_FIRMWARE) and self._device_code() not in SPH_CODES:
            if not any(words): self.unread('identity',FIRMWARE,FIRMWARE_COUNT)
            self.fail('identity',FIRMWARE,'Expected a Growatt SPH hybrid inverter','device_identity',FIRMWARE_COUNT)
        # Another device may have another firmware as well.
        self.state=self.protocol=None
        try: serial=self.holdings(SERIAL,SERIAL_COUNT,'identity')
        except ModbusError as error:
            if not refused(error): raise
            serial,self.diagnostics['failure']=(),None
        self.device=crc32(b''.join(word.to_bytes(2,'big') for word in serial)) if any(serial) else None

    def _device_code(self):
        """Older firmware refuses the register or does not answer at all."""
        try: return self.holdings(DEVICE_CODE,1,'identity')[0]
        except OSError: return None

    def flow(self):
        """One request for all that belongs together: the parts of a balance are then of the same moment."""
        self.identity()
        block=self.inputs(STATE,COUNT,'battery')
        if not any(block): self.unread('battery',STATE,COUNT)
        self.state=block[0]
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
        told=SUPPLY.get(self.state)
        return told=='backup' or told is None and self.supply is not None and self.supply.mode=='backup'

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        flow=self.flow()
        self._note_supply(now)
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

    def _note_supply(self,now):
        """A mode that says nothing about the grid leaves the last report in force; no mode at all does not."""
        told=SUPPLY.get(self.state)
        if told: self.supply=PowerSupplyReading(told,now)
        elif self.supply is None: return
        elif self.state==NO_MODE: self.supply=PowerSupplyReading('unknown',None)
        # A report of backup power keeps its time: only a new one may prolong it.
        elif self.supply.mode=='grid': self.supply=replace(self.supply,sample=now)

    def version(self):
        """The version of the remote control; fails when the firmware has none."""
        if self.protocol is None:
            try: number=self.setting(VERSION) or self.setting(VERSION)
            except OSError as error:
                # Some firmware does not answer at all, unlike a device that is only out of reach for a moment.
                self.unanswered+=1
                final=isinstance(error,ModbusError) and refused(error)
                if not final and self.unanswered<ATTEMPTS: raise
                number=0
            if number not in VERSIONS:
                self.fail('remote_control',VERSION,'The firmware has no remote control','remote_control_missing')
            self.protocol,self.unanswered=number,0
        return self.protocol

    def setting(self,address):
        return self.holdings(address,1,SETTINGS.get(address,'remote_control'))[0]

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
        words=self.certain(REMOTE,5)
        return Command(*words)._replace(percent=words[2]-65536 if words[2]>32767 else words[2])


class GrowattModbus(BatteryDriver):
    info=PluginInfo('growatt_modbus','Growatt SPH hybrid inverter / Modbus TCP gateway','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('max_charge_power_w','Greatest charging power of battery and inverter (W)','number',required=False),
        PluginField('max_discharge_power_w','Greatest discharging power of battery and inverter (W)','number',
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
        self.most=tuple(self._rating(values,key) for key in ('max_charge_power_w','max_discharge_power_w'))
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
        self.latest=None
        # Switches the device has acknowledged: register -> (value, when). Stored ones it only showed so far:
        # register -> value. When stored ones were written.
        self.sent={}
        self.shown={}
        self.stored=[]
        # Whether a command may run without the device having shown it, and since when. Switches whose display was
        # still behind like that when they were given back: what they show may be from before the command.
        self.unseen,self.begun_at=False,None
        # What was written before this moment has been shown since.
        self.seen_at=0
        self.behind=set()
        # What was written since the last release.
        self.touched=set()
        self.started_at=monotonic()
        # The command that may be in effect: its power in W (None: not known) and whether it is a charge from the grid.
        # The percentages sent, with their time, and when all of the command was acknowledged last.
        self.active=self.charging=False
        self.setpoint=None
        self.percents=[]
        # The command the device showed before the first of them.
        self.before=None
        self.renewed_at=self.ended_at=self.checked_at=None
        # Since when the need has been within the limits, and since when the battery has not followed.
        self.free_since=self.deviation=self.watched_at=None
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
                and (bool(self._known(GRID_CHARGING)) or self._room(3)))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        flow,measurements=self.connection.read(now)
        self.latest=(monotonic(),flow)
        soc,battery=flow.soc,flow.battery
        charge=max(0,battery) if battery is not None else None
        discharge=max(0,-battery) if battery is not None else None
        stamp=now if battery is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              self.connection.supply)

    def power_limits(self,states):
        """The device names none, so these are the ones of the user."""
        return None if None in self.most else self.most

    # Writing

    def _acknowledged(self,address):
        """The switch as the device last acknowledged it; None when that is not known."""
        return self.sent.get(address,(None,))[0]

    def _known(self,address):
        """The switch as acknowledged, or as shown before the first write."""
        return self.sent[address][0] if address in self.sent else self.shown.get(address)

    def _due(self,address):
        """Whether the device had time to show the switch."""
        if address not in self.sent: return True
        since=self.sent[address][1]
        return since<=self.seen_at or monotonic()-since>=SETTLE_S

    def _room(self,count):
        """Whether the stored switches may be written ``count`` more times today."""
        now=monotonic()
        self.stored=[moment for moment in self.stored if now-moment<DAY_S]
        return len(self.stored)+count<=STORED_PER_DAY

    def _forget(self,address):
        self.sent.pop(address,None)
        self.shown.pop(address,None)

    def _set(self,address,value):
        """Write a switch. Without an answer it is not known which value is in effect."""
        self._forget(address)
        if address in STORED: self.stored.append(monotonic())
        self.touched.add(address)
        self.connection.send(address,value,SETTINGS[address])
        self.sent[address]=(value,monotonic())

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
        known=self.held_settings.get(DEVICE),self.connection.device
        return None in known or known[0]==known[1]

    def _present(self,address):
        """A stored switch; asked for when it is not known, and twice before it is taken for off."""
        if self._known(address) is None:
            value=self._now(address)
            if value>GREATEST[address]: self.connection.unread(SETTINGS[address],address)
            self.shown[address]=value
        return self._known(address)

    def _switch(self,address,value):
        """Bring a stored switch to a value, unless it has it."""
        present=self._present(address)
        if present!=value or address==AUTHORITY: self._remember(address,present)
        if present==value: return
        if not self._room(1):
            self.connection.fail(SETTINGS[address],address,'Written too often today','readback_mismatch')
        self._set(address,value)

    def _may_repeat(self):
        """Whether something the device did not keep may be sent once more."""
        now=monotonic()
        self.lost=[moment for moment in self.lost if now-moment<LOST_S]
        if len(self.lost)>=ATTEMPTS-1: return False
        self.lost.append(now)
        return True

    # The command

    def _command(self,watts,charging=False):
        """Set the battery power and keep it alive; ``charging`` from the grid or to keep a limit."""
        now=monotonic()
        rating=self.most[0 if watts>0 else 1]
        percent=min(100,floor(100*abs(watts)/rating))*(1 if watts>0 else -1)
        target=percent*rating/100
        if charging!=self.charging: self.charging,self.deviation=charging,None
        # The import limit may be what asks for a smaller charge: that never waits.
        elif self.renewed_at is not None and now-self.renewed_at<RENEW_S and (target==self.setpoint or (
                abs(target-self.setpoint)<STEP_W and 0 not in (target,self.setpoint)
                and not (charging and target<self.setpoint))): return
        complete=self.renewed_at is None or now-self.renewed_at>=RENEW_S
        # Whether something else drives the battery must not be known from before.
        if not self.active: self._check_ready(FRESH_S)
        elif self.renewed_at is not None: self._check_kept(complete)
        self._switch(AUTHORITY,1)
        # Only a charge may take power from the grid. Without charging the switch has no effect and stays.
        if charging: self._switch(GRID_CHARGING,self._present(GRID_CHARGING) or 1)
        elif percent>0: self._switch(GRID_CHARGING,0)
        # From here on the device may follow, even if an answer gets lost; then all is sent again.
        before,self.active,self.setpoint,self.renewed_at=(self.setpoint,self.renewed_at),True,None,None
        # Power before switch: the device must not start with an older one.
        if complete: self.connection.send(DURATION,DURATION_MIN,SETTINGS[DURATION])
        self.percents.append((monotonic(),percent))
        try: self.connection.send(POWER,percent & 0xFFFF,SETTINGS[POWER])
        except ModbusError as error:
            if refused(error):
                # The former power stays in effect.
                del self.percents[-1]
                self.setpoint,self.renewed_at=before
            raise
        if complete:
            if self._acknowledged(REMOTE)!=1: self.unseen,self.begun_at=True,now
            self._set(REMOTE,1)
        self.setpoint,self.renewed_at=target,now if complete else before[1]

    def _shown(self):
        """The command as the device shows it."""
        shown=self.connection.command()
        if shown.remote:
            self.unseen=False
            self.behind.discard(REMOTE)
            # The switches were written before the power.
            self.seen_at=max([self.seen_at,*[moment for moment,percent in self.percents if percent==shown.percent][:1]])
        return shown

    def _overtaken(self,shown):
        """Whether the device goes on showing an earlier power; fails when it is that of another control."""
        now=monotonic()
        if self._foreign(shown): self._refuse()
        self._clear()
        if not shown.remote: return False
        moments,percents=zip(*self.percents)
        # When each of them was replaced by the next one; the last one is still in effect.
        replaced=dict(zip((self.before.percent,*percents),(*moments,now)))
        return now-replaced.get(shown.percent,now)>=SETTLE_S

    def _check_kept(self,complete):
        """Look whether the device still has the command; give up when it repeatedly has not."""
        shown=self._shown()
        overtaken=self._overtaken(shown)
        # The rest is looked at with each renewal.
        if not complete: return
        now=monotonic()
        switches={GRID_CHARGING:shown.grid_charging,AUTHORITY:self.connection.authority()}
        lost=[address for address,value in switches.items()
              if self._known(address) not in (None,value) and self._due(address)]
        late=now-self.begun_at<SETTLE_S
        # With another duration the command would not end on its own in time, or never.
        if not overtaken and (shown.remote and 0<shown.minutes<=DURATION_MIN or late) and not lost: return
        if not self._may_repeat():
            self.connection.fail('power_setpoint',POWER,'The device does not keep the command','readback_mismatch')
        for address in lost: self._forget(address)
        # Sent again, the command gets its time again.
        self.deviation=None

    def _end(self):
        """Let the device regulate itself again."""
        if self.active:
            # Off may later be what was shown before the command.
            if self.unseen and not self._shown().remote: self.behind.add(REMOTE)
            self._set(REMOTE,0)
            self.unseen=False
        self._forget_command()
        self.ended_at=monotonic()

    def _forget_command(self):
        self.active=self.charging=False
        self.setpoint=self.renewed_at=self.free_since=self.deviation=None

    def _foreign(self,shown):
        """Whether the command the device shows is one of another control.

        Commands and the release ask here, so that both treat the same ones as their own."""
        now,percents,before=monotonic(),self.percents,self.before
        while len(percents)>1 and now-percents[1][0]>=LOST_S: del percents[0]
        if not shown.remote: return False
        # Where another control was found, only the last power of this plugin proves that it has gone.
        if FOREIGN in self.held_settings:
            return not percents or (shown.percent,shown.minutes)!=(percents[-1][1],DURATION_MIN)
        known=shown.percent in [percent for _,percent in percents]
        if percents and now-self.started_at>=SETTLE_S:
            # The device may also have gone back to what it showed before the first command.
            return (not known and shown.percent!=before.percent
                    or shown.minutes>DURATION_MIN and shown.minutes!=before.minutes)
        # Nothing is known from before a restart, but others last longer.
        return not (known or shown.minutes==DURATION_MIN or bool(self.limits_held) and shown.minutes<DURATION_MIN)

    def _refuse(self):
        """Leave the battery to another control, which stays known until the release is complete."""
        if self.limits_held and FOREIGN not in self.held_settings:
            self.hold_limits(True,{**self.held_settings,FOREIGN:1})
        self.connection.fail('power_setpoint',POWER,'The battery is driven by another control','forcible_foreign')

    def _clear(self):
        """Another control has ended."""
        if FOREIGN in self.held_settings:
            self.hold_limits(True,{key:value for key,value in self.held_settings.items() if key!=FOREIGN})

    def _check_ready(self,max_age):
        """Without a command: whether the device takes one, and whether something else drives the battery."""
        now,connection=monotonic(),self.connection
        if self.active or self.checked_at is not None and now-self.checked_at<max_age: return
        version=connection.version()
        shown=connection.command()
        own=not self._foreign(shown)
        self.before=shown
        if self._due(GRID_CHARGING) and shown.grid_charging!=self._known(GRID_CHARGING):
            # Maybe switched by the user meanwhile.
            self._forget(GRID_CHARGING)
        if shown.remote:
            # The device may still show the last command, or it did not end it. The switch is not stored, so it is
            # written again now and then.
            if self.ended_at is not None and now-self.ended_at<SETTLE_S and own:
                if self._acknowledged(REMOTE)!=0 or now-self.sent[REMOTE][1]>=RENEW_S: self._set(REMOTE,0)
                return
            # From before a restart, from another address, or its end was not taken: it is replaced or ended.
            if own and self._may_repeat():
                if not self.limits_held: self._mark({})
                self.active,self.released=True,False
                return
            # Without this switch the rest has no effect.
            if connection.authority():
                if not own: self._refuse()
                connection.fail('power_setpoint_active',REMOTE,'The device does not end the command',
                                'readback_mismatch')
        if (shown.periods or connection.setting(PRIORITY)!=LOAD_FIRST
                or version>=OUTSIDE_SINCE and connection.setting(OUTSIDE)!=LOAD_FIRST):
            connection.fail('operating_mode',PRIORITY,'The inverter does not serve the house first','storage_mode')
        self._clear()
        self.checked_at=monotonic()

    def _watch(self,flow):
        """Note since when the battery power has not followed the command."""
        now,kind,target=monotonic(),None,self.setpoint
        # Nothing is known about a longer gap, e.g. an outage: the command may have ended meanwhile.
        if self.watched_at is not None and now-self.watched_at>2*RENEW_S: self.deviation=None
        self.watched_at=now
        if target is not None:
            # The share is that of the direction asked for: the other one is wrong at any power.
            least,greatest=(max(EFFECT_MARGIN_W,EFFECT_SHARE*max(0,way*target)) for way in (-1,1))
            if not min(0,target)-least<=flow.battery<=max(0,target)+greatest: kind='excess'
            elif self.charging and flow.battery>=IDLE_W: self.failures=0
            # A nearly full battery takes little power; that is no failure.
            elif self.charging and target>=EFFECT_MARGIN_W and (flow.soc is None or flow.soc<FULL_SOC): kind='idle'
        if self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,now)

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _charge(self,watts):
        """Charge the battery with ``watts``, from PV first and the rest from the grid."""
        message='The battery does not follow the charging command'
        if not self._deviates('idle',START_S) and not (self.charging and self._deviates('excess',EFFECT_S)):
            try: return self._command(watts,charging=True)
            except ModbusError as error:
                if not refused(error): raise
                message='The device refuses the charging command'
        self._end()
        # Control holds the charge instead until the next attempt, or until the integration is reloaded.
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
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
        elif -outgoing-TOLERANCE_W<=flow.battery<=incoming+TOLERANCE_W: return
        watts=max(-outgoing,min(incoming,surplus))
        wish,sign=abs(watts),1 if watts>0 else -1
        # When the device refuses it: the greatest power it took before, or none. The next command asks again.
        known,(tries,ask_at)=min(wish,self.taken[sign]),self.refusals[sign]
        asks=wish>known and now>=ask_at
        for amount in dict.fromkeys((wish if asks else known,known,0)):
            try: self._command(sign*amount)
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
            for known in (self.sent,self.shown): known.clear()
            self.renewed_at=self.deviation=None

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.identity()
        if self.latest is None or monotonic()-self.latest[0]>FRESH_S: self.latest=(monotonic(),connection.flow())
        flow=self.latest[1]
        if connection.state==FAULT: connection.fail('state',STATE,'The inverter reports a fault','storage_fault')
        if not self._same_device(): self._start_over()
        # Without the grid the device alone supplies the house; control pauses with the next reading.
        if connection.on_backup(): return self._end() if self.active else None
        # In a group of storages the need is this device's share of the common one.
        surplus=difference(flow.battery,flow.grid) if command.net_demand_w is None else -command.net_demand_w
        if flow.battery is None or surplus is None:
            connection.fail('battery',STATE,'No battery power or no grid meter','telemetry_missing',COUNT)
        self._check_ready(RENEW_S)
        self._watch(flow)
        if command.mode=='grid_charge' and command.charge_w>=STEP_W:
            return self._charge(command.charge_w)
        discharge=command.discharge_w if command.mode=='limits' else 0
        self._limit(flow,command.charge_w,discharge,surplus)

    def _start_over(self):
        """Another inverter took this address: nothing that was sent or remembered is about it."""
        self._forget_command()
        for known in (self.sent,self.shown,self.behind,self.touched,self.percents): known.clear()
        self.ended_at=self.checked_at=None
        self.hold_limits(False)

    # Release

    @plugin_operation('release')
    def _release(self,states):
        """End the command and give both stored switches back; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.released: return
        connection,own=self.connection,self._former()
        connection.identity()
        if not self._same_device():
            connection.fail('identity',SERIAL,'The switches to be given back are those of another inverter',
                            'device_identity',SERIAL_COUNT)
        connection.version()
        shown=self._shown()
        # Unknown former values: Growatt's default is off for both.
        former={address:own.get(address,0) for address in STORED if not own or SETTINGS[address] in self.held_settings}
        if self._foreign(shown):
            # Another control drives the battery and is left alone. Switches of this plugin wait until it has ended.
            present={GRID_CHARGING:shown.grid_charging,AUTHORITY:connection.authority()}
            if self.limits_held and any(present[address]!=value for address,value in former.items()):
                self._refuse()
            return self._end_release()
        # The mark cannot be read, and no command of this plugin is in effect.
        if self.limits_held is None and not shown.remote and not self.active and not self.sent:
            return self._end_release()
        # Where another control has just ended, its command is not ended once more.
        if FOREIGN in self.held_settings and not shown.remote: self._forget_command()
        elif self._acknowledged(REMOTE)!=0:
            self.active=True
            self._end()
        # An own 1 for remote control was never changed.
        if former.get(AUTHORITY): del former[AUTHORITY]
        pending=[address for address,value in former.items() if self._acknowledged(address)!=value]
        # One write of the day is left for taking over again; the rest of the release waits until it is allowed.
        if pending and not self._room(len(pending)+1):
            connection.fail(SETTINGS[pending[0]],pending[0],'Written too often today','readback_mismatch')
        # Written since the last release, or maybe shortly before a restart.
        recent=pending if monotonic()-self.started_at<SETTLE_S else self.touched
        for address in pending:
            if address in recent and self._now(address)==former[address]: self.behind.add(address)
            self._set(address,former[address])
        self._await_former({REMOTE:0,**former})
        self._end_release()

    def _now(self,address):
        """A switch as the device shows it at this moment."""
        return self.connection.authority() if address==AUTHORITY else self.connection.certain(address,1)[0]

    def _end_release(self):
        self._forget_command()
        # The powers sent stay known: a late display may go on showing them.
        for known in (self.sent,self.shown,self.behind,self.touched): known.clear()
        self.checked_at=None
        self.returns=0
        self.released=True
        if self.limits_held: self.hold_limits(False)

    def _await_former(self,former):
        """Until the device shows its former switches, they stay remembered and the release is not complete."""
        deadline=monotonic()+CONFIRM_S
        while late:=[address for address,value in former.items()
                     if self._now(address)!=value or address in self.behind and not self._due(address)]:
            if monotonic()<deadline: continue
            # After that it is only reported: the user may have changed the switch meanwhile.
            if self.returns<ATTEMPTS-1 and any(self._due(address) for address in late):
                self.returns+=1
                for address in late: self._forget(address)
            self.connection.fail(SETTINGS[late[0]],late[0],'The device does not show its former settings yet',
                                 'readback_mismatch')


PLUGINS=(GrowattModbus,)
