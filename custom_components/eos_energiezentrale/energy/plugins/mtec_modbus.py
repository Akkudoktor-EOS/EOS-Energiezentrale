"""M-TEC Energy Butler GEN3 and inverters of the same make (Solinteg MHT/MHS, Wattsonic Li-HV GEN3, Sunways STH GEN3)
over Modbus TCP.

Registers, units and signs are those of Solinteg's "Hybrid Inverter Modbus Register Table" V00.19; its numbers are the
addresses on the wire. Signs and measurements agree with evcc (MIT, https://github.com/evcc-io/evcc) and
https://github.com/wills106/homeassistant-solax-modbus (Apache-2.0); how a charge from the grid is started follows
https://github.com/sixuniform/YOUEMS (Apache-2.0).

Control (off by default) leaves self-consumption to the inverter and only lowers its two limits for the battery
current. The inverter keeps them until they are changed, so the values it had before are remembered across a restart
and written back by the release.

Charging from the grid (off by default as well) needs the mode "EMS battery control". It has NO time limit in the
device: when Home Assistant fails meanwhile, the battery goes on charging until it is full, and the charge is ended
when Home Assistant is back. The mode is stored for good, so it is changed only a few times a day.
"""
from collections import deque
from math import ceil, floor, inf
from time import monotonic, sleep
from typing import NamedTuple

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters,
    plugin_operation, report_plugin_read,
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
MODEL, DATE, STATE = 10008, 10100, 10105
PLANT, GRID, AC, SOLAR = (11000, 30), 11000, 11016, 11028
FAULTS, METER_LOST, BATTERY_LOST = 18000, 1<<2, 1<<3
OUTPUT, BACKUP, VOLTAGE, DIRECTION, POWER = (30230, 30), 30230, 30254, 30256, 30258
CAPACITY = 32007
BATTERY, SOC, BATTERY_STATE, CHARGE_AMPS, DISCHARGE_AMPS = (33000, 24), 33000, 33002, 33021, 33023
WAITING, ON_GRID, FAULT, UPDATE, OFF_GRID = 0, 2, 3, 4, 5
# States of the battery management in which it works: normal, warning.
READY = (2, 3)

# Settings: mode; role in a parallel system; battery power (10 W, discharging positive), largest output and input
# at the AC side (10 W) and priority of the battery over PV in the mode for a charge; lowest state of charge; limits
# of the battery current (0.1 A), which lie between two voltages.
MODE, PARALLEL, SETPOINT, MIN_SOC = 50000, 50010, 50207, 52503
SETPOINT_COUNT = 4
LIMITS_BLOCK, MAX_CHARGE, MAX_DISCHARGE = (52600, 4), 52601, 52603
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
GENERAL, BATTERY_CONTROL = 0x0101, 0x0303
# Names of the settings in the write monitor, and in the values remembered for the release.
SETTINGS = {MODE: 'operating_mode', SETPOINT: 'power_setpoint', MAX_CHARGE: 'max_charge_current',
            MAX_DISCHARGE: 'max_discharge_current'}
CHARGE_SETTINGS = ('max_output_power', 'max_input_power', 'battery_priority')
# The limits as they come from the factory (200 A, more than any model takes): given back where the former ones are
# not known, or where the battery was found blocked.
FACTORY, INVALID = 2000, 0xFFFF

# Why a device is not controlled at all: for its model, or for its part in a larger system.
UNSUITABLE = ('control_unsupported', 'remote_control_unsupported')
# Settings are read this often.
SETTINGS_MAX_AGE_S = 60
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# The device may show a written value late: wait this long for the mode, and take a former value for late this long.
# Data loggers have been seen to be minutes behind.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
SETTLE_S = 360
# A setting that is acknowledged but not shown is written again a few times, then only rarely.
REPEATS, LATE_S = 3, 6*3600
# They cannot be read back for this long after the release: that is reported.
UNREAD_S = 1800
# Smaller changes are not worth a write. The limit is a current: when only the voltage has changed, it stays until the
# power is off by DRIFT_SHARE.
STEP_W, DRIFT_SHARE = 100, .1
# This much more than the power sent for a charge is regulation, not a reduction that was not carried out.
FOLLOW_SHARE = .02
# What the battery can take changes with its voltage. A limit just below that is none: it is not set above the first
# share, and one that is set is lifted above the second.
FULL_SHARES = (.85, .95)
# A raise the device refused is tried again after this time when the limit in effect does not slow the battery down.
REFUSED_S = 300
# Otherwise with the next command, and after each further refusal this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# Beyond a limit for longer, it is sent once more, then reported.
REPEAT_S, EFFECT_S = 75, 150
EFFECT_MARGIN_W = 300
# Close to its lowest state of charge the inverter charges the battery on its own, whatever the limits say.
RESERVE_SOC = 10
# A charge from the grid: when it counts as without effect; the pause before it is tried again, and how often in a row;
# how many a day, each of which writes the stored mode twice.
START_S = 180
RETRY_S = 900
ATTEMPTS = 3
STARTS_PER_DAY = 5
DAY_S = 86400
IDLE_W = 100
FULL_SOC = 95
# Powers above this say for sure in which direction they flow.
SIGN_W = 300
# A battery that allows less than this share of what the inverter can do is probably cold, full or empty at the moment.
LIKELY_SHARE = .5


def u32(data,register):
    """An unsigned value, high word first."""
    return data[register]<<16 | data[register+1]


def s32(data,register):
    value=u32(data,register)
    return value-(1<<32) if value>>31 else value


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


class Sent(NamedTuple):
    """A setting as last acknowledged, when that was, and whether the device has shown it since."""
    #: Four words for the setpoint.
    word: int | tuple
    at: float
    seen: bool


class MtecConnection(ModbusDevice):
    def __init__(self,values):
        unit=values['unit_id']
        # The network module answers as 252 or 255, which are no addresses on a serial line.
        super().__init__({**values,'unit_id':1 if 247<unit<=255 and unit==int(unit) else unit},timeout=TIMEOUT_S)
        self.client.unit=int(unit)
        self.model=self.sample=None
        # The working state; what it said last on the supply, and whether that was in the last answer.
        self.state=self.supply=None
        self.told=False
        self.settings,self.filled={},set()

    def identify(self):
        self.model=self.sample=None
        self.settings.clear()
        self.filled={PLANT[0],LIMITS_BLOCK[0],MODE,MODEL}
        code=self.block((MODEL,1),'identity')[MODEL]
        self.model=MODELS.get(code)
        if self.model is None and code>>8 not in READ_ONLY:
            self.fail('identity',MODEL,'Expected an M-TEC Energy Butler GEN3 or an inverter of the same make',
                      'device_identity')

    def block(self,registers,stage):
        """Registers by their number; zeros only, where there was content before, are an empty answer."""
        first,count=registers
        words=self.holdings(first,count,stage)
        if any(words): self.filled.add(first)
        elif first in self.filled:
            context=self._context(stage,first,count)
            self.diagnostics['failure']={**context,'type':'DeviceReadError','reason':'invalid_response'}
            raise DeviceReadError('Empty answer')
        return dict(zip(range(first,first+count),words))

    def setting(self,registers,stage,fresh=False):
        """Settings by their number, asked again only after SETTINGS_MAX_AGE_S or when ``fresh`` ones are needed."""
        known=self.settings.get(registers[0])
        if known is not None and not fresh and monotonic()-known[1]<SETTINGS_MAX_AGE_S: return known[0]
        data=self.block(registers,stage)
        self.settings[registers[0]]=(data,monotonic())
        return data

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
        self.identity()
        plant,output=self.block(PLANT,'telemetry'),self.block(OUTPUT,'telemetry')
        battery=self.block(BATTERY,'telemetry')
        state=self.running_state()
        if state is not None: self.state=state
        if state==OFF_GRID: self.supply='backup'
        elif state==ON_GRID: self.supply='grid'
        # Waiting for the grid is no off-grid operation, which has a state of its own: a report "grid" goes on to count.
        # A check, a fault or an update say nothing on the grid.
        self.told=state in (ON_GRID,OFF_GRID) or state==WAITING and self.supply=='grid'
        faults=self.holdings(FAULTS,2,'faults')[1]
        soc=watts=None
        # Without a battery its voltage is 0.
        if output[VOLTAGE] and not faults & BATTERY_LOST:
            soc=bounded(battery[SOC]/100,0,100)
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
        ready=battery[BATTERY_STATE] in READY and self.state not in (FAULT,UPDATE)
        self.sample=Sample(monotonic(),ready,soc,watts,output[VOLTAGE]/10,
                           (battery[CHARGE_AMPS]/10,battery[DISCHARGE_AMPS]/10),values)
        return self.sample

    @staticmethod
    def backup_beside(ac,source,backup):
        """The power of the backup output, if the AC power does not contain it; 0 if it does.

        The maker does not say so, and an owner has seen more power at the backup output than at the AC side. What PV
        and battery deliver decides: it has to go somewhere, apart from some losses."""
        return backup if backup>IDLE_W and source-ac>backup/2+abs(source)*.05+50 else 0

    def recent(self):
        """The measurements of this cycle, or new ones."""
        if self.sample is None or monotonic()-self.sample.taken>SAMPLE_MAX_AGE_S: self.read()
        return self.sample

    def shown(self,address,fresh=False):
        """A setting of this plugin as the device shows it, and when that was read."""
        if address==SETPOINT:
            known=self.settings.get(SETPOINT)
            if known is None or fresh or monotonic()-known[1]>=SETTINGS_MAX_AGE_S:
                words=self.holdings(SETPOINT,SETPOINT_COUNT,SETTINGS[SETPOINT])
                # They may all be 0, but an empty answer looks the same.
                if not any(words): words=self.holdings(SETPOINT,SETPOINT_COUNT,SETTINGS[SETPOINT])
                known=self.settings[SETPOINT]=(tuple(words),monotonic())
            return known
        registers=LIMITS_BLOCK if address in LIMITS else (address,1)
        return self.setting(registers,SETTINGS[address],fresh)[address],self.settings[registers[0]][1]

    def lowest_soc(self):
        return self.setting((MIN_SOC,1),'lowest_soc')[MIN_SOC]/10

    def check_controllable(self):
        """Refuse to write where nothing is known about it: another series, or a parallel system."""
        if self.model is None: self.fail('remote_control',MODEL,'This model can only be read',UNSUITABLE[0])
        block=(PARALLEL,1)
        first=PARALLEL not in self.settings
        # 0 is a single inverter, but an empty answer looks the same.
        if self.setting(block,'parallel_system')[PARALLEL] or (
                first and self.setting(block,'parallel_system',fresh=True)[PARALLEL]):
            self.fail('remote_control',PARALLEL,'A parallel system cannot be controlled',UNSUITABLE[1])

    def command(self,address,words):
        """Write a setting (FC16) without reading it back; the next look at it asks the device."""
        self.settings.pop(LIMITS_BLOCK[0] if address in LIMITS else address,None)
        self._request(SETTINGS[address],address,len(words),lambda: self.client.send(address,words))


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
        self.created_at=monotonic()
        # Settings (register -> Sent) this plugin has written, or as read before the first command; the power a limit
        # was meant for; refused raises.
        self.sent={}
        self.meant={}
        self.refusals={}
        # Every word this plugin has written since the mark, or that may be from before a restart; how often settings
        # were written again because the device does not show them; settings that something else has changed, until the
        # release is complete.
        self.ours={address:set() for address in SETTINGS}
        self.repeats=0
        self.unread_at=None
        self.foreign=set()
        # Since when the limits are held without a break; before SETTLE_S one of a former instance may still be shown.
        self.held_since=None
        # When the limits shown by the device were last looked at.
        self.looked={}
        # When the supply was last told.
        self.supply_at=None
        # Whether the own limits were written back; the mark is kept until the device shows them.
        self.returned=False
        # Power of a charge from the grid while it is wanted; whether the last one began since the restart, and whether
        # it is over, while the device may still show its settings; the starts of the last day.
        self.charging=None
        self.begun=self.over=False
        self.starts=deque()
        # Since when the battery power does not follow the command, and whether the command was sent once more for that;
        # attempts to charge without effect.
        self.deviation=None
        self.repeated=False
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        if address==SETPOINT:
            power=words[0]-(words[0]>>15<<16)
            self.written(SETTINGS[address],power*10)
        else: self.written(SETTINGS[address],words[0]/10 if address in LIMITS else words[0])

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
        supply=self.connection.supply
        if self.connection.told: self.supply_at=now
        self._watch(sample)
        self._confirm(now)
        def stamp(value): return None if value is None else now
        charge,discharge=(None,None) if sample.watts is None else (max(0,sample.watts),max(0,-sample.watts))
        return BatteryReading(sample.soc,charge,discharge,stamp(sample.soc),stamp(charge),stamp(discharge),
                              {key:Measurement(value,stamp(value)) for key,value in sample.values.items()},
                              PowerSupplyReading(supply,self.supply_at) if self.supply_at else None)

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
            # The maker counts the house as "AC less meter", so the meter is at the grid connection. Exactly 0 W may
            # also be an inverter without one, and a house below 0 W one that is turned: that is not claimed.
            meter=sample.values.get('grid') and sample.values.get('house_total') is not None
            return BatteryNameplate((size[0]<<16 | size[1]) or None if size else None,*powers,hybrid=True,
                                    grid_meter=True if meter else None)
        finally: self.client.close()

    def _own(self):
        """The limits of the device without this plugin (register -> 0.1 A)."""
        if self.limits_held is False:
            own={address:self.connection.shown(address)[0] for address in LIMITS}
            for address,word in own.items(): self.sent[address]=Sent(word,-inf,True)
        else: own={address:self.held_settings.get(SETTINGS[address]) for address in LIMITS}
        return {address:word if word and word<INVALID else FACTORY for address,word in own.items()}

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,(rated,amps)=self.connection.recent(),self.connection.model
        if not sample.volts: raise DeviceReadError('The battery reports no voltage')
        return tuple(floor(min(rated,sample.volts*min(own[address]/10,amps,allowed or amps)))
                     for address,allowed in zip(LIMITS,sample.allowed))

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the own limits allow; None for a series that is only read."""
        self.connection.identity()
        if self.connection.model is None: return None
        return self._maximum(self._own())

    @property
    def _charge_marked(self):
        """True while settings of a charge of this plugin may be in effect, also of one from before a restart."""
        return CHARGE_SETTINGS[0] in self.held_settings and not self.over

    def _watch(self,sample):
        """Note since when the battery power does not follow the command."""
        kind,watts=None,sample.watts
        # Without a reading what was noted before stays.
        if watts is None: return
        if self.charging is not None:
            if watts>self.charging*(1+DRIFT_SHARE)+EFFECT_MARGIN_W: kind='excess'
            elif watts>=min(IDLE_W,self.charging/2): self.failures=0
            # A nearly full battery takes little power; that is no failure, but discharging it is.
            elif watts<=-IDLE_W or (sample.soc or 0)<FULL_SOC: kind='idle'
        elif self.limits_held:
            charge,discharge=(self._in_effect(address,sample.volts) for address in LIMITS)
            # In self-consumption no charge comes from the grid: with one, that of this plugin has not ended.
            if self.over and MODE in self.sent and (sample.values.get('grid') or 0)>EFFECT_MARGIN_W: charge=0
            refills=(sample.soc or 0)<=self._reserve()
            if watts<-discharge-EFFECT_MARGIN_W or watts>charge+EFFECT_MARGIN_W and not refills: kind='excess'
        if kind is None: self.deviation,self.repeated=None,False
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _reserve(self):
        """Up to this state of charge the inverter may charge the battery on its own."""
        known=self.connection.settings.get(MIN_SOC)
        return (known[0][MIN_SOC]/10 if known else 0)+RESERVE_SOC

    def _in_effect(self,address,volts):
        """The limit of this plugin in W; without one the inverter's own regulation is not judged."""
        last=self.sent.get(address)
        if last is None or last.word==self.held_settings.get(SETTINGS[address]): return inf
        return last.word*volts/10

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    # Settings: ``sent`` is what is wanted, since when, and whether the device has shown it; every command, repetition
    # and release goes through ``_check_device``, ``_replaced`` and ``_put``.

    def _check_device(self):
        """Refuse to write to a device that this plugin must not control: today it may be another one than before."""
        connection=self.connection
        connection.identity()
        connection.check_controllable()
        if self.limits_held and not all(SETTINGS[address] in self.held_settings for address in LIMITS):
            # The remembered settings are lost: whatever this plugin may have set is given back, also a charge.
            setpoint,_=connection.shown(SETPOINT,fresh=True)
            self.hold_limits(True,{**{SETTINGS[address]:FACTORY for address in LIMITS},
                                   **dict(zip(CHARGE_SETTINGS,setpoint[1:]))})

    def _replaced(self,address,fresh=False):
        """True when the device shows a limit that is neither from this plugin nor from before it."""
        word,read_at=self.connection.shown(address,fresh)
        if word>=INVALID: raise DeviceReadError('The device shows no limit')
        # A limit from before a restart, or one changed just before the first command, may be shown late: only after a
        # look SETTLE_S later is another one a change. After the release only the former counts: the user may set one.
        since=self.created_at if self.returned else self.held_since
        settled=since is not None and self.looked.get(address,-inf)-since>=SETTLE_S
        self.looked[address]=read_at
        last=self.sent.get(address)
        if word in self.ours[address] or word==self.held_settings.get(SETTINGS[address]) or last and word==last.word:
            return False
        if not settled: self.ours[address].add(word)
        return settled

    def _put(self,address,word):
        """Write a setting unless it is acknowledged already; without an acknowledgement it is sent again."""
        before=self.sent.get(address)
        if before is not None and before.word==word: return
        # After a restart the device may show one from before for long, or a block only later.
        if before is None: self.ours[address].update((self.connection.shown(address)[0],*(address in LIMITS)*(0,)))
        self.sent.pop(address,None)
        known=word in self.ours[address]
        self.ours[address].add(word)
        try: self.connection.command(address,list(word) if address==SETPOINT else [word])
        except ModbusError as error:
            if refused(error):
                if not known: self.ours[address].remove(word)
                if before is not None: self.sent[address]=before
            raise
        self.sent[address]=Sent(word,monotonic(),False)
        # What was set before the mode does not count in it.
        if word==BATTERY_CONTROL and address==MODE: self.sent.pop(SETPOINT,None)

    def _confirm(self,now):
        """Compare the settings the device shows with those sent; clear the marks once it shows the former ones.

        A former one may be shown late, or a setting was acknowledged but not taken: then it is written again. After the
        release a value that is not from this plugin was set by the user."""
        if not self.limits_held: return
        late,waiting,failure,at_once=[],False,False,False
        try: self.connection.check_controllable()
        except OSError as error: failure,at_once=True,getattr(error,'reason',None) in UNSUITABLE
        for address in () if failure else tuple(self.sent):
            # One that cannot be read does not keep the others from being compared.
            try: state=self._compare(address) if address in self.sent else None
            except OSError: failure=True
            else:
                if state=='late': late.append(address)
                waiting=waiting or state=='waiting'
        # Another control that is noticed by one setting keeps others as well.
        late=[address for address in late if address in self.sent]
        if late:
            if self.repeats>=REPEATS: self._note(True,now)
            # After the release only the few times: a later change by the user must not be undone.
            if self.repeats<REPEATS or not self.returned and all(
                    monotonic()-self.sent[address].at>=LATE_S for address in late):
                self.repeats=min(self.repeats+1,REPEATS)
                for address in late:
                    try: self._again(address)
                    except OSError as error:
                        failure=True
                        at_once=at_once or getattr(error,'exception_code',None) is not None and refused(error)
        if failure:
            # The measurements are complete; the settings are compared again with the next ones.
            self.connection.diagnostics['failure']=None
            if self.unread_at is None: self.unread_at=monotonic()
            # With control on, the next command reports it.
            if self.returned and (at_once or monotonic()-self.unread_at>=UNREAD_S): self._note(True,now)
            return
        self.unread_at=None
        if late or waiting: return
        self._note(False,now)
        self.repeats=0
        if self.over: self._forget_charge()
        if self.returned:
            self.returned=False
            self.sent={}
            self.held_since=None
            for words in self.ours.values(): words.clear()
            self.hold_limits(False)

    def _compare(self,address):
        """Whether the device shows a setting as sent: 'late', 'waiting' while it need not yet, else None."""
        last=self.sent[address]
        word,read_at=self.connection.shown(address)
        if (word not in (GENERAL,BATTERY_CONTROL) if address==MODE else
                self._taken_over() if address==SETPOINT else self._replaced(address)):
            self._changed(address)
        # Until then it may be a former value, also one that happens to be the same.
        elif read_at-last.at<SETTLE_S:
            # Soon after a restart it may be one from before that.
            if read_at-self.created_at<SETTLE_S and (address!=SETPOINT or self._from_charge(word)):
                self.ours[address].add(word)
            return 'waiting'
        elif word==last.word: self.sent[address]=last._replace(seen=True)
        elif last.seen or self.returned and word not in self.ours[address]: self._changed(address)
        # The battery itself tells whether it follows a charge.
        elif self.charging is None or address in LIMITS or not self._follows(): return 'late'
        return None

    def _follows(self):
        """True while the battery charges with the power last sent, or with less where it takes no more."""
        watts=self.connection.sample.watts
        return self.deviation is None and watts is not None and watts<=self.charging*(1+FOLLOW_SHARE)+STEP_W

    def _again(self,address):
        last=self.sent.pop(address)
        # The next command sets up a running charge anew.
        if self.charging is not None: return
        try: self._put(address,last.word)
        finally: self.sent.setdefault(address,last._replace(at=monotonic()))

    def _changed(self,address):
        """Something else has changed a setting; it matters while this plugin controls the battery by it."""
        self.sent.pop(address,None)
        # Another setpoint means another control: it keeps the mode, and the release gives nothing of a charge back.
        if address==SETPOINT:
            self.sent.pop(MODE,None)
            self.over=True
        if self.returned or address not in LIMITS and self.charging is None: return
        self.foreign.add(address)
        # The release leaves a limit like that, also after a restart.
        if address in LIMITS:
            word=self.connection.shown(address)[0]
            self.hold_limits(True,{**self.held_settings,SETTINGS[address]:word})

    def _refuse_foreign(self):
        """The control of the battery ends; what has been noticed is kept until the release is complete."""
        self.charging=None
        address=min(self.foreign)
        self.connection.fail(SETTINGS[address],address,'Another control has changed the setting','forcible_foreign')

    def _note(self,failing,now):
        """One notice while a setting stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The inverter does not show the settings sent',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _taken_over(self,fresh=False):
        """True when another control uses the mode for a charge; its battery power is not from this plugin."""
        connection=self.connection
        mode,mode_at=connection.shown(MODE,fresh)
        if mode!=BATTERY_CONTROL: return False
        words,read_at=connection.shown(SETPOINT,fresh)
        # A charge sets it before the mode: read earlier, it may still be that from before.
        if read_at<mode_at: words,_=connection.shown(SETPOINT,fresh=True)
        if words in self.ours[SETPOINT]: return False
        if not any(words): raise DeviceReadError('Empty answer')
        # After a restart it may be from a charge before that.
        return self.begun or not self._from_charge(words)

    def _from_charge(self,words):
        """True for a setpoint as this plugin writes it for a charge or for its end."""
        rated=self.connection.model[0]//10
        return words[1:]==(rated,-rated & 0xFFFF,0) or words==(0,*map(self.held_settings.get,CHARGE_SETTINGS))

    def _look_again(self):
        """Ask the device whether another control has taken the running charge over, before a power is written."""
        if self._taken_over(fresh=True): return self._changed(SETPOINT)
        mode,last=self.connection.shown(MODE)[0],self.sent.get(MODE)
        # Self-consumption may be from before the charge until the mode for it has been shown.
        if mode not in (GENERAL,BATTERY_CONTROL) or mode==GENERAL and last is not None and last.seen:
            self._changed(MODE)

    def _check_settings(self,charging):
        """Refuse to command an inverter that something else controls, or that does not regulate on its own."""
        connection=self.connection
        if self.charging is not None and not self.foreign: self._look_again()
        if self.foreign: self._refuse_foreign()
        if self.charging is not None: return
        # The mode of a charge of this plugin may be shown long after its end; until then every look is a fresh one,
        # and also before a charge.
        last=self.sent.get(MODE)
        ended=last is not None and last.word==GENERAL
        ending=CHARGE_SETTINGS[0] in self.held_settings
        mode,_=connection.shown(MODE,fresh=ending or charging)
        if mode==GENERAL: return
        if ending and mode==BATTERY_CONTROL:
            if not self._taken_over(fresh=True):
                # In the mode for a charge the battery stands still.
                if ended and self.repeats>=REPEATS:
                    connection.fail('operating_mode',MODE,'The mode for a charge does not end','readback_mismatch')
                return
            self.over=True
        # Any other mode is not from this plugin and stays.
        self.sent.pop(MODE,None)
        connection.fail('operating_mode',MODE,'The inverter does not regulate self-consumption',
                        'forcible_foreign' if mode==BATTERY_CONTROL else 'storage_mode')

    # Charging from the grid

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _charge(self,watts,own):
        """Charge the battery with ``watts`` from PV and the grid."""
        for kind,seconds in (('idle',START_S),('excess',EFFECT_S)):
            if self.charging is not None and self._deviates(kind,seconds):
                self._end_charge()
                self._give_up_charging('The battery does not follow the charging command')
        try:
            if self.charging is None: self._prepare_charge(own)
            # The own limit for charging holds for a commanded charge as well.
            self._limit(own,{MAX_CHARGE:own[MAX_CHARGE]})
            if self._deviates('idle',REPEAT_S) and not self.repeated:
                self.repeated=True
                self.sent.pop(SETPOINT,None)
            # First without the mode, so that no former setpoint takes effect with it.
            self._set_power(watts)
            if MODE not in self.sent or self.sent[MODE].word!=BATTERY_CONTROL:
                self.starts.append(monotonic())
                self._put(MODE,BATTERY_CONTROL)
                self._await_mode()
                self._set_power(watts)
        except ModbusError as error:
            if not refused(error): raise
            self._end_charge()
            self._give_up_charging('The device refuses the charging command')

    def _prepare_charge(self,own):
        """Remember what a charge changes besides the limits."""
        now=monotonic()
        while self.starts and now-self.starts[0]>=DAY_S: self.starts.popleft()
        if len(self.starts)>=STARTS_PER_DAY:
            self.retry_at=self.starts[0]+DAY_S
            raise GridChargeUnavailable('The stored mode has been changed often enough today')
        former=None
        if CHARGE_SETTINGS[0] not in self.held_settings:
            setpoint,_=self.connection.shown(SETPOINT,fresh=True)
            former=dict(zip(CHARGE_SETTINGS,setpoint[1:]))
            self.ours[SETPOINT].add(setpoint)
            self.begun=True
            self.sent.update({SETPOINT:Sent(setpoint,-inf,True),MODE:Sent(GENERAL,-inf,True)})
        self._hold(own,former)
        self.over=False
        # What was noted under the limits says nothing about the charge.
        self.deviation,self.repeated=None,False

    def _set_power(self,watts):
        """The battery power, with as much from the grid as the inverter can take and PV first."""
        # Less is set at once: the limit of the grid connection may ask for it.
        if SETPOINT in self.sent and self.charging is not None and 0<=watts-self.charging<STEP_W: return
        rated=self.connection.model[0]//10
        self._put(SETPOINT,(-(watts//10) & 0xFFFF,rated,-rated & 0xFFFF,0))
        self.charging=watts

    def _await_mode(self):
        """Wait a moment for the device to show the mode; it may also do so late."""
        deadline=monotonic()+CONFIRM_S
        while self.connection.shown(MODE,fresh=True)[0]!=BATTERY_CONTROL and monotonic()<deadline: sleep(CONFIRM_STEP_S)

    def _end_charge(self):
        """Back to self-consumption and to the former settings; returns the refusal if the device declines those."""
        self.charging=self.deviation=refusal=None
        if self._taken_over(fresh=True):
            for address in (MODE,SETPOINT): self.sent.pop(address,None)
            self.over=True
            return None
        mode,_=self.connection.shown(MODE)
        try: self._put(SETPOINT,(0,*(self.held_settings[name] for name in CHARGE_SETTINGS)))
        except ModbusError as error:
            # The mode is what counts.
            if not refused(error): raise
            refusal=error
        # Any other mode is not from this plugin and stays.
        if mode in (GENERAL,BATTERY_CONTROL): self._put(MODE,GENERAL)
        else: self.sent.pop(MODE,None)
        # What was refused is tried again with the next command.
        self.over=refusal is None
        return refusal

    def _forget_charge(self):
        """Drop what a charge had to give back, once the device shows the former settings again."""
        self.over=False
        for address in (MODE,SETPOINT): self.sent.pop(address,None)
        self.hold_limits(True,{name:word for name,word in self.held_settings.items() if name not in CHARGE_SETTINGS})

    # Limits

    def _hold(self,own,former=None):
        """Mark the device before a command of this plugin is sent; what a charge has to give back stays in it."""
        self.returned=False
        if self.held_since is None: self.held_since=monotonic()
        self.hold_limits(True,{**self.held_settings,**{SETTINGS[address]:word for address,word in own.items()},
                               **(former or {})})

    def _raise_limit(self,own,address,word):
        """Raise a limit; if the device refuses, only as far as the battery can use it. Returns the refusal."""
        until,slowed,refusal,tries=self.refusals.get(address,(-inf,False,None,0))
        # Tried again soon where the limit in effect slows the battery down, else later.
        if monotonic()<until and (slowed or not self._slows(own,address)): return refusal
        try: self._put(address,word)
        except ModbusError as error:
            if not refused(error): raise
            # Decided on what the battery can take now.
            self.connection.sample=None
            enough=min(own[address],self._enough(own,address))
            if enough<word and self._slows(own,address):
                try: self._put(address,enough)
                except ModbusError as other:
                    if not refused(other): raise
            slowed=self._slows(own,address)
            pause=min(REFUSED_MOST_S,tries*REFUSED_STEP_S) if slowed else REFUSED_S
            self.refusals[address]=(monotonic()+pause,slowed,error,tries+1)
            return error
        self.refusals.pop(address,None)
        return None

    def _enough(self,own,address):
        """The lowest limit that does not slow the battery down at present (0.1 A)."""
        return ceil(self._maximum(own)[LIMITS.index(address)]*10/self.connection.recent().volts)

    def _slows(self,own,address):
        last=self.sent.get(address)
        return last is None or last.word<min(own[address],self._enough(own,address))

    def _limit(self,own,wanted,*,repeat=False):
        """Set the limits (register -> 0.1 A) that differ from those in effect."""
        for address,word in wanted.items():
            last=self.sent.get(address)
            if last is not None and last.word==word:
                # A battery found blocked is not left like that by the release.
                if word!=own[address] and self.limits_held is False: self._hold(own)
                if not repeat or word==own[address]: continue
                del self.sent[address]
            self._hold(own)
            if self._replaced(address,fresh=True):
                self._changed(address)
                self._refuse_foreign()
            before=self.connection.shown(address)[0] if last is None else last.word
            # A refused raise leaves the lower limit in effect and is tried again; a refused reduction is a failure.
            if word==own[address] or word>before: self._raise_limit(own,address,word)
            else:
                self._put(address,word)
                self.refusals.pop(address,None)

    def _word(self,address,own,watts,most):
        """The limit for ``watts``, in 0.1 A; ``most``: what can flow at present anyway."""
        before=self.sent[address].word if address in self.sent else None
        meant=self.meant.get(address)
        if watts>=most*FULL_SHARES[before!=own[address]]:
            self.meant[address]=None
            return own[address]
        volts=self.connection.recent().volts
        word=min(own[address],floor(watts*10/volts))
        if meant is not None and before and word:
            unchanged=abs(watts-meant)<STEP_W
            if abs(word-before)*volts/10<(max(STEP_W,watts*DRIFT_SHARE) if unchanged else STEP_W): return before
        self.meant[address]=watts
        return word

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        self._check_device()
        sample=connection.recent()
        if sample.soc is None or sample.watts is None or not sample.ready:
            connection.sample=None
            raise DeviceReadError('The battery is not ready')
        connection.lowest_soc()
        own=self._own()
        self._check_settings(charging)
        most=self._maximum(own)
        charge=min(most[0],floor(command.charge_w))
        if charging and charge>=STEP_W: return self._charge(charge,own)
        if self._charge_marked: self._end_charge()
        discharge=0 if command.mode in ('block_discharge','grid_charge') else floor(command.discharge_w)
        repeat=self._deviates('excess',REPEAT_S) and not self.repeated
        if repeat and self.over and self.sent.pop(MODE,None): self._put(MODE,GENERAL)
        self._limit(own,{address:self._word(address,own,*powers)
                         for address,*powers in zip(LIMITS,(charge,discharge),most)},repeat=repeat)
        self.repeated=self.repeated or repeat
        if self._deviates('excess',EFFECT_S):
            connection.fail('power_limits',POWER,'The battery power stays beyond the limits','readback_mismatch',2)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.returned: return
        if self.limits_held is None:
            # The remembered marks cannot be read: the settings may be the user's own, and are not touched.
            self.connection.fail('power_limits',MAX_CHARGE,'Unknown whether limits are still set',
                                 'power_limits_invalid')
        self._check_device()
        refusals=[self._end_charge() if self._charge_marked else None]
        for address in LIMITS:
            # Where the limits cannot be read just now, a battery left blocked would be worse.
            try:
                if address not in self.foreign and self._replaced(address,fresh=True): self._changed(address)
            except OSError: self.connection.diagnostics['failure']=None
            if address in self.foreign: continue
            # Not skipped because the device shows it already: that may be an old value.
            own=self._own()
            refusals.append(self._raise_limit(own,address,own[address]))
        # A refused one is tried again by the next release.
        for refusal in refusals:
            if refusal is not None: raise refusal
        self.deviation=None
        self.foreign.clear()
        self.repeats=0
        self.unread_at=None
        self.returned=True


PLUGINS=(MtecModbus,)
