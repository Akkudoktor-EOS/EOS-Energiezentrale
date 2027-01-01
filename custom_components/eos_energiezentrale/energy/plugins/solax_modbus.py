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
power must follow, otherwise the remote control is ended. A radio module may show the mode late or answer with zeros
now and then: neither ends the control, and the remote control counts as given back only once the device shows it.

FC06 and FC16 reach different settings under the same address, and many are stored for good. So this plugin writes
two targets only: the whole block of the remote control (FC16) and the password that unlocks the device (FC06).
"""
from copy import deepcopy
from math import floor, inf
from time import monotonic
from typing import NamedTuple

from ._transport.falling import Falling
from ._transport.modbus_device import connection_fields, refused, supply_alone
from ._transport.modbus_late import (
    LATE_S, OFF, REFUSED_MOST_S, REFUSED_STEP_S, REPEAT_S, TRIES, FreeLimits, LateDevice, ShownCommand,
    report_end,
)
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, WriteDurability, bounded,
    house_consumption, parameters, plugin_operation,
)

# The maker asks for at least this long between two commands.
PAUSE_S = 1
# Holding registers: type of the inverter; versions of its firmware; rated output; meter (0) or current
# transformer (1) at the grid connection; role in a parallel system.
TYPE, VERSIONS, VERSIONS_COUNT, RATED, METER_KIND, PARALLEL = 0x0015, 0x007B, 9, 0x00BA, 0x0115, 0x0130
# Input registers, all but the last two in one block.
AC_X1, RUN_MODE, SOLAR, VOLTAGE, POWER, BMS, OFF_GRID = 0x02, 0x09, 0x0A, 0x14, 0x16, 0x17, 0x1A
SOC, AMPS, CAPACITY = 0x1C, 0x24, 0x26
EXPORT, LOCK, AC_X3, METER_STATE, REMOTE_MODE = 0x46, 0x54, (0x6C, 0x70, 0x74), 0xB8, 0x0100
# The two targets of a write: the password (FC06) and the block of the remote control (FC16).
UNLOCK, REMOTE = 0x0000, 0x007C


class Model(NamedTuple):
    """Registers of the AC power, length of the block of measurements, oldest firmware with remote control."""
    ac: tuple
    length: int
    dsp: int
    arm: int


MODELS = {0x0F: Model((AC_X1,), 0x55, 144, 141), 0x0E: Model(AC_X3, 0x75, 141, 140)}
# Modes of the remote control besides OFF: battery power as commanded; self-consumption, which the device may fall into
# when another mode has run out; charging from PV only, without discharging.
BATTERY_POWER, SELF_USE, PV_CHARGE = 4, 6, 7
# Run mode of a device that is asleep, as the battery is empty and there is no PV: no commands are taken then.
IDLE = 9
# What the run modes tell about the grid: normal, asleep, standby, under remote control and three by time of use; the
# check before backup operation; backup operation. Waiting, checking and failures do not tell.
SUPPLY = {**dict.fromkeys((2, IDLE, 10, 20, 21, 22, 23), 'grid'), 6: 'unknown', 7: 'backup'}
# The greatest power at the grid connection that counts as a measurement, as for the control.
GRID_MOST_W = 1000000
CONNECTED = UNLOCKED = 1

# The device ends the remote control after DURATION_S without a command; RENEW_S leaves two renewals to spare. The mode
# in the device is compared with the last command before every new one and until it is shown.
DURATION_S, RENEW_S = 180, 60
# Ended this often within this time by something else, the device is driven by another control.
ENDED_OFTEN, ENDED_S = 4, 600
# Measurements for a command are read again when they are older than this.
SAMPLE_MAX_AGE_S = 15
# Whether the meter still answers is asked this often.
METER_CHECK_S = 60
# Smaller changes of the battery power are not worth a command. Less power to charge with from the grid is: the grid
# connection may not give more.
STEP_W, LESS_W = 100, 10
# A battery that allows less than this at present is cold, full or empty: that is not its rating.
COLD_W = 2000
# The battery follows a command within about 15 s, but the measurements may be late, too. Not following it for longer
# ends the control: with more power than was asked for or in the other direction, or idle in a charge from the grid.
PATIENCE_S = {'excess': 150, 'idle': 180}
EFFECT_MARGIN_W, EFFECT_SHARE = 300, .1
# A charge is idle below half of its power, at most below this.
IDLE_W = 100
FULL_SOC = 95
# A charge from the grid that failed is tried again after this time, one the device has refused sooner.
RETRY_S = 900
# After this many failures in a row it is only tried a few times a day: a battery may be empty and in standby.
ATTEMPTS, SELDOM_S = 3, 6*3600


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


class SolaxConnection(LateDevice):
    def __init__(self,values,password):
        super().__init__(values,pause=PAUSE_S)
        self.password=password
        self.model=self.rated_w=self.sample=None
        # What the device has told about the grid last, and whether the last measurements did.
        self.supply,self.told=None,False
        self.controllable=self.grouped=False
        self.meter_checked=None

    def identify(self):
        self.controllable=False
        self.meter_checked=None
        kind=self.certain(self.holdings,TYPE,1,'identity')[0]
        # A device that was known before has only given an answer without content.
        if not kind: self.unread('identity',TYPE,1,'invalid_response' if self.model else 'device_identity')
        self.model=MODELS.get(kind)
        if self.model is None: self.fail('identity',TYPE,'Expected a SolaX X1- or X3-Hybrid G4','device_identity')
        self.rated_w=self.certain(self.holdings,RATED,1,'rated_power')[0]
        if not self.rated_w: self.unread('rated_power',RATED)

    def meter_answers(self):
        """False while the device has lost its meter; a current transformer has no such state."""
        if self.meter_checked is None or monotonic()-self.meter_checked>=METER_CHECK_S:
            state=self.certain(self.optional_inputs,METER_STATE,1,'meter_state')
            if state==[0] and self.optional_holdings(METER_KIND,1,'meter_kind')==[0]: return False
            self.meter_checked=monotonic()
        return True

    def read(self):
        self.diagnostics['failure']=None
        self.sample,self.told=None,False
        self.problems.clear()
        self.identity()
        data=self.certain(self.inputs,0,self.model.length,'telemetry')
        if not any(data): self.unread('telemetry',0,self.model.length)
        told='backup' if data[OFF_GRID] else SUPPLY.get(data[RUN_MODE])
        if told: self.supply,self.told=told,True
        soc=watts=grid=None
        if data[BMS]==CONNECTED:
            soc,watts=bounded(data[SOC],0,100),s16(data[POWER])
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,POWER)
        if self.grid:
            answers=self.meter_answers()
            if answers: grid=bounded(-s32(data,EXPORT),-GRID_MOST_W,GRID_MOST_W)
            if grid is None:
                for key in ('grid','house_total'): self.problem(key,EXPORT if answers else METER_STATE)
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
        words=self.certain(self.optional_inputs,REMOTE_MODE,1,'remote_mode')
        if words is None: self.unsupported(REMOTE_MODE)
        return words[0]

    def unsupported(self,address):
        self.fail('remote_mode',address,'This device cannot be controlled remotely','remote_control_unsupported')

    def check_firmware(self):
        """Refuse the control where the maker does not offer it: an older firmware, or a parallel system."""
        if self.controllable: return
        words=self.certain(self.holdings,VERSIONS,VERSIONS_COUNT,'firmware')
        if not any(words): self.unread('firmware',VERSIONS,VERSIONS_COUNT)
        # Older firmware leaves the full version empty and gives its two parts apart.
        dsp=words[0] or words[4]*100+words[2]
        arm=words[1] or words[5]*100+words[8]
        if dsp<self.model.dsp or arm<self.model.arm: self.unsupported(VERSIONS)
        parallel=self.certain(self.optional_holdings,PARALLEL,1,'parallel_system')
        # Once found it stays one: later zeros may be an answer without content.
        self.grouped=self.grouped or parallel not in (None,[0])
        if self.grouped: self.unsupported(PARALLEL)
        self.controllable=True

    def send(self,address,value,stage):
        """Not for this device: ``remote`` and ``unlock`` are the only writes."""
        raise ValueError('This device takes no single settings')

    write=send

    def remote(self,mode,watts=0):
        """Send the whole block of the remote control: ``watts`` is the battery power, charging positive."""
        power=-watts & 0xFFFFFFFF
        words=[mode,1,0,0,0,0,DURATION_S if mode else 0,0,0,0,0,0,0,power & 0xFFFF,power>>16]
        self._request('remote_mode',REMOTE,len(words),lambda: self.client.send(REMOTE,words),True)

    def unlock(self):
        """Send the password that opens the device for the remote control until it is restarted."""
        self._request('unlock',UNLOCK,1,lambda: self.client.send_single(UNLOCK,self.password),True)


class SolaxModbus(BatteryDriver):
    info=PluginInfo('solax_modbus','SolaX X1/X3-Hybrid G4 / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
        PluginField('unlock_password','Advanced password of the inverter','password',required=False,default=''),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # The power a vehicle needs from the battery and, without a meter of its own, the demand of the house.
    uses_dispatch_context=True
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
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=values['grid_charge_supported']
        # Mode and battery power of the last command, None while nothing of this plugin is in effect; when it was
        # acknowledged, None while that is open; whether it is to charge from the grid.
        self.order=self.sent_at=None
        self.charging=False
        self.limits=FreeLimits()
        # The modes sent, and when the one in the device was last compared with them; whether that was the one it may
        # fall into when another has run out.
        self.modes=ShownCommand()
        self.checked_at=None
        self.ran_out=False
        # When a remote control of this plugin was sent last, or after a restart, when the plugin first looked for one;
        # when something else has ended it.
        self.started_at=None
        self.ended=[]
        # Whether the one from before a restart was ended.
        self.former_ended=False
        # What the device told last about the grid, and when.
        self.supply=None
        # When the device took the password, when it refused it, and all times it was sent since the device took a
        # command.
        self.unlocked_at=None
        self.password_refused_at=-inf
        self.passwords=[]
        # How and since when the battery does not follow the command, and whether that was repeated; when a charge may
        # be tried again.
        self.deviation=self.retry_at=None
        self.repeated=False
        self.falling=Falling()
        # Refusals of a charge, and charges without effect, one after the other.
        self.refusals=self.failures=0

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
        return (self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)
                and not self._takes_nothing(self.connection.sample))

    def _takes_nothing(self,sample):
        """Whether the battery cannot be charged at the moment, e.g. in the cold. That is no failed attempt: it is
        charged as soon as it takes something. A nearly full one is no failure."""
        if sample is None: return False
        charge,discharge=sample.allowed
        return bool(discharge) and not charge and (sample.soc or 0)<FULL_SOC

    def close(self):
        self.client.close()

    def _read(self,states,now):
        try: sample=self.connection.read()
        except OSError as error: return supply_alone(self,error,self._supply(now),now)
        self._watch(sample)
        if self.order is None and self.started_at is not None and self.limits_held is not False:
            try: self._settle()
            except OSError:
                # The measurements are complete; the mode is asked again with the next ones.
                self.connection.diagnostics['failure']=None
                if self.limits_held is not False: report_end(self,self._over())
        values={'solar':sample.solar,'inverter_ac':sample.ac}
        if self.connection.grid:
            values.update(grid=sample.grid,house_total=house_consumption(sample.ac,sample.grid))
        def stamp(value): return None if value is None else now
        charge,discharge=(None,None) if sample.watts is None else (max(0,sample.watts),max(0,-sample.watts))
        return BatteryReading(sample.soc,charge,discharge,stamp(sample.soc),stamp(charge),stamp(discharge),
                              {key:Measurement(value,stamp(value)) for key,value in values.items()},self._supply(now))

    def _supply(self,now):
        """What the device has told about the grid last. One that it does not repeat becomes unknown to the control,
        which pauses then: waiting, checking and failures may also mean that the grid is gone."""
        told=self.connection.supply
        if told and (self.connection.told or self.supply is None or self.supply.mode!=told):
            self.supply=PowerSupplyReading(told,now)
        return self.supply

    def _maximum(self,sample):
        """Greatest charging and discharging power, by what the battery allows in either direction."""
        rated=self.connection.rated_w
        # A full battery reports no charging current; both directions are rated alike then.
        return tuple(max(1,floor(min(rated,own or other or rated)))
                     for own,other in zip(sample.allowed,reversed(sample.allowed)))

    def _possible(self,sample):
        """Charging and discharging power the battery really takes and gives at present: none in a direction that it
        does not allow while it allows the other, and no discharging while the device is asleep."""
        charge,discharge=sample.allowed
        most_charge,most_discharge=self._maximum(sample)
        return (most_charge if charge or not discharge else 0,
                most_discharge if (discharge or not charge) and sample.run_mode!=IDLE else 0)

    @plugin_operation('power_limits')
    def power_limits(self,states):
        return self._possible(self.connection.recent())

    def nameplate(self):
        """Size and maximum powers of the battery and whether the inverter measures the grid."""
        try:
            sample=self.connection.read()
            # What the battery allows at the moment falls when it is cold, full or empty, but not for both directions
            # alike: the larger one is closest to its rating.
            power=max(self._maximum(sample))
            if power<COLD_W: power=None
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            return BatteryNameplate(sample.capacity_wh or None,power,power,hybrid=True,
                                    grid_meter=True if sample.grid else None)
        finally: self.client.close()

    def _watch(self,sample):
        """Note since when the battery power does not follow the command."""
        if not sample.locked: self.unlocked_at=None
        kind=None
        if self.order is not None and sample.watts is not None:
            (mode,target),watts=self.order,sample.watts
            margin=max(EFFECT_MARGIN_W,abs(target)*EFFECT_SHARE)
            highest=inf if mode==PV_CHARGE else max(0,target)
            if not min(0,target)-margin<=watts<=highest+margin: kind='excess'
            elif self.charging and watts<min(IDLE_W,target/2):
                # A nearly full battery takes little power; that is no failure.
                if sample.soc is not None and sample.soc<FULL_SOC: kind='idle'
            elif self.charging: self.failures=0
        if self.deviation is None or self.deviation[0]!=kind:
            self.deviation,self.repeated=(kind,monotonic()),False
            if kind=='excess': self.falling.start(sample.watts)
        # Some inverters take minutes to come down.
        elif kind=='excess' and self.falling.goes_on(sample.watts): self.deviation=(kind,monotonic())

    def _check_effect(self,charging):
        """End the remote control of a battery that does not follow it."""
        # One that was not renewed in time has ended by itself: the battery need not follow it.
        if self.started_at is not None and monotonic()-self.started_at>=DURATION_S: self.deviation=None
        kind,since=self.deviation or (None,0)
        # A charge that is over needs no effect.
        if kind is None or monotonic()-since<REPEAT_S or kind=='idle' and not charging: return
        # The command may be lost although it was acknowledged. It is repeated before the battery is blamed.
        if not self.repeated: self.sent_at,self.repeated=None,True
        if monotonic()-since<PATIENCE_S[kind]: return
        # A command that is not shown is not the battery's fault: the device has not taken it, or something else has
        # ended it.
        if self._compare()!='shown': return
        # What was sent before is ended first, so that nothing is in effect when the charge is declined.
        self._end()
        if kind=='idle': self._decline_charge('The battery does not follow the charging command')
        self.connection.fail('battery_power',POWER,'The battery does not follow the commands','battery_not_following')

    def _decline_charge(self,message,failed=True):
        """Control holds the charge instead until the next attempt: soon after a refusal, later after one that
        failed, and less and less often."""
        if failed:
            self.failures+=1
            seconds=RETRY_S if self.failures<ATTEMPTS else SELDOM_S
        else:
            self.refusals+=1
            seconds=min(REFUSED_MOST_S,self.refusals*REFUSED_STEP_S)
        self.retry_at=monotonic()+seconds
        raise GridChargeUnavailable(message)

    def _target(self,command,sample):
        """Mode of the remote control and battery power, charging positive, for a command."""
        most_charge,most_discharge=self._maximum(sample)
        # A vehicle must not start on a support that will not come.
        support=self._possible(sample)[1] if command.mode=='limits' else 0
        if support<command.required_discharge_w: raise ValueError('The battery cannot support the vehicle')
        charge=floor(min(most_charge,command.charge_w))
        if command.mode=='grid_charge': return BATTERY_POWER,charge
        discharge=0 if command.mode=='block_discharge' else floor(min(most_discharge,command.discharge_w))
        # A full battery takes no more in any case.
        free_charge=self.limits.free('charge',command.charge_w,most_charge) or sample.soc==100
        free_discharge=self.limits.free('discharge',discharge and command.discharge_w,most_discharge)
        if free_charge and free_discharge: return OFF,0
        if discharge<STEP_W and free_charge: return PV_CHARGE,0
        if discharge<STEP_W and charge<STEP_W: return BATTERY_POWER,0
        # The own meter is measured together with the battery and never older than that.
        demand=command.net_demand_w if sample.grid is None else sample.grid-sample.watts
        if demand is None: self.connection.unread('grid_power',EXPORT)
        return BATTERY_POWER,int(max(-discharge,min(charge,-demand)))

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or had no effect')
        connection=self.connection
        connection.identity()
        self._after_gap()
        sample=connection.recent()
        # The battery may be connected again soon.
        if sample.soc is None or sample.watts is None: connection.unread('battery_power',BMS)
        # After its restart the device is locked again and has forgotten the remote control. The lock alone may be an
        # old value from before the password.
        if sample.locked and self.order is not None and self._compare()=='ended':
            self.unlocked_at=None
            self._ended()
        if charging and self._takes_nothing(sample): raise GridChargeUnavailable('The battery takes nothing now')
        self._check_effect(charging)
        mode,watts=self._target(command,sample)
        if mode==OFF:
            if self._give_back() is False: self._wait()
            return
        if sample.run_mode==IDLE and not charging:
            # A sleeping device has nothing to limit. It is commanded once it is awake.
            if self.charging: self._give_back()
            return
        self._command(mode,watts,charging,sample)

    def _command(self,mode,watts,charging,sample):
        """Send mode and battery power if they are new, due, or not shown yet."""
        self._check_device()
        if self._former_runs(): self._wait()
        now=monotonic()
        renews=self.order is None or self.sent_at is None
        due=renews or now-self.sent_at>=RENEW_S
        changes=self.order is None or self._changes(mode,watts,charging)
        # Another control may have taken over since the last command: that is looked up before anything is written.
        if due or changes or not self.modes.shown:
            state=self._compare()
            if self.order is None: report_end(self,False)
            elif state=='ended': self._ended()
            elif state=='stuck' and mode==self.modes.last: self._not_taken(charging)
            renews=renews or state=='late' and now-self.sent_at>=REPEAT_S
        self._unlock(sample.locked,self.order is not None and (renews or due and not self.modes.shown))
        if not (renews or due or changes): return
        # The modes sent are kept with the mark: after a restart another one is that of another control.
        self.hold_limits(True,{**self.held_settings,f'mode_{mode}':mode})
        before=self.order,self.sent_at,self.started_at,self.charging,deepcopy(self.modes)
        self.modes.add(mode)
        # Without an acknowledgement it may be in effect all the same; it is sent again.
        self.order,self.sent_at,self.started_at,self.charging=(mode,watts),None,now,charging
        try: self.connection.remote(mode,watts)
        except ModbusError as error:
            if refused(error):
                # The one before is still in effect.
                self.order,self.sent_at,self.started_at,self.charging,self.modes=before
                if charging: self._decline_charge('The device refuses the charging command',False)
            raise
        self.sent_at=now
        if charging: self.refusals=0
        if not self.modes.shown: self._compare()

    def _not_taken(self,charging):
        """A mode the device has not taken for so long is not sent any more: it might still take it when refused
        here."""
        if charging: self._decline_charge('The device does not take the charging command')
        self.connection.fail('remote_mode',REMOTE_MODE,'The device does not take the mode','readback_mismatch')

    def _changes(self,mode,watts,charging):
        """Whether a command differs enough from the last one to be sent."""
        before=self.order[1]
        return mode!=self.order[0] or abs(watts-before)>=(LESS_W if charging and watts<before else STEP_W)

    def _mode(self):
        """The mode in the device; the one it may fall into when another has run out counts as off."""
        mode=self.connection.remote_mode()
        self.checked_at=monotonic()
        self.ran_out=mode==SELF_USE and self.limits_held is not False
        return OFF if self.ran_out else mode

    def _compare(self):
        """Compare the mode in the device with the last one sent (``ShownCommand.judge``); refuse another control."""
        state=self.modes.judge(self._mode())
        if state=='foreign': self._foreign()
        # Only the right password makes the device take a mode.
        if state=='shown' and self.modes.last!=OFF: self.passwords.clear()
        return state

    def _foreign(self):
        """Refuse to command a battery that something else drives; the release does not end that either."""
        self.modes=ShownCommand()
        self.order=self.deviation=None
        self.charging=False
        # Nothing of this plugin is waited for any more.
        self.started_at=-inf
        self.ended.clear()
        report_end(self,False)
        self.hold_limits(False)
        self.connection.fail('remote_mode',REMOTE_MODE,'Another control drives the battery','forcible_foreign')

    def _check_device(self):
        """Before anything is written: a device that was identified anew may be another one, or work differently now."""
        try: self.connection.check_firmware()
        except ModbusError as error:
            # What still runs there ends by itself; the mark stays until the device shows that.
            if error.reason=='remote_control_unsupported' and self.order is not None: self._forget()
            raise

    def _wait(self):
        """Nothing is sent while a former remote control may still run, so the command is not confirmed either: control
        pauses instead of setting other storages against this one."""
        self.connection.fail('remote_mode',REMOTE_MODE,'A former remote control may still run','former_command')

    def _after_gap(self):
        """After a time in which the own command has run out and can no longer be shown, start as after a restart."""
        if self._over() and self.modes.last is not None:
            # After an end that the device has acknowledged, what still runs is of another control.
            self.former_ended=self.modes.last==OFF and self.sent_at is not None
            self.modes=ShownCommand()
            self.order=None
            self.charging=False

    def _former_runs(self):
        """After a restart of Home Assistant or a long gap: True while a remote control from before may still run.

        One in a mode that this plugin has sent is ended once, however long it has been running: something else may
        have kept it going. Without the modes sent, e.g. under a new address, nobody knows whose it is: it is neither
        taken over nor ended, as the own ends by itself after its duration. What then still runs is of another
        control, as is a mode this plugin has not sent.
        """
        if self.modes.last is not None: return False
        # Its time counts from here even if the mode cannot be read.
        if self.started_at is None: self.started_at=monotonic()
        mode,former=self._mode(),self.held_settings.values()
        if mode!=OFF:
            # Without them it may be any mode of this plugin.
            if mode not in (former or (BATTERY_POWER,PV_CHARGE)): self._foreign()
            if former and not self.former_ended:
                self._check_device()
                self.connection.remote(OFF)
                self.former_ended,self.started_at=True,monotonic()
                mode=self._mode()
            elif self._over(): self._foreign()
        if mode!=OFF:
            # Marked from here on, the mode it may leave behind is ended, too.
            if self.limits_held is False: self.hold_limits(True)
            return True
        # One that was started just before the restart may be shown late.
        if self.limits_held is not False and not self._over(): self.modes.expect(former)
        self.modes.add(OFF)
        return False

    def _forget(self):
        """Nothing of this plugin is to be in effect any more; the device may still show it."""
        self.modes.add(OFF)
        self.order=self.deviation=None
        self.charging=False
        self.checked_at=self.sent_at=monotonic()

    def _unlock(self,locked,repeats):
        """Send the password to a locked device, and to any other with a repeated command: after a restart it is locked
        again, and may only show that late.

        Until the device takes a command, the password is sent only TRIES times in RETRY_S: a device may lock out
        whoever sends a wrong one more often.
        """
        now=monotonic()
        since=inf if self.unlocked_at is None else now-self.unlocked_at
        # The lock may be shown from before the password.
        if since<LATE_S if locked else not repeats: return
        self.passwords=[sent for sent in self.passwords if now-sent<RETRY_S]
        left=self.connection.password is not None and len(self.passwords)<TRIES
        if locked:
            last,refused_at=max(self.passwords,default=-inf),self.password_refused_at
            if not left or since<RETRY_S:
                if now-last<LATE_S and last!=refused_at: return
                self.connection.fail('lock_state',LOCK,'The device is locked','remote_control_locked')
            # Perhaps it was only starting.
            if now-refused_at<(REPEAT_S if len(self.passwords)==1 else RENEW_S):
                self.connection.unread('lock_state',LOCK)
        if not left: return
        self.passwords.append(now)
        try: self.connection.unlock()
        except OSError:
            self.password_refused_at=now
            if locked: raise
        else: self.unlocked_at=now

    def _ended(self):
        """The device has ended the remote control itself, or something else has."""
        now=monotonic()
        self.ended=[since for since in self.ended if now-since<ENDED_S]+[now]
        if len(self.ended)>=ENDED_OFTEN: self._foreign()
        # The command is sent once more.
        self.sent_at=None

    def _end(self):
        """End the remote control: the device works as the user has set it again."""
        self._check_device()
        # Without an acknowledgement the end may be in effect all the same; the next command starts anew.
        self.sent_at=None
        # Not skipped because the device shows no mode: that may be late.
        self.connection.remote(OFF)
        self._forget()
        self._settle()

    def _settle(self):
        """Clear the mark once the device shows that the remote control is off, and not only an old value.

        Until that is sure, the end is repeated a few times. After its duration the remote control should be over in
        any case; a device that goes on showing it is reported.
        """
        if self._former_runs(): return
        now,over=monotonic(),self._over()
        if (self.modes.taken or over) and now-self.checked_at<REPEAT_S: return
        # A command that has run out leaves a mode behind which only the end clears.
        ended=self._compare()=='shown' and not self.ran_out
        report_end(self,over and not ended)
        if self.modes.shown and ended: self.hold_limits(False)
        elif self.modes.times<=TRIES and now-(self.sent_at or 0)>=REPEAT_S:
            self._check_device()
            self.connection.remote(OFF)
            # One without an acknowledgement does not count.
            self.modes.add(OFF)
            self.sent_at=now

    def _over(self):
        """Whether an own remote control should be over and shown as such in any case."""
        return self.started_at is not None and monotonic()-self.started_at>=DURATION_S+LATE_S

    @plugin_operation('release')
    def _release(self,states):
        self._give_back()

    def _give_back(self):
        """End the remote control. Without one nothing is written; False while one from before a restart may still
        run."""
        # An end the device has not acknowledged is none.
        ended=self.modes.last==OFF and self.sent_at is not None
        if self.order is None and (ended or self.limits_held is False): return
        self.connection.identity()
        self._after_gap()
        if self._former_runs(): return False
        # Another control that has taken over is not ended. Without an answer the end is sent all the same.
        try: self._compare()
        except OSError as error:
            if getattr(error,'reason',None)=='forcible_foreign': raise
        self._end()


PLUGINS=(SolaxModbus,)
