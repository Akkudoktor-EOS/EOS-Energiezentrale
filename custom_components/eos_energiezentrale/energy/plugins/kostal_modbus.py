"""Kostal PLENTICORE hybrid and battery inverters over Modbus TCP, PIKO IQ as a PV inverter.

Registers, units and signs are those of Kostal's "Interface description MODBUS (TCP) & SunSpec with control
information" (revision 2.10); its numbers are the addresses on the wire. The three registers used for control
and the pause between two kinds of command follow evcc (MIT, https://github.com/evcc-io/evcc).

Control (off by default) needs the battery control of the inverter set to "external via protocol (Modbus TCP)".
Limits for charging and discharging leave self-consumption to the inverter; charging from the grid (off by
default as well) uses the setpoint of the battery power. Every command ends with the time limit set in the
inverter unless it is repeated: without Home Assistant the inverter regulates on its own again.

Each write restarts that time limit for all commands. So limits and setpoint are never in use together: before
one kind follows the other nothing is written until the time limit is over, and the inverter regulates meanwhile.
For the same reason the last command stays remembered until then, also across a restart.

Devices show a written value late and now and then answer with nothing but zeros. Neither may look like another
control, another device or a reading.
"""
import logging
from math import floor, isfinite
import struct
from time import monotonic

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, InverterDriver,
    InverterReading, Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, bounded,
    house_consumption, parameters, plugin_operation,
)

_LOGGER = logging.getLogger(__name__)

# Identity: Modbus address (never 0) with the order of the two words of a number, maker, product name, type of the
# battery, role in a group of devices, rating.
UNIT, MAKER, PRODUCT, BATTERY_TYPE, GROUP_ROLE, RATING = 4, 535, 768, 588, 1545, 531
STORAGE_PRODUCTS, PV_PRODUCTS = ('PLENTICORE',), ('PLENTICORE','PIKO IQ')
# Client or host of a group (MDC): such devices take their commands from registers of the whole group.
GROUPED = (1, 2)

# Measurements. HOME starts a block: consumption of the house from battery (+0), grid (+2) and PV (+10).
# The working state and what it says about the grid; Kostal does not explain state 17, "ESB".
STATE, SUPPLY = 56, {6:'grid',17:'backup'}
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

# Commands are repeated this often, but at least three times within the time limit of the inverter.
RENEW_S = 15
TIMEOUT_DEFAULT_S, TIMEOUT_RANGE_S = 60, (30, 600)
# Added to the time limit before the other kind of command, as in evcc.
SETTLE_S = 5
# So long the device may go on showing an earlier command.
LAG_S = 90
# A battery that allows less than this in both directions is cold: that says nothing about its size.
COLD_W = 2000
# Smaller changes wait for the next repetition; to and from 0 W counts at once.
STEP_W = 100
# Some PLENTICORE G3 go on discharging with up to 260 W although it is blocked.
EFFECT_MARGIN_W = 300
EFFECT_S = 120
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


class KostalConnection(ModbusDevice):
    def __init__(self,values,products):
        super().__init__(values)
        self.products=products
        self.big_endian=self.battery=self.battery_inverter=self.grouped=False
        self.rated_w=None
        self.conflicts=0
        # Whether the grid is there, as stated last: most states do not tell.
        self.supply=None

    def identify(self):
        order=(self.filled(self.optional(self.holdings,UNIT,2,'identity'),UNIT)
               or self.holdings(UNIT+1,1,'identity'))[-1]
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
        if grid is None or ac is None: return grid
        words=self.optional(self.holdings,HOME,HOME_COUNT,'home')
        parts=[self.number(words,offset) for offset in (0,2,10)] if words else [None]
        if None in parts: return grid
        # Exactly 0 W although the house needs something else: an empty answer.
        if not grid and abs(sum(parts)-ac)>=SIGN_W: return None
        if abs(ac)>=SIGN_W and abs(grid-sum(parts))<=SAME_W:
            self.problem('grid',GRID_POWER,2,45,'meter_position')
            return None
        return grid

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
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
        words=self.optional(self.holdings,STATE,2,'inverter_state')
        # A small number: one of the two words is 0, whatever their order.
        if words: self.supply=SUPPLY.get(max(words),self.supply)
        return PowerSupplyReading(self.supply,now) if self.supply else None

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
        self.renew_s=min(RENEW_S,self.timeout_s/3)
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
        # Kind of the last command (SETPOINT or LIMITS) and when the device may have received it.
        self.kind=None
        self.sent_at=self.started=monotonic()
        # In effect: the limits (charge W, discharge W) and the power of a charge from the grid; None after
        # a lost answer. 0 once the charge was ended. The limits last asked for differ if the device refused one.
        self.limits=self.asked=None
        self.charging=0
        # What the battery allowed when it was last asked, and its power last read.
        self.maximum=self.watts=None
        # Given back, but the last command may still be in effect or on display.
        self.returned=False
        # What the device may still show per register: value -> until when; after a restart it may be anything.
        self.past={address:{} for address in SETTINGS}
        self.latest={}
        self.unsure_until=self.started
        # Since when the battery power does not follow the command; attempts to charge without effect.
        self.deviation=None
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        self.sent_at=monotonic()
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
        if self.returned and monotonic()-self.sent_at>=max(self.timeout_s+SETTLE_S,LAG_S):
            self.returned=False
            self.hold_limits(False)
        soc,watts,measurements=self.connection.read(now)
        supply=self.connection.power_supply(now)
        self.watts=watts
        self._watch(watts,soc)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=supply)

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
            ac=connection.value(AC_POWER,'inverter_ac')
            # Without AC power a meter on the house side reads the same: then nothing is claimed.
            measured=ac is not None and abs(ac)>=SIGN_W and connection.grid_power(ac,management) is not None
            return BatteryNameplate(round(capacity) if capacity else None,*powers,
                                    hybrid=not connection.battery_inverter,grid_meter=True if measured else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        return self.connection.limits(self.connection.management())

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        if watts is not None and self.charging:
            if watts>=IDLE_W: self.failures=0
            # A nearly full battery takes little power; that is no failure.
            elif self.charging>EFFECT_MARGIN_W and soc is not None and soc<FULL_SOC: kind='idle'
        elif watts is not None and self.limits is not None:
            charge,discharge=self.limits
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _recall(self):
        """What was commanded before a restart; its time limit counts from the start of this driver."""
        if self.kind is not None or self.limits_held is False: return
        # Without knowing the kind neither may follow at once.
        self.kind=SETPOINT if SETTINGS[SETPOINT] in self.held_settings else LIMITS if self.held_settings else 'unknown'
        if self.kind==SETPOINT: self.charging=None
        self.sent_at=self.started
        self.unsure_until=self.started+LAG_S

    def _waiting(self,kind):
        """True while a command of the other kind may be in effect; any write now would keep it alive."""
        return self.kind not in (None,kind) and monotonic()-self.sent_at<self.timeout_s+SETTLE_S

    def _due(self):
        return monotonic()-self.sent_at>=self.renew_s

    def _command(self,address,watts):
        """Send one command. What the release has to give back is stored before."""
        kind=SETPOINT if address==SETPOINT else LIMITS
        before,held,returned=self.kind,(self.limits_held,self.held_settings),self.returned
        if before!=kind or not self.limits_held:
            self.hold_limits(True,{SETTINGS[SETPOINT]:0} if kind==SETPOINT else
                             {SETTINGS[key]:value for key,value in zip(LIMITS,self.maximum)})
        self.kind,self.returned=kind,False
        try: self.connection.command(address,watts)
        except ModbusError as error:
            if refused(error):
                # The device still follows what it had before; an unreadable memory stays marked.
                self.kind,self.returned=before,returned
                if held[0] is not None: self.hold_limits(*held)
            raise
        finally:
            # The former value is on display until this one takes over.
            for value in (self.latest.get(address,watts),watts): self._remember(address,value)
            self.latest[address]=watts

    def _remember(self,address,watts):
        now=monotonic()
        self.past[address]={**{value:until for value,until in self.past[address].items() if until>now},watts:now+LAG_S}

    def _former(self,address,watts):
        """Whether the device may show ``watts`` only because it is late."""
        now=monotonic()
        return now<self.unsure_until or any(
            abs(watts-value)<STEP_W and now<until for value,until in self.past[address].items())

    def _allowed(self,management):
        """The powers the battery allows; kept for the release."""
        self.maximum=self.connection.limits(management) or self.connection.fail(
            'battery_management',MAX_ALLOWED,'The battery reports no power limits','power_limits_invalid',4)
        # The device may show these instead of a limit, also 0 W for a full battery.
        for address in LIMITS if management else ():
            watts=self.connection.number(management,address-MAX_CHARGE+MAX_ALLOWED-MANAGEMENT)
            if watts is not None: self._remember(address,watts)
        return self.maximum

    def _check_foreign(self):
        """Refuse to command a battery that another control drives as well."""
        connection=self.connection
        words=connection.twice(
            lambda: connection.optional(connection.holdings,SETPOINT,COMMANDS_COUNT,'other_control'))
        if words is None: return
        shown=[connection.number(words,address-SETPOINT) for address in SETTINGS]
        if None in shown: return
        setpoint,*limits=shown
        # Once the time limit is over the device shows its own values again instead of those of this plugin.
        fresh=monotonic()-self.sent_at<self.timeout_s
        foreign=False
        if self._former(SETPOINT,setpoint): pass
        elif self.charging: foreign=fresh and not -self.charging-STEP_W<setpoint<STEP_W
        elif self.charging==0:
            # A setpoint the battery follows although this plugin set none.
            foreign=(abs(setpoint)>=EFFECT_MARGIN_W and self.watts is not None
                     and abs(self.watts+setpoint)<=EFFECT_MARGIN_W)
        if fresh and self.limits is not None:
            # Less than was sent may be the device's own maximum, but not 0 W; all the battery allows is no limit.
            foreign=foreign or any((value<1 and own>=STEP_W or own+STEP_W<=value<=most-STEP_W)
                                   and not self._former(address,value)
                                   for address,own,value,most in zip(LIMITS,self.limits,limits,self.maximum))
        if foreign:
            connection.fail('other_control',SETPOINT,'The battery is driven by another control','forcible_foreign',
                            COMMANDS_COUNT)
        if not self.charging and self.limits is None:
            # Shown before the first command, so maybe also for a while after it.
            for address,watts in zip(SETTINGS,shown): self._remember(address,watts)

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _charge(self,watts):
        """Charge the battery with ``watts`` from PV and the grid."""
        if self.charging and self._deviates('idle',START_S):
            self._stop_charging()
            self._give_up_charging('The battery does not follow the charging command')
        if self.limits is not None: self.limits=self.deviation=None  # They end on their own.
        if self._waiting(SETPOINT): return
        # Less power counts at once: the limit of the grid connection may be the reason.
        if self.charging and not self._due() and 0<=watts-self.charging<STEP_W: return
        self._check_foreign()
        before,self.charging=self.charging,None
        try: self._command(SETPOINT,-watts)
        except ModbusError as error:
            if not refused(error): raise
            self.charging=before
            self._give_up_charging('The device refuses the charging command')
        self.charging=watts

    def _stop_charging(self):
        """End a charge of this plugin: the battery stands until the time limit is over."""
        if self.charging==0: return
        try: self._command(SETPOINT,0)
        except ModbusError as error:
            # Nothing repeats the setpoint, so it ends with the time limit.
            if not refused(error): raise
        self.charging=0
        self.deviation=None

    def _limit(self,limits):
        """Set the limits (charge W, discharge W) and repeat them."""
        if self._waiting(LIMITS): return
        due=self.limits is None or self._due()
        if due or any(new!=old and (not new or not old or abs(new-old)>=STEP_W) for new,old in zip(limits,self.asked)):
            self._check_foreign()
            effective,refusal=list(self.limits or self.maximum),None
            self.limits=None
            for index,(address,watts,most) in enumerate(zip(LIMITS,limits,self.maximum)):
                try:
                    self._command(address,watts)
                    effective[index]=watts
                except ModbusError as error:
                    if not refused(error): raise
                    # Not allowed to do more than before: tried again with the next repetition.
                    if watts<=effective[index] and watts<=most-STEP_W: refusal=error
            if refusal is not None: raise refusal
            self.limits,self.asked=tuple(effective),limits
        if self._deviates('excess',EFFECT_S) and not self.connection.looks_after_itself():
            self.connection.fail('battery_power',BATTERY_POWER,'The battery power stays beyond the limits',
                                 'readback_mismatch')

    def _give_back(self,maximum):
        """The last command: from here on nothing is repeated, and the inverter regulates on its own."""
        if not self.limits_held or self.returned: return
        if self.kind==SETPOINT: self._stop_charging()
        else:
            # Free the battery at once. It may allow less at the moment than when it was limited.
            own=[max(watts,self.held_settings.get(SETTINGS[address],0)) for address,watts in zip(LIMITS,maximum)]
            for address,watts in zip(LIMITS,own):
                try: self._command(address,watts)
                except ModbusError as error:
                    # Nothing repeats the limit, so it ends with the time limit.
                    if not refused(error): raise
        self.limits=self.deviation=None
        # Forgotten only later: until then a restart has to know what may be in effect or on display.
        self.returned=True

    @plugin_operation('apply')
    def _apply(self,command,states):
        self._recall()
        connection=self.connection
        connection.identity()
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        if connection.grouped:
            connection.fail('identity',GROUP_ROLE,'The inverter belongs to a group of devices','device_group')
        management=connection.management()
        if management is not None and not connection.over_modbus(management):
            connection.fail('battery_management',CONTROLLED_BY,'The battery is not controlled over Modbus',
                            'external_control_off')
        maximum=self._allowed(management)
        charge=floor(min(maximum[0],command.charge_w))
        if command.mode=='grid_charge' and charge>=STEP_W: return self._charge(charge)
        if self.kind==SETPOINT: self._stop_charging()
        discharge=0 if command.mode in ('block_discharge','grid_charge') else floor(min(maximum[1],command.discharge_w))
        # Without a lower wish the inverter needs no command at all.
        if all(watts and most-watts<STEP_W for most,watts in zip(maximum,(charge,discharge))): self._give_back(maximum)
        else: self._limit((charge,discharge))

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        if not self.limits_held or self.returned: return
        self._recall()
        self.connection.identity()
        management=self.connection.management()
        if management is not None and not self.connection.over_modbus(management):
            # Switched back at the inverter: it ignores commands, so nothing of this plugin is in effect.
            self.limits=self.deviation=None
            self.charging=0
            self.hold_limits(False)
        else: self._give_back(self._allowed(management))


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
        return InverterReading(self.connection.read(now)[2])


PLUGINS=(KostalModbus,KostalInverter)
