"""KACO blueplanet hybrid NH3 over Modbus TCP, through the AI dongle or WLAN stick of the inverter.

Addresses are those on the wire: the number of the maker's document without its first digit, minus one. Numbers of
32 bits have their high word first. The electronics come from AISWEI, whose document describes the registers; meaning,
signs and the effect of the two limits follow the template of evcc (MIT), https://github.com/evcc-io/evcc, and
measurements of owners in its issues.

Control (off by default) leaves self-consumption to the inverter and only moves its two limits of the state of charge:
the lower one raised to the present state of charge keeps the battery from discharging, the upper one lowered to it
keeps it from charging. The inverter keeps these limits until they are changed, so the values it had before are
remembered across a restart and written back by the release. It has no power limits: while the battery would exceed
one, that direction is blocked. Charging from the grid is not offered.
"""
from dataclasses import dataclass
import logging
from math import floor
from time import monotonic

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, GridChargeUnavailable, HardwareAPIError, Measurement, PluginField,
    PluginInfo, PluginParameterError, bounded, house_consumption, parameters, plugin_operation, report_plugin_read,
)

_LOGGER = logging.getLogger(__name__)

# Holding registers: SunSpec marker, maker and model (32 registers of text).
MARKER, MODEL, MODEL_COUNT = 50000, 50004, 32
SUNSPEC = [0x5375, 0x6E53]
# Input registers: AC power of the inverter, PV power; the first and a second battery, each with voltage, current,
# power (two registers), temperature and state of charge.
AC_POWER, PV_POWER, BATTERY, SECOND_BATTERY, BATTERY_COUNT = 1370, 1600, 1616, 1749, 6
VOLTAGE, POWER, LEVEL = 0, 2, 5
# Input register: state of the inverter.
STATE, FAULT = 1308, 2
# Holding registers: power at the grid connection, operating mode, limits of the state of charge in 0.01 %.
GRID, MODE, UPPER, LOWER = 6433, 1103, 1153, 1154
SELF_CONSUMPTION, GIVEN_POWER = 2, 4
# Names of the limits in the write monitor, and in the values remembered for the release.
SETTINGS = {LOWER:'lower_soc_limit',UPPER:'upper_soc_limit'}
FULL = 10000
NAN_16 = 0xFFFF
# Exceptions by which the inverter says that it does not know a register.
NO_REGISTER = (1, 2, 3)
# Voltage of a battery that is not there.
ABSENT = (0, NAN_16)

# The limits and the mode are settings: they are read this often.
SETTINGS_MAX_AGE_S = 60
# A command uses the measurements of the same control cycle; older ones are read again.
SAMPLE_MAX_AGE_S = 15
# Powers up to FLOW_W count as none; the battery may exceed a limit by MARGIN_W before that counts.
FLOW_W, MARGIN_W = 100, 300
# The limits are stored settings. One in effect follows the state of charge only after that has moved away from it by
# FOLLOW (2 %) and the battery then turns round; a direction blocked for a power limit stays blocked for PARTIAL_S.
FOLLOW, PARTIAL_S = 200, 1800
# An owner has seen it take up to 40 s until a limit works. Seconds of a flow beyond it until it is sent once more,
# then reported.
REPEAT_S, EFFECT_S = 75, 150
# The stick may show a written limit late. If it still shows an earlier one after that time, the write may not have
# been carried out: it is repeated this often, then with a notice and, while it blocks, only a few times a day.
SETTLE_S = 300
REPEATS, LATE_S = 3, 6*3600
# The limits cannot be read for this long after the return: that is reported.
UNREAD_S = 1800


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
        self.settings={}
        self.second=False
        self.fault=None  # Until the inverter has told its state.
        self.look=None

    def identify(self):
        self.settings.clear()
        marker=self.holdings(MARKER,2,'identity')
        if not any(marker): self.unread('identity',MARKER,2)
        text=''
        if marker==SUNSPEC:
            words=self.holdings(MODEL,MODEL_COUNT,'identity')
            text=b''.join(word.to_bytes(2) for word in words).decode('latin-1').upper()
        if 'KACO' not in text or 'NH3' not in text:
            self.fail('identity',MARKER,'Expected a KACO blueplanet hybrid NH3','device_identity',2)

    def setting(self,address,count,stage,valid,max_age):
        """Holding registers that rarely change, asked again only when they are older than ``max_age``."""
        known=self.settings.get(address)
        if known is not None and monotonic()-known[1]<max_age: return known[0]
        words=self.holdings(address,count,stage)
        if not valid(words): self.unread(stage,address,count)
        self.settings[address]=(words,monotonic())
        return words

    def limits(self,max_age=SETTINGS_MAX_AGE_S):
        """The two limits as set in the device, in 0.01 %."""
        return dict(zip((UPPER,LOWER),self.setting(UPPER,2,'soc_limits',any,max_age)))

    def operating_mode(self,max_age):
        return self.setting(MODE,1,'operating_mode',any,max_age)[0]

    def faulty(self):
        """Whether the inverter reports a fault; while it does not tell its state the last word counts."""
        try: words=self.optional(self.inputs,STATE,1,'inverter_state')
        except ModbusError as error:
            if not refused(error): raise
            # Known only from AISWEI's document: a stick without it can be controlled all the same.
            if error.exception_code in NO_REGISTER: self.absent.add(STATE)
            self.diagnostics['failure']=words=None
        if words is not None and words[0] not in ABSENT: self.fault=words[0]==FAULT
        # An inverter that has told its state once is asked again: its last word must not count for good.
        if self.fault is not None: self.absent.discard(STATE)
        return self.fault

    def battery(self):
        """State of charge and power (charging positive) of all batteries."""
        first=self.inputs(BATTERY,BATTERY_COUNT,'battery')
        if not any(first): self.unread('battery',BATTERY,BATTERY_COUNT)
        second=self.optional(self.inputs,SECOND_BATTERY,BATTERY_COUNT,'second_battery')
        # Seen once it stays: its voltage may be missing for a moment.
        self.second=self.second or second is not None and second[VOLTAGE] not in ABSENT
        packs=[first,second or [NAN_16]*BATTERY_COUNT] if self.second else [first]
        levels=[None if pack[VOLTAGE] in ABSENT else bounded(pack[LEVEL],0,100) for pack in packs]
        powers=[s32(pack[POWER:POWER+2]) for pack in packs]
        soc=None if None in levels else round(sum(levels)/len(levels),1)
        watts=None if soc is None else bounded(-sum(powers),-100000,100000)
        self.look=Look(monotonic(),soc,watts)
        return self.look

    def _optional_power(self,read,address,stage):
        words=self.optional(read,address,2,stage)
        return None if words is None else bounded(s32(words),-1000000,1000000)

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        look=self.battery()
        solar=bounded(u32(self.inputs(PV_POWER,2,'solar')),0,1000000)
        ac=self._optional_power(self.inputs,AC_POWER,'ac_power')
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=self._optional_power(self.holdings,GRID,'grid')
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
        self.client.on_write=lambda address,words: self.written(SETTINGS[address],words[0]/100)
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
        # Limits in the device as acknowledged, or as read before the first command, and all that may still be shown.
        self.sent={}
        self.ours={limit:set() for limit in SETTINGS}
        # True: marked before a restart, so any limit may be one of this plugin.
        self.inherited=False
        # When a limit was last written, and how often again because the device showed an earlier one.
        self.written_at=None
        self.repeats=0
        # Until when a direction stays blocked because the battery has exceeded a power limit.
        self.blocked_until=dict.fromkeys(SETTINGS,0)
        self.noted=False
        # Since when the battery passes a limit, and whether that was sent once more for it.
        self.excess_since=None
        self.repeated=False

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

    def _read(self,states,now):
        look,measurements=self.connection.read(now)
        self._watch(look)
        self._confirm(now)
        stamp=now if look.watts is not None else None
        charge,discharge=(None if stamp is None else look.flow(limit) for limit in (UPPER,LOWER))
        return BatteryReading(look.soc,charge,discharge,now if look.soc is not None else None,stamp,stamp,measurements)

    def _watch(self,look):
        """Note since when the battery goes on charging or discharging beyond a limit of this plugin."""
        if look.watts is None: return  # That does not tell whether it does.
        beyond=self.limits_held and any(
            self.sent.get(limit) not in (None,self.held_settings.get(SETTINGS[limit]))
            and look.flow(limit)>MARGIN_W and self._loose(limit,look.soc*100)<=-100 for limit in SETTINGS)
        if not beyond: self.excess_since,self.repeated=None,False
        elif self.excess_since is None: self.excess_since=monotonic()

    def _exceeded(self,seconds):
        return self.excess_since is not None and monotonic()-self.excess_since>=seconds

    def _loose(self,limit,level):
        """How far (0.01 %) the battery may still go before a limit blocks it; negative: beyond the limit."""
        return level-self.sent[limit] if limit==LOWER else self.sent[limit]-level

    def _returned(self):
        """True when the last limits sent are the user's own."""
        return bool(self.limits_held) and all(self.sent.get(limit)==self.held_settings.get(name,-1)
                                              for limit,name in SETTINGS.items())

    def _confirm(self,now):
        """Compare the limits of the device with those sent; clear the mark once it shows the own ones again.

        An earlier limit of this plugin may be shown late, or the last one was acknowledged without effect: it is
        written again. Such a value must not be taken for the user's. A third value was set by somebody else.
        """
        clock=monotonic()
        if not self.limits_held or self.written_at is None: return
        connection,sent=self.connection,dict(self.sent)
        try:
            words=self._shown(SETTINGS_MAX_AGE_S)
            # An unknown one is written by the next command.
            if connection.settings[UPPER][1]-self.written_at<SETTLE_S or len(sent)<len(words): return
            late=[limit for limit,word in words.items() if word!=sent[limit]
                  and (self.inherited or word in self.ours[limit]
                       or word==self.held_settings.get(SETTINGS[limit]))]
            # A notice only ends with a confirmation.
            if not late or self.repeats>=REPEATS: self._note(late,now)
            if late:
                # After the return only the few times: a later change by the user must not be undone.
                if self.repeats<REPEATS or not self._returned() and clock-self.written_at>=LATE_S:
                    self.repeats=min(self.repeats+1,REPEATS)
                    for limit in late: self._write(limit,sent[limit])
                return
        except OSError:
            # The measurements are complete; the limits are compared again with the next ones.
            connection.diagnostics['failure']=None
            self.sent=sent
            # With control on, the next command reports it.
            if self._returned() and clock-self.written_at>=UNREAD_S: self._note(True,now)
            return
        if self._returned():
            for shown in self.ours.values(): shown.clear()
            self.inherited=False
            self.hold_limits(False)

    def _note(self,failing,now):
        """One notice while a limit stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The inverter does not show the limits sent',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _shown(self,max_age):
        """The limits the device shows; an answer that cannot be true is none."""
        words=self.connection.limits(max_age)
        if not 0<words[UPPER]<=FULL or words[LOWER]>FULL: self.connection.unread('soc_limits',UPPER,2)
        return words

    def _own_limits(self,max_age=SETTINGS_MAX_AGE_S,release=False):
        """The limits of the user: the remembered ones, else those the device shows.

        A limit that neither the user had before nor this plugin has set belongs to somebody else: it stays, and
        control ends if it replaces a block.
        """
        own=self.connection.limits(max_age) if self.limits_held is False else {
            limit:self.held_settings.get(name) for limit,name in SETTINGS.items()}
        # Without a usable mark the device may show limits of this plugin: they must not become the user's.
        if None in own.values() or not own[LOWER]<own[UPPER]<=FULL:
            self.connection.fail('soc_limits',UPPER,'No usable limits of the user','soc_limits_invalid',2)
        if self.limits_held is False:
            self.sent=dict(own)
            return own
        if not self.sent and not any(self.ours.values()): self.inherited=True
        foreign={limit:word for limit,word in self._shown(max_age).items() if self._foreign(limit,word,own)}
        if foreign:
            blocked=[limit for limit in foreign if self.sent.get(limit,own[limit])!=own[limit]]
            own.update(foreign)
            self.sent.update(foreign)
            self.written_at=self.written_at or monotonic()  # From then on it is compared, also after a restart.
            self.hold_limits(True,{SETTINGS[limit]:word for limit,word in own.items()})
            if blocked and not release:
                self.connection.fail('soc_limits',blocked[0],'Something else changes the limits','forcible_foreign')
        return own

    def _foreign(self,limit,word,own):
        """Whether a limit shown by the device was set neither by the user before nor by this plugin."""
        if word in self.ours[limit] or word in (own[limit],self.sent.get(limit)): return False
        # From before a restart it may have blocked at any state of charge within the user's limits.
        return not self.inherited or not own[LOWER]<=word<=(FULL if limit==LOWER else own[UPPER])

    def _write(self,limit,word):
        """Write one limit; without an acknowledgement it is unknown and written again by the next command."""
        before,known=self.sent.pop(limit,None),word in self.ours[limit]
        self.ours[limit].add(word)
        self.written_at=monotonic()
        try: self.connection.send(limit,word,SETTINGS[limit])
        except ModbusError as error:
            if refused(error):
                if before is not None: self.sent[limit]=before
                if not known: self.ours[limit].discard(word)
            raise
        self.sent[limit]=word

    def _single(self):
        """The battery in this control cycle; with a second one the limits are not touched."""
        connection=self.connection
        look=connection.look
        if look is None or monotonic()-look.at>=SAMPLE_MAX_AGE_S: look=connection.battery()
        if connection.second:
            connection.fail('second_battery',SECOND_BATTERY,'The limits apply to only one battery','two_batteries')
        return look

    def _look(self):
        look=self._single()
        if look.watts is None:
            self.connection.fail('battery',BATTERY,'No state of the battery','telemetry_missing',BATTERY_COUNT)
        if self.connection.faulty():
            self.connection.fail('inverter_state',STATE,'The inverter reports a fault','storage_fault')
        return look

    def _check_mode(self,max_age):
        mode=self.connection.operating_mode(max_age)
        if mode!=SELF_CONSUMPTION:
            del self.connection.settings[MODE]  # Asked again as soon as the user has corrected it.
            self.connection.fail('operating_mode',MODE,'The inverter does not regulate self-consumption',
                                 'forcible_foreign' if mode==GIVEN_POWER else 'storage_mode')

    def _blocked(self,limit,watts,flow):
        """Whether to block a direction in which ``watts`` are allowed."""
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
        word=max(own[LOWER],level) if limit==LOWER else min(own[UPPER],max(own[LOWER],level))
        before=self.sent.get(limit)
        if before in (None,own[limit]) or self._loose(limit,level)>=FOLLOW and look.flow(limit)>FLOW_W: return word
        return before

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not offered')
        self.connection.identity()
        look=self._look()
        allowed={UPPER:floor(command.charge_w),
                 LOWER:0 if command.mode=='block_discharge' else floor(command.discharge_w)}
        blocked={limit:self._blocked(limit,watts,look.flow(limit)) for limit,watts in allowed.items()}
        repeat=self._exceeded(REPEAT_S) and not self.repeated
        # No write relies on settings of up to a minute ago: the user or another control may have changed them since.
        for max_age in SETTINGS_MAX_AGE_S,SAMPLE_MAX_AGE_S:
            self._check_mode(max_age)
            own=self._own_limits(max_age)
            words={limit:self._word(limit,own,look) if blocked[limit] else own[limit] for limit in allowed}
            words={limit:word for limit,word in words.items()
                   if word!=self.sent.get(limit) or repeat and word!=own[limit]}
            if not words: break
        for limit,word in words.items():
            self.hold_limits(True,{SETTINGS[key]:value for key,value in own.items()})
            self.repeats=0
            self._write(limit,word)
        self.repeated=self.repeated or repeat
        if self._exceeded(EFFECT_S):
            self.connection.fail('soc_limits',BATTERY+POWER,'The battery passes the limit','readback_mismatch',2)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's limits; without a command of this plugin nothing is written."""
        if self.limits_held is False or self._returned(): return
        self.connection.identity()
        own=self._own_limits(SAMPLE_MAX_AGE_S,release=True)
        # Since a restart it may be another inverter at the same address.
        if self.inherited: self._single()
        failure=None
        for limit in SETTINGS:
            # Not skipped because the device shows it already: it may show old values.
            if self.sent.get(limit)==own[limit]: continue
            self.repeats=0
            try: self._write(limit,own[limit])
            except OSError as error: failure=failure or error
        if failure is not None: raise failure


PLUGINS=(KacoModbus,)
