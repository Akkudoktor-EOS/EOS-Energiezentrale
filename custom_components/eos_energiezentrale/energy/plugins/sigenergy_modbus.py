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
from math import floor
from time import monotonic

from ._transport.command_record import CommandRecord, Shown
from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters,
    plugin_operation, report_plugin_read,
)

# Input registers: a block of measurements from the operating mode to the battery power; powers the battery takes and
# gives at the moment; ratings of the battery.
STATUS, STATUS_COUNT = 30003, 36
MODE, GRID_SENSOR, GRID, GRID_STATE, LEVEL, AC_POWER, PV_POWER, BATTERY_POWER = (
    30003, 30004, 30005, 30009, 30014, 30031, 30035, 30037)
AVAILABLE, PLANT_STATE, RATED_POWER, CAPACITY, HIGHEST_SOC = 30047, 30051, 30068, 30083, 30085
# States of the plant in which it takes no new command: fault, shut down, abnormal surroundings.
FAULTS = (2, 3, 7)
# Holding registers: Remote EMS on or off and its mode; limits of the battery in W; limits in every mode on or off.
REMOTE, REMOTE_MODE, MAX_CHARGE, MAX_DISCHARGE, LIMITS_ACTIVE = 40029, 40031, 40032, 40034, 40162
SETTINGS = {REMOTE:'remote_mode',REMOTE_MODE:'operating_mode',MAX_CHARGE:'max_charge_power',
            MAX_DISCHARGE:'max_discharge_power',LIMITS_ACTIVE:'limits_active'}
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
# How long the settings of the device are known while nothing is limited.
SETTINGS_MAX_AGE_S = 60
# A written value shows late, the operating mode after about 5 s; behind a data logger it can take five minutes. What
# the device shows counts after this time.
SETTLE_S = 360
# An acknowledged value that does not show after that time may not have been carried out: it is written again this
# often, then with a notice and, while control is on, only a few times a day.
REPEATS, LATE_S = 3, 6*3600
# The settings cannot be read back for this long: that is reported.
UNREAD_S = 1800
# Smaller changes of a limit or of the charging power are not worth a write. Limits below were left by another
# control: the rated power is given back then.
STEP_W = 100
# A raise the device refused is tried again after this time if the limit in effect does not hold back the battery,
# otherwise with the next command, and after each further refusal this much later.
REFUSED_S = 300
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# Beyond a limit for longer, the limits are sent once more, then reported.
REPEAT_S, EFFECT_S = 60, 150
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up, tried again after a pause, but only this often in a row.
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
        self.shown=None

    def solid(self,read,address,count,stage):
        """A block whose zeros only count when the device answers them twice: a busy one gives empty answers."""
        words=self.optional(read,address,count,stage)
        return words if words is None or any(words) else read(address,count,stage)

    def identify(self):
        self.mode=self.shown=None
        energy=self.solid(self.inputs,CAPACITY,2,'identity')
        capacity=0 if energy is None else u32(energy)*10
        if not 0<capacity<=10000000:
            self.fail('identity',CAPACITY,'Expected a Sigenergy plant with a battery','device_identity',2)
        powers=self.solid(self.inputs,RATED_POWER,4,'battery_ratings') or [0]*4
        self.capacity_wh=capacity
        self.rated=tuple(value if 0<value<=1000000 else None for value in (u32(powers),u32(powers,2)))

    def ratings(self):
        """Rated power of the battery (charge W, discharge W)."""
        if None in self.rated:
            self.fail('power_limits',RATED_POWER,'The battery reports no rated power','power_limits_invalid',4)
        return self.rated

    def available(self):
        """What the battery takes and gives at the moment (charge W, discharge W); 0 if the device does not say it."""
        words=self.optional(self.inputs,AVAILABLE,4,'power_limits') or [0]*4
        return u32(words),u32(words,2)

    def telemetry(self):
        data=self.inputs(STATUS,STATUS_COUNT,'telemetry')
        if not any(data): self.unread('telemetry',STATUS,STATUS_COUNT)
        self.mode=data[MODE-STATUS]
        self.told={0:'grid',1:'backup',2:'backup'}.get(data[GRID_STATE-STATUS])
        self.supply=self.told or self.supply
        return data

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        data=self.telemetry()
        soc=bounded(data[LEVEL-STATUS]/10,0,100)
        watts=bounded(s32(data,BATTERY_POWER-STATUS),-1000000,1000000)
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

    def check_state(self):
        """Refuse a new command while the plant reports a fault."""
        state=self.solid(self.inputs,PLANT_STATE,1,'plant_state')
        if state is not None and state[0] in FAULTS:
            self.fail('plant_state',PLANT_STATE,'The plant reports a fault','storage_fault')

    def settings(self,max_age=0):
        """The settings as the device shows them (register -> value)."""
        if self.shown is None or monotonic()-self.shown[1]>=max_age:
            self.shown=None
            block=self.solid(self.holdings,REMOTE,7,'operating_mode')
            active=self.solid(self.holdings,LIMITS_ACTIVE,1,'limits_active')
            if block is None or active is None or active[0] not in (0,1):
                self.fail('limits_active',LIMITS_ACTIVE,'The device cannot limit its battery','limits_unsupported')
            self.shown=({REMOTE:block[0],REMOTE_MODE:block[2],MAX_CHARGE:u32(block,3),MAX_DISCHARGE:u32(block,5),
                         LIMITS_ACTIVE:active[0]},monotonic())
        return self.shown[0]

    def command(self,address,value):
        """Write one setting; only the device's acknowledgement counts, it shows a new value late."""
        if address in LIMITS: allowed=0<=value<=self.ratings()[LIMITS.index(address)]
        else: allowed=value in WRITABLE.get(address,())
        if not allowed: raise ValueError(f'Register {address} must not be set to this value')
        stage=SETTINGS[address]
        if address not in LIMITS: return self.send(address,value,stage)
        self._request(stage,address,2,lambda: self.client.send(address,[value>>16,value & 0xFFFF]))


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
        # What was sent, what of it the device has acknowledged and shown, and since when (register -> value); from when
        # on that is compared with what it shows.
        self.record=CommandRecord(SETTLE_S,lambda: monotonic())
        self.compare_at=None
        # The own settings are sent; the mark stays until the device shows them.
        self.released=False
        # Limits the device refused to raise: from which value on and until when they are left alone, refused how often.
        self.postponed={}
        # Power of a charge from the grid in effect.
        self.charging=None
        # Whether the house has the grid and when the device told that last.
        self.supply=None
        # Whether the plant was asked for a fault since the present command began.
        self.asked=False
        # Battery power and state of charge last read. Since when the power does not follow the command, and
        # whether the limits were sent once more for that; attempts to charge without effect.
        self.seen=(None,None)
        self.deviation=None
        self.repeated=False
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        self.written(SETTINGS[address],register_value(words))

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def _own_charge(self):
        """A charge of this plugin runs, or its end is not confirmed yet; also from before a restart."""
        return SETTINGS[REMOTE] in self.held_settings

    @property
    def _remembered(self):
        """Whether it is known what the device had before the first command, and so whether a charge was running."""
        return all(SETTINGS[address] in self.held_settings for address in (*LIMITS,LIMITS_ACTIVE))

    @property
    def grid_charge_available(self):
        return (self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)
                and (self._own_charge or self.connection.mode in (None,SELF_CONSUMPTION)))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        soc,watts,measurements=self.connection.read(now)
        self._watch(watts,soc)
        self._compare(now)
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
                                    grid_meter=True if sensor==1 else None)
        finally: self.client.close()

    def _own_settings(self,max_age=0):
        """The limits of the device without this plugin and whether they act in every mode (register -> value)."""
        rated=self.connection.ratings()
        registers=(*LIMITS,LIMITS_ACTIVE)
        if self.limits_held is not False:
            # Without the remembered values (their file is unreadable) what the device shows may be our own command.
            found={address:self.held_settings.get(SETTINGS[address]) for address in registers}
        else: found=self.connection.settings(max_age)
        # Also 0xFFFFFFFF, "not set", is outside of what the device takes back.
        own={address:found[address] if found[address] is not None and STEP_W<=found[address]<=most else most
             for address,most in zip(LIMITS,rated)}
        return {**own,LIMITS_ACTIVE:found[LIMITS_ACTIVE] or 0}

    def _caps(self,own):
        """What the battery may do at most (charge W, discharge W)."""
        return tuple(own[address] for address in LIMITS) if own[LIMITS_ACTIVE] else self.connection.ratings()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        return self._caps(self._own_settings(SETTINGS_MAX_AGE_S))

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        self.seen=(watts,soc)
        # Without a value nothing is known, neither good nor bad.
        if watts is None: return
        kind=None
        if self.charging is not None:
            if abs(watts-self.charging)<=EFFECT_MARGIN_W: self.failures=0
            else: kind='charge'
        elif self.record.sent.get(LIMITS_ACTIVE)==1 and not self.released:
            charge,discharge=(self.record.sent.get(address,1000000) for address in LIMITS)
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation,self.repeated=None,False
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _compare(self,now):
        """Look whether the device shows the settings it has acknowledged; those it does not are sent again.

        Only an earlier value counts as late: any other was set by the user or another control. After a release
        the mark ends here, so that nothing the device shows late is ever taken for a setting of the user.
        """
        due=self.compare_at
        if due is None or monotonic()<due: return
        connection,record=self.connection,self.record
        try:
            shown=dict(connection.settings())
            # The operating mode tells as well that a charge has not ended.
            if connection.mode==REMOTE_EMS: shown[REMOTE]=1
            drives=self._drives(shown)
            if drives=='other' and self.released and self._own_charge: self._forget_charge()
            late,again=record.compare(shown)
            if self._own_charge and self.charging is None and record.sent.get(REMOTE)==0 and REMOTE not in record.open:
                # Its end is proven: from now on such a charge is another one.
                self._forget_charge()
                late=[address for address in late if address in record.open]
            # A running charge is looked at with every command; one ended at the device is not started again.
            if self.charging is not None: late=[address for address in late if address in LIMITS]
            self._note(any(record.tries.get(address,0)>=REPEATS for address in late),now)
            # After a release nothing is sent, nor counted as sent, while something else drives the battery.
            if drives in (None,'own'):
                given_up=[address for address in late if not self._may_repeat(address)]
                for address in late:
                    if address not in given_up: record.retry(address)
                if self.released: self._send_again(record.open-record.sent.keys()-set(given_up))
            if self.released and not record.open: return self._confirmed()
            self.compare_at=again
        except OSError:
            # The measurements are complete; compared again with the next ones.
            connection.diagnostics['failure']=None
            if monotonic()-due>=UNREAD_S: self._note(True,now)

    def _may_repeat(self,address):
        """Whether a setting that does not show may be sent once more by now."""
        if self.record.tries.get(address,0)<REPEATS: return True
        # After a release never again: the user may have set the value meanwhile.
        return not self.released and monotonic()-self.record.at[address]>=LATE_S

    def _send_again(self,addresses):
        """After a release: what was not carried out, and what got no answer."""
        for address in sorted(addresses,reverse=True):
            try: self._put(address,self.record.meant[address])
            except ModbusError as error:
                if not refused(error): raise

    def _confirmed(self):
        """The device has its own settings again."""
        self.hold_limits(False)
        self.record.sent.clear()
        self.released,self.compare_at=False,None

    def _note(self,failing,now):
        """One notice while a limit stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The device does not show its limits',reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _put(self,address,value):
        """Write one setting unless the device has acknowledged this value already."""
        if self.compare_at is None and self.record.sent.get(address)!=value: self.compare_at=monotonic()+SETTLE_S
        self.record.put(address,value,self.connection.command,refused)

    def _check_state(self,address,value):
        """No new command while the plant reports a fault; asked once, and only if the command changes something."""
        if self.asked or self.record.sent.get(address)==value: return
        self.connection.check_state()
        self.asked=True

    def _offer(self,address,value,raised):
        """Write a limit. A raise the device refuses is no failure: the battery stays limited further than asked for."""
        least,until,tries=self.postponed.get(address,(value+1,0,0))
        if value>=least and monotonic()<until: return
        # A lower limit in between is raised again at once.
        self.postponed.pop(address,None)
        self._check_state(address,value)
        try: return self._put(address,value)
        except ModbusError as error:
            if not (raised and refused(error)): raise
        # At least what the battery takes at the moment.
        takes=self.connection.available()[LIMITS.index(address)]
        if self.record.sent.get(address,0)<takes<value:
            try: self._put(address,takes)
            except ModbusError as error:
                if not refused(error): raise
        pause=REFUSED_S if 0<takes<=self.record.sent.get(address,0) else min(REFUSED_MOST_S,tries*REFUSED_STEP_S)
        self.postponed[address]=(value,monotonic()+pause,tries+1)

    def _remember(self,own,*,charge=False):
        """Mark the device before the first command, with what the release gives back.

        The mark also tells that a charge is running, and the mode of Remote EMS the device may still show for it.
        """
        shown=self.connection.settings(SETTINGS_MAX_AGE_S)
        if self.limits_held is False: self.record.start(shown)
        if charge: own={**own,REMOTE:0,REMOTE_MODE:shown[REMOTE_MODE]}
        self.hold_limits(True,{SETTINGS[address]:value for address,value in own.items()})

    def _drives(self,shown):
        """Who drives the battery by Remote EMS: None, 'own', 'other', or 'unknown' if a charge may be our own."""
        if not shown[REMOTE]: return None
        if self.limits_held is not False and not self._remembered: return 'unknown'
        modes=(*WRITABLE[REMOTE_MODE],self.held_settings.get(SETTINGS[REMOTE_MODE]))
        own=self._own_charge and shown[REMOTE_MODE] in modes and self.record.knows(MAX_CHARGE,shown[MAX_CHARGE])
        return 'own' if own else 'other'

    def _check_access(self,shown=None):
        """The one check before anything is sent: by a command, by the release and after a restart.

        What another control has set is never written over, and what nobody can tell is left as it is; the mark stays.
        """
        drives=self._drives(shown or self.connection.settings())
        if drives in (None,'own'): return
        if drives=='unknown':
            self.connection.fail('operating_mode',REMOTE_MODE,'Unknown whose charge is running','power_limits_invalid')
        # It may have changed any setting.
        self.record.sent.clear()
        if self._own_charge: self._forget_charge()
        self.connection.fail('operating_mode',REMOTE_MODE,'The battery is driven by another control','forcible_foreign')

    def _check_mode(self):
        """Finish an own charge; refuse to command a battery that something else drives."""
        connection,record=self.connection,self.record
        # The first command after a restart: the address may lead to another plant by now.
        if self.limits_held is not False and not record.at: self._check_access()
        if self.charging is not None: return
        if self._own_charge:
            if REMOTE not in record.sent:
                # From before a restart, or its end was not carried out.
                if record.tries.get(REMOTE,0)>=ATTEMPTS:
                    connection.fail('operating_mode',MODE,'The charge from the grid does not end','readback_mismatch')
                self._check_access()
                return self._stop_charging()
            if connection.mode==REMOTE_EMS: return self._check_access()
            return
        if connection.mode==REMOTE_EMS: self._check_access({**connection.settings(),REMOTE:1})
        if connection.mode not in USER_MODES:
            connection.fail('operating_mode',MODE,'The operating mode does not fit','storage_mode')

    def _forget_charge(self):
        self.charging=self.deviation=None
        self.record.drop(REMOTE,REMOTE_MODE)
        self._remember(self._own_settings())

    def _check_grid_charge(self):
        if self.grid_charge_available: return
        if self.grid_charge and self.connection.mode!=SELF_CONSUMPTION:
            raise GridChargeUnavailable('Charging would end the operating mode of the user',reason='grid_charge_mode')
        raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')

    def _charge(self,watts):
        """Charge the battery with ``watts``, from PV first and the rest from the grid."""
        shown=self.connection.settings()
        self._check_access(shown)
        if self._deviates('charge',START_S): self._judge_charge(shown)
        before=self.record.sent.get(MAX_CHARGE)
        # Less at once: the import limit may be what asks for it.
        if self.charging is not None and before is not None and 0<=watts-before<STEP_W: watts=before
        self._check_state(*(REMOTE,1) if self.charging is None else (MAX_CHARGE,watts))
        if self.charging is None: self._remember(self._own_settings(SETTINGS_MAX_AGE_S),charge=True)
        # From here on the device may charge, even if its answer gets lost.
        self.charging,self.released=watts,False
        try:
            # The old mode comes into effect with Remote EMS, so that is switched on last.
            for address,value in ((MAX_CHARGE,watts),(REMOTE_MODE,CHARGE),(REMOTE,1)): self._put(address,value)
        except ModbusError as error:
            if not refused(error): raise
            self._stop_charging()
            self._give_up_charging('The device refuses to charge from the grid')

    def _judge_charge(self,shown):
        """The battery power does not match the charge: find out why, and end it unless that is harmless."""
        watts,soc=self.seen
        if watts is None: return
        highest=bounded(self.connection.inputs(HIGHEST_SOC,1,'battery_ratings')[0]/10,0,100) or 100
        # A nearly full battery takes little power, but it does not discharge.
        idle=watts<IDLE_W and (soc is None or soc<highest-NEARLY_FULL) or watts<-IDLE_W
        not_carried_out=any(self.record.judge(address,shown[address]) is Shown.LATE
                            for address in (REMOTE,REMOTE_MODE,MAX_CHARGE))
        if not_carried_out or idle or watts>self.charging+EFFECT_MARGIN_W:
            self._stop_charging()
            self._give_up_charging('The battery does not follow the charging command')
        # A cold or nearly full battery takes less than it is offered.
        self.deviation=None

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _stop_charging(self):
        """Send the end of a charge; it stays marked until the device shows it."""
        try: self._put(REMOTE_MODE,RELEASED)
        except ModbusError as error:
            if not refused(error): raise
        self._put(REMOTE,0)
        self.charging=self.deviation=None

    def _limit(self,charge,discharge):
        """Set the limits in W; unchanged ones and small changes are not written."""
        own=self._own_settings(SETTINGS_MAX_AGE_S)
        if self.limits_held is False or self.released:
            free=all(watts>=cap for watts,cap in zip((charge,discharge),self._caps(own)))
            if free and (self.released or not self._left_blocked()): return
            own=self._own_settings()
        if not self.limits_held: self._remember(own)
        self.released=False
        if self._deviates('excess',REPEAT_S) and not self.repeated:
            self.record.sent.clear()
            self.repeated=True
        for address,watts,cap in zip(LIMITS,(charge,discharge),self._caps(own)):
            value,before=min(watts,cap),self.record.sent.get(address)
            if before is not None and abs(value-before)<STEP_W and value not in (0,cap): continue
            self._offer(address,value,value>=(cap if before is None else before))
        self._check_state(LIMITS_ACTIVE,1)
        self._put(LIMITS_ACTIVE,1)

    def _left_blocked(self):
        """Whether a limit is in effect that another control, or this plugin under another address, left behind."""
        shown=self.connection.settings(SETTINGS_MAX_AGE_S)
        return shown[LIMITS_ACTIVE]==1 and any(shown[address]<STEP_W for address in LIMITS)

    def _give_back(self):
        """End an own charge and write back what the device had before; nothing without a command of this plugin."""
        if self.limits_held is False or self.released: return
        shown=self.connection.settings()
        if self.limits_held is None:
            # The marks cannot be read. Limits that are not in effect need no release; others may be the user's own.
            if not shown[REMOTE] and not shown[LIMITS_ACTIVE]: return self.hold_limits(False)
            self.connection.fail('power_limits',LIMITS_ACTIVE,'Unknown whether limits are still set',
                                 'power_limits_invalid')
        self._check_access(shown)
        own=self._own_settings()
        if self._own_charge: self._stop_charging()
        failure=None
        for address in (*LIMITS,LIMITS_ACTIVE):
            try: self._put(address,own[address])
            except ModbusError as error:
                if not refused(error): raise
                failure=error
        if failure is not None: raise failure
        self.released,self.deviation=True,None
        if self.compare_at is None: self.compare_at=monotonic()

    @plugin_operation('apply')
    def _apply(self,command,states):
        connection=self.connection
        connection.identity()
        self.asked=False
        # A charge is never started or raised by what is known from before.
        more=command.mode=='grid_charge' and (self.charging is None or command.charge_w>self.charging)
        if connection.mode is None or more: connection.telemetry()
        if connection.supply=='backup':
            self._give_back()
            connection.fail('grid_state',GRID_STATE,'The house runs on backup power','backup_operation')
        self._check_mode()
        if command.mode=='grid_charge': self._check_grid_charge()
        rated=connection.ratings()
        charge=floor(min(rated[0],command.charge_w))
        if command.mode=='grid_charge' and charge>=STEP_W: return self._charge(charge)
        if self.charging is not None: self._stop_charging()
        blocked=command.mode in ('block_discharge','grid_charge')
        self._limit(charge,0 if blocked else floor(min(rated[1],command.discharge_w)))
        if self._deviates('excess',EFFECT_S):
            connection.fail('power_limits',BATTERY_POWER,'The battery power stays beyond the limits',
                            'readback_mismatch',2)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the settings of the user; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.released: return
        self.connection.identity()
        self._give_back()


PLUGINS=(SigenergyModbus,)
