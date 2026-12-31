"""VARTA home storages (element, element backup, pulse, pulse neo, one) over Modbus TCP.

Measurements, units and signs are those of VARTA's register table 13.6. The table does not contain the two limits
this plugin controls with: 1074 (discharging) and 1075 (charging). They are known from an excerpt of a VARTA sheet
that an owner published, from evcc (MIT), andreasreinhardt81/varta_modbus (Apache-2.0) and
BennyPirates/ha-varta-pulse (MIT). VARTA may change them without notice.

Control (off by default) works with element, element backup and pulse neo. The storage keeps regulating
self-consumption by itself, within the limits; nothing makes it charge from the grid. A write starts a countdown
of 120 s (1073). When it ends, the storage drops the limits on its own, also when Home Assistant fails.

VARTA allows one request per second, owners report trouble below 1.5 s. So there is one request per cycle, plus one
when a limit is due for renewal and at most two when both change; at times up to three more check the countdown.
"""
from datetime import timedelta
from math import inf
from time import monotonic
from typing import NamedTuple

from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, bounded, parameters,
    plugin_operation,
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
EXPIRY_S, RENEW_S = 120, 40
# A countdown that is shown below this is renewed early, but not again right after a write.
SHORT_S, SHORT_PAUSE_S = 60, 15
# So long after a write its countdown may still be shown, by a storage that shows its values late.
SETTLE_S = 190
# Only a countdown that has been seen to fall proves that the storage would drop the limits. Each write starts it
# anew, so commands at regular intervals may always find the same value: after PROOF_S they look again themselves,
# at first once, then up to MORE_LOOKS times. Without a proof for TIMER_S and as many commands control ends.
PROOF_S, TIMER_S, MORE_LOOKS = 75, 150, 3
# Looks with a limit of somebody else, in this time.
FOREIGN_LOOKS, FOREIGN_S = 3, 300
# Values that make no sense and refused limits are not acted on; after this long they end control.
DOUBT_S = 20
# A limit that is lifted is lifted again when the storage still shows it after this time.
CONFIRM_S = 65
# Stands for all values that limit nothing: the storage's own ones and the highest power.
FREE = 'free'
# A battery power beyond a limit for this long means that the limit has no effect.
EFFECT_S, EFFECT_MARGIN_W = 180, 300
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

    def identify(self):
        self.version=self.model=self.look=None
        self.exponents={}
        self.layout=0
        try: words=self.holdings(FIRMWARE,FIRMWARE_COUNT,'identity')
        except ModbusError as error:
            if error.exception_code!=ILLEGAL_ADDRESS: raise
            # A VARTA link, which joins several storages, or another device.
            words=None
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
        if self.grid and GRID not in data: data[GRID]=self.holdings(GRID,1,'grid')[0]
        capacity=data[CAPACITY]*10*10**self.exponents.get(CAPACITY,0)
        if self.look is None and capacity>HOME_WH:
            # A flex storage has the same registers, but other limits.
            self.fail('capacity',CAPACITY,'Expected a VARTA home storage','device_identity')
        grid=self._scaled(GRID,data) if self.grid else None
        known=COUNTDOWN in data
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
        # Limits that may be in effect (register -> W; None: not confirmed), and when they were sent.
        self.sent,self.sent_at={},{}
        # What the storage may show because of this plugin (register -> {W or FREE: until when}), and its own values.
        self.ours,self.idle={},{}
        self.started_at=None
        # When the storage may have taken the last value of all, and when its countdown was last seen to fall (at
        # first: when the limits began); the countdown shown last, and the commands that looked again since.
        self.wrote_at=self.fell_at=-inf
        self.shown=self.looks=0
        # 'grid' or 'backup' as told last, None as long as the storage has told neither.
        self.supply=None
        # Times of looks with a limit of somebody else.
        self.foreign=[]
        # Since when something has been seen without a break (kind -> time).
        self.since={}

    def _written_register(self,address,words):
        self.written(SETTINGS[address],abs(signed(register_value(words))) if address==DISCHARGE else words[0])

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return False

    def power_limits(self,states):
        return (self.highest[CHARGE],self.highest[DISCHARGE]) if self.enabled else None

    def close(self):
        self.client.close()

    def _look(self):
        """The measurements of this cycle, asked for only once."""
        connection=self.connection
        connection.identity()
        look=connection.look
        if look is None or monotonic()-look.at>FRESH_S:
            look=connection.telemetry()
            self._watch(look)
        return look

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
        return BatteryReading(
            look.soc,None if look.power is None else max(0,look.power),
            None if look.power is None else max(0,-look.power),None if look.soc is None else taken,stamp,stamp,
            measurements,power_supply=PowerSupplyReading(self.supply,taken) if self.supply else None)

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
        """From now on the storage shows ``watts`` or, for None, that nothing is limited; late, also what was before."""
        values=self.ours.setdefault(register,{})
        key=FREE if watts is None else watts
        if values.get(key)==inf: return
        until=monotonic()+SETTLE_S
        self.ours[register]={**{value:min(last,until) for value,last in values.items()},FREE:until,key:inf}

    def _free(self,register,watts):
        """True when a value shown limits nothing, or when that is not known."""
        return watts>=self.highest.get(register,inf) or watts==self.idle.get(register,watts)

    def _ours(self,register,watts,now):
        """True when a value shown can come from this plugin or limits nothing."""
        values=self.ours.get(register,{FREE:inf})
        return values.get(watts,-inf)>=now or self._free(register,watts) and values.get(FREE,-inf)>=now

    def _kept(self,register,look,now):
        """True when the storage shows a limit of this plugin that was lifted, maybe only late."""
        watts=look.limits.get(register,inf)
        return (watts<self.highest.get(register,inf) and watts!=self.idle.get(register)
                and self.ours.get(register,{}).get(watts,-inf)>=now)

    def _running(self,now):
        """True while the countdown of the last write may still run."""
        return now-self.wrote_at<EXPIRY_S

    def _watch(self,look):
        """Note limits of somebody else, a countdown that runs, and a battery that does not keep to the limits."""
        now=look.at
        if self.started_at is None: self.started_at=now
        # A renewal of one limit may keep the value of the other in effect as well, also a highest power.
        if now-self.wrote_at>=SETTLE_S: self.ours.clear()
        if look.countdown==0:
            # A block, or a limit of this plugin, is not the storage's own value: it is only shown for longer.
            left=any(not watts or self._kept(register,look,now) for register,watts in look.limits.items())
            self.idle={} if left else look.limits
        if look.countdown is not None:
            if look.countdown<self.shown: self.fell_at,self.looks=now,0
            self.shown=look.countdown
        # A countdown needs a write: without one of ours, or with a value that is not ours, somebody else controls.
        self.foreign=[at for at in self.foreign if now-at<FOREIGN_S]
        if look.countdown and now-self.started_at>=SETTLE_S:
            if not self.ours or not all(self._ours(register,watts,now) for register,watts in look.limits.items()):
                self.foreign.append(now)
        charge,discharge=(self.sent.get(register) if self._running(now) else None for register in (CHARGE,DISCHARGE))
        power=look.power or 0
        self._lasts('beyond',charge is not None and power>charge+EFFECT_MARGIN_W
                    or discharge is not None and -power>discharge+EFFECT_MARGIN_W,now)

    def _ready(self,now):
        """The storage as it may be commanded; otherwise nothing is sent."""
        connection=self.connection
        look=self._look()
        if connection.version!=TABLE_VERSION or connection.model=='pulse':
            connection.fail('model',TABLE,'This model can only be read','control_unsupported')
        if look.state in NOT_READY:
            connection.fail('storage_state',STATE,'The storage is not ready','storage_not_ready')
        if len(self.foreign)>=FOREIGN_LOOKS:
            connection.fail('power_limits',DISCHARGE,'Somebody else limits the battery','forcible_foreign',2)
        doubt=look.countdown is None or look.countdown>EXPIRY_S or look.limits[DISCHARGE]<0
        if self._lasts('doubt',doubt,now)>=DOUBT_S:
            connection.fail('power_limits',COUNTDOWN,'The storage does not show its limits','limits_unsupported',3)
        if doubt:
            # Asked for the whole block again.
            connection.layout=0
            raise DeviceReadError('The storage does not show its limits')
        # Dropped by the storage meanwhile, e.g. after a pause of control.
        if self.sent and not look.countdown and not self._running(now):
            for register in list(self.sent): self._forget(register)
            self.hold_limits(False)
        if self.sent and now-self.fell_at>=TIMER_S and self.looks>=MORE_LOOKS:
            connection.fail('countdown',COUNTDOWN,'The countdown of the limits does not run','limits_unsupported')
        if self._lasts('beyond','beyond' in self.since,now)>=EFFECT_S:
            connection.fail('power_limits',POWER,'The battery power stays beyond the limits','battery_not_following')
        return look

    def _send(self,register,watts):
        held=self.limits_held
        if held is not True: self.hold_limits(True)
        before=self.sent.get(register,'none')
        # Without an answer the value may be in effect or not.
        self.sent[register]=None
        expected=self.ours.get(register,{})
        self._expect(register,watts)
        try: self.connection.send(register,-watts%65536 if register==DISCHARGE else watts,SETTINGS[register])
        except ModbusError as error:
            if refused(error):
                # Nothing has changed in the device.
                self.ours[register]=expected
                if before=='none': self.sent.pop(register)
                else: self.sent[register]=before
                if held is False: self.hold_limits(False)
            else: self.wrote_at=monotonic()
            raise
        self.sent[register]=watts
        self.sent_at[register]=self.wrote_at=monotonic()

    def _raise(self,register,watts):
        """Send a higher limit; a storage that refuses it keeps the lower one for the moment. True when it took it."""
        try: self._send(register,watts)
        except ModbusError as error:
            if not refused(error): raise
            self.connection.diagnostics['failure']=None
            return False
        return True

    def _lift(self,register):
        """Allow the highest power once; without renewal the storage returns to its own value."""
        if self._raise(register,self.highest[register]): self._forget(register)

    def _forget(self,register):
        self.sent.pop(register)
        self._expect(register,None)

    def _adopt(self):
        """Before a restart there may have been limits; each write could keep them alive."""
        if self.limits_held is not False and not self.sent:
            self.sent=dict.fromkeys(SETTINGS)
            self.wrote_at=monotonic()

    def _limit(self,wanted,look):
        """Set the limits (register -> W, None for none), the lower ones first."""
        now=monotonic()
        if not self.sent and not self._running(now): self.fell_at,self.looks=now,0
        self._adopt()
        higher,renewals,written=[],[],False
        for register,watts in wanted.items():
            last=self.sent.get(register)
            if watts is None:
                # The renewals of the other limit would keep it in effect.
                if register in self.sent or (self.sent and now-self.sent_at.get(register,now)>=CONFIRM_S
                                             and self._kept(register,look,now)): higher.append(register)
            elif last is None or watts<=last-STEP_W:
                self._send(register,watts)
                written=True
            elif watts>=last+STEP_W: higher.append(register)
            else: renewals.append(register)
        for register in sorted(renewals,key=self.sent_at.get):
            age=now-self.sent_at[register]
            # One per command is enough, unless it is late already.
            if age>=(SHORT_S if written else RENEW_S) or age>=SHORT_PAUSE_S and look.countdown<SHORT_S:
                self._send(register,wanted[register])
                written=True
        for register in higher:
            if wanted[register] is None: self._lift(register)
            elif not self._raise(register,wanted[register]) and now-self.sent_at[register]>=RENEW_S:
                self._send(register,self.sent[register])
        if not self.sent and self.limits_held is not False: self.hold_limits(False)

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('A VARTA storage cannot charge from the grid')
        now=monotonic()
        allowed={DISCHARGE:0 if command.mode=='block_discharge' else command.discharge_w,CHARGE:command.charge_w}
        wanted={register:None if watts>=self.highest[register] else int(watts) if watts>=LEAST_W else 0
                for register,watts in allowed.items()}
        try:
            self._limit(wanted,self._ready(now))
            if now-self.fell_at>=PROOF_S:
                self.looks+=1
                for _ in range(min(self.looks,MORE_LOOKS)): self._watch(self.connection.telemetry())
        except ModbusError as error:
            # Refused for the moment: asked and sent again with the next command.
            if not refused(error): raise
            if self._lasts('refused',True,now)>=DOUBT_S: raise
            raise DeviceReadError('The storage refuses a request for the moment') from error
        self.since.pop('refused',None)

    @plugin_operation('release')
    def _release(self,states):
        """Allow the highest powers again instead of letting the limits expire; nothing more is sent then."""
        if self.limits_held is False: return
        look=self._look()
        self._adopt()
        if self.enabled:
            for register in SETTINGS:
                if register in self.sent or self._kept(register,look,look.at): self._lift(register)
        # Refused, or control was switched off meanwhile: the storage drops the limits itself.
        if self.sent and (look.countdown or self._running(monotonic())):
            raise DeviceReadError('The limits of the storage still count down')
        self.sent.clear()
        self.hold_limits(False)


PLUGINS=(VartaModbus,)
