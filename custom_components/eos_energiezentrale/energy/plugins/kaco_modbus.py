"""KACO blueplanet hybrid NH3 over Modbus TCP, through the AI dongle or WLAN stick of the inverter.

Addresses are those on the wire: the number of the maker's document without its first digit, minus one. Numbers of
32 bits have their high word first. The electronics come from AISWEI, whose document describes the registers; meaning,
signs and the effect of the two limits follow the template of evcc (MIT), https://github.com/evcc-io/evcc, and
measurements of owners in its issues.

Control (off by default) leaves self-consumption to the inverter and only moves its two limits of the state of charge:
the lower one raised to the present state of charge keeps the battery from discharging, the upper one lowered to it
keeps it from charging. The inverter keeps these limits until they are changed (see ``_transport/kept_settings.py``).
It has no power limits: while the battery would exceed one, that direction is blocked. In a group of storages every
inverter goes on regulating itself and is only limited while the group allots it nothing or less than its part of the
demand. Charging from the grid is not offered.
"""
from dataclasses import dataclass
import logging
from math import floor
from time import monotonic
from zlib import crc32

from ._transport.kept_settings import KeptSettings
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement,
    PluginField, PluginInfo, PluginParameterError, bounded, house_consumption, parameters, plugin_operation,
)

_LOGGER = logging.getLogger(__name__)

# Holding registers: SunSpec marker, maker and model (32 registers of text).
MARKER, MODEL, MODEL_COUNT = 50000, 50004, 32
SERIAL, SERIAL_COUNT = 50052, 16
SUNSPEC = [0x5375, 0x6E53]
# Input registers: AC power of the inverter, PV power; the first and a second battery, each with voltage, current,
# power (two registers), temperature and state of charge.
AC_POWER, PV_POWER, BATTERY, SECOND_BATTERY, BATTERY_COUNT = 1370, 1600, 1616, 1749, 6
VOLTAGE, CURRENT, POWER, TEMPERATURE, LEVEL = 0, 1, 2, 4, 5
# Input register: state of the inverter.
STATE, FAULT = 1308, 2
# Holding registers: power at the grid connection, operating mode, limits of the state of charge in 0.01 %.
GRID, MODE, UPPER, LOWER = 6433, 1103, 1153, 1154
SELF_CONSUMPTION, GIVEN_POWER = 2, 4
FULL = 10000
NAN_16 = 0xFFFF
# Exceptions by which the inverter says that it does not know a register.
NO_REGISTER = (1, 2, 3)
# A word that is not available, such as the voltage of a battery that is not there, and what its signed registers show.
ABSENT, NOTHING = (0, NAN_16), {0, 0x8000, NAN_16}

# A command uses the measurements of the same control cycle; older ones are read again.
SAMPLE_MAX_AGE_S = 15
# The inverter may leave out its state for this long.
STATE_MAX_AGE_S = 300
# Powers up to FLOW_W count as none; the battery may exceed a limit by MARGIN_W before that counts.
FLOW_W, MARGIN_W = 100, 300
# The limits are stored settings. One in effect follows the state of charge only after that has moved away from it by
# FOLLOW (2 %) and the battery then turns round; a direction blocked for a power limit stays blocked for PARTIAL_S.
FOLLOW, PARTIAL_S = 200, 1800


def u32(words):
    """Unsigned; 'not available' is far beyond every bound."""
    return words[0]<<16 | words[1]


def s32(words):
    """Signed; 'not available' is far beyond every bound."""
    value=u32(words)
    return value-(1<<32) if value>>31 else value


@dataclass(frozen=True)
class Look:
    """The battery as last measured: when, state of charge in %, power in W (charging positive)."""
    at: float
    soc: float | None
    watts: float | None

    def flow(self,limit):
        """The power in the direction a limit blocks."""
        watts=self.watts or 0
        return max(0,watts if limit==UPPER else -watts)


class KacoConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        self.mode=None  # The operating mode as last read, and when.
        # Whether there is a second battery; None: the last reading does not tell.
        self.second=False
        self.number=None  # From the serial number, and when it was asked for.
        self.state=None  # Whether the inverter has told a fault, and when; None until it has told its state.
        self.look=None

    def identify(self):
        marker=self.holdings(MARKER,2,'identity')
        if not any(marker): self.unread('identity',MARKER,2)
        text=''
        if marker==SUNSPEC:
            words=self.holdings(MODEL,MODEL_COUNT,'identity')
            text=b''.join(word.to_bytes(2) for word in words).decode('latin-1').upper()
        if 'KACO' not in text or 'NH3' not in text:
            self.fail('identity',MARKER,'Expected a KACO blueplanet hybrid NH3','device_identity',2)

    def operating_mode(self,since):
        """Rarely changes, so it is asked again only when it was read before ``since``."""
        if self.mode is None or self.mode[1]<since:
            mode=self.holdings(MODE,1,'operating_mode')[0]
            if mode in ABSENT: self.unread('operating_mode',MODE)
            self.mode=mode,monotonic()
        return self.mode[0]

    def serial(self,since):
        """A number of its own for every inverter, read at ``since`` or later."""
        if self.number is None or self.number[1]<since:
            asked=monotonic()
            words=self.holdings(SERIAL,SERIAL_COUNT,'identity')
            text=b''.join(word.to_bytes(2) for word in words).strip(b'\0 \xff')
            if not text: self.unread('identity',SERIAL,SERIAL_COUNT)
            known,self.number=self.number,(crc32(text),asked)
            if known is not None and known[0]!=self.number[0]:
                # What the former inverter is, has or does not know says nothing about its successor: all that is asked
                # anew by the next command.
                self.identified,self.second,self.state,self.look=None,False,None,None
                self.unread('identity',SERIAL,SERIAL_COUNT)
        return self.number[0]

    def check_state(self,since):
        """Fail for an inverter that reports a fault or does not tell its state any more."""
        if self.state is None or self.state[1]<since:
            asked=monotonic()
            try: words=self.optional(self.inputs,STATE,1,'inverter_state')
            except ModbusError as error:
                if not refused(error): raise
                # Known only from AISWEI's document: a stick without it can be controlled all the same.
                if error.exception_code in NO_REGISTER: self.absent.add(STATE)
                self.diagnostics['failure']=words=None
            if words is not None and words[0] not in ABSENT: self.state=words[0]==FAULT,asked
            # An inverter that has told its state once is asked again: its last word must not count for good.
            if self.state is not None: self.absent.discard(STATE)
        if self.state is None: return
        if self.state[0]: self.fail('inverter_state',STATE,'The inverter reports a fault','storage_fault')
        if monotonic()-self.state[1]>=STATE_MAX_AGE_S: self.unread('inverter_state',STATE)

    def battery(self):
        """State of charge and power (charging positive) of all batteries."""
        first=self.inputs(BATTERY,BATTERY_COUNT,'battery')
        if not any(first): self.unread('battery',BATTERY,BATTERY_COUNT)
        second=self.optional(self.inputs,SECOND_BATTERY,BATTERY_COUNT,'second_battery')
        # A rejected register is no proof of a single battery once there was a sign of another one: it is asked again.
        if second is None and self.second is not False: self.absent.discard(SECOND_BATTERY)
        # Seen once it stays: its voltage may be missing for a moment. Without one, a flow or a level does not tell.
        elif second is not None and self.second is not True:
            rest=(*second[CURRENT:TEMPERATURE],second[LEVEL])
            self.second=second[VOLTAGE] not in ABSENT or (None if set(rest)-NOTHING else False)
        packs=[first] if self.second is False else [first,second or [0]*BATTERY_COUNT]
        levels=[None if pack[VOLTAGE] in ABSENT else bounded(pack[LEVEL],0,100) for pack in packs]
        powers=[s32(pack[POWER:POWER+2]) for pack in packs]
        soc=None if None in levels else round(sum(levels)/len(levels),1)
        watts=None if soc is None else bounded(-sum(powers),-100000,100000)
        self.look=Look(monotonic(),soc,watts)
        return self.look

    def optional_power(self,read,address,stage):
        words=self.optional(read,address,2,stage)
        return None if words is None else bounded(s32(words),-1000000,1000000)

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        look=self.battery()
        solar=bounded(u32(self.inputs(PV_POWER,2,'solar')),0,1000000)
        ac=self.optional_power(self.inputs,AC_POWER,'ac_power')
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=self.optional_power(self.holdings,GRID,'grid')
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if grid is None: self.problem('grid',GRID,2,45)
            if house is None:
                missing=ac is None or grid is None
                self.problem('house_total',AC_POWER,2,reason='not_reported' if missing else 'out_of_range')
        if solar is None: self.problem('solar',PV_POWER,2,45)
        if ac is None: self.problem('inverter_ac',AC_POWER,2)
        if look.soc is None: self.problem('battery_soc',BATTERY+LEVEL)
        if look.watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,BATTERY+POWER,2)
        return look,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}


class SocLimits(KeptSettings):
    """The limits of the state of charge in 0.01 %."""
    SETTINGS={UPPER:'upper_soc_limit',LOWER:'lower_soc_limit'}
    RANGES={UPPER:range(1,FULL+1),LOWER:range(FULL+1)}
    STAGE='soc_limits'

    def read(self,since):
        return dict(zip((UPPER,LOWER),self.connection.holdings(UPPER,2,self.STAGE)))

    def write(self,words):
        for limit,word in words.items(): self.connection.send(limit,word,self.SETTINGS[limit])

    def refused(self,error):
        return refused(error)

    def valid(self,own):
        return own[LOWER]<own[UPPER]

    def possible(self,limit,word,own):
        """It blocks at any state of charge, but never beyond the user's own limits."""
        return own[LOWER]<=word<=(FULL if limit==LOWER else own[UPPER])

    def device(self,since):
        return self.connection.serial(since)

    def _invalid(self,own):
        self.shown=None  # Asked again as soon as the user has corrected it.
        super()._invalid(own)


class KacoModbus(BatteryDriver):
    info=PluginInfo('kaco_modbus','KACO blueplanet hybrid NH3 / Modbus TCP','battery')
    configuration=connection_fields(3)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_charge_power','Highest charging power of the battery (W)','number',required=False),
        PluginField('battery_discharge_power','Highest discharging power of the battery (W)','number',required=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=KacoConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=lambda address,words: self.written(SocLimits.SETTINGS[address],words[0]/100)
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        # The device does not tell them: only the user knows from which power on there is nothing to limit.
        self.highest={}
        for limit,key in ((LOWER,'battery_discharge_power'),(UPPER,'battery_charge_power')):
            if self.enabled and bounded(values[key],FLOW_W,100000) is None:
                raise PluginParameterError('The highest powers of the battery are required',key)
            self.highest[limit]=values[key]
        self.limits=SocLimits(self,self.connection)
        # Until when a direction stays blocked because the battery has exceeded a power limit.
        self.blocked_until=dict.fromkeys(self.highest,0)
        self.charging=False  # Whether the last command allowed charging.
        self.nothing=None  # Whether the house needed power when the last share in a group was nothing.
        self.noted=False

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return False

    def power_limits(self,states):
        return (self.highest[UPPER],self.highest[LOWER]) if self.enabled else None

    def close(self):
        self.client.close()

    def nameplate(self):
        """Whether the inverter measures the grid; size and powers of the battery it does not tell."""
        connection=self.connection
        try:
            connection.identity()
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            measured=connection.grid and connection.optional_power(connection.holdings,GRID,'grid')
            return BatteryNameplate(hybrid=True,grid_meter=True if measured else None)
        finally: self.client.close()

    def _read(self,states,now):
        try:
            look,measurements=self.connection.read(now)
            self._watch(look)
        finally: self.limits.confirm(now)
        stamp=now if look.watts is not None else None
        charge,discharge=(None if stamp is None else look.flow(limit) for limit in (UPPER,LOWER))
        return BatteryReading(look.soc,charge,discharge,now if look.soc is not None else None,stamp,stamp,measurements)

    def _watch(self,look):
        """Note whether the battery charges or discharges beyond a limit of this plugin."""
        self.limits.watch(None if look.watts is None else any(
            self.limits.limit(limit) is not None and look.flow(limit)>MARGIN_W
            and self._loose(limit,look.soc*100)<=-100 for limit in self.highest),look.watts)

    def _loose(self,limit,level):
        """How far (0.01 %) the battery may still go before a limit blocks it; negative: beyond the limit."""
        return (level-self.limits.limit(limit))*(1 if limit==LOWER else -1)

    def _look(self):
        """The battery in this control cycle."""
        connection=self.connection
        look=connection.look
        if look is None or monotonic()-look.at>=SAMPLE_MAX_AGE_S: look=connection.battery()
        if connection.second:
            connection.fail('second_battery',SECOND_BATTERY,'The limits apply to only one battery','two_batteries')
        if connection.second is None:
            connection.unread('second_battery',SECOND_BATTERY,BATTERY_COUNT)
        if look.watts is None: connection.unread('battery',BATTERY,BATTERY_COUNT)
        return look

    def _check(self,since):
        self.connection.identity()
        self.connection.check_state(since)
        mode=self.connection.operating_mode(since)
        if mode!=SELF_CONSUMPTION:
            self.connection.mode=None  # Asked again as soon as the user has corrected it.
            self.connection.fail('operating_mode',MODE,'The inverter does not regulate self-consumption',
                                 'forcible_foreign' if mode==GIVEN_POWER else 'storage_mode')

    def _share(self,charge,discharge,demand):
        """What the share of a group allows: for both limits the power and how much of it is asked for, in W.

        The group cuts a share to the ``demand`` of the house, in one direction at most. That says whether the battery
        may go that way, not how far: only for discharging the part of the demand comes with it. None: nothing is said
        about this direction, and as the limits are stored, it stays as it is.
        """
        most_in,most_out=self.highest[UPPER],self.highest[LOWER]
        if demand is None:  # Not cut to it: a zero is one of the plan.
            return {UPPER:(most_in if charge else 0,0),LOWER:(most_out if discharge else 0,0)}
        if discharge: return {UPPER:(None,0),LOWER:(max(discharge,FLOW_W),demand)}
        if charge: return {UPPER:(most_in,0),LOWER:(None,0)}
        return {UPPER:(None if demand>=0 else 0,0),LOWER:(None if demand<=0 else 0,0)}

    def _blocked(self,limit,watts,flow):
        """Whether to block a direction in which ``watts`` are allowed; None leaves it as it is."""
        if watts is None: return self.limits.limit(limit) is not None
        clock=monotonic()
        if not FLOW_W<=watts<self.highest[limit]-FLOW_W:
            self.blocked_until[limit]=0
            return watts<FLOW_W
        if flow>watts+MARGIN_W:
            self.blocked_until[limit]=clock+PARTIAL_S
            if not self.noted:
                # Easily overlooked: a maximum power below the highest one in the settings of the storage.
                self.noted=True
                _LOGGER.warning('kaco_modbus blocks_above_limit: the battery is blocked for %d min whenever it exceeds '
                                'the %d W allowed for %s',PARTIAL_S//60,watts,
                                'charging' if limit==UPPER else 'discharging')
        return clock<self.blocked_until[limit]

    def _word(self,limit,own,look):
        """The limit that blocks a direction: the state of charge, never beyond the user's own limits."""
        level=round(look.soc*100)
        if self.limits.limit(limit) is not None and (
                self._loose(limit,level)<FOLLOW or look.flow(limit)<=FLOW_W): return self.limits.limit(limit)
        return max(own[LOWER],level) if limit==LOWER else min(own[UPPER],max(own[LOWER],level))

    def _asking(self,action,*arguments):
        """Run ``action``; a question the inverter refuses, or any request while it is busy, only pauses control.

        It may work the next time, as after no answer. A limit that is refused stays a refusal.
        """
        try: action(*arguments)
        except ModbusError as error:
            if (error.exception_code is None
                    or refused(error) and error._plugin_failure_context['stage'] in SocLimits.SETTINGS.values()): raise
            raise ModbusReadError(
                str(error),exception_code=error.exception_code,reason='invalid_response') from error

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not offered')
        charge,discharge=floor(command.charge_w),0 if command.mode=='block_discharge' else floor(command.discharge_w)
        # That a vehicle waits for the battery shows only in this change; it would give up before the rest is over.
        if self.charging and not charge: self.blocked_until[LOWER]=0
        self.charging=charge>0
        share=None
        if command.min_soc is not None:
            # Only a group tells it. Before the direction changes all storages get nothing; the share follows at once.
            demand,before=command.net_demand_w,self.nothing
            self.nothing=None if charge or discharge else (demand or 0)>0
            if self.nothing not in (None,before): return
            share=self._share(charge,discharge,demand)

        def wanted(own):
            look=self._look()
            allowed=share or {UPPER:(charge,look.flow(UPPER)),LOWER:(discharge,look.flow(LOWER))}
            return {limit:self._word(limit,own,look) if self._blocked(limit,watts,flow) else own[limit]
                    for limit,(watts,flow) in allowed.items()}
        self._asking(self.limits.command,self._check,wanted)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's limits; without a command of this plugin nothing is written."""
        self._asking(self.limits.give_back)


PLUGINS=(KacoModbus,)
