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
AVAILABLE, RATED_POWER, CAPACITY, HIGHEST_SOC = 30047, 30068, 30083, 30085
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
        self.mode=self.supply=None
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
        # What the device told last goes on until it tells another: without a state control would pause.
        self.supply={0:'grid',1:'backup',2:'backup'}.get(data[GRID_STATE-STATUS],self.supply)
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
        # Settings the device has acknowledged (register -> value) and when the last one was sent; from when on they
        # are compared with those it shows, and how often they were sent again for that.
        self.sent={}
        self.sent_at=self.compare_at=None
        self.repeats=0
        # What the device showed before the first command and every limit sent since: it may go on showing those.
        # None after a restart, when that is not known: then it may be any value.
        self.ours=None
        # The own settings are sent; the mark stays until the device shows them.
        self.released=False
        # Limits the device refused to raise: from which value on and until when they are left alone, refused how often.
        self.postponed={}
        # Power of a charge from the grid in effect; when its end was sent and how often again.
        self.charging=None
        self.stopped_at=None
        self.stops=0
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
        supply=PowerSupplyReading(self.connection.supply,now) if self.connection.supply else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=supply)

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
        kind=None
        if watts is not None and self.charging is not None:
            if abs(watts-self.charging)<=EFFECT_MARGIN_W: self.failures=0
            else: kind='charge'
        elif watts is not None and self.sent.get(LIMITS_ACTIVE)==1 and not self.released:
            charge,discharge=(self.sent.get(address,1000000) for address in LIMITS)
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
        since=self.compare_at
        if since is None or monotonic()<since: return
        try:
            shown=self.connection.settings()
            meant=self._own_settings() if self.released else {
                address:self.sent[address] for address in (*LIMITS,LIMITS_ACTIVE) if address in self.sent}
            late=[address for address,value in meant.items() if shown[address]!=value and self._is_ours(address,shown)]
            if self.released and self._own_charge and shown[REMOTE]==1 and self._is_ours(REMOTE_MODE,shown):
                meant[REMOTE]=0
                late.append(REMOTE)
            self._note(late and self.repeats>=REPEATS,now)
            if not late: self._confirmed()
            elif self._may_repeat():
                for address in late: self.sent.pop(address,None)
                if self.released:
                    for address in late: self._put(address,meant[address])
            else: self.compare_at=monotonic()+SETTLE_S
        except OSError:
            # The measurements are complete; compared again with the next ones.
            self.connection.diagnostics['failure']=None
            if monotonic()-since>=UNREAD_S: self._note(True,now)

    def _is_ours(self,address,shown):
        """Whether the device shows a value of this plugin, or one from before its first command."""
        if address==REMOTE_MODE: return shown[address] in (*WRITABLE[address],self.held_settings.get(SETTINGS[address]))
        return self.ours is None or shown[address] in self.ours[address]

    def _confirmed(self):
        self.compare_at,self.repeats=None,0
        if not self.released: return
        self.hold_limits(False)
        self.sent.clear()
        self.released=False

    def _may_repeat(self):
        """Whether settings that do not show may be sent once more by now; counts that."""
        if self.repeats>=REPEATS:
            # After a release never again: the user may have set the value meanwhile.
            if self.released or monotonic()-self.sent_at<LATE_S: return False
        self.repeats=min(self.repeats+1,REPEATS)
        return True

    def _note(self,failing,now):
        """One notice while a limit stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The device does not show its limits',reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _put(self,address,value):
        """Write one setting unless the device has acknowledged this value already."""
        if self.sent.get(address)==value: return
        if self.ours is not None: self.ours[address].add(value)
        before=self.sent.pop(address,None)
        self.sent_at=monotonic()
        self.compare_at=self.sent_at+SETTLE_S
        try: self.connection.command(address,value)
        except ModbusError as error:
            if refused(error) and before is not None: self.sent[address]=before
            raise
        self.sent[address]=value

    def _offer(self,address,value,raised):
        """Write a limit. A raise the device refuses is no failure: the battery stays limited further than asked for."""
        least,until,tries=self.postponed.get(address,(value+1,0,0))
        if value>=least and monotonic()<until: return
        # A lower limit in between is raised again at once.
        self.postponed.pop(address,None)
        try: return self._put(address,value)
        except ModbusError as error:
            if not (raised and refused(error)): raise
        # At least what the battery takes at the moment.
        takes=self.connection.available()[LIMITS.index(address)]
        if self.sent.get(address,0)<takes<value:
            try: self._put(address,takes)
            except ModbusError as error:
                if not refused(error): raise
        pause=REFUSED_S if 0<takes<=self.sent.get(address,0) else min(REFUSED_MOST_S,tries*REFUSED_STEP_S)
        self.postponed[address]=(value,monotonic()+pause,tries+1)

    def _remember(self,own,*,charge=False):
        """Mark the device before the first command, with what the release gives back.

        The mark also tells that a charge is running, and the mode of Remote EMS the device may still show for it.
        """
        shown=self.connection.settings(SETTINGS_MAX_AGE_S)
        if self.limits_held is False: self.ours={address:{value} for address,value in shown.items()}
        if charge: own={**own,REMOTE:0,REMOTE_MODE:shown[REMOTE_MODE]}
        self.hold_limits(True,{SETTINGS[address]:value for address,value in own.items()})

    def _check_mode(self):
        """Finish an own charge; refuse to command a battery that something else drives."""
        connection=self.connection
        if self.charging is not None: return
        if self._own_charge:
            if self.stopped_at is None:
                # From before a restart of Home Assistant.
                if not self._taken_over(): return self._stop_charging()
            elif monotonic()-self.stopped_at<SETTLE_S:
                if connection.mode!=REMOTE_EMS or not self._taken_over(): return
            elif connection.mode==REMOTE_EMS:
                if self.stops>=ATTEMPTS-1:
                    connection.fail('operating_mode',MODE,'The charge from the grid does not end','readback_mismatch')
                for address in (REMOTE,REMOTE_MODE): self.sent.pop(address,None)
                self._stop_charging()
                self.stops+=1
                return
            self._forget_charge()
        if connection.mode==REMOTE_EMS:
            connection.fail('operating_mode',MODE,'The battery is driven by another control','forcible_foreign')
        if connection.mode not in USER_MODES:
            connection.fail('operating_mode',MODE,'The operating mode does not fit','storage_mode')

    def _taken_over(self):
        """Whether Remote EMS is on with a mode that is not from the charge of this plugin."""
        shown=self.connection.settings()
        return shown[REMOTE]==1 and not self._is_ours(REMOTE_MODE,shown)

    def _forget_charge(self):
        self.charging=self.stopped_at=self.deviation=None
        self.stops=0
        for address in (REMOTE,REMOTE_MODE): self.sent.pop(address,None)
        self._remember({address:self.held_settings[SETTINGS[address]] for address in (*LIMITS,LIMITS_ACTIVE)})

    def _check_grid_charge(self):
        if self.grid_charge_available: return
        if self.grid_charge and self.connection.mode!=SELF_CONSUMPTION:
            raise GridChargeUnavailable('Charging would end the operating mode of the user',reason='grid_charge_mode')
        raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')

    def _charge(self,watts):
        """Charge the battery with ``watts``, from PV first and the rest from the grid."""
        shown=self.connection.settings()
        self._leave_to_others(shown)
        if self._deviates('charge',START_S): self._judge_charge(shown)
        before=self.sent.get(MAX_CHARGE)
        if self.charging is None: self._remember(self._own_settings(SETTINGS_MAX_AGE_S),charge=True)
        # Less at once: the import limit may be what asks for it.
        elif before is not None and 0<=watts-before<STEP_W: watts=before
        # From here on the device may charge, even if its answer gets lost.
        self.charging,self.stopped_at,self.stops,self.released=watts,None,0,False
        try:
            # The old mode comes into effect with Remote EMS, so that is switched on last.
            for address,value in ((MAX_CHARGE,watts),(REMOTE_MODE,CHARGE),(REMOTE,1)): self._put(address,value)
        except ModbusError as error:
            if not refused(error): raise
            self._stop_charging()
            self._give_up_charging('The device refuses to charge from the grid')

    def _leave_to_others(self,shown):
        """Refuse to charge while Remote EMS is on with settings that are not from this plugin."""
        own=self._own_charge
        if not shown[REMOTE]: return
        if own and all(self._is_ours(address,shown) for address in (REMOTE_MODE,MAX_CHARGE)): return
        if own:
            self.sent.pop(MAX_CHARGE,None)
            self._forget_charge()
        self.connection.fail('operating_mode',REMOTE_MODE,'Another control has taken over','forcible_foreign')

    def _judge_charge(self,shown):
        """The battery power does not match the charge: find out why, and end it unless that is harmless."""
        watts,soc=self.seen
        highest=self.connection.inputs(HIGHEST_SOC,1,'battery_ratings')[0]/10
        idle=watts<IDLE_W and soc is not None and soc<highest-NEARLY_FULL
        carried_out=(shown[REMOTE],shown[REMOTE_MODE],shown[MAX_CHARGE])==(1,CHARGE,self.sent.get(MAX_CHARGE))
        # It may show late.
        if monotonic()-self.sent_at>=SETTLE_S and not carried_out or idle or watts>self.charging+EFFECT_MARGIN_W:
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
        self.stopped_at=monotonic()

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
            self.sent.clear()
            self.repeated=True
        for address,watts,cap in zip(LIMITS,(charge,discharge),self._caps(own)):
            value,before=min(watts,cap),self.sent.get(address)
            if before is not None and abs(value-before)<STEP_W and value not in (0,cap): continue
            self._offer(address,value,value>=(cap if before is None else before))
        self._put(LIMITS_ACTIVE,1)

    def _left_blocked(self):
        """Whether a limit is in effect that another control, or this plugin under another address, left behind."""
        shown=self.connection.settings(SETTINGS_MAX_AGE_S)
        return shown[LIMITS_ACTIVE]==1 and any(shown[address]<STEP_W for address in LIMITS)

    def _give_back(self):
        """End an own charge and write back what the device had before."""
        if not self.limits_held: return
        own=self._own_settings()
        if self._own_charge:
            if self.charging is None and self.stopped_at is None and self._taken_over(): self._forget_charge()
            else: self._stop_charging()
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
        # A charge takes the battery over: whether something else drives it must not be known from before.
        if connection.mode is None or command.mode=='grid_charge' and self.charging is None: connection.telemetry()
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
        if not self.limits_held or self.released: return
        self.connection.identity()
        self._give_back()


PLUGINS=(SigenergyModbus,)
