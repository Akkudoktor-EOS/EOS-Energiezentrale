"""M-TEC Energy Butler GEN3 and inverters of the same make (Solinteg MHT/MHS, Wattsonic Li-HV GEN3, Sunways STH GEN3)
over Modbus TCP.

Registers, units and signs are those of Solinteg's "Hybrid Inverter Modbus Register Table" V00.19; its numbers are the
addresses on the wire. Signs and measurements agree with evcc (MIT, https://github.com/evcc-io/evcc) and
https://github.com/wills106/homeassistant-solax-modbus (Apache-2.0); how a charge from the grid is started follows
https://github.com/sixuniform/YOUEMS (Apache-2.0).

Control (off by default) leaves self-consumption to the inverter and only lowers its two limits for the battery
current. The inverter keeps them until they are changed (see ``_transport/kept_settings.py``).

Charging from the grid (off by default as well) needs the mode "EMS battery control". It has NO time limit in the
device: when Home Assistant fails meanwhile, the battery goes on charging until it is full, and the charge is ended
when Home Assistant is back. The mode is stored for good, so it is changed only a few times a day.
"""
from collections import deque
from dataclasses import replace
from functools import partial
from math import floor, inf
from time import monotonic, sleep
from typing import NamedTuple
from zlib import crc32

from ._transport.kept_settings import DEVICE, REPEATS, KeptSettings
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters, plugin_operation,
)

# The radio module stops answering for some seconds now and then.
TIMEOUT_S = 10
# Rated power (W) and largest battery current (A) by the model code (10008), as the maker names the models.
MODELS = {0x1E00: (4000, 25), 0x1E01: (5000, 25), 0x1E02: (6000, 25), 0x1E03: (8000, 25), 0x1E04: (10000, 25),
          0x1E05: (12000, 25), 0x1E06: (10000, 40), 0x1E07: (12000, 40), 0x1E08: (15000, 40), 0x1E09: (20000, 40),
          0x1F02: (4200, 30), 0x1F04: (5000, 30), 0x1F05: (6000, 30), 0x1F06: (7000, 30), 0x1F07: (8000, 30),
          0x1F08: (3000, 30), 0x1F09: (3600, 30),
          0x2000: (25000, 100), 0x2001: (30000, 100), 0x2002: (36000, 100), 0x2003: (40000, 100), 0x2004: (50000, 100)}
# High bytes of the code of later series: their measurements lie in the same place, nothing is known about control.
READ_ONLY = (0x20, 0x28, 0x29, 0x2A, 0x2B, 0x2C)

# Measurements in the blocks they are read in, each as (first, count). The date before the working state tells an empty
# answer from "waiting".
SERIAL, MODEL, DATE, STATE = (10000, 8), 10008, 10100, 10105
PLANT, GRID, AC, SOLAR = (11000, 30), 11000, 11016, 11028
FAULTS, METER_LOST, BATTERY_LOST = 18000, 1<<2, 1<<3
OUTPUT, BACKUP, VOLTAGE, DIRECTION, POWER = (30230, 30), 30230, 30254, 30256, 30258
# House load as the inverter counts it: AC side less meter and backup output.
CAPACITY, LOAD = 32007, 31306
BATTERY, SOC, BATTERY_STATE, CHARGE_AMPS, DISCHARGE_AMPS = (33000, 24), 33000, 33002, 33021, 33023
WAITING, ON_GRID, FAULT, UPDATE, OFF_GRID = 0, 2, 3, 4, 5
# States of the battery management in which it works: normal, warning.
READY = (2, 3)

# Settings: mode; role in a parallel system; battery power (10 W, discharging positive), largest output and input
# at the AC side (10 W) and priority of the battery over PV in the mode for a charge; lowest state of charge; limits
# of the battery current (0.1 A), which lie between two voltages.
MODE, PARALLEL, SETPOINT, MAX_OUTPUT, MAX_INPUT, PRIORITY, MIN_SOC = 50000, 50010, 50207, 50208, 50209, 50210, 52503
LIMITS_BLOCK, MAX_CHARGE, MAX_DISCHARGE = (52600, 4), 52601, 52603
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
GENERAL, BATTERY_CONTROL = 0x0101, 0x0303
NO_VALUE = 0xFFFF

# Settings that this plugin does not change are read this often.
SETTINGS_MAX_AGE_S = 60
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# The device may show a written value late: a charge waits this long for it.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
# Smaller changes are not worth a write. The limit is a current: when only the voltage has changed, it stays until the
# power is off by DRIFT_SHARE.
STEP_W, DRIFT_SHARE = 100, .1
# What the battery can take changes with its voltage. A limit just below that is none: it is not set above the first
# share, and one that is set is lifted above the second.
FULL_SHARES = (.85, .95)
# In a group of storages the share of a surplus changes all the time. Its limit gets this much more room, at least in W
# and as a share, so that it neither cuts off PV nor is written anew each time.
ROOM_W, ROOM_SHARE = 200, .2
# The battery may exceed a limit by this much before that counts, and a charge by this share in addition.
EFFECT_MARGIN_W, EXCESS_SHARE = 300, .1
# Close to its lowest state of charge the inverter charges the battery on its own, whatever the limits say.
RESERVE_SOC = 10
# A charge from the grid without effect: the pause before it is tried again, and how often in a row; how many a day,
# each of which writes the stored mode twice.
RETRY_S = 900
ATTEMPTS = 3
RARELY_S = 6*3600
STARTS_PER_DAY = 5
DAY_S = 86400
IDLE_W = 100
FULL_SOC = 95
# Powers above this say for sure in which direction they flow.
SIGN_W = 300
# No battery of these inverters has a voltage outside this range (V).
VOLTS = (30, 1000)
# Above the codes of all models: a number of a device that is made of its serial number.
NUMBERED = 1<<32
# Beside the settings of the user: a charge has begun, and the device may still show its settings.
CHARGED = 'charge'
# A battery that allows less than this share of what the inverter can do is probably cold, full or empty at the moment.
LIKELY_SHARE = .5


def u32(data,register):
    """An unsigned value, high word first."""
    return data[register]<<16 | data[register+1]


def s32(data,register):
    value=u32(data,register)
    return value-(1<<32) if value>>31 else value


def s16(word):
    return word-(word>>15<<16)


def wanted_limits(command):
    """The charging and discharging power a command allows (W), and whether the former is a share of a surplus.

    In a group of storages both follow the present need of the house. What covers all that this storage has to deliver
    is no limit then. For charging the need is told for the whole group, so that such a share cannot be told apart.
    """
    charge,discharge=command.charge_w,0 if command.mode in ('block_discharge','grid_charge') else command.discharge_w
    need=command.net_demand_w
    if need is None: return charge,discharge,False
    if 0<need<=discharge+1: discharge=inf
    if 0<-need<=charge+1: charge=inf
    return charge,discharge,need<0


class Sample(NamedTuple):
    """Measurements of one moment; battery power with charging positive, grid power with import positive."""
    taken: float
    ready: bool
    soc: float | None
    watts: int | None
    volts: float
    #: What the battery allows at present for charging and for discharging (A); 0 where it does not say.
    allowed: tuple
    values: dict
    backup: int

    @property
    def takes_none(self):
        """True when the battery allows no current for charging at present, but one for discharging."""
        return not self.allowed[0] and self.allowed[1]>0


class MtecConnection(ModbusDevice):
    def __init__(self,values):
        unit=values['unit_id']
        # The network module answers as 252 or 255, which are no addresses on a serial line.
        super().__init__({**values,'unit_id':1 if 247<unit<=255 and unit==int(unit) else unit},timeout=TIMEOUT_S)
        self.client.unit=int(unit)
        self.code=self.model=self.serial=self.sample=None
        # Model and serial number of the last device.
        self.device=None
        # What the working state said last on the supply, and whether that was in the last answer.
        self.supply=None
        self.told=False
        # First registers of the blocks that have been answered, and of those that had content.
        self.settings,self.answered,self.filled={},set(),set()

    def identify(self):
        self.settings.clear()
        self.filled={PLANT[0],LIMITS_BLOCK[0],MODE,MODEL}
        # After an empty answer it is still the former one.
        self.code=self.block((MODEL,1),'identity')[MODEL]
        self.model=MODELS.get(self.code)
        if self.model is None and self.code>>8 not in READ_ONLY:
            self.fail('identity',MODEL,'Expected an M-TEC Energy Butler GEN3 or an inverter of the same make',
                      'device_identity')
        # Asked for every time: without it the release may have to wait.
        self.absent.discard(SERIAL[0])
        words=self.optional(self.holdings,*SERIAL,'identity')
        # None when it is refused; empty may also be an empty answer.
        self.serial=None if words is None else b''.join(word.to_bytes(2,'big') for word in words).strip(b'\0 ')
        code,serial=self.device or (None,None)
        if code not in (None,self.code) or serial and self.serial and serial!=self.serial:
            # Another inverter: what the former one lacked or said does not count.
            self.absent.clear()
            self.sample=self.supply=None
        self.device=(self.code,self.serial or serial)

    def identified_since(self,since):
        """Ask at ``since`` or later who it is: a network module may have been moved to another inverter."""
        self.identity()
        if self.identified_at<since:
            self.identify()
            self.identified_at=monotonic()

    def block(self,registers,stage):
        """Registers by their number; zeros only, where there was content before, are an empty answer."""
        first,count=registers
        words=self.ask(self.holdings,first,count,stage)
        if any(words): self.filled.add(first)
        elif first in self.filled: self.unread(stage,first,count)
        return dict(zip(range(first,first+count),words))

    def ask(self,read,first,count,stage):
        """Registers every device has; one that refuses them now, e.g. without its battery, may answer again."""
        try: words=read(first,count,stage)
        except ModbusError as error:
            if getattr(error,'exception_code',None) is None or first not in self.answered: raise
            raise ModbusReadError(str(error),reason='invalid_response') from error
        self.answered.add(first)
        return words

    def optional(self,read,address,count,stage):
        return self.ask(partial(super().optional,read),address,count,stage)

    def setting(self,address,stage,since):
        """A setting that this plugin does not change, read at ``since`` or later."""
        known=self.settings.get(address)
        if known is None or known[1]<since:
            known=self.settings[address]=(self.block((address,1),stage)[address],monotonic())
        return known[0]

    def running_state(self):
        """The working state; None for an empty answer."""
        words=self.optional(self.holdings,DATE,STATE-DATE+1,'running_state')
        # Not every firmware may answer for the registers in between.
        if words is None: words=self.holdings(STATE,1,'running_state')
        return words[-1] if any(words) else None

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.problems.clear()
        self.told=False
        self.identity()
        # First, so that a measurement that fails does not hold up a report of backup operation.
        state=self.running_state()
        if state==OFF_GRID: self.supply='backup'
        elif state==ON_GRID: self.supply='grid'
        # Waiting for the grid is no off-grid operation, which has a state of its own: a report "grid" goes on to count.
        # A check, a fault or an update say nothing on the grid.
        self.told=state in (ON_GRID,OFF_GRID) or state==WAITING and self.supply=='grid'
        plant,output=self.block(PLANT,'telemetry'),self.block(OUTPUT,'telemetry')
        battery=self.block(BATTERY,'telemetry')
        faults=self.ask(self.holdings,FAULTS,2,'faults')[1]
        soc=watts=None
        # Without a battery its voltage is 0.
        volts=output[VOLTAGE]/10
        if not VOLTS[0]<=volts<=VOLTS[1]: volts=0
        if volts and not faults & BATTERY_LOST:
            if any(battery.values()): soc=bounded(battery[SOC]/100,0,100)
            watts=bounded(-s32(output,POWER),-1000000,1000000)
            if watts is not None and abs(watts)>=SIGN_W and output[DIRECTION]!=(watts>0):
                watts=None
                for key in ('battery_charge','battery_discharge'): self.problem(key,POWER,2,reason='sign_conflict')
        if soc is None: self.problem('battery_soc',SOC)
        solar,ac=bounded(u32(plant,SOLAR),0,1000000),bounded(s32(plant,AC),-1000000,1000000)
        if None not in (solar,ac,watts): ac+=self.backup_beside(ac,solar-watts,s32(output,BACKUP))
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=None if faults & METER_LOST else bounded(-s32(plant,GRID),-1000000,1000000)
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if house is None:
                missing=ac is None or grid is None
                self.problem('house_total',AC,2,reason='not_reported' if missing else 'out_of_range')
        for key,register,age in (('solar',SOLAR,45),('inverter_ac',AC,120),('grid',GRID,45)):
            if values.get(key,0) is None: self.problem(key,register,2,age)
        if watts is None:
            for key in ('battery_charge','battery_discharge'):
                if key not in self.problems: self.problem(key,POWER,2)
        # Without an answer on its state the device does not count as healthy.
        ready=(battery[BATTERY_STATE] in READY and state is not None and state not in (FAULT,UPDATE,OFF_GRID)
               and None not in (soc,watts))
        self.sample=Sample(monotonic(),ready,soc,watts,volts,
                           (battery[CHARGE_AMPS]/10,battery[DISCHARGE_AMPS]/10),values,s32(output,BACKUP))
        return self.sample

    @staticmethod
    def backup_beside(ac,source,backup):
        """The power of the backup output, if the AC power does not contain it; 0 if it does.

        The maker does not say so, and an owner has seen more power at the backup output than at the AC side. What PV
        and battery deliver decides: it has to go somewhere, apart from some losses."""
        return backup if backup>IDLE_W and source-ac>backup/2+abs(source)*.05+50 else 0

    def recent(self,since=0):
        """The measurements of this cycle, but read at ``since`` or later."""
        if self.sample is None or self.sample.taken<max(since,monotonic()-SAMPLE_MAX_AGE_S): self.read()
        return self.sample

    def check_ready(self,sample):
        """Fail while the battery must not be commanded. That may pass, so control pauses as for a missing answer."""
        if not sample.ready:
            self.sample=None
            self.fail('telemetry',STATE,'The battery is not ready','invalid_response',error=ModbusReadError)

    def lowest_soc(self):
        return self.setting(MIN_SOC,'lowest_soc',monotonic()-SETTINGS_MAX_AGE_S)/10

    def command(self,address,words):
        """Write settings (FC16) without reading them back."""
        self._request(MtecSettings.SETTINGS[address],address,len(words),lambda: self.client.send(address,words))

    def check_controllable(self,since):
        """Refuse to write where nothing is known about it: another series, or a parallel system."""
        self.identified_since(since)
        if self.model is None: self.fail('remote_control',MODEL,'This model can only be read','control_unsupported')
        first=PARALLEL not in self.settings
        role=self.setting(PARALLEL,'parallel_system',since)
        # 0 is a single inverter, but an empty answer looks the same.
        if first and not role: role=self.block((PARALLEL,1),'parallel_system')[PARALLEL]
        if role:
            self.fail('remote_control',PARALLEL,'A parallel system cannot be controlled','remote_control_unsupported')


class MtecSettings(KeptSettings):
    """What this plugin changes: the mode and the settings of a charge, and the limits of the battery current."""
    SETTINGS={MODE:'operating_mode',SETPOINT:'power_setpoint',MAX_OUTPUT:'max_output_power',
              MAX_INPUT:'max_input_power',PRIORITY:'battery_priority',MAX_CHARGE:'max_charge_current',
              MAX_DISCHARGE:'max_discharge_current'}
    RANGES={**dict.fromkeys(SETTINGS,range(0x10000)),MODE:range(1,NO_VALUE),**dict.fromkeys(LIMITS,range(NO_VALUE))}
    # A charge from the grid that nobody knows about any more is not the user's either.
    BLOCKS={MODE:(BATTERY_CONTROL,),**dict.fromkeys(LIMITS,(0,))}
    CHARGE=(SETPOINT,MAX_OUTPUT,MAX_INPUT,PRIORITY)
    # A command ends with the first refusal. Without the mode for a charge the block of the discharge counts most.
    GROUPS=(MODE,),(MAX_DISCHARGE,),CHARGE,(MAX_CHARGE,)
    STAGE='battery_limits'
    # Data loggers have been seen to be minutes behind.
    SETTLE_S=360

    def __init__(self,driver,connection):
        super().__init__(driver,connection)
        # Whether the device has the settings for a charge, once it has shown them.
        self.chargeable=False
        # When the mode for a charge was written during the last day.
        self.starts=deque()

    def read(self,since):
        connection=self.connection
        mode=connection.block((MODE,1),self.SETTINGS[MODE])
        first,count=SETPOINT,len(self.CHARGE)
        words=connection.optional(connection.holdings,first,count,self.SETTINGS[SETPOINT])
        # The device has shown them before, today or before a restart, and they are the user's.
        if words is None and self.driver.limits_held and (
                self.chargeable or any(self.own()[address] for address in self.CHARGE)):
            connection.absent.discard(first)
            connection.unread(self.SETTINGS[SETPOINT],first,count)
        self.chargeable=words is not None
        # They may all be 0, but an empty answer looks the same.
        if words is not None and not any(words):
            words=connection.holdings(first,count,self.SETTINGS[SETPOINT])
            if not any(words) and any(map(self.expected,self.CHARGE)):
                connection.unread(self.SETTINGS[SETPOINT],first,count)
        limits=connection.block(LIMITS_BLOCK,self.STAGE)
        # Settings the device does not have are never changed.
        return {**mode,**dict(zip(self.CHARGE,words or [0]*count)),**{address:limits[address] for address in LIMITS}}

    def expected(self,address):
        """What the device should have: the value last sent, or while that is unknown the one of the user."""
        known=self.settings.get(address)
        return self.own()[address] if known is None or known.sent is None else known.sent

    def mark_charge(self,words):
        """Remember across a restart that a charge has begun, before its first setting is sent.

        Only then the device can show one of this plugin. It is forgotten once the device shows the user's settings.
        """
        if CHARGED not in self.driver.held_settings and any(
                word!=self.own()[address] for address,word in words.items() if address not in LIMITS):
            self.driver.hold_limits(True,{**self.driver.held_settings,CHARGED:1})

    def confirm(self,now):
        super().confirm(now)
        held=self.driver.held_settings
        if CHARGED in held and self.settings and all(
                known.sent==self.own()[address] and not known.maybe and not known.inherited
                for address,known in self.settings.items() if address not in LIMITS):
            self.driver.hold_limits(True,{name:value for name,value in held.items() if name!=CHARGED})
            super().confirm(now)

    def write(self,words):
        charge=words.get(MODE)==BATTERY_CONTROL
        if charge:
            self.check_starts()
            self.starts.append(monotonic())
        first,last=min(words),max(words)
        if first==SETPOINT and not self.chargeable: return
        # Those in between have been left out because they are set already.
        values=[words.get(address,self.settings[address].sent) for address in range(first,last+1)]
        self.mark_charge(words)
        try: self.connection.command(first,values)
        except ModbusError as error:
            # An answer that gets lost may have cost two writes.
            if charge and not refused(error): self.starts.append(monotonic())
            raise
        finally:
            # What was set before the mode does not count in it.
            if charge: self.settings.update({address: replace(known,sent=None,maybe=known.maybe | {known.sent})
                                             for address,known in self.settings.items() if address in self.CHARGE})

    def check_starts(self):
        while self.starts and monotonic()-self.starts[0]>=DAY_S: self.starts.popleft()
        if len(self.starts)>=STARTS_PER_DAY:
            raise GridChargeUnavailable('The stored mode has been changed often enough today')

    def refused(self,error):
        return refused(error)

    def possible(self,address,word,own):
        rated=self.connection.model[0]//10
        if address in LIMITS: return word<=own[address]
        if CHARGED not in self.driver.held_settings: return False
        around=self.around(rated)
        # The power is not remembered, so any charge counts. Once this one is ended, the device can only show all of it
        # late, and a setpoint without the mode has no effect, whoever it is from.
        if address==SETPOINT:
            return -word & 0xFFFF<=rated and (self.settings[address].sent!=own[address]
                                              or self.shown[MODE]!=BATTERY_CONTROL
                                              or all(self.shown[key]==value for key,value in around.items()))
        return word=={MODE:BATTERY_CONTROL,**around}[address]

    @staticmethod
    def around(rated):
        """What a charge needs beside its power: as much from the grid as the inverter can take, and PV first."""
        return {MAX_OUTPUT:rated,MAX_INPUT:-rated & 0xFFFF,PRIORITY:0}

    def device(self,since):
        """A number for the device: its serial number, or the model of one that does not tell any."""
        self.connection.check_controllable(since)
        serial,known=self.connection.serial,self.driver.held_settings.get(DEVICE)
        # What was noted decides which of them counts; a serial number that is missing now tells nothing.
        if not serial if known is None else known<NUMBERED: return self.connection.code
        if not serial: self.connection.unread('identity',*SERIAL)
        return NUMBERED | crc32(serial)

    def adopt(self,own,foreign,shown):
        own={**own,**foreign}
        if shown[MODE]==BATTERY_CONTROL and SETPOINT in foreign:
            # Another control uses the mode with its own power: it keeps all of it. With any other setting changed the
            # charge is still that of this plugin.
            for address in (MODE,*self.CHARGE):
                own[address]=shown[address]
                self.settings[address]=replace(self.settings[address],sent=shown[address],maybe=frozenset())
        return own

    def users(self):
        """The settings of the user: those remembered, or without any those in the device."""
        return self.own() if self._usable() else self._shown(monotonic()-self.MAX_AGE_S)

    def without_charge(self,own):
        return {address:own[address] for address in (MODE,*self.CHARGE)}

    def ending(self):
        """True while the device may still be in the mode for a charge that has been ended."""
        if not self.driver.limits_held or not self.settings: return False
        mode=self.settings[MODE]
        return mode.inherited or BATTERY_CONTROL in mode.maybe

    def stuck(self):
        """True when the device goes on showing the mode for a charge after all repetitions."""
        mode=self.settings[MODE]
        return self.ending() and mode.repeats>=REPEATS and monotonic()-mode.at>=self.SETTLE_S

    def wait(self,address,word):
        """Wait a moment for the device to show ``word``; False when it does not."""
        deadline=monotonic()+CONFIRM_S
        while self._shown(monotonic())[address]!=word:
            if monotonic()>=deadline: return False
            sleep(CONFIRM_STEP_S)
        return True


class MtecModbus(BatteryDriver):
    info=PluginInfo('mtec_modbus','M-TEC Energy Butler GEN3, Solinteg, Wattsonic, Sunways / Modbus TCP','battery')
    configuration=connection_fields(255)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=MtecConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        self.limits=MtecSettings(self,self.connection)
        # Register -> a limit and the power it was calculated for.
        self.meant={}
        # When the supply was last told.
        self.supply_at=None
        # Attempts to charge from the grid without effect, and when the next one is allowed.
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        value=words[0]
        if address in LIMITS: value/=10
        elif address in (SETPOINT,MAX_OUTPUT,MAX_INPUT): value=s16(value)*10
        self.written(MtecSettings.SETTINGS[address],value)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    def close(self):
        self.client.close()

    def _read(self,states,now):
        opened=self.client.opened
        try: sample=self.connection.read()
        except OSError as error:
            # The settings have registers of their own. Without a connection there is nothing to compare.
            if self.client.connected or self.client.opened!=opened: self.limits.confirm(now)
            return supply_alone(self,error,self._supply(now),now)
        self._watch(sample)
        self.limits.confirm(now)
        def stamp(value): return None if value is None else now
        charge,discharge=(None,None) if sample.watts is None else (max(0,sample.watts),max(0,-sample.watts))
        return BatteryReading(sample.soc,charge,discharge,stamp(sample.soc),stamp(charge),stamp(discharge),
                              {key:Measurement(value,stamp(value)) for key,value in sample.values.items()},
                              self._supply(now))

    def _supply(self,now):
        """The last report on the supply; its time is that of the reading in which it was told."""
        if self.connection.told: self.supply_at=now
        supply=self.connection.supply
        return PowerSupplyReading(supply,self.supply_at) if supply and self.supply_at else None

    def nameplate(self):
        """Size and maximum powers of the battery and whether the inverter measures the grid."""
        connection=self.connection
        try:
            sample=connection.read()
            size=connection.optional(connection.holdings,CAPACITY,2,'battery_size')
            powers=(None,None)
            if connection.model and sample.volts:
                # What the battery allows at the moment falls when it is cold, full or empty, but not always for both
                # directions alike: the larger one is closest to its rating. Little power is left to the user to enter.
                rated,amps=connection.model
                power=min(rated,sample.volts*min(amps,max(sample.allowed)))
                if power>=min(rated,sample.volts*amps)*LIKELY_SHARE: powers=(floor(power),)*2
            return BatteryNameplate((size[0]<<16 | size[1]) or None if size else None,*powers,hybrid=True,
                                    grid_meter=self._metered(sample) or None)
        finally: self.client.close()

    def _metered(self,sample):
        """True when the measurements prove a grid meter and the sign of its power."""
        # Exactly 0 W may also be an inverter without a meter, and a house below 0 W one that is turned.
        grid,house=sample.values.get('grid'),sample.values.get('house_total')
        if not grid or house is None: return False
        words=self.connection.optional(self.connection.holdings,LOAD,2,'grid_meter')
        if words is None: return True
        # The house the inverter reports has to fit better than with the other sign.
        load=s32(dict(zip((LOAD,LOAD+1),words)),LOAD)+sample.backup
        return abs(grid)>=SIGN_W and abs(house-2*grid-load)>abs(house-load)+abs(grid)

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,(rated,amps)=self.connection.recent(),self.connection.model
        # Without a voltage the battery does not count as ready.
        if not sample.volts: self.connection.check_ready(sample)
        return {address:floor(min(rated,sample.volts*min(own[address]/10,amps,allowed or amps)))
                for address,allowed in zip(LIMITS,sample.allowed)}

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the user's limits allow; None for a series that is only read."""
        self.connection.identity()
        if self.connection.model is None: return None
        most=self._maximum(self.limits.users())
        # The limits are not calculated with 0 A, as that may end any time, but nothing is to be expected of it.
        return tuple(most[address] if amps else 0 for address,amps in zip(LIMITS,self.connection.recent().allowed))

    @property
    def charging(self):
        """Power of a charge from the grid as last acknowledged (W); None without one, and while it is unknown."""
        word=self.limits.limit(SETPOINT)
        return None if word is None or self.limits.limit(MODE) is None else -s16(word)*10

    def _watch(self,sample):
        """Note whether the battery power does not follow the command."""
        watts,charging=sample.watts,self.charging
        if watts is None: return self.limits.watch(None)
        if charging is not None:
            excess=watts>charging*(1+EXCESS_SHARE)+EFFECT_MARGIN_W
            follows=not excess and watts>=min(IDLE_W,charging/2)
            if follows: self.failures=0
            # A nearly full battery takes little power, a cold one none; that is no failure, but discharging it is.
            # Only too much power may take its time to come down.
            return self.limits.watch(excess or not follows and (
                watts<=-IDLE_W or (sample.soc or 0)<FULL_SOC and not sample.takes_none),watts if excess else None)
        def beyond(address,watts):
            limit=self.limits.limit(address)
            return limit is not None and watts>limit*sample.volts/10+EFFECT_MARGIN_W
        known=self.connection.settings.get(MIN_SOC)
        refills=(sample.soc or 0)<=(known[0]/10 if known else 0)+RESERVE_SOC
        # In self-consumption no charge comes from the grid: with one, that of this plugin has not ended.
        goes_on=self.limits.ending() and min(watts,sample.values.get('grid') or 0)>EFFECT_MARGIN_W
        self.limits.watch(beyond(MAX_DISCHARGE,-watts) or not refills and (goes_on or beyond(MAX_CHARGE,watts)),
                          watts)

    def _command(self,want):
        """Write what ``want(own)`` says to an inverter that may be commanded."""
        asked=0

        def check(since):
            nonlocal asked
            asked=since
            self.connection.check_controllable(since)

        def wanted(own):
            # Before a write the measurements are read again as well: by now the grid may have failed.
            self.connection.check_ready(self.connection.recent(asked))
            self._check_own(own)
            return want(own)
        self.limits.command(check,wanted)

    def _check_own(self,own):
        """Refuse to command an inverter that something else controls, or that does not regulate on its own."""
        around=self.limits.around(self.connection.model[0]//10)
        if own[MODE]==BATTERY_CONTROL and all(own[key]==word for key,word in around.items()):
            # Not the user's, e.g. when nothing is remembered after a new address: a charge of this plugin looks so.
            self.connection.fail('operating_mode',MODE,'The mode for a charge is set, but the former one is unknown',
                                 'battery_limits_invalid')
        if own[MODE]!=GENERAL:
            self.connection.fail('operating_mode',MODE,'The inverter does not regulate self-consumption',
                                 'forcible_foreign' if own[MODE]==BATTERY_CONTROL else 'storage_mode')
        for address in LIMITS:
            if not own[address]:
                self.connection.fail(self.limits.STAGE,address,'This limit is set to 0 in the inverter',
                                     'battery_limits_invalid')

    # Charging from the grid

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt."""
        self.failures+=1
        self.retry_at=monotonic()+(RETRY_S if self.failures<ATTEMPTS else RARELY_S)
        self._end_charge()
        raise GridChargeUnavailable(message)

    def _end_charge(self):
        """Back to self-consumption and to the former settings, whatever the state of the battery."""
        self.limits.watch(False)
        if self.limits_held and not self.limits.returned():
            try: self.limits.command(lambda since: None,self.limits.without_charge)
            except ModbusError as error:
                # Tried again with the next command.
                if not refused(error): raise

    def _charge(self,command):
        """Charge the battery from PV and the grid."""
        limits=self.limits

        def power(own):
            mode=limits.settings[MODE]
            if mode.sent==BATTERY_CONTROL and not mode.maybe and limits.shown[MODE]==GENERAL:
                self.connection.fail('operating_mode',MODE,'Something else has ended the charge','forcible_foreign')
            watts,before=min(self._maximum(own)[MAX_CHARGE],floor(command.charge_w)),self.charging
            # Less is set at once: the limit of the grid connection may ask for it.
            if before is not None and 0<=watts-before<STEP_W: watts=before
            # The limit of the user for charging holds for a commanded charge as well.
            return {SETPOINT:-(watts//10) & 0xFFFF,**limits.around(self.connection.model[0]//10),
                    MAX_CHARGE:own[MAX_CHARGE]}

        def charge(own):
            # The mode is stored for good: not again for a battery that does not follow.
            return power(own) if limits.limit(MODE)==limits.shown[MODE] else {**power(own),MODE:BATTERY_CONTROL}
        try:
            if limits.limit(MODE)!=BATTERY_CONTROL:
                limits.check_starts()
                # What was noted under the limits says nothing about the charge.
                limits.watch(False)
                self._clear_setpoint()
                if not limits.chargeable:
                    self.grid_charge=False
                    raise GridChargeUnavailable('The device has no settings for a charge')
                # First without the mode, so that no former setpoint takes effect with it.
                self._command(power)
            self._command(charge)
            if limits.settings[SETPOINT].sent is None:
                # The mode has just been written, for the first time or again: what was set before does not count.
                limits.wait(MODE,BATTERY_CONTROL)
                self._command(charge)
        except GridChargeUnavailable:
            if len(limits.starts)>=STARTS_PER_DAY: self.retry_at=limits.starts[0]+DAY_S
            self._end_charge()
            raise
        except ModbusError as error:
            if error.reason=='readback_mismatch':
                self._give_up_charging('The battery does not follow the charging command')
            if refused(error): self._give_up_charging('The device refuses the charging command')
            raise

    def _clear_setpoint(self):
        """Set a battery power that somebody has left in the device to 0: it would take effect with the mode.

        Without the mode it has no effect. It is not given back, so that the end of a charge always writes 0."""
        limits,clock=self.limits,monotonic()
        self.connection.check_controllable(clock)
        shown=limits._shown(clock)
        word,known=shown[SETPOINT],limits.settings.get(SETPOINT)
        own=known is not None and (word in known.maybe or word==limits.limit(SETPOINT))
        if shown[MODE]!=GENERAL or not word or own: return
        self.connection.command(SETPOINT,[0])
        if not limits.wait(SETPOINT,0):
            self._give_up_charging('The device shows a former battery power, which would take effect')

    # Limits

    def _word(self,address,own,watts,most,shared=False):
        """The limit for ``watts``, in 0.1 A; ``most``: what can flow at present anyway."""
        before,volts=self.limits.limit(address),self.connection.recent().volts
        if shared and watts:
            room=max(ROOM_W,watts*ROOM_SHARE)
            if before and watts<=before*volts/10<=watts+2*room: return before
            watts+=room
        if watts>=most*FULL_SHARES[before is not None]: return own[address]
        word=min(own[address],floor(watts*10/volts))
        limit,meant=self.meant.get(address,(None,0))
        if before and word and before==limit:
            unchanged=abs(watts-meant)<STEP_W
            if abs(word-before)*volts/10<(max(STEP_W,watts*DRIFT_SHARE) if unchanged else STEP_W): return before
        self.meant[address]=word,watts
        return word

    def _lower(self,watts):
        """End or lower a charge: that is allowed whatever the state of the battery."""
        charging=self.charging
        if watts<STEP_W: self._end_charge()
        elif charging is not None and watts<charging:
            self.limits.command(lambda since: None,lambda own: {SETPOINT:-(watts//10) & 0xFFFF})

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.identity()
        if connection.model is None: connection.check_controllable(monotonic()-SETTINGS_MAX_AGE_S)
        sample=connection.recent()
        if not sample.ready:
            self._lower(floor(command.charge_w) if charging else 0)
            connection.check_ready(sample)
        connection.lowest_soc()
        if charging and min(self._maximum(self.limits.users())[MAX_CHARGE],command.charge_w)>=STEP_W:
            if self.limits.limit(MODE)!=BATTERY_CONTROL and sample.takes_none:
                raise GridChargeUnavailable('The battery takes nothing at the moment, e.g. in the cold')
            return self._charge(command)
        charge,discharge,shared=wanted_limits(command)

        def wanted(own):
            most=self._maximum(own)
            # With the former settings of a charge: this may be its end.
            return {**own,MAX_CHARGE:self._word(MAX_CHARGE,own,charge,most[MAX_CHARGE],shared),
                    MAX_DISCHARGE:self._word(MAX_DISCHARGE,own,discharge,most[MAX_DISCHARGE])}
        if self.charging is not None: self.limits.watch(False)
        self._command(wanted)
        # In the mode for a charge the battery stands still.
        if self.limits.stuck():
            connection.fail('operating_mode',MODE,'The mode for a charge does not end','readback_mismatch')

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's settings; without a command of this plugin nothing is written."""
        self.limits.give_back()
        self.limits.watch(False)


PLUGINS=(MtecModbus,)
