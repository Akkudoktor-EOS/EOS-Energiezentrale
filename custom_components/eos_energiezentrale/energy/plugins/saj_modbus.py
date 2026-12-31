"""SAJ hybrid inverters (H2, HS2, HS3; also sold as Ampere.StoragePro) over Modbus TCP.

Registers and signs of the H2 family agree in evcc (MIT, https://github.com/evcc-io/evcc),
https://github.com/stanus74/home-assistant-saj-h2-modbus (MIT) and OpenAmpere (MIT,
https://github.com/Gr33ndev/OpenAmpere); how a charge from the grid is started and ended follows OpenAmpere. Those of
the HS3 are from SAJ's "HS3 Communication Protocol" V1.3 and https://github.com/Counterphase-Labs/ha-saj-local (MIT).

Control (off by default, H2 family only) leaves self-consumption to the inverter and only lowers its two power limits.
The inverter keeps them until they are changed, so the values it had before are remembered across a restart and
written back by the release.

Charging from the grid (off by default as well) uses the last charge slot of the inverter for a quarter of an hour at a
time: when Home Assistant fails, the charge ends with the slot. The slot would come back every week, so it is given
back as well. SAJ does not say whether settings are stored for good; they are written as if they were.
"""
from collections import deque
from datetime import date
from math import ceil, floor, inf
from time import monotonic
from typing import NamedTuple

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters,
    plugin_operation, report_plugin_read,
)

TIMEOUT_S = 5
# Device types (0x8F00): the H2 and HS2 that can be controlled, the whole family, and the HS3.
CONTROLLED = (0x5A, 0x5B, 0x5C, 0x5D, 0x5E)
FAMILY = range(0x50, 0x70)
HS3 = (0x1410, 0x1610)
# A rated power outside this range (W) is no basis for limits in shares of it.
RATED_W = (1000, 60000)

# Measurements in the blocks they are read in, each as (first, count).
IDENTITY, KIND, RATED = (0x8F00, 2), 0x8F00, 0x8F01
# The clock before the working state tells an empty answer from "starting".
CLOCK, STATE = 0x4000, 0x4004
BATTERY, VOLTAGE, SOC = (0x4069, 7), 0x4069, 0x406F
POWERS, SECOND_METER, SOLAR, POWER, AC, GRID = (0x40A0, 14), 0x40A3, 0x40A5, 0x40A6, 0x40A9, 0x40AD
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
SLOT_BIT = 1<<6
SELF_USE, BY_SLOTS, PASSIVE = 0, 1, 3
# Names of the settings in the write monitor, and in the values remembered for the release.
SETTINGS = {MODE: 'operating_mode', MAX_CHARGE: 'max_charge_power', MAX_DISCHARGE: 'max_discharge_power',
            CHARGE_SLOTS: 'charge_slots', DISCHARGE_SLOTS: 'discharge_slots', BEGIN: 'charge_slot_begin',
            END: 'charge_slot_end', SLOT: 'charge_slot_power', OUTSIDE: 'outside_slots'}
# What a charge changes besides the mode, in the order in which it is given back.
CHARGE_SETTINGS = (CHARGE_SLOTS, DISCHARGE_SLOTS, OUTSIDE, BEGIN, END, SLOT)
# The whole rated power: given back where the former limit is not known, or where the battery was found blocked.
FULL, HIGHEST = 1000, 1100

# Why a device is not controlled at all: for its model, or for want of a rated power.
UNSUITABLE = ('control_unsupported', 'power_limits_invalid')
# Settings are read this often.
SETTINGS_MAX_AGE_S = 60
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# The device may show a former value for this long after a write; data loggers have been seen to do so for minutes.
SETTLE_S = 360
# A setting that is acknowledged but not shown is written again a few times, then only rarely.
REPEATS, LATE_S = 3, 6*3600
# They cannot be read back for this long after the release: that is reported.
UNREAD_S = 1800
# Smaller changes are not worth a write: in W for a command, in 0.1 % for a limit in the device.
STEP_W, STEP, ROUND = 100, 50, 10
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
# Close to its lowest state of charge the inverter may charge the battery on its own.
RESERVE_SOC = 10
# A charge from the grid: length of the slot, and when it is prolonged (min); when it counts as without effect (a
# battery at its lowest state of charge has switched itself off and needs some minutes); the pause before it is tried
# again, and how often in a row; how many a day.
SLOT_MIN, PROLONG_MIN, DAY_MIN = 15, 5, 1440
START_S = 600
RETRY_S = 900
ATTEMPTS = 3
STARTS_PER_DAY = 10
DAY_S = 86400
IDLE_W = 100
# This close to its highest state of charge the battery may take little power.
FULL_SOC = 5
# The clock of the device ends a slot; it is checked this long after the start of a charge (s).
CLOCK_S = 90
# A battery that allows less than this share of the rated power is probably cold, full or empty at the moment.
LIKELY_SHARE = .5


def signed(word):
    return word-(word>>15<<16)


def clock_time(minute):
    """Minutes since midnight as the device writes a time."""
    return minute//60<<8 | minute%60


class Sample(NamedTuple):
    """Measurements of one moment; battery power with charging positive, grid power with import positive."""
    taken: float
    ready: bool
    soc: float | None
    watts: int | None
    volts: float
    values: dict


class Sent(NamedTuple):
    """A setting as last acknowledged, when that was, and whether the device has shown it since."""
    word: int
    at: float
    seen: bool


class SajConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,timeout=TIMEOUT_S)
        self.kind=self.rated=self.sample=None
        # The working state; what it said last on the supply, and whether that was in the last answer.
        self.state=self.supply=None
        self.told=False
        self.settings={}

    def identify(self):
        self.sample=None
        self.settings.clear()
        data=self.block(IDENTITY,'identity')
        self.kind,self.rated=data[KIND],data[RATED]
        if self.kind not in FAMILY and self.kind not in HS3:
            self.fail('identity',KIND,'Expected a SAJ hybrid inverter H2, HS2 or HS3','device_identity')

    def block(self,registers,stage):
        """Registers by their number; zeros only may be an empty answer and are asked for once more."""
        first,count=registers
        words=self.holdings(first,count,stage)
        if not any(words): words=self.holdings(first,count,stage)
        return dict(zip(range(first,first+count),words))

    def unless_refused(self,registers,stage):
        """A block that not every device has; None when it is refused."""
        if registers[0] in self.absent: return None
        try: return self.block(registers,stage)
        except ModbusError as error:
            if not refused(error): raise
            self.absent.add(registers[0])
            self.diagnostics['failure']=None
            return None

    def setting(self,address,fresh=False):
        """A setting and when it was read; asked again after SETTINGS_MAX_AGE_S or when a ``fresh`` one is needed."""
        registers=MODES if address>=MODES[0] else SLOTS
        known=self.settings.get(registers)
        if known is None or fresh or monotonic()-known[1]>=SETTINGS_MAX_AGE_S:
            data=self.block(registers,'settings')
            if registers is MODES and not any(data.values()): raise DeviceReadError('Empty answer')
            known=self.settings[registers]=(data,monotonic())
        return known[0][address],known[1]

    def allowed_amps(self):
        """Currents the battery allows at present for charging and discharging; 0 where the device does not say."""
        known=self.settings.get(ALLOWED)
        if known is None or monotonic()-known[1]>=SETTINGS_MAX_AGE_S:
            data=None if self.kind in HS3 else self.unless_refused(ALLOWED,'battery_limits')
            known=self.settings[ALLOWED]=(data or {},monotonic())
        return tuple(known[0].get(address,0)/10 for address in (CHARGE_AMPS,DISCHARGE_AMPS))

    def running_state(self):
        """The working state; None for an empty answer."""
        data=self.unless_refused((CLOCK,STATE-CLOCK+1),'running_state') or self.block((STATE,1),'running_state')
        return data[STATE] if any(data.values()) else None

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.problems.clear()
        self.identity()
        state=self.running_state()
        if state is not None: self.state=state
        if state==OFF_GRID: self.supply='backup'
        elif state in ON_GRID: self.supply='grid'
        # In standby the backup output is not connected, so there is no backup operation: a report "grid" goes on to
        # count. The other states say nothing on the grid.
        self.told=state in (*ON_GRID,OFF_GRID) or state==STANDBY and self.supply=='grid'
        battery,powers=self.block(BATTERY,'telemetry'),self.block(POWERS,'telemetry')
        soc=watts=None
        # Without a battery its voltage is 0.
        if battery[VOLTAGE]:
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
        self.sample=Sample(monotonic(),self.state not in NOT_READY,soc,watts,battery[VOLTAGE]/10,values)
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

    def recent(self):
        """The measurements of this cycle, or new ones."""
        if self.sample is None or monotonic()-self.sample.taken>SAMPLE_MAX_AGE_S: self.read()
        return self.sample

    def clock(self):
        """Weekday (0: Monday) and seconds since midnight by the clock of the device."""
        year,day,time,second=words=self.holdings(CLOCK,4,'clock')
        if not any(words): raise DeviceReadError('Empty answer')
        hour,minute,second=time>>8,time & 255,second>>8
        try: weekday=date(year,day>>8,day & 255).weekday()
        except ValueError: hour=24
        if hour>23 or minute>59 or second>59: raise GridChargeUnavailable('The clock of the device is not set')
        return weekday,(hour*60+minute)*60+second

    def check_controllable(self):
        if self.kind not in CONTROLLED:
            self.fail('remote_control',KIND,'This model can only be read',UNSUITABLE[0])
        if not RATED_W[0]<=self.rated<=RATED_W[1]:
            self.fail('remote_control',RATED,'The device reports no valid rated power',UNSUITABLE[1])

    def command(self,address,word):
        """Write a setting (FC06) without reading it back; the next look at it asks the device."""
        self.settings.pop(MODES if address>=MODES[0] else SLOTS,None)
        self.send(address,word,SETTINGS[address])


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
        self.created_at=monotonic()
        # Settings (register -> Sent) this plugin has written, or as read before the first command; refused raises.
        self.sent={}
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
        # A charge from the grid: the settings for it (register -> word) while it is wanted, when its slot ends, its
        # power once all of them are acknowledged; the last look at the clock of the device, and whether it is known to
        # run; whether the charge is over, while the device may still show its settings; the starts of the last day.
        self.plan=self.ends_at=self.charging=self.clocked=None
        self.clock_runs=self.over=False
        self.starts=deque()
        # Since when the battery power does not follow the command, and whether the limits were sent once more for
        # that; attempts to charge without effect.
        self.deviation=None
        self.repeated=False
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        word,=words
        if address in LIMITS: value=f'{word/10:g} %'
        elif address in (BEGIN,END): value=f'{word>>8:02}:{word & 255:02}'
        elif address==SLOT: value=f'{word & 255} %'
        else: value=word
        self.written(SETTINGS[address],value)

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
        """Maximum powers of the battery and whether the inverter measures the grid; its size is not reported."""
        connection=self.connection
        try:
            sample=connection.read()
            powers,rated=(None,None),connection.rated
            if RATED_W[0]<=rated<=RATED_W[1]:
                # What the battery allows at the moment falls when it is cold, full or empty, but not always for both
                # directions alike: the larger one is closest to its rating. Little power is left to the user to enter.
                amps=max(connection.allowed_amps())
                power=floor(min(rated,sample.volts*amps if amps else rated))
                if power>=rated*LIKELY_SHARE: powers=(power,power)
            # The H2 calls it the meter of the system, the HS3 regulates by meter A. Exactly 0 W may also be an inverter
            # without one, and a house below 0 W a meter that is turned: that is not claimed.
            meter=sample.values.get('grid') and sample.values.get('house_total') is not None
            return BatteryNameplate(None,*powers,hybrid=True,grid_meter=True if meter else None)
        finally: self.client.close()

    def _own(self):
        """The limits of the device without this plugin (register -> 0.1 %)."""
        if self.limits_held is False:
            own={address:self.connection.setting(address)[0] for address in LIMITS}
            for address,word in own.items(): self.sent[address]=Sent(word,-inf,True)
        else: own={address:self.held_settings.get(SETTINGS[address]) for address in LIMITS}
        return {address:word if word and word<=HIGHEST else FULL for address,word in own.items()}

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,rated=self.connection.recent(),self.connection.rated
        if not sample.volts: raise DeviceReadError('The battery reports no voltage')
        return tuple(floor(min(rated,rated*own[address]/1000,sample.volts*amps if amps else rated))
                     for address,amps in zip(LIMITS,self.connection.allowed_amps()))

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the own limits allow; None for a model that is only read."""
        self.connection.identity()
        if self.connection.kind not in CONTROLLED: return None
        self.connection.check_controllable()
        return self._maximum(self._own())

    @property
    def _charge_marked(self):
        """True while settings of a charge of this plugin may be in effect, also of one from before a restart."""
        return SETTINGS[CHARGE_SLOTS] in self.held_settings and not self.over

    def _watch(self,sample):
        """Note since when the battery power does not follow the command."""
        kind,watts=None,sample.watts
        # Without a reading what was noted before stays.
        if watts is None: return
        # Once its slot is over, a charge has ended by itself; the next command makes it a new one.
        if self.charging is not None and monotonic()>=self.ends_at: self.charging=self.deviation=None
        if self.charging is not None:
            # Power from PV may come on top.
            if watts>self.charging+(sample.values['solar'] or 0)+EFFECT_MARGIN_W: kind='excess'
            elif watts>=min(IDLE_W,self.charging/2): self.failures=0
            # A nearly full battery takes little power; that is no failure, but discharging it is.
            elif watts<=-IDLE_W or (sample.soc or 0)<self._bound(MAX_SOC,100)-FULL_SOC: kind='idle'
        elif self.limits_held:
            charge,discharge=(self._in_effect(address) for address in LIMITS)
            # In self-consumption no charge comes from the grid: with one, that of this plugin has not ended.
            if self.over and MODE in self.sent and (sample.values.get('grid') or 0)>EFFECT_MARGIN_W: charge=0
            refills=(sample.soc or 0)<=self._bound(MIN_SOC,0)+RESERVE_SOC
            if watts<-discharge-EFFECT_MARGIN_W or watts>charge+EFFECT_MARGIN_W and not refills: kind='excess'
        if kind is None: self.deviation,self.repeated=None,False
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _bound(self,address,otherwise):
        """A bound of the state of charge as last read (%)."""
        known=self.connection.settings.get(MODES)
        return known[0][address] if known else otherwise

    def _in_effect(self,address):
        """The limit of this plugin in W; without one the inverter's own regulation is not judged."""
        last=self.sent.get(address)
        if last is None or last.word==self.held_settings.get(SETTINGS[address]): return inf
        return last.word*self.connection.rated/1000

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
            # The remembered settings are lost: whatever this plugin may have set is given back.
            mode,_=connection.setting(MODE,fresh=True)
            shown={address:connection.setting(address,fresh=address in (CHARGE_SLOTS,OUTSIDE))[0]
                   for address in CHARGE_SETTINGS}
            charge=shown[CHARGE_SLOTS]==SLOT_BIT and shown[DISCHARGE_SLOTS]==0 and shown[OUTSIDE]==1
            if charge: shown[CHARGE_SLOTS]=0
            # By slots that look otherwise the user charges.
            former=shown if mode==SELF_USE or mode==BY_SLOTS and charge else {}
            self.hold_limits(True,{SETTINGS[address]:word
                                   for address,word in {**dict.fromkeys(LIMITS,FULL),**former}.items()})

    def _replaced(self,address,fresh=False):
        """True when the device shows a limit that is neither from this plugin nor from before it."""
        word,read_at=self.connection.setting(address,fresh)
        if word>HIGHEST: raise DeviceReadError('The device shows no limit')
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
        if before is None: self.ours[address].update((self.connection.setting(address)[0],*(address in LIMITS)*(0,)))
        self.sent.pop(address,None)
        known=word in self.ours[address]
        self.ours[address].add(word)
        try: self.connection.command(address,word)
        except ModbusError as error:
            if refused(error):
                if not known: self.ours[address].remove(word)
                if before is not None: self.sent[address]=before
            raise
        self.sent[address]=Sent(word,monotonic(),False)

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
            try: state=self._compare(address)
            except OSError: failure=True
            else:
                if state=='late': late.append(address)
                waiting=waiting or state=='waiting'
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
        word,read_at=self.connection.setting(address)
        if (word not in (SELF_USE,BY_SLOTS) if address==MODE else address in LIMITS and self._replaced(address)):
            self._changed(address)
        # Until then it may be a former value, also one that happens to be the same.
        elif read_at-last.at<SETTLE_S:
            # Soon after a restart it may be one from before that.
            if read_at-self.created_at<SETTLE_S: self.ours[address].add(word)
            return 'waiting'
        elif word==last.word: self.sent[address]=last._replace(seen=True)
        elif last.seen or self.returned and word not in self.ours[address]: self._changed(address)
        else: return 'late'
        return None

    def _again(self,address):
        last=self.sent.pop(address)
        try: self._put(address,last.word)
        finally: self.sent.setdefault(address,last._replace(at=monotonic()))

    def _changed(self,address):
        """Something else has changed a setting; it matters while this plugin controls the battery by it."""
        self.sent.pop(address,None)
        if self.returned or address not in LIMITS and self.plan is None: return
        self.foreign.add(address)
        # The release leaves it like that, also after a restart, but for the slot of this plugin.
        name=SETTINGS[address]
        if name in self.held_settings:
            word,_=self.connection.setting(address)
            if address==CHARGE_SLOTS: word=word & ~SLOT_BIT | self.held_settings[name] & SLOT_BIT
            self.hold_limits(True,{**self.held_settings,name:word})

    def _refuse_foreign(self):
        """The control of the battery ends; what has been noticed is kept until the release is complete."""
        # What a charge has changed is given back by the release.
        self.plan=self.charging=None
        address=min(self.foreign)
        self.connection.fail(SETTINGS[address],address,'Another control has changed the setting','forcible_foreign')

    def _note(self,failing,now):
        """One notice while a setting stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The inverter does not show the settings sent',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _look_again(self):
        """Ask the device whether something else has changed the running charge, before a power is written."""
        for address in (MODE,CHARGE_SLOTS): self.connection.setting(address,fresh=True)
        for address,last in tuple(self.sent.items()):
            word,_=self.connection.setting(address)
            if last.seen and word!=last.word or address==MODE and word not in (SELF_USE,BY_SLOTS):
                self._changed(address)

    def _check_settings(self,charging):
        """Refuse to command an inverter that something else controls, or that does not regulate on its own."""
        connection=self.connection
        if self.plan is not None and not self.foreign: self._look_again()
        if self.foreign: self._refuse_foreign()
        if self.plan is not None: return
        # The mode of a charge of this plugin may be shown long after its end; until then every look is a fresh one,
        # and also before a charge.
        last=self.sent.get(MODE)
        ended=last is not None and last.word==SELF_USE
        ending=SETTINGS[CHARGE_SLOTS] in self.held_settings
        mode,_=connection.setting(MODE,fresh=ending or charging)
        if mode==SELF_USE: return
        if ending and mode==BY_SLOTS:
            # Without the end of a charge the battery follows the slots of the user.
            if ended and self.repeats>=REPEATS:
                connection.fail('operating_mode',MODE,'The mode for a charge does not end','readback_mismatch')
            return
        # Any other mode is not from this plugin and stays.
        self.sent.pop(MODE,None)
        connection.fail('operating_mode',MODE,'The inverter does not regulate self-consumption',
                        'forcible_foreign' if mode==PASSIVE else 'storage_mode')

    # Charging from the grid

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _charge(self,watts,own):
        """Charge the battery with ``watts`` from the grid, for as long as this is called."""
        for kind,seconds in (('idle',START_S),('excess',EFFECT_S)):
            if self.charging is not None and self._deviates(kind,seconds):
                self._end_charge()
                self._give_up_charging('The battery does not follow the charging command')
        percent=min(100,max(1,floor(watts*100/self.connection.rated)))
        try:
            if self.plan is None: self._plan_charge(own)
            elif monotonic()>=self.ends_at-PROLONG_MIN*60: self._prolong()
            elif not self.clock_runs and monotonic()-self.clocked[0]>=CLOCK_S: self._clock()
            power=self.plan[SLOT] & 255
            # Less is set at once: the limit of the grid connection may ask for it.
            if percent<power or not power or (percent-power)*10>=STEP: self.plan[SLOT]=self.plan[SLOT]-power+percent
            # Outside the slot, too, the battery keeps its charge.
            self._limit(own,{MAX_CHARGE:own[MAX_CHARGE],MAX_DISCHARGE:0})
            for address,word in self.plan.items(): self._put(address,word)
        except ModbusError as error:
            if not refused(error): raise
            self._end_charge()
            self._give_up_charging('The device refuses the charging command')
        self.charging=self.connection.rated*(self.plan[SLOT] & 255)//100

    def _plan_charge(self,own):
        """What a charge needs: only its own slot, switched on last."""
        now=monotonic()
        while self.starts and now-self.starts[0]>=DAY_S: self.starts.popleft()
        if len(self.starts)>=STARTS_PER_DAY:
            self.retry_at=self.starts[0]+DAY_S
            raise GridChargeUnavailable('The settings have been changed often enough today')
        self.clocked,self.clock_runs=None,False
        day,begin,end,seconds=self._slot(*self._clock())
        if SETTINGS[CHARGE_SLOTS] not in self.held_settings:
            former={address:self.connection.setting(address,fresh=address in (CHARGE_SLOTS,OUTSIDE))[0]
                    for address in CHARGE_SETTINGS}
            self._hold(own,former)
            self.sent.update({address:Sent(word,-inf,True) for address,word in {**former,MODE:SELF_USE}.items()})
        self.over=False
        # What was noted under the limits says nothing about the charge.
        self.deviation,self.repeated=None,False
        self.starts.append(now)
        self.ends_at=now+seconds
        self.plan={BEGIN:clock_time(begin),END:clock_time(end),SLOT:day<<8,OUTSIDE:1,DISCHARGE_SLOTS:0,
                   CHARGE_SLOTS:SLOT_BIT,MODE:BY_SLOTS}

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
        """The clock of the device. When it stands still a slot does not end: then charging is given up for good."""
        now,clock=monotonic(),self.connection.clock()
        if self.clocked is not None:
            since,(weekday,second)=self.clocked
            moved=((clock[0]-weekday)%7*DAY_S+clock[1]-second)%(7*DAY_S)
            if moved<(now-since)/2:
                self._end_charge()
                self.grid_charge=False
                raise GridChargeUnavailable('The clock of the device stands still')
            self.clock_runs=True
        self.clocked=(now,clock)
        return clock

    def _prolong(self):
        """Move the end of the slot, or on to a slot of the next day."""
        day,begin,end,seconds=self._slot(*self._clock())
        if day!=self.plan[SLOT]>>8: self.plan.update({BEGIN:clock_time(begin),SLOT:day<<8 | self.plan[SLOT] & 255})
        self.plan[END]=clock_time(end)
        self.ends_at=monotonic()+seconds

    def _end_charge(self):
        """Back to self-consumption and to the former slots; returns the refusal if the device declines one of them."""
        self.plan=self.charging=self.deviation=None
        mode,_=self.connection.setting(MODE,fresh=True)
        former={address:self.held_settings[SETTINGS[address]] for address in CHARGE_SETTINGS}
        # Any other mode is not from this plugin and stays.
        if mode in (SELF_USE,BY_SLOTS) and MODE not in self.foreign: self._put(MODE,SELF_USE)
        else: self.sent.pop(MODE,None)
        refusal=None
        for address,word in former.items():
            if address in self.foreign and word==self.connection.setting(address)[0]: continue
            try: self._put(address,word)
            except ModbusError as error:
                # In self-consumption the slots have no effect.
                if not refused(error): raise
                refusal=error
        # What was refused is tried again with the next command.
        self.over=refusal is None
        return refusal

    def _forget_charge(self):
        """Drop what a charge had to give back, once the device shows the former settings again."""
        self.over=False
        for address in (MODE,)+CHARGE_SETTINGS: self.sent.pop(address,None)
        if SETTINGS[CHARGE_SLOTS] in self.held_settings:
            self.hold_limits(True,{SETTINGS[address]:self.held_settings[SETTINGS[address]] for address in LIMITS})

    # Limits

    def _hold(self,own,former=None):
        """Mark the device before a command of this plugin is sent; what a charge has to give back stays in it."""
        self.returned=False
        if self.held_since is None: self.held_since=monotonic()
        self.hold_limits(True,{**self.held_settings,**{SETTINGS[address]:word for address,word in own.items()},
                               **{SETTINGS[address]:word for address,word in (former or {}).items()}})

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
            self.connection.settings.pop(ALLOWED,None)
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
        """The lowest limit that does not slow the battery down at present (0.1 %)."""
        return ceil(self._maximum(own)[LIMITS.index(address)]*1000/self.connection.rated/ROUND)*ROUND

    def _slows(self,own,address):
        last=self.sent.get(address)
        return last is None or last.word<min(own[address],self._enough(own,address))

    def _limit(self,own,wanted,*,repeat=False):
        """Set the limits (register -> 0.1 %) that differ from those in effect."""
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
            before=self.connection.setting(address)[0] if last is None else last.word
            # A refused raise leaves the lower limit in effect and is tried again; a refused reduction is a failure.
            if word==own[address] or word>before: self._raise_limit(own,address,word)
            else:
                self._put(address,word)
                self.refusals.pop(address,None)

    def _word(self,address,own,watts,most):
        """The limit for ``watts``, in 0.1 %; ``most``: what can flow at present anyway."""
        last=self.sent.get(address)
        before=None if last is None else last.word
        if watts>=most*FULL_SHARES[before!=own[address]]: return own[address]
        word=min(own[address],floor(watts*1000/self.connection.rated/ROUND)*ROUND)
        return before if before and word and abs(word-before)<STEP else word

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
        own=self._own()
        self._check_settings(charging)
        most=self._maximum(own)
        charge=min(most[0],floor(command.charge_w))
        if charging and charge>=STEP_W: return self._charge(charge,own)
        if self._charge_marked: self._end_charge()
        discharge=0 if command.mode in ('block_discharge','grid_charge') else floor(command.discharge_w)
        repeat=self._deviates('excess',REPEAT_S) and not self.repeated
        if repeat and self.over and self.sent.pop(MODE,None): self._put(MODE,SELF_USE)
        self._limit(own,{address:self._word(address,own,*powers)
                         for address,*powers in zip(LIMITS,(charge,discharge),most)},repeat=repeat)
        self.repeated=self.repeated or repeat
        if self._deviates('excess',EFFECT_S):
            connection.fail('power_limits',POWER,'The battery power stays beyond the limits','readback_mismatch')

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.returned: return
        if self.limits_held is None:
            # The remembered marks cannot be read: the settings may be the user's own, and are not touched.
            self.connection.fail('power_limits',MAX_CHARGE,'Unknown whether limits are still set',
                                 'power_limits_invalid')
        self._check_device()
        if self.plan is not None: self._look_again()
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


PLUGINS = (SajModbus,)
