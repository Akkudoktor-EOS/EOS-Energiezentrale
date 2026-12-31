"""Kostal PLENTICORE hybrid and battery inverters over Modbus TCP, PIKO IQ as a PV inverter.

Registers, units and signs are those of Kostal's "Interface description MODBUS (TCP) & SunSpec with control
information" (revision 2.10); its numbers are the addresses on the wire. The three registers used for control
and the pause between two kinds of command follow evcc (MIT, https://github.com/evcc-io/evcc).

Control (off by default) needs the battery control of the inverter set to "external via protocol (Modbus TCP)".
Limits for charging and discharging leave self-consumption to the inverter; charging from the grid (off by
default as well) uses the setpoint of the battery power. Every command ends with the time limit set in the
inverter unless it is repeated: without Home Assistant the inverter regulates on its own again.

Each write restarts that time limit for all commands. A setpoint of 0 W keeps the battery standing, so after a
charge nothing is written until the time limit is over, and the inverter regulates for a moment before limits
follow. A charge may follow limits at once: they go on with it, and one that would cap it is raised. For the same
reason the last commands stay remembered until their end, also across a restart.

Devices show a written value late and now and then answer with nothing but zeros. Neither may look like another
control, another device or a reading. ``Orders`` is the one place that knows what was sent, what of it is in effect
or may be, and what the device may still show.
"""
from dataclasses import replace
import logging
from math import floor, inf, isfinite
import struct
from time import monotonic, sleep

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, InverterDriver,
    InverterReading, Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, bounded,
    house_consumption, parameters, partial_read_failure, plugin_operation,
)

_LOGGER = logging.getLogger(__name__)

# Identity: Modbus address (never 0) with the order of the two words of a number, maker, product name, type of the
# battery, role in a group of devices, rating.
UNIT, MAKER, PRODUCT, BATTERY_TYPE, GROUP_ROLE, RATING = 4, 535, 768, 588, 1545, 531
STORAGE_PRODUCTS, PV_PRODUCTS = ('PLENTICORE',), ('PLENTICORE','PIKO IQ')
# Client or host of a group (MDC): such devices take their commands from registers of the whole group.
GROUPED = (1, 2)

# Measurements. HOME starts a block: consumption of the house from battery (+0), grid (+2) and PV (+10).
# The working state and what it says about the grid; Kostal does not explain state 17, "ESB". Throttled and standby
# say nothing about it, but follow the state before. All others are transitions, faults or unknown.
STATE, SUPPLY, THROTTLED, STANDBY = 56, {6:'grid',17:'backup'}, 7, 10
# A statement about the grid counts for this long.
SUPPLY_AGE_S = 120
ENERGY_MANAGER, HOME, HOME_COUNT, AC_POWER, BATTERY_CURRENT, BATTERY_VOLTAGE = 104, 106, 12, 172, 200, 216
# Two more registers follow the state of charge: a version, never 0.
GRID_POWER, SOC, SOC_COUNT, BATTERY_POWER, PV_POWER = 252, 514, 3, 582, 1066
PV_INPUTS, PV_INPUT_3 = (260, 270), 280
# State of the battery management: usable capacity, allowed powers, who controls the battery, kind of meter.
MANAGEMENT, MANAGEMENT_COUNT, MAX_ALLOWED, CONTROLLED_BY, METER = 1068, 15, 1076, 1080, 1082
OVER_MODBUS, NO_METER = 2, 0xFF

# Commands in W: setpoint of the battery (negative: charge) and its limits; the block they lie in.
SETPOINT, MAX_CHARGE, MAX_DISCHARGE, COMMANDS_COUNT = 1034, 1038, 1040, 8
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
# Names of the settings in the write monitor and in the mark of what is to be given back.
SETTINGS = {SETPOINT:'power_setpoint',MAX_CHARGE:'max_charge_power',MAX_DISCHARGE:'max_discharge_power'}

# Commands are repeated this often, but at least so often that a single lost one does not let them end: control
# calls every 3 to 11 s.
RENEW_S, CYCLE_S = 15, 11
TIMEOUT_DEFAULT_S, TIMEOUT_RANGE_S = 60, (30, 600)
# Added to the time limit before the other kind of command, as in evcc.
SETTLE_S = 5
# So long the device may go on showing an earlier command; earlier ones are told from those of others for longer.
LAG_S, EARLIER_S = 90, 600
# A battery that allows less than this in both directions is cold: that says nothing about its size.
COLD_W = 2000
# Smaller changes wait for the next repetition; to and from 0 W counts at once.
STEP_W = 100
# What the device shows: a command it may show by now, or an earlier one that should have been replaced.
OWN, EARLIER = 'own', 'earlier'
# Some PLENTICORE G3 go on discharging with up to 260 W although it is blocked.
EFFECT_MARGIN_W = 300
EFFECT_S = 120
# So long a command waits for the inverter to do less.
CONFIRM_S, CONFIRM_STEP_S = 5, .5
# A charge from the grid without effect is given up, tried again after a pause, but only this often in a row.
START_S = 180
RETRY_S = 900
ATTEMPTS = 3
IDLE_W = 100
FULL_SOC = 95
# Powers and currents above these say for sure in which direction they flow.
SIGN_W, SIGN_A = 300, .5
# The grid meter reads the consumption of the house itself if both are closer than this.
SAME_W = 100
CONFLICTS = 3


def low_byte(word):
    """An 8-bit value; the document does not say in which half of its register it is."""
    return word & 0xFF or word>>8


def text(words):
    return struct.pack(f'>{len(words)}H',*words).decode('ascii','replace').replace('\0',' ').upper()


class Orders:
    """The commands of this plugin: what is in effect, what may be, and what the device may still show.

    Every command ends with the time limit of the inverter. A write that arrived, or may have, gives all of them
    another one; a refused one changes nothing."""

    def __init__(self,timeout_s):
        self.timeout_s=timeout_s
        # Register -> power (W); None if it is not known: after a lost answer or a restart. After a lost answer it is
        # one of ``maybe``.
        self.values,self.maybe={},{}
        # When a write was last tried, when one may have arrived last, and when the device last acknowledged one.
        self.tried_at=self.sent_at=self.taken_at=-inf
        # Since when there is a command at all, and when the device last showed the present one by register.
        self.begun_at,self.seen_at=-inf,{}
        # Registers whose present command has not shown yet: until then the device may do more than it asks for.
        self.awaited=set()
        # Register -> {earlier power: (until when the device may be late, whether it was sent by this plugin)}, and
        # until when the device may show anything late because of a command of before a restart; the registers in which
        # such a command may still be in effect.
        self.earlier={address:{} for address in SETTINGS}
        self.any_until,self.unknown={},set()

    def recall(self,addresses,started):
        """After a restart commands of before may be in effect: their time limit counts from the start."""
        self.values=dict.fromkeys(addresses)
        self.sent_at=self.begun_at=started
        # One that had ended by then may still be shown, also in the other registers.
        self.any_until,self.unknown=dict.fromkeys(SETTINGS,started+LAG_S),set(addresses)

    def may_be(self,address):
        """Whether a command may be in effect."""
        return address in self.values and monotonic()-self.sent_at<self.timeout_s+SETTLE_S

    def over(self):
        return not any(self.may_be(address) for address in SETTINGS)

    def get(self,address):
        """The power that is in effect for sure, else None."""
        return self.values.get(address) if monotonic()-self.taken_at<self.timeout_s else None

    def note(self,address,watts,own=True):
        """From now on the device may show this only because it is late."""
        now=monotonic()
        if watts is None:
            if address in self.unknown: self.any_until[address]=now+LAG_S
            self.unknown.discard(address)
            return
        self.earlier[address][watts]=now+LAG_S,own

    def shown(self,address,watts,proof):
        """What the device shows: ``OWN``, ``EARLIER``, or None for a power that is not of this plugin.

        ``proof`` says that it would not show this power without a command."""
        now,value=monotonic(),self.values.get(address)
        possible=now<self.sent_at+self.timeout_s+SETTLE_S+LAG_S
        if now<self.any_until.get(address,-inf) or possible and address in self.unknown: return OWN
        # Some time later the same power is more likely the command of another control.
        self.earlier[address]={old:row for old,row in self.earlier[address].items() if now<row[0]+EARLIER_S}
        near=[row for old,row in self.earlier[address].items() if abs(watts-old)<STEP_W]
        if any(now<until for until,_ in near): return OWN
        if possible:
            if value is not None and abs(watts-value)<STEP_W:
                # Once it shows the present command, an earlier one is no late display any more.
                if proof: self.earlier[address],self.seen_at[address]={},now
                return OWN
            if any(abs(watts-old)<STEP_W for old in self.maybe.get(address,())): return OWN
        return EARLIER if any(own for _,own in near) else None

    def obeyed(self,display):
        """Whether the device shows, after the last write, no more than was ordered (register -> power)."""
        for address in tuple(self.awaited):
            shown,watts=display[address],self.values[address]
            if shown is not None and (shown>watts-STEP_W if address==SETPOINT else shown<watts+STEP_W):
                self.awaited.discard(address)
        return not self.awaited

    def overdue(self,address):
        """Whether the device should have shown the present command by now."""
        return monotonic()-max(self.begun_at,self.seen_at.get(address,-inf))>=LAG_S

    def _replaced(self,address,watts):
        """From now on what was in effect, or may have been, is only shown late."""
        for old in {watts,*self.maybe.pop(address,())}: self.note(address,old)

    def end(self):
        """Nothing is given back any more: a command may still be in effect until its time limit is over, and the
        device may still show it."""
        for address,watts in self.values.items(): self._replaced(address,watts)
        self.values,self.awaited={} if self.over() else dict.fromkeys(self.values),set()

    def write(self,address,watts,send):
        """Send a command and keep what is known afterwards."""
        now=self.tried_at=monotonic()
        if self.over():
            self.end()
            self.begun_at=now
        before,old=dict(self.values),self.values.get(address)
        # Whatever happens to the answer: the one before is no longer certain.
        self.values[address]=None
        try: send()
        except OSError as error:
            if isinstance(error,ModbusError) and refused(error): self.values=before
            else:
                self.sent_at=now
                self.maybe[address]={old,watts,*self.maybe.get(address,())}-{None}
                self.awaited.discard(address)
            raise
        if old!=watts:
            self._replaced(address,old)
            self.awaited.add(address)
        # A command that ended before is not brought back by this one, or not for sure.
        if now-self.taken_at>=self.timeout_s:
            for other,power in self.values.items():
                if power is not None: self.maybe[other]={power}
            self.values,self.awaited=dict.fromkeys(self.values),{address}
        self.values[address],self.sent_at,self.taken_at=watts,now,now


class KostalConnection(ModbusDevice):
    def __init__(self,values,products):
        super().__init__(values)
        self.products=products
        self.big_endian=self.battery=self.battery_inverter=self.grouped=False
        self.rated_w=None
        self.conflicts=0
        # Whether the grid is there, as stated last: most states do not tell.
        self.supply=None
        # Whether the meter sits at the grid connection, None as long as nothing has shown it.
        self.meter_fits=None

    def identify(self):
        order=(self.filled(self.optional(self.holdings,UNIT,2,'identity'),UNIT)
               or self.twice(lambda: self.holdings(UNIT+1,1,'identity')))[-1]
        maker=self.filled(self.optional(self.holdings,MAKER,16,'identity'),MAKER)
        product=text(self.filled(self.optional(self.holdings,PRODUCT,32,'identity'),PRODUCT) or ())
        if order not in (0,1) or maker is None or 'KOSTAL' not in text(maker) or not any(
                name in product for name in self.products):
            self.fail('identity',PRODUCT,'Expected a Kostal PLENTICORE','device_identity',32)
        self.big_endian=order==1
        self.battery_inverter='BI' in product.split()
        # Two registers since software 3.07.03; one type only shows in the second.
        kind=(self.twice(lambda: self.optional(self.holdings,BATTERY_TYPE,2,'identity'))
              or self.twice(lambda: self.holdings(BATTERY_TYPE,1,'identity')))
        self.battery=self.battery or any(kind)
        role=self.twice(lambda: self.optional(self.holdings,GROUP_ROLE,1,'identity'))
        self.grouped=self.grouped or role is not None and role[0] in GROUPED
        watts,exponent=self.twice(lambda: self.holdings(RATING,2,'identity'))
        exponent-=exponent>>15<<16
        self.rated_w=(bounded(watts*10**exponent,1,1000000) if -10<=exponent<=10 else None) or self.rated_w

    def check_writable(self):
        """Every command starts here: limits, charge and release. Another device may answer at the address by now, so
        the identity has to come from this connection."""
        if self.identified!=self.client.opened or not self.client.connected: self.identified=None
        self.identity()
        if self.grouped: self.fail('identity',GROUP_ROLE,'The inverter belongs to a group of devices','device_group')

    def filled(self,words,address):
        """``words`` unless they are nothing but zeros where that cannot be."""
        if words is not None and not any(words): self.unread('identity',address,len(words))
        return words

    def twice(self,read):
        """The words of ``read``; zeros may be an empty answer and only count the second time."""
        words=read()
        return words if words is None or any(words) else read()

    def number(self,words,offset=0):
        """The value in W, A, V or Wh of two registers; None if it is no number."""
        pair=words[offset:offset+2] if self.big_endian else (words[offset+1],words[offset])
        value=struct.unpack('>f',struct.pack('>2H',*pair))[0]
        return value if isfinite(value) else None

    def value(self,address,stage):
        return self.number(self.holdings(address,2,stage))

    def command(self,address,watts):
        """Send one command; whether it works shows in the battery power, not in the register."""
        words=struct.unpack('>2H',struct.pack('>f',watts))
        words=words if self.big_endian else words[::-1]
        self._request(SETTINGS[address],address,2,lambda: self.client.send(address,words))

    def management(self):
        words=self.optional(self.holdings,MANAGEMENT,MANAGEMENT_COUNT,'battery_management')
        if self.battery and words is not None and not any(words):
            self.unread('battery_management',MANAGEMENT,MANAGEMENT_COUNT)
        return words

    def over_modbus(self,management):
        """Whether the battery is set to be controlled over Modbus; otherwise the inverter ignores commands."""
        return low_byte(management[CONTROLLED_BY-MANAGEMENT])==OVER_MODBUS

    def limits(self,management):
        """The charge and discharge power the battery allows (W); None if neither it nor the rating is known.

        0 W is no limit to plan with: a full battery reports it for charging."""
        if management is None: return None
        first=MAX_ALLOWED-MANAGEMENT
        limits=tuple(floor(bounded(self.number(management,offset),1,1000000) or self.rated_w or 0)
                     for offset in (first,first+2))
        return limits if all(limits) else None

    def solar(self):
        if self.battery_inverter: return 0
        words=self.optional(self.holdings,PV_POWER,2,'solar')
        if words is not None: values=[self.number(words)]
        else:
            # Older software has no sum. The third input may carry the battery.
            values=[self.value(address,'solar') for address in PV_INPUTS+(() if self.battery else (PV_INPUT_3,))]
        return None if None in values else bounded(sum(max(0,value) for value in values),0,1000000)

    def battery_power(self):
        """Signed battery power, charging positive.

        The document gives the sign of the current (negative while charging) but not that of the power: where
        they disagree, current and voltage count."""
        power=self.holdings(BATTERY_POWER,1,'battery_power')[0]
        power=None if power==0x8000 else power-(power>>15<<16)
        amps=self.value(BATTERY_CURRENT,'battery_current')
        if amps is None: return None
        conflict=power is not None and abs(amps)>SIGN_A and power*amps<0
        if self.conflicts<CONFLICTS:
            # Said once; a single one is a change of direction between the two requests.
            self.conflicts=self.conflicts+1 if conflict else 0
            if self.conflicts==CONFLICTS:
                _LOGGER.warning('kostal_modbus battery_power_sign: power (582) and current (200) of the battery have '
                                'opposite signs; the power is calculated from current and voltage')
        # Power without current or the other way round: one of the two answers was empty.
        if not amps and abs(power or 0)>=SIGN_W: return None
        if power is None or conflict or not power and abs(amps)>SIGN_A:
            volts=self.value(BATTERY_VOLTAGE,'battery_voltage')
            if not volts: return None
            power=amps*volts
        return bounded(-power,-1000000,1000000)

    def grid_power(self,ac,management):
        """Power at the grid connection, import positive; None for a meter that measures the house instead.

        Where the meter sits is not readable. With enough AC power it shows: at the grid connection the
        house uses the sum of both, on the house side the meter reads just what the house uses."""
        if management and low_byte(management[METER-MANAGEMENT])==NO_METER: return None
        grid=bounded(self.value(GRID_POWER,'grid'),-1000000,1000000)
        if grid is None: return None
        words=self.optional(self.holdings,HOME,HOME_COUNT,'home')
        parts=[self.number(words,offset) for offset in (0,2,10)] if words else [None]
        if ac is not None and None not in parts:
            used=sum(parts)
            # Exactly 0 W although the house needs something else: an empty answer.
            if not grid and abs(used-ac)>=SIGN_W: return None
            if abs(ac)>=SIGN_W:
                if abs(grid-used)<=SAME_W: self.meter_fits=False
                elif abs(grid+ac-used)<=SAME_W: self.meter_fits=True
        # Once found in the wrong place it stays there until it shows the opposite.
        if self.meter_fits is False:
            self.problem('grid',GRID_POWER,2,45,'meter_position')
            return None
        return grid

    def read(self,now,storage=True):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        # First, so that a measurement that fails does not hide it.
        if storage: self.power_supply(now)
        solar,ac=self.solar(),bounded(self.value(AC_POWER,'inverter_ac'),-1000000,1000000)
        soc=watts=None
        if self.battery:
            words=self.optional(self.holdings,SOC,SOC_COUNT,'battery_soc') or self.holdings(SOC,1,'battery_soc')
            soc=bounded(words[0],0,100) if any(words) else None
            watts=self.battery_power()
        if None not in (ac,solar,watts if self.battery else 0):
            # The sign of the AC power is not documented either: it has to follow the DC side.
            surplus=solar-(watts or 0)
            # PV or AC power is exactly 0 W, but not the rest of the balance: an empty answer.
            if not solar and ac-surplus>=SIGN_W: solar=None
            if not ac and abs(surplus)>=SIGN_W: ac=None
        if None not in (ac,solar,watts if self.battery else 0):
            if min(abs(ac),abs(surplus))>=SIGN_W and ac*surplus<0:
                self.problem('inverter_ac',AC_POWER,2,reason='sign_conflict')
                ac=None
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=self.grid_power(ac,self.management())
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if house is None:
                missing=ac is None or grid is None
                self.problem('house_total',AC_POWER,2,reason='not_reported' if missing else 'out_of_range')
        for key,address,age in (('solar',PV_POWER,45),('inverter_ac',AC_POWER,120),('grid',GRID_POWER,45)):
            if values.get(key,0) is None and key not in self.problems: self.problem(key,address,2,age)
        if soc is None: self.problem('battery_soc',SOC)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,BATTERY_POWER)
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def power_supply(self,now):
        if self.supply is None: words=self.optional(self.holdings,STATE,2,'inverter_state')
        else:
            # Once it has told, a register that is refused by now is asked again and tells nothing meanwhile.
            try: words=self.holdings(STATE,2,'inverter_state')
            except ModbusError as error:
                if not refused(error): raise
                words=self.diagnostics['failure']=None
        # A small number: one of the two words is 0, whatever their order. 0 is off, or an empty answer.
        state,supply=max(words or (0,)),self.supply
        if state in SUPPLY: self.supply=PowerSupplyReading(SUPPLY[state],now)
        elif supply is None or supply.mode=='unknown':
            # Not on the grid for sure, except where it delivers nothing. Without the register nothing is claimed.
            if words is not None: self.supply=None if state==STANDBY else PowerSupplyReading('unknown',now)
        elif supply.mode=='grid':
            # In standby the inverter delivers nothing, so it is not what supplies the house. Throttled it does: that
            # goes on with the statement before, but does not renew one that has expired.
            if state==STANDBY or state==THROTTLED and (now-supply.sample).total_seconds()<SUPPLY_AGE_S:
                self.supply=replace(supply,sample=now)

    def looks_after_itself(self):
        """The inverter charges an empty battery or keeps it up in winter, whatever the limits say."""
        return any(self.optional(self.holdings,ENERGY_MANAGER,2,'energy_manager') or ())


class KostalModbus(BatteryDriver):
    info=PluginInfo('kostal_modbus','Kostal PLENTICORE storage / Modbus TCP','battery')
    configuration=connection_fields(71,1502)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
        PluginField('command_timeout_s','Time limit set in the inverter (s)','number',default=TIMEOUT_DEFAULT_S),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.timeout_s=values['command_timeout_s']
        if not TIMEOUT_RANGE_S[0]<=self.timeout_s<=TIMEOUT_RANGE_S[1]:
            raise PluginParameterError('Time limit out of range','command_timeout_s')
        self.renew_s=min(RENEW_S,self.timeout_s/2-CYCLE_S)
        self.connection=KostalConnection(values,STORAGE_PRODUCTS)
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
        self.orders=Orders(self.timeout_s)
        self.started=monotonic()
        # Whether the mark of before a restart was taken into account.
        self.recalled=False
        # The limits last asked for; they differ from those in effect if the device refused one.
        self.asked=None
        # What the battery allowed when it was last asked, whether that was a reading, and its power last read.
        self.maximum=self.allowed=self.watts=None
        # Given back, but the last command may still be in effect or on display; the refusal to give back.
        self.returned=False
        self.refusal=None
        # Another control was found; the inverter shows something else than was sent.
        self.foreign=self.mismatch=False
        # Since when the battery takes nothing although it should, and since when it does something else than
        # ordered; attempts to charge without effect.
        self.idle_since=self.excess_since=None
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        self.written(SETTINGS[address],round(self.connection.number(words)))

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        # No free source shows the setpoint of the battery power at work on a PLENTICORE BI.
        return (self.grid_charge and not self.connection.battery_inverter
                and (self.retry_at is None or monotonic()>=self.retry_at))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        if self.returned and monotonic()-self.orders.sent_at>=max(self.timeout_s+SETTLE_S,LAG_S): self._forget()
        try: soc,watts,measurements=self.connection.read(now)
        except OSError as error:
            supply=self.connection.supply
            if supply is None or supply.mode=='grid' or supply.sample!=now: raise
            # Backup pauses the control although a measurement fails.
            partial_read_failure(self,error,'battery')
            return BatteryReading(None,None,None,power_supply=supply)
        self.watts=watts
        self._watch(watts,soc)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=self.connection.supply)

    def nameplate(self):
        """Size and maximum powers of the battery and whether the inverter measures the grid connection."""
        connection=self.connection
        try:
            connection.identity()
            management=connection.management()
            if management is None or not connection.battery: return None
            capacity=bounded(connection.number(management),1,1000000)
            # What the battery allows falls when it is cold, full or empty, but in most cases not in both directions
            # alike: the larger power is closest to its rating.
            allowed=[bounded(connection.number(management,MAX_ALLOWED-MANAGEMENT+offset),0,1000000) for offset in (0,2)]
            most=floor(min(max(value or 0 for value in allowed),connection.rated_w or 1000000))
            powers=[most if most>=COLD_W else None]*2
            measured=connection.grid_power(connection.value(AC_POWER,'inverter_ac'),management) is not None
            # Without AC power a meter on the house side reads the same: then nothing is claimed.
            return BatteryNameplate(round(capacity) if capacity else None,*powers,
                                    hybrid=not connection.battery_inverter,
                                    grid_meter=True if measured and connection.meter_fits else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        return self.connection.limits(self.connection.management())

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        if watts is None: return
        now,charge=monotonic(),-(self.orders.get(SETPOINT) or 0)
        idle,excess=False,self._beyond(watts)
        if charge:
            least=min(IDLE_W,charge/2)
            # A nearly full battery takes little power; that is no failure.
            idle=watts<least and soc is not None and soc<FULL_SOC
            if watts>=least and not excess: self.failures=0
        self.idle_since=(self.idle_since or now) if idle else None
        self.excess_since=(self.excess_since or now) if excess else None

    def _beyond(self,watts):
        """Whether the battery takes or gives more than ordered."""
        setpoint,charge,discharge=(self.orders.get(address) for address in SETTINGS)
        # A setpoint overrides the limits.
        if setpoint is not None: charge,discharge=-setpoint,0
        return (charge is not None and watts>charge+max(EFFECT_MARGIN_W,charge/10 if setpoint else 0)
                or discharge is not None and watts<-discharge-EFFECT_MARGIN_W)

    # Commands ------------------------------------------------------------------------------------------------

    def _recall(self):
        """What may be in effect from before a restart: what the mark names, anything if it cannot say."""
        if self.recalled: return
        self.recalled=True
        if self.limits_held is not False:
            named=[address for address,name in SETTINGS.items() if name in self.held_settings]
            self.orders.recall(named or list(SETTINGS),self.started)

    def _settled(self):
        """Nothing is left to give back. An unreadable memory only counts where control is allowed."""
        return self.returned or not (self.enabled if self.limits_held is None else self.limits_held)

    def _forget(self):
        """Nothing of this plugin is left to give back."""
        self.orders.end()
        self.returned=self.foreign=self.mismatch=False
        self.asked=self.refusal=None
        self.hold_limits(False)

    def _due(self):
        return self.foreign or self.mismatch or monotonic()-self.orders.tried_at>=self.renew_s

    def _command(self,address,watts):
        """Send one command. What the release has to give back is stored before."""
        self.connection.check_writable()
        held,kept,returned=self.limits_held,self.held_settings,self.returned
        named={address,*(other for other in SETTINGS if self.orders.may_be(other))}
        marked={SETTINGS[SETPOINT]:0} if SETPOINT in named else {}
        if named-{SETPOINT}:
            marked.update({SETTINGS[limit]:kept.get(SETTINGS[limit],most) for limit,most in zip(LIMITS,self.maximum)})
        if held is not True or marked!=kept: self.hold_limits(True,marked)
        self.returned=False
        try: self.orders.write(address,watts,lambda: self.connection.command(address,watts))
        except ModbusError as error:
            if refused(error):
                # The device still follows what it had before; an unreadable memory stays marked.
                self.returned=returned
                if held is not None: self.hold_limits(held,kept)
            raise
        self.refusal=None

    def _check_shown(self):
        """Compare what the device shows with what was sent. Another control ends the command; what the device
        has not carried out is sent again, but does not count as done."""
        connection,orders=self.connection,self.orders
        self.foreign=self.mismatch=False
        words=connection.twice(
            lambda: connection.optional(connection.holdings,SETPOINT,COMMANDS_COUNT,'other_control'))
        # This device does not show its commands: only the battery power tells.
        if words is None: return
        nothing,display=orders.over(),{address:connection.number(words,address-SETPOINT) for address in SETTINGS}
        for address,watts in display.items():
            if watts is None: continue
            # Without a command the device shows 0 W as the setpoint and what the battery allows as the limits.
            if address==SETPOINT: proof=abs(watts)>=STEP_W
            else:
                index=LIMITS.index(address)
                most=self.maximum[index] if self.allowed[index] is None else self.allowed[index]
                proof=any(words) and watts<=most-STEP_W
            whose=orders.shown(address,watts,proof)
            if whose==OWN: continue
            if address==SETPOINT: odd,ignored=self._odd_setpoint(watts),False
            else: odd,ignored=self._odd_limit(address,watts)
            if odd and whose==EARLIER or ignored: self.mismatch=True
            elif odd: self.foreign=True
        if self.foreign:
            connection.fail('other_control',SETPOINT,'The battery is driven by another control','forcible_foreign',
                            COMMANDS_COUNT)
        if nothing:
            # Shown before the first command, so maybe also for a while after it.
            for address,watts in display.items(): orders.note(address,watts,own=False)

    def _odd_setpoint(self,watts):
        """Whether the setpoint shown is neither that of this plugin nor a leftover."""
        own=self.orders.get(SETPOINT)
        # Less may be all the battery takes; more than was sent, or a discharge, is not.
        if own: return not own-STEP_W<watts<STEP_W
        # A setpoint the battery follows although this plugin set none.
        return abs(watts)>=EFFECT_MARGIN_W and self.watts is not None and abs(self.watts+watts)<=EFFECT_MARGIN_W

    def _odd_limit(self,address,watts):
        """Whether the limit shown is that of another control, and whether it is one the device has on its own."""
        index,own=LIMITS.index(address),self.orders.get(address)
        if own is None: return False,False
        if watts>=own+STEP_W:
            # What the battery allows is no limit of anybody.
            if watts<=self.maximum[index]-STEP_W: return True,False
            return False,self.orders.overdue(address)
        # Less may be all the device takes, but 0 W only while the battery allows nothing.
        allowed=self.allowed[index]
        return watts<1 and own>=STEP_W and (allowed is None or allowed>=STEP_W),False

    def _confirm(self):
        """The commands were sent, but a success takes more: the inverter has to show and to follow them."""
        connection,orders=self.connection,self.orders
        # Another storage may get what this one gives up: a moment to do so, also for a display that is late.
        deadline=monotonic()+CONFIRM_S
        while orders.awaited:
            words=connection.optional(connection.holdings,SETPOINT,COMMANDS_COUNT,'other_control')
            # Nothing but zeros is an empty answer, not a display.
            if words is not None and any(words) and orders.obeyed(
                    {address:connection.number(words,address-SETPOINT) for address in SETTINGS}): break
            watts=connection.battery_power()
            if watts is not None and not self._beyond(watts) or connection.looks_after_itself(): break
            if monotonic()>=deadline:
                connection.fail('other_control',SETPOINT,'The inverter does not do less yet','readback_mismatch',
                                COMMANDS_COUNT)
            sleep(CONFIRM_STEP_S)
        if self.mismatch:
            connection.fail('other_control',SETPOINT,'The inverter does not show the commands','readback_mismatch',
                            COMMANDS_COUNT)
        if self._lasts(self.excess_since,EFFECT_S) and not connection.looks_after_itself():
            connection.fail('battery_power',BATTERY_POWER,'The battery power stays beyond the limits',
                            'readback_mismatch')

    @staticmethod
    def _lasts(since,seconds):
        return since is not None and monotonic()-since>=seconds

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _charge(self,watts):
        """Charge the battery with ``watts`` from PV and the grid."""
        orders=self.orders
        charging=-(orders.get(SETPOINT) or 0)
        if charging and (self._lasts(self.idle_since,START_S) or self._lasts(self.excess_since,EFFECT_S)):
            self._stop_charging()
            self._give_up_charging('The battery does not follow the charging command')
        # A limit goes on with every command; one that would cap the charge is raised.
        limit=orders.get(MAX_CHARGE)
        capped=orders.may_be(MAX_CHARGE) and (limit is None or limit<watts)
        # Less power counts at once: the limit of the grid connection may be the reason.
        if charging and not capped and not self._due() and 0<=watts-charging<STEP_W: return
        self._check_shown()
        try:
            self._command(SETPOINT,-watts)
            if capped: self._command(MAX_CHARGE,self._full()[0])
        except ModbusError as error:
            if not refused(error): raise
            # Control holds the charge instead, so a charge that is still in effect has to end first.
            if orders.may_be(SETPOINT): self._stop_charging()
            self._give_up_charging('The device refuses the charging command')
        if not charging: self.idle_since=self.excess_since=None

    def _full(self):
        """The limits that leave the battery free. It may allow less at the moment than when it was limited."""
        return [max(most,self.held_settings.get(SETTINGS[address],0)) for address,most in zip(LIMITS,self.maximum)]

    def _end(self,commands):
        """The last commands. Refused ones raise until the time limit is over, but are not sent again: that might
        keep alive what has to end."""
        self._check_shown()
        if self.refusal is not None: raise self.refusal
        if not commands: return
        refusal=None
        for address,watts in commands:
            try: self._command(address,watts)
            except ModbusError as error:
                if not refused(error): raise
                refusal=error
        self.asked=self.idle_since=self.excess_since=None
        if refusal is not None:
            self.refusal=refusal
            raise refusal

    def _stop_charging(self):
        """End a charge of this plugin: the battery stands until the time limit is over."""
        self._end([(SETPOINT,0)] if self.orders.values[SETPOINT]!=0 else ())

    def _limit(self,limits):
        """Set the limits (charge W, discharge W) and repeat them."""
        own=[self.orders.get(address) for address in LIMITS]
        if self.asked is not None and None not in own and not self._due() and not any(
                new!=old and (not new or not old or abs(new-old)>=STEP_W) for new,old in zip(limits,self.asked)): return
        self._check_shown()
        self.asked=refusal=None
        for address,watts,most,effective in zip(LIMITS,limits,self.maximum,own):
            try: self._command(address,watts)
            except ModbusError as error:
                if not refused(error): raise
                # Not allowed to do more than before: tried again with the next repetition. That is harmless only as
                # long as the tighter limit is in effect, or if the battery allows no more anyway.
                if watts<most and (effective is None or effective>watts): refusal=error
        if refusal is not None: raise refusal
        self.asked=limits

    def _give_back(self):
        """Leave the battery to the inverter. From here on nothing is repeated."""
        if self.orders.may_be(SETPOINT): self._stop_charging()
        elif not self.orders.over(): self._end(zip(LIMITS,self._full()))
        # Forgotten only later: until then a restart has to know what may be in effect or on display.
        self.returned=True

    def _ready(self):
        """Check whether this inverter may be written to, and what its battery allows."""
        connection=self.connection
        connection.check_writable()
        management=connection.management()
        if management is not None and not connection.over_modbus(management):
            connection.fail('battery_management',CONTROLLED_BY,'The battery is not controlled over Modbus',
                            'external_control_off')
        self.maximum=connection.limits(management) or connection.fail(
            'battery_management',MAX_ALLOWED,'The battery reports no power limits','power_limits_invalid',4)
        first=MAX_ALLOWED-MANAGEMENT
        self.allowed=[management and connection.number(management,offset) for offset in (first,first+2)]
        return self.maximum

    @plugin_operation('apply')
    def _apply(self,command,states):
        self._recall()
        # First: whether it can be charged from the grid depends on the kind of inverter.
        self.connection.check_writable()
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        maximum=self._ready()
        charge=floor(min(maximum[0],command.charge_w))
        discharge=floor(min(maximum[1],command.discharge_w)) if command.mode=='limits' else 0
        if command.mode=='grid_charge' and charge>=STEP_W: self._charge(charge)
        # The setpoint of 0 W keeps the battery standing, and any write would keep it alive.
        elif self.orders.may_be(SETPOINT): self._stop_charging()
        # Without a lower wish the inverter needs no command at all.
        elif all(watts and most-watts<STEP_W for most,watts in zip(maximum,(charge,discharge))): return self._leave()
        else: self._limit((charge,discharge))
        self._confirm()

    def _leave(self):
        """Full power: a limit the inverter does not take back is harmless, it ends on its own."""
        if self._settled(): return
        try: self._give_back()
        except ModbusError as error:
            if not refused(error): raise

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if self._settled(): return
        self._recall()
        try:
            self._ready()
            if self.foreign: return self._forget()
            self._give_back()
        except ModbusError as error:
            # Another control has taken over, or the inverter ignores commands.
            if error.reason in ('forcible_foreign','external_control_off'): return self._forget()
            # Nothing may be written to this device, but what may be in effect ends on its own.
            if error.reason in ('device_identity','device_group') and self.orders.over(): return self._forget()
            raise


class KostalInverter(InverterDriver):
    info=PluginInfo('kostal_modbus','Kostal PV inverter / read-only Modbus TCP','inverter')
    configuration=connection_fields(71,1502)

    def __init__(self,ha,params):
        self.connection=KostalConnection(parameters(self.configuration,params),PV_PRODUCTS)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.ids={}
        self.measurement_keys=('solar','inverter_ac')+(('grid','house_total') if self.connection.grid else ())

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def has_storage(self):
        try:
            self.connection.identity()
            return self.connection.battery
        finally: self.client.close()

    def _read(self,states,now):
        return InverterReading(self.connection.read(now,storage=False)[2])


PLUGINS=(KostalModbus,KostalInverter)
