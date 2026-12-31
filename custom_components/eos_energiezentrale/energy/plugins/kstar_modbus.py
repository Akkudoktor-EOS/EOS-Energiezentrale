"""KSTAR hybrid inverters (KSE, BluE-S, E8KT to E12KT) over Modbus TCP, through a gateway on their RS485 port.

Registers, models and states are from KSTAR's "Hybrid Inverter MODBUS RS485 Communication Protocol" V2.9.1. Their signs
follow the KSTAR profile of https://github.com/davidrapan/ha-solarman (MIT); the document does not mention them.

Control (off by default) leaves self-consumption to the inverter and only lowers the two power limits in its settings.
The inverter keeps them until they are changed, so the values it had before are remembered across a restart and written
back by the release.

There is no charging from the grid: with the remote control of the inverter a setpoint of 0 W has been seen to charge
with full power, and nothing would end that when Home Assistant fails. Its registers are never written.
"""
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
# Name of the model in ASCII (FC03, where the same numbers mean something else).
NAME = (3200, 8)
FORCED, REMOTE, REMOTE_ENABLED, PARALLEL = 3086, (3260, 15), 3270, 3274
# Not to be commanded: a fault, in the hands of a technician, an update, broken.
STARTING, IDLE, OFF_GRID, ON_GRID, NOT_READY = 0, (1, 5), 3, (2, 4, 6), (7, 8, 11, 12, 13)
CHARGING, DISCHARGING = 2, 3
SELF_USE = 0
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
SETTINGS = {MAX_CHARGE: 'max_charge_power', MAX_DISCHARGE: 'max_discharge_power'}
# The whole power: given back where the former limit is not known, or where the battery was found blocked.
FULL = 100

# Why a device is not controlled at all: for its model or battery, or for its part in a larger system.
UNSUITABLE = ('control_unsupported', 'remote_control_unsupported')
# Settings that only matter for control are read this often.
SETTINGS_MAX_AGE_S = 60
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# The device may show a former value for this long after a write.
SETTLE_S = 120
# A limit that is acknowledged but not shown is written again a few times, then only rarely.
REPEATS, LATE_S = 3, 6*3600
# Smaller changes of a limit are not worth a write (%).
STEP = 5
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


def signed(word):
    return word-(word>>15<<16)


class Sample(NamedTuple):
    """Measurements of one moment; battery power with charging positive, grid power with import positive."""
    taken: float
    #: The registers of MAIN by their number.
    data: dict
    soc: float | None
    watts: int | None
    values: dict

    @property
    def volts(self):
        return self.data[VOLTAGE]/100


class Sent(NamedTuple):
    """A limit as last acknowledged, when that was, and whether the device has shown it since."""
    word: int
    at: float
    seen: bool


class KstarConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        self.model=self.sample=self.settings=None
        # Forced operation, remote control and parallel operation as last told.
        self.controls=dict.fromkeys((FORCED,REMOTE_ENABLED,PARALLEL),0)
        # What the working state said last on the supply, and whether that was in the last answer.
        self.supply=None
        self.told=False

    @property
    def rated(self):
        return RATED_W.get(self.model)

    def identify(self):
        self.sample=self.settings=None
        data=self.block(MAIN,'identity')
        if data[MODEL]!=self.model: self.controls=dict.fromkeys(self.controls,0)
        self.model=data[MODEL]
        name=b''.join(word.to_bytes(2,'big') for word in self.holdings(*NAME,'identity')).strip(b'\0 ')
        # Other inverters of the maker may have something else in these places.
        known=self.model<MODEL_CODES and data[BATTERY_TYPE]<BATTERY_TYPES
        if not known or not name or not all(32<=char<127 for char in name):
            self.fail('identity',MODEL,'Expected a KSTAR hybrid inverter','device_identity')

    def block(self,registers,stage):
        """Registers by their number; zeros only are an empty answer and are asked for once more."""
        first,count=registers
        for _ in range(2):
            words=self.inputs(first,count,stage)
            if any(words): return dict(zip(range(first,first+count),words))
        raise DeviceReadError('Empty answer')

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.problems.clear()
        self.identity()
        data=self.block(MAIN,'telemetry')
        # The maker calls the data invalid in this state.
        if data[STATE]==STARTING: raise DeviceReadError('The inverter is starting')
        phases=self.block(PHASES,'telemetry')
        def total(addresses,convert=signed):
            return sum(convert(phases[address]) for address in addresses[:3 if self.model>=THREE_PHASE else 1])
        if data[STATE]==OFF_GRID: self.supply='backup'
        elif data[STATE] in ON_GRID: self.supply='grid'
        # Standby and charging from PV are no off-grid operation, which has a state of its own: a report "grid" goes on
        # to count. A fault, a test or a forced charge say nothing on the grid.
        self.told=data[STATE] in (*ON_GRID,OFF_GRID) or data[STATE] in IDLE and self.supply=='grid'
        soc=watts=None
        # Without a battery its voltage is 0.
        if data[VOLTAGE]:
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
        if self.grid:
            grid,house=-total(GRID),None
            if watts is not None:
                house=house_consumption(solar-watts,grid)
                if self._turned(solar-watts,grid,total(LOAD,int)):
                    grid=house=None
                    self.problem('grid',GRID[0],reason='sign_conflict',max_age=45)
            values.update(grid=grid,house_total=house)
            if house is None:
                self.problem('house_total',LOAD[0],reason='not_reported' if None in (watts,grid) else 'out_of_range')
        self.sample=Sample(monotonic(),data,soc,watts,values)
        return self.sample

    @staticmethod
    def _turned(source,grid,load):
        """True when the house the inverter reports only fits a grid power of the other sign, e.g. a turned meter."""
        return abs(grid)>=SIGN_W and abs(source+grid-load)>abs(source-grid-load)+abs(grid)

    def recent(self):
        """The measurements of this cycle, or new ones."""
        if self.sample is None or monotonic()-self.sample.taken>SAMPLE_MAX_AGE_S: self.read()
        return self.sample

    def _controls(self):
        """Forced operation, remote control and parallel operation; 0 where the device does not have the setting."""
        if self.settings is None or monotonic()-self.settings>=SETTINGS_MAX_AGE_S:
            forced=self.optional(self.inputs,FORCED,1,'operating_mode')
            # 0 may also be an empty answer.
            if forced is not None and not any(forced): forced=self.inputs(FORCED,1,'operating_mode')
            remote=self.optional(self.inputs,*REMOTE,'operating_mode')
            # The highest state of charge for a charge from the grid is among them, and not below 20 %.
            if remote is not None and not any(remote): raise DeviceReadError('Empty answer')
            # What was told stays, also when the device does not answer for it any more.
            if forced is not None: self.controls[FORCED]=forced[0]
            if remote is not None:
                self.controls.update({address:remote[address-REMOTE[0]] for address in (REMOTE_ENABLED,PARALLEL)})
            self.settings=monotonic()
        return self.controls

    def check_device(self):
        """Refuse to write where nothing is known about it: another model or battery, or a parallel system."""
        if self.rated is None or self.recent().data[BATTERY_TYPE]!=LITHIUM:
            self.fail('remote_control',MODEL,'This model can only be read',UNSUITABLE[0])
        if self._controls()[PARALLEL]:
            self.fail('remote_control',PARALLEL,'A parallel system cannot be controlled',UNSUITABLE[1])

    def check_controllable(self):
        """Refuse to command an inverter that does not regulate on its own."""
        self.check_device()
        controls=self._controls()
        for address in (FORCED,REMOTE_ENABLED):
            if controls[address]:
                self.fail('operating_mode',address,'Another control commands the battery','forcible_foreign')
        if self.recent().data[MODE]!=SELF_USE:
            self.fail('operating_mode',MODE,'The inverter does not regulate self-consumption','storage_mode')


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
        self.client.on_write=lambda address,words: self.written(SETTINGS[address],f'{words[0]} %')
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.created_at=monotonic()
        # Limits (register -> Sent) this plugin has written, or as read before the first command; refused raises.
        self.sent={}
        self.refusals={}
        # Every limit this plugin has written since the mark, or that may be one from before a restart; how often limits
        # were written again because the device does not show them; limits that something else has changed, until the
        # release is complete.
        self.ours={address:set() for address in LIMITS}
        self.repeats=0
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
        self._confirm(sample,now)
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
            power=None
            if rated is not None:
                # What the battery allows at the moment falls when it is cold, full or empty, but not always for both
                # directions alike: the larger one is closest to its rating. Little power is left to the user to enter.
                power=floor(min(rated,sample.volts*max(sample.data[CHARGE_AMPS],sample.data[DISCHARGE_AMPS])))
                if power<rated*LIKELY_SHARE: power=None
            # Only a clear power has been compared with the house load the inverter reports: less is not claimed.
            meter=abs(sample.values.get('grid') or 0)>=SIGN_W and sample.values['house_total'] is not None
            return BatteryNameplate(None,power,power,hybrid=True,grid_meter=True if meter else None)
        finally: self.client.close()

    def _own(self):
        """The limits of the device without this plugin (register -> %)."""
        if self.limits_held is False:
            own={address:self.connection.recent().data[address] for address in LIMITS}
            self.sent={address:Sent(word,-inf,True) for address,word in own.items()}
        else: own={address:self.held_settings.get(SETTINGS[address]) for address in LIMITS}
        return {address:word if word and word<=FULL else FULL for address,word in own.items()}

    def _maximum(self,own):
        """Largest charging and discharging power at present (W)."""
        sample,rated=self.connection.recent(),self.connection.rated
        if not sample.volts: raise DeviceReadError('The battery reports no voltage')
        return tuple(floor(min(rated,rated*own[address]/100,sample.volts*sample.data[amps] or rated))
                     for address,amps in zip(LIMITS,(CHARGE_AMPS,DISCHARGE_AMPS)))

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """What the inverter, the battery and the own limits allow; None for a model that is only read."""
        self.connection.identity()
        return None if self.connection.rated is None else self._maximum(self._own())

    def _watch(self,sample):
        """Note since when the battery power is beyond a limit of this plugin."""
        # Without a reading what was noted before stays.
        if sample.watts is None: return
        excess=False
        if self.limits_held:
            charge,discharge=(self._in_effect(address)+EFFECT_MARGIN_W for address in LIMITS)
            refills=(sample.soc or 0)<=100-sample.data[DEPTH]+RESERVE_SOC
            excess=sample.watts<-discharge or sample.watts>charge and not refills
        if not excess: self.excess_at,self.repeated=None,False
        elif self.excess_at is None: self.excess_at=monotonic()

    def _in_effect(self,address):
        """The limit of this plugin in W; without one the inverter's own regulation is not judged."""
        last=self.sent.get(address)
        if last is None or last.word==self.held_settings.get(SETTINGS[address]): return inf
        return last.word*self.connection.rated/100

    def _beyond(self,seconds):
        """True when the battery power has been beyond a limit for this long."""
        return self.excess_at is not None and monotonic()-self.excess_at>=seconds

    # Limits: ``sent`` is what is wanted, since when, and whether the device has shown it; every command, repetition and
    # release goes through ``check_device``, ``_replaced`` and ``_put``.

    def _replaced(self,address):
        """True when the device shows a limit that is neither from this plugin nor from before it."""
        sample=self.connection.recent()
        word,read_at=sample.data[address],sample.taken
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
        if before is None: self.ours[address].update((0,self.connection.recent().data[address]))
        self.sent.pop(address,None)
        known=word in self.ours[address]
        self.ours[address].add(word)
        try: self.connection.send(address,word,SETTINGS[address])
        except ModbusError as error:
            if refused(error):
                if not known: self.ours[address].remove(word)
                if before is not None: self.sent[address]=before
            raise
        self.sent[address]=Sent(word,monotonic(),False)

    def _confirm(self,sample,now):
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
            # With control on, the next command reports it.
            if self.returned and at_once: self._note(True,now)
            return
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
        sample=self.connection.recent()
        word,read_at=sample.data[address],sample.taken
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
        self.hold_limits(True,{**self.held_settings,SETTINGS[address]:self.connection.recent().data[address]})

    def _refuse_foreign(self):
        """The control of the battery ends; what has been noticed is kept until the release is complete."""
        address=min(self.foreign)
        self.connection.fail(SETTINGS[address],address,'Another control has changed the limit','forcible_foreign')

    def _note(self,failing,now):
        """One notice while a limit stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The inverter goes on showing a former limit',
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
        """The lowest limit that does not slow the battery down at present (%)."""
        return ceil(self._maximum(own)[LIMITS.index(address)]*100/self.connection.rated)

    def _slows(self,own,address):
        last=self.sent.get(address)
        return last is None or last.word<min(own[address],self._enough(own,address))

    def _limit(self,own,wanted,repeat):
        """Set the limits (register -> %) that differ from those in effect."""
        for address,word in wanted.items():
            last=self.sent.get(address)
            if last is not None and last.word==word:
                # A battery found blocked is not left like that by the release.
                if word!=own[address] and self.limits_held is False: self._hold(own)
                if not repeat or word==own[address]: continue
                del self.sent[address]
            self._hold(own)
            if self._replaced(address):
                self._changed(address)
                self._refuse_foreign()
            before=self.connection.recent().data[address] if last is None else last.word
            # A refused raise leaves the lower limit in effect and is tried again; a refused reduction is a failure.
            if word==own[address] or word>before: self._raise_limit(own,address,word)
            else:
                self._put(address,word)
                self.refusals.pop(address,None)

    def _word(self,address,own,watts,most):
        """The limit for ``watts``, in % of the rated power; ``most``: what can flow at present anyway."""
        last=self.sent.get(address)
        before=None if last is None else last.word
        if watts>=most*FULL_SHARES[before!=own[address]]: return own[address]
        word=min(own[address],floor(watts*100/self.connection.rated))
        return before if before and word and abs(word-before)<STEP else word

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not supported')
        connection=self.connection
        connection.identity()
        connection.check_controllable()
        sample=connection.recent()
        if sample.soc is None or sample.watts is None or sample.data[STATE] in NOT_READY:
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
            connection.fail('power_limits',POWER,'The battery power stays beyond the limits','readback_mismatch')

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.returned: return
        self.connection.identity()
        if self.limits_held is None:
            # The remembered marks cannot be read: the limits may be the user's own, and are not touched.
            self.connection.fail('power_limits',MAX_CHARGE,'Unknown whether limits are still set',
                                 'power_limits_invalid')
        # The limits come with the measurements: those of this moment show whether something else has set one.
        self.connection.sample=None
        self.connection.check_device()
        refusals=[]
        for address in LIMITS:
            # Where the device shows no limit just now, a battery left blocked would be worse.
            try:
                if address not in self.foreign and self._replaced(address): self._changed(address)
            except DeviceReadError: pass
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
        self.returned=True


PLUGINS = (KstarModbus,)
