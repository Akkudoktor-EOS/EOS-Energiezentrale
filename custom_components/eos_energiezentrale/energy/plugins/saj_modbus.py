"""SAJ hybrid inverters (H2, HS2, HS3; also sold as Ampere.StoragePro) over Modbus TCP.

Registers and signs of the H2 family agree in evcc (MIT, https://github.com/evcc-io/evcc),
https://github.com/stanus74/home-assistant-saj-h2-modbus (MIT) and OpenAmpere (MIT,
https://github.com/Gr33ndev/OpenAmpere); how a charge from the grid is started and ended follows OpenAmpere. Those of
the HS3 are from SAJ's "HS3 Communication Protocol" V1.3 and https://github.com/Counterphase-Labs/ha-saj-local (MIT).

Control (off by default, H2 family only) leaves self-consumption to the inverter and only lowers its two power limits.
The inverter keeps them until they are changed (see ``_transport/kept_settings.py``).

Charging from the grid (off by default as well) uses the last charge slot of the inverter for a quarter of an hour at a
time: when Home Assistant fails, the charge ends with the slot. The slot would come back every week, so it is given
back as well. SAJ does not say whether settings are stored for good; they are written as if they were.
"""
from collections import deque
from datetime import date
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

TIMEOUT_S = 5
# Device types (0x8F00): the H2 and HS2 that can be controlled, the whole family, and the HS3.
CONTROLLED = (0x5A, 0x5B, 0x5C, 0x5D, 0x5E)
FAMILY = range(0x50, 0x70)
HS3 = (0x1410, 0x1610)
# A rated power outside this range (W) is no basis for limits in shares of it.
RATED_W = (1000, 60000)

# Measurements in the blocks they are read in, each as (first, count).
IDENTITY, KIND, RATED, SERIAL = (0x8F00, 2), 0x8F00, 0x8F01, (0x8F03, 10)
# The clock before the working state tells an empty answer from "starting".
CLOCK, STATE = 0x4000, 0x4004
BATTERY, VOLTAGE, SOC = (0x4069, 7), 0x4069, 0x406F
POWERS, SECOND_METER, SOLAR, POWER, AC, GRID = (0x40A0, 14), 0x40A3, 0x40A5, 0x40A6, 0x40A9, 0x40AD
# Only the H2 family: house load as the inverter counts it, which has been seen to be far off.
LOAD = 0x40A0
# Only the HS3: state and power per phase of its two meters.
METER_A, METER_A_STATE, METER_A_POWERS = (0xA03C, 16), 0xA03C, (0xA03F, 0xA045, 0xA04B)
METER_B, METER_B_STATE, METER_B_POWERS = (0xA053, 16), 0xA053, (0xA056, 0xA05C, 0xA062)
# Only the H2 family: the currents the battery allows at present (0.1 A).
ALLOWED, DISCHARGE_AMPS, CHARGE_AMPS = (0xA036, 2), 0xA036, 0xA037
# Not to be commanded: starting, a fault, an update, a test, a restart.
STANDBY, ON_GRID, OFF_GRID, NOT_READY = 1, (2, 4), 3, (0, 5, 6, 7, 8, 9)

# Settings: lowest and highest state of charge; operating mode; limits of charging and discharging (0.1 % of the rated
# power); what the battery does outside the slots.
MODES, MIN_SOC, MAX_SOC, MODE = (0x3644, 28), 0x3644, 0x3646, 0x3647
MAX_CHARGE, MAX_DISCHARGE, OUTSIDE = 0x364D, 0x364E, 0x365F
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
# Which charge and discharge slots are on (one bit each), and the last charge slot: begin, end (hour and minute),
# weekdays (one bit each from Monday on) and power (%).
SLOTS, CHARGE_SLOTS, DISCHARGE_SLOTS, BEGIN, END, SLOT = (0x3604, 23), 0x3604, 0x3605, 0x3618, 0x3619, 0x361A
SLOT_BIT, WEEKDAYS = 1<<6, tuple(1<<day for day in range(7))
SELF_USE, BY_SLOTS, PASSIVE = 0, 1, 3
# The highest limit the device takes.
HIGHEST = 1100

# Settings that this plugin does not change are read this often.
SETTINGS_MAX_AGE_S = 60
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# The slot for a charge must be shown before the mode is set; for this long it is waited for in one command.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
# Smaller changes are not worth a write: in W for a command, in 0.1 % for a limit in the device.
STEP_W, STEP, ROUND = 100, 50, 10
# What the battery can take changes with its voltage. A limit just below that is none: it is not set above the first
# share, and one that is set is lifted above the second.
FULL_SHARES = (.85, .95)
# In a group of storages the share of a surplus changes all the time. Its limit gets this much more room, at least in W
# and as a share, so that it neither cuts off PV nor is written anew each time.
ROOM_W, ROOM_SHARE = 200, .2
# The battery may exceed a limit by this much before that counts.
EFFECT_MARGIN_W = 300
# Close to its lowest state of charge the inverter may charge the battery on its own.
RESERVE_SOC = 10
# A charge from the grid: length of the slot, and when it is prolonged (min); when it counts as without effect (a
# battery at its lowest state of charge has switched itself off and needs some minutes); the pause before it is tried
# again, and how often in a row; how many a day.
SLOT_MIN, PROLONG_MIN, DAY_MIN = 15, 5, 1440
START_S = 600
RETRY_S = 900
ATTEMPTS = 3
RARELY_S = 6*3600
STARTS_PER_DAY = 10
DAY_S = 86400
IDLE_W = 100
# This close to its highest state of charge the battery may take little power.
FULL_SOC = 5
# The clock of the device ends a slot; it is checked this long after the start of a charge (s).
CLOCK_S = 90
# A battery that allows less than this share of the rated power is probably cold, full or empty at the moment.
LIKELY_SHARE = .5
# Powers above this say for sure in which direction they flow.
SIGN_W = 300
# No battery of these inverters has a voltage outside this range (V).
VOLTS = (30, 1000)
# Above the codes of all models: a number of a device that is made of its serial number.
NUMBERED = 1<<32
# Beside the settings of the user: a charge has begun, and the device may still show its settings.
CHARGED = 'charge'


def signed(word):
    return word-(word>>15<<16)


def clock_time(minute):
    """Minutes since midnight as the device writes a time."""
    return minute//60<<8 | minute%60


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
    values: dict
    #: House load as the inverter counts it; None where it does not.
    load: int | None


class SajConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,timeout=TIMEOUT_S)
        self.kind=self.rated=self.serial=self.sample=None
        # Type and serial number of the last device.
        self.device=None
        # What the working state said last on the supply, and whether that was in the last answer.
        self.supply=None
        self.told=False
        # First registers of the blocks that every device has and that have been answered.
        self.answered=set()
        # The currents the battery allows, and when they were read.
        self.allowed=None

    def identify(self):
        self.allowed=None
        data=self.block(IDENTITY,'identity')
        if not any(data.values()): self.unread('identity',*IDENTITY)
        self.kind,self.rated=data[KIND],data[RATED]
        if self.kind not in FAMILY and self.kind not in HS3:
            self.fail('identity',KIND,'Expected a SAJ hybrid inverter H2, HS2 or HS3','device_identity')
        # Asked for every time: without it the release may have to wait.
        self.absent.discard(SERIAL[0])
        words=self.unless_refused(SERIAL,'identity')
        # None when it is refused; empty may also be an empty answer.
        self.serial=None if words is None else b''.join(word.to_bytes(2,'big') for word in words.values()).strip(b'\0 ')
        code,serial=self.device or (None,None)
        if code not in (None,self.kind) or serial and self.serial and serial!=self.serial:
            # Another inverter: what the former one lacked or said does not count.
            self.absent.clear()
            self.sample=self.supply=None
        self.device=(self.kind,self.serial or serial)

    def identified_since(self,since):
        """Ask at ``since`` or later who it is: a network module may have been moved to another inverter."""
        self.identity()
        if self.identified_at<since:
            self.identify()
            self.identified_at=monotonic()

    def block(self,registers,stage):
        """Registers by their number; zeros only may be an empty answer and are asked for once more."""
        first,count=registers
        words=self.ask(self.holdings,first,count,stage)
        if not any(words): words=self.ask(self.holdings,first,count,stage)
        return dict(zip(range(first,first+count),words))

    def ask(self,read,first,count,stage):
        """Registers every device has; one that refuses them now, e.g. without its battery, may answer again."""
        try: words=read(first,count,stage)
        except ModbusError as error:
            if getattr(error,'exception_code',None) is None or first not in self.answered: raise
            raise ModbusReadError(str(error),reason='invalid_response') from error
        self.answered.add(first)
        return words

    def unless_refused(self,registers,stage):
        """A block that not every device has; None when it is refused."""
        if registers[0] in self.absent: return None
        try: return self.block(registers,stage)
        except ModbusError as error:
            # One that is only busy may answer the next time.
            if not refused(error.__cause__ or error): raise
            self.absent.add(registers[0])
            self.diagnostics['failure']=None
            return None

    def allowed_amps(self):
        """Currents the battery allows at present for charging and discharging (A); None where nothing is told."""
        if self.allowed is None or monotonic()-self.allowed[1]>=SETTINGS_MAX_AGE_S:
            data=None if self.kind in HS3 else self.unless_refused(ALLOWED,'battery_limits')
            self.allowed=(data or {},monotonic())
        data=self.allowed[0]
        return tuple(data[address]/10 if data else None for address in (CHARGE_AMPS,DISCHARGE_AMPS))

    def takes_none(self):
        """True when the battery last allowed no current for charging, but one for discharging."""
        data=self.allowed and self.allowed[0]
        return bool(data) and not data[CHARGE_AMPS] and data[DISCHARGE_AMPS]>0

    def running_state(self):
        """The working state; None for an empty answer."""
        data=self.unless_refused((CLOCK,STATE-CLOCK+1),'running_state') or self.block((STATE,1),'running_state')
        return data[STATE] if any(data.values()) else None

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.problems.clear()
        self.told=False
        self.identity()
        # First, so that a measurement that fails does not hold up a report of backup operation.
        state=self.running_state()
        if state==OFF_GRID: self.supply='backup'
        elif state in ON_GRID: self.supply='grid'
        # In standby the backup output is not connected, so there is no backup operation: a report "grid" goes on to
        # count. The other states say nothing on the grid.
        self.told=state in (*ON_GRID,OFF_GRID) or state==STANDBY and self.supply=='grid'
        battery,powers=self.block(BATTERY,'telemetry'),self.block(POWERS,'telemetry')
        soc=watts=None
        # Without a battery its voltage is 0.
        volts=battery[VOLTAGE]/10
        if not VOLTS[0]<=volts<=VOLTS[1]: volts=0
        if volts:
            soc=bounded(battery[SOC]/100,0,100)
            watts=-signed(powers[POWER])
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,POWER)
        # A PV inverter of its own on the second meter counts as part of this one; at night it takes a little power.
        other=self._second_meter(powers)
        solar=bounded(signed(powers[SOLAR])+other,0,1000000)
        if solar is None: self.problem('solar',SOLAR,1,45)
        values={'solar':solar,'inverter_ac':signed(powers[AC])+other}
        if self.grid:
            grid=self._first_meter(powers)
            house=None if None in (solar,watts) else house_consumption(solar-watts,grid)
            values.update(grid=grid,house_total=house)
            if grid is None: self.problem('grid',METER_A_STATE,1,45)
            if house is None:
                self.problem('house_total',POWERS[0],POWERS[1],
                             reason='not_reported' if None in (solar,watts,grid) else 'out_of_range')
        # Without an answer on its state the device does not count as healthy.
        ready=state is not None and state not in (*NOT_READY,OFF_GRID) and None not in (soc,watts)
        self.sample=Sample(monotonic(),ready,soc,watts,volts,values,
                           None if self.kind in HS3 else signed(powers[LOAD]))
        return self.sample

    def _first_meter(self,powers):
        """Power at the grid connection, import positive; None without a meter."""
        if self.kind not in HS3: return signed(powers[GRID])
        meter=self.block(METER_A,'grid_meter')
        return sum(signed(meter[address]) for address in METER_A_POWERS) if meter[METER_A_STATE]==1 else None

    def _second_meter(self,powers):
        if self.kind not in HS3: return max(0,signed(powers[SECOND_METER]))
        meter=self.unless_refused(METER_B,'second_meter')
        if meter is None or meter[METER_B_STATE]!=1: return 0
        return max(0,sum(signed(meter[address]) for address in METER_B_POWERS))

    def recent(self,since=0):
        """The measurements of this cycle, but read at ``since`` or later."""
        if self.sample is None or self.sample.taken<max(since,monotonic()-SAMPLE_MAX_AGE_S): self.read()
        return self.sample

    def check_ready(self,sample):
        """Fail while the battery must not be commanded. That may pass, so control pauses as for a missing answer."""
        if not sample.ready:
            self.sample=None
            self.fail('telemetry',STATE,'The battery is not ready','invalid_response',error=ModbusReadError)

    def clock(self):
        """Weekday (0: Monday) and seconds since midnight by the clock of the device."""
        year,day,time,second=words=self.holdings(CLOCK,4,'clock')
        if not any(words): self.unread('clock',CLOCK,4)
        hour,minute,second=time>>8,time & 255,second>>8
        try: weekday=date(year,day>>8,day & 255).weekday()
        except ValueError: hour=24
        if hour>23 or minute>59 or second>59: raise GridChargeUnavailable('The clock of the device is not set')
        return weekday,(hour*60+minute)*60+second

    def check_model(self):
        if self.kind not in CONTROLLED:
            self.fail('remote_control',KIND,'This model can only be read','control_unsupported')
        if not RATED_W[0]<=self.rated<=RATED_W[1]:
            self.fail('remote_control',RATED,'The device reports no valid rated power','power_limits_invalid')

    def check_controllable(self,since):
        """Refuse to write to a device that this plugin must not control: today it may be another one than before."""
        self.identified_since(since)
        self.check_model()


class SajSettings(KeptSettings):
    """What this plugin changes: the power limits, and for a charge the mode and the last charge slot."""
    # The order in which they are written. A command ends with the first refusal: the end of a charge and the block of
    # the discharge come first. The slot is switched on once it is complete.
    SETTINGS={MODE:'operating_mode',MAX_DISCHARGE:'max_discharge_power',MAX_CHARGE:'max_charge_power',
              OUTSIDE:'outside_slots',BEGIN:'charge_slot_begin',END:'charge_slot_end',SLOT:'charge_slot_power',
              DISCHARGE_SLOTS:'discharge_slots',CHARGE_SLOTS:'charge_slots'}
    RANGES={**dict.fromkeys(SETTINGS,range(0x10000)),**dict.fromkeys(LIMITS,range(HIGHEST+1))}
    # A charge by slots that nobody knows about any more is not the user's either.
    BLOCKS={MODE:(BY_SLOTS,),**dict.fromkeys(LIMITS,(0,))}
    # What a charge changes besides mode and limits.
    CHARGE=(OUTSIDE,BEGIN,END,SLOT,DISCHARGE_SLOTS,CHARGE_SLOTS)
    STAGE='battery_limits'
    # Data loggers have been seen to be minutes behind.
    SETTLE_S=360

    def __init__(self,driver,connection):
        super().__init__(driver,connection)
        # Whether the device has the slots for a charge, once it has shown them; lowest and highest state of charge (%).
        self.chargeable=False
        self.bounds=0,100
        # When the mode for a charge was written during the last day.
        self.starts=deque()

    def read(self,since):
        connection=self.connection
        modes,slots=connection.block(MODES,'settings'),connection.unless_refused(SLOTS,'settings')
        # The bounds of the state of charge are never all 0.
        if not any(modes.values()): connection.unread('settings',*MODES)
        # The device has shown its slots before, today or before a restart, and some may be the user's.
        own=self.own()
        if slots is None and self.driver.limits_held and (
                self.chargeable or any(own[address] for address in self.CHARGE if address!=OUTSIDE)):
            connection.absent.discard(SLOTS[0])
            connection.unread('settings',*SLOTS)
        self.chargeable=slots is not None
        # Without any slot of the user they may all be 0, but not after those of a charge were set.
        if self.chargeable and not any(slots.values()) and any(
                self.expected(address) for address in self.CHARGE if address!=OUTSIDE):
            connection.unread('settings',*SLOTS)
        self.bounds=modes[MIN_SOC],modes[MAX_SOC]
        # Settings the device does not have are never changed.
        shown={**dict.fromkeys(self.CHARGE,0),**(slots or {}),**modes}
        return {address:shown[address] for address in self.SETTINGS}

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
        (address,word),=words.items()
        if address<MODES[0] and not self.chargeable: return
        self.mark_charge(words)
        charge=(address,word)==(MODE,BY_SLOTS)
        if charge:
            self.check_starts()
            self.starts.append(monotonic())
        try: self.connection.send(address,word,self.SETTINGS[address])
        except ModbusError as error:
            # An answer that gets lost may have cost two writes.
            if charge and not refused(error): self.starts.append(monotonic())
            raise

    def check_starts(self):
        while self.starts and monotonic()-self.starts[0]>=DAY_S: self.starts.popleft()
        if len(self.starts)>=STARTS_PER_DAY:
            raise GridChargeUnavailable('The settings have been changed often enough today')

    def refused(self,error):
        return refused(error)

    def possible(self,address,word,own):
        if address in LIMITS: return word<=own[address]
        if CHARGED not in self.driver.held_settings: return False
        if address in (BEGIN,END): return True
        if address==SLOT: return word>>8 in WEEKDAYS
        return word=={MODE:BY_SLOTS,CHARGE_SLOTS:SLOT_BIT,DISCHARGE_SLOTS:0,OUTSIDE:1}[address]

    def device(self,since):
        """A number for the device: its serial number, or the model of one that does not tell any."""
        self.connection.check_controllable(since)
        serial,known=self.connection.serial,self.driver.held_settings.get(DEVICE)
        # What was noted decides which of them counts; a serial number that is missing now tells nothing.
        if not serial if known is None else known<NUMBERED: return self.connection.kind
        if not serial: self.connection.unread('identity',*SERIAL)
        return NUMBERED | crc32(serial)

    def adopt(self,own,foreign,shown):
        merged={**own,**foreign}
        # Other slots are the user's, but the last one is that of the charge while the device may still show it.
        if CHARGED in self.driver.held_settings and CHARGE_SLOTS in foreign:
            merged[CHARGE_SLOTS]=foreign[CHARGE_SLOTS] & ~SLOT_BIT | own[CHARGE_SLOTS] & SLOT_BIT
        return merged

    def users(self):
        """The settings of the user: those remembered, or without any those in the device."""
        return self.own() if self._usable() else self._shown(monotonic()-self.MAX_AGE_S)

    def without_charge(self,own):
        return {address:own[address] for address in (MODE,*self.CHARGE)}

    def has_slots(self):
        self._shown(monotonic()-self.MAX_AGE_S)
        return self.chargeable

    def ending(self):
        """True while the device may still be in the mode for a charge that has been ended."""
        if not self.driver.limits_held or not self.settings: return False
        mode=self.settings[MODE]
        return mode.inherited or BY_SLOTS in mode.maybe

    def stuck(self):
        """True when the device goes on showing the mode for a charge after all repetitions."""
        mode=self.settings[MODE]
        return self.ending() and mode.repeats>=REPEATS and monotonic()-mode.at>=self.SETTLE_S

    def slot_shown(self):
        """Wait a moment for the device to show what is set for a charge besides the mode; False when it does not."""
        deadline=monotonic()+CONFIRM_S
        while True:
            shown=self._shown(monotonic())
            if all(shown[address]==self.settings[address].sent for address in self.CHARGE): return True
            if monotonic()>=deadline: return False
            sleep(CONFIRM_STEP_S)


class SajModbus(BatteryDriver):
    info=PluginInfo('saj_modbus','SAJ H2, HS2, HS3, Ampere.StoragePro / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=SajConnection(values)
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
        self.limits=SajSettings(self,self.connection)
        # When the supply was last told.
        self.supply_at=None
        # A charge from the grid while it is wanted: its settings (register -> word; the slot without its power), since
        # when, and when its slot ends; the last look at the clock of the device, and whether it is known to run.
        self.plan=self.planned_at=self.planned_for=self.ends_at=self.clocked=None
        self.clock_runs=self.clock_stood=False
        # Since when the battery takes no power although it should; attempts to charge without effect, and when the
        # next one is allowed.
        self.idle_since=None
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        word,=words
        if address in LIMITS: value=f'{word/10:g} %'
        elif address in (BEGIN,END): value=f'{word>>8:02}:{word & 255:02}'
        elif address==SLOT: value=f'{word & 255} %'
        else: value=word
        self.written(SajSettings.SETTINGS[address],value)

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
        """Maximum powers of the battery and whether the inverter measures the grid; its size is not reported."""
        connection=self.connection
        try:
            sample=connection.read()
            powers,rated=(None,None),connection.rated
            if RATED_W[0]<=rated<=RATED_W[1]:
                # What the battery allows at the moment falls when it is cold, full or empty, but not always for both
                # directions alike: the larger one is closest to its rating. Little power is left to the user to enter.
                amps=max(amps or 0 for amps in connection.allowed_amps())
                power=floor(min(rated,sample.volts*amps if amps else rated))
                if power>=rated*LIKELY_SHARE: powers=(power,power)
            return BatteryNameplate(None,*powers,hybrid=True,grid_meter=self._metered(sample) or None)
        finally: self.client.close()

    @staticmethod
    def _metered(sample):
        """True when the measurements prove a grid meter and the sign of its power."""
        # Exactly 0 W may also be an inverter without a meter, and a house below 0 W one that is turned.
        grid,house=sample.values.get('grid'),sample.values.get('house_total')
        if not grid or house is None: return False
        # The HS3 says that its meter is connected. For the H2 the house load it reports has to fit better than with
        # the other sign.
        return sample.load is None or abs(grid)>=SIGN_W and (
            abs(house-2*grid-sample.load)>abs(house-sample.load)+abs(grid))

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,rated=self.connection.recent(),self.connection.rated
        # Without a voltage the battery does not count as ready.
        if not sample.volts: self.connection.check_ready(sample)
        return {address:floor(min(rated,rated*own[address]/1000,sample.volts*amps if amps else rated))
                for address,amps in zip(LIMITS,self.connection.allowed_amps())}

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the user's limits allow; None for a model that is only read."""
        self.connection.identity()
        if self.connection.kind not in CONTROLLED: return None
        self.connection.check_model()
        most=self._maximum(self.limits.users())
        # The limits are not calculated with 0 A, as that may end any time, but nothing is to be expected of it.
        return tuple(0 if amps==0 else most[address] for address,amps in zip(LIMITS,self.connection.allowed_amps()))

    @property
    def charging(self):
        """Power of the running charge as last acknowledged (W); None while it is unknown and once its slot is over."""
        if self.plan is None or monotonic()>=self.ends_at or self.limits.limit(MODE)!=BY_SLOTS: return None
        word=self.limits.settings[SLOT].sent
        return None if word is None else self.connection.rated*(word & 255)//100

    def _watch(self,sample):
        """Note whether the battery power does not follow the command."""
        watts,charging=sample.watts,self.charging
        # Without a reading what was noted before stays.
        if watts is None: return self.limits.watch(None)
        lowest,highest=self.limits.bounds
        if charging is not None:
            # Power from PV may come on top.
            excess=watts>charging+(sample.values['solar'] or 0)+EFFECT_MARGIN_W
            follows=not excess and watts>=min(IDLE_W,charging/2)
            if follows: self.failures=0
            # A nearly full battery takes little power, a cold one none; that is no failure, but discharging it is.
            idle=not follows and not excess and (
                watts<=-IDLE_W or (sample.soc or 0)<highest-FULL_SOC and not self.connection.takes_none())
            self.idle_since=(self.idle_since or monotonic()) if idle else None
            return self.limits.watch(excess,watts)
        self.idle_since=None
        def beyond(address,watts):
            limit=self.limits.limit(address)
            return limit is not None and watts>limit*self.connection.rated/1000+EFFECT_MARGIN_W
        refills=(sample.soc or 0)<=lowest+RESERVE_SOC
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
        if all(own[address]==word for address,word in
               {MODE:BY_SLOTS,CHARGE_SLOTS:SLOT_BIT,DISCHARGE_SLOTS:0,OUTSIDE:1}.items()):
            # Not the user's, e.g. when nothing is remembered after a new address: a charge of this plugin looks so.
            self.connection.fail('operating_mode',MODE,'The mode for a charge is set, but the former one is unknown',
                                 'battery_limits_invalid')
        if own[MODE]!=SELF_USE:
            self.connection.fail('operating_mode',MODE,'The inverter does not regulate self-consumption',
                                 'forcible_foreign' if own[MODE]==PASSIVE else 'storage_mode')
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
        """Back to self-consumption and to the former slots, whatever the state of the battery."""
        self.plan=self.idle_since=None
        self.limits.watch(False)
        if self.limits_held and not self.limits.returned():
            try: self.limits.command(lambda since: None,self.limits.without_charge)
            except ModbusError as error:
                # Tried again with the next command.
                if not refused(error): raise

    def _charge(self,command):
        """Charge the battery from PV and the grid, for as long as this is called."""
        limits=self.limits

        def slot(own):
            mode=limits.settings[MODE]
            if mode.sent==BY_SLOTS and not mode.maybe and limits.shown[MODE]==SELF_USE:
                self.connection.fail('operating_mode',MODE,'Something else has ended the charge','forcible_foreign')
            watts=min(self._maximum(own)[MAX_CHARGE],floor(command.charge_w))
            # Outside the slot, too, the battery keeps its charge.
            return {**self.plan,SLOT:self.plan[SLOT] | self._percent(watts),MAX_CHARGE:own[MAX_CHARGE],MAX_DISCHARGE:0}

        def charge(own):
            # What the device has besides the powers is not set again for a battery that does not follow.
            return {address:word for address,word in {**slot(own),MODE:BY_SLOTS}.items()
                    if address in (SLOT,*LIMITS) or not word==limits.settings[address].sent==limits.shown[address]}
        if self.idle_since is not None and monotonic()-self.idle_since>=START_S:
            self._give_up_charging('The battery does not follow the charging command')
        try:
            ends_at=None
            if self.plan is None or self.planned_for!=self.connection.device: self._plan_charge()
            elif monotonic()>=self.ends_at-PROLONG_MIN*60: ends_at=self._prolong()
            elif not self.clock_runs and monotonic()-self.clocked[0]>=CLOCK_S: self._clock()
            if limits.limit(MODE)!=BY_SLOTS:
                limits.check_starts()
                self._command(slot)
                # A former slot must not take effect with the mode.
                if not limits.slot_shown():
                    if monotonic()-self.planned_at<START_S: return
                    self._give_up_charging('The device does not show the settings for a charge')
            self._command(charge)
            if ends_at is not None: self.ends_at=ends_at
        except GridChargeUnavailable:
            if len(limits.starts)>=STARTS_PER_DAY: self.retry_at=max(self.retry_at or 0,limits.starts[0]+DAY_S)
            self._end_charge()
            raise
        except ModbusError as error:
            if error.reason=='readback_mismatch':
                self._give_up_charging('The battery does not follow the charging command')
            if refused(error): self._give_up_charging('The device refuses the charging command')
            raise

    def _percent(self,watts):
        """The power of the slot (%); less is set at once: the limit of the grid connection may ask for it."""
        percent=min(100,max(1,floor(watts*100/self.connection.rated)))
        before=self.limits.limit(SLOT)
        if before is None or percent<=before & 255: return percent
        # More waits until the charge runs, as the slot must be shown for that.
        return percent if self.charging is not None and (percent-(before & 255))*10>=STEP else before & 255

    def _plan_charge(self):
        """What a charge needs besides mode and limits: only its own slot."""
        limits=self.limits
        limits.check_starts()
        if not limits.has_slots():
            self.grid_charge=False
            raise GridChargeUnavailable('The device has no slots for a charge')
        # After a clock that stood still the next look has to show first that it has run since.
        if not self.clock_stood: self.clocked,self.clock_runs=None,False
        day,begin,end,seconds=self._slot(*self._clock())
        # What was noted under the limits says nothing about the charge.
        limits.watch(False)
        self.idle_since=None
        self.planned_at=now=monotonic()
        self.planned_for=self.connection.device
        self.ends_at=now+seconds
        self.plan={BEGIN:clock_time(begin),END:clock_time(end),SLOT:day<<8,OUTSIDE:1,DISCHARGE_SLOTS:0,
                   CHARGE_SLOTS:SLOT_BIT}

    @staticmethod
    def _slot(weekday,second):
        """A slot from now on: weekday bit, begin, end (min) and seconds until its end."""
        minute=second//60
        begin=minute
        # A slot ends with the day: shortly before midnight it is that of the next one.
        if minute>=DAY_MIN-PROLONG_MIN: weekday,begin,second=(weekday+1)%7,0,second-DAY_S
        end=min(begin+SLOT_MIN,DAY_MIN-1)
        return 1<<weekday,begin,end,end*60-second

    def _clock(self):
        """The clock of the device. While it stands still a slot does not end: then there is no charge."""
        now,clock=monotonic(),self.connection.clock()
        if self.clocked is not None:
            since,(weekday,second)=self.clocked
            moved=((clock[0]-weekday)%7*DAY_S+clock[1]-second)%(7*DAY_S)
            self.clock_stood=moved<(now-since)/2
            self.clock_runs=not self.clock_stood
            if self.clock_stood:
                self.clocked,self.retry_at=(now,clock),now+RARELY_S
                raise GridChargeUnavailable('The clock of the device stands still')
        self.clocked=(now,clock)
        return clock

    def _prolong(self):
        """Move the end of the slot, or on to a slot of the next day; returns when that ends."""
        day,begin,end,seconds=self._slot(*self._clock())
        if day!=self.plan[SLOT]>>8: self.plan.update({BEGIN:clock_time(begin),SLOT:day<<8})
        self.plan[END]=clock_time(end)
        return monotonic()+seconds

    # Limits

    def _word(self,address,own,watts,most,shared=False):
        """The limit for ``watts``, in 0.1 %; ``most``: what can flow at present anyway."""
        before=self.limits.limit(address)
        if shared and watts:
            room=max(ROOM_W,watts*ROOM_SHARE)
            if before and watts<=before*self.connection.rated/1000<=watts+2*room: return before
            watts+=room
        if watts>=most*FULL_SHARES[before is not None]: return own[address]
        word=min(own[address],floor(watts*1000/self.connection.rated/ROUND)*ROUND)
        return before if before and word and not shared and abs(word-before)<STEP else word

    def _lower(self,watts):
        """End or lower a charge: that is allowed whatever the state of the battery."""
        charging,percent=self.charging,floor(watts*100/self.connection.rated)
        if watts<STEP_W or not percent: self._end_charge()
        elif charging is not None and percent<self.limits.settings[SLOT].sent & 255:
            self.limits.command(lambda since: None,lambda own: {SLOT:self.plan[SLOT] | percent})

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.check_controllable(monotonic()-SETTINGS_MAX_AGE_S)
        sample=connection.recent()
        if not sample.ready:
            self._lower(floor(command.charge_w) if charging else 0)
            connection.check_ready(sample)
        if charging and min(self._maximum(self.limits.users())[MAX_CHARGE],command.charge_w)>=STEP_W:
            if self.plan is None and connection.takes_none():
                raise GridChargeUnavailable('The battery takes nothing at the moment, e.g. in the cold')
            return self._charge(command)
        charge,discharge,shared=wanted_limits(command)

        def wanted(own):
            most=self._maximum(own)
            # With the former settings of a charge: this may be its end.
            return {**own,MAX_CHARGE:self._word(MAX_CHARGE,own,charge,most[MAX_CHARGE],shared),
                    MAX_DISCHARGE:self._word(MAX_DISCHARGE,own,discharge,most[MAX_DISCHARGE])}
        if self.plan is not None:
            self.plan=self.idle_since=None
            self.limits.watch(False)
        self._command(wanted)
        # In the mode for a charge the battery follows the slots.
        if self.limits.stuck():
            connection.fail('operating_mode',MODE,'The mode for a charge does not end','readback_mismatch')

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's settings; without a command of this plugin nothing is written."""
        self.plan=self.idle_since=None
        self.limits.give_back()


PLUGINS = (SajModbus,)
