"""GoodWe hybrid inverters over Modbus TCP: ET and EH read and controlled, BT, BH and others only read.

Registers, units and modes are those of GoodWe's "Third-Party EMS Protocol MODBUS" (V0.1.13); its numbers are
the addresses on the wire. The signs of battery and meter and the series in the serial number follow evcc
(https://github.com/evcc-io/evcc) and goodwe (https://github.com/marcelblijleven/goodwe), both MIT.

GoodWe has no volatile limits for charging and discharging. Control (off by default) therefore only chooses one
of three modes: self-use, battery at rest, battery charged with a power. A limit in between is kept by changing
the mode with the measured surplus.

What the inverter does 30 s after the last command is a setting of its installer (47505): back to self-use,
keep the last mode, or SHUT DOWN, PV included. This plugin reads it before it starts to write and refuses any
other value than the first two. A device was seen to shut down after a single command nevertheless: so the
plugin watches the inverter after every release and keeps it running if that happens.

Devices and their network modules show a written value late and now and then answer with nothing but zeros.
Neither may look like another control, a shutdown or a completed release.
"""
import logging
from math import ceil, floor
import re
import struct
from time import monotonic

from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginContractError, PluginField, PluginInfo, PowerSupplyReading, WriteDurability, bounded,
    house_consumption, parameters, plugin_operation, report_plugin_read,
)

_LOGGER = logging.getLogger(__name__)

# Identity: rated power in W, one more, serial number with the series as its first three letters after the digits.
IDENTITY, IDENTITY_COUNT, SERIAL = 35001, 10, 2
SERIES = re.compile(r'\d(?:K\d*)?([A-Z]{3})')
# ET and EH up to 50 kW take the commands below. PV inverters and the former ES series have other registers.
CONTROLLED = frozenset({'ETU','ETL','ETR','ETT','ETF','EHU','EHR','EHB'})
RATINGS_W = 3000, 50000
OTHER_REGISTERS = frozenset({'DTU','DTS','KMT','MSU','MST','MSC','DSN','DTN','DST','NSU','SSN','SST','SSX','SSY','PSB',
                             'PSC','ESU','EMU','ESA','BPS','BPU','EMJ','IJL'})
# BT and BH are battery inverters next to a PV inverter of its own.
BATTERY_INVERTERS = ('BT','BH')

# Measurements. ENERGY is one block, the others are offsets in it.
PV, PV_COUNT, PV_TOTAL, PV_TOTAL_FROM_W = 35105, 14, 35301, 15000
ENERGY, ENERGY_COUNT, AC, BACKUP, LOAD, VOLTAGE, POWER, STATE, WORK_MODE = 35137, 51, 0, 32, 34, 43, 45, 47, 50
# Power of the three phases and their sum; the sum counts export positive.
METER, METER_COUNT, METER_SUM = 36019, 8, 6
# Highest charge and discharge current the battery allows (A), one more, state of charge (%).
BMS, BMS_COUNT = 37004, 4
CAPACITY, SECOND_SOC = 37082, 39005
NO_BATTERY, DISCHARGING, CHARGING = 0, 2, 3
WAIT, SUPPLY = 0, {1:'grid',2:'backup'}

# Behaviour without commands: only read, never written.
FALLBACK, SELF_USE, KEEP_MODE = 47505, 3, 10
# What a register reads if an answer is empty. For 47505 it counts as the value once it lasts this long.
EMPTY, EMPTY_S = (0,0xFFFF), 20
# Commands: mode and power (W) in one write. STOPPED switches the inverter off and is never written.
COMMAND = 47511
UNUSED, AUTO, REST, CHARGE, STOPPED = 0, 1, 8, 11, 255
MAX_POWER_W = 10000
# Names of the modes in the mark that survives a restart.
KEPT = {REST:'rest',CHARGE:'charge'}
SETTINGS = {COMMAND:'operating_mode',COMMAND+1:'power_setpoint'}

# The inverter counts 30 s; commands are repeated well within them.
REFRESH_S, SILENCE_S = 10, 30
# A battery that allows less than this in both directions is cold: that says nothing about its size.
COLD_W = 2000
# So long the device may go on showing an earlier mode: a network module can be minutes late.
LAG_S = 300
# After a release the mode is watched this long; the device seen shut down after 40 s, and may show it late.
WATCH_S = 360
# Self-use that never shows after a release is sent again this often, then only reported: by then somebody else
# may have changed the mode.
REPEATS = 3
# A release that cannot be checked is reported after this time.
UNREAD_S = 1800
# Register 47505 counts this long, also on a kept connection.
RECHECK_S = 900
# Below 100 W no command to charge. Self-use follows only once the surplus has fitted for a while.
STEP_W = 100
HOLD_S = 60
# A surplus older than this counts as unknown; then the battery rests.
SURPLUS_S = 30
EFFECT_MARGIN_W, EFFECT_S = 300, 120
START_S, RETRY_S, ATTEMPTS, IDLE_W, FULL_SOC = 180, 900, 3, 100, 95
# A refused step out of the rest is tried again after this time, then each time as much later: 10, 20 ... 60 s.
REFUSED_STEP_S, REFUSALS = 10, 7
# Powers above these say for sure in which direction they flow.
SIGN_W, BATTERY_SIGN_W = 300, 100


def u16(words,offset=0):
    return None if words[offset]==0xFFFF else words[offset]


def u32(words,offset=0):
    value=words[offset]<<16|words[offset+1]
    return None if value==0xFFFFFFFF else bounded(value,0,1000000)


def s32(words,offset=0):
    """A signed power. GoodWe names no invalid value, and -1 W is a power: only a block of nothing but 0xFFFF
    is no reading."""
    if set(words)=={0xFFFF}: return None
    return bounded(struct.unpack('>i',struct.pack('>2H',*words[offset:offset+2]))[0],-1000000,1000000)


class GoodWeConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        self.series=None
        self.rated_w=None
        # Register 47505 as last read, the connection it was read on, since when its answers are empty, and whether
        # it ever stated a value.
        self.fallback=self.fallback_on=self.empty_since=None
        self.fallback_at,self.empty_at,self.stated=0,0,False
        # Whether the grid is there, as stated last: most working modes do not tell.
        self.supply=None
        # PV inputs that ever reported; a second battery; the powers the battery allows (charge W, discharge W).
        self.inputs_seen={0,1}
        self.second_battery=False
        self.allowed=(None,None)

    def identify(self):
        words=self.holdings(IDENTITY,IDENTITY_COUNT,'identity')
        if set(words)<=set(EMPTY): self.unread('identity',IDENTITY,IDENTITY_COUNT)
        found=SERIES.search(struct.pack('>8H',*words[SERIAL:]).decode('ascii','replace'))
        self.series=found[1] if found else None
        # The series only, never the serial number.
        self.diagnostics['firmware']={'detected':self.series}
        if self.series is None or self.series in OTHER_REGISTERS:
            self.fail('identity',IDENTITY,'Expected a GoodWe hybrid inverter','device_identity',IDENTITY_COUNT)
        # Some newer devices count in 100 W, larger ones do not fit: such a number is no rating.
        self.rated_w=bounded(words[0],*RATINGS_W)
        try: self.read_fallback()
        except ModbusReadError: self.diagnostics['failure']=None

    def read_fallback(self):
        """What the inverter does without commands; None if it does not say."""
        try: value=self.holdings(FALLBACK,1,'fallback')[0]
        except ModbusError as error:
            if not refused(error): raise
            value=None
            self.diagnostics['failure']=None
        self.diagnostics['firmware']['raw_words']=[value]
        if value in EMPTY:
            now=monotonic()
            # Two of them long after each other are two single failures.
            if self.empty_since is None or now-self.empty_at>=SILENCE_S: self.empty_since=now
            self.empty_at=now
            # Once there was a value, an empty answer never counts as a new one.
            if self.stated or now-self.empty_since<EMPTY_S: self.unread('fallback',FALLBACK)
        else: self.stated=True
        self.fallback,self.fallback_on,self.fallback_at=value,self.client.opened,monotonic()
        return value

    def mode(self):
        """(mode, power) as the inverter shows them, maybe late; mode None if it shows none."""
        mode,power=self.holdings(COMMAND,2,'operating_mode')
        return None if mode in EMPTY else mode,power

    def energy(self):
        words=self.holdings(ENERGY,ENERGY_COUNT,'energy')
        if not any(words): self.unread('energy',ENERGY,ENERGY_COUNT)
        return words

    @property
    def stays_on(self):
        return self.fallback in (SELF_USE,KEEP_MODE)

    @property
    def battery_inverter(self):
        return self.series is not None and self.series.startswith(BATTERY_INVERTERS)

    def write(self,address,words,stage):
        """The only way to write: one of three modes with its power. Everything else is refused, above all
        the mode that switches the inverter off."""
        if (address!=COMMAND or len(words)!=2 or words[0] not in (AUTO,REST,CHARGE)
                or not 0<=words[1]<=(MAX_POWER_W if words[0]==CHARGE else 0)):
            raise PluginContractError('Refused to write anything but a permitted mode to a GoodWe inverter')
        # Not read back here: the inverter may show the new mode much later.
        self._request(stage,address,len(words),lambda: self.client.send(address,words))

    def send(self,address,value,stage):
        raise PluginContractError('Refused to write a single register to a GoodWe inverter')

    def solar(self):
        words=self.holdings(PV,PV_COUNT,'solar')
        powers=[u32(words,offset) for offset in (0,4,8,12)]
        # An input that is not there reports nothing at all; one that reported before must not vanish silently.
        self.inputs_seen|={index for index,value in enumerate(powers) if value is not None}
        if any(powers[index] is None for index in self.inputs_seen):
            return 0 if self.battery_inverter and not any(powers) else None
        total=sum(value or 0 for value in powers)
        if self.rated_w is None or self.rated_w>=PV_TOTAL_FROM_W:
            # Large devices have more inputs than these four.
            words=self.optional(self.holdings,PV_TOTAL,2,'solar')
            total=max(total,words and u32(words) or 0)
        return total

    def battery(self,energy):
        """(state of charge, signed power with charging positive, why they are missing)"""
        state,power=energy[STATE],s32(energy,POWER)
        bms=self.holdings(BMS,BMS_COUNT,'battery_soc')
        if state!=NO_BATTERY and not any(bms): self.unread('battery_soc',BMS,BMS_COUNT)
        volts=u16(energy,VOLTAGE)
        self.allowed=tuple(None if None in (amps,volts,self.rated_w) else floor(min(amps*volts/10,self.rated_w))
                           for amps in (u16(bms,0),u16(bms,1)))
        second=self.optional(self.holdings,SECOND_SOC,1,'battery_soc')
        self.second_battery=second is not None and 1<=second[0]<=100
        # The values of one of two batteries would stand for both.
        if self.second_battery: return None,None,'second_battery'
        if state==NO_BATTERY or power is None: return None,None,'not_reported'
        soc=bounded(bms[3],0,100)
        # The document names no sign, but the direction as a state of its own.
        if abs(power)>BATTERY_SIGN_W and state!=(DISCHARGING if power>0 else CHARGING): return soc,None,'sign_conflict'
        return soc,-power,'not_reported'

    def grid_power(self,ac,energy):
        """Power at the grid connection, import positive.

        The sign of the meter is not documented: it has to fit the loads the inverter reports itself."""
        words=self.holdings(METER,METER_COUNT,'grid')
        export=s32(words,METER_SUM)
        if export is None or any(words) and abs(export)<SIGN_W: return None if export is None else -export
        load,backup=s32(energy,LOAD),s32(energy,BACKUP)
        if None in (ac,load,backup):
            self.problem('grid',ENERGY+LOAD)
            return None
        # Whether the AC power contains the loads at the backup output is not documented.
        right,wrong=(min(abs(ac-sign*export-used) for used in (load,load+backup)) for sign in (1,-1))
        # Nothing but zeros is no reading either while the inverter feeds in or its loads draw from the grid.
        if not any(words) and right>=SIGN_W: return None
        if right-wrong>abs(export):
            self.problem('grid',METER+METER_SUM,2,reason='sign_conflict')
            return None
        return -export

    def read(self,meter):
        """(state of charge, battery power, grid power, measurements); None for what is no reading."""
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        solar=self.solar()
        energy=self.energy()
        self.supply=SUPPLY.get(energy[WORK_MODE],self.supply)
        soc,watts,reason=self.battery(energy)
        ac=s32(energy,AC)
        # The battery is charged or AC power fed out, and none of it from PV: an empty answer.
        if solar==0 and None not in (ac,watts) and ac+watts>=SIGN_W: solar=None
        grid=self.grid_power(ac,energy) if meter else None
        if ac is not None and abs(ac)>=SIGN_W:
            # The sign of the AC power is not documented either: it has to follow the DC side.
            surplus=None if None in (solar,watts) else solar-watts
            if surplus is None or abs(surplus)>=SIGN_W and ac*surplus<0:
                self.problem('inverter_ac',ENERGY,2,reason='not_reported' if surplus is None else 'sign_conflict')
                ac=None
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            values.update(grid=grid,house_total=house_consumption(ac,grid))
            if values['house_total'] is None:
                self.problem('house_total',ENERGY,2,reason='not_reported' if None in (ac,grid) else 'out_of_range')
        else: self.problems.pop('grid',None)
        for key,address in (('solar',PV),('inverter_ac',ENERGY),('grid',METER+METER_SUM)):
            if values.get(key,0) is None and key not in self.problems: self.problem(key,address,2,45)
        if soc is None: self.problem('battery_soc',BMS+3,reason=reason)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,ENERGY+POWER,2,reason=reason)
        return soc,watts,grid,values


class GoodWeModbus(BatteryDriver):
    info=PluginInfo('goodwe_modbus','GoodWe hybrid inverter / Modbus TCP','battery')
    configuration=connection_fields(247)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    write_durability=WriteDurability(
        maker='GoodWe',source_url='https://en.goodwe.com/Ftp/EN/Downloads/GW_Third-Party-EMS-Protocol_MODBUS-EN.pdf',
        volatile=frozenset(SETTINGS.values()))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=GoodWeConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_registers
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        # Mode and power last acknowledged, None if unknown; when they were sent and when the mode changed.
        self.sent=None
        self.sent_at=self.changed_at=monotonic()
        # Modes the inverter may still show and the highest power sent; until when it has to show the last mode.
        self.ours,self.highest=set(),0
        self.due=0
        # What the battery would do in self-use (W, charging positive), and since when this fits the limits.
        self.surplus,self.surplus_at=None,0
        self.fits_since=None
        # Since when the inverter is watched after a release, whether it worked then, and whether it has shown
        # self-use since.
        self.watched_at=None
        self.was_working=self.returned=False
        # How often self-use was sent again because it did not show.
        self.repeats=0
        # Since when and why it has to be kept running, and the value of register 47505 meanwhile.
        self.keeping,self.kept_at,self.kept_fallback=None,0,None
        # Refusals in a row to do more than rest; the mode refused last and until when it is not tried again.
        self.declined,self.declined_mode,self.declined_until=0,None,0
        # A charge from the grid is ordered; since when the battery does not follow; attempts without effect.
        self.grid_charging=False
        self.deviation=None
        self.failures=0
        self.retry_at=None

    def _written_registers(self,address,words):
        for offset,word in enumerate(words): self.written(SETTINGS[address+offset],word)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    @property
    def locked(self):
        """The inverter shut down after an earlier release; kept across restarts until a watch goes well."""
        return bool(self.held_settings.get('stopped'))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        self._after_release()
        soc,watts,grid,values=self.connection.read(self.connection.grid or self.enabled)
        if None not in (watts,grid): self.surplus,self.surplus_at=watts-grid,monotonic()
        self._watch_effect(watts,soc)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,{
            key:Measurement(value,now if value is not None else None) for key,value in values.items()},
            power_supply=PowerSupplyReading(self.connection.supply,now) if self.connection.supply else None)

    def nameplate(self):
        """Size and maximum powers of the battery and whether a meter measures the grid connection."""
        connection=self.connection
        try:
            grid=connection.read(True)[2]
            words=connection.optional(connection.holdings,CAPACITY,2,'nameplate')
            # What the battery allows falls when it is cold, full or empty, but in most cases not in both directions
            # alike: the larger power is closest to its rating.
            most=max((value for value in connection.allowed if value),default=0)
            if most<COLD_W: most=None
            series=connection.series
            return BatteryNameplate(
                (words and u32(words) or 0)*100 or None,
                *[most]*2,
                hybrid=False if connection.battery_inverter else True if series.startswith(('ET','EH')) else None,
                # Exactly 0 W may also be an inverter without a meter: that is not claimed.
                grid_meter=True if grid else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        allowed=self.connection.allowed
        return None if None in allowed else allowed

    def _watch_effect(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        if watts is not None and self.grid_charging:
            if watts>=IDLE_W: self.failures=0
            # A nearly full battery takes little power; that is no failure.
            elif soc is not None and soc<FULL_SOC: kind='idle'
        # The battery may ask for a charge at rest, but it must not discharge.
        elif watts is not None and self.sent is not None and self.sent[0]!=AUTO and watts<-EFFECT_MARGIN_W:
            kind='excess'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _deviates(self,kind,seconds):
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    # Commands ------------------------------------------------------------------------------------------------

    def _recall(self):
        """After a restart the inverter may be in a mode of this plugin, but only in one the mark names."""
        if self.ours or self.limits_held is False: return
        kept=self.held_settings
        # Unreadable: rather end the charge of another control than leave an own one running.
        if self.limits_held is None: self.ours,self.highest={AUTO,REST,CHARGE},MAX_POWER_W
        else: self.ours,self.highest={AUTO,*(mode for mode,name in KEPT.items() if name in kept)},kept.get('charge',0)

    def _foreign(self,mode,power):
        """Whether the inverter shows a mode or a charging power that this plugin has not sent."""
        return mode is not None and (mode not in (self.ours or {AUTO}) or mode==CHARGE and power>self.highest)

    def _check_mode(self):
        """Refuse to command an inverter that stands still or that another control drives."""
        self._recall()
        connection,now=self.connection,monotonic()
        mode,power=connection.mode()
        if mode==STOPPED:
            if self.limits_held: self._stopped()
            connection.fail('operating_mode',COMMAND,'The inverter was switched off by its mode','inverter_stopped')
        if mode==REST and not self.ours:
            self._check_fallback()
            if connection.fallback==KEEP_MODE:
                # Left behind by another control or before the address changed: nothing else would end it.
                self.ours={AUTO,REST}
                self.hold_limits(True,{KEPT[REST]:1})
        if self._foreign(mode,power):
            connection.fail('operating_mode',COMMAND,'The inverter is driven by another control','forcible_foreign')
        # Without commands for longer than that the inverter may be back in self-use on its own.
        if self.sent is not None and mode not in (None,self.sent[0]) and now>=self.due and now-self.sent_at<SILENCE_S:
            connection.fail('operating_mode',COMMAND,'The inverter does not show the mode','readback_mismatch')

    def _check_fallback(self):
        """Before the first command, also on every new connection: will the inverter survive the last one?"""
        connection=self.connection
        if (self.limits_held is not True or connection.fallback_on!=self.client.opened
                or monotonic()-connection.fallback_at>=RECHECK_S): connection.read_fallback()
        if not connection.stays_on:
            connection.fail('fallback',FALLBACK,'The inverter would shut down without commands','fallback_unsafe')

    def _send(self,mode,power=0):
        """Send mode and power if they changed or have to be repeated."""
        now,before,held,kept,highest=monotonic(),self.sent,self.limits_held,dict(self.held_settings),self.highest
        changed=before is None or before[0]!=mode
        # Less power counts at once: the limit of the grid connection may be the reason.
        if not changed and 0<=power-before[1]<STEP_W and now-self.sent_at<REFRESH_S: return
        # Stored first: a restart has to know the modes of this plugin, a power in full kW.
        marked=dict(kept)
        if mode in KEPT: marked[KEPT[mode]]=max(kept.get(KEPT[mode],0),ceil(power/1000)*1000 or 1)
        if held is not True or marked!=kept: self.hold_limits(True,marked)
        self.ours=self.ours or {AUTO}
        # Even without an answer the command may have arrived.
        new=mode not in self.ours
        self.ours.add(mode)
        self.highest=max(self.highest,power)
        self.sent=None
        try: self.connection.write(COMMAND,[mode,power],'operating_mode')
        except ModbusError as error:
            if refused(error):
                # The inverter still does what it did before.
                self.sent,self.highest=before,highest
                if new: self.ours.discard(mode)
                if held is False: self._forget()
                elif held: self.hold_limits(True,kept)
            raise
        if changed or now-self.sent_at>=SILENCE_S: self.due=now+LAG_S
        self.sent,self.sent_at=(mode,power),now
        if changed: self.changed_at=now

    def _forget(self):
        """Nothing of this plugin is in effect any more."""
        self.sent,self.watched_at=None,None
        self.ours,self.highest=set(),0
        self.declined,self.declined_mode=0,None
        self.hold_limits(False)
        self._note()

    def _limit(self,mode,power):
        """Send the mode for a limit. If the inverter refuses to do more than rest, it rests on for a while."""
        now=monotonic()
        if mode!=REST and (mode!=self.declined_mode or now>=self.declined_until):
            try: self._send(mode,power)
            except ModbusError as error:
                if not refused(error): raise
                self.declined+=1
                if self.declined>=REFUSALS: raise
                self.declined_mode=mode
                self.declined_until=now+self.declined*REFUSED_STEP_S
            else:
                self.declined,self.declined_mode=0,None
                return
        self._send(REST)

    def _within(self,command,discharge_w):
        """The mode that keeps the battery within the limits, best without leaving self-use."""
        now=monotonic()
        most_charge,most_discharge=self.connection.allowed
        # No limit in a direction in which the battery allows no more anyway.
        any_charge=most_charge is not None and command.charge_w>=most_charge
        any_discharge=most_discharge is not None and discharge_w>=most_discharge
        if any_charge and any_discharge: return AUTO,0
        surplus=self.surplus if now-self.surplus_at<=SURPLUS_S else None

        def fits(margin):
            return surplus is not None and (any_charge or surplus<=command.charge_w-margin) and (
                any_discharge or -surplus<=discharge_w-margin)
        if not fits(STEP_W): self.fits_since=None
        elif self.fits_since is None: self.fits_since=now
        # Nothing was commanded yet: the inverter is in self-use.
        mode=AUTO if self.limits_held is False else self.sent[0] if self.sent else None
        if mode==AUTO and fits(0) or self.fits_since is not None and now-self.fits_since>=HOLD_S: return AUTO,0
        # Leaving self-use never waits. A capped charge takes the surplus and nothing from the grid.
        rested=mode!=REST or now-self.changed_at>=HOLD_S
        if (surplus is not None and min(surplus,command.charge_w)>=STEP_W
                and (mode==CHARGE or surplus>command.charge_w and rested)):
            return CHARGE,floor(min(surplus,command.charge_w,MAX_POWER_W))
        return REST,0

    def _charge(self,watts):
        """Charge the battery with ``watts`` from PV and the grid."""
        if self.grid_charging and self._deviates('idle',START_S):
            self._give_up_charging('The battery does not follow the charging command')
        try: self._send(CHARGE,watts)
        except ModbusError as error:
            if not refused(error): raise
            self._give_up_charging('The device refuses the charging command')
        if not self.grid_charging: self.grid_charging,self.deviation,self.fits_since=True,None,None

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    @plugin_operation('apply')
    def _apply(self,command,states):
        connection=self.connection
        connection.identity()
        if self.keeping or self.locked:
            connection.fail('operating_mode',COMMAND,'The inverter does not survive a release',
                            self.keeping or 'inverter_stopped')
        if connection.series not in CONTROLLED or connection.rated_w is None or connection.second_battery:
            connection.fail('identity',IDENTITY,'This device is only read','control_unsupported',IDENTITY_COUNT)
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        self._check_mode()
        self._check_fallback()
        self.watched_at=None
        self._note()
        most=connection.allowed[0]
        watts=floor(min(command.charge_w,MAX_POWER_W if most is None else most,MAX_POWER_W))
        if command.mode=='grid_charge' and watts>=STEP_W: return self._charge(watts)
        self.grid_charging=False
        mode,power=self._within(command,0 if command.mode in ('block_discharge','grid_charge') else command.discharge_w)
        # Until something has to be limited the inverter is left alone.
        if mode==AUTO and self.limits_held is False: return
        self._limit(mode,power)
        if self._deviates('excess',EFFECT_S):
            connection.fail('battery_power',ENERGY+POWER,'The battery discharges although it should rest',
                            'readback_mismatch',2)

    # Release -------------------------------------------------------------------------------------------------

    @plugin_operation('release')
    def _release(self,states):
        """Back to self-use. The mark stays until the inverter was seen running without commands."""
        if self.limits_held is False or self.keeping or self.watched_at is not None: return
        connection=self.connection
        connection.identity()
        self._recall()
        mode,power=connection.mode()
        self.grid_charging,self.deviation,self.fits_since=False,None,None
        # The memory is unreadable: without a mode of this plugin there is nothing to end, but it is no proof either.
        if self.limits_held is None and mode not in (REST,CHARGE): return
        if mode==STOPPED: return self._stopped()
        # Another control has taken over.
        if self._foreign(mode,power): return self._forget()
        self.sent,self.repeats=None,0
        self._send(AUTO)
        connection.read_fallback()
        if connection.stays_on: self._watch()
        else: self._keep_running('fallback_unsafe')

    def _waits(self):
        return self.connection.energy()[WORK_MODE]==WAIT

    def _watch(self):
        """From now on nothing is sent; the next readings show whether the inverter stays on."""
        # One that waits already, e.g. for the sun, says nothing by waiting.
        self.was_working,self.returned=not self._waits(),False
        self.watched_at=monotonic()

    def _after_release(self):
        """Control does not call the plugin once it has released the storage, so reading goes on watching."""
        if self.keeping is None and self.watched_at is None: return
        connection,now=self.connection,monotonic()
        try:
            connection.identity()
            mode,power=connection.mode()
            if self.keeping:
                # Another control may have taken over meanwhile. At first an own mode may still be shown.
                if mode in (None,AUTO,STOPPED) or mode in self.ours and now-self.kept_at<LAG_S: self._send(AUTO)
                if connection.read_fallback()!=self.kept_fallback and connection.stays_on:
                    # The installer changed the setting: see whether the inverter stays on now.
                    self._watch()
                    self.keeping=None
                    self._note()
                return
            age=now-self.watched_at
            if mode==STOPPED or self.was_working and self._waits(): self._stopped()
            elif self._foreign(mode,power) or mode in (REST,CHARGE) and self.returned: self._forget()
            elif age>=LAG_S and mode==AUTO:
                self.returned=True
                if age>=WATCH_S: self._forget()
            elif age>=WATCH_S:
                # Self-use never showed: the command got lost, whatever the inverter had answered.
                if self.repeats<REPEATS:
                    self.repeats+=1
                    self._send(AUTO)
                    self._watch()
                else: self._unconfirmed()
        except OSError:
            # Tried again with the next reading; this one names the cause itself if the device does not answer.
            connection.diagnostics['failure']=None
            if self.watched_at is not None and now-self.watched_at>=UNREAD_S: self._unconfirmed()

    def _unconfirmed(self):
        self._note(HardwareAPIError('The inverter does not show self-use',reason='settings_unconfirmed'),COMMAND)

    def _stopped(self):
        """The inverter shut down without commands: switch it on again and lock control."""
        self.hold_limits(True,{**self.held_settings,'stopped':1})
        self.sent=None
        self._keep_running('inverter_stopped')
        self._send(AUTO)

    def _keep_running(self,reason):
        """From now on self-use is repeated for as long as Home Assistant runs."""
        self.keeping,self.kept_at,self.kept_fallback=reason,monotonic(),self.connection.fallback
        _LOGGER.warning('goodwe_modbus %s: the inverter is kept running with a command every %d s; have register '
                        '47505 checked before Home Assistant is stopped',reason,REFRESH_S)
        self._note(ModbusError('The inverter is kept running',reason=reason))

    def _note(self,error=None,address=FALLBACK):
        """The one notice after a release. It ends once the inverter was seen in self-use or is commanded again."""
        scope=getattr(self,'diagnostic_scope','plugin/battery')+'/after_release'
        report_plugin_read(self,error=error,group='after_release',scope=scope,include_partial=False,
                           context={'stage':'after_release','address':address} if error else {},
                           failure_code='plugin_operation_failed',severity='error')


PLUGINS=(GoodWeModbus,)
