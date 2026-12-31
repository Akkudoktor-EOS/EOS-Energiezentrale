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

from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, connection_fields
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
NAN_16, NAN_SIGNED, NAN_UNSIGNED = 0xFFFF, 0x7FFFFFFF, 0xFFFFFFFF

# The window of the state of charge, the limits and the ratings are settings: they are read this often.
SETTINGS_MAX_AGE_S = 60
# Without a new heartbeat the inverter ends a charge after this time, also when Home Assistant fails.
HEARTBEAT_S = 60
RENEW_S = 15
# A WiNet-S shows a written value late: wait this long for the heartbeat, and for the mode after a charge.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
SETTLE_S = 120
# 0 W is refused; 10 W is the smallest limit. A device found with less than 100 W was left blocked by another
# control: its rated power is given back then.
SMALLEST, LOWEST_OWN = 1, 10
# Smaller changes of a limit or of the charging power are not worth a write.
STEP_W = 100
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
        if code>>8 not in HYBRIDS:
            self.fail('identity',DEVICE_TYPE,'Expected a Sungrow hybrid inverter','device_identity')
        self.rated_w=rated*100 if 0<rated<NAN_16 else None

    def setting(self,read,address,count,stage):
        """Registers that rarely change, asked again only after SETTINGS_MAX_AGE_S."""
        known=self.settings.get(address)
        if known is None or monotonic()-known[1]>=SETTINGS_MAX_AGE_S:
            known=self.settings[address]=(read(address,count,stage),monotonic())
        return known[0]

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
        if power==NAN_16: return None
        power=min(power,65536-power)
        return power if flow & CHARGING else -power if flow & DISCHARGING else 0

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        data=self.inputs(TELEMETRY,TELEMETRY_COUNT,'telemetry')
        # A busy WiNet-S answers with zeros now and then.
        if not any(data): self.fail('telemetry',TELEMETRY,'Empty measurements','invalid_response',TELEMETRY_COUNT)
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
        """What the battery itself allows at present (charge W, discharge W); None where it does not say."""
        data=self.setting(self.inputs,RATINGS,RATINGS_COUNT,'battery_ratings')
        volts=self.setting(self.inputs,VOLTAGE,1,'battery_voltage')[0]
        amps=(data[address-RATINGS] for address in (CHARGE_AMPS,DISCHARGE_AMPS))
        # 0 A is no reading: a full battery reports it for charging, one without this value for both.
        return tuple(value*volts/10 if 0<value<1000 and 0<volts<NAN_16 else None for value in amps)

    def limit_words(self):
        """The two limits as set in the device, in 10 W."""
        words=self.setting(self.holdings,MAX_CHARGE,2,'power_limits')
        if any(not 0<word<NAN_16 for word in words):
            self.fail('power_limits',MAX_CHARGE,'Invalid battery power limits','power_limits_invalid',2)
        return dict(zip(LIMITS,words))

    def operating_mode(self):
        return self.setting(self.holdings,EMS_MODE,1,'operating_mode')[0]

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
        # Limits the device has acknowledged (register -> 10 W), and the registers that took their own value back.
        self.sent={}
        self.returnable=set()
        # Power of a charge from the grid in effect, when its heartbeat was sent and until when the device
        # may still show the mode of one that has ended.
        self.charging=None
        self.renewed_at=self.settle_until=None
        # A charge from before a restart of Home Assistant may still run for a moment.
        self.leftover=self.enabled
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
            limits=self._own_limits()
            present=connection.battery_limits()
            # A full battery reports no charging current; both directions are rated alike then.
            powers=[floor(min(value for value in (limits[address]*10,connection.rated_w,own or other) if value))
                    for address,own,other in zip(LIMITS,present,reversed(present))]
            export=s32(connection.inputs(EXPORT,2,'grid'))
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            return BatteryNameplate(capacity*10 if 0<capacity<NAN_16 else None,*powers,hybrid=True,
                                    grid_meter=True if export else None)
        finally: self.client.close()

    def _own_limits(self):
        """The limits of the device without this plugin, in 10 W."""
        connection=self.connection
        held={address:self.held_settings.get(SETTINGS[address]) for address in LIMITS}
        if self.limits_held and all(held.values()): return held
        words=connection.limit_words()
        rated=(connection.rated_w or 0)//10
        # After a restart without the remembered values, or left blocked by another control.
        return {address:rated if rated and (self.limits_held or word<LOWEST_OWN) else word
                for address,word in words.items()}

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        own=self._own_limits()
        present=self.connection.battery_limits()
        return tuple(min(own[address]*10,limit or own[address]*10) for address,limit in zip(LIMITS,present))

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        if watts is not None and self.charging is not None:
            if watts>=IDLE_W: self.failures=0
            # A nearly full battery takes little power; that is no failure.
            elif self.charging>EFFECT_MARGIN_W and soc is not None and soc<FULL_SOC: kind='idle'
        elif watts is not None and self.sent and self.connection.state!=EMERGENCY_CHARGE:
            charge=self.sent.get(MAX_CHARGE,NAN_16)*10
            discharge=self.sent.get(MAX_DISCHARGE,NAN_16)*10
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation,self.repeated=None,False
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _check_foreign(self):
        """Refuse to command a battery that something else drives; end an own charge from before a restart."""
        connection=self.connection
        mode=connection.operating_mode()
        if mode not in FOREIGN_MODES:
            self.leftover=False
            return
        # Our heartbeat counts down from HEARTBEAT_S; Sungrow's own managers use many minutes.
        if (self.leftover and mode==EXTERNAL_EMS
                and 0<connection.holdings(HEARTBEAT,1,'heartbeat')[0]<=HEARTBEAT_S):
            self._stop_charging()
            return
        if self.settle_until is not None and monotonic()<self.settle_until:
            connection.forget(EMS_MODE)
            return
        connection.fail('operating_mode',EMS_MODE,'The battery is driven by another control','forcible_foreign')

    def _beat(self):
        """Send the heartbeat; False when the device does not count it down, i.e. is not in External EMS."""
        self.connection.send(HEARTBEAT,HEARTBEAT_S,'heartbeat')
        deadline=monotonic()+CONFIRM_S
        while not 0<self.connection.holdings(HEARTBEAT,1,'heartbeat')[0]<=HEARTBEAT_S:
            if monotonic()>=deadline: return False
            sleep(CONFIRM_STEP_S)
        return True

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _charge(self,watts):
        """Charge the battery with ``watts`` from PV and the grid."""
        connection=self.connection
        if self.charging is not None and self._deviates('idle',START_S):
            self._stop_charging()
            self._give_up_charging('The battery does not follow the charging command')
        now=monotonic()
        if self.charging is not None and now-self.renewed_at<HEARTBEAT_S:
            if abs(watts-self.charging)>=STEP_W: self._set_charging_power(watts)
            if now-self.renewed_at<RENEW_S: return
            if self._beat():
                self.renewed_at=now
                return
            # The inverter has returned to self-consumption meanwhile: start again.
        # The limits also hold back a commanded charge. What the battery refuses at the moment stays marked.
        self._give_back()
        self._set_charging_power(watts)
        # From here on the device may charge, even if its answer gets lost; it ends that on its own.
        self.renewed_at=now
        connection.send(COMMAND,CHARGE,'forcible_command')
        connection.send(EMS_MODE,EXTERNAL_EMS,'operating_mode')
        try: beating=self._beat()
        except ModbusError as error:
            if error.exception_code!=ILLEGAL_ADDRESS: raise
            beating=False
        if not beating:
            self._stop_charging()
            self._give_up_charging('The device would not end a charge on its own')

    def _set_charging_power(self,watts):
        try: self.connection.send(COMMAND_POWER,watts,SETTINGS[COMMAND_POWER])
        except ModbusError as error:
            if error.exception_code is None: raise
            if self.charging is not None: self._stop_charging()
            self._give_up_charging('The device refuses the charging power')
        self.charging=watts

    def _stop_charging(self):
        """Back to self-consumption after a charge of this plugin."""
        self.connection.send(COMMAND,STOP,'forcible_command')
        self.connection.send(EMS_MODE,SELF_CONSUMPTION,'operating_mode')
        self.connection.forget(EMS_MODE)
        self.settle_until=monotonic()+SETTLE_S
        self.charging=self.renewed_at=self.deviation=None
        self.leftover=False

    def _present_limits(self):
        """The limits in effect: as acknowledged, else as the device reports them."""
        return {**self.connection.limit_words(),**self.sent}

    def _set_limit(self,address,word):
        """Write one limit; without an acknowledgement it is read again before the next command."""
        self.sent.pop(address,None)
        self.connection.forget(MAX_CHARGE)
        self.connection.send(address,word,SETTINGS[address])
        self.sent[address]=word

    def _limit(self,wanted,*,repeat=False):
        """Set the limits (register -> 10 W); unchanged ones and small changes are not written."""
        own,present=self._own_limits(),self._present_limits()
        for address in LIMITS:
            word,before=wanted[address],present[address]
            ends=(SMALLEST,own[address])
            if repeat and word==before and word!=own[address]: pass
            elif word==before or abs(word-before)*10<STEP_W and word not in ends and before not in ends: continue
            # After a restart the limit is in effect already.
            if address not in self.returnable and not (self.limits_held and before!=own[address]):
                # Some devices refuse a value above what the battery takes at the moment, even their own one.
                # Such a limit could not be given back later, so it is not changed at all.
                try: self.connection.send(address,own[address],SETTINGS[address])
                except ModbusError as error:
                    if error.exception_code is None: raise
                    self.connection.fail(SETTINGS[address],address,'The device would not take its own limit back',
                                         'limit_not_returnable')
                self.returnable.add(address)
            self.hold_limits(True,{SETTINGS[key]:value for key,value in own.items()})
            self._set_limit(address,word)

    def _give_back(self):
        """Write back the limits the device had before; returns the refusal if it does not take one of them."""
        if not self.limits_held: return None
        own,present,refused=self._own_limits(),self._present_limits(),None
        for position,address in enumerate(LIMITS):
            if present[address]==own[address]: continue
            try: self._set_limit(address,own[address])
            except ModbusError as error:
                if error.exception_code is None: raise
                refused=error
                # Until then at least what the battery takes at the moment.
                ceiling=floor((self.connection.battery_limits()[position] or 0)/10)
                if present[address]<ceiling<own[address]: self._set_limit(address,ceiling)
        # A refused one keeps the mark and is tried again by the next release.
        if refused is None:
            self.sent={}
            self.deviation=None
            self.hold_limits(False)
        return refused

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.identity()
        if self.charging is None: self._check_foreign()
        maximum=self.power_limits(states)
        charge=floor(min(maximum[0],command.charge_w))
        if command.mode=='grid_charge' and charge>=STEP_W:
            return self._charge(min(charge,connection.rated_w or charge))
        if self.charging is not None: self._stop_charging()
        blocked=command.mode in ('block_discharge','grid_charge')
        discharge=0 if blocked else floor(min(maximum[1],command.discharge_w))
        own=self._own_limits()
        repeat=self._deviates('excess',REPEAT_S) and not self.repeated
        # What the battery allows at present changes all the time; without a lower wish the own limit stays.
        self._limit({address:own[address] if watts>=floor(limit) else min(own[address],max(SMALLEST,watts//10))
                     for address,watts,limit in zip(LIMITS,(charge,discharge),maximum)},repeat=repeat)
        self.repeated=self.repeated or repeat
        if self._deviates('excess',EFFECT_S):
            connection.fail('power_limits',BATTERY_POWER,'The battery power stays beyond the limits',
                            'readback_mismatch',2)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if self.charging is None and not self.limits_held: return
        self.connection.identity()
        if self.charging is not None: self._stop_charging()
        refused=self._give_back()
        if refused is not None: raise refused


PLUGINS=(SungrowModbus,)
