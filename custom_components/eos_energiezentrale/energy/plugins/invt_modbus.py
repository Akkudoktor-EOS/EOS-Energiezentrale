"""INVT iMars XD3KTL to XD6KTL (also as an all-in-one device) over Modbus TCP, through a gateway on their RS485 port.

Registers, units and states are from INVT's "RS485 Communication Protocol" V1.38, which also names the sign of the
battery power. Those of the AC side and of the meter follow https://github.com/davidrapan/ha-solarman (MIT) and the
measurements of an owner; most values agree with https://github.com/andresindlp/invt-modbus-mqtt (Unlicense).

Control (off by default) leaves self-consumption to the inverter and only lowers its two limits for the battery
current. The inverter keeps them until they are changed (see ``_transport/kept_settings.py``).

There is no charging from the grid: nobody has shown that a charge ends by itself when Home Assistant fails.
"""
from functools import partial
from math import floor, inf
from time import monotonic
from typing import NamedTuple
from zlib import crc32

from ._transport.kept_settings import KeptSettings
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters, plugin_operation,
)

# Kind of the device: 1 is a hybrid inverter; rated powers (0.1 kW) that can be controlled, those of XD3KTL, XD3K6TL
# (3.68 kW; whether it says 36 or 37 is not known), XD4KTL, XD4K6TL, XD5KTL and XD6KTL, and that make sense at all.
KIND, RATED, NAMEPLATE = 0x3068, 0x3000, (0x3000, 17)
# What the meter is for: usually no feed-in; with this value it measures an inverter without a battery.
METER, OTHER_INVERTER = 0x306B, 9
HYBRID, CONTROLLED, PLAUSIBLE = 1, (30, 36, 37, 40, 46, 50, 60), range(10, 301)

# Measurements in the blocks they are read in, each as (first, count); powers in 0.1 W with the high word first.
PLANT, STATE, AC, GRID = (0x3800, 0x29), 0x3806, 0x381D, 0x3827
BATTERY, POWER, VOLTAGE, DIRECTION, BACKUP = (0x3908, 0x45), 0x3908, 0x390A, 0x3924, 0x3929
CHARGE_AMPS, DISCHARGE_AMPS, SOC, LINK = 0x3939, 0x393A, 0x393B, 0x394C
SOLAR = (0x3B01, 2)
WAITING, ON_GRID, FAULT, UPDATE, OFF_GRID = 1, 2, 3, 4, 5
CHARGING, DISCHARGING = 1, 2

# Settings: what the inverter uses the battery for; limits of the battery current (0.1 A); kind and depth of discharge.
MAIN, PRIORITY, MAX_CHARGE, MAX_DISCHARGE = (0x3111, 0x2C), 0x3111, 0x3137, 0x3138
BATTERY_TYPE, DEPTH = 0x3139, 0x313C
LOAD_FIRST, LITHIUM = 0, 1
# Only newer firmware: battery power from another control, switched on in two places.
REMOTE, SETPOINT_ON, REMOTE_MODE = (0x313F, 12), 0x3140, 0x314A
# The values the maker's document names; others are no answer.
VALUES = {PRIORITY: range(3), MAX_CHARGE: range(1001), MAX_DISCHARGE: range(1001), BATTERY_TYPE: range(2)}

# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# Smaller changes are not worth a write. The limit is a current: when only the voltage has changed, it stays until the
# power is off by DRIFT_SHARE.
STEP_W, DRIFT_SHARE = 100, .1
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
# Powers above this say for sure in which direction they flow.
SIGN_W = 300
# A battery that allows less than this share of the rated power is probably cold, full or empty at the moment.
LIKELY_SHARE = .5
# No battery of these inverters has a voltage outside this range (V).
VOLTS = (30, 1000)
IDLE_W = 100


def s32(data,register):
    """A signed value, high word first."""
    value=data[register]<<16 | data[register+1]
    return value-(1<<32) if value>>31 else value


def wanted_limits(command):
    """The charging and discharging power a command allows (W), and whether the former is a share of a surplus.

    In a group of storages both follow the present need of the house. What covers all that this storage has to deliver
    is no limit then. For charging the need is told for the whole group, so that such a share cannot be told apart.
    """
    charge,discharge=command.charge_w,0 if command.mode=='block_discharge' else command.discharge_w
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


class InvtConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        self.rated=self.serial=self.sample=None
        # What the working state said last on the supply, and whether that was in the last answer.
        self.supply=None
        self.told=False
        # Whether another control sets the battery power, as last told.
        self.commanded=False
        # First register of a block that rarely changes -> its registers and when they were read.
        self.settings={}
        # First registers of the blocks that have been answered.
        self.answered=set()

    def identify(self):
        self.settings.clear()
        kind,name=self.block((KIND,1),'identity')[KIND],self.block(NAMEPLATE,'identity')
        rated=name.pop(RATED)
        serial=b''.join(word.to_bytes(2,'big') for word in name.values()).strip(b'\0 ')
        if kind!=HYBRID or rated not in PLAUSIBLE or not serial or not all(32<=char<127 for char in serial):
            self.fail('identity',KIND,'Expected an INVT hybrid inverter','device_identity')
        if serial!=self.serial:
            # Another inverter: what the former one lacked or said does not count.
            self.absent.clear()
            self.sample=self.supply=None
            self.commanded=False
        self.rated,self.serial=rated*100,serial

    def identified_since(self,since):
        """The device, asked at ``since`` or later: behind a gateway another one does not break the connection."""
        self.identity()
        if self.identified_at<since:
            self.identify()
            self.identified_at=monotonic()
        return self.serial

    def block(self,registers,stage,zeros=False):
        """Registers by their number; zeros only are asked for once more and count as empty unless ``zeros``."""
        first,count=registers
        words=self.ask(self.holdings,first,count,stage)
        if not any(words): words=self.ask(self.holdings,first,count,stage)
        if not any(words) and not zeros: self.unread(stage,first,count)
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

    def setting(self,address,since):
        """A setting, read at ``since`` or later."""
        known=self.settings.get(MAIN)
        if known is None or known[1]<since: known=self.settings[MAIN]=(self.block(MAIN,'settings'),monotonic())
        if known[0][address] not in VALUES[address]:
            del self.settings[MAIN]
            self.unread('settings',address)
        return known[0][address]

    def remote(self,since):
        """True while another control sets the battery power; older firmware does not know that."""
        asked_at=self.settings.get(REMOTE)
        if asked_at is None or asked_at<since:
            words=self.optional(self.holdings,*REMOTE,'operating_mode')
            # Zeros may be an empty answer.
            if words is not None and not any(words): words=self.holdings(*REMOTE,'operating_mode')
            # What was told stays, also when the device does not answer for it any more.
            if words is not None:
                switches=[words[address-REMOTE[0]] for address in (SETPOINT_ON,REMOTE_MODE)]
                if max(switches)>1: self.unread('operating_mode',*REMOTE)
                self.commanded=any(switches)
            self.settings[REMOTE]=monotonic()
        return self.commanded

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.told=False
        self.problems.clear()
        self.identity()
        # First of all the state: an operation off the grid is reported although a measurement fails.
        plant=self.block(PLANT,'telemetry')
        if plant[STATE]==OFF_GRID: self.supply='backup'
        elif plant[STATE]==ON_GRID: self.supply='grid'
        # Waiting is no off-grid operation, which has a state of its own: a report "grid" goes on to count. A bypass, a
        # fault or an update say nothing on the grid.
        self.told=plant[STATE] in (ON_GRID,OFF_GRID) or plant[STATE]==WAITING and self.supply=='grid'
        battery=self.block(BATTERY,'telemetry')
        soc=watts=None
        linked=battery[LINK]==1
        # Without a battery its voltage is 0.
        volts=battery[VOLTAGE]/10
        if not VOLTS[0]<=volts<=VOLTS[1]: volts=0
        if volts:
            if linked or self.setting(BATTERY_TYPE,monotonic()-CurrentLimits.MAX_AGE_S)!=LITHIUM:
                soc=bounded(battery[SOC],0,100)
            watts=bounded(round(s32(battery,POWER)/10),-1000000,1000000)
            if watts is not None and abs(watts)>=SIGN_W and battery[DIRECTION]!=(CHARGING if watts>0 else DISCHARGING):
                watts=None
                for key in ('battery_charge','battery_discharge'): self.problem(key,POWER,2,reason='sign_conflict')
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'):
                if key not in self.problems: self.problem(key,POWER,2)
        solar=round(sum(self.block(SOLAR,'telemetry',zeros=True).values())/10)
        ac=bounded(round(s32(plant,AC)/10),-1000000,1000000)
        if None not in (ac,watts): ac+=self.backup_beside(ac,solar-watts,round(s32(battery,BACKUP)/10))
        if ac is None: self.problem('inverter_ac',AC,2)
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=bounded(round(s32(plant,GRID)/10),-1000000,1000000) if self._measures_grid() else None
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if grid is None: self.problem('grid',GRID,2,45)
            if house is None:
                self.problem('house_total',AC,2,reason='not_reported' if None in (ac,grid) else 'out_of_range')
        ready=linked and plant[STATE] not in (FAULT,UPDATE,OFF_GRID) and None not in (soc,watts)
        self.sample=Sample(monotonic(),ready,soc,watts,volts,
                           (battery[CHARGE_AMPS]/10,battery[DISCHARGE_AMPS]/10),values)
        return self.sample

    def _measures_grid(self):
        """False while the meter is known to measure another inverter instead of the grid."""
        kind,asked_at=self.settings.get(METER,(None,None))
        if asked_at is None or monotonic()-asked_at>=CurrentLimits.MAX_AGE_S:
            try:
                # 0 may also be an empty answer.
                kind=self.holdings(METER,1,'grid_meter')[0] or self.holdings(METER,1,'grid_meter')[0]
            except OSError as error:
                if not refused(error): raise
                # What was told stays, also when the device does not answer for it any more.
                self.diagnostics['failure']=None
            self.settings[METER]=(kind,monotonic())
        return kind!=OTHER_INVERTER

    @staticmethod
    def backup_beside(ac,source,backup):
        """The power of the backup output, if the AC power does not contain it; 0 if it does.

        INVT does not say so. What PV and battery deliver decides: it has to go somewhere, apart from some losses."""
        return backup if backup>IDLE_W and source-ac>backup/2+abs(source)*.05+50 else 0

    def recent(self,since=0):
        """The measurements of this cycle, but read at ``since`` or later."""
        if self.sample is None or self.sample.taken<max(since,monotonic()-SAMPLE_MAX_AGE_S): self.read()
        return self.sample

    @property
    def controllable(self):
        return self.rated is not None and self.rated//100 in CONTROLLED

    def check_device(self,since):
        """The serial number; fails where nothing is known about writing: another model or battery."""
        serial=self.identified_since(since)
        if not self.controllable or self.setting(BATTERY_TYPE,since)!=LITHIUM:
            self.fail('remote_control',RATED,'This model can only be read','control_unsupported')
        return serial

    def check_ready(self,sample):
        """Fail while the battery must not be commanded. That may pass, so control pauses as for a missing answer."""
        if not sample.ready:
            self.sample=None
            self.fail('telemetry',STATE,'The battery is not ready','invalid_response',error=ModbusReadError)

    def check_controllable(self,since):
        """Refuse to command an inverter that does not regulate on its own."""
        if self.remote(since):
            self.fail('operating_mode',REMOTE_MODE,'Another control commands the battery','forcible_foreign')
        if self.setting(PRIORITY,since)!=LOAD_FIRST:
            self.fail('operating_mode',PRIORITY,'The inverter does not regulate self-consumption','storage_mode')


class CurrentLimits(KeptSettings):
    """The limits of the battery current in 0.1 A."""
    # A command ends with the first refusal: the block of the discharge comes first.
    SETTINGS={MAX_DISCHARGE:'max_discharge_current',MAX_CHARGE:'max_charge_current'}
    RANGES={address:VALUES[address] for address in (MAX_CHARGE,MAX_DISCHARGE)}
    BLOCKS={MAX_CHARGE:(0,),MAX_DISCHARGE:(0,)}
    STAGE='battery_limits'
    SETTLE_S=120

    def read(self,since):
        return {address:self.connection.setting(address,since) for address in self.SETTINGS}

    def write(self,words):
        for address,word in words.items(): self.connection.send(address,word,self.SETTINGS[address])

    def refused(self,error):
        return refused(error)

    def possible(self,address,word,own):
        return word<=own[address]

    def device(self,since):
        return crc32(self.connection.check_device(since))

    def users(self):
        """The limits of the user: those remembered, or without any those in the device."""
        return self.own() if self._usable() else self._shown(monotonic()-self.MAX_AGE_S)


class InvtModbus(BatteryDriver):
    info=PluginInfo('invt_modbus','INVT XD3-6KTL / Modbus TCP gateway','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    #: A planned charge from the grid is always refused; control holds the charge instead.
    grid_charge_available=False

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=InvtConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=lambda address,words: self.written(CurrentLimits.SETTINGS[address],words[0]/10)
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.limits=CurrentLimits(self,self.connection)
        # Register -> a limit and the power it was calculated for.
        self.meant={}
        # When the supply was last told.
        self.supply_at=None

    @property
    def device_key(self):
        return self.connection.device_key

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
        try:
            sample,rated=self.connection.read(),self.connection.rated
            # What the battery allows at the moment falls when it is cold, full or empty, but not always for both
            # directions alike: the larger one is closest to its rating. Little power is left to the user to enter.
            power=floor(min(rated,sample.volts*max(sample.allowed)))
            if power<rated*LIKELY_SHARE: power=None
            # The sign of the grid power is known from one device only. Unless the house would be below 0 W with the
            # other one, a meter is not claimed.
            grid,ac=sample.values.get('grid'),sample.values['inverter_ac']
            meter=grid and house_consumption(ac,grid) is not None and house_consumption(ac,-grid) is None
            return BatteryNameplate(None,power,power,hybrid=True,grid_meter=True if meter else None)
        finally: self.client.close()

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,rated=self.connection.recent(),self.connection.rated
        # Without a voltage the battery does not count as ready.
        if not sample.volts: self.connection.check_ready(sample)
        return {address:floor(min(rated,sample.volts*own[address]/10,sample.volts*amps or rated))
                for address,amps in zip((MAX_CHARGE,MAX_DISCHARGE),sample.allowed)}

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the user's limits allow; None for a model that is only read."""
        self.connection.identity()
        if not self.connection.controllable: return None
        most=self._maximum(self.limits.users())
        # The limits are not calculated with 0 A, as that may end any time, but nothing is to be expected of it.
        return tuple(most[address] if amps else 0
                     for address,amps in zip((MAX_CHARGE,MAX_DISCHARGE),self.connection.recent().allowed))

    def _watch(self,sample):
        """Note whether the battery power is beyond a limit of this plugin."""
        if sample.watts is None: return self.limits.watch(None)
        def beyond(address,watts):
            limit=self.limits.limit(address)
            return limit is not None and watts>limit*sample.volts/10+EFFECT_MARGIN_W
        known=self.connection.settings.get(MAIN)
        refills=(sample.soc or 0)<=(100-known[0][DEPTH] if known else 0)+RESERVE_SOC
        self.limits.watch(beyond(MAX_DISCHARGE,-sample.watts) or beyond(MAX_CHARGE,sample.watts) and not refills,
                          sample.watts)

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

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not supported')
        connection=self.connection
        connection.identity()
        charge,discharge,shared=wanted_limits(command)
        asked=0

        def check(since):
            nonlocal asked
            asked=since
            connection.check_device(since)
            connection.check_controllable(since)

        def wanted(own):
            # Before a write the measurements are read again as well: by now the grid may have failed.
            connection.check_ready(connection.recent(asked))
            for address,word in own.items():
                if not word:
                    connection.fail(self.limits.STAGE,address,'This limit is set to 0 in the inverter',
                                    'battery_limits_invalid')
            most=self._maximum(own)
            return {MAX_CHARGE:self._word(MAX_CHARGE,own,charge,most[MAX_CHARGE],shared),
                    MAX_DISCHARGE:self._word(MAX_DISCHARGE,own,discharge,most[MAX_DISCHARGE])}
        self.limits.command(check,wanted)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's limits; without a command of this plugin nothing is written."""
        self.limits.give_back()


PLUGINS = (InvtModbus,)
