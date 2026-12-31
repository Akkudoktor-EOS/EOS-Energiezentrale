"""Sungrow hybrid inverters (SH and MG series) over Modbus TCP.

Register numbers are those of Sungrow's "Communication Protocol of Residential Hybrid Inverter"; the address
on the wire is one lower. Numbers of 32 bits have their low word first. Meaning, signs and limits follow the
measurements on many installations collected under the MIT licence in
https://github.com/mkaiser/Sungrow-SHx-Inverter-Modbus-Home-Assistant, and the battery control of evcc (MIT).

Control (off by default) leaves self-consumption to the inverter and only lowers its two limits for charging
and discharging. The inverter keeps these limits until they are changed, so the values it had before are
remembered across a restart and written back by the release. Charging from the grid (off by default as well)
uses the mode "External EMS": without a new heartbeat the inverter itself returns to self-consumption.
"""
from math import floor
from time import monotonic, sleep

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement,
    PluginField, PluginInfo, WriteDurability, bounded, house_consumption, parameters, plugin_operation,
)

# Input registers: device type and rated output; PV power; battery power; ratings and present limits of the
# battery; a block of measurements that starts with the running state.
DEVICE_TYPE, PV_POWER, BATTERY_POWER, RATINGS, RATINGS_COUNT = 5000, 5017, 5214, 5628, 12
TELEMETRY, TELEMETRY_COUNT = 13000, 36
FLOW, LOAD, EXPORT, VOLTAGE, POWER, LEVEL, AC_POWER = 13001, 13008, 13010, 13020, 13022, 13023, 13034
CHARGE_AMPS, DISCHARGE_AMPS, CAPACITY = 5635, 5636, 5639
# Holding registers: mode, command and power of a forced charge, heartbeat of External EMS; the window of the
# state of charge; the limits of the battery in 10 W.
EMS_MODE, COMMAND, COMMAND_POWER, HEARTBEAT = 13050, 13051, 13052, 13080
MAX_SOC, MAX_CHARGE, MAX_DISCHARGE = 13058, 33047, 33048
# Self-consumption; a forced command, an energy manager or a virtual power plant drives the battery.
SELF_CONSUMPTION, FORCED, EXTERNAL_EMS, POWER_PLANT = 0, 2, 3, 4
FOREIGN_MODES = (FORCED, EXTERNAL_EMS, POWER_PLANT)
CHARGE, STOP = 0xAA, 0xCC
# Names of the settings in the write monitor, and in the values remembered for the release.
SETTINGS = {EMS_MODE:'operating_mode',COMMAND:'forcible_command',COMMAND_POWER:'forcible_charge_power',
            HEARTBEAT:'remote_timeout',MAX_CHARGE:'max_charge_power',MAX_DISCHARGE:'max_discharge_power'}
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)

# High byte of the type code: single-phase and three-phase hybrid inverters. String inverters have others.
HYBRIDS = (0x0D, 0x0E)
# Running states: an energy manager drives the inverter; it charges an empty battery on its own.
EXTERNAL, EMERGENCY_CHARGE = 0x4000, 0x4001
# Direction of the battery power in the power flow (13001).
CHARGING, DISCHARGING = 0x02, 0x04
NAN_16, NAN_SIGNED_16, NAN_SIGNED, NAN_UNSIGNED = 0xFFFF, 0x7FFF, 0x7FFFFFFF, 0xFFFFFFFF

# The window of the state of charge, the limits and the ratings are settings: they are read this often.
SETTINGS_MAX_AGE_S = 60
# Without a new heartbeat the inverter ends a charge after this time, also when Home Assistant fails.
HEARTBEAT_S = 60
RENEW_S = 15
# Still at its start this often in a row when it is renewed: the device does not count the heartbeat down.
STUCK_BEATS = 3
# A WiNet-S shows a written value late: wait this long for the heartbeat, and for the mode after a charge.
# A limit that is neither the own one nor one of this plugin is the user's after that time.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
SETTLE_S = 120
# 0 W is refused; 10 W is the smallest limit. A device found with less than 100 W was left blocked by another
# control: its rated power is given back then.
SMALLEST, LOWEST_OWN = 1, 10
# Smaller changes of a limit or of the charging power are not worth a write.
STEP_W = 100
# A raise the device refused is tried again after this time.
REFUSED_S = 300
# The inverter follows a limit within a minute. Beyond it for longer, the limit is sent once more, then reported.
REPEAT_S, EFFECT_S = 75, 150
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up, tried again after a pause, but only this often in a row.
START_S = 180
RETRY_S = 900
ATTEMPTS = 3
IDLE_W = 100
FULL_SOC = 95


def u32(words,offset=0):
    """An unsigned value, low word first; None when not available."""
    value=words[offset] | words[offset+1]<<16
    return None if value in (NAN_SIGNED,NAN_UNSIGNED) else value


def s32(words,offset=0):
    """A signed value, low word first; None when not available."""
    value=words[offset] | words[offset+1]<<16
    return None if value==NAN_SIGNED else value-(1<<32) if value>NAN_SIGNED else value


class SungrowConnection(ModbusDevice):
    ADDRESS_OFFSET=-1

    def __init__(self,values):
        super().__init__(values)
        self.rated_w=None
        self.state=None
        self.settings={}

    def identify(self):
        self.rated_w=self.state=None
        self.settings.clear()
        code,rated=self.inputs(DEVICE_TYPE,2,'identity')
        if not code and not rated: self.unread('identity',DEVICE_TYPE,2)
        if code>>8 not in HYBRIDS:
            self.fail('identity',DEVICE_TYPE,'Expected a Sungrow hybrid inverter','device_identity')
        self.rated_w=rated*100 if 0<rated<NAN_16 else None

    def setting(self,read,address,count,stage,valid=any):
        """Registers that rarely change, asked again only after SETTINGS_MAX_AGE_S.

        An answer that is not ``valid`` is not kept: a busy WiNet-S answers with zeros now and then. The values
        known before stand in for it.
        """
        known=self.settings.get(address)
        if known is not None and monotonic()-known[1]<SETTINGS_MAX_AGE_S: return known[0]
        words=read(address,count,stage)
        if words is not None and not valid(words): return words if known is None else known[0]
        self.settings[address]=(words,monotonic())
        return words

    def battery_soc(self,level):
        """The state of charge: the device counts from its lowest to its highest allowed one."""
        window=self.setting(lambda *block: self.optional(self.holdings,*block),MAX_SOC,2,'soc_window')
        if window is None: return None
        highest,lowest=(value/10 for value in window)
        if level>1000 or not 0<=lowest<highest<=100: return None
        return round(lowest+(highest-lowest)*level/1000,1)

    def battery_power(self,data):
        """Signed battery power, charging positive."""
        words=self.optional(self.inputs,BATTERY_POWER,2,'battery_power')
        if words is not None:
            power=s32(words)
            return None if power is None else -power
        # Older firmware: a magnitude (signed on some) and the direction in the power flow.
        power,flow=data[POWER-TELEMETRY],data[FLOW-TELEMETRY]
        if power in (NAN_16,NAN_SIGNED_16): return None
        power=min(power,65536-power)
        return power if flow & CHARGING else -power if flow & DISCHARGING else 0

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        data=self.inputs(TELEMETRY,TELEMETRY_COUNT,'telemetry')
        if not any(data): self.unread('telemetry',TELEMETRY,TELEMETRY_COUNT)
        self.state=data[0]
        soc=watts=None
        # Without a battery its voltage is 0.
        if data[VOLTAGE-TELEMETRY] not in (0,NAN_16):
            soc=bounded(self.battery_soc(data[LEVEL-TELEMETRY]),0,100)
            watts=bounded(self.battery_power(data),-1000000,1000000)
        solar=bounded(u32(self.inputs(PV_POWER,2,'solar')),0,1000000)
        ac=bounded(s32(data,AC_POWER-TELEMETRY),-1000000,1000000)
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            export=bounded(s32(data,EXPORT-TELEMETRY),-1000000,1000000)
            # Under an energy manager with its own meter the inverter reads 0 for grid and house.
            if self.state==EXTERNAL and export==0 and s32(data,LOAD-TELEMETRY)==0: export=None
            grid=None if export is None else -export
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if grid is None: self.problem('grid',EXPORT,2,45)
            if house is None:
                missing=ac is None or grid is None
                self.problem('house_total',AC_POWER,2,reason='not_reported' if missing else 'out_of_range')
        if solar is None: self.problem('solar',PV_POWER,2,45)
        if ac is None: self.problem('inverter_ac',AC_POWER,2)
        if soc is None: self.problem('battery_soc',LEVEL)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,BATTERY_POWER,2)
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def battery_limits(self):
        """What the battery itself allows at present (charge W, discharge W).

        0 W is no reading: a full battery reports 0 A for charging, one without this value for both. A value
        marked as not available is above every limit.
        """
        data=self.setting(self.inputs,RATINGS,RATINGS_COUNT,'battery_ratings')
        volts=self.setting(self.inputs,VOLTAGE,1,'battery_voltage')[0]
        amps=(data[address-RATINGS] for address in (CHARGE_AMPS,DISCHARGE_AMPS))
        return tuple(value*volts/10 for value in amps)

    def limit_words(self):
        """The two limits as set in the device, in 10 W."""
        def valid(words): return all(0<word<NAN_16 for word in words)
        words=self.setting(self.holdings,MAX_CHARGE,2,'power_limits',valid)
        if not any(words): self.unread('power_limits',MAX_CHARGE,2)
        if not valid(words):
            self.fail('power_limits',MAX_CHARGE,'Invalid battery power limits','power_limits_invalid',2)
        return dict(zip(LIMITS,words))

    def operating_mode(self):
        # 0 is self-consumption.
        return self.setting(self.holdings,EMS_MODE,1,'operating_mode',lambda words: True)[0]

    def heartbeat(self):
        """Seconds until the device ends External EMS; 0 also when it has no heartbeat."""
        words=self.optional(self.holdings,HEARTBEAT,1,'heartbeat')
        return words[0] if words else 0

    def forget(self,address):
        """Read a setting again after a command that changes it."""
        self.settings.pop(address,None)


class SungrowModbus(BatteryDriver):
    info=PluginInfo('sungrow_modbus','Sungrow hybrid inverter / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # The heartbeat is a countdown in seconds, no stored setting. Sungrow states no figure for the others.
    write_durability=WriteDurability(volatile=frozenset({SETTINGS[HEARTBEAT]}))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=SungrowConnection(values)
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
        # Limits in the device as acknowledged, or as read before the first command (register -> 10 W), all that
        # this plugin may have left there, the registers that took their own value back, and refused raises.
        self.sent={}
        self.ours={address:set() for address in LIMITS}
        self.returnable=set()
        self.refusals={}
        # Largest powers told to a group of storages, which shares its command by them.
        self.reported=None
        # When the own limits were written back; the mark is kept until the device shows them.
        self.returned_at=None
        # Power of a charge from the grid that may be in effect; when its heartbeat was sent, None unless the whole
        # start was acknowledged; how often in a row that had not fallen; until when the device may still show
        # the mode of a charge that has ended.
        self.charging=None
        self.renewed_at=self.settle_until=None
        self.stuck=0
        # A charge from before a restart of Home Assistant may still run, or its mode may still be shown.
        self.leftover=True
        self.started_at=None
        # Since when the battery power does not follow the command, and whether the limits were sent once more
        # for that; attempts to charge without effect.
        self.deviation=None
        self.repeated=False
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        address-=self.connection.ADDRESS_OFFSET
        value=register_value(words)
        self.written(SETTINGS.get(address,f'register_{address}'),value*10 if address in LIMITS else value)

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
        self._watch(watts,soc)
        self._settle()
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements)

    def nameplate(self):
        """Size and maximum powers of the battery and whether the inverter measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            data=connection.inputs(RATINGS,RATINGS_COUNT,'battery_ratings')
            capacity=data[CAPACITY-RATINGS]
            limits=self._own_limits(connection.limit_words())
            # What the battery allows at the moment falls when it is cold, full or empty, but not for both
            # directions alike: the larger one is closest to its rating.
            battery=max((value for value in connection.battery_limits() if value),default=None)
            powers=[floor(min(value for value in (limits[address]*10,connection.rated_w,battery) if value))
                    for address in LIMITS]
            export=s32(connection.inputs(EXPORT,2,'grid'))
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            return BatteryNameplate(capacity*10 if 0<capacity<NAN_16 else None,*powers,hybrid=True,
                                    grid_meter=True if export else None)
        finally: self.client.close()

    def _own_limits(self,words):
        """The limits of the device without this plugin, in 10 W; ``words``: those it shows."""
        held={address:self.held_settings.get(SETTINGS[address]) for address in LIMITS}
        if all(held.values()): return held
        rated=(self.connection.rated_w or 0)//10
        # Left behind without the remembered values (or unknown), or left blocked by another control.
        left=self.limits_held is not False
        return {address:rated if rated and (left or word<LOWEST_OWN) else word for address,word in words.items()}

    def _limits(self):
        """The own limits, after a look at those in the device."""
        words=self.connection.limit_words()
        if self.limits_held is False: self.sent=dict(words)
        else:
            # From before a restart: a stick may go on showing them after the release.
            for address in LIMITS:
                if address not in self.sent: self.ours[address].add(words[address])
        return self._own_limits(words)

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """The own limits, or less if the battery allows less at the moment."""
        self.connection.identity()
        own=self._limits()
        self.reported=tuple(min(own[address]*10,limit or own[address]*10)
                            for address,limit in zip(LIMITS,self.connection.battery_limits()))
        return self.reported

    def _settle(self):
        """Clear the mark once the device shows the own limits again.

        A WiNet-S first goes on showing the state before the last commands and then, maybe for long, the limits of
        this plugin. Until they are gone they must not be taken for the user's, so the remembered values stay.
        A third value was set by somebody else.
        """
        if self.returned_at is None or monotonic()-self.returned_at<SETTLE_S: return
        try: words=self.connection.limit_words()
        except OSError:
            # The measurements are complete; the limits are asked again with the next ones.
            self.connection.diagnostics['failure']=None
            return
        if self.connection.settings[MAX_CHARGE][1]-self.returned_at<SETTLE_S: return
        if any(word!=self.held_settings.get(SETTINGS[address]) and word in self.ours[address]
               for address,word in words.items()): return
        self.returned_at=None
        for shown in self.ours.values(): shown.clear()
        self.hold_limits(False)

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        if watts is not None and self.charging is not None:
            if watts>=IDLE_W: self.failures=0
            # A nearly full battery takes little power; that is no failure.
            elif self.charging>EFFECT_MARGIN_W and soc is not None and soc<FULL_SOC: kind='idle'
        elif watts is not None and self.limits_held and self.connection.state!=EMERGENCY_CHARGE:
            charge,discharge=(self._in_effect(address) for address in LIMITS)
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation,self.repeated=None,False
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _in_effect(self,address):
        """The limit of this plugin in W; without one the inverter's own regulation is not judged."""
        word=self.sent.get(address)
        return NAN_16*10 if word is None or word==self.held_settings.get(SETTINGS[address]) else word*10

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _check_foreign(self):
        """Refuse to command a battery that something else drives; end an own charge from before a restart."""
        connection=self.connection
        mode=connection.operating_mode()
        now=monotonic()
        if self.started_at is None: self.started_at=now
        if mode not in FOREIGN_MODES:
            self.leftover=False
            return
        if mode==EXTERNAL_EMS:
            left=connection.heartbeat()
            # Our heartbeat counts down from HEARTBEAT_S; Sungrow's own managers use many minutes.
            if self.leftover and 0<left<=HEARTBEAT_S:
                self._stop_charging()
                return
            # Ended by the device meanwhile, only shown late.
            if not left: self.settle_until=max(self.settle_until or 0,self.started_at+SETTLE_S)
        if self.settle_until is not None and now<self.settle_until:
            connection.forget(EMS_MODE)
            return
        self.leftover=False
        connection.fail('operating_mode',EMS_MODE,'The battery is driven by another control','forcible_foreign')

    def _taken_over(self,left):
        """True when something else drives the battery since a charge of this plugin has begun.

        ``left``: the heartbeat in the device; that of another energy manager is longer.
        """
        self.connection.forget(EMS_MODE)
        mode=self.connection.operating_mode()
        return mode in (FORCED,POWER_PLANT) or mode==EXTERNAL_EMS and left>HEARTBEAT_S

    def _beat(self):
        """Send the heartbeat; False when the device does not count it down, i.e. is not in External EMS."""
        try: self.connection.send(HEARTBEAT,HEARTBEAT_S,'heartbeat')
        except ModbusError as error:
            if not refused(error): raise
            return False
        deadline=monotonic()+CONFIRM_S
        while not 0<self.connection.heartbeat()<=HEARTBEAT_S:
            if monotonic()>=deadline: return False
            sleep(CONFIRM_STEP_S)
        return True

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _renewed(self,watts):
        """Keep a charge alive; False when it has to be started (again)."""
        if self.charging is None: return False
        now=monotonic()
        age=None if self.renewed_at is None else now-self.renewed_at
        if age is not None and age<RENEW_S:
            if abs(watts-self.charging)>=STEP_W: self._set_charging_power(watts)
            return True
        left=self.connection.heartbeat()
        if self._taken_over(left):
            self._charge_ended()
            self.connection.fail('operating_mode',EMS_MODE,'The battery is driven by another control',
                                 'forcible_foreign')
        if age is None or age>=HEARTBEAT_S: return False
        # Shown late, it may be found at its start once or twice.
        self.stuck=self.stuck+1 if left>=HEARTBEAT_S else 0
        if self.stuck>=STUCK_BEATS:
            self._stop_charging()
            self._give_up_charging('The device would not end a charge on its own')
        if abs(watts-self.charging)>=STEP_W: self._set_charging_power(watts)
        # Otherwise the inverter has returned to self-consumption meanwhile.
        if not self._beat(): return False
        self.renewed_at=now
        return True

    def _charge(self,watts,own):
        """Charge the battery with ``watts`` from PV and the grid."""
        connection=self.connection
        if self.charging is not None and self._deviates('idle',START_S):
            self._stop_charging()
            self._give_up_charging('The battery does not follow the charging command')
        if self._renewed(watts): return
        # The limits also hold back a commanded charge. What the battery refuses at the moment stays marked.
        if self.limits_held is not False: self._give_back(own)
        # From here on the device may charge, even if an answer gets lost; it ends that on its own.
        self._set_charging_power(watts)
        now=monotonic()
        try:
            connection.send(COMMAND,CHARGE,'forcible_command')
            connection.send(EMS_MODE,EXTERNAL_EMS,'operating_mode')
            started=self._beat()
        except ModbusError as error:
            if not refused(error): raise
            started=False
        if not started:
            self._stop_charging(refusable=True)
            self._give_up_charging('The device refuses a charge, or would not end it on its own')
        self.renewed_at=now

    def _set_charging_power(self,watts):
        try: self.connection.send(COMMAND_POWER,watts,SETTINGS[COMMAND_POWER])
        except ModbusError as error:
            if not refused(error): raise
            if self.charging is not None: self._stop_charging()
            self._give_up_charging('The device refuses the charging power')
        self.charging=watts

    def _stop_charging(self,refusable=False):
        """Back to self-consumption after a charge of this plugin; one that something else runs now is left alone."""
        # Without a complete stop the charge does not count as running any more.
        self.renewed_at=None
        if self.charging is None or not self._taken_over(self.connection.heartbeat()):
            for address,value in ((COMMAND,STOP),(EMS_MODE,SELF_CONSUMPTION)):
                try: self.connection.send(address,value,SETTINGS[address])
                except ModbusError as error:
                    # A device that has refused to charge may refuse to end it as well.
                    if not refusable or not refused(error): raise
            self.settle_until=monotonic()+SETTLE_S
        self._charge_ended()

    def _charge_ended(self):
        self.charging=self.renewed_at=None
        self.stuck=0

    def _set_limit(self,address,word):
        """Write one limit; without an acknowledgement it is unknown and written again by the next command."""
        before=self.sent.pop(address,None)
        self.ours[address].add(word)
        try: self.connection.send(address,word,SETTINGS[address])
        except ModbusError as error:
            if refused(error) and before is not None: self.sent[address]=before
            raise
        self.sent[address]=word

    def _lower(self,address,word):
        """True when the limit in effect is known and not above ``word``."""
        return self.sent.get(address,NAN_16)<=word

    def _offer_limit(self,address,word):
        """Write a limit; returns the refusal if the device does not take it.

        Some devices refuse more than the battery takes at the moment. Then at least that is set.
        """
        refusal=self.refusals.get(address)
        if (refusal is not None and word>=refusal[0] and monotonic()-refusal[1]<REFUSED_S
                and self._lower(address,word)): return refusal[2]
        try: self._set_limit(address,word)
        except ModbusError as error:
            if not refused(error): raise
            self.refusals[address]=(word,monotonic(),error)
            ceiling=floor(self.connection.battery_limits()[LIMITS.index(address)]/10)
            if self.sent.get(address,0)<ceiling<word:
                try: self._set_limit(address,ceiling)
                except ModbusError as other:
                    if not refused(other): raise
            return error
        return None

    def _limit(self,own,wanted,*,repeat=False):
        """Set the limits (register -> 10 W); unchanged ones and small changes are not written."""
        for address in LIMITS:
            word,before=wanted[address],self.sent.get(address)
            ends=(SMALLEST,own[address])
            if before is None or repeat and word==before and word!=own[address]: pass
            elif word==before or abs(word-before)*10<STEP_W and word not in ends and before not in ends: continue
            # After a restart, or with an answer lost, a limit may be in effect already.
            if address not in self.returnable and (self.limits_held is False or before==own[address]):
                # Some devices refuse a value above what the battery takes at the moment, even their own one.
                # Such a limit could not be given back later, so it is not changed at all.
                try: self.connection.send(address,own[address],SETTINGS[address])
                except ModbusError as error:
                    if not refused(error): raise
                    self.connection.fail(SETTINGS[address],address,'The device would not take its own limit back',
                                         'limit_not_returnable')
                self.returnable.add(address)
            self._hold(own)
            refusal=self._offer_limit(address,word)
            # A refused raise leaves a lower limit in effect and is tried again; anything else is a failure.
            if refusal is not None and not self._lower(address,word): raise refusal

    def _hold(self,own):
        """Mark the device before a limit of this plugin is sent."""
        self.returned_at=None
        self.hold_limits(True,{SETTINGS[address]:word for address,word in own.items()})

    def _give_back(self,own):
        """Write back the limits the device had before; returns the refusal if it does not take one of them."""
        self._hold(own)
        # Not skipped because the device shows them already: a stick may show old values.
        refusals=[self._offer_limit(address,own[address]) for address in LIMITS if self.sent.get(address)!=own[address]]
        refusal=next((error for error in refusals if error is not None),None)
        # A refused one is tried again by the next release.
        if refusal is None: self.returned_at=monotonic()
        return refusal

    def _word(self,position,own,watts):
        """The limit for ``watts``, in 10 W."""
        address=LIMITS[position]
        if self.reported is not None and watts>=floor(self.reported[position]):
            # The battery itself is what limits: its value changes all the time and is not worth a write.
            before=self.sent.get(address)
            return before if before is not None and before*10>=watts else own[address]
        return min(own[address],max(SMALLEST,watts//10))

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.identity()
        own=self._limits()
        charge=min(own[MAX_CHARGE]*10,floor(command.charge_w))
        forced=command.mode=='grid_charge' and charge>=STEP_W
        if self.charging is not None and not forced: self._stop_charging()
        if self.charging is None: self._check_foreign()
        if forced: return self._charge(min(charge,connection.rated_w or charge),own)
        discharge=0 if command.mode in ('block_discharge','grid_charge') else floor(command.discharge_w)
        repeat=self._deviates('excess',REPEAT_S) and not self.repeated
        self._limit(own,{address:self._word(position,own,watts)
                         for position,(address,watts) in enumerate(zip(LIMITS,(charge,discharge)))},repeat=repeat)
        self.repeated=self.repeated or repeat
        if self._deviates('excess',EFFECT_S):
            connection.fail('power_limits',BATTERY_POWER,'The battery power stays beyond the limits',
                            'readback_mismatch',2)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if self.charging is None and (self.limits_held is False or self.returned_at is not None): return
        self.connection.identity()
        if self.charging is not None: self._stop_charging()
        if self.limits_held is False: return
        if self.limits_held is None:
            # The remembered marks cannot be read: the limits may be the user's own, and are not touched.
            self.connection.fail('power_limits',MAX_CHARGE,'Unknown whether limits are still set',
                                 'power_limits_invalid',2)
        refusal=self._give_back(self._limits())
        if refusal is not None: raise refusal


PLUGINS=(SungrowModbus,)
