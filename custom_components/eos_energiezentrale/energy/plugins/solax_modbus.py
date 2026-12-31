"""SolaX X1-Hybrid G4 and X3-Hybrid G4 over Modbus TCP (radio module of SolaX or an RS485 converter).

Registers, signs and modes are those of two documents of the maker: "Energy Storage Inverter MODBUS Communication
protocols" V001.02 and "Hybrid X1/X3 G4 Modbus TCP&RTU" V3.21, the latter for reading the mode back. That the
older document still holds there, and the port and address of the radio modules, are known from
https://github.com/wills106/homeassistant-solax-modbus (Apache-2.0); the measurements agree with evcc (MIT).
Numbers of 32 bits have their low word first. The device wants a second between two requests.

Control (off by default) uses the remote control for virtual power plants. The device keeps it in RAM and ends it
after DURATION_S without a new command, also when Home Assistant fails; no setting of the user is changed. Blocked
discharging is a mode of the device. It has none for a limited power: there, and for charging from the grid (off by
default as well), the plugin sets the battery power and follows the house with every command. The measured battery
power must follow, otherwise the remote control is ended.

FC06 and FC16 reach different settings under the same address, and many are stored for good. So this plugin writes
two targets only: the whole block of the remote control (FC16) and the password that unlocks the device (FC06).
"""
from math import floor, inf
from time import monotonic
from typing import NamedTuple

from ._transport.modbus_device import ModbusDevice, connection_fields
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PluginParameterError, WriteDurability, bounded, house_consumption,
    parameters, plugin_operation,
)

# The maker asks for at least this long between two commands.
PAUSE_S = 1
# Holding registers: type of the inverter; versions of its firmware; rated output; meter (0) or current
# transformer (1) at the grid connection; role in a parallel system.
TYPE, VERSIONS, VERSIONS_COUNT, RATED, METER_KIND, PARALLEL = 0x0015, 0x007B, 9, 0x00BA, 0x0115, 0x0130
# Input registers, all but the last two in one block.
AC_X1, SOLAR, RUN_MODE, VOLTAGE, POWER, BMS, SOC, AMPS, CAPACITY = 0x02, 0x0A, 0x09, 0x14, 0x16, 0x17, 0x1C, 0x24, 0x26
EXPORT, LOCK, AC_X3, METER_STATE, REMOTE_MODE = 0x46, 0x54, (0x6C, 0x70, 0x74), 0xB8, 0x0100
# The two targets of a write: the password (FC06) and the block of the remote control (FC16).
UNLOCK, REMOTE = 0x0000, 0x007C


class Model(NamedTuple):
    """Registers of the AC power, length of the block of measurements, oldest firmware with remote control."""
    ac: tuple
    count: int
    dsp: int
    arm: int


MODELS = {0x0F: Model((AC_X1,), 0x55, 144, 141), 0x0E: Model(AC_X3, 0x75, 141, 140)}
# Modes of the remote control: off; battery power as commanded; self-consumption, which the device may fall into when
# another mode has run out; charging from PV only, without discharging.
OFF, BATTERY_POWER, SELF_USE, PV_CHARGE = 0, 4, 6, 7
# Run mode of a device that sleeps: battery empty and no PV. It takes no commands then.
IDLE = 9
CONNECTED = UNLOCKED = 1

# The device ends the remote control after DURATION_S without a command; RENEW_S leaves two renewals to spare.
DURATION_S, RENEW_S = 180, 60
# A mode is read back this often, each a pause apart.
CONFIRM_READS = 4
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# Whether the meter answers is asked this often.
METER_CHECK_S = 60
# Smaller changes of the battery power are not worth a command.
STEP_W = 100
# What the battery can take changes with its voltage. A limit just below that is none.
FULL_SHARE = .85
# The battery follows a command within about 15 s. Beyond it for longer: in the other direction, with more than was
# asked for, or not at all when it is to charge from the grid.
PATIENCE_S = {'opposite': 30, 'excess': 60, 'idle': 180}
EFFECT_MARGIN_W, EFFECT_SHARE = 300, .1
IDLE_W = 100
FULL_SOC = 95
# A charge from the grid that failed is tried again after this time.
RETRY_S = 900


def s16(word):
    return word-65536 if word>=32768 else word


def u32(words,offset):
    """An unsigned value, low word first."""
    return words[offset] | words[offset+1]<<16


def s32(words,offset):
    value=u32(words,offset)
    return value-(1<<32) if value>>31 else value


class Sample(NamedTuple):
    """Measurements of one moment; battery power with charging positive, grid power with import positive."""
    taken: float
    run_mode: int
    locked: bool
    soc: int | None
    watts: int | None
    grid: int | None
    solar: int
    ac: int
    capacity_wh: int
    #: What the battery allows at present for charging and for discharging; None where it does not say.
    allowed: tuple


class SolaxConnection(ModbusDevice):
    def __init__(self,values,password):
        super().__init__(values,pause=PAUSE_S)
        self.password=password
        self.refused=False
        self.model=self.rated_w=self.sample=None
        self.has_meter=self.controllable=False
        self.meter_checked=None

    def identify(self):
        self.controllable=False
        self.meter_checked=None
        self.model=MODELS.get(self.holdings(TYPE,1,'identity')[0])
        if self.model is None: self.fail('identity',TYPE,'Expected a SolaX X1- or X3-Hybrid G4','device_identity')
        self.rated_w=self.holdings(RATED,1,'rated_power')[0]
        self.has_meter=self.optional(self.holdings,METER_KIND,1,'meter_kind')==[0]

    def meter_answers(self):
        """False while the device has lost its meter; a current transformer has no such state."""
        if not self.has_meter: return True
        if self.meter_checked is None or monotonic()-self.meter_checked[1]>=METER_CHECK_S:
            self.meter_checked=self.optional(self.inputs,METER_STATE,1,'meter_state') in (None,[CONNECTED]),monotonic()
        return self.meter_checked[0]

    def read(self):
        self.diagnostics['failure']=None
        self.sample=None
        self.problems.clear()
        self.identity()
        data=self.inputs(0,self.model.count,'telemetry')
        soc=watts=grid=None
        if data[BMS]==CONNECTED:
            soc,watts=bounded(data[SOC],0,100),s16(data[POWER])
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,POWER)
        if self.grid:
            if self.meter_answers(): grid=-s32(data,EXPORT)
            else:
                for key in ('grid','house_total'): self.problem(key,METER_STATE)
        # The battery is asked in A and V.
        allowed=tuple(amps*s16(data[VOLTAGE])/100 or None for amps in data[AMPS:AMPS+2])
        self.sample=Sample(monotonic(),data[RUN_MODE],data[LOCK]!=UNLOCKED,soc,watts,grid,sum(data[SOLAR:SOLAR+2]),
                           sum(s16(data[register]) for register in self.model.ac),u32(data,CAPACITY),allowed)
        return self.sample

    def recent(self):
        """The measurements of this cycle, or new ones."""
        if self.sample is None or monotonic()-self.sample.taken>SAMPLE_MAX_AGE_S: self.read()
        return self.sample

    def remote_mode(self):
        words=self.optional(self.inputs,REMOTE_MODE,1,'remote_mode')
        if words is None: self.unsupported(REMOTE_MODE)
        return words[0]

    def unsupported(self,address):
        self.fail('remote_mode',address,'This device cannot be controlled remotely','remote_control_unsupported')

    def check_firmware(self):
        """Refuse the control where the maker does not offer it: an older firmware, or a parallel system."""
        if self.controllable: return
        words=self.holdings(VERSIONS,VERSIONS_COUNT,'firmware')
        # Older firmware leaves the full version empty and gives its two parts apart.
        dsp=words[0] or words[4]*100+words[2]
        arm=words[1] or words[5]*100+words[8]
        if dsp<self.model.dsp or arm<self.model.arm: self.unsupported(VERSIONS)
        if self.optional(self.holdings,PARALLEL,1,'parallel_system') not in (None,[0]): self.unsupported(PARALLEL)
        self.controllable=True

    def send(self,address,value,stage):
        """Not for this device: ``remote`` and ``unlock`` are the only writes."""
        raise ValueError('This device takes no single settings')

    write=send

    def remote(self,mode,watts=0):
        """Send the whole block of the remote control: ``watts`` is the battery power, charging positive."""
        power=-watts & 0xFFFFFFFF
        words=[mode,1,0,0,0,0,DURATION_S if mode else 0,0,0,0,0,0,0,power & 0xFFFF,power>>16]
        self._request('remote_mode',REMOTE,len(words),lambda: self.client.send(REMOTE,words))

    def unlock(self):
        """Open the device for the remote control; it stays open until it is restarted."""
        def unlocked(): return self.inputs(LOCK,1,'lock_state')[0]==UNLOCKED
        if unlocked(): return
        # A refused password is not sent again.
        if self.password is not None and not self.refused:
            self._request('unlock',UNLOCK,1,lambda: self.client.send_single(UNLOCK,self.password))
            if any(unlocked() for _ in range(CONFIRM_READS)): return
            self.refused=True
        self.fail('lock_state',LOCK,'The device is locked','remote_control_locked')


class SolaxModbus(BatteryDriver):
    info=PluginInfo('solax_modbus','SolaX X1/X3-Hybrid G4 / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
        PluginField('unlock_password','Advanced password of the inverter','password',required=False,default=''),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # The maker marks every register it stores for good; these carry no mark.
    write_durability=WriteDurability(volatile=frozenset({'remote_mode','remote_power','remote_unlock'}))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        password=values['unlock_password'] or None
        if password is not None:
            if not (password.isascii() and password.isdigit() and len(password)<=4):
                raise PluginParameterError('The password has up to four digits','unlock_password')
            password=int(password)
        self.connection=SolaxConnection(values,password)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        # Without a meter of its own the plugin follows the demand control measures.
        self.uses_dispatch_context=not self.connection.grid
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=values['grid_charge_supported']
        # Mode and battery power in effect, when the device was last asked for its mode, and whether they are to charge
        # from the grid.
        self.sent=self.checked_at=None
        self.charging=False
        # How and since when the battery power does not follow; when a charge may be tried again.
        self.deviation=self.retry_at=None

    def _written_register(self,address,words):
        # The password is a secret: only that it was sent is reported.
        if address==UNLOCK: self.written('remote_unlock','***')
        elif words[0]==BATTERY_POWER: self.written('remote_power',-s32(words,13))
        else: self.written('remote_mode',words[0])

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
        self._watch(sample)
        values={'solar':sample.solar,'inverter_ac':sample.ac}
        if self.connection.grid:
            values.update(grid=sample.grid,house_total=house_consumption(sample.ac,sample.grid))
        def stamp(value): return None if value is None else now
        charge,discharge=(None,None) if sample.watts is None else (max(0,sample.watts),max(0,-sample.watts))
        return BatteryReading(sample.soc,charge,discharge,stamp(sample.soc),stamp(charge),stamp(discharge),
                              {key:Measurement(value,stamp(value)) for key,value in values.items()})

    def _maximum(self,sample):
        """Greatest charging and discharging power at present."""
        rated=self.connection.rated_w
        # A full battery reports no charging current; both directions are rated alike then.
        limits=[floor(min((watts for watts in (rated,own or other) if watts),default=0))
                for own,other in zip(sample.allowed,reversed(sample.allowed))]
        if not all(limits):
            self.connection.fail('power_limits',AMPS,'The device reports no power limits','power_limits_invalid',2)
        return tuple(limits)

    @plugin_operation('power_limits')
    def power_limits(self,states):
        return self._maximum(self.connection.recent())

    def nameplate(self):
        """Size and maximum powers of the battery and whether the inverter measures the grid."""
        try:
            sample=self.connection.read()
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            return BatteryNameplate(sample.capacity_wh or None,*self._maximum(sample),hybrid=True,
                                    grid_meter=True if sample.grid else None)
        finally: self.client.close()

    def _watch(self,sample):
        """Note since when the battery power does not follow the command."""
        kind=None
        if self.sent is not None and sample.watts is not None:
            mode,target=self.sent
            margin=max(EFFECT_MARGIN_W,abs(target)*EFFECT_SHARE)
            highest=inf if mode==PV_CHARGE else max(0,target)
            if not min(0,target)-margin<=sample.watts<=highest+margin:
                kind='opposite' if sample.watts*target<0 else 'excess'
            # A nearly full battery takes little power; that is no failure.
            elif self.charging and sample.watts<IDLE_W and sample.soc is not None and sample.soc<FULL_SOC: kind='idle'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _check_effect(self):
        """End the remote control of a battery that does not follow it."""
        if self.deviation is None or monotonic()-self.deviation[1]<PATIENCE_S[self.deviation[0]]: return
        if self._own_mode()!=self.sent[0]:
            # The device has ended it itself, e.g. after its own restart: that is not the battery's fault.
            self.sent=self.deviation=None
            return
        without_effect=self.deviation[0]=='idle'
        self._end()
        if without_effect: self._decline_charge('The battery does not follow the charging command')
        self.connection.fail('battery_power',POWER,'The battery does not follow the commands','battery_not_following')

    def _decline_charge(self,message):
        """Control holds the charge instead until the next attempt."""
        self.retry_at=monotonic()+RETRY_S
        raise GridChargeUnavailable(message)

    def _target(self,command,sample):
        """Mode of the remote control and battery power, charging positive, for a command."""
        most_charge,most_discharge=self._maximum(sample)
        charge=floor(min(most_charge,command.charge_w))
        if command.mode=='grid_charge': return BATTERY_POWER,charge
        discharge=0 if command.mode=='block_discharge' else floor(min(most_discharge,command.discharge_w))
        # A full battery takes no more in any case.
        free_charge=sample.soc==100 or charge>=FULL_SHARE*most_charge
        if free_charge and discharge>=FULL_SHARE*most_discharge: return OFF,0
        if discharge<STEP_W and free_charge: return PV_CHARGE,0
        if discharge<STEP_W and charge<STEP_W: return BATTERY_POWER,0
        demand=command.net_demand_w
        if demand is None:
            if sample.grid is None: raise DeviceReadError('The power at the grid connection is not known')
            demand=sample.grid-sample.watts
        return BATTERY_POWER,int(max(-discharge,min(charge,-demand)))

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or had no effect')
        connection=self.connection
        connection.identity()
        sample=connection.recent()
        if sample.soc is None or sample.watts is None:
            connection.fail('battery_power',BMS,'The battery is not connected','telemetry_missing')
        self._check_effect()
        if sample.run_mode==IDLE and not charging:
            # A sleeping device has nothing to limit. It is commanded once it is awake.
            if self.charging: self._end()
            return
        mode,watts=self._target(command,sample)
        if mode==OFF:
            if self.sent is not None or self.limits_held is not False: self._end()
            return
        # After its restart the device is locked again and has forgotten the remote control.
        if sample.locked: self.sent=None
        now=monotonic()
        before=self.sent
        renews=before is None or now-self.checked_at>=RENEW_S
        if not renews and mode==before[0] and abs(watts-before[1])<STEP_W: return
        present=self._own_mode() if renews else before[0]
        if before is None:
            connection.check_firmware()
            if sample.locked: connection.unlock()
        self.hold_limits(True)
        # Without an acknowledgement everything is sent and checked again.
        self.sent=None
        connection.remote(mode,watts)
        if mode!=present and not self._confirmed(mode):
            if charging and sample.run_mode==IDLE:
                self._end()
                self._decline_charge('The device sleeps and does not take the command')
            connection.fail('remote_mode',REMOTE_MODE,'The device does not take the mode','readback_mismatch')
        self.sent,self.charging=(mode,watts),charging
        # Not with every command: a power that follows the house would put the next check off for good.
        if renews: self.checked_at=now

    def _confirmed(self,mode):
        return any(self.connection.remote_mode()==mode for _ in range(CONFIRM_READS))

    def _own_mode(self):
        """The mode in the device; refused when another control has set it. One from before a restart is the own."""
        mode=self.connection.remote_mode()
        own=self.limits_held is not False if self.sent is None else mode in (self.sent[0],SELF_USE)
        if mode!=OFF and not own:
            # The release does not end it either.
            self.sent=None
            self.hold_limits(False)
            self.connection.fail('remote_mode',REMOTE_MODE,'Another control drives the battery','forcible_foreign')
        return mode

    def _end(self):
        """End the remote control: the device works as the user has set it again."""
        connection=self.connection
        self.sent=self.deviation=None
        self.charging=False
        if connection.remote_mode()!=OFF:
            connection.remote(OFF)
            if not self._confirmed(OFF):
                # A sleeping device takes no command; it ends the mode itself. The mark stays until that is seen.
                sample=connection.sample
                if sample is not None and sample.run_mode==IDLE: return
                connection.fail('remote_mode',REMOTE_MODE,'The remote control does not end','readback_mismatch')
        self.hold_limits(False)

    @plugin_operation('release')
    def _release(self,states):
        """End the remote control, also one from before a restart; without one nothing is written."""
        if self.sent is None and self.limits_held is False: return
        self.connection.identity()
        self._end()


PLUGINS=(SolaxModbus,)
