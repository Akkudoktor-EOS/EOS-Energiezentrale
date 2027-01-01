"""Sigenergy plants with a battery (SigenStor, Sigen Hybrid) over Modbus TCP.

Register numbers, units and signs are those of the "Sigenergy Modbus Protocol" V2.10 of the maker; the number
is the address on the wire, numbers of 32 bits have their high word first. Address 247 reads and commands the
whole plant. How the settings act follows the measurements collected under the MIT licence in
https://github.com/TypQxQ/Sigenergy-Local-Modbus and https://github.com/wattmatters/ha-sigenergy-automations.

Control (off by default) leaves the operating mode chosen by the user alone and only lowers the two limits for
charging and discharging. They act in every mode once "power limit global enable" (40162) is on, which only recent
firmware has; without it control is refused. Charging from the grid (off by default as well) needs "Remote EMS".
The plant returns from that to self-consumption, never to another mode, so it is only used in self-consumption.

Nothing expires in the device: the last command stays when Home Assistant fails, also a charge from the grid, which
then goes on up to the upper limit of the state of charge. What the device had before is therefore remembered across
a restart, and what is left of an own command is ended first.
"""
from math import floor, inf
from time import monotonic

from ._transport.group_share import allowed, with_room
from ._transport.kept_charge import ChargeSettings
from ._transport.kept_settings import LATE_S
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement,
    PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters, plugin_operation,
)

# Input registers: a block of measurements from the operating mode to the battery power; state of the plant; ratings of
# the battery.
STATUS, STATUS_COUNT = 30003, 36
MODE, GRID_SENSOR, GRID, GRID_STATE, LEVEL, AC_POWER, PV_POWER, BATTERY_POWER = (
    30003, 30004, 30005, 30009, 30014, 30031, 30035, 30037)
PLANT_STATE, RATED_POWER, CAPACITY, HIGHEST_SOC = 30051, 30068, 30083, 30085
# Largest charging and discharging power the battery allows at the moment.
ALLOWED = 30047
# States of the plant in which it takes no new command: fault, shut down, abnormal surroundings.
FAULTS = (2, 3, 7)
# Holding registers: Remote EMS on or off and its mode; limits of the battery in W; limits in every mode on or off.
REMOTE, REMOTE_MODE, MAX_CHARGE, MAX_DISCHARGE, LIMITS_ACTIVE = 40029, 40031, 40032, 40034, 40162
SETTINGS = {REMOTE:'remote_mode',REMOTE_MODE:'operating_mode',MAX_DISCHARGE:'max_discharge_power',
            MAX_CHARGE:'max_charge_power',LIMITS_ACTIVE:'limits_active'}
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
# Operating modes of the plant that control leaves in place, and the one under Remote EMS.
SELF_CONSUMPTION, REMOTE_EMS = 0, 7
USER_MODES = (SELF_CONSUMPTION, 1, 2)  # AI and time of use
# Modes of Remote EMS: self-consumption; charge, from PV first and the rest from the grid.
RELEASED, CHARGE = 2, 4
# All this plugin ever writes; the limits take 0 W up to their rating. Any other register or mode is refused here:
# raising the lower limit of the state of charge (40046-40048) took the backup power from a house, 40000 and 40500
# switch the plant off, 40001 to 40025 and 40030 command fixed powers, 40042 and 40044 limit the inverter, 40051 to
# 40068 belong to the grid code. Mode 1 ignores the import limit, mode 6 cuts the PV power.
WRITABLE = {REMOTE:(0,1),REMOTE_MODE:(RELEASED,CHARGE),LIMITS_ACTIVE:(0,1)}

# Time the device needs between two requests (V2.9; V2.10 is content with a tenth).
PAUSE_S = 1
# A written value shows late, the operating mode after about 5 s; behind a data logger it can take five minutes. What
# the device shows counts after this time.
SETTLE_S = 360
# A charge from the grid is only switched on once the device shows its power and mode: looked at this often.
READBACKS = 5
# Smaller changes of a limit or of the charging power are not worth a write. A limit below blocks the battery: without
# effect it counts as not set.
STEP_W = 100
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up and tried again after a pause; after this many in a row only a few
# times a day (LATE_S): a plant in standby with an empty battery does not charge, but one that is awake later does.
START_S = 180
RETRY_S = 900
ATTEMPTS = 3
IDLE_W = 100
NEARLY_FULL = 5


def u32(words,offset=0):
    return words[offset]<<16 | words[offset+1]


def s32(words,offset=0):
    return register_value(words[offset:offset+2])


class SigenergyConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        self.capacity_wh=self.rated=None
        # Operating mode; whether the house has the grid, as told by the last look and as told last at all.
        self.mode=self.told=self.supply=None
        # First registers of the blocks the device has answered, and whether it has shown that it takes limits.
        self.answered,self.limitable=set(),False
        # Battery power, state of charge and power from the grid measured last, and when.
        self.battery,self.import_w,self.measured_at=(None,None),0,-inf

    def inputs(self,address,count,stage): return self._ask(super().inputs,address,count,stage)

    def holdings(self,address,count,stage): return self._ask(super().holdings,address,count,stage)

    def _ask(self,read,address,count,stage):
        """What the device refuses after it has told it before, e.g. without its battery, it may tell again."""
        try: words=read(address,count,stage)
        except ModbusError as error:
            if error.exception_code is None or address not in self.answered: raise
            raise ModbusReadError(str(error),reason='invalid_response') from error
        self.answered.add(address)
        return words

    def solid(self,read,address,count,stage):
        """A block whose zeros only count when the device answers them twice: a busy one gives empty answers."""
        words=self.optional(read,address,count,stage)
        return words if words is None or any(words) else read(address,count,stage)

    def identify(self):
        self.mode,self.measured_at=None,-inf
        energy=self.solid(self.inputs,CAPACITY,2,'identity')
        capacity=0 if energy is None else u32(energy)*10
        if not 0<capacity<=10000000:
            # A busy device answers everything with zeros; a plant without a battery only this. One that had a battery
            # has lost its connection.
            if self.capacity_wh or energy is not None and not any(self.inputs(STATUS,STATUS_COUNT,'identity')):
                self.unread('identity',CAPACITY,2)
            self.fail('identity',CAPACITY,'Expected a Sigenergy plant with a battery','device_identity',2)
        self.capacity_wh=capacity
        self._rate()

    def _rate(self):
        """Ask for the rated powers; False for an empty answer."""
        powers=self.solid(self.inputs,RATED_POWER,4,'battery_ratings')
        # One that is missing now is still the former one.
        self.rated=tuple(value if 0<value<=1000000 else before for value,before in zip(
            (u32(powers or [0]*4),u32(powers or [0]*4,2)),self.rated or (None,None)))
        return powers is None or any(powers)

    def ratings(self):
        """Rated power of the battery (charge W, discharge W)."""
        if None in self.rated and not self._rate(): self.unread('power_limits',RATED_POWER,4)
        if None in self.rated:
            self.fail('power_limits',RATED_POWER,'The battery reports no rated power','power_limits_invalid',4)
        return self.rated

    def telemetry(self):
        data=self.inputs(STATUS,STATUS_COUNT,'telemetry')
        if not any(data): self.unread('telemetry',STATUS,STATUS_COUNT)
        self.mode=data[MODE-STATUS]
        self.told={0:'grid',1:'backup',2:'backup'}.get(data[GRID_STATE-STATUS])
        self.supply=self.told or self.supply
        self.battery=(bounded(s32(data,BATTERY_POWER-STATUS),-1000000,1000000),bounded(data[LEVEL-STATUS]/10,0,100))
        self.import_w=s32(data,GRID-STATUS) if data[GRID_SENSOR-STATUS]==1 else 0
        self.measured_at=monotonic()
        return data

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        data=self.telemetry()
        watts,soc=self.battery
        solar=bounded(s32(data,PV_POWER-STATUS),0,1000000)
        ac=bounded(s32(data,AC_POWER-STATUS),-1000000,1000000)
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=bounded(s32(data,GRID-STATUS),-1000000,1000000) if data[GRID_SENSOR-STATUS]==1 else None
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if grid is None: self.problem('grid',GRID,2,45)
            if house is None:
                missing=ac is None or grid is None
                self.problem('house_total',AC_POWER,2,reason='not_reported' if missing else 'out_of_range')
        if solar is None: self.problem('solar',PV_POWER,2,45)
        if ac is None: self.problem('inverter_ac',AC_POWER,2)
        if soc is None: self.problem('battery_soc',LEVEL)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,BATTERY_POWER,2)
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def check_supply(self):
        if self.supply=='backup':
            self.fail('grid_state',GRID_STATE,'The house runs on backup power','backup_operation')

    def takes_nothing(self):
        """Whether the battery allows no charging at the moment. 0 W for both is no reading."""
        powers=self.solid(self.inputs,ALLOWED,4,'battery_ratings') or [0]*4
        return u32(powers)==0 and u32(powers,2)>0

    def check_state(self):
        state=self.solid(self.inputs,PLANT_STATE,1,'plant_state')
        if state is not None and state[0] in FAULTS:
            self.fail('plant_state',PLANT_STATE,'The plant reports a fault','storage_fault')

    def settings(self):
        """The settings as the device shows them (register -> value)."""
        block=self.solid(self.holdings,REMOTE,7,'operating_mode')
        active=self.solid(self.holdings,LIMITS_ACTIVE,1,'limits_active')
        if self.limitable and active[0] not in (0,1): self.unread('limits_active',LIMITS_ACTIVE)
        if block is None or active is None or active[0] not in (0,1):
            self.fail('limits_active',LIMITS_ACTIVE,'The device cannot limit its battery','limits_unsupported')
        self.limitable=True
        return {REMOTE:block[0],REMOTE_MODE:block[2],MAX_CHARGE:u32(block,3),MAX_DISCHARGE:u32(block,5),
                LIMITS_ACTIVE:active[0]}

    def command(self,address,value):
        """Write one setting; only the device's acknowledgement counts, it shows a new value late."""
        if address in LIMITS: allowed=0<=value<=self.ratings()[LIMITS.index(address)]
        else: allowed=value in WRITABLE.get(address,())
        if not allowed: raise ValueError(f'Register {address} must not be set to this value')
        stage=SETTINGS[address]
        if address not in LIMITS: return self.send(address,value,stage)
        self._request(stage,address,2,lambda: self.client.send(address,[value>>16,value & 0xFFFF]))


class SigenergySettings(ChargeSettings):
    """What this plugin changes: the limits of the battery, and Remote EMS for a charge."""
    # The order in which they are written: the end of a charge and the block of the discharge come first.
    SETTINGS={address:SETTINGS[address] for address in (REMOTE,MAX_DISCHARGE,MAX_CHARGE,LIMITS_ACTIVE)}
    RANGES={REMOTE:range(2),LIMITS_ACTIVE:range(2),**dict.fromkeys(LIMITS,range(1<<32))}
    SWITCH,CHARGING,CHARGES,LIMIT,POWERS=REMOTE,1,(REMOTE,),MAX_CHARGE,(MAX_CHARGE,)
    STAGE='battery_limits'
    SETTLE_S=SETTLE_S

    # Mode of Remote EMS as last shown.
    mode=None

    def valid(self,own):
        # A charge that nobody remembers is not the user's.
        return own[REMOTE]==0

    def read(self,since):
        connection=self.connection
        if connection.measured_at<since:
            try: connection.telemetry()
            except ModbusError: pass  # Without it a charge can still be lowered and ended.
        shown=connection.settings()
        self.mode=shown.pop(REMOTE_MODE)
        # The operating mode tells as well that a charge has not ended.
        shown[REMOTE]=int(shown[REMOTE]==1 or connection.mode==REMOTE_EMS)
        self.look(shown[REMOTE]==1)
        # 0xFFFFFFFF, "not set", is outside of what the device takes back.
        return {**shown,**{address:min(shown[address],most) for address,most in zip(LIMITS,connection.ratings())}}

    def prepare(self):
        """Remote EMS would act with the power and the mode it had before, until the device has taken the new ones.

        The device shows values in the order in which they came into effect. Once the mode is seen to change, neither
        the power nor the switch shown is one of an earlier charge.
        """
        if self.mode==CHARGE:
            self.connection.command(REMOTE_MODE,RELEASED)
            self._await(lambda shown: shown[REMOTE_MODE]!=CHARGE)
        self.connection.command(REMOTE_MODE,CHARGE)
        try: self._await(lambda shown: shown[REMOTE_MODE]==CHARGE and shown[MAX_CHARGE]==self.settings[MAX_CHARGE].sent)
        except ModbusError as error:
            self._release_mode()
            raise error

    def _await(self,arrived):
        for _ in range(READBACKS):
            if arrived(self.connection.settings()): return
        self.connection.fail(SETTINGS[REMOTE_MODE],REMOTE_MODE,'The device does not show the setting',
                             'readback_mismatch')

    def _release_mode(self):
        """Ends a charge as well, but the switch is what counts, whatever becomes of this."""
        try: self.connection.command(REMOTE_MODE,RELEASED)
        except ModbusError: pass

    def put(self,words):
        (address,word),=words.items()
        if (address,word)==(REMOTE,0): self._release_mode()
        try: self.connection.command(address,word)
        except ModbusError as error:
            if (address,word)==(REMOTE,1) and refused(error): self._release_mode()
            raise
        if (address,word)==(REMOTE,1):
            # Once the device has shown the charge, its end can be told from what it showed before.
            for _ in range(READBACKS):
                if self.seen: break
                self.read(inf)

    def declined(self,error):
        return refused(error)

    def possible(self,address,word,own):
        return word<=self.driver.caps(own)[address] if address in LIMITS else word==1

    def device(self,since):
        self.connection.identity()
        self.check_access(since)

    def blocked(self,shown):
        return next((address for address in LIMITS if shown[LIMITS_ACTIVE] and shown[address]<STEP_W),None)

    def fill(self,check):
        """Limits without effect that would block the battery as soon as they had one count as not set."""
        if self.driver.limits_held is not False and self._usable(): return
        shown=self._shown(self.lately())
        if min(shown[address] for address in LIMITS)>=STEP_W: return
        check(self.began,True)
        shown=self._shown(self.began)
        if shown[LIMITS_ACTIVE]: return
        self.settings={}
        self.driver.hold_limits(True,{self.SETTINGS[address]:word for address,word in
                                      {**shown,**self.driver.caps(shown)}.items()})

    def check_access(self,since):
        """What another control has set is never written over, and what nobody can tell is left as it is."""
        # What is remembered of another plant may be more than this one takes.
        self.RANGES={**self.RANGES,**{address:range(most+1) for address,most in zip(LIMITS,self.connection.ratings())}}
        shown=self._shown(since)
        self.taken=False
        if not shown[REMOTE]: return
        if self.driver.limits_held is not False and not self._usable():
            self.connection.fail(SETTINGS[REMOTE_MODE],REMOTE_MODE,'Unknown whose charge is running',
                                 'battery_limits_invalid')
        if self.charge and self.mode in WRITABLE[REMOTE_MODE] and self.known(MAX_CHARGE,shown[MAX_CHARGE]): return
        self.foreign()
        self.connection.fail(SETTINGS[REMOTE_MODE],REMOTE_MODE,'The battery is driven by another control',
                             'forcible_foreign')


class SigenergyModbus(BatteryDriver):
    info=PluginInfo('sigenergy_modbus','Sigenergy plant / Modbus TCP','battery')
    configuration=connection_fields(247)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=SigenergyConnection(values)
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
        self.limits=SigenergySettings(self,self.connection)
        # Whether the house has the grid and when the device told that last.
        self.supply=None
        # Since when a charge has no effect; attempts without one, and when the next is allowed.
        self.idle_since=None
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        self.written(SETTINGS[address],register_value(words))

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return (self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)
                and (self.connection.mode in (None,SELF_CONSUMPTION)
                     or self.limits.charge and self.connection.mode==REMOTE_EMS))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        mode=self.connection.mode
        try: soc,watts,measurements=self.connection.read(now)
        except OSError:
            self.limits.confirm(now)
            raise
        # Remote EMS may have begun or ended.
        if self.connection.mode!=mode: self.limits.shown=None
        self._watch()
        self.limits.confirm(now)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        # A state that disappears is not told again and again: the last one grows old.
        if self.connection.told: self.supply=PowerSupplyReading(self.connection.told,now)
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=self.supply)

    def nameplate(self):
        """Size and rated powers of the battery and whether a sensor measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            sensor=connection.inputs(GRID_SENSOR,1,'grid')[0]
            return BatteryNameplate(connection.capacity_wh,*connection.rated,hybrid=True,
                                    grid_meter=True if connection.grid and sensor==1 else None)
        finally: self.client.close()

    def caps(self,own):
        """What the battery may do at most with these settings (register -> W)."""
        return {address:own[address] if own[LIMITS_ACTIVE] and STEP_W<=own[address]<=most else most
                for address,most in zip(LIMITS,self.connection.ratings())}

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        self.connection.ratings()
        return tuple(self.caps(self.limits.users()).values())

    @property
    def charging(self):
        """Power of the running charge from the grid as last acknowledged (W); None without one."""
        return self.limits.settings[MAX_CHARGE].sent if self.limits.on else None

    def _watch(self):
        """Note since when the battery power does not follow the command."""
        limits,charging,watts=self.limits,self.charging,self.connection.battery[0]
        # Without a value nothing is known, neither good nor bad.
        if watts is None: return
        excess=follows=False
        if charging is not None:
            excess=watts>charging+EFFECT_MARGIN_W
            follows=not excess and watts>=min(IDLE_W,charging/2)
            if follows: self.failures=0
        elif not limits.returned():
            # Without Remote EMS nothing is charged from the grid: then a charge has not ended.
            goes_on=not limits.ended() and min(watts,self.connection.import_w)>EFFECT_MARGIN_W
            excess=goes_on or any(limit is not None and power>limit+EFFECT_MARGIN_W for limit,power in (
                (limits.limit(MAX_CHARGE),watts),(limits.limit(MAX_DISCHARGE),-watts)))
        limits.watch(excess,watts)
        self.idle_since=(self.idle_since or monotonic()) if charging is not None and not (follows or excess) else None

    def _check(self,since,sending):
        """The one check before a command: nobody else drives the battery, and its state allows it.

        The house has the grid and, before something is sent, the measurements are complete and the plant has no fault.
        """
        connection=self.connection
        connection.identity()
        if connection.measured_at<since: connection.telemetry()
        connection.check_supply()
        self.limits.check_access(since)
        if connection.mode not in (*USER_MODES,REMOTE_EMS):
            connection.fail('operating_mode',MODE,'The operating mode does not fit','storage_mode')
        if sending:
            if None in connection.battery: connection.unread('telemetry',BATTERY_POWER,2)
            connection.check_state()

    # Charging from the grid

    def _check_grid_charge(self):
        if self.grid_charge_available: return
        if self.grid_charge and self.connection.mode in USER_MODES[1:]:
            raise GridChargeUnavailable('Charging would end the operating mode of the user',reason='grid_charge_mode')
        raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')

    def _charge(self,watts):
        """Charge the battery with ``watts``, from PV first and the rest from the grid."""
        limits=self.limits

        def wanted(own):
            # With what was just read: the user may have ended the charge or chosen another mode.
            if limits.on and limits.over: raise GridChargeUnavailable('The charge was ended at the device')
            self._check_grid_charge()
            if not limits.on and self.connection.takes_nothing():
                raise GridChargeUnavailable('The battery takes nothing at the moment, e.g. in the cold')
            power,now=min(self.caps(own)[MAX_CHARGE],watts),limits.settings[MAX_CHARGE].sent
            # Less at once: the import limit may be what asks for it.
            if limits.on and now is not None and 0<=power-now<STEP_W: power=now
            # Remote EMS comes last, once the device has the power.
            return {MAX_CHARGE:power,**({REMOTE:1} if limits.on or power==now else {})}
        self._judge_charge()
        try:
            for _ in range(1 if limits.on else 2): limits.command(self._check,wanted,charging=True)
        except GridChargeUnavailable as error:
            if limits.charge: self._give_up_charging(str(error))
            raise
        except ModbusError as error:
            if not limits.unchecked and (refused(error) or error.reason=='readback_mismatch'):
                self._give_up_charging('The device does not follow the charging command')
            raise

    def _judge_charge(self):
        """End a charge without effect; a cold or nearly full battery takes less than it is offered."""
        watts,soc=self.connection.battery
        if watts is None or self.idle_since is None or monotonic()-self.idle_since<START_S: return
        highest=bounded(self.connection.inputs(HIGHEST_SOC,1,'battery_ratings')[0]/10,0,100) or 100
        if watts<-IDLE_W or soc is None or soc<highest-NEARLY_FULL:
            self._give_up_charging('The battery does not follow the charging command')
        self.idle_since=None

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt."""
        self.failures+=1
        self.retry_at=monotonic()+(LATE_S if self.failures>=ATTEMPTS else RETRY_S)
        self.idle_since=None
        self.limits.watch(False)
        self.limits.end()
        raise GridChargeUnavailable(message)

    @plugin_operation('apply')
    def _apply(self,command,states):
        connection,limits=self.connection,self.limits
        connection.identity()
        if connection.supply=='backup': self._give_back()
        connection.check_supply()
        if connection.measured_at==-inf: connection.telemetry()
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            # The cause comes first, e.g. another control.
            self._check(limits.lately(),False)
            self._check_grid_charge()
        caps=self.caps(limits.users())
        if charging and min(caps[MAX_CHARGE],command.charge_w)>=STEP_W: return self._charge(floor(command.charge_w))
        if limits.on: limits.watch(False)
        charge,discharge,shared=allowed(command)
        asked={MAX_CHARGE:with_room(charge,limits.limit(MAX_CHARGE)) if shared else charge,MAX_DISCHARGE:discharge}

        def full(own):
            return limits.returned() and all(asked[address]>=cap for address,cap in self.caps(own).items())

        def wanted(own):
            if full(own): return {}
            words={LIMITS_ACTIVE:1}
            for address,cap in self.caps(own).items():
                value,before=floor(min(asked[address],cap)),limits.settings[address].sent
                small=before is not None and abs(value-before)<STEP_W and value not in (0,cap)
                words[address]=before if small else value
            return words
        if not full(limits.users()): limits.fill(self._check)
        limits.command(self._check,wanted)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the settings of the user; without a command of this plugin nothing is written."""
        self._give_back()

    def _give_back(self):
        limits=self.limits
        if limits.returned(): return
        self.connection.identity()
        self.idle_since=None
        limits.watch(False)
        if self.limits_held is None:
            # The marks cannot be read, but nothing is in effect.
            shown=limits.read(inf)
            if not shown[REMOTE] and not shown[LIMITS_ACTIVE]: return self.hold_limits(False)
        limits.give_back()


PLUGINS=(SigenergyModbus,)
