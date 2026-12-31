"""INVT iMars XD3KTL to XD6KTL (also as an all-in-one device) over Modbus TCP, through a gateway on their RS485 port.

Registers, units and states are from INVT's "RS485 Communication Protocol" V1.38, which also names the sign of the
battery power. Those of the AC side and of the meter follow https://github.com/davidrapan/ha-solarman (MIT) and the
measurements of an owner; most values agree with https://github.com/andresindlp/invt-modbus-mqtt (Unlicense).

Control (off by default) leaves self-consumption to the inverter and only lowers its two limits for the battery
current. The inverter keeps them until they are changed, so the values it had before are remembered across a restart
and written back by the release.

There is no charging from the grid: nobody has shown that a charge ends by itself when Home Assistant fails.
"""
from math import ceil, floor, inf
from time import monotonic
from typing import NamedTuple

from ._transport.modbus_device import ModbusDevice, connection_fields
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters,
    plugin_operation, report_plugin_read,
)

# Kind of the device: 1 is a hybrid inverter; rated powers (0.1 kW) that can be controlled, and that make sense at all.
KIND, RATED, SERIAL = 0x3068, 0x3000, (0x3001, 16)
# What the meter is for: usually no feed-in; with this value it measures an inverter without a battery.
METER, OTHER_INVERTER = 0x306B, 9
HYBRID, CONTROLLED, PLAUSIBLE = 1, range(30, 61), range(10, 301)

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
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
SETTINGS = {MAX_CHARGE: 'max_charge_current', MAX_DISCHARGE: 'max_discharge_current'}
# The highest limit (100 A): given back where the former one is not known, or where the battery was found blocked.
FULL = 1000

# Why a device is not controlled at all: for its model or battery.
UNSUITABLE = ('control_unsupported',)
# Settings are read this often.
SETTINGS_MAX_AGE_S = 60
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# The device may show a former value for this long after a write.
SETTLE_S = 120
# A limit that is acknowledged but not shown is written again a few times, then only rarely.
REPEATS, LATE_S = 3, 6*3600
# They cannot be read back for this long after the release: that is reported.
UNREAD_S = 1800
# Smaller changes are not worth a write. The limit is a current: when only the voltage has changed, it stays until the
# power is off by DRIFT_SHARE.
STEP_W, DRIFT_SHARE = 100, .1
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
# Powers above this say for sure in which direction they flow.
SIGN_W = 300
# A battery that allows less than this share of the rated power is probably cold, full or empty at the moment.
LIKELY_SHARE = .5
IDLE_W = 100
# Exceptions of a device that is busy. INVT refuses a value with 10 and more, the first ones of which gateways use for
# a device that does not answer: then it is unknown whether the limit was taken.
BUSY, UNCLEAR = (5, 6), (10, 11)


def refused(error):
    """True when the device declined a request, or may have done so."""
    return error.exception_code is not None and error.exception_code not in BUSY


def s32(data,register):
    """A signed value, high word first."""
    value=data[register]<<16 | data[register+1]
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
    """A limit as last acknowledged, when that was, and whether the device has shown it since."""
    word: int
    at: float
    seen: bool


class InvtConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        self.rated=self.serial=self.sample=None
        # What the working state said last on the supply, and whether that was in the last answer.
        self.supply=None
        self.told=False
        # Whether another control sets the battery power, as last told.
        self.commanded=False
        self.settings={}

    def identify(self):
        self.sample=None
        self.settings.clear()
        kind,rated=(self.block((address,1),'identity')[address] for address in (KIND,RATED))
        serial=b''.join(word.to_bytes(2,'big') for word in self.block(SERIAL,'identity').values()).strip(b'\0 ')
        if kind!=HYBRID or rated not in PLAUSIBLE or not serial or not all(32<=char<127 for char in serial):
            self.fail('identity',KIND,'Expected an INVT hybrid inverter','device_identity')
        if serial!=self.serial: self.commanded=False
        self.rated,self.serial=rated*100,serial

    def block(self,registers,stage):
        """Registers by their number; zeros only may be an empty answer and are asked for once more."""
        first,count=registers
        words=self.holdings(first,count,stage)
        if not any(words): words=self.holdings(first,count,stage)
        return dict(zip(range(first,first+count),words))

    def setting(self,address,fresh=False):
        """A setting and when it was read; asked again after SETTINGS_MAX_AGE_S or when a ``fresh`` one is needed."""
        known=self.settings.get(MAIN)
        if known is None or fresh or monotonic()-known[1]>=SETTINGS_MAX_AGE_S:
            data=self.block(MAIN,'settings')
            if not any(data.values()): raise DeviceReadError('Empty answer')
            known=self.settings[MAIN]=(data,monotonic())
        return known[0][address],known[1]

    def remote(self):
        """True while another control sets the battery power; older firmware does not know that."""
        asked_at=self.settings.get(REMOTE)
        if asked_at is None or monotonic()-asked_at>=SETTINGS_MAX_AGE_S:
            words=self.optional(self.holdings,*REMOTE,'operating_mode')
            # Zeros may be an empty answer.
            if words is not None and not any(words): words=self.holdings(*REMOTE,'operating_mode')
            # What was told stays, also when the device does not answer for it any more.
            if words is not None:
                self.commanded=any(words[address-REMOTE[0]] for address in (SETPOINT_ON,REMOTE_MODE))
            self.settings[REMOTE]=monotonic()
        return self.commanded

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.problems.clear()
        self.identity()
        plant,battery=self.block(PLANT,'telemetry'),self.block(BATTERY,'telemetry')
        if not any(plant.values()) or not any(battery.values()): raise DeviceReadError('Empty answer')
        if plant[STATE]==OFF_GRID: self.supply='backup'
        elif plant[STATE]==ON_GRID: self.supply='grid'
        # Waiting is no off-grid operation, which has a state of its own: a report "grid" goes on to count. A bypass, a
        # fault or an update say nothing on the grid.
        self.told=plant[STATE] in (ON_GRID,OFF_GRID) or plant[STATE]==WAITING and self.supply=='grid'
        soc=watts=None
        linked=battery[LINK]==1
        # Without a battery its voltage is 0.
        if battery[VOLTAGE]:
            if linked or self.setting(BATTERY_TYPE)[0]!=LITHIUM: soc=bounded(battery[SOC],0,100)
            watts=bounded(round(s32(battery,POWER)/10),-1000000,1000000)
            if watts is not None and abs(watts)>=SIGN_W and battery[DIRECTION]!=(CHARGING if watts>0 else DISCHARGING):
                watts=None
                for key in ('battery_charge','battery_discharge'): self.problem(key,POWER,2,reason='sign_conflict')
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'):
                if key not in self.problems: self.problem(key,POWER,2)
        solar=round(sum(self.block(SOLAR,'telemetry').values())/10)
        ac=bounded(round(s32(plant,AC)/10),-1000000,1000000)
        if None not in (ac,watts): ac+=self.backup_beside(ac,solar-watts,round(s32(battery,BACKUP)/10))
        if ac is None: self.problem('inverter_ac',AC,2)
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=bounded(round(s32(plant,GRID)/10),-1000000,1000000)
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if grid is None: self.problem('grid',GRID,2,45)
            if house is None:
                self.problem('house_total',AC,2,reason='not_reported' if None in (ac,grid) else 'out_of_range')
        self.sample=Sample(monotonic(),linked and plant[STATE] not in (FAULT,UPDATE),soc,watts,battery[VOLTAGE]/10,
                           (battery[CHARGE_AMPS]/10,battery[DISCHARGE_AMPS]/10),values)
        return self.sample

    @staticmethod
    def backup_beside(ac,source,backup):
        """The power of the backup output, if the AC power does not contain it; 0 if it does.

        INVT does not say so. What PV and battery deliver decides: it has to go somewhere, apart from some losses."""
        return backup if backup>IDLE_W and source-ac>backup/2+abs(source)*.05+50 else 0

    def recent(self):
        """The measurements of this cycle, or new ones."""
        if self.sample is None or monotonic()-self.sample.taken>SAMPLE_MAX_AGE_S: self.read()
        return self.sample

    @property
    def controllable(self):
        return self.rated is not None and self.rated//100 in CONTROLLED

    def check_device(self):
        """Refuse to write where nothing is known about it: another model or battery."""
        if not self.controllable or self.setting(BATTERY_TYPE)[0]!=LITHIUM:
            self.fail('remote_control',RATED,'This model can only be read',UNSUITABLE[0])

    def check_controllable(self):
        """Refuse to command an inverter that does not regulate on its own."""
        self.check_device()
        if self.remote():
            self.fail('operating_mode',REMOTE_MODE,'Another control commands the battery','forcible_foreign')
        if self.setting(PRIORITY)[0]!=LOAD_FIRST:
            self.fail('operating_mode',PRIORITY,'The inverter does not regulate self-consumption','storage_mode')

    def command(self,address,word):
        """Write a setting (FC06) without reading it back; the next look at it asks the device."""
        self.settings.pop(MAIN,None)
        self.send(address,word,SETTINGS[address])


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
        self.client.on_write=lambda address,words: self.written(SETTINGS[address],words[0]/10)
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.created_at=monotonic()
        # Limits (register -> Sent) this plugin has written, or as read before the first command; the power each was
        # meant for; refused raises.
        self.sent={}
        self.meant={}
        self.refusals={}
        # Every limit this plugin has written since the mark, or that may be one from before a restart; how often limits
        # were written again because the device does not show them; limits that something else has changed, until the
        # release is complete.
        self.ours={address:set() for address in LIMITS}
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
        # Since when the battery power is beyond a limit, and whether the limits were sent once more for that.
        self.excess_at=None
        self.repeated=False

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def _read(self,states,now):
        sample=self.connection.read()
        self._watch(sample)
        self._confirm(now)
        if self.connection.told: self.supply_at=now
        def stamp(value): return None if value is None else now
        charge,discharge=(None,None) if sample.watts is None else (max(0,sample.watts),max(0,-sample.watts))
        return BatteryReading(sample.soc,charge,discharge,stamp(sample.soc),stamp(charge),stamp(discharge),
                              {key:Measurement(value,stamp(value)) for key,value in sample.values.items()},
                              PowerSupplyReading(self.connection.supply,self.supply_at) if self.supply_at else None)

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
            kind=self.connection.optional(self.connection.holdings,METER,1,'grid_meter') if meter else None
            if kind is not None and kind[0]==OTHER_INVERTER: meter=False
            return BatteryNameplate(None,power,power,hybrid=True,grid_meter=True if meter else None)
        finally: self.client.close()

    def _own(self):
        """The limits of the device without this plugin (register -> 0.1 A)."""
        if self.limits_held is False:
            own={address:self.connection.setting(address)[0] for address in LIMITS}
            self.sent={address:Sent(word,-inf,True) for address,word in own.items()}
        else: own={address:self.held_settings.get(SETTINGS[address]) for address in LIMITS}
        return {address:word if word and word<=FULL else FULL for address,word in own.items()}

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,rated=self.connection.recent(),self.connection.rated
        if not sample.volts: raise DeviceReadError('The battery reports no voltage')
        return tuple(floor(min(rated,sample.volts*own[address]/10,sample.volts*amps or rated))
                     for address,amps in zip(LIMITS,sample.allowed))

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the own limits allow; None for a model that is only read."""
        self.connection.identity()
        return self._maximum(self._own()) if self.connection.controllable else None

    def _watch(self,sample):
        """Note since when the battery power is beyond a limit of this plugin."""
        # Without a reading what was noted before stays.
        if sample.watts is None: return
        excess=False
        if self.limits_held:
            charge,discharge=(self._in_effect(address,sample.volts)+EFFECT_MARGIN_W for address in LIMITS)
            known=self.connection.settings.get(MAIN)
            refills=(sample.soc or 0)<=(100-known[0][DEPTH] if known else 0)+RESERVE_SOC
            excess=sample.watts<-discharge or sample.watts>charge and not refills
        if not excess: self.excess_at,self.repeated=None,False
        elif self.excess_at is None: self.excess_at=monotonic()

    def _in_effect(self,address,volts):
        """The limit of this plugin in W; without one the inverter's own regulation is not judged."""
        last=self.sent.get(address)
        if last is None or last.word==self.held_settings.get(SETTINGS[address]): return inf
        return last.word*volts/10

    def _beyond(self,seconds):
        """True when the battery power has been beyond a limit for this long."""
        return self.excess_at is not None and monotonic()-self.excess_at>=seconds

    # Limits: ``sent`` is what is wanted, since when, and whether the device has shown it; every command, repetition and
    # release goes through ``check_device``, ``_replaced`` and ``_put``.

    def _replaced(self,address,fresh=False):
        """True when the device shows a limit that is neither from this plugin nor from before it."""
        word,read_at=self.connection.setting(address,fresh)
        if word>FULL: raise DeviceReadError('The device shows no limit')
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
        """Write a limit unless it is acknowledged already; without an acknowledgement it is sent again."""
        before=self.sent.get(address)
        if before is not None and before.word==word: return
        # After a restart the device may show one from before for long, or only later, most likely a block.
        if before is None: self.ours[address].update((0,self.connection.setting(address)[0]))
        self.sent.pop(address,None)
        known=word in self.ours[address]
        self.ours[address].add(word)
        try: self.connection.command(address,word)
        except ModbusError as error:
            if refused(error) and error.exception_code not in UNCLEAR:
                if not known: self.ours[address].remove(word)
                if before is not None: self.sent[address]=before
            raise
        self.sent[address]=Sent(word,monotonic(),False)

    def _confirm(self,now):
        """Compare the limits the device shows with those sent; clear the mark once it shows the former ones.

        A former one may be shown late, or a limit was acknowledged but not taken: then it is written again. After the
        release a value that is not from this plugin was set by the user."""
        if not self.limits_held: return
        late,waiting,failure,at_once=[],False,False,False
        try: self.connection.check_device()
        except OSError as error: failure,at_once=True,getattr(error,'reason',None) in UNSUITABLE
        for address in () if failure else tuple(self.sent):
            # One that cannot be read does not keep the other from being compared.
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
            # The measurements are complete; the limits are compared again with the next ones.
            self.connection.diagnostics['failure']=None
            if self.unread_at is None: self.unread_at=monotonic()
            # With control on, the next command reports it.
            if self.returned and (at_once or monotonic()-self.unread_at>=UNREAD_S): self._note(True,now)
            return
        self.unread_at=None
        if late or waiting: return
        self._note(False,now)
        self.repeats=0
        if self.returned:
            self.returned=False
            self.sent={}
            self.held_since=None
            for words in self.ours.values(): words.clear()
            self.hold_limits(False)

    def _compare(self,address):
        """Whether the device shows a limit as sent: 'late', 'waiting' while it need not yet, else None."""
        last=self.sent[address]
        word,read_at=self.connection.setting(address)
        if self._replaced(address): self._changed(address)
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
        """Something else has changed a limit; it matters while this plugin controls the battery by it."""
        self.sent.pop(address,None)
        if self.returned: return
        self.foreign.add(address)
        # The release leaves it like that, also after a restart.
        self.hold_limits(True,{**self.held_settings,SETTINGS[address]:self.connection.setting(address)[0]})

    def _refuse_foreign(self):
        """The control of the battery ends; what has been noticed is kept until the release is complete."""
        address=min(self.foreign)
        self.connection.fail(SETTINGS[address],address,'Another control has changed the limit','forcible_foreign')

    def _note(self,failing,now):
        """One notice while a limit stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The inverter does not show the limits sent',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _hold(self,own):
        """Mark the device before a command of this plugin is sent."""
        self.returned=False
        if self.held_since is None: self.held_since=monotonic()
        self.hold_limits(True,{SETTINGS[address]:word for address,word in own.items()})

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

    def _limit(self,own,wanted,repeat):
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
            before=self.connection.setting(address)[0] if last is None else last.word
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
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not supported')
        connection=self.connection
        connection.identity()
        connection.check_controllable()
        sample=connection.recent()
        if sample.soc is None or sample.watts is None or not sample.ready:
            connection.sample=None
            raise DeviceReadError('The battery is not ready')
        own=self._own()
        if self.foreign: self._refuse_foreign()
        discharge=0 if command.mode=='block_discharge' else command.discharge_w
        repeat=self._beyond(REPEAT_S) and not self.repeated
        self._limit(own,{address:self._word(address,own,watts,most) for address,watts,most
                         in zip(LIMITS,(command.charge_w,discharge),self._maximum(own))},repeat)
        self.repeated=self.repeated or repeat
        if self._beyond(EFFECT_S):
            connection.fail('power_limits',POWER,'The battery power stays beyond the limits','readback_mismatch',2)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.returned: return
        self.connection.identity()
        if self.limits_held is None:
            # The remembered marks cannot be read: the limits may be the user's own, and are not touched.
            self.connection.fail('power_limits',MAX_CHARGE,'Unknown whether limits are still set',
                                 'power_limits_invalid')
        self.connection.check_device()
        refusals=[]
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
        self.excess_at=None
        self.foreign.clear()
        self.repeats=0
        self.unread_at=None
        self.returned=True


PLUGINS = (InvtModbus,)
