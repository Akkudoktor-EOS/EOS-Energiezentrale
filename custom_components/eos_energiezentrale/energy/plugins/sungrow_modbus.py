"""Sungrow hybrid inverters (SH and MG series) over Modbus TCP.

Register numbers are those of Sungrow's "Communication Protocol of Residential Hybrid Inverter"; the address
on the wire is one lower. Numbers of 32 bits have their low word first. Meaning, signs and limits follow the
measurements on many installations collected under the MIT licence in
https://github.com/mkaiser/Sungrow-SHx-Inverter-Modbus-Home-Assistant, and the battery control of evcc (MIT).

Control (off by default) leaves self-consumption to the inverter and only lowers its two limits for charging
and discharging. The inverter keeps these limits until they are changed, so the values it had before are
remembered across a restart and written back by the release. Charging from the grid (off by default as well)
uses the mode "External EMS": without a new heartbeat the inverter itself returns to self-consumption. A charge in
which the heartbeat is not seen to fall is ended, since nothing else would do that if Home Assistant failed.
"""
from dataclasses import replace
from math import floor
from time import monotonic, sleep

from ._transport.falling import Falling
from ._transport.modbus_device import ModbusDevice, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, WriteDurability, bounded, house_consumption, parameters,
    plugin_operation, report_plugin_read,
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
# Running states with the grid, also while the portal limits the output, and without it (Sungrow, appendix 2). The
# others, e.g. standby, a warning, a fault or External EMS, do not tell.
SUPPLY = {**dict.fromkeys((0x0000,0x0040,0x8200),'grid'),**dict.fromkeys((0x1000,0x0041),'backup')}
# Running with less than the rated power, for hours or always on some devices; it does not tell either.
DERATING = (0x0080, 0x8100)
# Direction of the battery power in the power flow (13001).
CHARGING, DISCHARGING = 0x02, 0x04
NAN_16, NAN_SIGNED_16, NAN_SIGNED, NAN_UNSIGNED = 0xFFFF, 0x7FFF, 0x7FFFFFFF, 0xFFFFFFFF
# The inverter refuses a value out of range with this exception, and a WiNet-S that several programs ask any request.
DEVICE_FAILURE = 4

# The window of the state of charge, the limits and the ratings are settings: they are read this often.
SETTINGS_MAX_AGE_S = 60
# While the device answers with nothing usable, the values read before stand in for them for this long.
SETTINGS_KEPT_S = 900
# Without a new heartbeat the inverter ends a charge after this time, also when Home Assistant fails.
HEARTBEAT_S = 60
RENEW_S = 15
# While the heartbeat is not seen to fall it is renewed only this late, and the charge ends after so many seconds of
# that: the device does not count it down.
PROOF_S, UNPROVEN_S = 45, 135
# A stick that shows the heartbeat late needs longer for the proof.
UNPROVEN_LATE_S = 255
# A WiNet-S shows a written value late: wait this long for the first heartbeat, and for the mode after a charge.
# A limit that is neither the own one nor one of this plugin is the user's after that time.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
SETTLE_S = 360
# While it goes on showing an earlier limit of this plugin, the last one may not have been carried out: it is
# written again this often, then with a notice and, while control is on, only a few times a day.
REPEATS, LATE_S = 3, 6*3600
# The limits cannot be read back for this long after the release: that is reported.
UNREAD_S = 1800
# 0 W is refused; 10 W is the smallest limit. A device found with less than 100 W was left blocked by another
# control: its rated power is given back then.
SMALLEST, LOWEST_OWN = 1, 10
# Smaller changes of a limit or of the charging power are not worth a write.
STEP_W = 100
STEP = STEP_W//10
# A raise the device refused is tried again after this time when the battery may do what it can at the moment.
REFUSED_S = 300
# Otherwise, e.g. at 0 A in the cold, with the next command, and after each further refusal this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# After the release it is offered again this often.
OFFER_S = 3600
# A battery that allows less than this in both directions is cold: that says nothing about its size.
COLD_W = 2000
# The inverter follows a limit within a minute. Beyond it for longer, the limit is sent once more, then reported.
REPEAT_S, EFFECT_S = 75, 150
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up and tried again after a pause; after this many in a row only a few
# times a day (LATE_S), as an inverter in standby with an empty battery does not charge, but one that is awake does.
START_S = 180
RETRY_S = 900
ATTEMPTS = 3
IDLE_W = 100
# A changing power of this size at the grid connection tells that there is a grid.
GRID_W = 10
FULL_SOC = 95


def u32(words,offset=0):
    """An unsigned value, low word first; None when not available."""
    value=words[offset] | words[offset+1]<<16
    return None if value in (NAN_SIGNED,NAN_UNSIGNED) else value


def s32(words,offset=0):
    """A signed value, low word first; None when not available."""
    value=words[offset] | words[offset+1]<<16
    return None if value==NAN_SIGNED else value-(1<<32) if value>NAN_SIGNED else value


def usable_limits(words):
    """True when all are limits the device may have (in 10 W)."""
    return all(word is not None and 0<word<NAN_16 for word in words)


class SungrowConnection(ModbusDevice):
    ADDRESS_OFFSET=-1
    CHANCE=(DEVICE_FAILURE,)

    def __init__(self,values):
        super().__init__(values)
        self.rated_w=None
        self.state=self.supply=None
        # Power at the grid connection as last read.
        self.export=None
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
        known before stand in for it, but not for longer than SETTINGS_KEPT_S.
        """
        known=self.settings.get(address)
        if known is not None and monotonic()-known[1]<SETTINGS_MAX_AGE_S: return known[0]
        words=read(address,count,stage)
        if words is not None and not valid(words):
            return known[0] if known is not None and monotonic()-known[1]<SETTINGS_KEPT_S else words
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
        # Without a direction only a small power is certain; both at once, or a flow not available, tell nothing.
        return {CHARGING:power,DISCHARGING:-power,0:0 if power<IDLE_W else None}.get(flow & (CHARGING|DISCHARGING))

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        data=self.inputs(TELEMETRY,TELEMETRY_COUNT,'telemetry')
        if not any(data): self.unread('telemetry',TELEMETRY,TELEMETRY_COUNT)
        self.state=data[0]
        # The grid told last goes on to count: a status that disappears would pause the control. Backup keeps the time
        # of its report; the pause for it lasts until the grid is reported again.
        told=SUPPLY.get(self.state)
        export=bounded(s32(data,EXPORT-TELEMETRY),-1000000,1000000)
        # Power that flows through the grid connection and changes does tell, a value left from before does not.
        if self.state in DERATING and abs(export or 0)>=GRID_W and self.export not in (None,export): told='grid'
        self.export=export
        if told: self.supply=PowerSupplyReading(told,now)
        elif self.supply is not None and self.supply.mode=='grid': self.supply=replace(self.supply,sample=now)
        soc=watts=None
        # Without a battery its voltage is 0.
        if data[VOLTAGE-TELEMETRY] not in (0,NAN_16):
            soc=bounded(self.battery_soc(data[LEVEL-TELEMETRY]),0,100)
            watts=bounded(self.battery_power(data),-1000000,1000000)
        solar=bounded(u32(self.inputs(PV_POWER,2,'solar')),0,1000000)
        ac=bounded(s32(data,AC_POWER-TELEMETRY),-1000000,1000000)
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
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
        words=self.setting(self.holdings,MAX_CHARGE,2,'power_limits',usable_limits)
        if not any(words): self.unread('power_limits',MAX_CHARGE,2)
        if not usable_limits(words):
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
        # this plugin may have left there, the registers that took back their own value or what the battery takes,
        # and refused raises.
        self.sent={}
        self.ours={address:set() for address in LIMITS}
        self.returnable=set()
        self.refusals={}
        # Largest powers told to a group of storages, which shares its command by them.
        self.reported=None
        # When a limit was last written, how often again because the device showed an earlier one, and whether the
        # own ones were written back; the mark is kept until the device shows them.
        self.written_at=None
        self.repeats=0
        self.returned=False
        # What the release set instead of own limits the device refuses at the moment (register -> 10 W; None: not known
        # after a restart), and when the own ones were last offered again although the battery took no more.
        self.substitutes={}
        self.offered_at=None
        # Power of a charge from the grid that may be in effect; when its heartbeat was sent, None unless the whole
        # start was acknowledged; the heartbeat last shown (0: none to compare with), when it was last looked at, for
        # how many seconds it was not seen to fall and whether a fall would have been seen in that time; until when the
        # device may still show the mode of a charge that has ended.
        # True: the device refuses more power than the battery takes.
        self.charging=None
        # Commands sent for it and for one the device may still show, with their powers. They tell it from a charge of
        # another energy manager; None: not known after a restart.
        self.orders=set()
        self.renewed_at=self.settle_until=None
        self.shown=self.looked_at=self.unproven=0
        self.stuck=False
        self.capped=False
        # True: the device has counted a heartbeat of this plugin down, maybe before a restart.
        self.counts=None
        # Whether the device shows a heartbeat at once (None: not known yet), and how many charges in a row ended
        # without the proof that it falls.
        self.prompt=None
        self.unshown=0
        # When a charge was last ended, and whether one from before a restart may still run.
        self.stopped_at=None
        self.former=False
        # Since when the battery power does not follow the command, and whether the limits were sent once more
        # for that; attempts to charge without effect.
        self.deviation,self.falling=None,Falling()
        self.repeated=False
        self.failures=0
        # Attempts a busy stick refused, maybe by chance.
        self.chances=0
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
        try:
            soc,watts,measurements=self.connection.read(now)
            self._watch(watts,soc)
            self._confirm(now)
        except OSError as error: return supply_alone(self,error,self.connection.supply,now)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=self.connection.supply)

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
            if battery and battery<COLD_W: powers=[None,None]
            export=s32(connection.inputs(EXPORT,2,'grid'))
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            return BatteryNameplate(capacity*10 if 0<capacity<NAN_16 else None,*powers,hybrid=True,
                                    grid_meter=True if export else None)
        finally: self.client.close()

    def _own_limits(self,words):
        """The limits of the device without this plugin, in 10 W; ``words``: those it shows."""
        held={address:self.held_settings.get(SETTINGS[address]) for address in LIMITS}
        # Left behind without the remembered values (or unknown): the rated power.
        return held if usable_limits(held.values()) else self._users(words,left=self.limits_held is not False)

    def _users(self,words,left=False):
        """Limits shown by the device as those of the user; one left blocked by another control is not."""
        rated=(self.connection.rated_w or 0)//10
        return {address:rated if rated and (left or word<LOWEST_OWN) else word for address,word in words.items()}

    def _limits(self):
        """The own limits, after a look at those in the device."""
        words=self.connection.limit_words()
        if self.limits_held is False: self.sent=dict(words)
        else:
            # From before a restart: a stick may go on showing them after the release, or not show the last one,
            # most likely a block, before that.
            for address in LIMITS:
                if address not in self.sent: self.ours[address].update((words[address],SMALLEST))
        return self._own_limits(words)

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """The own limits, or less if the battery allows less at the moment."""
        self.connection.identity()
        own=self._limits()
        self.reported=tuple(min(own[address]*10,limit or own[address]*10)
                            for address,limit in zip(LIMITS,self.connection.battery_limits()))
        return self.reported

    def _confirm(self,now):
        """Compare the limits of the device with those sent; clear the mark once it shows the own ones again.

        A WiNet-S first goes on showing the state before the last commands and then, maybe for long, earlier
        limits of this plugin. Until they are gone they must not be taken for the user's, so the remembered values
        stay. A limit may also have been acknowledged without effect: it is written again. A third value was set
        by somebody else.
        """
        clock=monotonic()
        since=self.written_at if self.written_at is not None else clock-SETTLE_S
        if not self.limits_held or clock-since<SETTLE_S: return
        connection=self.connection
        try:
            words=connection.limit_words()
            if connection.settings[MAX_CHARGE][1]-since<SETTLE_S: return
            own=self._own_limits(words)
            # The own one may have been taken although the answer got lost. One left from before a restart is known now.
            self.substitutes={address:word or words[address] for address,word in self.substitutes.items()
                              if words[address]!=own[address]}
            meant={**own,**self.substitutes} if self.returned else self.sent
            # An unknown one is written by the next command.
            if any(address not in meant for address in words): return
            late=[address for address,word in words.items() if word!=meant[address] and word in self.ours[address]]
            self._note(late and self.repeats>=REPEATS,now)
            if late:
                # After the release only the few times: a later change by the user must not be undone.
                if self.repeats<REPEATS or not self.returned and clock-since>=LATE_S: self._repeat(late,meant)
                return
            self.repeats=0
            if not self.returned: return
            # From now on another value is the user's, also one that this plugin has set before.
            for shown in self.ours.values(): shown.clear()
            if self._still_substituted(words): return
        except OSError:
            # The measurements are complete; the limits are compared again with the next ones.
            connection.diagnostics['failure']=None
            # With control on, the next command reports it.
            if self.returned and clock-since>=UNREAD_S: self._note(True,now)
            return
        if self.charging is None and not self._settling():
            self.hold_limits(False)
            # The next takeover finds out again whether the device takes its own limits back.
            self.returnable.clear()
        # The mark also tells whose charge is running; the user may have changed the limits meanwhile.
        else: self._remember(self._users(words))

    def _still_substituted(self,words):
        """Offer own limits again that the device refused at the release; False when there are none left.

        One that the user has changed meanwhile is the own one from then on.
        """
        own=self._own_limits(words)
        self.substitutes={address:word for address,word in self.substitutes.items() if words[address]==word}
        if not self.substitutes: return False
        own.update({address:word for address,word in words.items() if address not in self.substitutes})
        self._remember(own)
        # The own one may have been refused by chance; without that it only helps when the battery takes more.
        due=self.offered_at is None or monotonic()-self.offered_at>=OFFER_S
        if due: self.offered_at=monotonic()
        for address,word in tuple(self.substitutes.items()):
            if not due and self._exhausted(address): continue
            self.connection.forget(MAX_CHARGE)
            if self.connection.limit_words()[address]!=word: continue
            # It may go on being shown for a while.
            self.ours[address].add(word)
            if self._offer_limit(address,own[address]) is None: del self.substitutes[address]
            else: self.substitutes[address]=self.sent.get(address,word)
        # A refusal is no failure of the measurements.
        self.connection.diagnostics['failure']=None
        return True

    def _repeat(self,late,meant):
        """Write limits again that the device does not show: at once after the release, else with the next command."""
        self.repeats=min(self.repeats+1,REPEATS)
        for address in late:
            if self.returned: self._set_limit(address,meant[address])
            else: self.sent.pop(address)

    def _note(self,failing,now):
        """One notice while a limit stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The inverter does not show the limits sent',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        if watts is not None and self.charging is not None:
            if watts>=IDLE_W: self.failures=self.chances=0
            # A nearly full battery takes little power; that is no failure.
            elif self.charging>EFFECT_MARGIN_W and soc is not None and soc<FULL_SOC: kind='idle'
        elif watts is not None and self.limits_held and self.connection.state!=EMERGENCY_CHARGE:
            charge,discharge=(self._in_effect(address) for address in LIMITS)
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation,self.repeated=None,False
        elif self.deviation is None or self.deviation[0]!=kind:
            self.deviation=(kind,monotonic())
            self.falling.start(watts)
        # Some inverters take minutes to come down.
        elif kind=='excess' and self.falling.goes_on(watts): self.deviation=(kind,monotonic())

    def _in_effect(self,address):
        """The limit of this plugin in W; without one the inverter's own regulation is not judged."""
        word=self.sent.get(address)
        return NAN_16*10 if word is None or word==self.held_settings.get(SETTINGS[address]) else word*10

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _settling(self):
        """True while the device may still show, or even run, a charge of this plugin that has ended."""
        if self.settle_until is None:
            # The mark tells whether one ran before a restart of Home Assistant.
            self.former=SETTINGS[COMMAND] in self.held_settings
            if self.former: self.orders=None
            self.settle_until=monotonic()+SETTLE_S if self.former else 0
        return self.former or monotonic()<self.settle_until

    def _end_former_charge(self):
        """End a charge of this plugin that is not over yet; False when the device shows none of its own."""
        connection,settling=self.connection,self._settling()
        if self.counts is None: self.counts=SETTINGS[COMMAND] in self.held_settings
        if not (settling or self.counts): return False
        mode=connection.operating_mode()
        if mode!=EXTERNAL_EMS:
            # A stick may show the charge only later; its end is sent once, whatever the device shows.
            if self.former and mode not in FOREIGN_MODES: self._stop_charging()
            return False
        left=connection.heartbeat()
        if left and not settling or self._anothers(left): return False
        # Once the device has acknowledged the end, it may only be shown late, by some sticks after many minutes; one
        # that still counts down by the next time was not carried out. Without that, 0 does not tell that it is over.
        if self.former or left and monotonic()-self.stopped_at>=HEARTBEAT_S: self._stop_charging()
        if settling: connection.forget(EMS_MODE)
        return True

    def _check_foreign(self):
        """Refuse to command a battery that something else drives."""
        if not self._end_former_charge() and self.connection.operating_mode() in FOREIGN_MODES:
            self.connection.fail('operating_mode',EMS_MODE,'The battery is driven by another control',
                                 'forcible_foreign')

    def _anothers(self,left):
        """True when External EMS with ``left`` seconds of its heartbeat runs the command of another energy manager.

        The heartbeat of this plugin counts down from HEARTBEAT_S; Sungrow's own managers use many minutes. Something
        may also have raised it in a charge of this plugin.
        """
        if left<=HEARTBEAT_S: return False
        command,power=self.connection.holdings(COMMAND,2,SETTINGS[COMMAND])
        if self.orders is None: return command not in (CHARGE,STOP)
        return (command,power if command==CHARGE else None) not in self.orders

    def _order(self,command,power=None):
        """Remember a command before it is sent: it may be carried out although the answer gets lost."""
        if self.orders is not None: self.orders.add((command,power))

    def _taken_over(self,left):
        """True when something else drives the battery since a charge of this plugin has begun.

        ``left``: the heartbeat in the device.
        """
        self.connection.forget(EMS_MODE)
        mode=self.connection.operating_mode()
        return mode in (FORCED,POWER_PLANT) or mode==EXTERNAL_EMS and self._anothers(left)

    def _beat(self):
        """Send the heartbeat; False when a device that has always shown it at once does not any more.

        Then it may have left External EMS, or shows it late from now on. For a late one the charge goes on, and
        whether the heartbeat falls decides.
        """
        # The device may take it even if the answer gets lost, and show another value than before from then on.
        self.shown=0
        self.connection.send(HEARTBEAT,HEARTBEAT_S,'heartbeat')
        deadline=monotonic()+CONFIRM_S
        while not 0<(left:=self.connection.heartbeat())<=HEARTBEAT_S:
            if self.prompt is False: return True
            if monotonic()>=deadline:
                before,self.prompt=self.prompt,False
                return not before
            sleep(CONFIRM_STEP_S)
        if self.prompt is None: self.prompt=True
        self.shown=left
        self.counts=True
        return True

    def _prove(self,left,expired):
        """Look for the proof that the device would end the charge on its own: the heartbeat falls.

        All the time counts in which it was not seen to, also while there is nothing to compare it with. Only a gap
        counts no longer than the heartbeat lasts: then the charge is over.
        """
        before,now=self.shown,monotonic()
        if 0<left<before: self.unproven,self.unshown,self.stuck=0,0,False
        # At 0 it may have run out; before that it is an empty answer, which proves nothing.
        elif left or not expired:
            self.unproven+=min(now-self.looked_at,HEARTBEAT_S)
            self.stuck=self.stuck or before>0
        self.shown,self.looked_at=left or before,now

    def _give_up_charging(self,message,error=None):
        """Control holds the charge instead until the next attempt."""
        pause=RETRY_S
        if getattr(error,'exception_code',None)!=DEVICE_FAILURE: self.failures+=1
        else:
            # Refused by a busy stick, maybe: that says nothing about the next attempt, but it comes later each time.
            pause=min(RETRY_S*2**self.chances,LATE_S)
            self.chances+=1
        self.retry_at=monotonic()+(LATE_S if self.failures>=ATTEMPTS else pause)
        raise GridChargeUnavailable(message)

    def _renewed(self,watts,own):
        """Keep a charge alive; False when it has to be started (again)."""
        if self.charging is None: return False
        now=monotonic()
        age=None if self.renewed_at is None else now-self.renewed_at
        left=self.connection.heartbeat()
        if self._taken_over(left):
            self._charge_ended()
            self.connection.fail('operating_mode',EMS_MODE,'The battery is driven by another control',
                                 'forcible_foreign')
        expired=age is None or age>=HEARTBEAT_S
        self._prove(left,expired)
        if self.unproven>=(UNPROVEN_LATE_S if self.prompt is False else UNPROVEN_S):
            # Not tried again: it would go on charging if Home Assistant failed during the attempt. Lost answers are
            # no fault of the heartbeat, but then nothing tells that the charge would end: that, and one that a stick
            # may only show too late, gets a few attempts.
            self.unshown+=1
            if self.stuck or self.unshown>=ATTEMPTS: self.grid_charge=False
            self._stop_charging()
            self._give_up_charging('The device would not end a charge on its own')
        if expired: return False
        # Held back by the battery at the start of the charge: tried again after a pause.
        if not self.returned: self._give_back(own)
        # The import limit may be what asks for less.
        if watts<self.charging or watts-self.charging>=STEP_W: self._set_charging_power(watts,running=True)
        # At 0 the charge may have been ended in the app.
        if age<(PROOF_S if self.stuck and left else RENEW_S): return True
        # Otherwise the inverter has returned to self-consumption meanwhile.
        try:
            if not self._beat(): return False
        except ModbusError as error:
            if not refused(error): raise
            # Sent again with the next command while the last one counts down.
            return error.exception_code==DEVICE_FAILURE
        self.renewed_at=now
        return True

    def _charge(self,watts,own):
        """Charge the battery with ``watts`` from PV and the grid."""
        connection=self.connection
        watts=self._charging_power(watts)
        if self.charging is not None and self._deviates('idle',START_S):
            self._stop_charging()
            self._give_up_charging('The battery does not follow the charging command')
        if self._renewed(watts,own): return
        # The limits also hold back a commanded charge. What the battery refuses at the moment stays marked.
        if self.limits_held is False: self.returned=True
        else: self._give_back(own)
        # From here on the device may charge, even if an answer gets lost or Home Assistant is restarted; it ends
        # that on its own.
        self._remember(own,charge=True)
        # A start before may have been carried out without an answer.
        running=self.charging is not None
        if not running and not self._settling(): self.orders=set()
        self._set_charging_power(watts)
        now=self.looked_at=monotonic()
        # The start may change the heartbeat by itself, even if its answer gets lost.
        self.shown=0
        try:
            connection.send(COMMAND,CHARGE,'forcible_command')
            connection.send(EMS_MODE,EXTERNAL_EMS,'operating_mode')
        except ModbusError as error:
            if not refused(error): raise
            if running: self._stop_charging()
            else:
                # Nothing runs in the former mode, and a device without this one may not take that back as well.
                self._stop_command()
                self._charge_ended()
            self._give_up_charging('The device refuses a charge',error)
        try:
            # Not shown at once any more: the charge goes on like with a device that shows it late.
            self._beat()
        except ModbusError as error:
            if not refused(error): raise
            # Without the heartbeat nothing would end the charge. If that fails, the next command tries it again.
            self._stop_charging()
            self._give_up_charging('The device refuses the heartbeat',error)
        self.renewed_at=now

    def _charging_power(self,watts):
        """At most what the battery takes at the moment, for a device that refuses more."""
        most=floor(self.connection.battery_limits()[0]) if self.capped else 0
        return min(watts,most or watts)

    def _set_charging_power(self,watts,running=False):
        """Set the power of a charge that is about to start, or of a ``running`` one."""
        self._order(CHARGE,watts)
        try: self.connection.send(COMMAND_POWER,watts,SETTINGS[COMMAND_POWER])
        except ModbusError as error:
            if not refused(error): raise
            self.capped=True
            self.connection.forget(RATINGS)
            less=self._charging_power(watts)
            if less<watts: return self._set_charging_power(less,running)
            if self.charging is not None:
                # More is offered again with the next command; less must not wait.
                if running and watts>self.charging: return None
                self._stop_charging()
            self._give_up_charging('The device refuses the charging power',error)
        self.charging=watts

    def _stop_command(self):
        """End the charging command; refused, it has no effect in self-consumption."""
        self._order(STOP)
        try: self.connection.send(COMMAND,STOP,SETTINGS[COMMAND])
        except ModbusError as error:
            if not refused(error): raise

    def _stop_charging(self):
        """Back to self-consumption after a charge of this plugin; one that something else runs now is left alone."""
        # Without a complete stop the charge does not count as running any more, but it is stopped again.
        self.renewed_at=None
        if self.charging is None or not self._taken_over(self.connection.heartbeat()):
            self._stop_command()
            self.connection.send(EMS_MODE,SELF_CONSUMPTION,SETTINGS[EMS_MODE])
        self._charge_ended()

    def _charge_ended(self):
        # That of a charge from before a restart is not prolonged: something else may keep the mode.
        if self.charging is not None: self.settle_until=monotonic()+SETTLE_S
        self.charging=self.renewed_at=None
        self.stopped_at,self.former=monotonic(),False
        self.unproven,self.stuck=0,False

    def _set_limit(self,address,word):
        """Write one limit; without an acknowledgement it is unknown and written again by the next command."""
        before,since=self.sent.pop(address,None),self.written_at
        self.ours[address].add(word)
        self.written_at=monotonic()
        try: self.connection.send(address,word,SETTINGS[address])
        except ModbusError as error:
            if refused(error):
                # Nothing was changed, so there is nothing new to wait for.
                self.written_at=since
                if before is not None: self.sent[address]=before
            raise
        self.sent[address]=word

    def _lower(self,address,word):
        """True when the limit in effect is not above ``word``; when it is unknown, the device has to show less."""
        return self.sent.get(address,self.connection.limit_words()[address]+1)<=word

    def _ceiling(self,address):
        """What the battery allows at the moment, in 10 W; None when that is not known."""
        limits=self.connection.battery_limits()
        return floor(limits[LIMITS.index(address)]/10) if any(limits) else None

    def _instead(self,address,word):
        """Limits to try in place of a refused ``word``: what the battery takes, or a little less.

        The device may calculate with another voltage, or take somewhat less than the battery does.
        """
        self.connection.forget(RATINGS)
        ceiling=self._ceiling(address) or 0
        return [less for less in (ceiling,ceiling*9//10) if 0<less<word]

    def _exhausted(self,address,word=None):
        """True when the limit in effect (or ``word``) is about what the battery takes at the moment."""
        ceiling=self._ceiling(address)
        return ceiling is not None and (self.sent.get(address,0) if word is None else word)>=ceiling*9//10

    def _offer_limit(self,address,word):
        """Write a limit; returns the refusal if the device does not take it.

        Some devices refuse more than the battery takes at the moment. Then at least that is set.
        """
        # A lower limit in between has to be raised again at once.
        least,until,error,tries=self.refusals.pop(address,(None,0,None,0))
        if least is not None and word>=least and monotonic()<until:
            self.refusals[address]=(least,until,error,tries)
            return error
        refusal=self._try_limit(address,word)
        if refusal is None: return None
        before=self.sent.get(address)
        for less in self._instead(address,word):
            if before is not None and less-before<STEP or self._try_limit(address,less) is None: break
        before=self.sent.get(address)
        if before is not None and before<word:
            # Not when the battery takes nothing: that soon changes.
            lasting=self._ceiling(address) and self._exhausted(address)
            pause=REFUSED_S if lasting else min(REFUSED_MOST_S,tries*REFUSED_STEP_S)
            self.refusals[address]=(word,monotonic()+pause,refusal,tries+1)
        return refusal

    def _try_limit(self,address,word):
        """Write a limit; returns the refusal if the device does not take it."""
        try: self._set_limit(address,word)
        except ModbusError as error:
            if not refused(error): raise
            return error
        return None

    def _limit(self,own,wanted,*,repeat=False):
        """Set the limits (register -> 10 W); unchanged ones and small changes are not written."""
        for address in LIMITS:
            # Where the battery takes nothing, e.g. a full one, no limit is needed, and some devices refuse any then.
            if self._ceiling(address)==0: continue
            word,before=wanted[address],self.sent.get(address)
            ends=(SMALLEST,own[address])
            if before is None or repeat and word==before and word!=own[address]: pass
            elif word==before or abs(word-before)*10<STEP_W and word not in ends and before not in ends:
                if before!=own[address]:
                    # Left behind by another control, or under another address, and to be given back as well.
                    self.ours[address].add(before)
                    self._hold(own)
                continue
            # After a restart, or with an answer lost, a limit may be in effect already.
            if address not in self.returnable and (self.limits_held is False or before==own[address]):
                # Some devices refuse a value above what the battery takes at the moment, even their own one, which for
                # an SH-T is far above it from the start. Then the release sets what the battery takes. A limit that
                # could not be raised again at all is not changed.
                try: self.connection.send(address,own[address],SETTINGS[address])
                except ModbusError as error:
                    if not refused(error): raise
                    if not self._substitute(address,own):
                        self.connection.fail(SETTINGS[address],address,'The device would not take its own limit back',
                                             'limit_not_returnable')
                self.returnable.add(address)
            self._hold(own)
            refusal=self._offer_limit(address,word)
            # A refused raise leaves a lower limit in effect and is tried again; anything else is a failure.
            if refusal is not None and not self._lower(address,word): raise refusal

    def _substitute(self,address,own):
        """Set what the battery takes at the moment instead of a refused own limit; False when that does not work."""
        instead,held=self._instead(address,own[address]),self.limits_held
        if instead: self._hold(own)
        for less in instead:
            if self._try_limit(address,less) is None: return True
        # Nothing was changed.
        if instead and held is False: self.hold_limits(False)
        return False

    def _hold(self,own):
        """Mark the device before a limit of this plugin is sent."""
        self.returned=False
        # Still shown after it, the own one tells that the command was not carried out.
        for address,word in own.items(): self.ours[address].add(word)
        self._remember(own)

    def _remember(self,own,charge=False):
        """Mark the device with its own limits, and with a charge of this plugin that runs or may still be shown."""
        values={SETTINGS[address]:word for address,word in own.items()}
        if charge or self.charging is not None or self._settling(): values[SETTINGS[COMMAND]]=CHARGE
        self.hold_limits(True,values)

    def _give_back(self,own):
        """Write back the limits the device had before; returns the refusal if it does not take one of them."""
        # Not skipped because the device shows them already: a stick may show old values.
        refusals=[self._offer_limit(address,own[address]) for address in LIMITS if self.sent.get(address)!=own[address]]
        refusal=next((error for error in refusals if error is not None),None)
        # A refused one is tried again by the next release.
        self.returned=refusal is None
        self.substitutes.clear()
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
        if self.charging is None:
            # A charge takes the battery over: whether something else drives it must not be known from before.
            if forced: connection.forget(EMS_MODE)
            self._check_foreign()
            if forced and self._ceiling(MAX_CHARGE)==0:
                raise GridChargeUnavailable('The battery takes nothing at the moment, e.g. in the cold')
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
        if self.charging is None and (self.limits_held is False or self.returned): return
        connection=self.connection
        connection.identity()
        if self.charging is not None: self._stop_charging()
        else: self._end_former_charge()
        if self.limits_held is None:
            # The remembered marks cannot be read: the limits may be the user's own, and are not touched.
            connection.fail('power_limits',MAX_CHARGE,'Unknown whether limits are still set','power_limits_invalid',2)
        own=self._limits()
        refusal=self._give_back(own)
        if refusal is None: return
        # Unknown after a restart: the device tells once what it shows can no longer be late.
        if any(address not in self.sent for address in LIMITS): self.written_at=monotonic()
        limits={**connection.limit_words(),**self.sent}
        if any(word!=own[address] and not self._exhausted(address,word) for address,word in limits.items()):
            raise refusal
        # Only the battery itself limits now; the own limits are offered again.
        self.substitutes={address:self.sent.get(address) for address in LIMITS if self.sent.get(address)!=own[address]}
        self.returned=True


PLUGINS=(SungrowModbus,)
