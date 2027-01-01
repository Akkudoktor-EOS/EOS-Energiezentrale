"""KSTAR hybrid inverters (KSE, BluE-S, E8KT to E12KT) over Modbus TCP, through a gateway on their RS485 port.

Registers, models and states are from KSTAR's "Hybrid Inverter MODBUS RS485 Communication Protocol" V2.9.1. Their signs
follow the KSTAR profile of https://github.com/davidrapan/ha-solarman (MIT); the document does not mention them.

Control (off by default) leaves self-consumption to the inverter and only lowers the two power limits in its settings.
The inverter keeps them until they are changed (see ``_transport/kept_settings.py``).

There is no charging from the grid: with the remote control of the inverter a setpoint of 0 W has been seen to charge
with full power, and nothing would end that when Home Assistant fails. Its registers are never written.
"""
from functools import partial
from math import floor, inf
from time import monotonic
from typing import NamedTuple
from zlib import crc32

from ._transport.kept_settings import DEVICE, KeptSettings
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters, plugin_operation,
)

# Rated power (W) by model code; other codes up to MODEL_CODES are reserved. From THREE_PHASE on there are three phases.
RATED_W = {0: 2000, 1: 3000, 2: 3600, 3: 4600, 4: 5000, 5: 3600, 6: 4600, 7: 5000, 8: 6000, 9: 3680, 11: 5000,
           12: 6000, 14: 3000, 15: 3680, 17: 5000, 18: 6000, 32: 10000, 33: 8000, 34: 12000}
THREE_PHASE, MODEL_CODES = 32, 48
LITHIUM, BATTERY_TYPES = 6, 8

# Measurements and some settings (FC04) in the blocks they are read in, each as (first, count).
MAIN, PV, MODE, MODEL, STATE, DIRECTION = (3024, 56), (3024, 3025), 3044, 3045, 3046, 3048
BATTERY_TYPE, VOLTAGE, POWER, SOC, DEPTH = 3062, 3063, 3065, 3066, 3068
CHARGE_AMPS, DISCHARGE_AMPS, MAX_DISCHARGE, MAX_CHARGE = 3070, 3071, 3078, 3079
# One register for each phase.
PHASES, GRID, AC = (3097, 50), (3100, 3104, 3108), (3126, 3130, 3134)
BACKUP, LOAD = (3137, 3140, 3143), (3144, 3145, 3146)
# Name of the model in ASCII (FC03, where the same numbers mean something else), serial number (FC04).
NAME, SERIAL = (3200, 8), (3228, 11)
FORCED, REMOTE, REMOTE_ENABLED, PARALLEL = 3086, (3260, 15), 3270, 3274
# Not to be commanded: a fault, in the hands of a technician, an update, broken.
STARTING, IDLE, OFF_GRID, ON_GRID, NOT_READY = 0, (1, 5), 3, (2, 4, 6), (7, 8, 11, 12, 13)
CHARGING, DISCHARGING = 2, 3
SELF_USE = 0
# The values KSTAR's document names for the settings; others are no answer.
VALUES = {MODE: range(3), FORCED: range(3), REMOTE_ENABLED: range(2), PARALLEL: range(2)}

# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# Smaller changes of a limit are not worth a write (%).
STEP = 5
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
# Voltages of a battery (0.01 V); a lower one is as impossible as the highest word.
VOLTS = range(3000, 0xFFFF)
# Above the codes of all models: a number of a device that is made of its serial number.
NUMBERED = 1<<32


def signed(word):
    return word-(word>>15<<16)


def text(words):
    return b''.join(word.to_bytes(2,'big') for word in words).strip(b'\0 ')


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
    #: The registers of MAIN by their number.
    data: dict
    soc: float | None
    watts: int | None
    values: dict
    #: Whether the house load the inverter reports proves the sign of the grid power.
    metered: bool

    @property
    def volts(self):
        """Voltage of the battery; 0 without one and for an impossible value."""
        return self.data[VOLTAGE]/100 if self.data[VOLTAGE] in VOLTS else 0

    @property
    def ready(self):
        return None not in (self.soc,self.watts) and self.data[STATE] not in (*NOT_READY,OFF_GRID)


class KstarConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        self.model=self.serial=self.sample=self.settings=None
        # Model and serial number of the last device.
        self.device=None
        # The registers of MAIN by their number, and when they were read.
        self.main=None
        # Forced operation, remote control and parallel operation as last told.
        self.controls=dict.fromkeys((FORCED,REMOTE_ENABLED,PARALLEL),0)
        # What the working state said last on the supply, and whether that was in the last answer.
        self.supply=None
        self.told=False
        # First registers of the blocks that have been answered.
        self.answered=set()

    @property
    def rated(self):
        return RATED_W.get(self.model)

    def identify(self):
        self.settings=self.main=None
        data=self.block(MAIN,'identity')
        name=text(self.holdings(*NAME,'identity'))
        # Other inverters of the maker may have something else in these places.
        known=data[MODEL]<MODEL_CODES and data[BATTERY_TYPE]<BATTERY_TYPES
        # The name of a device that has told it may be an empty answer.
        if not name and self.model is not None: self.unread('identity',*NAME)
        if not known or not name or not all(32<=char<127 for char in name):
            self.fail('identity',MODEL,'Expected a KSTAR hybrid inverter','device_identity')
        # Asked for every time: without it the release may have to wait.
        self.absent.discard(SERIAL[0])
        words=self.optional(self.inputs,*SERIAL,'identity')
        # None when it is refused; empty may also be an empty answer.
        self.serial=None if words is None else text(words)
        model,serial=self.device or (None,None)
        if model not in (None,data[MODEL]) or serial and self.serial and serial!=self.serial:
            # Another inverter: what the former one lacked or said does not count.
            self.absent.clear()
            self.sample=self.supply=None
            self.controls=dict.fromkeys(self.controls,0)
        self.model=data[MODEL]
        self.device=(self.model,self.serial or serial)

    def identified_since(self,since):
        """Ask at ``since`` or later who it is: behind a gateway another device does not break the connection."""
        self.identity()
        if self.identified_at<since:
            self.identify()
            self.identified_at=monotonic()

    def block(self,registers,stage):
        """Registers by their number; zeros only are an empty answer and are asked for once more."""
        first,count=registers
        for _ in range(2):
            words=self.ask(self.inputs,first,count,stage)
            if any(words): return dict(zip(range(first,first+count),words))
        self.unread(stage,first,count)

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

    def registers(self,since):
        """The registers of MAIN by their number, read at ``since`` or later."""
        if self.main is None or self.main[1]<since:
            self.identity()
            data=self.block(MAIN,'telemetry')
            if data[MODEL]!=self.model:
                # Another device behind the same gateway, or a disturbed answer.
                self.identify()
                if data[MODEL]!=self.model: self.unread('telemetry',MODEL)
            # The maker calls the data invalid in this state.
            if data[STATE]==STARTING: self.unread('telemetry',STATE)
            self.main=data,monotonic()
        return self.main[0]

    def read(self):
        self.diagnostics['failure']=None
        self.sample=self.main=None
        self.told=False
        self.problems.clear()
        data=self.registers(0)
        if data[STATE]==OFF_GRID: self.supply='backup'
        elif data[STATE] in ON_GRID: self.supply='grid'
        # Standby and charging from PV are no off-grid operation, which has a state of its own: a report "grid" goes on
        # to count. A fault, a test or a forced charge say nothing on the grid.
        self.told=data[STATE] in (*ON_GRID,OFF_GRID) or data[STATE] in IDLE and self.supply=='grid'
        phases=self.block(PHASES,'telemetry')
        def total(addresses,convert=signed):
            return sum(convert(phases[address]) for address in addresses[:3 if self.model>=THREE_PHASE else 1])
        soc=watts=None
        # Without a battery its voltage is 0.
        if data[VOLTAGE] in VOLTS:
            soc=bounded(data[SOC]/10,0,100)
            watts=-signed(data[POWER])
            if abs(watts)>=SIGN_W and data[DIRECTION]!=(CHARGING if watts>0 else DISCHARGING):
                watts=None
                for key in ('battery_charge','battery_discharge'): self.problem(key,POWER,reason='sign_conflict')
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'):
                if key not in self.problems: self.problem(key,POWER)
        solar,ac=sum(max(0,signed(data[address])) for address in PV),total(AC)
        # Off the grid everything flows through the backup output.
        if self.supply=='backup': ac=max(ac,total(BACKUP,int))
        values={'solar':solar,'inverter_ac':ac}
        metered=False
        if self.grid:
            grid,house=-total(GRID),None
            if watts is not None:
                load=total(LOAD,int)
                house=house_consumption(solar-watts,grid)
                metered=house is not None and self._turned(solar-watts,-grid,load)
                if self._turned(solar-watts,grid,load):
                    grid=house=None
                    self.problem('grid',GRID[0],reason='sign_conflict',max_age=45)
            values.update(grid=grid,house_total=house)
            if house is None:
                self.problem('house_total',LOAD[0],reason='not_reported' if None in (watts,grid) else 'out_of_range')
        self.sample=Sample(monotonic(),data,soc,watts,values,metered)
        return self.sample

    @staticmethod
    def _turned(source,grid,load):
        """True when the house the inverter reports only fits a grid power of the other sign, e.g. a turned meter."""
        return abs(grid)>=SIGN_W and abs(source+grid-load)>abs(source-grid-load)+abs(grid)

    def recent(self,since=0):
        """The measurements of this cycle, but read at ``since`` or later."""
        if self.sample is None or self.sample.taken<max(since,monotonic()-SAMPLE_MAX_AGE_S): self.read()
        return self.sample

    def _controls(self,since):
        """Forced operation, remote control and parallel operation; 0 where the device does not have the setting."""
        if self.settings is None or self.settings<since:
            forced=self.optional(self.inputs,FORCED,1,'operating_mode')
            # 0 may also be an empty answer.
            if forced is not None and not any(forced): forced=self.inputs(FORCED,1,'operating_mode')
            remote=self.optional(self.inputs,*REMOTE,'operating_mode')
            # The highest state of charge for a charge from the grid is among them, and not below 20 %.
            if remote is not None and not any(remote): self.unread('operating_mode',*REMOTE)
            told={} if remote is None else {address:remote[address-REMOTE[0]] for address in (REMOTE_ENABLED,PARALLEL)}
            if forced is not None: told[FORCED]=forced[0]
            for address,word in told.items():
                if word not in VALUES[address]: self.unread('operating_mode',address)
            # What was told stays, also when the device does not answer for it any more.
            self.controls.update(told)
            self.settings=monotonic()
        return self.controls

    def check_device(self,since):
        """Refuse to write where nothing is known about it: another model or battery, or a parallel system."""
        self.identified_since(since)
        if self.registers(since)[BATTERY_TYPE]!=LITHIUM or self.rated is None:
            self.fail('remote_control',MODEL,'This model can only be read','control_unsupported')
        if self._controls(since)[PARALLEL]:
            self.fail('remote_control',PARALLEL,'A parallel system cannot be controlled','remote_control_unsupported')

    def check_ready(self,sample):
        """Fail while the battery must not be commanded. That may pass, so control pauses as for a missing answer."""
        if not sample.ready:
            self.sample=None
            self.fail('telemetry',STATE,'The battery is not ready','invalid_response',error=ModbusReadError)

    def check_controllable(self,since):
        """Refuse to command an inverter that does not regulate on its own."""
        controls=self._controls(since)
        for address in (FORCED,REMOTE_ENABLED):
            if controls[address]:
                self.fail('operating_mode',address,'Another control commands the battery','forcible_foreign')
        mode=self.registers(since)[MODE]
        if mode not in VALUES[MODE]: self.unread('operating_mode',MODE)
        if mode!=SELF_USE:
            self.fail('operating_mode',MODE,'The inverter does not regulate self-consumption','storage_mode')


class PowerLimits(KeptSettings):
    """The limits of the battery power in % of the rated one."""
    # A command ends with the first refusal: the block of the discharge comes first.
    SETTINGS={MAX_DISCHARGE:'max_discharge_power',MAX_CHARGE:'max_charge_power'}
    RANGES=dict.fromkeys(SETTINGS,range(101))
    BLOCKS={MAX_CHARGE:(0,),MAX_DISCHARGE:(0,)}
    STAGE='battery_limits'
    SETTLE_S=120

    def read(self,since):
        registers=self.connection.registers(since)
        return {address:registers[address] for address in self.SETTINGS}

    def write(self,words):
        for address,word in words.items(): self.connection.send(address,word,self.SETTINGS[address])

    def refused(self,error):
        return refused(error)

    def possible(self,address,word,own):
        return word<=own[address]

    def device(self,since):
        """A number for the device: its serial number, or the model of one that does not tell any."""
        self.connection.check_device(since)
        serial,known=self.connection.serial,self.driver.held_settings.get(DEVICE)
        # What was noted decides which of them counts; a serial number that is missing now tells nothing.
        if not serial if known is None else known<NUMBERED: return self.connection.model
        if not serial: self.connection.unread('identity',*SERIAL)
        return NUMBERED | crc32(serial)

    def users(self):
        """The limits of the user: those remembered, or without any those in the device."""
        return self.own() if self._usable() else self._shown(monotonic()-self.MAX_AGE_S)


class KstarModbus(BatteryDriver):
    info=PluginInfo('kstar_modbus','KSTAR KSE, BluE-S, E-KT / Modbus TCP gateway','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    #: A planned charge from the grid is always refused; control holds the charge instead.
    grid_charge_available=False

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=KstarConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=lambda address,words: self.written(PowerLimits.SETTINGS[address],f'{words[0]} %')
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.limits=PowerLimits(self,self.connection)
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
            # The limits are in a block of their own. Without a connection there is nothing to compare.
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
            power=None
            if rated is not None:
                # What the battery allows at the moment falls when it is cold, full or empty, but not always for both
                # directions alike: the larger one is closest to its rating. Little power is left to the user to enter.
                power=floor(min(rated,sample.volts*max(sample.data[CHARGE_AMPS],sample.data[DISCHARGE_AMPS])))
                if power<rated*LIKELY_SHARE: power=None
            return BatteryNameplate(None,power,power,hybrid=True,grid_meter=True if sample.metered else None)
        finally: self.client.close()

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,rated=self.connection.recent(),self.connection.rated
        # Without a voltage the battery does not count as ready.
        if not sample.volts: self.connection.check_ready(sample)
        return {address:floor(min(rated,rated*own[address]/100,sample.volts*sample.data[amps] or rated))
                for address,amps in ((MAX_CHARGE,CHARGE_AMPS),(MAX_DISCHARGE,DISCHARGE_AMPS))}

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the user's limits allow; None for a model that is only read."""
        self.connection.identity()
        if self.connection.rated is None: return None
        most,data=self._maximum(self.limits.users()),self.connection.recent().data
        # The limits are not calculated with 0 A, as that may end any time, but nothing is to be expected of it.
        return tuple(most[address] if data[amps] else 0
                     for address,amps in ((MAX_CHARGE,CHARGE_AMPS),(MAX_DISCHARGE,DISCHARGE_AMPS)))

    def _watch(self,sample):
        """Note whether the battery power is beyond a limit of this plugin."""
        rated=self.connection.rated
        # Another device may answer by now, one without a known power.
        if sample.watts is None or rated is None: return self.limits.watch(None)
        def beyond(address,watts):
            limit=self.limits.limit(address)
            return limit is not None and watts>limit*rated/100+EFFECT_MARGIN_W
        refills=(sample.soc or 0)<=100-sample.data[DEPTH]+RESERVE_SOC
        self.limits.watch(beyond(MAX_DISCHARGE,-sample.watts) or beyond(MAX_CHARGE,sample.watts) and not refills,
                          sample.watts)

    def _word(self,address,own,watts,most,shared=False):
        """The limit for ``watts``, in % of the rated power; ``most``: what can flow at present anyway."""
        before=self.limits.limit(address)
        if shared and watts:
            room=max(ROOM_W,watts*ROOM_SHARE)
            if before and watts<=before*self.connection.rated/100<=watts+2*room: return before
            watts+=room
        if watts>=most*FULL_SHARES[before is not None]: return own[address]
        word=min(own[address],floor(watts*100/self.connection.rated))
        return before if before and word and not shared and abs(word-before)<STEP else word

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


PLUGINS = (KstarModbus,)
