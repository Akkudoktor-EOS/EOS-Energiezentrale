"""AlphaESS storages (SMILE-G3, SMILE-T10-HV, SMILE-B3) over Modbus TCP.

Registers and the block "Power Dispatch" follow AlphaESS' "Household Register parameter list" (2024) and
"Modbus/Server API Guide" V1.0; signs and the way a command is sent follow the template ``alpha-ess-smile`` of
evcc (MIT licence) and the measurements its users reported there. Devices with the register map of 2020 are
refused: their registers mean something else, and a command would never expire on them.

Control (off by default) uses only the dispatch block. Each command expires on its own, so the storage returns
to its own regulation when Home Assistant fails, and nothing it had before must be written back. The device
knows no separate limits for charging and discharging: where they are needed, the battery power follows the
measured demand in every control cycle. A share of a group that covers the demand is none, nor is the support of a
car: then the storage regulates on its own, which is faster.
"""
from math import ceil, floor, inf, trunc
from time import monotonic
from zlib import crc32

from ._transport.falling import Falling
from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement,
    PluginField, PluginInfo, WriteDurability, bounded, house_consumption, parameters, plugin_operation,
)

# Serial number (ASCII); active power at the grid and of a PV meter; battery block; power of the PV strings.
SERIAL, GRID, PV_METER, BATTERY, BATTERY_COUNT, PV, PV_COUNT = 0x0743, 0x0021, 0x00A1, 0x0100, 46, 0x041F, 22
VOLTAGE, LEVEL, CAPACITY, POWER, MAX_CHARGE, MAX_DISCHARGE = 0x0100, 0x0102, 0x0119, 0x0126, 0x012C, 0x012D
# Dispatch block: start, active power, reactive power, mode, target state of charge, seconds. Two more registers
# follow that a SMILE-B3 does not have.
DISPATCH, DISPATCH_COUNT = 0x0880, 9
# Charge from PV only and never discharge; hold the battery at a fixed power.
PV_ONLY, FIXED = 1, 2
# Names of the commands in the write monitor: the start alone, the whole block (as its power).
SETTINGS = {1: 'remote_mode', DISPATCH_COUNT: 'remote_power'}
# Powers are sent with this offset; below it the battery charges. 0.4 % per step of the state of charge.
OFFSET, SOC_STEPS = 32000, 2.5
NAN_16 = 0xFFFF
DEVICE_FAILURE = 4
# State of the storage: 1 on the grid, 2 backup, 4 fault.
STATE, FAULT = 0x0440, 4
# AlphaESS asks for more than 100 ms between two requests.
PAUSE_S = .15

# A command ends after this time unless it is sent again.
LEASE_S = 120
RENEW_S = 30
# On slow connections the device shows a command this much late. After a restart one from before it may be in effect
# and then be shown for as long.
DISPLAY_S = 300
LEFTOVER_S = LEASE_S+DISPLAY_S
# A dispatch block of zeros only may be the answer of a busy device. After this time it is one without a command.
ZERO_S = 20
# Smaller changes of the power wait for the next renewal.
STEP_W = 100
# A battery of a group that is this far from its share for SHARE_S gets it as a command for GUIDE_S.
SHARE_MARGIN_W, SHARE_S, GUIDE_S = 300, 30, 900
# Battery power beyond a command: this much for this long means that it has no effect.
EFFECT_MARGIN_W, EFFECT_S = 300, 150
# This much, felt at the grid, ends control at once: a user saw 4.9 kW instead of 100 W. The power from before
# a new command may last a moment: some inverters react late and then come down slowly.
RUNAWAY_W, SETTLE_S = 1000, 150
# A charge from the grid without effect is given up and tried again after a pause, after so many in a row only every
# LATE_S.
IDLE_W, START_S, RETRY_S, ATTEMPTS, LATE_S, FULL_SOC = 100, 180, 900, 3, 6*3600, 95
# AlphaESS does not name the sign of the grid power. When the battery changes its power by SIGN_STEP_W, the grid
# has to follow in the same direction; the opposite, seen this many times more often, proves the sign wrong.
SIGN_STEP_W, SIGN_PROOF = 500, 5


def u32(words,offset=0):
    """An unsigned value, high word first."""
    return words[offset]<<16 | words[offset+1]


def s32(words):
    value=u32(words)
    return value-(1<<32) if value>>31 else value


def signature(block):
    """What identifies a command in the dispatch block: its mode and battery power (charging positive)."""
    return block[5],OFFSET-u32(block,1)


class AlphaessConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        # Grid power last read, also when it is not provided as the meter of the house.
        self.grid_w=None
        # Present maximum charging and discharging power.
        self.maximum=(None,None)
        self.last=(None,None)
        self.sign=0
        self.sign_wrong=False
        # Checksum of the serial number; the storage has reported a fault and no other state since.
        self.serial=None
        self.fault=False
        # Since when the dispatch block has only had zeros.
        self.blank_since=None

    def holdings(self,*block):
        """Holding registers; zeros only may be the answer of a busy device and are asked again."""
        try:
            words=super().holdings(*block)
            return words if any(words) else super().holdings(*block)
        except ModbusError as error:
            # The device fails for the moment: that is no refusal of a command, for which this is read.
            if error.exception_code!=DEVICE_FAILURE: raise
            address,count,stage=block
            self.unread(stage,address,count)

    def verify(self):
        """Ask again who answers, before a first command and before one is ended for good."""
        self.identified=None
        self.identity()

    def identify(self):
        try: words=self.holdings(SERIAL,8,'identity')
        except ModbusError as error:
            if error.exception_code!=ILLEGAL_ADDRESS: raise
            words=[1]
        if not any(words): self.unread('identity',SERIAL,8)
        if words[0].to_bytes(2)!=b'AL':
            self.fail('identity',SERIAL,'Expected an AlphaESS storage with the current register map',
                      'device_identity',8)
        serial=crc32(repr(words).encode())
        if serial!=self.serial: self.fault=False
        self.serial=serial

    def status(self):
        """Note whether the storage reports a fault."""
        # A 0 may be an empty answer.
        state=self.optional(self.holdings,STATE,1,'measurements')
        if state is not None and any(state): self.fault=state[0]==FAULT

    def battery(self):
        """State of charge, signed battery power (charging positive) and capacity in Wh."""
        data=self.holdings(BATTERY,BATTERY_COUNT,'battery')
        if not any(data): self.unread('battery',BATTERY,BATTERY_COUNT)
        def word(address): return data[address-BATTERY]
        self.maximum=tuple(None if word(address)==NAN_16 else word(address) for address in (MAX_CHARGE,MAX_DISCHARGE))
        capacity=word(CAPACITY)*100 if word(CAPACITY) not in (0,NAN_16) else None
        # Without a battery its voltage is 0.
        if word(VOLTAGE) in (0,NAN_16): return None,None,capacity
        power=word(POWER)
        # The largest negative number is no power.
        watts=None if power==1<<15 else float(65536-power if power>>15 else -power)
        return bounded(word(LEVEL)/10,0,100),watts,capacity

    def strings(self):
        """PV power of the strings at the storage itself, or None."""
        data=self.holdings(PV,PV_COUNT,'solar')
        known=[value for offset in range(0,PV_COUNT,4) if (value:=bounded(u32(data,offset),0,1000000)) is not None]
        return sum(known) if known else None

    def solar(self):
        """PV power of all strings, and of an inverter behind a PV meter of the storage."""
        strings=self.strings()
        meter=self.optional(self.holdings,PV_METER,2,'pv_meter')
        metered=0 if meter is None else s32(meter)
        # A PV inverter draws a few watts at night. More would be a meter that counts the other way round.
        if strings is None or not -IDLE_W<metered<=1000000: return None
        return strings+max(0,metered)

    def meter(self,battery):
        """Grid power, import positive; None once its sign has proved wrong."""
        words=self.optional(self.holdings,GRID,2,'grid')
        grid=None if words is None else bounded(s32(words),-1000000,1000000)
        previous,self.last=self.last,(grid,battery)
        if None not in (*previous,*self.last):
            followed,moved=grid-previous[0],battery-previous[1]
            if abs(moved)>=SIGN_STEP_W:
                if abs(followed-moved)<=abs(moved)/4: self.sign=min(SIGN_PROOF,self.sign+1)
                elif abs(followed+moved)<=abs(moved)/4: self.sign=max(-SIGN_PROOF,self.sign-1)
            if abs(self.sign)==SIGN_PROOF: self.sign_wrong=self.sign<0
        return None if self.sign_wrong else grid

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        # First of all: a fault counts even if a measurement fails.
        self.status()
        soc,watts,_=self.battery()
        solar=self.solar()
        self.grid_w=self.meter(watts)
        # The sign of the AC power is not documented and its scale differs, so it follows from PV and battery.
        ac=None if solar is None or watts is None else solar-watts
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            house=house_consumption(ac,self.grid_w)
            values.update(grid=self.grid_w,house_total=house)
            if self.grid_w is None: self.problem('grid',GRID,2,45,'out_of_range' if self.sign_wrong else 'not_reported')
            if house is None:
                missing=ac is None or self.grid_w is None
                self.problem('house_total',GRID,2,reason='not_reported' if missing else 'out_of_range')
        if solar is None: self.problem('solar',PV,PV_COUNT,45)
        if ac is None: self.problem('inverter_ac',PV,PV_COUNT)
        if soc is None: self.problem('battery_soc',LEVEL)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,POWER)
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def dispatch(self):
        """The dispatch block as the device has it, or None: zeros only are no answer until they last."""
        block=self.optional(self.holdings,DISPATCH,DISPATCH_COUNT,'remote_mode')
        if block is None:
            self.fail('remote_mode',DISPATCH,'The device has no dispatch block','remote_block_unreadable',
                      DISPATCH_COUNT)
        now=monotonic()
        self.blank_since=None if any(block) else self.blank_since if self.blank_since is not None else now
        return block if self.blank_since is None or now-self.blank_since>=ZERO_S else None

    def order(self,words):
        """Write the dispatch block, always in one request, or only its start.

        The acknowledgement counts; what the block shows may lag behind. The battery power tells the effect."""
        self._request('remote_mode',DISPATCH,len(words),lambda: self.client.send(DISPATCH,words))


class AlphaessModbus(BatteryDriver):
    info=PluginInfo('alphaess_modbus','AlphaESS storage / Modbus TCP','battery')
    configuration=connection_fields(85)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # The demand of the house and the bounds of the state of charge come with each command.
    uses_dispatch_context=True
    # AlphaESS does not say how the device keeps a command; it expires and is sent again.
    write_durability=WriteDurability(renewed={SETTINGS[DISPATCH_COUNT]:RENEW_S})

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=AlphaessConnection(values)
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
        self.retry_at=None
        # How many charges from the grid in a row have failed.
        self.failures=0
        # What the dispatch block may show and until when, oldest first: commands of this plugin, None for none.
        self.ours=((None,inf),)
        # The block goes on showing an earlier command than the last one, or that of something else.
        self.late=self.foreign=False
        # Until then it may also show commands from before a restart of Home Assistant, one after the other, if the
        # mark says that there were any; known with the first look at the block, however late that is. The mark goes
        # after an acknowledged end, when nothing of a command can be shown any more.
        self.started_at,self.leftover_until,self.marked_until=monotonic(),None,0
        # Nothing of this plugin is in effect: it has ended the last command, or the one from before a restart.
        self.ended=False
        # The command in effect (mode, battery power in W, charging positive), its state of charge to end at, and when
        # it was sent.
        self.command=self.target=self.sent_at=None
        # The last command, also one that was ended since: whether the device has shown it, when it expires and when its
        # end was sent. When the last one that was acknowledged expires.
        self.last,self.visible=None,False
        self.expires=self.ended_at=0
        self.lapses=inf
        # The battery did not follow: from then on the command is only ended, until the device takes that.
        self.failed=False
        # Battery powers that may still be measured although the command has changed, each with its end.
        self.earlier=()
        # Battery power and state of charge last read; how and since when the power does not follow the command.
        self.seen=(None,None)
        self.deviation,self.looked_at=(None,0),0
        self.falling=Falling()
        # Only a group asks for the power limits. Whether the house needed power when it last allotted none at all,
        # since when the battery is far from its share, and until when it gets that as a command.
        self.grouped,self.stopping,self.apart_since,self.guided_until=False,None,None,0

    def _written_register(self,address,words):
        self.written(SETTINGS[len(words)],words[0] if len(words)==1 else s32(words[1:3])-OFFSET)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    def close(self):
        self.client.close()

    def _read(self,states,now):
        # A command after a failed reading asks again.
        self.seen=(None,None)
        soc,watts,measurements=self.connection.read(now)
        self.seen=(watts,soc)
        if self.limits_held and self.command is None and self.ended and monotonic()>=self.marked_until:
            self.hold_limits(False)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements)

    def nameplate(self):
        """Size of the battery, whether PV hangs on it and whether it measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            _,watts,capacity=connection.battery()
            # The device only says which powers a cold or full battery allows at present: no rated values.
            # Exactly 0 W may also be a storage without PV at night or without a meter: that is not claimed.
            return BatteryNameplate(capacity,None,None,hybrid=True if connection.strings() else None,
                                    grid_meter=True if connection.meter(watts) and connection.grid else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.grouped=True
        self.connection.identity()
        if self.connection.maximum==(None,None): self.connection.battery()
        return None if None in self.connection.maximum else self.connection.maximum

    def _measure(self):
        """The state and what a command is judged by, when no reading has just succeeded."""
        if self.seen[0] is not None: return
        connection=self.connection
        connection.status()
        soc,watts,_=connection.battery()
        if watts is None: connection.unread('battery',POWER)
        connection.grid_w=connection.meter(watts)
        self.seen=(watts,soc)

    def _within(self,*wishes):
        """True when the battery cannot do more than this at the moment."""
        return all(limit is not None and wish>=limit for wish,limit in zip(wishes,self.connection.maximum))

    def _wanted(self,command):
        """Mode and battery power (charging positive) for a command; None: the storage regulates on its own."""
        charge,discharge=(floor(min(value,OFFSET)) for value in (command.charge_w,command.discharge_w))
        if command.mode=='grid_charge': return FIXED,charge
        if command.mode=='block_discharge': discharge=0
        if charge and discharge and self._within(charge,discharge): return None
        demand=command.net_demand_w
        # Without the demand of the house the battery rests.
        if demand is None: return (PV_ONLY if charge and not discharge else FIXED),0 if discharge else charge
        if self.grouped and charge: return self._store(charge,command)
        # A command is one cycle late: every change would cost power from the grid, and a car that needs the battery
        # would stop. Around 0 W it stays as it is.
        least=STEP_W if self.command else -STEP_W
        if (self.grouped or command.required_discharge_w>0) and discharge>=demand-1>least:
            if not self.grouped or not self._apart(self.seen[0]>SHARE_MARGIN_W-discharge): return None
        if not discharge: return (PV_ONLY if charge else FIXED),charge
        # Only this mode never charges from the grid when the sun goes. Around 0 W it stays as it is.
        if charge and demand<(STEP_W if self.command and self.command[0]==PV_ONLY else 0): return PV_ONLY,charge
        return FIXED,-trunc(max(0,min(discharge,demand)))

    def _store(self,charge,command):
        """Mode and battery power for a share of what the PV of a group has left, which is no limit of the plan.

        It tells nothing about discharging, unless the mode forbids that or the battery is empty."""
        if self._apart(self.seen[0]>charge+SHARE_MARGIN_W): return PV_ONLY,charge
        if command.mode=='limits' and (self.seen[1] or 0)>(command.min_soc or 0): return None
        return PV_ONLY,self.connection.maximum[0] or charge

    def _apart(self,apart):
        """True while a battery that did not keep to its share on its own gets that as a command.

        Another one may be faster, or this storage may have no meter."""
        now=monotonic()
        if not apart: self.apart_since=None
        elif self.apart_since is None: self.apart_since=now
        elif now-self.apart_since>=SHARE_S: self.guided_until=now+GUIDE_S
        return now<self.guided_until

    def _skips(self,command):
        """True for the stop of all storages before a group sends them another direction, which it does at once.

        To stay stopped it says so twice."""
        before=self.stopping
        self.stopping=None if command.charge_w or command.discharge_w else (command.net_demand_w or 0)>0
        return self.grouped and self.stopping is not None and self.stopping!=before

    def _deviates(self):
        """How the battery power has not followed the command for too long, or None."""
        watts,soc=self.seen
        kind,since=self.deviation
        now,before,self.looked_at=monotonic(),self.looked_at,monotonic()
        if self.command is not None:
            # Without an acknowledgement the command may not be in effect: that time does not count.
            if self.sent_at is None:
                self.deviation=kind,since+now-before
                return None
            kind,(mode,power)=None,self.command
            # While the block does not show the command, even a small difference may mean that it is not in effect.
            margin=IDLE_W if self.late else EFFECT_MARGIN_W
            low,high=min(0,power),max(0,power)
            earlier=[value for until,value in self.earlier if now<until]
            excess=max(0,watts-max(high,*earlier,0)) or min(0,watts-min(low,*earlier,0))
            grid=self.connection.grid_w
            # The storage's own regulation, until the command counts, keeps the grid near 0 W: that is no runaway.
            # The direction at the grid counts only once its sign has been seen to be right.
            carried=None if grid is None else abs(grid) if self.connection.sign<=0 else grid if excess>0 else -grid
            if abs(excess)>RUNAWAY_W and (carried is None or carried>=abs(excess)/2): kind='runaway'
            elif not low-margin<=watts<=high+margin: kind='beyond'
            # A battery that is nearly full or as full as it may get takes little power; that is no failure, but it
            # does not discharge.
            elif (mode==FIXED and power>0 and (watts<-IDLE_W or watts<min(IDLE_W,power/2)
                  and (soc is None or soc<min(FULL_SOC,self.target/SOC_STEPS-1)))): kind='idle'
        else: kind=None
        if self.deviation[0]!=kind:
            self.deviation=(kind,now)
            if kind=='beyond': self.falling.start(watts)
        # Some inverters take minutes to come down. What is left of the power from before is no runaway either.
        elif kind=='beyond' and self.falling.goes_on(watts):
            self.deviation=(kind,now)
            self.earlier=(*(item for item in self.earlier if item[0]>now),(now+SETTLE_S,watts))
        # Only a battery that charges as told proves that this works again, not one that is full.
        elif (kind is None and self.command is not None and self.command[0]==FIXED
              and watts is not None and watts>=IDLE_W and now-self.deviation[1]>=EFFECT_S): self.failures=0
        limit={'runaway':0,'beyond':EFFECT_S,'idle':START_S}.get(kind)
        return kind if kind and now-self.deviation[1]>=limit else None

    def _check_device(self,fresh=False):
        """The storage expected; a command given to another one at this address ends there on its own."""
        connection,before=self.connection,self.connection.serial
        if fresh or self.command is None: connection.verify()
        else: connection.identity()
        # What was read belongs to another one.
        if connection.serial!=before: self.seen=(None,None)
        given=self.held_settings.get('serial') if self.limits_held else None
        if given not in (None,connection.serial):
            self.ours,self.command,self.ended,self.foreign,self.leftover_until=((None,inf),),None,True,False,0
            self.expires,self.failed=0,False
            self.hold_limits(False)
        now=monotonic()
        if self.command is None or now<self.expires:
            # The one before may have ended while the device did not take this one.
            if now>=self.lapses:
                self._expect(None,max(now,self.expires))
                self.lapses=inf
            return
        # It was not sent again in time and has ended.
        self._expect(None,self.expires)
        self._change(None)
        self.ended=False

    def _expect(self,shown,since=None):
        """Another command, or None for none, replaces those before it, which may be shown only for a while then."""
        until=(monotonic() if since is None else since)+DISPLAY_S
        before=self.ours[:-1] if self.ours[-1][0]==shown else self.ours
        self.ours=(*((known,min(end,until)) for known,end in before[-200:]),(shown,inf))

    def _order(self,words,shown):
        """Send a command, or the end of one. Refused, it has never been in effect."""
        before=self.ours
        # Without an answer the one before may go on until it ends.
        self._expect(shown,max(monotonic(),self.expires))
        try: self.connection.order(words)
        except OSError as error:
            if refused(error): self.ours=before
            raise
        # An end may be acknowledged and ignored: then the command goes on as long as without an answer.
        if shown is not None: self._expect(shown)

    def _check_foreign(self):
        """Refuse a battery that something else drives; a command from before a restart is taken over.

        Returns whether the device shows a command, None without an answer."""
        connection,now=self.connection,monotonic()
        block=connection.dispatch()
        if block is None: return None
        if self.leftover_until is None: self.leftover_until=(now if self.limits_held else self.started_at)+LEFTOVER_S
        shown=signature(block) if block[0] else None
        known=[index for index,(command,_) in enumerate(self.ours) if command==shown]
        self.late=bool(known) and self.ours[known[-1]][1]<=now
        # Its time does not tell whose it is: something else may have changed that of an own command.
        # Nor does it when an own one that was not ended is still shown much later.
        self.foreign=shown is not None and (not known or self.late and self.command is None and self.ended)
        if self.foreign:
            if (self.limits_held is False or now>=self.leftover_until or block[5] not in (PV_ONLY,FIXED)
                    or not self.limits_held and u32(block,7)>LEASE_S):
                connection.fail('remote_mode',DISPATCH,'The battery is driven by another control','forcible_foreign',
                                DISPATCH_COUNT)
            self.foreign=False
            self.ours=(*self.ours[:-1],(shown,inf),self.ours[-1])
            if self.command is None and not self.ended:
                self.command=self.last=shown
                self.expires,self.visible=now+LEASE_S,True
                # It may be shown late: the power measured now may be that of a later one.
                self.earlier=((now+SETTLE_S,self.seen[0] or 0),)
        # The device may show them late, but in their order; one from before a restart may look like a later one.
        elif known and now>=self.leftover_until: self.ours=self.ours[known[0]:]
        # Only what cannot be an earlier command of the same kind is the last one.
        if shown is not None and shown==self.last and sum(own==shown for own,_ in self.ours)==1: self.visible=True
        return shown is not None

    def _unanswered(self):
        """Without knowing who drives the battery nothing is sent."""
        self.connection.unread('remote_mode',DISPATCH,DISPATCH_COUNT)

    def _end(self):
        """Back to the storage's own regulation, whatever the device shows of the last command."""
        shown,now=self._check_foreign(),monotonic()
        # Only a command known to be an own one is ended all the same.
        if shown is None and (self.foreign or self.command is None): self._unanswered()
        # The device may show a command that has ended for a while, or have ignored its end.
        again=self.ended and now<self.expires and now-self.ended_at>=RENEW_S
        if self._idle() and (not shown or self.ended and not again): return
        # Without an answer it is not known whether the command is still in effect.
        self.sent_at=None
        self._order([0],None)
        self._change(None)
        self.ended,self.ended_at,self.marked_until=True,now,now+LEFTOVER_S

    def _goes_on(self):
        """True while a command that was ended may still be in effect: until the device shows the end or it expires."""
        # No command shown proves the end only once the last one was shown: it may be from before.
        if monotonic()<self.expires and self._check_foreign() is False and self.visible: self.expires=0
        return monotonic()<self.expires

    def _idle(self):
        """True without a command to end. One the mark tells of counts until the device has acknowledged its end."""
        return self.command is None and (self.ended or self.limits_held is False or
                                         self.limits_held is None and monotonic()>=self.started_at+LEFTOVER_S)

    def _change(self,command):
        """Another command, or None; the power up to now and that of the command before may be measured for a while."""
        now=monotonic()
        if command==self.command:
            # Without an acknowledgement so far those powers may be measured for longer, but none that came since.
            if self.sent_at is None:
                self.earlier=tuple((now+SETTLE_S,power) for until,power in self.earlier if until>now)
            return
        self.earlier=(*(item for item in self.earlier if item[0]>now),(now+SETTLE_S,self.seen[0] or 0))
        if self.command is not None: self.earlier=(*self.earlier,(now+SETTLE_S,self.command[1]))
        self.command=command
        # From here on the battery has to follow this one.
        if self.deviation[0] is None: self.deviation=(None,now)

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt."""
        self.failures+=1
        self.retry_at=monotonic()+(RETRY_S if self.failures<ATTEMPTS else LATE_S)
        self._end()
        raise GridChargeUnavailable(message)

    def _target(self,mode,power,command):
        """The state of charge a command ends at, in the steps of the device."""
        if mode==PV_ONLY: return 0
        if power>0: return floor((100 if command.max_soc is None else command.max_soc)*SOC_STEPS)
        # Discharging ends at the lowest allowed one, a pause keeps the present one.
        return ceil(((command.min_soc if power else self.seen[1]) or 0)*SOC_STEPS)

    def _send(self,mode,power,command):
        """Set mode and battery power; unchanged ones and small changes are only sent again before they expire."""
        shown,now,target=self._check_foreign(),monotonic(),self._target(mode,power,command)
        if self.command is not None and self.sent_at is not None and now-self.sent_at<RENEW_S:
            before=self.command[1]
            # 0 W counts at once, and from the grid even a little less: an import limit may be what asks for it.
            less=before and not power or command.mode=='grid_charge' and power<before
            if (mode==self.command[0] and abs(power-before)<STEP_W and not less
                    and (not power or target==self.target)): return
        if shown is None: self._unanswered()
        words=[1,0,OFFSET-power,0,OFFSET,mode,target,0,LEASE_S]
        if self.limits_held is False: self.leftover_until=0
        if self._idle(): self.ended=True
        if not self.limits_held: self.hold_limits(True,{'serial':self.connection.serial})
        before=self.command,self.last
        # The end of the same one may have been sent without an answer meanwhile.
        if self.command!=(mode,power) or self.sent_at is None: self.visible=False
        self._change((mode,power))
        self.last,self.target,self.sent_at=self.command,target,None
        try: self._order(words,self.command)
        except OSError as error:
            if refused(error): self.command,self.last=before
            # From here on the command may be in effect, even if the answer got lost.
            else: self.expires=monotonic()+LEASE_S
            raise
        self.sent_at,self.expires=now,monotonic()+LEASE_S
        self.lapses=self.expires

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        self._check_device(fresh=self.failed)
        if not self.failed:
            self._measure()
            if connection.fault: connection.fail('storage_state',STATE,'The storage reports a fault','storage_fault')
            # Too cold, for example. That is no failed attempt.
            if command.mode=='grid_charge' and connection.maximum[0]==0:
                raise GridChargeUnavailable('The battery takes nothing at the moment')
            deviation=self._deviates()
            if deviation=='idle' and command.mode=='grid_charge':
                self._give_up_charging('The battery does not follow the charging command')
            self.failed=deviation in ('runaway','beyond')
        if self.failed:
            self._end()
            self.failed=False
            connection.fail('remote_mode',POWER,'The battery power is not the commanded one','power_not_followed')
        if self._skips(command): return
        wanted=self._wanted(command)
        if wanted is None: return self._end()
        try: self._send(*wanted,command)
        except ModbusError as error:
            if not refused(error): raise
            if command.mode=='grid_charge': self._give_up_charging('The device refuses the charging command')
            # Full, empty or cold, the battery may keep to the limits by itself, and the device may refuse any command.
            self.seen=(None,None)
            self._measure()
            if not self._within(command.charge_w,0 if command.mode=='block_discharge' else command.discharge_w): raise
            self._end()

    @plugin_operation('release')
    def _release(self,states):
        """End the command of this plugin, also one from before a restart of Home Assistant."""
        if self._idle() and monotonic()>=self.expires: return
        self._check_device(fresh=True)
        try:
            self._end()
            # An acknowledgement alone does not prove the end.
            if self._goes_on():
                self.connection.fail('remote_mode',DISPATCH,'The storage does not show the end of the command yet',
                                     'readback_mismatch',DISPATCH_COUNT)
        except ModbusError as error:
            # Something else has taken over meanwhile: its command is not ended.
            if error.reason!='forcible_foreign': raise
            self._change(None)
            self.ended,self.marked_until=True,monotonic()+LEFTOVER_S
        self.failed=False


PLUGINS=(AlphaessModbus,)
