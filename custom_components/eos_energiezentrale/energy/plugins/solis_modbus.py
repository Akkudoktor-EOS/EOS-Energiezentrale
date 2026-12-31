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
the plugin sets the battery power and follows the house with every command.
"""
from math import floor, inf
from time import monotonic
from typing import NamedTuple

from ._transport.modbus_device import ModbusDevice, connection_fields
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, WriteDurability, bounded, parameters, plugin_operation,
)

# The maker asks for more than 0.3 s between two requests and more than 0.7 s before a command.
PAUSE_S, COMMAND_PAUSE_S = .35, .75
# Types of inverters (35000). The larger and the American ones are only read.
CONTROLLED = frozenset({0x2030, 0x2031, 0x2060, 0x2070, 0x2071, 0x2171, 0x2172, 0x2090, 0x2190, 0x2091})
READ_ONLY = frozenset({0x2073, 0x2173, 0x2273, 0x2074, 0x2080, 0x2181, 0x2183})
# Input registers in the blocks they are read in, each as (first, count).
TYPE = 35000
OUTPUT, SOLAR, RATED, AC = (33057, 24), 33057, 33067, 33079
BATTERY, VOLTAGE, DIRECTION, SOC = (33133, 18), 33133, 33135, 33139
AMPS, LOAD, BACKUP, POWER = 33143, 33147, 33148, 33149
METER, METER_VOLTAGE, EXPORT = (33251, 14), 33251, 33263
SECOND, SECOND_SOC, SECOND_VOLTAGE = (34278, 12), 34278, 34289
# Remote dispatch: marker and version of the function, then its state.
DISPATCH, STATE, MARKER = 34502, 34504, 0xAA55
# Holding registers: older remote control, role in a parallel system, and the parts of the remote dispatch.
OLD_REMOTE, PARALLEL, GENERAL, REALTIME, KEPT, SCHEDULE = 43135, 43391, 44100, 44105, (44111, 5), 44116
# The six periods of the schedule, their first register each being the switch.
PERIODS, PERIOD_LENGTH = 6, 14
# States of the remote dispatch, and its modes: battery at rest, battery power as commanded, self-consumption.
STOPPED, WAITING, RUNNING, SCHEDULED = 0, 1, 2, 3
STANDBY, BATTERY_POWER, SELF_USE = 1, 2, 5
# Switches (44108), two bits each; one that is left at 0 keeps its last value.
PV_STAYS_ON, GRID_CHARGE, NO_GRID_CHARGE, DISCHARGE, NO_DISCHARGE = 0x0001, 0x0010, 0x0020, 0x0400, 0x0800
POWER_UNIT_W = 10
UNLIMITED = 0xFFFF

# The inverter ends the remote dispatch after FAILSAFE_MIN without a command; RENEW_S leaves two renewals to spare.
FAILSAFE_MIN, RENEW_S = 3, 60
# A command is read back this often, each a pause apart.
CONFIRM_READS = 10
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# Smaller changes of the battery power are not worth a command.
STEP_W = 100
# What the battery can take changes with its voltage. A limit just below that is none.
FULL_SHARE = .85
# How long the battery may not follow: with a multiple of the power after a command (the maker's documents
# disagree about the unit, W or 10 W; seen in two readings), in the other direction, with more than was asked for, or
# with next to nothing when it is to charge from the grid.
PATIENCE_S = {'multiple': 4, 'opposite': 30, 'excess': 60, 'idle': 180}
EFFECT_MARGIN_W, EFFECT_SHARE, MULTIPLE, IDLE_SHARE = 300, .1, 3, .2
FULL_SOC = 95
# A charge from the grid that failed is tried again after this time.
RETRY_S = 900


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


class SolisConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        self.type=self.version=self.sample=None
        self.two_batteries=False

    def block(self,registers,stage):
        """Input registers by their number."""
        first,count=registers
        return dict(zip(range(first,first+count),self.inputs(first,count,stage)))

    def identify(self):
        self.version=None
        self.type=self.inputs(TYPE,1,'identity')[0]
        if self.type not in CONTROLLED|READ_ONLY:
            self.fail('identity',TYPE,'Expected a Solis hybrid inverter','device_identity')
        second=self.block(SECOND,'second_battery')
        self.two_batteries=1<=second[SECOND_SOC]<=100 and second[SECOND_VOLTAGE]>0

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.problems.clear()
        self.identity()
        data=self.block(OUTPUT,'telemetry') | self.block(BATTERY,'telemetry')
        soc=watts=grid=house=None
        # Without a battery the state of charge is 0. The values of one of two batteries would mislead.
        if data[SOC] and not self.two_batteries:
            soc=bounded(data[SOC],1,100)
            sign={0:1,1:-1}.get(data[DIRECTION])
            if sign is not None: watts=sign*abs(s32(data,POWER))
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,POWER)
        if self.grid:
            data|=self.block(METER,'telemetry')
            # An inverter without a meter reports 0 W; a meter also reports its voltage.
            if data[METER_VOLTAGE] or s32(data,EXPORT):
                grid,house=-s32(data,EXPORT),max(0,data[LOAD]+s16(data[BACKUP]))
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

    def check_dispatch(self):
        """Version of the remote dispatch; refused where the inverter does not offer it or works with others."""
        if self.version is None:
            found=self.optional(self.inputs,DISPATCH,2,'remote_dispatch')
            if self.type not in CONTROLLED or found is None or found[0]!=MARKER or not found[1]:
                self.unsupported(DISPATCH)
            if self.optional(self.holdings,PARALLEL,1,'parallel_system') not in (None,[0]): self.unsupported(PARALLEL)
            self.version=found[1]
        return self.version

    def unsupported(self,address):
        self.fail('remote_dispatch',address,'This inverter cannot be controlled remotely','remote_control_unsupported')

    def state(self):
        """State of the remote dispatch and, from version 2 on, its mode."""
        word=self.inputs(STATE,1,'remote_state')[0]
        return word & 0xFF,word>>8

    def runs(self,mode):
        state,running=self.state()
        if state==RUNNING: return self.version<2 or running==mode
        return state==WAITING and mode==STANDBY

    def holds(self,order):
        """Whether the inverter has the values of an order; a switch left at 0 shows its last value."""
        *values,switches=self.holdings(REALTIME,4,'remote_dispatch')
        *wanted,bits=order.words
        return values==wanted and all(switches>>bit & 3==bits>>bit & 3 for bit in range(0,16,2) if bits>>bit & 3)

    def driven_by_others(self):
        """Whether the older remote control or a period of the schedule is switched on; the schedule goes first."""
        if self.holdings(OLD_REMOTE,1,'other_control')[0]: return True
        half=PERIODS*PERIOD_LENGTH//2
        return any(any(self.holdings(first,half,'other_control')[::PERIOD_LENGTH])
                   for first in (SCHEDULE,SCHEDULE+half))

    def _command(self,address,words):
        self.client.pause=COMMAND_PAUSE_S
        try: self._request('remote_dispatch',address,len(words),lambda: self.client.send(address,words))
        finally: self.client.pause=PAUSE_S

    def start(self):
        """Switch the remote dispatch on; the battery rests until an order follows."""
        self._command(GENERAL,[1,FAILSAFE_MIN,0,UNLIMITED,UNLIMITED])

    def order(self,order):
        # The rest of the block goes back as it is: zeros would switch PV off on version 3.
        self._command(REALTIME,[*order.words,0,100,*self.holdings(*KEPT,'remote_dispatch')])

    def stop(self):
        """Switch the remote dispatch off, without leaving a power for the next one that uses it."""
        self.order(Order(STANDBY,0,PV_STAYS_ON | (DISCHARGE if self.check_dispatch()>=2 else 0)))
        self._command(GENERAL,[0])


class SolisModbus(BatteryDriver):
    info=PluginInfo('solis_modbus','Solis Hybrid / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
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
        # Without a meter of its own the plugin follows the demand control measures.
        self.uses_dispatch_context=not self.connection.grid
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=values['grid_charge_supported']
        # The order in effect, when it was last checked that it still is, and whether it is to charge from the grid.
        self.sent=self.checked_at=None
        self.charging=False
        # Battery power before the order; how and since when it does not follow; when a charge may be tried again.
        self.before=0
        self.deviation=self.retry_at=None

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
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    def close(self):
        self.client.close()

    def _read(self,states,now):
        sample=self.connection.read()
        self._watch(sample)
        values={'solar':sample.solar,'inverter_ac':sample.ac}
        if self.connection.grid: values.update(grid=sample.grid,house_total=sample.house)
        def stamp(value): return None if value is None else now
        charge,discharge=(None,None) if sample.watts is None else (max(0,sample.watts),max(0,-sample.watts))
        return BatteryReading(sample.soc,charge,discharge,stamp(sample.soc),stamp(charge),stamp(discharge),
                              {key:Measurement(value,stamp(value)) for key,value in values.items()})

    def _maximum(self,sample):
        """Greatest charging and discharging power at present."""
        # A full battery reports no charging current; both directions are rated alike then.
        limits=[floor(min((watts for watts in (sample.rated_w,own or other) if watts),default=0))
                for own,other in zip(sample.allowed,reversed(sample.allowed))]
        if not all(limits):
            self.connection.fail('power_limits',AMPS,'The inverter reports no power limits','power_limits_invalid',2)
        return tuple(limits)

    @plugin_operation('power_limits')
    def power_limits(self,states):
        return self._maximum(self.connection.recent())

    def nameplate(self):
        """Maximum powers of the battery and whether the inverter measures the grid; it does not tell the size."""
        try:
            sample=self.connection.read()
            return BatteryNameplate(None,*self._maximum(sample),hybrid=True,
                                    grid_meter=None if sample.grid is None else True)
        finally: self.client.close()

    def _watch(self,sample):
        """Note since when the battery power does not follow the order."""
        kind=None
        if self.sent is not None and sample.watts is not None:
            target,watts=self.sent.watts,sample.watts
            margin=max(EFFECT_MARGIN_W,abs(target)*EFFECT_SHARE)
            highest=inf if self.sent.mode==SELF_USE else max(0,target)
            if not min(0,target)-margin<=watts<=highest+margin:
                kind='opposite' if watts*target<0 else 'excess'
                # It rose to that with the order; a battery that is only slow to give way did not.
                rose=abs(watts)>abs(self.before)+margin or self.deviation is not None and self.deviation[0]=='multiple'
                if watts*target>0 and abs(watts)>MULTIPLE*abs(target)+margin and rose: kind='multiple'
            # A nearly full battery takes little power; that is no failure.
            elif self.charging and watts<IDLE_SHARE*target and (sample.soc or 0)<FULL_SOC: kind='idle'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _check_effect(self):
        """End the remote dispatch of a battery that does not follow it."""
        if self.deviation is None or monotonic()-self.deviation[1]<PATIENCE_S[self.deviation[0]]: return
        if not self._in_effect():
            # The inverter has ended it itself, e.g. after its own restart: that is not the battery's fault.
            self.sent=self.deviation=None
            return
        without_effect=self.deviation[0]=='idle'
        self._end()
        if without_effect:
            # Control holds the charge instead until the next attempt.
            self.retry_at=monotonic()+RETRY_S
            raise GridChargeUnavailable('The battery does not follow the charging command')
        self.connection.fail('battery_power',POWER,'The battery does not follow the commands','battery_not_following')

    def _limits(self,command,sample):
        """Limits for charging and discharging, None where there is nothing to limit."""
        most_charge,most_discharge=self._maximum(sample)
        charge=floor(min(most_charge,command.charge_w))
        discharge=0 if command.mode=='block_discharge' else floor(min(most_discharge,command.discharge_w))
        # A full battery takes no more in any case.
        free=command.mode!='grid_charge' and (sample.soc==100 or charge>=FULL_SHARE*most_charge)
        return None if free else charge,None if discharge>=FULL_SHARE*most_discharge else discharge

    def _order(self,command,charge,discharge,sample,version):
        """The order of the remote dispatch for a command with limits."""
        # Every switch in use is set each time: 0 would keep its last value.
        switches=PV_STAYS_ON | (DISCHARGE if version>=2 else 0)
        if command.mode=='grid_charge': return Order(BATTERY_POWER,charge,switches|GRID_CHARGE)
        switches|=NO_GRID_CHARGE
        blocked=discharge is not None and discharge<STEP_W
        if blocked and charge is None and version>=2: return Order(SELF_USE,0,switches-DISCHARGE+NO_DISCHARGE)
        if blocked and charge is not None and charge<STEP_W: return Order(STANDBY,0,switches)
        demand=command.net_demand_w
        if demand is None:
            if sample.grid is None: raise DeviceReadError('The power at the grid connection is not known')
            demand=sample.grid-sample.watts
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
        sample=connection.recent()
        if sample.soc is None or sample.watts is None:
            connection.fail('battery_power',SOC,'The battery reports no state','telemetry_missing')
        self._check_effect()
        charge,discharge=self._limits(command,sample)
        if charge is None and discharge is None:
            if self.sent is not None or self.limits_held is not False: self._end()
            return
        order=self._order(command,charge,discharge,sample,connection.check_dispatch())
        now,before=monotonic(),self.sent
        renews=before is None or now-self.checked_at>=RENEW_S
        if not renews and order[::2]==before[::2] and abs(order.watts-before.watts)<STEP_W: return
        starts=renews and not self._in_effect()
        self.hold_limits(True)
        # Without a confirmation everything is sent and checked again.
        self.sent=None
        if starts: connection.start()
        connection.order(order)
        changed=starts or before is None or order.mode!=before.mode
        if not any(connection.holds(order) and (not changed or connection.runs(order.mode))
                   for _ in range(CONFIRM_READS)):
            connection.fail('remote_dispatch',REALTIME,'The inverter does not take the command','readback_mismatch',4)
        self.sent,self.charging,self.before=order,charging,sample.watts
        if renews: self.checked_at=now

    def _in_effect(self):
        """Whether the own order still runs; refused when another control drives the battery."""
        connection=self.connection
        state,_=connection.state()
        # One from before a restart is the own, but it is started anew.
        own=self.limits_held is not False if self.sent is None else connection.holds(self.sent)
        foreign=state!=STOPPED and not own or state==SCHEDULED
        in_effect=self.sent is not None and state!=STOPPED
        if foreign or not in_effect and connection.driven_by_others():
            # The release does not end it either.
            self.sent=None
            self.hold_limits(False)
            connection.fail('remote_state',STATE,'Another control drives the battery','forcible_foreign')
        return in_effect

    def _end(self):
        """End the remote dispatch: the inverter works as the user has set it again."""
        connection=self.connection
        self.sent=self.deviation=None
        self.charging=False
        # A schedule is not the own.
        if connection.state()[0] in (WAITING,RUNNING):
            connection.stop()
            if not any(connection.state()[0]==STOPPED for _ in range(CONFIRM_READS)):
                connection.fail('remote_state',STATE,'The remote dispatch does not end','readback_mismatch')
        self.hold_limits(False)

    @plugin_operation('release')
    def _release(self,states):
        """End the remote dispatch, also one from before a restart; without one nothing is written."""
        if self.sent is None and self.limits_held is False: return
        self.connection.identity()
        self._end()


PLUGINS=(SolisModbus,)
