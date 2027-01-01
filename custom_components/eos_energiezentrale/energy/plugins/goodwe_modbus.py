"""GoodWe hybrid inverters over Modbus TCP: ET and EH read and controlled, BT, BH and others only read.

Registers, units and modes are those of GoodWe's "Third-Party EMS Protocol MODBUS" (V0.1.13); its numbers are
the addresses on the wire. The signs of battery and meter and the series in the serial number follow evcc
(https://github.com/evcc-io/evcc) and goodwe (https://github.com/marcelblijleven/goodwe), both MIT.

GoodWe has no volatile limits for charging and discharging. Control (off by default) therefore only chooses one
of three modes: self-use, battery at rest, battery charged with a power. A limit in between is kept by changing
the mode with the measured surplus. The mode that charges takes what the sun does not give from the grid: without
the permission to charge from the grid it is never used.

What the inverter does 30 s after the last command is a setting of its installer (47505): back to self-use,
keep the last mode, or SHUT DOWN, PV included. This plugin reads it before it starts to write and refuses any
other value than the first two. A device was seen to shut down after a single command nevertheless: so the
plugin watches the inverter after every release and keeps it running if that happens.

Devices and their network modules show a written value late and now and then answer with nothing but zeros.
Neither may look like another control, a shutdown or a completed release: ``Orders`` is the one place that knows
what was asked of the inverter and what it has shown of that. Less power only counts as freed once the inverter
shows the command or its battery follows, since another storage may get that power at once.
"""
from dataclasses import replace
import logging
from math import ceil, floor, inf
import re
import struct
from time import monotonic, sleep
from zlib import crc32

from ._transport.falling import Falling
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginContractError, PluginField, PluginInfo, PowerSupplyReading, WriteDurability, bounded,
    house_consumption, parameters, plugin_operation, report_plugin_read,
)

_LOGGER = logging.getLogger(__name__)

# Identity: rated power in W, one more, serial number with the series as its first three letters after the digits.
IDENTITY, IDENTITY_COUNT, SERIAL = 35001, 10, 2
SERIES = re.compile(r'\d(?:K\d*)?([A-Z]{3})')
# ET and EH up to 50 kW take the commands below. PV inverters and the former ES series have other registers.
CONTROLLED = frozenset({'ETU','ETL','ETR','ETT','ETF','EHU','EHR','EHB'})
RATINGS_W = 3000, 50000
OTHER_REGISTERS = frozenset({'DTU','DTS','KMT','MSU','MST','MSC','DSN','DTN','DST','NSU','SSN','SST','SSX','SSY','PSB',
                             'PSC','ESU','EMU','ESA','BPS','BPU','EMJ','IJL'})
# BT and BH are battery inverters next to a PV inverter of its own.
BATTERY_INVERTERS = ('BT','BH')

# Measurements. ENERGY is one block, the others are offsets in it.
PV, PV_COUNT, PV_TOTAL, PV_TOTAL_FROM_W = 35105, 14, 35301, 15000
ENERGY, ENERGY_COUNT, AC, BACKUP, LOAD, VOLTAGE, POWER, STATE, WORK_MODE = 35137, 51, 0, 32, 34, 43, 45, 47, 50
# Power of the three phases and their sum; the sum counts export positive.
METER, METER_COUNT, METER_SUM = 36019, 8, 6
# Highest charge and discharge current the battery allows (A), one more, state of charge (%).
BMS, BMS_COUNT = 37004, 4
CAPACITY, SECOND_SOC = 37082, 39005
# A second battery at 0 % reads like none: it is one if it is switched on and has a voltage (0.1 V). An open input may
# show a few volts; GoodWe names 160 V as the lowest limit of a second battery.
SECOND_ENABLED, SECOND_VOLTAGE, SECOND_FROM = 45374, 35262, 1000
NO_BATTERY, DISCHARGING, CHARGING = 0, 2, 3
# Working modes: only these two tell whether the grid is there, in the last two the inverter takes no commands.
SUPPLY = {1:'grid',2:'backup'}
WAIT, FAULT, UPDATE = 0, 3, 4

# Behaviour without commands: only read, never written.
FALLBACK, SELF_USE, KEEP_MODE = 47505, 3, 10
# What a register reads if an answer is empty. For 47505 it counts as the value once it lasts this long.
EMPTY, EMPTY_S = (0,0xFFFF), 20
# Commands: mode and power (W) in one write. STOPPED switches the inverter off and is never written.
COMMAND = 47511
UNUSED, AUTO, REST, CHARGE, STOPPED = 0, 1, 8, 11, 255
MAX_POWER_W = 10000
# Names of the modes in the mark that survives a restart.
KEPT = {REST:'rest',CHARGE:'charge'}
SETTINGS = {COMMAND:'operating_mode',COMMAND+1:'power_setpoint'}
# Beside them: a number that is another one for another inverter. Another one counts as exchanged once it answers again
# after this time; until then it may be a garbled answer.
DEVICE, EXCHANGE_S = 'device', 60
# Exception for a request the device could not carry out. Reading these registers may be refused with any
# code for a moment: control cannot do without them, and an inverter that has answered for them knows them.
DEVICE_FAILURE, NEEDED = 4, (IDENTITY, PV, ENERGY, METER, BMS, FALLBACK, COMMAND)
# So long values of the battery that are missing in a group count as a failed reading.
MISSING_S = 30

# The inverter counts 30 s; commands are repeated well within them. Control calls every 3 to 11 s: with less than
# 10 s between two commands a single lost one never leaves the inverter alone for 30 s.
REFRESH_S, SILENCE_S = 8, 30
# A battery that allows less than this in both directions is cold: that says nothing about its size.
COLD_W = 2000
# So long the device may go on showing an earlier mode: a network module can be minutes late.
LAG_S = 300
# After a release the mode is watched this long; the device seen shut down after 40 s, and may show it late.
WATCH_S = 360
# Self-use that never shows after a release is sent again this often, then reported and sent once an hour.
REPEATS, AGAIN_S = 3, 3600
# A release that cannot be checked is reported after this time.
UNREAD_S = 1800
# Register 47505 counts this long, also on a kept connection.
RECHECK_S = 900
# Below 100 W no command to charge. Self-use follows only once the surplus has fitted for a while.
STEP_W = 100
HOLD_S = 60
HURRY_S = 120
# A surplus of the last readings may keep a mode for so long, but neither start nor raise a charge.
SURPLUS_S = 30
EFFECT_MARGIN_W, EFFECT_S = 300, 120
# So long a command waits for the inverter to do less.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
START_S, IDLE_W, FULL_SOC = 180, 100, 95
# A charge without effect is tried again after a pause, a long one from the third time on.
RETRY_S, ATTEMPTS, LATE_S = 900, 3, 21600
# A refused step out of the rest is tried again after this time, then each time as much later: 10, 20 ... 60 s.
REFUSED_STEP_S, REFUSALS = 10, 7
# The notice for an inverter that is not kept running.
KEEPING = 'keep_running'
# Powers above these say for sure in which direction they flow.
SIGN_W, BATTERY_SIGN_W = 300, 100


def u16(words,offset=0):
    return None if words[offset]==0xFFFF else words[offset]


def u32(words,offset=0):
    value=words[offset]<<16|words[offset+1]
    return None if value==0xFFFFFFFF else bounded(value,0,1000000)


def s32(words,offset=0):
    """A signed power. GoodWe names no invalid value, and -1 W is a power: only a block of nothing but 0xFFFF
    is no reading."""
    if set(words)=={0xFFFF}: return None
    return bounded(struct.unpack('>i',struct.pack('>2H',*words[offset:offset+2]))[0],-1000000,1000000)


class Orders:
    """What was asked of the inverter, what it has shown of that, and since when it has not.

    Neither a repeated command nor an empty or lost answer proves anything, and a late display is told from a
    command that is not carried out. A command is (mode, power)."""

    def __init__(self):
        # [command, from, until] in the order they were sent, as long as the inverter may still show them.
        self.rows=[]
        # The last one: whether it was acknowledged, and when.
        self.certain,self.sent_at=False,monotonic()
        # The latest moment for which the inverter has shown what was asked then.
        self.proven=0
        # Since when it shows a mode of this plugin again although it had shown a later command.
        self.odd_since=None
        # Whether nothing proves the last one yet: until then the inverter may do more than it asks for.
        self.awaited=False

    def copy(self):
        copied=Orders()
        copied.__dict__.update(self.__dict__,rows=list(self.rows))
        return copied

    @property
    def sent(self):
        """The command that is known to be in effect, or None."""
        return self.rows[-1][0] if self.rows and self.certain else None

    def add(self,command,now,before=()):
        """A command is about to be sent; ``before`` are those of which one may be in effect if this is the first."""
        self.certain=False
        if not self.rows: self.rows,self.proven=[[row,-inf,inf] for row in before],now
        elif self.rows[-1][0]==command: return
        self.rows.append([command,now,inf])
        self.awaited=True

    def taken(self,now):
        """The last command was acknowledged: only now those before it are over for sure."""
        self.certain,self.sent_at=True,now
        for row in self.rows[:-1]: row[2]=min(row[2],now)

    def shown(self,mode,power,now):
        """Compare what the inverter shows, maybe late, with what was asked."""
        # Whatever it showed before: switched off it has no mode of anybody any more.
        if mode==STOPPED: self.odd_since=None
        if not self.rows: return
        # Left alone for so long it may have returned to self-use on its own.
        if self.rows[-1][0][0]!=AUTO and now-self.sent_at>=SILENCE_S: self.add((AUTO,0),self.sent_at+SILENCE_S)
        same=[row for row in self.rows if row[0][0]==mode]
        if mode==CHARGE:
            # The battery may take less than ordered, but more is another order. The mark names powers in full kW only.
            same=[row for row in same if row[0][1]>=power]
            same=[row for row in same if row[0][1]==power or row[1]==-inf] or same
        if not same:
            if mode in KEPT and self.odd_since is None: self.odd_since=now
            return
        self.odd_since=None
        # The same mode from before the one in between may only show late: that proves nothing.
        if same==self.rows[-1:]: self.awaited=False
        self.proven=max(self.proven,min(now,same[-1][2]))
        # Of several that fit, the display may still be at the earliest: what ended before is over.
        first=next((row for row in same if row[2]>=now-LAG_S-SILENCE_S),same[-1])
        # Those from before the first command have no order.
        if first[1]>-inf:
            while self.rows[0] is not first: del self.rows[0]

    def overdue(self,now):
        return bool(self.rows) and now-self.proven>=LAG_S

    @property
    def charged(self):
        """The highest power of a charge before the last command, which may still go on; 0 without one."""
        return max((power for (mode,power),*_ in self.rows[:-1] if mode==CHARGE),default=0)


class GoodWeConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        # Whether the grid is there, as stated last.
        self.supply=None
        # Series, rating and a number made of the serial number, which itself is neither kept nor logged; another such
        # number than that of the inverter with the commands, and since when it answers.
        self.series=self.device=self.rated_w=self.stranger=None
        # Register 47505 as last read, the connection it was read on, since when its answers are empty, and whether
        # it ever stated a value.
        self.fallback=self.fallback_on=self.empty_since=None
        self.fallback_at,self.empty_at,self.stated=0,0,False
        # Working mode, why the meter has no reading, and whether it fits the loads the inverter reports.
        self.state=self.meter_problem=None
        self.meter_fits=False
        # PV inputs that ever reported; a second battery; the powers the battery allows (charge W, discharge W).
        self.inputs_seen={0,1}
        self.second_battery=False
        self.allowed=(None,None)
        # Registers this inverter has answered for.
        self.answered=set()

    def holdings(self,address,count,stage):
        """A register that is refused for a moment is a brief failure to read, not a command the device declines."""
        try: words=super().holdings(address,count,stage)
        except ModbusError as error:
            if refused(error) and (error.exception_code==DEVICE_FAILURE
                                   or address in self.answered and address in NEEDED):
                self.fail(stage,address,'The register cannot be read at the moment','invalid_response',count,
                          ModbusReadError)
            raise
        self.answered.add(address)
        return words

    def identify(self):
        words=self.holdings(IDENTITY,IDENTITY_COUNT,'identity')
        if set(words)<=set(EMPTY): self.unread('identity',IDENTITY,IDENTITY_COUNT)
        found=SERIES.search(struct.pack('>8H',*words[SERIAL:]).decode('ascii','replace'))
        self.series,self.device=found[1] if found else None,crc32(struct.pack('>8H',*words[SERIAL:]))
        # The series only, never the serial number.
        self.diagnostics['firmware']={'detected':self.series}
        if self.series is None or self.series in OTHER_REGISTERS:
            self.fail('identity',IDENTITY,'Expected a GoodWe hybrid inverter','device_identity',IDENTITY_COUNT)
        # Some newer devices count in 100 W, larger ones do not fit: such a number is no rating.
        self.rated_w=bounded(words[0],*RATINGS_W)
        try: self.read_fallback()
        except ModbusReadError: self.diagnostics['failure']=None

    def read_fallback(self):
        """What the inverter does without commands; None if it does not say."""
        try: value=self.holdings(FALLBACK,1,'fallback')[0]
        except ModbusError as error:
            if not refused(error) and not isinstance(error,ModbusReadError): raise
            # One it could not carry out may work later, like an empty answer.
            value=None if refused(error) else 0
            self.diagnostics['failure']=None
        self.diagnostics['firmware']['raw_words']=[value]
        if value in EMPTY:
            now=monotonic()
            # Two of them long after each other are two single failures.
            if self.empty_since is None or now-self.empty_at>=SILENCE_S: self.empty_since=now
            self.empty_at=now
            # Once there was a value, an empty answer never counts as a new one.
            if self.stated or now-self.empty_since<EMPTY_S: self.unread('fallback',FALLBACK)
        else: self.stated=True
        self.fallback,self.fallback_on,self.fallback_at=value,self.client.opened,monotonic()
        return value

    def mode(self):
        """(mode, power) as the inverter shows them, maybe late; mode None if it shows none."""
        mode,power=self.holdings(COMMAND,2,'operating_mode')
        return None if mode in EMPTY else mode,power

    def energy(self):
        """The block with the working mode, which is noted whoever reads it."""
        words=self.holdings(ENERGY,ENERGY_COUNT,'energy')
        if set(words)<=set(EMPTY): self.unread('energy',ENERGY,ENERGY_COUNT)
        self.state=words[WORK_MODE]
        return words

    def check_state(self):
        if self.state in (FAULT,UPDATE):
            self.fail('operating_state',ENERGY+WORK_MODE,'The inverter reports a fault','device_fault')

    @property
    def stays_on(self):
        return self.fallback in (SELF_USE,KEEP_MODE)

    @property
    def controllable(self):
        return self.series in CONTROLLED and self.rated_w is not None and not self.second_battery

    def check_writable(self,ending=False):
        """Every way to write starts here: limits, charge, release and restart of the inverter.

        Another device may answer at the address by now, so the identity has to come from this connection."""
        if self.identified!=self.client.opened or not self.client.connected: self.identified=None
        self.identity()
        known=self.owner.held_settings.get(DEVICE)
        if known in (None,self.device): self.stranger=None
        else: known=self._exchanged()
        # An inverter that has got commands may always be given back, also if it is only read by now.
        if not (self.controllable or ending and known is not None):
            self.fail('identity',IDENTITY,'This device is only read','control_unsupported',IDENTITY_COUNT)

    def _exchanged(self):
        """Fail for another inverter than the one with the commands; forget those once it is sure to be exchanged."""
        now=monotonic()
        if self.stranger is None or self.stranger[0]!=self.device: self.stranger=self.device,now
        # A device that cannot get commands may just as well have the wrong address.
        elif self.controllable and now-self.stranger[1]>=EXCHANGE_S:
            _LOGGER.warning('goodwe_modbus device_exchanged: another inverter answers at this address; the former one '
                            'may still rest or charge its battery until it is set to self-use')
            return self.owner.exchanged()
        # The next try looks at it anew.
        self.identified=None
        self.fail('identity',IDENTITY,'Not the inverter that got the commands','device_identity',IDENTITY_COUNT)

    @property
    def battery_inverter(self):
        return self.series is not None and self.series.startswith(BATTERY_INVERTERS)

    def write(self,address,words,stage):
        """The only way to write: one of three modes with its power. Everything else is refused, above all
        the mode that switches the inverter off."""
        if (address!=COMMAND or len(words)!=2 or words[0] not in (AUTO,REST,CHARGE)
                or not 0<=words[1]<=(MAX_POWER_W if words[0]==CHARGE else 0)):
            raise PluginContractError('Refused to write anything but a permitted mode to a GoodWe inverter')
        self.check_writable(ending=words[0]==AUTO)
        # Not read back here: the inverter may show the new mode much later.
        self._request(stage,address,len(words),lambda: self.client.send(address,words))

    def send(self,address,value,stage):
        raise PluginContractError('Refused to write a single register to a GoodWe inverter')

    def solar(self):
        words=self.holdings(PV,PV_COUNT,'solar')
        powers=[u32(words,offset) for offset in (0,4,8,12)]
        # An input that is not there reports nothing at all; one that reported before must not vanish silently.
        self.inputs_seen|={index for index,value in enumerate(powers) if value is not None}
        if any(powers[index] is None for index in self.inputs_seen):
            return 0 if self.battery_inverter and not any(powers) else None
        total=sum(value or 0 for value in powers)
        if self.rated_w is None or self.rated_w>=PV_TOTAL_FROM_W:
            # Large devices have more inputs than these four.
            words=self.optional(self.holdings,PV_TOTAL,2,'solar')
            total=max(total,words and u32(words) or 0)
        return total

    def battery(self,energy):
        """(state of charge, signed power with charging positive, why they are missing)"""
        state,power=energy[STATE],s32(energy,POWER)
        bms=self.holdings(BMS,BMS_COUNT,'battery_soc')
        if state!=NO_BATTERY and not any(bms): self.unread('battery_soc',BMS,BMS_COUNT)
        volts=u16(energy,VOLTAGE)
        self.allowed=tuple(None if None in (amps,volts,self.rated_w) else floor(min(amps*volts/10,self.rated_w))
                           for amps in (u16(bms,0),u16(bms,1)))
        second=self.optional(self.holdings,SECOND_SOC,1,'battery_soc')
        # Once seen it stays known: an empty answer reads like a second battery that is not there.
        if second is not None and (1<=second[0]<=100 or self.empty_second()): self.second_battery=True
        # The values of one of two batteries would stand for both.
        if self.second_battery: return None,None,'second_battery'
        if state==NO_BATTERY or power is None: return None,None,'not_reported'
        soc=bounded(bms[3],0,100)
        # The document names no sign, but the direction as a state of its own.
        if abs(power)>BATTERY_SIGN_W and state!=(DISCHARGING if power>0 else CHARGING): return soc,None,'sign_conflict'
        return soc,-power,'not_reported'

    def empty_second(self):
        """Whether there is a second battery although its state of charge reads 0 %."""
        if self.second_battery: return True
        volts=self.optional(self.holdings,SECOND_VOLTAGE,1,'battery_soc')
        if volts is None or not SECOND_FROM<=volts[0]<0xFFFF: return False
        enabled=self.optional(self.holdings,SECOND_ENABLED,1,'battery_soc')
        return enabled is not None and enabled[0]==1

    def grid_power(self,ac,energy):
        """Power at the grid connection, import positive.

        The sign of the meter is not documented: it has to fit the loads the inverter reports itself."""
        words=self.holdings(METER,METER_COUNT,'grid')
        export=s32(words,METER_SUM)
        load,backup=s32(energy,LOAD),s32(energy,BACKUP)
        self.meter_fits=False
        if export is None: return None
        small=any(words) and abs(export)<SIGN_W
        if None in (ac,load,backup):
            if small: return -export
            self.problem('grid',ENERGY+LOAD)
            return None
        # Whether the AC power contains the loads at the backup output is not documented.
        right,wrong=(min(abs(ac-sign*export-used) for used in (load,load+backup)) for sign in (1,-1))
        # Only a power that comes from the inverter tells a meter at the grid connection from one elsewhere.
        self.meter_fits=right<SIGN_W<=abs(ac)
        if small: return -export
        # Nothing but zeros is no reading either while the inverter feeds in or its loads draw from the grid.
        if not any(words) and right>=SIGN_W: return None
        if right-wrong>abs(export):
            self.problem('grid',METER+METER_SUM,2,reason='sign_conflict')
            return None
        return -export

    def read(self,meter,now=None):
        """(state of charge, battery power, grid power, measurements); None for what is no reading."""
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        try: energy=self.energy()
        except OSError:
            # Seen since the last reading, and not reported yet.
            if SUPPLY.get(self.state)=='backup' and (self.supply is None or self.supply.mode!='backup'):
                self.supply=PowerSupplyReading('backup',now)
            raise
        # First, so that a measurement that fails does not hide it. Off-grid operation has a state of its own, and an
        # inverter that waits delivers nothing: the house is not supplied by it. A fault or a check tells nothing.
        known=self.supply is not None and self.supply.mode!='unknown'
        if self.state in SUPPLY: self.supply=PowerSupplyReading(SUPPLY[self.state],now)
        elif self.state==WAIT:
            if not known: self.supply=None
            elif self.supply.mode=='grid': self.supply=replace(self.supply,sample=now)
        elif not known: self.supply=PowerSupplyReading('unknown',now)
        solar=self.solar()
        soc,watts,reason=self.battery(energy)
        ac=s32(energy,AC)
        # The battery is charged or AC power fed out, and none of it from PV: an empty answer.
        if solar==0 and None not in (ac,watts) and ac+watts>=SIGN_W: solar=None
        grid=self.grid_power(ac,energy) if meter else None
        if ac is not None and abs(ac)>=SIGN_W:
            # The sign of the AC power is not documented either: it has to follow the DC side.
            surplus=None if None in (solar,watts) else solar-watts
            if surplus is None or abs(surplus)>=SIGN_W and ac*surplus<0:
                self.problem('inverter_ac',ENERGY,2,reason='not_reported' if surplus is None else 'sign_conflict')
                ac=None
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            values.update(grid=grid,house_total=house_consumption(ac,grid))
            if values['house_total'] is None:
                self.problem('house_total',ENERGY,2,reason='not_reported' if None in (ac,grid) else 'out_of_range')
        problem=self.problems.pop('grid',{}) if not self.grid else {}
        self.meter_problem=problem.get('reason','not_reported') if meter and grid is None else None
        for key,address in (('solar',PV),('inverter_ac',ENERGY),('grid',METER+METER_SUM)):
            if values.get(key,0) is None and key not in self.problems: self.problem(key,address,2,45)
        if soc is None: self.problem('battery_soc',BMS+3,reason=reason)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,ENERGY+POWER,2,reason=reason)
        return soc,watts,grid,values


class GoodWeModbus(BatteryDriver):
    info=PluginInfo('goodwe_modbus','GoodWe hybrid inverter / Modbus TCP','battery')
    configuration=connection_fields(247)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    write_durability=WriteDurability(
        maker='GoodWe',source_url='https://en.goodwe.com/Ftp/EN/Downloads/GW_Third-Party-EMS-Protocol_MODBUS-EN.pdf',
        volatile=frozenset(SETTINGS.values()))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=GoodWeConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_registers
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        self.orders=Orders()
        self.changed_at=monotonic()
        # What the battery would do in self-use (W, charging positive), when it was read, whether that was with the
        # last readings, and since when it fits the limits.
        self.surplus,self.surplus_at,self.fresh=None,0,False
        self.fits_since=None
        # When the battery last came back from the rest without waiting, and when its share of a group was too small.
        self.hurried_at=self.capped_at=-inf
        # Whether it is controlled together with others, and since when values of its battery are missing.
        self.pooled,self.missing_since=False,None
        # Since when the inverter is watched after a release, whether it worked then, and whether it has shown
        # self-use since.
        self.watched_at=None
        self.was_working=self.returned=False
        # How often self-use was sent again because it did not show.
        self.repeats=0
        # Since when and why it has to be kept running, and the value of register 47505 meanwhile.
        self.keeping,self.kept_fallback=None,None
        # Refusals in a row to do more than rest; the mode refused last and until when it is not tried again.
        self.declined,self.declined_mode,self.declined_until=0,None,0
        # A charge from the grid is ordered; since when the battery takes nothing, and since when it does something
        # else than ordered; attempts without effect.
        self.grid_charging=False
        self.idle_since=self.excess_since=None
        # Whether it comes down meanwhile, as slowly as some inverters do.
        self.falling,self.fell=Falling(),False
        # After a charge without effect only the battery itself shows what the inverter does. Its state of charge.
        self.distrusted,self.soc=False,None
        self.failures=0
        self.retry_at=None

    def _written_registers(self,address,words):
        for offset,word in enumerate(words): self.written(SETTINGS[address+offset],word)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    @property
    def locked(self):
        """The inverter shut down after an earlier release; kept across restarts until a watch goes well."""
        return bool(self.held_settings.get('stopped'))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        connection=self.connection
        self.fresh=False
        self._after_release()
        try:
            soc,watts,grid,values=connection.read(connection.grid or self.enabled,now)
            self._complete(soc,watts)
        except OSError as error:
            self._look_for_stop()
            return supply_alone(self,error,connection.supply,now)
        if None not in (watts,grid): self.surplus,self.surplus_at,self.fresh=watts-grid,monotonic(),True
        self.soc=soc
        self._watch_effect(watts,soc)
        if self.enabled and not connection.grid: self._report_meter(now)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,{
            key:Measurement(value,now if value is not None else None) for key,value in values.items()},
            power_supply=connection.supply)

    def _complete(self,soc,watts):
        """In a group a storage without these two values ends the control of all. Missing for a moment they count as a
        failed reading, which control bridges."""
        if not self.pooled or None not in (soc,watts): self.missing_since=None
        else:
            now=monotonic()
            if self.missing_since is None: self.missing_since=now
            if now-self.missing_since<MISSING_S: self.connection.unread('battery_soc',BMS,BMS_COUNT)

    def _report_meter(self,now):
        """The meter is no source of the site here, but control needs it: without it the battery only rests."""
        reason=self.connection.meter_problem
        report_plugin_read(
            self,('grid',) if reason else (),group='control_meter',now=now,brief=True,include_partial=False,
            problems=[{'measurement':'grid','reason':reason,'max_age_s':120}] if reason else (),
            scope=getattr(self,'diagnostic_scope','plugin/battery')+'/control_meter',
            failure_code='plugin_measurements_incomplete',
            context={'stage':'control_meter','address':METER+METER_SUM,'count':2} if reason else {})

    def nameplate(self):
        """Size and maximum powers of the battery and whether a meter measures the grid connection."""
        connection=self.connection
        try:
            grid=connection.read(True)[2]
            words=connection.optional(connection.holdings,CAPACITY,2,'nameplate')
            # What the battery allows falls when it is cold, full or empty, but in most cases not in both directions
            # alike: the larger power is closest to its rating.
            most=max((value for value in connection.allowed if value),default=0)
            if most<COLD_W: most=None
            series=connection.series
            return BatteryNameplate(
                (words and u32(words) or 0)*100 or None,
                *[most]*2,
                hybrid=False if connection.battery_inverter else True if series.startswith(('ET','EH')) else None,
                # Exactly 0 W may also be an inverter without a meter, and a meter that does not fit the loads may sit
                # elsewhere: neither is claimed, nor one the user has switched off.
                grid_meter=True if connection.grid and grid and connection.meter_fits else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        allowed=self.connection.allowed
        return None if None in allowed else allowed

    def _watch_effect(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        if watts is None: return
        now,orders=monotonic(),self.orders
        # Without commands for so long the inverter may do as it likes.
        mode,power=orders.sent if orders.sent and now-orders.sent_at<SILENCE_S else (None,0)
        # The battery may ask for a charge at rest, but it must not discharge.
        excess=mode in KEPT and watts<-EFFECT_MARGIN_W or (
            mode==CHARGE and watts>power+max(EFFECT_MARGIN_W,power/10))
        # A nearly full battery takes little power; that is no failure.
        idle=self.grid_charging and watts<min(IDLE_W,power/2) and soc is not None and soc<FULL_SOC
        if self.grid_charging and watts>=IDLE_W and not excess: self.failures=0
        if not excess: self.excess_since=None
        elif self.excess_since is None:
            self.excess_since,self.fell=now,False
            self.falling.start(watts)
        elif self.falling.goes_on(watts): self.excess_since,self.fell=now,True
        # An end that stayed without an answer says nothing about the charge.
        if orders.certain or now-orders.sent_at>=SILENCE_S:
            self.idle_since=(self.idle_since or now) if idle else None

    def _excess(self):
        return self.excess_since is not None and monotonic()-self.excess_since>=EFFECT_S

    # Commands ------------------------------------------------------------------------------------------------

    def _own(self):
        """The modes of this plugin that may be in effect: those the mark names, all if it cannot say."""
        kept=dict(self.held_settings)
        if self.limits_held is False or any(name in kept for name in KEPT.values()): return kept
        return {**kept,KEPT[REST]:1,KEPT[CHARGE]:MAX_POWER_W}

    def _foreign(self,mode,power):
        """Whether the inverter shows a mode or a charging power that is none of this plugin (any more)."""
        if mode in (None,AUTO,STOPPED): return False
        most=self._own().get(KEPT.get(mode))
        # A mode this plugin has used and replaced counts only once it stays: then somebody else has set it.
        odd=self.orders.odd_since
        return most is None or mode==CHARGE and power>most or odd is not None and monotonic()-odd>=EMPTY_S

    def _check_mode(self):
        """Refuse to command an inverter that stands still or that another control drives."""
        connection=self.connection
        mode,power=connection.mode()
        if mode==STOPPED:
            if self.limits_held: self._stopped()
            connection.fail('operating_mode',COMMAND,'The inverter was switched off by its mode','inverter_stopped')
        if mode==REST and self.limits_held is False:
            self._check_fallback()
            # Left behind by another control or before the address changed: nothing else would end it.
            if connection.fallback==KEEP_MODE: self.hold_limits(True,{KEPT[REST]:1})
        self.orders.shown(mode,power,monotonic())
        if self._foreign(mode,power):
            connection.fail('operating_mode',COMMAND,'The inverter is driven by another control','forcible_foreign')
        if self.orders.odd_since is not None:
            connection.fail('operating_mode',COMMAND,'The inverter shows an earlier mode again','readback_mismatch')

    def _follows(self):
        """Whether the battery power, read now, is what the last command leaves it."""
        energy,orders=self.connection.energy(),self.orders
        watts=s32(energy,POWER)
        if watts is None: return False
        charge,(mode,power)=-watts,orders.rows[-1][0]
        # In self-use the battery takes at most the surplus.
        surplus=self.surplus if self.fresh else None
        most=power if mode!=AUTO else max(0,surplus or 0)
        margin=max(EFFECT_MARGIN_W,most/10)
        # The end of a small charge must not look like one that has always been over.
        if orders.charged: margin=min(margin,orders.charged/2)
        # The battery may ask for a charge at rest: one that no earlier command explains, self-use included.
        elif mode==REST and surplus is not None and surplus<=0: margin=inf
        return (mode==AUTO or -charge<=EFFECT_MARGIN_W) and charge<=most+margin

    def _confirm(self):
        """The command was sent, but a success takes more: the inverter has to show it and the battery to follow."""
        # Another storage may get what this one gives up: a moment to do so, also for a display that is late.
        deadline=monotonic()+CONFIRM_S
        while self.orders.awaited or self.distrusted:
            self._check_mode()
            if not self.orders.awaited and not self.distrusted: break
            follows=self._follows()
            self.connection.check_state()
            if follows:
                self.distrusted=False
                break
            if monotonic()>=deadline:
                self.connection.fail('operating_mode',COMMAND,'The inverter does not do less yet','readback_mismatch')
            sleep(CONFIRM_STEP_S)
        if self.orders.overdue(monotonic()):
            self.connection.fail('operating_mode',COMMAND,'The inverter does not show the mode','readback_mismatch')
        if self._excess():
            self.connection.fail('battery_power',ENERGY+POWER,'The battery does not do what was ordered',
                                 'readback_mismatch',2)

    def _check_fallback(self,charge=False):
        """Before the first command and each ``charge``, on every new connection: will the inverter survive the last?"""
        connection=self.connection
        if (charge or self.limits_held is not True or connection.fallback_on!=self.client.opened
                or monotonic()-connection.fallback_at>=RECHECK_S): connection.read_fallback()
        if not connection.stays_on:
            connection.fail('fallback',FALLBACK,'The inverter would shut down without commands','fallback_unsafe')

    def _send(self,mode,power=0):
        """Send mode and power if they changed or have to be repeated."""
        now,orders,held,kept=monotonic(),self.orders,self.limits_held,self.held_settings
        before=orders.sent
        changed=before is None or before[0]!=mode
        # Less power counts at once: the limit of the grid connection may be the reason.
        if not changed and 0<=power-before[1]<STEP_W and now-orders.sent_at<REFRESH_S: return
        # A charge may go on for as long as the inverter is left alone.
        if mode==CHARGE and changed: self._check_fallback(charge=True)
        # Stored first: a restart has to know the inverter and the modes of this plugin, a power in full kW.
        own=self._own()
        marked={**own,DEVICE:self.connection.device}
        if mode in KEPT: marked[KEPT[mode]]=max(own.get(KEPT[mode],0),ceil(power/1000)*1000 or 1)
        if marked!=kept: self.hold_limits(True,marked)
        former=orders.copy()
        # Even without an answer the command may have arrived.
        orders.add((mode,power),now,[(AUTO,0)]+[(old,own[name] if old==CHARGE else 0)
                                                for old,name in KEPT.items() if name in own])
        try: self.connection.write(COMMAND,[mode,power],'operating_mode')
        except ModbusError as error:
            if refused(error):
                # The inverter still does what it did before.
                self.orders=former
                if held is False: self._forget()
                elif held: self.hold_limits(True,kept)
            raise
        orders.taken(now)
        if changed: self.changed_at=now

    def _forget(self):
        """Nothing of this plugin is in effect any more."""
        self.orders,self.watched_at=Orders(),None
        self.declined,self.declined_mode,self.distrusted=0,None,False
        self._charging(False)
        self.hold_limits(False)
        self._note()

    def exchanged(self):
        """Another inverter has taken the place of the one with the commands."""
        self._forget()
        self.keeping=None
        self._note(group=KEEPING)

    def _limit(self,mode,power):
        """Send the mode for a limit. If the inverter refuses to do more than rest, it rests on for a while."""
        now=monotonic()
        if mode!=REST and (mode!=self.declined_mode or now>=self.declined_until):
            try: self._send(mode,power)
            except ModbusError as error:
                if not refused(error): raise
                self.declined+=1
                # At rest every limit is kept, but the way back to self-use must not stay closed unnoticed.
                if mode==AUTO and self.declined>=REFUSALS: raise
                self.declined_mode=mode
                self.declined_until=now+min(self.declined,REFUSALS-1)*REFUSED_STEP_S
            else:
                self.declined,self.declined_mode=0,None
                return
        self._send(REST)

    def _within(self,charge_w,discharge_w,demand=None):
        """The mode that keeps the battery within the limits, best without leaving self-use. In a group ``demand`` is
        what all storages together have to cover, or this one's part of it."""
        now=monotonic()
        most_charge,most_discharge=self.connection.allowed
        # No limit in a direction in which the battery allows no more anyway.
        any_charge=most_charge is not None and charge_w>=most_charge
        any_discharge=most_discharge is not None and discharge_w>=most_discharge
        if any_charge and any_discharge: return AUTO,0
        if demand is not None: return self._share(charge_w,any_discharge or discharge_w>=demand-1,discharge_w,demand),0
        surplus=self.surplus if now-self.surplus_at<=SURPLUS_S else None

        def fits(margin):
            return surplus is not None and (any_charge or surplus<=charge_w-margin) and (
                any_discharge or -surplus<=discharge_w-margin)
        if not fits(STEP_W): self.fits_since=None
        elif self.fits_since is None: self.fits_since=now
        # Nothing was commanded yet: the inverter is in self-use.
        mode,power=(AUTO,0) if self.limits_held is False else self.orders.sent or (None,0)
        if mode==AUTO and fits(0): return AUTO,0
        if self.fresh and self.fits_since is not None and now-self.fits_since>=HOLD_S: return AUTO,0
        # Where the battery only has to deliver, e.g. for a car that starts, it does not wait, unless that was just so.
        if self.fresh and self.fits_since is not None and surplus<0 and not charge_w and now-self.hurried_at>=HURRY_S:
            self.hurried_at=now
            return AUTO,0
        if surplus is None or not self.grid_charge_available: return REST,0
        # Leaving self-use never waits. A capped charge takes the surplus and nothing from the grid.
        capped=min(surplus,charge_w,MAX_POWER_W)
        if self.fresh:
            starts=mode==CHARGE or surplus>charge_w and (mode!=REST or now-self.changed_at>=HOLD_S)
        else:
            # Without a new reading a charge from the surplus only goes on, at most with the power it has.
            starts=mode==CHARGE and not self.grid_charging
            capped=min(capped,power)
        return (CHARGE,floor(capped)) if starts and capped>=STEP_W else (REST,0)

    def _share(self,charge_w,covers,discharge_w,demand):
        """The mode for the share of a group. What the whole house takes or gives is no measure for it."""
        now=monotonic()
        # The storages together take the surplus; how much of it is left for this one is not told.
        if demand<=0: return AUTO if charge_w>0 else REST
        if not covers and discharge_w>0: self.capped_at=now
        return AUTO if covers and now-self.capped_at>=HOLD_S else REST

    def _charge(self,watts):
        """Charge the battery with ``watts`` from PV and the grid."""
        if self.grid_charging and (self._excess() or self.idle_since is not None
                                   and monotonic()-self.idle_since>=START_S):
            # A battery that still comes down from its discharge does follow, only not in time.
            self.distrusted=self.excess_since is None or not self.fell or self._excess()
            self._give_up_charging('The battery does not follow the charging command')
        try: self._send(CHARGE,watts)
        except ModbusError as error:
            if not refused(error): raise
            self._give_up_charging('The device refuses the charging command',
                                   self.soc is not None and self.soc>=FULL_SOC)
        if not self.grid_charging: self._charging(True)

    def _charging(self,active):
        self.grid_charging=active
        self.idle_since=self.excess_since=self.fits_since=None

    def _give_up_charging(self,message,passing=False):
        """Control holds the charge instead until the next attempt. One that failed for a ``passing`` reason does not
        count."""
        self.failures+=not passing
        self.retry_at=monotonic()+(LATE_S if self.failures>=ATTEMPTS else RETRY_S)
        raise GridChargeUnavailable(message)

    @plugin_operation('apply')
    def _apply(self,command,states):
        connection=self.connection
        # Together with others the command carries the limits of the state of charge.
        self.pooled=command.min_soc is not None
        if self.keeping or self.locked:
            connection.fail('operating_mode',COMMAND,'The inverter does not survive a release',
                            self.keeping or 'inverter_stopped')
        connection.check_writable()
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection.check_state()
        self._check_mode()
        self._check_fallback()
        self.watched_at=None
        self._note()
        most=connection.allowed[0]
        if command.mode=='grid_charge' and not self.grid_charging and most==0:
            raise GridChargeUnavailable('The battery takes nothing at the moment, e.g. in the cold')
        charge_w=command.charge_w if most is None else min(command.charge_w,most)
        watts=floor(min(charge_w,MAX_POWER_W))
        if command.mode=='grid_charge' and watts>=STEP_W:
            self._charge(watts)
            return self._confirm()
        mode,power=self._within(charge_w,command.discharge_w if command.mode=='limits' else 0,command.net_demand_w)
        # Until something has to be limited the inverter is left alone.
        if mode==AUTO and self.limits_held is False: return
        self._limit(mode,power)
        # Not before the inverter has taken another command.
        if self.grid_charging: self._charging(False)
        self._confirm()

    # Release -------------------------------------------------------------------------------------------------

    @plugin_operation('release')
    def _release(self,states):
        """Back to self-use. The mark stays until the inverter was seen running without commands."""
        if self.limits_held is False or self.keeping or self.watched_at is not None: return
        connection=self.connection
        connection.identity()
        # The memory is unreadable: without a mode of this plugin there is nothing to end, but it is no proof either.
        unknown=self.limits_held is None
        if unknown and not connection.controllable: return
        connection.check_writable(ending=True)
        # Another inverter by now: there is nothing to give back.
        if self.limits_held is False: return
        mode,power=connection.mode()
        if unknown and mode not in KEPT: return
        if mode==STOPPED: return self._stopped()
        self.orders.shown(mode,power,monotonic())
        # Another control has taken over.
        if self._foreign(mode,power): return self._forget()
        self.repeats=0
        self._send(AUTO)
        self._charging(False)
        connection.read_fallback()
        if connection.stays_on: self._watch()
        else: self._keep_running('fallback_unsafe')

    def _watch(self):
        """From now on nothing is sent; the next readings show whether the inverter stays on."""
        # One that waits already, e.g. for the sun, says nothing by waiting.
        self.was_working,self.returned=self.connection.energy()[WORK_MODE] in SUPPLY,False
        self.watched_at=monotonic()

    def _after_release(self):
        """Control does not call the plugin once it has released the storage, so reading goes on watching."""
        if self.keeping is None and self.watched_at is None: return
        connection,now=self.connection,monotonic()
        try:
            connection.check_writable(ending=True)
            if self.limits_held is False: return
            mode,power=connection.mode()
            self.orders.shown(mode,power,now)
            if self.keeping: return self._keep(mode,power,now)
            # At once: whether anything else can be read does not matter any more.
            if mode==STOPPED: return self._stopped()
            age,state=now-self.watched_at,connection.energy()[WORK_MODE]
            # After a fault an inverter waits as well.
            if state in (FAULT,UPDATE): self.was_working=False
            if self.was_working and state==WAIT: self._stopped()
            elif state not in (*SUPPLY,WAIT):
                # Complete only once the inverter says that it works, or waits.
                if age>=UNREAD_S: self._unconfirmed()
            elif self._foreign(mode,power) or mode in KEPT and self.returned: self._forget()
            elif age>=LAG_S and mode==AUTO:
                self.returned=True
                # Not before the last command is over: only then does it show what the inverter does without any.
                if now-self.orders.sent_at>=WATCH_S: self._forget()
            elif age>=WATCH_S:
                # Self-use never showed: the command got lost, whatever the inverter had answered.
                if self.repeats<REPEATS:
                    # One that did not arrive or was refused does not count: it is sent again with the next reading.
                    self._send(AUTO)
                    self.repeats+=1
                    self._watch()
                else:
                    self._unconfirmed()
                    if now-self.orders.sent_at>=AGAIN_S: self._send(AUTO)
        except OSError as error:
            # Tried again with the next reading; this one names the cause itself if the device does not answer.
            connection.diagnostics['failure']=None
            if self.keeping:
                final=refused(error) or getattr(error,'reason',None) in ('control_unsupported','device_identity')
                if final or self._not_kept(now): self._note(error,COMMAND,KEEPING)
            elif now-self.watched_at>=UNREAD_S: self._unconfirmed()

    def _look_for_stop(self):
        """A measurement failed, so control gives no command now: the inverter may have been switched off."""
        connection=self.connection
        if not self.limits_held or self.keeping or self.watched_at is not None or not self.client.connected: return
        failure=connection.diagnostics['failure']
        try:
            connection.check_writable(ending=True)
            if self.limits_held and connection.mode()[0]==STOPPED: self._stopped()
        except OSError: pass  # The measurement names the cause.
        connection.diagnostics['failure']=failure

    def _keep(self,mode,power,now):
        """Repeat self-use, unless another control has taken over. An own mode may still be shown."""
        connection=self.connection
        # Switched off it does not wait for the next repetition.
        if mode==STOPPED: self.orders.certain=False
        others=self._foreign(mode,power) or self.orders.odd_since is not None
        if not others: self._send(AUTO)
        if others or mode==AUTO: self._note(group=KEEPING)
        elif self._not_kept(now):
            self._note(HardwareAPIError('The inverter does not show self-use',reason='settings_unconfirmed'),
                       COMMAND,KEEPING)
        if connection.read_fallback()!=self.kept_fallback and connection.stays_on:
            # The installer changed the setting: see whether the inverter stays on now.
            self._watch()
            self.keeping=None
            self._note()
            self._note(group=KEEPING)

    def _not_kept(self,now):
        """Whether the inverter has not shown self-use for too long although it is kept running."""
        return now-self.orders.proven>=LAG_S

    def _unconfirmed(self):
        self._note(HardwareAPIError('The inverter does not show self-use',reason='settings_unconfirmed'),COMMAND)

    def _stopped(self):
        """The inverter shut down without commands: switch it on again and lock control."""
        self.hold_limits(True,{**self.held_settings,'stopped':1})
        self.orders.certain=False
        self._keep_running('inverter_stopped')
        self._send(AUTO)

    def _keep_running(self,reason):
        """From now on self-use is repeated for as long as Home Assistant runs."""
        self.keeping,self.kept_fallback=reason,self.connection.fallback
        _LOGGER.warning('goodwe_modbus %s: the inverter is kept running with repeated commands; have register 47505 '
                        'checked before Home Assistant is stopped',reason)
        self._note(ModbusError('The inverter is kept running',reason=reason))

    def _note(self,error=None,address=FALLBACK,group='after_release'):
        """One notice after a release and one for commands that do not keep the inverter running. The first ends once
        the inverter was seen in self-use or is commanded again, the second once it shows self-use."""
        scope=getattr(self,'diagnostic_scope','plugin/battery')+'/'+group
        report_plugin_read(self,error=error,group=group,scope=scope,include_partial=False,
                           context={'stage':group,'address':address} if error else {},
                           failure_code='plugin_operation_failed',severity='error')


PLUGINS=(GoodWeModbus,)
