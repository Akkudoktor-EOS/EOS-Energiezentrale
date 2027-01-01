"""Solis hybrid inverters (S5 and S6 single-phase, S6 and RHI three-phase) over Modbus TCP.

Registers, signs and modes are those of the maker's "Communication Protocol for Energy Storage Inverters" Ver3.5.
The current limits of the battery (33143, 33144) are missing there; they are known from
https://github.com/Pho3niX90/solis_modbus (MIT) and https://github.com/wills106/homeassistant-solax-modbus
(Apache-2.0), which also show the order of the writes. Numbers of 32 bits have their high word first.

Registers an inverter does not have read 0, and it acknowledges writes to them. So an acknowledgement proves
nothing: every command is read back, and the measured battery power must follow.

Control (off by default) uses the remote dispatch, where the inverter offers it. Its values are lost when the inverter
is switched off, and it ends by itself after FAILSAFE_MIN without a new command, also when Home Assistant fails; no
setting of the user is changed. From version 2 on, blocked discharging is a mode of the inverter. It has none for a
limited power: there, for blocked discharging on version 1, and for charging from the grid (off by default as well),
the plugin sets the battery power and follows the house with every command. A data logger may show a command late or
answer with zeros now and then: neither ends the control, and the remote dispatch counts as given back only once the
inverter shows it.
"""
from copy import deepcopy
from math import floor, inf
from time import monotonic
from typing import NamedTuple

from ._transport.falling import FALL_W, Falling
from ._transport.modbus_device import connection_fields, refused, supply_alone
from ._transport.modbus_late import (
    LATE_S, OFF, REFUSED_MOST_S, REFUSED_STEP_S, REPEAT_S, START, TRIES, FreeLimits, LateDevice,
    ShownCommand, report_end,
)
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, WriteDurability, bounded, parameters, plugin_operation,
)

# The maker asks for more than 0.3 s between two requests and more than 0.7 s before a command.
PAUSE_S, COMMAND_PAUSE_S = .35, .75
# Types of inverters (35000). Those from 29.9 kW on have a second word for the power of the house.
LARGE = frozenset({0x2073, 0x2173, 0x2273, 0x2074})
SUPPORTED = LARGE | {0x2030, 0x2031, 0x2060, 0x2070, 0x2071, 0x2171, 0x2172, 0x2090, 0x2190, 0x2091, 0x2080, 0x2181,
                     0x2183}
# Input registers in the blocks they are read in, each as (first, count).
TYPE = 35000
OUTPUT, SOLAR, RATED, AC, STATUS = (33057, 39), 33057, 33067, 33079, 33095
BATTERY, VOLTAGE, DIRECTION, SOC = (33133, 18), 33133, 33135, 33139
AMPS, LOAD, BACKUP, POWER = 33143, 33147, 33148, 33149
METER, METER_VOLTAGE, EXPORT = (33251, 14), 33251, 33263
SECOND, SECOND_SOC, SECOND_VOLTAGE = (34278, 12), 34278, 34289
# States of the inverter (33095) that name its supply. The others, among them alarms and faults, do not; without a grid
# (0x1015) it is not known whether the backup output works.
SUPPLY = {3: 'grid', 4: 'backup', 0x1015: 'unknown'}
# No battery and no grid connection of a house has more: a value beyond is a wrong one.
MOST_W = 1000000
# High words of the power of the house, without and at the backup output.
LOAD_HIGH, LOAD_HIGHER, BACKUP_HIGHER = (34343, 2), 34343, 34344
# Remote dispatch: marker and version of the function, then its state.
DISPATCH, STATE, MARKER = 34502, 34504, 0xAA55
# Holding registers: type and, in the high byte, place of the meter; older remote control, role in a parallel system,
# and the parts of the remote dispatch.
METER_KIND, NO_PLACE, AT_GRID = 43140, 0, (1, 3)
OLD_REMOTE, PARALLEL, GENERAL, REALTIME, KEPT, SCHEDULE = 43135, 43391, 44100, 44105, (44111, 5), 44116
# The six periods of the schedule, their first register each being the switch.
PERIODS, PERIOD_LENGTH = 6, 14
# States of the remote dispatch, WAITING being on without an order; its modes: battery at rest, battery power as
# commanded, self-consumption.
STOPPED, WAITING, RUNNING, SCHEDULED = 0, 1, 2, 3
STANDBY, BATTERY_POWER, SELF_USE = 1, 2, 5
# Switches (44108), two bits each; one that is left at 0 keeps its last value.
PV_STAYS_ON, GRID_CHARGE, NO_GRID_CHARGE, DISCHARGE, NO_DISCHARGE = 0x0001, 0x0010, 0x0020, 0x0400, 0x0800
POWER_UNIT_W = 10
UNLIMITED = 0xFFFF

# The inverter ends the remote dispatch after FAILSAFE_MIN without a command; RENEW_S leaves two renewals to spare. The
# values in the inverter are compared with the last command before every new one and until they are shown.
FAILSAFE_MIN, RENEW_S = 3, 60
# So long after it was sent last, an order is over in any case and no longer shown, even late.
OVER_S = FAILSAFE_MIN*60+LATE_S
# Ended this often within this time by something else, the battery is driven by another control.
ENDED_OFTEN, ENDED_S = 4, 600
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# Smaller changes of the battery power are not worth a command. Less power to charge with from the grid is: the grid
# connection may not give more.
STEP_W, LESS_W = 100, 10
# A battery that allows less than this at present is cold, full or empty: that is not its rating.
COLD_W = 2000
# How long the battery may not follow, as the measurements may be late: with a multiple of the power after a command
# (the maker's documents disagree about the unit, W or 10 W), with more than was asked for or in the other direction, or
# with next to nothing when it is to charge from the grid.
PATIENCE_S = {'multiple': 10, 'excess': 150, 'idle': 180}
EFFECT_MARGIN_W, EFFECT_SHARE, MULTIPLE = 300, .1, 3
# Next to nothing is less than this share of the power asked for, and for a small one less than IDLE_W or half of it.
IDLE_SHARE, IDLE_W = .2, 100
# The battery may still have the power of a command from this time.
FOLLOWS_S = 30
FULL_SOC = 95
# A charge from the grid that had no effect is tried again after this time.
RETRY_S = 900
# After this many failures in a row it is only tried a few times a day: a battery may be empty and in standby.
ATTEMPTS, SELDOM_S = 3, 6*3600


def s16(word):
    return word-65536 if word>=32768 else word


def u32(data,register):
    """An unsigned value, high word first."""
    return data[register]<<16 | data[register+1]


def s32(data,register):
    value=u32(data,register)
    return value-(1<<32) if value>>31 else value


class Sample(NamedTuple):
    """Measurements of one moment; battery power with charging positive, grid power with import positive."""
    taken: float
    soc: int | None
    watts: int | None
    grid: int | None
    house: int | None
    solar: int
    ac: int
    rated_w: int
    #: What the battery allows at present for charging and for discharging; 0 where it does not say.
    allowed: tuple


class Order(NamedTuple):
    """A command of the remote dispatch; battery power in W, charging positive."""
    mode: int
    watts: int
    switches: int

    @property
    def words(self):
        power=int(self.watts/POWER_UNIT_W) & 0xFFFFFFFF
        return [self.mode,power>>16,power & 0xFFFF,self.switches]

    @property
    def key(self):
        # Whether the grid may charge it means nothing to a resting battery.
        return self.mode,self.switches & ~(GRID_CHARGE | NO_GRID_CHARGE if self.mode==STANDBY else 0)

    def matches(self,values):
        """Whether these are its values in the inverter."""
        return values[:3]==self.words[:3] and runs(self.key,values)


def runs(key,values):
    """Whether the inverter shows this mode with these switches; a switch left at 0 shows its last value."""
    mode,switches=key
    return values[0]==mode and all(values[3]>>bit & 3==switches>>bit & 3
                                   for bit in range(0,16,2) if switches>>bit & 3)


class SolisConnection(LateDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        self.type=self.version=self.sample=self.kept=None
        # What the inverter has told about the grid last, and whether the last measurements did.
        self.supply,self.told=None,False
        # Once found these stay: later zeros may be an answer without content.
        self.two_batteries=self.grouped=self.offered=False

    def block(self,registers,stage):
        """Input registers by their number."""
        first,count=registers
        return dict(zip(range(first,first+count),self.certain(self.inputs,first,count,stage)))

    def identify(self):
        self.version=self.kept=None
        kind=self.certain(self.inputs,TYPE,1,'identity')[0]
        # An inverter that was known before has only given an answer without content.
        if not kind: self.unread('identity',TYPE,1,'invalid_response' if self.type else 'device_identity')
        self.type=kind
        if self.type not in SUPPORTED: self.fail('identity',TYPE,'Expected a Solis hybrid inverter','device_identity')
        second=self.block(SECOND,'second_battery')
        self.two_batteries=self.two_batteries or 1<=second[SECOND_SOC]<=100 and second[SECOND_VOLTAGE]>0

    def house(self,data):
        """Power of the house including the backup output, which may also feed in."""
        load,backup=data[LOAD],s16(data[BACKUP])
        if self.type in LARGE:
            high=self.block(LOAD_HIGH,'telemetry')
            load,backup=high[LOAD_HIGHER]<<16 | load,s32({0:high[BACKUP_HIGHER],1:data[BACKUP]},0)
        return max(0,load+backup)

    def read(self):
        self.diagnostics['failure']=None
        self.sample,self.told=None,False
        self.problems.clear()
        self.identity()
        data=self.block(OUTPUT,'telemetry')
        if not any(data.values()): self.unread('telemetry',*OUTPUT)
        told=SUPPLY.get(data[STATUS])
        if told: self.supply,self.told=told,True
        data|=self.block(BATTERY,'telemetry')
        soc=watts=grid=house=None
        # Without a battery the state of charge is 0. The values of one of two batteries would mislead.
        if data[SOC] and not self.two_batteries:
            soc=bounded(data[SOC],1,100)
            sign={0:1,1:-1}.get(data[DIRECTION])
            if sign is not None: watts=bounded(sign*abs(s32(data,POWER)),-MOST_W,MOST_W)
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,POWER)
        if self.grid:
            data|=self.block(METER,'telemetry')
            # An inverter without a meter reports 0 W; a meter also reports its voltage.
            if data[METER_VOLTAGE] or s32(data,EXPORT): grid=bounded(-s32(data,EXPORT),-MOST_W,MOST_W)
            if grid is not None: house=self.house(data)
            else:
                for key in ('grid','house_total'): self.problem(key,EXPORT)
        # The battery is asked in 0.1 A and 0.1 V.
        allowed=tuple(data[AMPS+way]*data[VOLTAGE]/100 for way in (0,1))
        self.sample=Sample(monotonic(),soc,watts,grid,house,u32(data,SOLAR),s32(data,AC),data[RATED]*10,allowed)
        return self.sample

    def recent(self):
        """The measurements of this cycle, or new ones."""
        if self.sample is None or monotonic()-self.sample.taken>SAMPLE_MAX_AGE_S: self.read()
        return self.sample

    def meter_at_grid(self):
        """Whether the meter is at the grid connection, unless the inverter does not tell its place."""
        kind=self.certain(self.optional_holdings,METER_KIND,1,'meter_kind')
        return kind is None or kind[0]>>8 in (NO_PLACE,*AT_GRID)

    def check_dispatch(self):
        """Version of the remote dispatch; refused where the inverter does not offer it or works with others."""
        if self.version is None:
            found=self.certain(self.optional_inputs,DISPATCH,2,'remote_dispatch')
            # An inverter without it answers with zeros, too; so that is only believed after a while, and not at all if
            # it was there before.
            if found==[0,0]:
                self.unread('remote_dispatch',DISPATCH,2,
                            'invalid_response' if self.offered else 'remote_control_unsupported')
            if found is None or found[0]!=MARKER or not found[1]: self.unsupported(DISPATCH)
            parallel=self.certain(self.optional_holdings,PARALLEL,1,'parallel_system')
            self.grouped=self.grouped or parallel not in (None,[0])
            if self.grouped: self.unsupported(PARALLEL)
            self.version,self.offered=found[1],True
        return self.version

    def unsupported(self,address):
        self.fail('remote_dispatch',address,'This inverter cannot be controlled remotely','remote_control_unsupported')

    def state(self):
        """State of the remote dispatch; from version 2 on, the high byte is its mode."""
        return self.certain(self.inputs,STATE,1,'remote_state')[0] & 0xFF

    def values(self):
        """Mode, battery power and switches the inverter shows."""
        return self.certain(self.holdings,REALTIME,4,'remote_dispatch')

    def time_limit(self):
        """Minutes after which the inverter ends the remote dispatch by itself; None if it does not show that, or not
        yet: a data logger may show the time before the start."""
        try: words=self.optional_holdings(GENERAL,2,'remote_dispatch')
        except DeviceReadError: return None
        return words[1] if words and words[0] else None

    def older_remote_control(self):
        return bool(self.holdings(OLD_REMOTE,1,'other_control')[0])

    def scheduled(self):
        """Whether a period of the schedule is switched on; the inverter prefers it to every command."""
        half=PERIODS*PERIOD_LENGTH//2
        return any(any(self.holdings(first,half,'other_control')[::PERIOD_LENGTH])
                   for first in (SCHEDULE,SCHEDULE+half))

    def _command(self,address,words):
        self.client.pause=COMMAND_PAUSE_S
        try: self._request('remote_dispatch',address,len(words),lambda: self.client.send(address,words),True)
        finally: self.client.pause=PAUSE_S

    def start(self):
        """Switch the remote dispatch on; the battery rests until an order follows."""
        self._command(GENERAL,[1,FAILSAFE_MIN,0,UNLIMITED,UNLIMITED])

    def order(self,order):
        if self.kept is None:
            kept=self.certain(self.holdings,*KEPT,'remote_dispatch')
            # Zeros would switch PV off from version 3 on.
            if self.version>=3 and not any(kept): self.unread('remote_dispatch',*KEPT)
            self.kept=kept
        # The rest of the block goes back as it was.
        self._command(REALTIME,[*order.words,0,100,*self.kept])

    def stop(self):
        """Switch the remote dispatch off."""
        self._command(GENERAL,[0])


class SolisModbus(BatteryDriver):
    info=PluginInfo('solis_modbus','Solis Hybrid / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # The power a vehicle needs from the battery and, without a meter of its own, the demand of the house.
    uses_dispatch_context=True
    # The maker: all values of the remote dispatch are lost when the power is off.
    write_durability=WriteDurability(volatile=frozenset({'remote_mode','remote_power','remote_timeout'}))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=SolisConnection(values)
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
        self.grid_charge=values['grid_charge_supported']
        # The last order, None while nothing of this plugin is in effect; when it was acknowledged, None while that is
        # open; whether it is to charge from the grid.
        self.current=self.sent_at=None
        self.charging=False
        self.limits=FreeLimits()
        # The commands sent, and when the one in the inverter was last compared with them; the orders among them with
        # the time they were last sent, and the one that was last shown. When the older remote control was last asked.
        self.commands=ShownCommand()
        self.checked_at=self.others_at=None
        self.orders={}
        self.seen=None
        # Whether the last one shown was replaced longer ago than the inverter may be late.
        self.outdated=False
        # When an order was sent last, or after a restart, when the plugin first looked for one; when it last switched
        # the remote dispatch on, and when something else ended it.
        self.started_at=self.switched_at=None
        self.ended=[]
        # Whether the one from before a restart was ended.
        self.former_ended=False
        # Whether the inverter has shown its time limit since it was switched on.
        self.limited=False
        # What the inverter told last about the grid, and when.
        self.supply=None
        # Battery power before the order; how and since when it does not follow, and whether the order was repeated;
        # when a charge may be tried again.
        self.before=0
        self.deviation=self.retry_at=None
        self.repeated=False
        self.falling=Falling()
        # Refusals of a charge, and charges without effect, one after the other.
        self.refusals=self.failures=0

    def _written_register(self,address,words):
        if address==REALTIME and words[0]==BATTERY_POWER: self.written('remote_power',s32(words,1)*POWER_UNIT_W)
        elif address==REALTIME: self.written('remote_mode',words[0])
        elif words[0]: self.written('remote_timeout',words[1])
        else: self.written('remote_mode',0)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return (self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)
                and not self._takes_nothing(self.connection.sample))

    def _takes_nothing(self,sample):
        """Whether the battery cannot be charged at the moment, e.g. in the cold. That is no failed attempt: it is
        charged as soon as it takes something. A nearly full one is no failure."""
        if sample is None: return False
        charge,discharge=sample.allowed
        return bool(discharge) and not charge and (sample.soc or 0)<FULL_SOC

    def close(self):
        self.client.close()

    def _read(self,states,now):
        try: sample=self.connection.read()
        except OSError as error: return supply_alone(self,error,self._supply(now),now)
        self._watch(sample)
        if self.current is None and self.started_at is not None and self.limits_held is not False:
            try: self._settle()
            except OSError:
                # The measurements are complete; the state is asked again with the next ones.
                self.connection.diagnostics['failure']=None
                if self.limits_held is not False: report_end(self,self._over())
        values={'solar':sample.solar,'inverter_ac':sample.ac}
        if self.connection.grid: values.update(grid=sample.grid,house_total=sample.house)
        def stamp(value): return None if value is None else now
        charge,discharge=(None,None) if sample.watts is None else (max(0,sample.watts),max(0,-sample.watts))
        return BatteryReading(sample.soc,charge,discharge,stamp(sample.soc),stamp(charge),stamp(discharge),
                              {key:Measurement(value,stamp(value)) for key,value in values.items()},self._supply(now))

    def _supply(self,now):
        """What the inverter has told about the grid last. One that it does not repeat becomes unknown to the control,
        which pauses then: starting, alarms and faults may also mean that the grid is gone."""
        told=self.connection.supply
        if told and (self.connection.told or self.supply is None or self.supply.mode!=told):
            self.supply=PowerSupplyReading(told,now)
        return self.supply

    def _maximum(self,sample):
        """Greatest charging and discharging power at present."""
        if not sample.rated_w and not any(sample.allowed):
            self.connection.unread('power_limits',AMPS,2)
        # A full battery reports no charging current; both directions are rated alike then.
        return tuple(max(1,floor(min(watts for watts in (sample.rated_w,own or other) if watts)))
                     for own,other in zip(sample.allowed,reversed(sample.allowed)))

    def _possible(self,sample):
        """Charging and discharging power the battery really takes and gives at present: none in a direction that it
        does not allow while it allows the other."""
        return tuple(most if own or not other else 0 for most,own,other in
                     zip(self._maximum(sample),sample.allowed,reversed(sample.allowed)))

    @plugin_operation('power_limits')
    def power_limits(self,states):
        return self._possible(self.connection.recent())

    def nameplate(self):
        """Maximum powers of the battery and whether the inverter measures the grid; it does not tell the size."""
        try:
            sample=self.connection.read()
            # What the battery allows at the moment falls when it is cold, full or empty, but not for both directions
            # alike: the larger one is closest to its rating.
            power=max(self._maximum(sample))
            if power<COLD_W: power=None
            at_grid=sample.grid is not None and self.connection.meter_at_grid()
            return BatteryNameplate(None,power,power,hybrid=True,grid_meter=at_grid or None)
        finally: self.client.close()

    def _watch(self,sample):
        """Note since when the battery power does not follow the order."""
        kind=None
        if self.current is not None and sample.watts is not None:
            target,watts=self.current.watts,sample.watts
            margin=max(EFFECT_MARGIN_W,abs(target)*EFFECT_SHARE)
            highest=inf if self.current.mode==SELF_USE else max(0,target)
            if not min(0,target)-margin<=watts<=highest+margin:
                kind='excess'
                # It rose to that with the order; a battery that is only slow to give way did not, even if its power
                # swings.
                rose=(abs(watts)>abs(self.before)+max(margin,FALL_W)
                      or self.deviation is not None and self.deviation[0]=='multiple')
                asked=[abs(order.watts) for order,since in self.orders.items() if monotonic()-since<=FOLLOWS_S]
                if watts*target>0 and abs(watts)>MULTIPLE*max(asked+[abs(target)])+margin and rose: kind='multiple'
            elif self.charging and watts<max(IDLE_SHARE*target,min(IDLE_W,target/2)):
                # A nearly full battery takes little power; that is no failure.
                if (sample.soc or 0)<FULL_SOC: kind='idle'
            elif self.charging: self.failures=0
        if self.deviation is None or self.deviation[0]!=kind:
            self.deviation,self.repeated=(kind,monotonic()),False
            if kind=='excess': self.falling.start(sample.watts)
        # Some inverters take minutes to come down.
        elif kind=='excess' and self.falling.goes_on(sample.watts): self.deviation=(kind,monotonic())

    def _check_effect(self,charging):
        """End the remote dispatch of a battery that does not follow it."""
        # One that has ended by itself need not be followed.
        if self._ran_out(): self.deviation=None
        kind,since=self.deviation or (None,0)
        # A charge that is over needs no effect.
        if kind is None or kind=='idle' and not charging: return
        if kind!='multiple':
            if monotonic()-since<REPEAT_S: return
            # The order may be lost although it was acknowledged. It is repeated before the battery is blamed.
            if not self.repeated: self.sent_at,self.repeated=None,True
        if monotonic()-since<PATIENCE_S[kind]: return
        # An order that is not shown is not the battery's fault: the inverter has not taken it, or something else has
        # ended it. But too much power has to end at once.
        state=self._compare()
        if state=='ended': self._ended()
        if state!='shown' and kind!='multiple': return
        self._end()
        if kind=='idle': self._decline_charge('The battery does not follow the charging command')
        self.connection.fail('battery_power',POWER,'The battery does not follow the commands','battery_not_following')

    def _decline_charge(self,message,failed=True):
        """Control holds the charge instead until the next attempt: soon after a refusal, later after one that
        failed, and less and less often."""
        if failed:
            self.failures+=1
            seconds=RETRY_S if self.failures<ATTEMPTS else SELDOM_S
        else:
            self.refusals+=1
            seconds=min(REFUSED_MOST_S,self.refusals*REFUSED_STEP_S)
        self.retry_at=monotonic()+seconds
        raise GridChargeUnavailable(message)

    def _limits(self,command,sample):
        """Limits for charging and discharging, None where there is nothing to limit."""
        most_charge,most_discharge=self._maximum(sample)
        # A vehicle must not start on a support that will not come.
        support=self._possible(sample)[1] if command.mode=='limits' else 0
        if support<command.required_discharge_w: raise ValueError('The battery cannot support the vehicle')
        charge=floor(min(most_charge,command.charge_w))
        if command.mode=='grid_charge': return charge,None
        discharge=0 if command.mode=='block_discharge' else floor(min(most_discharge,command.discharge_w))
        # A full battery takes no more in any case.
        free_charge=self.limits.free('charge',command.charge_w,most_charge) or sample.soc==100
        free_discharge=self.limits.free('discharge',discharge and command.discharge_w,most_discharge)
        return None if free_charge else charge,None if free_discharge else discharge

    def _order(self,command,charge,discharge,sample,version):
        """The order of the remote dispatch for a command with limits."""
        # Every switch in use is set each time: 0 would keep its last value.
        switches=PV_STAYS_ON | (DISCHARGE if version>=2 else 0)
        if command.mode=='grid_charge': return Order(BATTERY_POWER,charge,switches|GRID_CHARGE)
        switches|=NO_GRID_CHARGE
        blocked=discharge is not None and discharge<STEP_W
        if blocked and charge is None and version>=2: return Order(SELF_USE,0,switches-DISCHARGE+NO_DISCHARGE)
        if blocked and charge is not None and charge<STEP_W: return Order(STANDBY,0,switches)
        # The own meter is measured together with the battery and never older than that.
        demand=command.net_demand_w if sample.grid is None else sample.grid-sample.watts
        if demand is None: self.connection.unread('grid_power',EXPORT)
        most_charge,most_discharge=self._maximum(sample)
        highest,lowest=most_charge if charge is None else charge,-(most_discharge if discharge is None else discharge)
        return Order(BATTERY_POWER,int(max(lowest,min(highest,-demand))),switches)

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or had no effect')
        connection=self.connection
        connection.identity()
        self._after_gap()
        sample=connection.recent()
        # They may be there again soon, unless there are two batteries.
        if sample.soc is None or sample.watts is None:
            reason='telemetry_missing' if connection.two_batteries else 'invalid_response'
            connection.unread('battery_power',SOC,1,reason)
        if charging and self._takes_nothing(sample): raise GridChargeUnavailable('The battery takes nothing now')
        self._check_effect(charging)
        charge,discharge=self._limits(command,sample)
        if charge is None and discharge is None:
            if self._give_back() is False: self._wait()
            return
        self._command(self._order(command,charge,discharge,sample,self._check_device()),charging,sample)

    def _command(self,order,charging,sample):
        """Send an order if it is new, due, or not shown yet."""
        now,connection=monotonic(),self.connection
        if self.current is None: self._start()
        starts=self.current is None or self.sent_at is None or self._ran_out()
        due=starts or now-self.sent_at>=RENEW_S
        changes=self.current is None or self._changes(order,charging)
        # Another control may have taken over since the last order: that is looked up before anything is written.
        if self.current is not None and (due or changes or not self.commands.shown):
            if (now-self.others_at>=RENEW_S or charging and not self.charging) and self._older_control():
                self._end()
                self._refuse_foreign()
            state=self._compare()
            if state=='ended': self._ended()
            if state=='stuck' and order.key==self.commands.last: self._not_taken(charging)
            if not self.limited: self._check_limit(charging)
            # The command that switches the remote dispatch on may be lost as well.
            starts=starts or state in ('ended','stuck') or state=='late' and now-self.sent_at>=REPEAT_S
        if not (starts or due or changes): return
        # The orders sent are kept with the mark: after a restart another one is that of another control.
        keys=order.key,self._rest().key
        self.hold_limits(True,{**self.held_settings,**{f'order_{mode}_{bits}':mode<<16 | bits for mode,bits in keys}})
        earlier=(self.current,self.sent_at,self.started_at,self.charging,self.before,self.orders,
                 deepcopy(self.commands))
        # Without an acknowledgement it may be in effect all the same; it is sent again.
        self.current,self.sent_at,self.started_at=order,None,now
        self.charging,self.before=charging,sample.watts
        # Switched on, even once more, the inverter rests until the order follows.
        self._note(order,starts and self.commands.taken)
        try:
            if starts:
                self.switched_at=now
                connection.start()
                self._check_limit(charging)
            connection.order(order)
        except ModbusError as error:
            if refused(error):
                # The one before is still in effect, unless the inverter was switched on once more.
                if not starts:
                    (self.current,self.sent_at,self.started_at,self.charging,self.before,self.orders,
                     self.commands)=earlier
                if charging: self._decline_charge('The inverter refuses the charging command',False)
                # Perhaps it was switched off meanwhile: with the next order it is switched on again.
                self.sent_at=None
            raise
        self.sent_at=now
        if charging: self.refusals=0
        if not self.commands.shown: self._compare()

    def _not_taken(self,charging):
        """An order the inverter has not taken for so long is not sent any more: it might still take it when refused
        here."""
        if charging: self._decline_charge('The inverter does not take the charging command')
        self.connection.fail('remote_dispatch',REALTIME,'The inverter does not take the command','readback_mismatch',4)

    def _check_limit(self,charging):
        """End a remote dispatch that would go on for another time without this plugin, a charge perhaps for a day."""
        minutes=self.connection.time_limit()
        self.limited=minutes==FAILSAFE_MIN
        if minutes in (None,FAILSAFE_MIN): return
        self._end()
        if charging: self._decline_charge('The inverter keeps another time limit')
        self.connection.fail('remote_dispatch',GENERAL+1,'The inverter keeps another time limit','readback_mismatch')

    def _changes(self,order,charging):
        """Whether an order differs enough from the last one to be sent."""
        before=self.current.watts
        return (order.key!=self.current.key
                or abs(order.watts-before)>=(LESS_W if charging and order.watts<before else STEP_W))

    def _note(self,order,anew=False):
        """Note an order before it is sent."""
        now=monotonic()
        self.commands.add(order.key,anew)
        self.orders={sent:since for sent,since in self.orders.items() if now-since<=OVER_S}
        self.orders[order]=now

    def _compare(self):
        """Compare the inverter with the last command (``ShownCommand.judge``); refuse another control."""
        state=self.connection.state()
        self.checked_at=monotonic()
        shown=self._shown(state)
        # One that waits without having been switched on by this plugin waits for another control.
        waits=self.switched_at is not None and self.checked_at-self.switched_at<=LATE_S
        judged='foreign' if state==SCHEDULED or shown==START and not waits else self.commands.judge(shown)
        if judged=='foreign': self._foreign()
        # The kind is the same, but not its power.
        return 'stuck' if judged=='shown' and state==RUNNING and self.outdated else judged

    def _values(self,state):
        values=self.connection.values()
        # Only an inverter that waits for its first order has none.
        if state==RUNNING and not any(values): self.connection.unread('remote_dispatch',REALTIME,4)
        return values

    def _shown(self,state):
        """Key of the command the inverter shows; None for the last one with values the inverter may have changed."""
        if state==STOPPED: return OFF
        values=self._values(state)
        own=*self.orders,*filter(None,[self.seen])
        # Of several like that, the one sent last.
        def sent_at(order): return self.orders.get(order,-inf)
        shown=max((order for order in own if order.matches(values)),key=sent_at,default=None)
        self.outdated=shown is not None and self.checked_at-sent_at(shown)>OVER_S
        if shown is not None: self.seen=shown
        # Switched on, but without an order in effect; a battery that is to rest does that anyway.
        if state==WAITING and (shown is None or self.current is None or self.current.mode!=STANDBY): return START
        if shown is not None: return shown.key
        # Of orders from before a restart the power is not known.
        for key in self.commands.keys():
            if key!=OFF and runs(key,values): return key
        return None if self.current is not None and values[0]==self.current.mode else (values[0],values[3])

    def _older_control(self):
        """Whether the older remote control is switched on, which the state of the remote dispatch does not tell."""
        found=self.connection.older_remote_control()
        self.others_at=monotonic()
        return found

    def _refuse_foreign(self):
        self.connection.fail('remote_state',STATE,'Another control drives the battery','forcible_foreign')

    def _foreign(self):
        """Refuse to command a battery that something else drives; the release does not end that either."""
        self._anew()
        # Nothing of this plugin is waited for any more.
        self.started_at=-inf
        self.ended.clear()
        report_end(self,False)
        self.hold_limits(False)
        self._refuse_foreign()

    def _anew(self):
        """Know of no order any more, as after a restart of Home Assistant."""
        self.commands=ShownCommand()
        self.current=None

    def _after_gap(self):
        """After a time in which the own order has run out and can no longer be shown, start as after a restart."""
        if self._over() and self.commands.last is not None:
            # After an end that the inverter has acknowledged, what still runs is of another control.
            self.former_ended=self.commands.last==OFF and self.sent_at is not None
            self._anew()

    def _check_device(self):
        """The version of the remote dispatch, looked up before anything is written: an inverter that was identified
        anew may be another one, or work differently now."""
        try: return self.connection.check_dispatch()
        except ModbusError as error:
            # What still runs there ends by itself; the mark stays until the inverter shows that.
            if error.reason=='remote_control_unsupported' and self.current is not None: self._forget()
            raise

    def _wait(self):
        """Nothing is sent while a former remote dispatch may still run, so the command is not confirmed either:
        control pauses instead of setting other storages against this one."""
        self.connection.fail('remote_state',STATE,'A former remote dispatch may still run','former_command')

    def _start(self):
        """Before the first order: refuse to command a battery that something else drives."""
        # Whatever has changed them since the last run stays in effect.
        self.connection.kept=None
        if self._older_control() or self.connection.scheduled(): self._foreign()
        if self._former_runs(): self._wait()
        self._compare()
        report_end(self,False)

    def _former_runs(self):
        """After a restart of Home Assistant or a long gap: True while a remote dispatch from before may still run.

        One with an order that this plugin has sent is ended once, however long it has been running: something else
        may have kept it going. Without the orders sent, e.g. under a new address, nobody knows whose it is: it is
        neither taken over nor ended, as the own ends by itself after its time limit. What then still runs is of
        another control, as is an order this plugin has not sent.
        """
        if self.commands.last is not None: return False
        # Its time counts from here even if the state cannot be read.
        if self.started_at is None: self.started_at=monotonic()
        state=self.connection.state()
        former=[(value>>16,value & 0xFFFF) for value in self.held_settings.values()]
        if state!=STOPPED:
            if state==SCHEDULED: self._foreign()
            # Nothing is remembered, but the time limit may be the one of this plugin.
            if self.limits_held is False and self.connection.time_limit() not in (None,FAILSAFE_MIN): self._foreign()
            if former and state==RUNNING:
                values=self._values(state)
                own=any(order.matches(values) for order in self.orders)
                # After a restart the power is not known any more, even if the end was sent since.
                if all(order.mode==STANDBY for order in self.orders): own=own or any(runs(key,values) for key in former)
                if not own: self._foreign()
            if former and not self.former_ended:
                self._check_device()
                self.connection.stop()
                self.former_ended,self.started_at=True,monotonic()
                state=self.connection.state()
            elif self._over(): self._foreign()
        if state!=STOPPED: return True
        # One that was started just before the restart may be shown late.
        if self.limits_held is not False and not self._over():
            self.commands.expect(former)
            self.switched_at=self.started_at
        self.commands.add(OFF)
        self.checked_at=monotonic()
        return False

    def _forget(self):
        """Nothing of this plugin is to be in effect any more; the inverter may still show it."""
        self.commands.add(OFF)
        self.current=self.deviation=None
        self.charging=False
        self.checked_at=self.sent_at=monotonic()

    def _ended(self):
        """The inverter has ended the remote dispatch itself, or something else has."""
        now=monotonic()
        # After its restart the inverter has forgotten all values.
        self.connection.kept=None
        self.ended=[since for since in self.ended if now-since<ENDED_S]+[now]
        if len(self.ended)>=ENDED_OFTEN: self._foreign()

    def _rest(self):
        return Order(STANDBY,0,PV_STAYS_ON | (DISCHARGE if self._check_device()>=2 else 0))

    def _switch_off(self):
        rest=self._rest()
        # The rest lasts for the whole time limit if only the second command is lost.
        self.started_at=monotonic()
        # No power is left for the next one that uses the remote dispatch.
        self.connection.order(rest)
        self.connection.stop()

    def _end(self):
        """End the remote dispatch: the inverter works as the user has set it again."""
        rest=self._rest()
        # Without an acknowledgement the end may be in effect all the same; the next order starts anew.
        self.sent_at=None
        # Not skipped because the inverter shows no remote dispatch: that may be late.
        self._note(rest)
        self._switch_off()
        self._forget()
        self._settle()

    def _settle(self):
        """Clear the mark once the inverter shows that the remote dispatch is off, and not only an old value.

        Until that is sure, the end is repeated a few times. After its time limit the remote dispatch should be over
        in any case; an inverter that goes on showing it is reported.
        """
        if self._former_runs(): return
        now,over=monotonic(),self._over()
        if (self.commands.taken or over) and now-self.checked_at<REPEAT_S: return
        state,again=self._compare(),self.commands.times<=TRIES
        report_end(self,over and state!='shown')
        # The inverter may have taken only the second of the two commands and still have the power.
        if self.commands.shown and not (again and any(self.connection.values()[1:3])): self.hold_limits(False)
        elif again and now-(self.sent_at or 0)>=REPEAT_S:
            self.commands.add(OFF)
            self._switch_off()
            self.sent_at=now

    def _ran_out(self):
        """Whether the own remote dispatch was not renewed in time and has ended by itself, even if it is still
        shown."""
        return self.started_at is not None and monotonic()-self.started_at>=FAILSAFE_MIN*60

    def _over(self):
        """Whether an own remote dispatch should be over and shown as such in any case."""
        return self.started_at is not None and monotonic()-self.started_at>=OVER_S

    @plugin_operation('release')
    def _release(self,states):
        self._give_back()

    def _give_back(self):
        """End the remote dispatch. Without one nothing is written; False while one from before a restart may still
        run."""
        # An end the inverter has not acknowledged is none.
        ended=self.commands.last==OFF and self.sent_at is not None
        if self.current is None and (ended or self.limits_held is False): return
        self.connection.identity()
        self._after_gap()
        if self._former_runs(): return False
        try: self._compare()
        except OSError as error:
            # Another control is not ended. Without an answer the end is sent all the same.
            if getattr(error,'reason',None)=='forcible_foreign': raise
        self._end()


PLUGINS=(SolisModbus,)
