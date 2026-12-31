"""AlphaESS storages (SMILE-G3, SMILE-T10-HV, SMILE-B3) over Modbus TCP.

Registers and the block "Power Dispatch" follow AlphaESS' "Household Register parameter list" (2024) and
"Modbus/Server API Guide" V1.0; signs and the way a command is sent follow the template ``alpha-ess-smile`` of
evcc (MIT licence) and the measurements its users reported there. Devices with the register map of 2020 are
refused: their registers mean something else, and a command would never expire on them.

Control (off by default) uses only the dispatch block. Each command expires on its own, so the storage returns
to its own regulation when Home Assistant fails, and nothing it had before must be written back. The device
knows no separate limits for charging and discharging: where they are needed, the battery power follows the
measured demand in every control cycle.
"""
from math import ceil, floor, trunc
from time import monotonic, sleep

from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, connection_fields
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement,
    PluginField, PluginInfo, bounded, house_consumption, parameters, plugin_operation,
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
# AlphaESS asks for more than 100 ms between two requests.
PAUSE_S = .15

# A command ends after this time unless it is sent again.
LEASE_S = 120
RENEW_S = 30
CONFIRM_S, CONFIRM_STEP_S = 3, .3
# Smaller changes of the power wait for the next renewal.
STEP_W = 100
# Battery power beyond a command: this much for this long means that it has no effect.
EFFECT_MARGIN_W, EFFECT_S = 300, 90
# This much, felt at the grid, ends control at once: a user saw 4.9 kW instead of 100 W. The power from before
# a new command may last a moment.
RUNAWAY_W, SETTLE_S = 1000, 60
# A charge from the grid without effect is given up and tried again after a pause.
IDLE_W, START_S, RETRY_S, FULL_SOC = 100, 180, 900, 95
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
    """What identifies a command in the dispatch block: power and mode."""
    return block[1],block[2],block[5]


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

    def identify(self):
        try: words=self.holdings(SERIAL,8,'identity')
        except ModbusError as error:
            if error.exception_code!=ILLEGAL_ADDRESS: raise
            words=[0]
        if words[0].to_bytes(2)!=b'AL':
            self.fail('identity',SERIAL,'Expected an AlphaESS storage with the current register map',
                      'device_identity',8)

    def battery(self):
        """State of charge, signed battery power (charging positive) and capacity in Wh."""
        data=self.holdings(BATTERY,BATTERY_COUNT,'battery')
        def word(address): return data[address-BATTERY]
        self.maximum=tuple(None if word(address)==NAN_16 else word(address) for address in (MAX_CHARGE,MAX_DISCHARGE))
        capacity=word(CAPACITY)*100 if word(CAPACITY) not in (0,NAN_16) else None
        # Without a battery its voltage is 0.
        if word(VOLTAGE) in (0,NAN_16): return None,None,capacity
        power=word(POWER)
        return bounded(word(LEVEL)/10,0,100),float(65536-power if power>>15 else -power),capacity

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
        """The dispatch block as the device has it."""
        block=self.optional(self.holdings,DISPATCH,DISPATCH_COUNT,'remote_mode')
        if block is None:
            self.fail('remote_mode',DISPATCH,'The device has no dispatch block','remote_block_unreadable',
                      DISPATCH_COUNT)
        return block

    def order(self,words):
        """Write the dispatch block, always in one request, or only its start; and see that it is in effect."""
        self._request('remote_mode',DISPATCH,len(words),lambda: self.client.send(DISPATCH,words))
        deadline=monotonic()+CONFIRM_S
        while (block:=self.dispatch())[0]!=words[0] or words[0] and signature(block)!=signature(words):
            if monotonic()>=deadline:
                self.fail('remote_mode',DISPATCH,'The device did not take the command','readback_mismatch',len(words))
            sleep(CONFIRM_STEP_S)


class AlphaessModbus(BatteryDriver):
    info=PluginInfo('alphaess_modbus','AlphaESS storage / Modbus TCP','battery')
    configuration=connection_fields(85)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # The demand of the house and the bounds of the state of charge come with each command.
    uses_dispatch_context=True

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
        # Commands the device may hold of this plugin: the last confirmed one and those sent since.
        self.ours=()
        # The command in effect (mode, battery power in W, charging positive) and when it was sent.
        self.command=self.sent_at=None
        # Battery power when the command changed, and when that was.
        self.before,self.changed_at=0,None
        # When it expires; at first that of a command from before a restart of Home Assistant.
        self.expires=monotonic()+LEASE_S if self.enabled else 0
        # Battery power and state of charge last read; how and since when the power does not follow the command.
        self.seen=(None,None)
        self.deviation=(None,0)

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
        soc,watts,measurements=self.connection.read(now)
        self.seen=(watts,soc)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements)

    def nameplate(self):
        """Size and present maximum powers of the battery, whether PV hangs on it and whether it measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            _,watts,capacity=connection.battery()
            charge,discharge=connection.maximum
            # A full battery takes no power and an empty one gives none; both directions are rated alike then.
            # Exactly 0 W may also be a storage without PV at night or without a meter: that is not claimed.
            return BatteryNameplate(capacity,charge or discharge or None,discharge or charge or None,
                                    hybrid=True if connection.strings() else None,
                                    grid_meter=True if connection.meter(watts) else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        if self.connection.maximum==(None,None): self.connection.battery()
        return None if None in self.connection.maximum else self.connection.maximum

    def _wanted(self,command):
        """Mode and battery power (charging positive) for a command; None: the storage regulates on its own."""
        charge,discharge=(floor(min(value,OFFSET)) for value in (command.charge_w,command.discharge_w))
        if command.mode=='grid_charge': return FIXED,charge
        if command.mode=='block_discharge': discharge=0
        if not discharge: return (PV_ONLY if charge else FIXED),charge
        if charge and all(limit is not None and wish>=limit
                          for wish,limit in zip((charge,discharge),self.connection.maximum)): return None
        # Without the demand of the house the battery rests.
        return FIXED,trunc(max(-discharge,min(charge,-(command.net_demand_w or 0))))

    def _deviates(self):
        """How the battery power has not followed the command for too long, or None."""
        watts,soc=self.seen
        kind=None
        if watts is not None and self.command is not None and monotonic()<self.expires:
            mode,power=self.command
            low,high=min(0,power),max(0,power)
            before=self.before if monotonic()-self.changed_at<SETTLE_S else 0
            excess=max(0,watts-max(high,before)) or min(0,watts-min(low,before))
            grid=self.connection.grid_w
            # The storage's own regulation, until the command counts, keeps the grid near 0 W: that is no runaway.
            # The direction at the grid counts only once its sign has been seen to be right.
            carried=None if grid is None else abs(grid) if self.connection.sign<=0 else grid if excess>0 else -grid
            if abs(excess)>RUNAWAY_W and (carried is None or carried>=abs(excess)/2): kind='runaway'
            elif not low-EFFECT_MARGIN_W<=watts<=high+EFFECT_MARGIN_W: kind='beyond'
            # A nearly full battery takes little power; that is no failure.
            elif (mode==FIXED and power>EFFECT_MARGIN_W and watts<IDLE_W
                  and soc is not None and soc<FULL_SOC): kind='idle'
        if self.deviation[0]!=kind: self.deviation=(kind,monotonic())
        limit={'runaway':0,'beyond':EFFECT_S,'idle':START_S}.get(kind)
        return kind if kind and monotonic()-self.deviation[1]>=limit else None

    def _running(self):
        """Whether a command of this plugin is in effect; refuses a battery that something else drives."""
        block=self.connection.dispatch()
        if not block[0]: return False
        leftover=not self.ours and monotonic()<self.expires and u32(block,7)<=LEASE_S
        if signature(block) not in self.ours and not leftover:
            self.connection.fail('remote_mode',DISPATCH,'The battery is driven by another control','forcible_foreign',
                                 DISPATCH_COUNT)
        return True

    def _end(self):
        """Back to the storage's own regulation."""
        if self._running(): self.connection.order([0])
        self._forget()

    def _forget(self):
        self.ours,self.command,self.expires=(),None,0

    def _send(self,mode,power,minimum):
        """Set mode and battery power; unchanged ones and small changes are only sent again before they expire."""
        now=monotonic()
        if (self.command is not None and self.sent_at is not None and now-self.sent_at<RENEW_S
                and mode==self.command[0] and abs(power-self.command[1])<STEP_W): return
        self._running()
        # Discharging ends at the lowest allowed state of charge, a pause keeps the present one.
        level=0 if mode==PV_ONLY else 100 if power>0 else minimum or 0 if power<0 else self.seen[1] or 0
        words=[1,0,OFFSET-power,0,OFFSET,mode,ceil(level*SOC_STEPS),0,LEASE_S]
        # From here on the command may be in effect, even if the answer gets lost.
        self.ours+=(signature(words),)
        if (mode,power)!=self.command: self.before,self.changed_at=self.seen[0] or 0,now
        self.command,self.sent_at,self.expires=(mode,power),None,now+LEASE_S
        self.connection.order(words)
        self.ours,self.sent_at=self.ours[-1:],now

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        self.connection.identity()
        deviation=self._deviates()
        if deviation=='idle' and command.mode=='grid_charge':
            self._end()
            self.retry_at=monotonic()+RETRY_S
            raise GridChargeUnavailable('The battery does not follow the charging command')
        if deviation in ('runaway','beyond'):
            self._end()
            self.connection.fail('remote_mode',POWER,'The battery power is not the commanded one','power_not_followed')
        wanted=self._wanted(command)
        if wanted is not None: self._send(*wanted,command.min_soc)
        else: self._end()

    @plugin_operation('release')
    def _release(self,states):
        """End the command of this plugin, also one from before a restart of Home Assistant."""
        if not self.ours and monotonic()>=self.expires: return
        self.connection.identity()
        try: self._end()
        except ModbusError as error:
            # Something else has taken over meanwhile: its command is not ended.
            if error.reason!='forcible_foreign': raise
            self._forget()


PLUGINS=(AlphaessModbus,)
