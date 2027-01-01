"""VARTA home storages (element, element backup, pulse, pulse neo, one) over Modbus TCP.

Measurements, units and signs are those of VARTA's register table 13.6. The table does not contain the two limits
this plugin controls with: 1074 (discharging) and 1075 (charging). They are known from an excerpt of a VARTA sheet
that an owner published, from evcc (MIT), andreasreinhardt81/varta_modbus (Apache-2.0) and
BennyPirates/ha-varta-pulse (MIT). VARTA may change them without notice.

Control (off by default) works with element, element backup and pulse neo. The storage keeps regulating
self-consumption by itself, within the limits; nothing makes it charge from the grid. A write starts a countdown
of 120 s (1073). When it ends, the storage drops the limits on its own, also when Home Assistant fails.

The storage acknowledges a write before it has carried it out, so only what it shows afterwards counts: more is
allowed in one direction only when it shows the lower limit of the other one, support for a vehicle is confirmed
only when it shows the higher one, and a release is complete only when it shows that the limits are gone.

VARTA allows one request per second, owners report trouble below 1.5 s. So there is one request per cycle, plus one
when a limit is due for renewal and at most two when both change; at times up to three more check the countdown.
"""
from datetime import timedelta
from math import inf
from time import monotonic
from typing import NamedTuple

from ._transport.falling import Falling
from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, ModbusReadError, connection_fields, refused
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, WriteDurability,
    bounded, parameters, plugin_operation, report_plugin_read,
)

PAUSE_S = 1.5
# Firmware as text and version of the register table; every home storage has both.
FIRMWARE, FIRMWARE_COUNT = 1000, 17
TABLE, TABLE_VERSION = 1051, 13
# State, battery power (charging positive), state of charge, capacity in 10 Wh, countdown, limits, grid power
# (export positive).
STATE, POWER, SOC, CAPACITY, COUNTDOWN, DISCHARGE, CHARGE, GRID = 1065, 1066, 1068, 1071, 1073, 1074, 1075, 1078
# Registers read at once from the state on: up to the grid power, up to the limits, what the table contains.
COUNTS = (14, 11, 7)
# A pulse neo has an exponent (base ten) for some values, a pulse only the power available at present.
EXPONENT, AVAILABLE = 1000, 1083
SETTINGS = {DISCHARGE:'max_discharge_power',CHARGE:'max_charge_power'}
# No state is named after operation with the grid: ready, charging, discharging and standby only tell that
# islanding is over.
NOT_READY, ISLANDING, RUNNING = (0, 5, 6, 7), 7, (1, 2, 3, 4)
# The largest home storage has less than 20 kWh; storages for businesses, with other limits, begin above.
HOME_WH = 30000

# Smaller limits than this are ignored by the storage, except 0.
LEAST_W = 500
# Smaller changes of a limit wait for its next renewal.
STEP_W = 100
# In a group of storages the share of a surplus gets this much more room, at least in W and as a share of it.
ROOM_W, ROOM_SHARE = 200, .2
EXPIRY_S, RENEW_S = 120, 40
# A countdown that is shown below this is renewed early, but not again right after a write.
SHORT_S, SHORT_PAUSE_S = 60, 15
# A storage may show its values late by this time. So a limit it does not show after it has no effect; one that is
# written again earlier only costs a request.
CONFIRM_S = 65
# So long after a write its countdown may still be shown.
SETTLE_S = 190
# Only a countdown that has been seen to fall proves that the storage would drop the limits. Each write starts it
# anew, so commands at regular intervals may always find the same value: after PROOF_S they look again themselves,
# at first once, then up to MORE_LOOKS times. Without a proof for TIMER_S and as many commands control ends.
PROOF_S, TIMER_S, MORE_LOOKS = 75, 150, 3
# Looks with a limit of somebody else, in this time.
FOREIGN_LOOKS, FOREIGN_S = 3, 300
# Values that make no sense and refused limits are not acted on; after this long they end control.
DOUBT_S = 20
# A limit that is lifted is lifted again when the storage goes on showing it, so many times every CONFIRM_S. Then
# there is a notice, and a pause in which it can expire.
REPEATS = 3
# A battery power beyond a limit for this long means that the limit has no effect.
EFFECT_S, EFFECT_MARGIN_W = 120, 300
# A command uses the measurements of the same cycle.
FRESH_S = 3


def signed(word):
    return word-65536 if word>32767 else word


class Look(NamedTuple):
    """One answer of the storage: battery charging and grid import positive, limits in W."""
    at: float
    state: int
    power: float | None
    soc: float | None
    capacity: float
    countdown: int | None
    limits: dict
    grid: float | None


class VartaConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        self.version=self.model=self.look=None
        self.exponents={}
        self.layout=0
        # True for the capacity of a home storage, None as long as it has not told any.
        self.home=None

    def identify(self):
        self.version=self.model=self.look=self.home=None
        self.exponents={}
        self.layout=0
        # None for a VARTA link, which joins several storages, or another device.
        words=self.optional(self.holdings,FIRMWARE,FIRMWARE_COUNT,'identity')
        if words is not None and not any(words): self.unread('identity',FIRMWARE,FIRMWARE_COUNT)
        firmware=b''.join(word.to_bytes(2) for word in words or ()).replace(b'\0',b'').decode('latin-1').strip()
        if not (firmware.isascii() and firmware.isprintable() and any(char.isdigit() for char in firmware)):
            self.fail('identity',FIRMWARE,'Expected a VARTA home storage','device_identity',FIRMWARE_COUNT)
        self.version=self.holdings(TABLE,1,'table_version')[0]
        if not self.version: self.unread('table_version',TABLE)
        exponent=self.optional(self.holdings,POWER+EXPONENT,1,'model')
        if exponent is None:
            self.model='element' if self.optional(self.holdings,AVAILABLE,1,'model') is None else 'pulse'
            return
        self.exponents={POWER:signed(exponent[0])}
        for register in (CAPACITY,GRID)[:1+self.grid]:
            self.exponents[register]=signed(self.holdings(register+EXPONENT,1,'exponent')[0])
        if any(abs(exponent)>6 for exponent in self.exponents.values()):
            self.fail('identity',POWER+EXPONENT,'Expected a VARTA home storage','device_identity')
        self.model='pulse neo'

    def missing(self,stage,address,message):
        """Fail because of a value that may come back: control tries again, then pauses, as without any answer."""
        self.fail(stage,address,message,'invalid_response',error=ModbusReadError)

    def _scaled(self,register,data):
        value=signed(data[register])
        return None if value==-32768 else value*10**self.exponents.get(register,0)

    def telemetry(self):
        """Everything of one cycle, in one request where the storage allows it."""
        for layout in range(self.layout,len(COUNTS)):
            try: words=self.holdings(STATE,COUNTS[layout],'telemetry')
            except ModbusError as error:
                if error.exception_code!=ILLEGAL_ADDRESS or layout==len(COUNTS)-1: raise
                continue
            self.layout=layout
            break
        self.diagnostics['failure']=None
        if not any(words): self.unread('telemetry',STATE,len(words))
        data=dict(enumerate(words,STATE))
        if COUNTDOWN not in data:
            limits=self.optional(self.holdings,COUNTDOWN,3,'power_limits')
            if limits and any(limits): data.update(enumerate(limits,COUNTDOWN))
        if self.grid and GRID not in data: data[GRID]=self.holdings(GRID,1,'grid')[0]
        capacity=data[CAPACITY]*10*10**self.exponents.get(CAPACITY,0)
        # While it starts a storage may tell none.
        if capacity: self.home=capacity<=HOME_WH
        if self.home is False:
            # A flex storage has the same registers, but other limits.
            self.fail('capacity',CAPACITY,'Expected a VARTA home storage','device_identity')
        grid=self._scaled(GRID,data) if self.grid else None
        # Values that make no sense are no limits, not even of somebody else.
        known=COUNTDOWN in data and data[COUNTDOWN]<=EXPIRY_S and signed(data[DISCHARGE])<=0
        self.look=Look(monotonic(),data[STATE],bounded(self._scaled(POWER,data),-HOME_WH,HOME_WH),
                       bounded(data[SOC],0,100),capacity,data[COUNTDOWN] if known else None,
                       {DISCHARGE:-signed(data[DISCHARGE]),CHARGE:data[CHARGE]} if known else {},
                       None if grid is None else -grid)
        return self.look


class VartaModbus(BatteryDriver):
    info=PluginInfo('varta_modbus','VARTA element, pulse / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_charge_power','Highest charging power of the battery (W)','number',required=False),
        PluginField('battery_discharge_power','Highest discharging power of the battery (W)','number',required=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # A command names the power a vehicle needs from the battery.
    uses_dispatch_context=True
    # VARTA does not say how the limits are stored; they expire and have to be renewed.
    write_durability=WriteDurability(renewed=dict.fromkeys(SETTINGS.values(),RENEW_S))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=VartaConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        self.measurement_keys=BatteryDriver.measurement_keys+(('grid',) if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        # The storage does not tell them: only the user knows from which power on there is nothing to limit.
        self.highest={}
        for register,key in ((DISCHARGE,'battery_discharge_power'),(CHARGE,'battery_charge_power')):
            if not self.enabled: continue
            if bounded(values[key],LEAST_W,32767) is None:
                raise PluginParameterError('The highest powers of the battery are required',key)
            self.highest[register]=int(values[key])
        # What is known about the limits, for every way that changes them. Those that may be in effect (register -> W;
        # None: unknown, inf: lifted, but not yet gone), and when each was sent last.
        self.sent,self.sent_at={},{}
        # Values of this plugin (register -> {W, inf for none: until when it was in effect, inf: still}).
        self.past={}
        # The storage's own values; as long as they are unknown, those it showed first.
        self.idle,self.first={},{}
        # When it last showed that the limits have ended, or may have.
        self.open_at=-inf
        # When limits that were lifted were last lifted again, and how often.
        self.tried_at,self.repeats=-inf,0
        # From a release until the next command.
        self.releasing=False
        # The storage does not tell what it does: it may only be stopped.
        self.unclear=False
        # It has shown its limits before; it belongs to a group, which asks for the highest powers before it shares.
        self.limited=self.shared=False
        self.answered=False
        self.started_at=None
        # When the storage may have taken the last value of all, and when its countdown was last seen to fall (at
        # first: when the limits began); the countdown shown last, and the commands that looked again since.
        self.wrote_at=self.fell_at=-inf
        self.shown=self.looks=0
        self.shown_at=-inf
        # 'grid' or 'backup' as told last, None as long as the storage has told neither.
        self.supply=None
        # Times of looks with a limit of somebody else. They count for longer than a release takes.
        self.foreign=[]
        # Since when something has been seen without a break (kind -> time).
        self.since={}
        self.falling=Falling()

    def _written_register(self,address,words):
        self.written(SETTINGS[address],abs(signed(register_value(words))) if address==DISCHARGE else words[0])

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return False

    def power_limits(self,states):
        self.shared=True
        return (self.highest[CHARGE],self.highest[DISCHARGE]) if self.enabled else None

    def close(self):
        self.client.close()

    def _look(self):
        """The measurements of this cycle, asked for only once; again after a write, of which they show nothing."""
        connection=self.connection
        self._answered(connection.identity)
        look=connection.look
        old=look is None or monotonic()-look.at>FRESH_S or look.at<=max(self.sent_at.values(),default=-inf)
        return self._ask() if old else look

    def _ask(self):
        look=self._answered(self.connection.telemetry)
        self.answered=True
        self._watch(look)
        return look

    def _answered(self,ask):
        """A storage that has answered before and refuses a question now may answer again."""
        try: return ask()
        except ModbusError as error:
            if not self.answered or not refused(error): raise
            raise ModbusReadError(str(error),reason='invalid_response') from error

    def _read(self,states,now):
        connection=self.connection
        connection.diagnostics['failure']=None
        connection.problems.clear()
        look=self._look()
        if look.soc is None: connection.problem('battery_soc',SOC)
        if look.power is None:
            for key in ('battery_charge','battery_discharge'): connection.problem(key,POWER)
        measurements={}
        taken=now-timedelta(seconds=monotonic()-look.at)
        if connection.grid:
            measurements['grid']=Measurement(look.grid,None if look.grid is None else taken)
            if look.grid is None: connection.problem('grid',GRID)
        stamp=None if look.power is None else taken
        if look.state==ISLANDING: self.supply='backup'
        # What was told last goes on to count: a status that disappears would pause the control.
        elif look.state in RUNNING and self.supply: self.supply='grid'
        supply=PowerSupplyReading(self.supply,taken) if self.supply else None
        # That is no state at all: nothing tells any more that the grid is there.
        if self.supply=='grid' and look.state not in RUNNING+NOT_READY: supply=PowerSupplyReading('unknown',None)
        self._confirm(look,now)
        return BatteryReading(
            look.soc,None if look.power is None else max(0,look.power),
            None if look.power is None else max(0,-look.power),None if look.soc is None else taken,stamp,stamp,
            measurements,power_supply=supply)

    def nameplate(self):
        """Installed capacity and whether the storage measures the grid; the PV has an inverter of its own."""
        connection=self.connection
        try:
            connection.identity()
            look=connection.telemetry()
            # The limits in the device are settings, not its rated powers: only the user knows those.
            return BatteryNameplate(round(look.capacity) or None,hybrid=False,grid_meter=True if look.grid else None)
        finally: self.client.close()

    def _lasts(self,kind,seen,now):
        """Seconds since when something has been seen without a break."""
        if not seen:
            self.since.pop(kind,None)
            return 0
        return now-self.since.setdefault(kind,now)

    def _expect(self,register,watts):
        """From now on the storage shows ``watts``, inf for no limit; late, also what was before."""
        now,past=monotonic(),self.past.get(register,{inf:inf})
        self.past[register]={**{value:min(until,now) for value,until in past.items()},watts:inf}

    def _free(self,register,watts):
        """True when a value shown limits nothing: the highest power, or the storage's own value."""
        own=self.idle.get(register,self.first.get(register))
        return watts>=self.highest.get(register,inf) or watts>0 and watts==own

    def _kept(self,register,watts):
        """True when a value shown is a limit of this plugin, maybe one that was replaced or lifted."""
        return watts in self.past.get(register,())

    def _foreign(self,register,watts,now):
        """True when a value shown cannot come from this plugin and limits something."""
        if now-self.started_at<SETTLE_S: return False
        past=self.past.get(register,{inf:inf})
        until=max(past.get(watts,-inf),past.get(inf,-inf),self.open_at) if self._free(register,watts) else (
            past.get(watts,-inf))
        return until+SETTLE_S<now and not (self.sent.get(register)==inf and watts in past)

    def _watch(self,look):
        """Learn from each answer: the own limits that are gone, limits of somebody else, a countdown that runs, and
        a battery that does not keep to the limits."""
        now=look.at
        if self.started_at is None: self.started_at=now
        # Without a mark a value that counts down may be a limit of whoever set it.
        if not self.first and (look.countdown==0 or self.limits_held is not False): self.first=look.limits
        if self.limits_held is not False and not self.sent:
            # From before a restart anything may be in effect, also because of a write just now.
            self.sent=dict.fromkeys(SETTINGS)
            self.wrote_at=self.fell_at=now
            settings=self.held_settings
            self.idle={register:settings[key] for register,key in SETTINGS.items() if key in settings}
        # Since the last look the countdown may have reached 0, and begun again.
        if self.shown<=now-self.shown_at: self.open_at=now
        # A limit of this plugin is not the storage's own value: it is only shown for longer.
        if look.countdown==0 and not any(self._kept(register,watts) for register,watts in look.limits.items()):
            self.idle=look.limits
        for register,watts in look.limits.items():
            if self.sent.get(register,0) is None and not self._free(register,watts):
                self.past.setdefault(register,{inf:inf})[watts]=inf
        for register in list(self.sent):
            if self._ended(register,look): self._forget(register)
        if not self.sent and self.limits_held is not False: self.hold_limits(False)
        if look.countdown is not None:
            if look.countdown<self.shown: self.fell_at,self.looks=now,0
            self.shown,self.shown_at=look.countdown,now
        # A countdown needs a write: without one of ours, or with a value that is not ours, somebody else controls.
        self.foreign=[at for at in self.foreign if now-at<FOREIGN_S]
        if look.countdown and (
                not self.sent and now-max(self.started_at,self.wrote_at)>=SETTLE_S
                or any(self._foreign(register,watts,now) for register,watts in look.limits.items())):
            self.foreign.append(now)
        # Without a battery power there is nothing to judge; what was seen before still counts.
        if look.power is None: return
        charge,discharge=(self._allowed(register,now) for register in (CHARGE,DISCHARGE))
        beyond=not -discharge-EFFECT_MARGIN_W<=look.power<=charge+EFFECT_MARGIN_W
        if beyond and 'beyond' not in self.since: self.falling.start(look.power)
        self._lasts('beyond',beyond,now)
        # Some storages take minutes to come down.
        if beyond and self.falling.goes_on(look.power): self.since['beyond']=now

    def _ended(self,register,look):
        """True when a limit is certainly not in effect any more: a late storage shows that too, or its time is over."""
        watts=look.limits.get(register)
        if watts is not None and self._free(register,watts) and register in self.sent_at:
            # Late, it may also be what was there before the limit.
            return look.at-self.sent_at[register]>=CONFIRM_S
        # Not sent since a restart, not shown at all, or a limit that somebody else has set instead.
        return look.at-self.wrote_at>=EXPIRY_S and not self._kept(register,watts)

    def _allowed(self,register,now):
        """The highest limit a storage that shows its values late may still go by, inf for none."""
        return max(watts for watts,until in self.past.get(register,{inf:inf}).items() if until+CONFIRM_S>=now)

    def _forget(self,register):
        del self.sent[register]
        self._expect(register,inf)

    def _confirm(self,look,now):
        """Lift again what the storage goes on showing although it was lifted."""
        # Without an answer to an attempt it is unknown again.
        lifted=(inf,None) if self.releasing else (inf,)
        kept=[register for register,watts in look.limits.items()
              if self.sent.get(register,0) in lifted and self._kept(register,watts)]
        if not kept:
            if self.repeats: self._note(False,now)
            self.repeats=0
            return
        pause=CONFIRM_S if self.repeats<REPEATS else SETTLE_S
        if look.at-max(self.tried_at,*(self.sent_at[register] for register in kept))<pause: return
        self.tried_at,self.repeats=look.at,self.repeats+1
        self._note(self.repeats>REPEATS,now)
        # The measurements are complete; what fails here is tried again, and noted if that goes on.
        try:
            self._ready(look.at,release=True)
            self._lift(kept,look)
        except OSError: self.connection.diagnostics['failure']=None

    def _note(self,failing,now):
        """One notice while the storage keeps limits that were lifted; it goes when they are gone."""
        error=HardwareAPIError('The storage keeps limits that were lifted',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _ready(self,now,release=False):
        """The storage as it may be commanded; otherwise nothing is sent. By the same checks for a command and for the
        release; that needs no more, so it also works with a fault or without the grid."""
        connection=self.connection
        look=self._look()
        if connection.version!=TABLE_VERSION or connection.model=='pulse':
            connection.fail('model',TABLE,'This model can only be read','control_unsupported')
        if look.state in NOT_READY and not release:
            connection.fail('storage_state',STATE,'The storage is not ready','storage_not_ready')
        if self._lasts('unknown',connection.home is None and not self.limited,now)>=DOUBT_S:
            connection.fail('capacity',CAPACITY,'The storage does not tell its capacity','telemetry_missing')
        if connection.home is None: connection.missing('capacity',CAPACITY,'The storage does not tell its capacity')
        if len(self.foreign)>=FOREIGN_LOOKS and not release:
            connection.fail('power_limits',DISCHARGE,'Somebody else limits the battery','forcible_foreign',2)
        doubt=look.countdown is None
        if self._lasts('doubt',doubt and not self.limited,now)>=DOUBT_S:
            connection.fail('power_limits',COUNTDOWN,'The storage does not show its limits','limits_unsupported',3)
        if doubt:
            # Asked for the whole block again.
            connection.layout=0
            connection.absent.discard(COUNTDOWN)
            connection.missing('power_limits',COUNTDOWN,'The storage does not show its limits')
        self.limited=True
        self.unclear=not release and (look.state not in RUNNING or look.power is None)
        if release: return look
        if self.sent and now-self.fell_at>=TIMER_S and self.looks>=MORE_LOOKS:
            connection.fail('countdown',COUNTDOWN,'The countdown of the limits does not run','limits_unsupported')
        if self._lasts('beyond','beyond' in self.since,now)>=EFFECT_S:
            connection.fail('power_limits',POWER,'The battery power stays beyond the limits','battery_not_following')
        return look

    def _send(self,register,watts):
        """Write a limit, inf for none: the highest power, once. Without renewal the storage returns to its own value.

        From here on it may be in effect, even if the answer gets lost.
        """
        now=monotonic()
        if watts and self.unclear: self.connection.missing('storage_state',STATE,'The storage does not tell its state')
        first=self.limits_held is False
        if self.limits_held is not True:
            self.hold_limits(True,{SETTINGS[key]:value for key,value in self.idle.items()})
        known=(self.sent,self.past)
        before=[dict(values) for values in known]
        self.sent[register]=None
        self._expect(register,watts)
        value=self.highest[register] if watts==inf else watts
        try: self.connection.send(register,-value%65536 if register==DISCHARGE else value,SETTINGS[register])
        except OSError as error:
            if isinstance(error,ModbusError) and refused(error):
                # Nothing has changed in the device, and no write has renewed what was there.
                self.sent,self.past=before
                if first: self.hold_limits(False)
            else: self.sent_at[register]=self.wrote_at=monotonic()
            raise
        self.sent[register]=watts
        self.sent_at[register]=self.wrote_at=monotonic()

    def _try(self,register,watts):
        """Send a limit; the refusal of a storage that keeps the one before, None when it took it."""
        try: self._send(register,watts)
        except ModbusError as error:
            if not refused(error): raise
            self.connection.diagnostics['failure']=None
            return error
        return None

    def _shown(self,register,look):
        """True when the storage shows the limit sent last, or its own lower one."""
        sent=self.sent[register]
        return sent is not None and look.at>self.sent_at[register] and look.limits[register]<=sent

    def _limit(self,wanted,look):
        """Set the limits (register -> W, inf for none): the lower ones first, higher ones once those are shown."""
        now=monotonic()
        if not self.sent:
            self.fell_at,self.looks=now,0
            # Limits nobody remembers, e.g. after a new address, may be from this plugin. A write would renew them, so
            # they have to end first.
            if look.countdown and any(watts!=inf for watts in wanted.values()) and not all(
                    self._free(register,watts) for register,watts in look.limits.items()):
                self.connection.fail('power_limits',COUNTDOWN,'Limits of unknown origin have not ended yet',
                                     'storage_not_ready',3)
        lower,higher,renewals=[],[],[]
        for register,watts in wanted.items():
            last=self.sent.get(register,inf)
            if last is None: (lower if watts<=look.limits[register] else higher).append(register)
            elif watts==last==inf: continue
            elif watts>=last+STEP_W: higher.append(register)
            elif (watts<=last-STEP_W
                  or look.limits[register]>last and now-self.sent_at[register]>=SHORT_PAUSE_S): lower.append(register)
            else: renewals.append(register)
        # Stops come first: they are also sent when nothing else may be. One that is refused does not hold up the other.
        refusals=[(register,self._try(register,wanted[register])) for register in sorted(lower,key=wanted.get)]
        written=bool(lower)
        for register in sorted(renewals,key=lambda register: (wanted[register]>0,self.sent_at[register])):
            age=now-self.sent_at[register]
            # One per command is enough, unless it is late already.
            if age>=(SHORT_S if written else RENEW_S) or age>=SHORT_PAUSE_S and look.countdown<SHORT_S:
                refusals.append((register,self._try(register,wanted[register])))
                written=True
        shown=all(self._shown(register,look) for register in self.sent if register not in higher)
        for register in higher:
            if shown and not self._try(register,wanted[register]): continue
            # The lower one goes on meanwhile.
            last=self.sent.get(register)
            if last is not None and now-self.sent_at[register]>=RENEW_S:
                refusals.append((register,self._try(register,last)))
        # A full or empty battery may keep to a limit that the storage refuses.
        for register,refusal in refusals:
            power=inf if look.power is None else look.power if register==CHARGE else -look.power
            if refusal and power>wanted[register]+EFFECT_MARGIN_W: raise refusal

    def _check(self,look,required):
        """Fail when the storage does not show the limits that this and earlier commands rely on."""
        for register in SETTINGS:
            if self._lasts(register,look.limits[register]>self._allowed(register,look.at),look.at)>=DOUBT_S:
                self.connection.fail('power_limits',register,'The storage does not take a limit','readback_mismatch')
        if required and self.sent_at.get(DISCHARGE,-inf)>=look.at: look=self._ask()
        if look.limits.get(DISCHARGE,0)<required:
            self.connection.fail('power_limits',DISCHARGE,'The storage does not allow the discharging needed',
                                 'readback_mismatch')

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('A VARTA storage cannot charge from the grid')
        self.releasing=False
        now=monotonic()
        allowed={DISCHARGE:0 if command.mode=='block_discharge' else command.discharge_w,CHARGE:command.charge_w}
        if self.shared and command.net_demand_w is not None:
            allowed={register:self._share(register,watts,command.net_demand_w) for register,watts in allowed.items()}
        wanted={register:inf if watts>=self.highest[register] else int(watts) if watts>=LEAST_W else 0
                for register,watts in allowed.items()}
        try:
            look=self._ready(now)
            self._limit(wanted,look)
            if now-self.fell_at>=PROOF_S:
                self.looks+=1
                for _ in range(min(self.looks,MORE_LOOKS)): self._ask()
            self._check(look,command.required_discharge_w)
        except ModbusError as error:
            # Refused for the moment: asked and sent again with the next command.
            if not refused(error): raise
            if self._lasts('refused',True,now)>=DOUBT_S: raise
            raise DeviceReadError('The storage refuses a request for the moment') from error
        self.since.pop('refused',None)

    def _share(self,register,watts,need):
        """The limit for the share of a storage of a group, which follows the present need of the house.

        Without a limit where the share covers all that is needed. A share of a surplus, or of the support for a
        vehicle that does not charge yet, gets more room, so that it neither holds power back until the next command
        nor falls below what the storage takes. The room stays the same while the share changes a little.
        """
        if watts<=0: return 0
        if abs(need)<=watts+1 and (need>0)==(register==DISCHARGE): return inf
        if need>0: return watts
        room=max(ROOM_W,watts*ROOM_SHARE)
        before=self.sent.get(register) or 0
        return before if watts<=before<=max(LEAST_W,watts+2*room) else max(LEAST_W,watts+room)

    def _lift(self,registers,look):
        """Lift limits, each once; the mark stays until they are gone (``_ended``). Those of somebody else stay."""
        foreign=[register for register in registers if self._foreign(register,look.limits[register],look.at)]
        for register in registers:
            # Next to a limit of somebody else only once: each write would keep that one alive as well.
            if register not in foreign and not (foreign and self.sent.get(register)==inf): self._send(register,inf)
        if foreign:
            self.connection.fail('power_limits',foreign[0],'Somebody else limits the battery','forcible_foreign')

    @plugin_operation('release')
    def _release(self,states):
        """Allow the highest powers again instead of letting the limits expire."""
        # Lifted already: ``_confirm`` goes on until they are gone.
        if self.limits_held is False or self.releasing: return
        look=self._look()
        if self.limits_held is False: return
        # Control was switched off meanwhile: the storage drops the limits itself.
        if not self.enabled: raise DeviceReadError('The limits of the storage still count down')
        self._ready(look.at,release=True)
        self._lift([register for register,watts in self.sent.items()
                    if watts!=inf or self._kept(register,look.limits[register])],look)
        self.releasing=True
        # What was seen of these limits tells nothing about the next command.
        self.since.clear()


PLUGINS=(VartaModbus,)
