"""SOFAR HYD hybrid inverters (HYD 5...20K-3PH, HYD 3...6K-EP) over Modbus TCP, also sold as Azzurro by ZCS.

Registers, units and signs follow SOFAR's "Modbus Protocol - General" (23.11.2020). What it leaves open comes from
projects under free licences: the masks, the rated power and the rule that settings which belong together are only
taken as one block from https://github.com/darkrain-nl/sofar-modbus (Apache 2.0, the library of Home Assistant's own
integration); the use of the passive mode from evcc (MIT), https://github.com/mimikm/HA-Sofar-Modbus (MIT) and
https://github.com/wills106/homeassistant-solax-modbus (Apache 2.0). ZCS publishes the same registers as "Hybrid
Triphase ModBus-RTU" (V1.00); what its devices do differently comes from reports of their owners.

Control (off by default) uses the passive mode: the inverter itself regulates the grid to 0 W and keeps the battery
power within the window it is given. Without a limit it stays in self-consumption and nothing is written. The settings
it had before are remembered across a restart and written back by the release. When nothing talks to the inverter any
more, it returns to self-consumption on its own after ``TIMEOUT_S``. SOFAR counts any communication for that, so
reading may be enough to keep a command in effect.

The passive mode is switched on in one place only (``_enter``): with its timeout, and never while the window that
would then be in effect forces a power. A charge from the grid also needs the device to show the timeout.

Data loggers may show a setting late, so at first what the inverter acknowledged counts. A setting it still shows
otherwise after ``SETTLE_S`` is sent again. A release is complete only when the device shows its former settings, and
after every earlier change had time to be shown.
"""
from dataclasses import replace
from math import floor
import re
from time import monotonic, sleep
from typing import NamedTuple
from zlib import crc32

from ._transport.falling import Falling
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement,
    PluginField, PluginInfo, PowerSupplyReading, WriteDurability, house_consumption, parameters, plugin_operation,
)

# Measurements. Every block of 64 registers starts with a mask of four: bit n says whether base + n exists.
STATE, SERIAL, SERIAL_COUNT = 0x0404, 0x0445, 7
AC_POWER, GRID_POWER, FLOW_COUNT = 0x0485, 0x0488, 4
PV_BLOCK, PV_FIRST, PV_SIZE, PV_POWER, PV_INPUTS = 0x0580, 0x0584, 3, 2, 16
BATTERY_BLOCK, BATTERY_FIRST, BATTERY_SIZE, BATTERY_INPUTS = 0x0600, 0x0604, 7, 6
# Within the registers of one battery input.
VOLTAGE, POWER, LEVEL = 0, 2, 4
RATING_BLOCK, RATED_POWER = 0x06C0, 0x06ED
# Size of the battery in Ah and its nominal voltage in 0.1 V, as set by the installer.
CAPACITY = 0x104F
# Settings: energy storage mode; timeout of the passive mode and what follows it; grid power and the least and
# greatest battery power as numbers of 32 bits, taken only as one block of six registers.
MODE, TIMEOUT, WINDOW = 0x1110, 0x1184, 0x1187
SELF_USE, PASSIVE = 0, 3
SETTINGS = {MODE:'operating_mode',TIMEOUT:'remote_timeout',WINDOW:'battery_power_window'}
SIZES = {MODE:1,TIMEOUT:2,WINDOW:6}
# Names of the values remembered for the release, in the order of the registers. Besides them: which device they are
# from, whether another control was found to drive it, and the timeout as the device shows that of this plugin.
FORMER_TIMEOUT, FORMER_WINDOW = ('timeout_s','timeout_action'), ('grid_power','least_power','greatest_power')
DEVICE, FOREIGN, SHOWN = 'device', 'another_control', 'shown_timeout_s'

# Serial numbers of SOFAR start with S, those of the same devices sold as Azzurro by ZCS with Z.
SERIAL_NUMBER = re.compile(rb'[SZ][A-Z][0-9]')
MASK_ITSELF, EVERYTHING = 0xF, 0xFFFFFFFFFFFFFFFF
# What a data logger answers when it is busy, and the timeout of a device on which none was ever set.
NO_FIGURE = 0xFFFF
EMPTY = {0},{NO_FIGURE}
# Running states with the grid and without it. While it waits or charges the battery on its own, the inverter does not
# supply the house alone, as that is a state of its own: the last report stays in force. A check before it connects, a
# fault, an update or a state not in the document may hide that the grid has gone.
SUPPLY = {2:'grid',3:'backup'}
WAITING, SELF_CHARGING = 0, 7
FAULTS = 4, 5
# Control takes no older report about the grid.
SUPPLY_MAX_AGE_S = 120
# No inverter of this series is anywhere near; a greater number is no power.
MOST_W = 100000

# Longer than two of the slowest control cycles (120 s), so that one missed cycle does not end a command. No round
# number: it tells a passive mode of this plugin from that of another control.
TIMEOUT_S, PREVIOUS_MODE = 310, 1
OWN_TIMEOUT = [TIMEOUT_S,PREVIOUS_MODE]
ROUNDING_S = 30
# A data logger may show a setting some minutes later than the inverter has it: only after this time is it taken for
# lost. A release waits a moment for it.
SETTLE_S = 360
CONFIRM_S, CONFIRM_STEP_S = 3, .5
# A command the device did not keep is sent again, but only this often within an hour: its settings may be in EEPROM.
LOST_S = 3600
ATTEMPTS = 3
# A wider window the device refused is asked for again with the next command, and after each further refusal this much
# later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# Changes of the window below STEP_W are not worth a write. In a group of storages the limits follow every cloud, so a
# change below MINOR_W waits until the last one is MINOR_S old. Allowing and blocking a direction never waits.
STEP_W, MINOR_W, MINOR_S = 100, 1000, 300
# In such a group what every storage leaves out adds up: while the grid gives this much, more discharging never waits.
IMPORT_W = 50
# Exception of a device that failed to do what was asked.
DEVICE_FAILURE = 4
# How fast the inverter follows is not documented. Beyond the window for this long, a command has no effect.
EFFECT_S = 150
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up and tried again after a pause; after ATTEMPTS failures in a row only
# every LATE_S. An empty battery in standby may take none for hours.
START_S = 180
RETRY_S, LATE_S = 900, 6*3600
IDLE_W = 100
FULL_SOC = 95


def signed(word):
    return word-65536 if word>32767 else word


def power(value):
    """A power in W from a register in 10 W; None when it holds none."""
    return value*10 if abs(value*10)<=MOST_W else None


def total(powers):
    """The sum of several powers; None when one of them is not known."""
    return None if None in powers else sum(powers)


def split(watts):
    """A signed number of 32 bits as two registers, high word first."""
    return [watts>>16 & 0xFFFF,watts & 0xFFFF]


def joined(high,low):
    value=high<<16 | low
    return value-(1<<32) if value>>31 else value


def within(window,wish):
    """A wished window, no wider than another one."""
    return max(window[0],wish[0]),min(window[1],wish[1])


def numbers(words):
    """Grid power, least and greatest battery power from the registers of the window."""
    return tuple(joined(*words[offset:offset+2]) for offset in (0,2,4))


def forced(words):
    """Whether a window makes the battery or the grid take or give power, whatever the house needs."""
    grid,least,greatest=numbers(words)
    return abs(grid)>STEP_W or least>0 or greatest<0


def made_of(shown,window):
    """Whether a device may show this for a window it carries out: rounded, or cut to what its battery can do."""
    return all(min(0,watts)-STEP_W<=value<=max(0,watts)+STEP_W
               for value,watts in zip(numbers(shown),numbers(window)))


class Battery(NamedTuple):
    """One battery input; charging is positive, None is not known."""
    voltage: int
    watts: float | None
    level: int | None


class SofarConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        # The last running state, what the device last said about the grid and a fingerprint of its serial number.
        self.state=self.supply=self.rated_w=self.device=None
        self.pv_inputs=self.batteries=()
        self.battery_mask=0
        # When measurements were read last, by the clock of control, and the device they are from.
        self.now=self.read_from=None
        # The import from the grid measured last, by the own meter.
        self.imported=None

    def _request(self,stage,address,count,action,sends=False):
        """A device that fails to answer a reading has not refused anything: control pauses instead of ending."""
        try: return super()._request(stage,address,count,action,sends)
        except ModbusError as error:
            if sends or error.exception_code!=DEVICE_FAILURE: raise
            failure=ModbusReadError(str(error),exception_code=DEVICE_FAILURE,reason='not_acknowledged')
            failure._plugin_failure_context=error._plugin_failure_context
            raise failure from error

    def holdings(self,address,count,stage):
        """A busy data logger answers with 0 or 65535 throughout now and then: that is asked for twice."""
        words=super().holdings(address,count,stage)
        return super().holdings(address,count,stage) if set(words) in EMPTY else words

    def certain(self,address,count,stage):
        """Registers that may be 0 or 65535 throughout: this counts only after the device gave its serial number."""
        words=super().holdings(address,count,stage)
        if set(words) not in EMPTY: return words
        self.serial()
        return super().holdings(address,count,stage)

    def measured(self,address,count,stage):
        """Measurements; 65535 throughout holds none."""
        words=self.certain(address,count,stage)
        if set(words)=={NO_FIGURE}: self.unread(stage,address,count)
        return words

    def filled(self,address,count):
        """Registers no hybrid inverter leaves empty: without content they say nothing about the device."""
        words=self.holdings(address,count,'identity')
        if set(words) in EMPTY: self.unread('identity',address,count)
        return words

    def serial(self):
        return b''.join(word.to_bytes(2,'big') for word in self.filled(SERIAL,SERIAL_COUNT))

    def mask(self,block,read=None):
        """Which registers of a block exist; None when the device does not say."""
        value=0
        for word in read or self.holdings(block,4,'identity'): value=value<<16 | word
        return value if value & MASK_ITSELF==MASK_ITSELF and value!=EVERYTHING else None

    def identify(self):
        self.state=self.rated_w=None
        serial=self.serial()
        self.device=crc32(serial)
        mask=self.mask(BATTERY_BLOCK,self.filled(BATTERY_BLOCK,4)) if SERIAL_NUMBER.match(serial) else None
        self.battery_mask=mask or 0
        self.batteries=self._inputs(mask,BATTERY_FIRST-BATTERY_BLOCK,BATTERY_SIZE,BATTERY_INPUTS)
        if not self.batteries:
            self.fail('identity',SERIAL,'Expected a SOFAR hybrid inverter','device_identity',SERIAL_COUNT)
        self.pv_inputs=None

    def confirm(self):
        """Before anything is written: which device answers right now, and what it does.

        ``identity`` alone may be some minutes old, and the state is not known after the device had to be recognized
        again."""
        self.identity()
        if crc32(self.serial())!=self.device:
            self.identified=None
            self.identity()
        self._ask_state()

    def _ask_state(self):
        """The running state. All that depends on it is noted here, whoever asks."""
        self.state=self.certain(STATE,1,'state')[0]
        told,now=SUPPLY.get(self.state),self.now
        if told: self.supply=PowerSupplyReading(told,now)
        elif self.state==NO_FIGURE: self.supply=PowerSupplyReading('unknown',None)
        # Any other report keeps its time: backup power until a new one, and the grid where the state may hide its loss.
        # Once that is too old, only a state that says so tells of the grid again.
        elif self.state in (WAITING,SELF_CHARGING) and self.supply is not None and self.supply.mode=='grid':
            sample=self.supply.sample
            if sample is not None and (now-sample).total_seconds()<SUPPLY_MAX_AGE_S:
                self.supply=replace(self.supply,sample=now)

    def on_backup(self):
        """Whether the inverter supplies the house without the grid, as far as it has said so."""
        return self.supply is not None and self.supply.mode=='backup'

    def solar_inputs(self):
        """The PV inputs of the device; None while it does not say."""
        if self.pv_inputs is None:
            mask=self.mask(PV_BLOCK)
            if mask is not None: self.pv_inputs=self._inputs(mask,PV_FIRST-PV_BLOCK+PV_POWER,PV_SIZE,PV_INPUTS)
        return self.pv_inputs

    def rated(self):
        """The rated power in W; None while the device does not say."""
        if self.rated_w is None and (self.mask(RATING_BLOCK) or 0)>>RATED_POWER-RATING_BLOCK & 1:
            rated=self.holdings(RATED_POWER,1,'identity')[0]
            # In 0.1 kW; 0 is no figure.
            if 0<rated<=1000: self.rated_w=rated*100
        return self.rated_w

    @staticmethod
    def _inputs(mask,first,size,most):
        """The numbers of the inputs whose registers exist."""
        return tuple(number for number in range(most) if (mask or 0)>>first+number*size & 1)

    def inputs_of(self,numbers,first,size,stage):
        """The registers of each given input, read as one block."""
        if not numbers: return []
        data=self.measured(first,(numbers[-1]+1)*size,stage)
        return [data[number*size:(number+1)*size] for number in numbers]

    def storage(self):
        """The connected batteries; without a battery the voltage of an input is 0. Every register may be missing."""
        rows=self.inputs_of(self.batteries,BATTERY_FIRST,BATTERY_SIZE,'battery')
        result=[]
        for number,row in zip(self.batteries,rows):
            exists=self.battery_mask>>BATTERY_FIRST-BATTERY_BLOCK+number*BATTERY_SIZE
            watts=power(signed(row[POWER])) if exists>>POWER & 1 else None
            level=row[LEVEL] if exists>>LEVEL & 1 and row[LEVEL]<=100 else None
            if row[VOLTAGE]: result.append(Battery(row[VOLTAGE],watts,level))
        return result

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.now=now
        self.identity()
        self._ask_state()
        batteries=self.storage()
        # Several batteries: the mean of their levels, as the document has no common one.
        soc=total([battery.level for battery in batteries]) if batteries else None
        if soc is not None: soc=round(soc/len(batteries),1)
        watts=total([battery.watts for battery in batteries]) if batteries else None
        inputs=self.solar_inputs()
        solar=None if inputs is None else total([
            power(row[PV_POWER]) for row in self.inputs_of(inputs,PV_FIRST,PV_SIZE,'solar')])
        flow=self.measured(AC_POWER,FLOW_COUNT,'power_flow')
        # The document contradicts itself about the sign of the AC power, so only its amount is used.
        ac=power(abs(signed(flow[0])))
        self.imported=power(-signed(flow[GRID_POWER-AC_POWER]))
        # Without PV or without the power of a battery its direction is not known.
        if solar is None or batteries and watts is None: ac=None
        elif ac is not None and solar<(watts or 0): ac=-ac
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=self.imported
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if house is None: self.problem('house_total',AC_POWER,FLOW_COUNT,
                                           reason='not_reported' if None in (ac,grid) else 'out_of_range')
            if grid is None: self.problem('grid',GRID_POWER)
        if solar is None: self.problem('solar',PV_BLOCK,4,45)
        if ac is None: self.problem('inverter_ac',AC_POWER)
        if soc is None: self.problem('battery_soc',BATTERY_FIRST+LEVEL)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,BATTERY_FIRST+POWER)
        self.read_from=self.device
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def setting(self,address):
        """A block of settings as the device shows it."""
        words=self.certain(address,SIZES[address],SETTINGS[address])
        # Nobody knows then whether something drives the battery, or what would start with the passive mode.
        if address==MODE and words==[NO_FIGURE] or address==WINDOW and NO_FIGURE in words[1::2]:
            self.unread(SETTINGS[address],address,SIZES[address])
        # Never set is the same as off.
        return [0 if word==NO_FIGURE else word for word in words] if address==TIMEOUT else words

    def send_setting(self,address,words):
        """Write a block of settings; the device acknowledges it, but may show it late."""
        self._request(SETTINGS[address],address,len(words),lambda: self.client.send(address,words),True)


class SofarModbus(BatteryDriver):
    info=PluginInfo('sofar_modbus','SOFAR HYD hybrid inverter / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # SOFAR does not say which settings are stored permanently nor how often they may be written.
    write_durability=WriteDurability()

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=SofarConnection(values)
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
        # Whether the commands share the need of a group of storages.
        self.shared=False
        # How often a release has written something again; whether nothing is left to be released.
        self.returns=0
        self.released=False
        # The last battery power and level, and when they were looked at; attempts to charge without effect.
        self.seen=(None,None)
        self.watched_at=None
        self.failures=0
        self.retry_at=None
        self._begin()

    def _begin(self):
        """Nothing is known yet about what the device was sent."""
        self.started_at=monotonic()
        # Settings the device has acknowledged: register -> (words, when). When it did not keep them.
        self.sent={}
        self.lost=[]
        self.repeated_at=None
        # Changes the device has not shown yet: register -> [(when, words)]. Those of the mode from before the start are
        # not known (None).
        self.steps={MODE:[(self.started_at,None)],TIMEOUT:[]}
        # Whether the device may carry out a passive mode of this plugin: from before it is sent until its end is shown.
        self.begun=False
        # Windows sent: when, the registers, and how the device shows them. A late display goes on showing them. The one
        # found before the first command was not sent: it has no registers here.
        self.windows=[]
        # Whether the last window acknowledged in the passive mode, where every firmware takes it, forces no power.
        self.calm=False
        # The widest window the device has taken; how often it refused a wider one since, and when to ask again.
        self.taken,self.refused,self.ask_at=None,0,0
        # When the device refused to take a former setting back.
        self.declined={}
        # Since when the battery power does not follow the window.
        self.deviation,self.falling=None,Falling()

    def _written_register(self,address,words):
        value=words[0]
        if address==WINDOW:
            _,least,greatest=numbers(words)
            value=f'{least} … {greatest} W'
        self.written(SETTINGS.get(address,f'register_{address}'),value)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    def close(self):
        self.client.close()

    def _read(self,states,now):
        try: soc,watts,measurements=self.connection.read(now)
        except OSError as error: return supply_alone(self,error,self.connection.supply,now)
        self.seen=(watts,soc)
        self._watch()
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              self.connection.supply)

    def nameplate(self):
        """Size of the battery, rated power of the inverter and whether it measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            rated=connection.rated()
            amp_hours,nominal=connection.holdings(CAPACITY,2,'nameplate')
            batteries=connection.storage()
            # In 0.1 V, at ZCS in 0.01 V: the one near the voltage of the battery.
            volts=next((nominal/scale for scale in (10,100) for battery in batteries
                        if .6<nominal*10/scale/battery.voltage<1.6),0)
            # The settings are those of one battery; for several the sum is not known.
            size=round(amp_hours*volts) if len(batteries)==1 else 0
            # Exactly 0 W, or just its own output, may also be an inverter without a meter: that is not claimed.
            flow=connection.holdings(AC_POWER,FLOW_COUNT,'grid')
            own,grid=(power(abs(signed(word))) for word in (flow[0],flow[GRID_POWER-AC_POWER]))
            # Without either of them there would be no consumption of the house.
            metered=flow[GRID_POWER-AC_POWER]!=NO_FIGURE and grid and own is not None and grid!=own
            return BatteryNameplate(size or None,rated,rated,hybrid=True,grid_meter=metered or None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        rated=self.connection.rated()
        return None if rated is None else (rated,rated)

    def _acknowledged(self,address):
        """The setting as the device last acknowledged it; None when that is not known."""
        return self.sent.get(address,(None,))[0]

    def _in_force(self):
        """Least and greatest battery power of the window in effect; None in self-consumption."""
        window=self._acknowledged(WINDOW)
        return numbers(window)[1:] if window and self._acknowledged(MODE)==[PASSIVE] else None

    def _set(self,address,words):
        """Write a setting, unless the device acknowledged just that before."""
        before,passive=self.sent.pop(address,None),self._acknowledged(MODE)==[PASSIVE]
        if before is None or before[0]!=words:
            # Without an answer it is not known which one is in effect.
            changes,change=(self.windows,[monotonic(),words,None]) if address==WINDOW else (
                self.steps[address],(monotonic(),words))
            changes.append(change)
            try: self.connection.send_setting(address,words)
            except ModbusError as error:
                if refused(error):
                    # The former setting stays.
                    changes.remove(change)
                    if before is not None: self.sent[address]=before
                raise
            before=(words,monotonic())
            if address==WINDOW and passive: self.calm=not forced(words)
        self.sent[address]=before

    def _shown(self,address):
        """The mode or the timeout as the device shows it; notes which of the changes it has shown by now."""
        shown,steps,now=self.connection.setting(address),self.steps[address],monotonic()
        while steps and now-steps[0][0]>=SETTLE_S: del steps[0]
        # One at a time and in their order: what is shown may be from an earlier change to the same value.
        if steps and (shown==steps[0][1] or address==TIMEOUT and steps[0][1]==OWN_TIMEOUT and self._own_timeout(shown)):
            del steps[0]
        if address==MODE and shown==[SELF_USE] and not steps: self.begun=False
        if (address==TIMEOUT and self._acknowledged(TIMEOUT)==OWN_TIMEOUT and self._nearly(shown)
                and SHOWN not in self.held_settings):
            # From now on, also after a restart, this tells it from the timeout of another control.
            self._keep({**self.held_settings,SHOWN:shown[0]})
        return shown

    def _expire(self):
        """After an outage this long the passive mode has ended: the next command is sent in full again."""
        now=monotonic()
        if self.watched_at is not None and now-self.watched_at>=TIMEOUT_S:
            self.deviation=None
            if self._acknowledged(MODE)==[PASSIVE]: self.sent.clear()
        self.watched_at=now
        return now

    def _watch(self):
        """Note since when the battery power does not follow the window."""
        (watts,soc),kind,now,window=self.seen,None,self._expire(),self._in_force()
        # A single reading without a battery power neither proves nor refutes anything.
        if watts is None and window is not None: return
        if window is not None and self.connection.state!=SELF_CHARGING:
            least,greatest=window
            if least>0:
                if watts>=min(IDLE_W,least/2): self.failures=0
                # A nearly full battery takes little power; that is no failure. Discharging is one at any level.
                elif watts<-EFFECT_MARGIN_W or soc is None or soc<FULL_SOC: kind='idle'
            elif watts<least-EFFECT_MARGIN_W: kind='excess'
            if watts>greatest+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind:
            self.deviation=(kind,now)
            self.falling.start(watts)
        # Some inverters take minutes to come down.
        elif kind=='excess' and self.falling.goes_on(watts): self.deviation=(kind,now)

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the window for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _may_repeat(self):
        """Whether a setting the device did not keep may be sent once more."""
        now=monotonic()
        self.lost=[moment for moment in self.lost if now-moment<LOST_S]
        if len(self.lost)>=ATTEMPTS-1: return False
        self.lost.append(now)
        return True

    def _due(self,address):
        """Whether the device had time to show the setting."""
        return monotonic()-self.sent[address][1]>=SETTLE_S

    def _differs(self,address):
        """Whether the device shows the setting otherwise than acknowledged."""
        shown=self.connection.setting(WINDOW) if address==WINDOW else self._shown(address)
        return shown!=self._acknowledged(address)

    def _overdue(self,address):
        """Whether the device still shows what a setting it acknowledged replaced ``SETTLE_S`` ago, however often the
        setting has changed since."""
        if address==MODE: return self._due(address) and self._differs(address)
        if address==TIMEOUT: return self._due(address) and not self._own_timeout(self._shown(address))
        shown,wanted=self.connection.setting(address),self._acknowledged(address)
        if shown==wanted: return False
        replaced=None
        for when,window,made in reversed(self.windows):
            if window is not None and shown==made!=window and made_of(shown,wanted): return False
            if shown in (window,made):
                replaced=when if replaced is None else replaced
                break
            replaced=when
        # What was sent again gets its time, but only ATTEMPTS-1 times within LOST_S.
        return monotonic()-(replaced if self.repeated_at is None else max(replaced,self.repeated_at))>=SETTLE_S

    def _check_kept(self):
        """Send everything again when the device did not keep a command; give up when that happens repeatedly."""
        passive=self._acknowledged(MODE)==[PASSIVE]
        # Outside of the passive mode the other settings have no effect.
        if not any(self._overdue(address) for address in self.sent if passive or address==MODE): return
        if not self._may_repeat():
            self.connection.fail('operating_mode',MODE,'The device does not keep the command','readback_mismatch')
        self._send_again()

    def _send_again(self):
        """The next command is sent in full."""
        self.sent.clear()
        self.repeated_at=monotonic()

    def _driven(self,mode):
        """Who drives the battery: None for the inverter itself or this plugin, otherwise why it must be left alone.

        Commands and the release ask here, so that both treat the same things as their own."""
        if mode==SELF_USE: return None
        if mode!=PASSIVE: return 'storage_mode'
        timeout=self._shown(TIMEOUT)
        # None or the former one: the device did not take or keep that of this plugin.
        if self._own_timeout(timeout) or bool(self.limits_held) and self._without_own(timeout):
            if self._own_window(): return None
        # Something else may also have changed the timeout of a passive mode of this plugin.
        elif self._sent_window(): return None
        # Without the settings from before, this may be the former timeout.
        elif self.limits_held and self._held(FORMER_TIMEOUT) is None: return 'storage_mode'
        return 'forcible_foreign'

    def _refuse(self,reason):
        """Leave the battery alone and say why; another control stays known until the release is complete."""
        foreign=reason=='forcible_foreign'
        if foreign and self.limits_held: self._keep({**self.held_settings,FOREIGN:1})
        self.connection.fail('operating_mode',MODE,'The battery is driven by another control' if foreign else
                             'The inverter is not in self-consumption',reason)

    def _operating_mode(self):
        """The mode of the device; refuses to command a battery that something else drives."""
        mode=self._shown(MODE)[0]
        reason=self._driven(mode)
        if reason is not None: self._refuse(reason)
        if FOREIGN in self.held_settings:
            self._keep({key:value for key,value in self.held_settings.items() if key!=FOREIGN})
        return mode

    def _keep(self,settings):
        if settings!=dict(self.held_settings): self.hold_limits(True,settings)

    def _same_device(self):
        """Whether the remembered settings are those of the device that answers at this address today."""
        return self.held_settings.get(DEVICE,self.connection.device)==self.connection.device

    def _held(self,names):
        """Remembered settings; None unless all of them are there and usable."""
        values=[self.held_settings.get(name) for name in names]
        least,most=(0,NO_FIGURE) if names==FORMER_TIMEOUT else (-1<<31,1<<31)
        return values if all(value is not None and least<=value<most for value in values) else None

    def _former_timeout(self):
        """The one from before the first command; SOFAR's default is none."""
        return self._held(FORMER_TIMEOUT) or [0,0]

    def _former_window(self):
        """The registers of the one from before the first command; None when that is not known."""
        window=self._held(FORMER_WINDOW)
        return window and [word for watts in window for word in split(watts)]

    @staticmethod
    def _nearly(timeout):
        """The timeout of this plugin, also as a device rounds it."""
        return timeout[1]==PREVIOUS_MODE and abs(timeout[0]-TIMEOUT_S)<=ROUNDING_S

    def _own_timeout(self,shown):
        """Whether this is the timeout of this plugin, also as the device rounds it. Before that is known: any near it,
        but only while something is held at this device."""
        rounded=self.held_settings.get(SHOWN)
        return shown==OWN_TIMEOUT or (shown==[rounded,PREVIOUS_MODE] if rounded is not None
                                      else bool(self.limits_held) and self._nearly(shown))

    def _without_own(self,timeout):
        """Whether this is none, whatever would follow it, or the one from before the first command."""
        return not timeout[0] or timeout==self._former_timeout()

    def _own_window(self):
        """Whether the window of a passive mode may be one of this plugin."""
        now,shown=monotonic(),self.connection.setting(WINDOW)
        while len(self.windows)>1 and now-self.windows[1][0]>=LOST_S: del self.windows[0]
        # The device may also have gone back to its former one or to its default.
        others=[[0]*SIZES[WINDOW],self._former_window()]
        self._note_window(shown)
        sent=[own for item in self.windows for own in item[1:]]
        # Where another control was found, only the last window of this plugin proves that it has gone.
        if FOREIGN in self.held_settings: return shown in sent[-2:]
        # From before a restart: not known, but this plugin never asks for a power at the grid.
        return shown in others+sent or shown[:2]==[0,0] and (not self.windows or now-self.started_at<SETTLE_S)

    def _sent_window(self):
        """Whether the passive mode has a window this plugin has sent, and that the device may still have."""
        shown,replaced=self.connection.setting(WINDOW),monotonic()
        self._note_window(shown)
        if not self.begun or FOREIGN in self.held_settings: return False
        for when,window,made in reversed(self.windows):
            if window is not None and shown in (window,made): return monotonic()-replaced<SETTLE_S
            replaced=when
        return False

    def _note_window(self,shown):
        """Keep how the device shows a window: a device may round or cut it, and show that late."""
        known=[item for item in self.windows if shown in item[1:]]
        for item in known: item[2]=shown
        if known: return
        for item in reversed(self.windows):
            # Once a window has been shown, no earlier one follows.
            if item[2] is not None: return
            if made_of(shown,item[1]):
                item[2]=shown
                return

    def _remember(self,mode,entering=False):
        """Keep the settings of the device before the first write, for the release. Before the passive mode the device
        has to say in any case which window it has."""
        self.returns=0
        connection,known=self.connection,self.limits_held and bool(self.windows)
        if known and not entering: return
        words=connection.setting(WINDOW)
        if known: return
        # A late display goes on showing it.
        self.windows.append([monotonic(),None,words])
        if self.limits_held: return
        own={DEVICE:connection.device}
        self.released=False
        # The last release is complete, or there was none: no earlier change of the mode is still to be shown.
        if self.limits_held is False: self.steps[MODE].clear()
        # Unknown whether limits were held, or an own passive mode is left from another address of the device: these
        # settings may be ours, so they are not taken for the user's own.
        if self.limits_held is False and mode==SELF_USE:
            window,timeout=numbers(words),connection.setting(TIMEOUT)
            # With the timeout of this plugin, e.g. as the device has a new address since, neither is the user's.
            left=timeout==OWN_TIMEOUT
            # One that forces a power is not written back: some firmware would start with it the next time.
            if not left and not forced(words): own.update(zip(FORMER_WINDOW,window))
            own.update(zip(FORMER_TIMEOUT,[0,0] if left else timeout))
        self.hold_limits(True,own)

    def _switch(self,mode,shown):
        """Change the mode; ``shown`` is what the device showed before."""
        if self._acknowledged(MODE)==[mode]: return
        earlier=any(words is not None for _,words in self.steps[MODE])
        if mode==PASSIVE: self.begun=True
        self._set(MODE,[mode])
        # A display that follows at once is not late, unless it may be about an earlier change.
        if not earlier and shown!=mode and self.connection.setting(MODE)==[mode]: self.steps[MODE].clear()

    def _guard(self,entering):
        """Give the passive mode its timeout; returns whether the device shows it."""
        shown,deadline=self._shown(TIMEOUT),0
        # Shown before, or for long enough not shown: the device has lost it. In the passive mode it is not sent over
        # and over.
        if not self.steps[TIMEOUT] and not self._own_timeout(shown) and TIMEOUT in self.sent and (
                entering or self._may_repeat()): del self.sent[TIMEOUT]
        if self._acknowledged(TIMEOUT)!=OWN_TIMEOUT:
            deadline=monotonic()+CONFIRM_S
            self._set(TIMEOUT,OWN_TIMEOUT)
            shown=self._shown(TIMEOUT)
        while not self._own_timeout(shown) or self.steps[TIMEOUT]:
            if monotonic()>=deadline: return False
            sleep(CONFIRM_STEP_S)
            shown=self._shown(TIMEOUT)
        return True

    def _enter(self,mode,refusal=None):
        """Switch the passive mode on, as soon as the window that is then in effect forces no power but the one wanted.

        Some firmware refuses a window outside of the passive mode (``refusal``), and some ignores it there. Both would
        start with the one from before. ``mode`` is what the device shows: in the passive mode it took the window."""
        wanted,deadline=self._acknowledged(WINDOW),monotonic()+CONFIRM_S
        while mode!=PASSIVE or refusal is not None:
            shown=self.connection.setting(WINDOW)
            if not forced(shown) or wanted is not None and made_of(shown,wanted): break
            # Shown late: it was replaced in the passive mode, where every firmware takes it.
            if self.calm and any(shown in item[1:] for item in self.windows): break
            if refusal is not None: raise refusal
            if monotonic()>=deadline:
                self.connection.fail(SETTINGS[WINDOW],WINDOW,'The device still shows a window that forces a power',
                                     'readback_mismatch',SIZES[WINDOW],ModbusReadError)
            sleep(CONFIRM_STEP_S)
        self._switch(PASSIVE,SELF_USE)

    def _leave(self,mode):
        """End the passive mode; ``mode`` is what the device shows."""
        if self._acknowledged(MODE)==[SELF_USE]: return
        window=self._acknowledged(WINDOW)
        try:
            if window is None and mode==PASSIVE: window=self.connection.setting(WINDOW)
            calm=window is None or not forced(window)
        # Only the release comes here without the device saying which one it has.
        except ModbusReadError: calm=False
        if not calm:
            # Outside of the passive mode some firmware would keep it, and start with it the next time.
            try: self._set(WINDOW,[0]*SIZES[WINDOW])
            # Ending the passive mode matters more.
            except OSError: pass
        self._switch(SELF_USE,mode)

    def _self_use(self,mode):
        """No limit: the inverter regulates on its own. The other settings have no effect then and stay for now."""
        if self.limits_held or mode==PASSIVE:
            self._remember(mode)
            self._leave(mode)
        self._watch()

    def _keep_within(self,mode,least,greatest):
        """Let the inverter keep the battery power within a window (W, charging positive)."""
        present,wish=self._in_force(),(least,greatest)
        # After a refusal more is only asked for while the battery needs it, and not every time.
        if self.refused and least<=0 and (monotonic()<self.ask_at or not self._held_back(present,wish)):
            wish=within(self.taken,wish)
        if present is None: self._remember(mode,entering=True)
        # Without its timeout a charge would go on for as long as nobody ends it, also one that runs already. Control
        # holds the charge meanwhile.
        if least>0 and not self._guard(present is None):
            raise GridChargeUnavailable('The device does not show the timeout that ends a charge')
        if present is not None:
            # What decides about the import never waits: a charge from the grid, and more discharging while the battery
            # gives all it may. Control counts on it as soon as the command returns.
            more=wish[0]<present[0] and self._at_limit(present)
            waits=least<=0>=present[0] and monotonic()-self.sent[WINDOW][1]<MINOR_S and not more
            step=MINOR_W if waits else 10 if more and self.shared and (
                self.connection.imported or 0)>=IMPORT_W else STEP_W
            # The import limit may be what asks for a smaller charge.
            if not 0<least<present[0] and all(old==new or old and new and abs(new-old)<step
                                              for old,new in zip(present,wish)): return self._watch()
        if least<=0: self._guard(present is None)
        try: self._offer(wish,present)
        except ModbusError as error:
            if not refused(error) or present is not None: raise
            # Some firmware takes the window only in the passive mode.
            self._enter(mode,error)
            try: self._offer(wish,None)
            except (OSError,ValueError):
                self._leave(mode)
                raise
        if present is None:
            self._enter(mode)
            shown,window=self.connection.setting(WINDOW),self._acknowledged(WINDOW)
            if shown==window: self._note_window(shown)
            else:
                # Ignored outside of the passive mode, or only shown late.
                del self.sent[WINDOW]
                self._set(WINDOW,window)
        self._watch()

    def _at_limit(self,present):
        """Whether the battery discharges as much as the window in effect allows, as far as that is known."""
        return self.seen[0] is None or self.seen[0]<=present[0]+IDLE_W

    def _held_back(self,present,wish):
        """Whether the window in effect keeps the battery from what the wider one would allow."""
        watts=self.seen[0]
        if watts is None or present is None or present[0]>0: return True
        return (wish[0]<self.taken[0] and self._at_limit(present)
                or wish[1]>self.taken[1] and watts>=present[1]-IDLE_W)

    def _offer(self,wish,present):
        """Write a window. If the device refuses it: the widest one it took before, or at least a tighter one."""
        charging,failure=wish[0]>0,None
        known=[] if charging else [within(window,wish) for window in (self.taken,present)
                                   if window is not None and window[0]<=0]
        # A full battery takes nothing, an empty or cold one gives nothing: the device may refuse all that allows it.
        # Outside of the passive mode a refusal may be about every window.
        if not charging and self._acknowledged(MODE)==[PASSIVE]: known+=[(wish[0],0),(0,wish[1]),(0,0)]
        for window in dict.fromkeys((wish,*known)):
            try: self._set(WINDOW,[0,0,*split(window[0]),*split(window[1])])
            except ModbusError as error:
                if not refused(error): raise
                failure=error
            else: break
        else: raise failure
        self.connection.diagnostics['failure']=None
        if charging: return
        less=None if self.taken is None else within(self.taken,wish)
        if failure is not None:
            self.ask_at=monotonic()+min(REFUSED_MOST_S,REFUSED_STEP_S*self.refused)
            self.refused+=1
            if window!=less: self.taken=window
        elif less!=wish:
            self.refused=0
            self.taken=wish if less is None else (min(wish[0],self.taken[0]),max(wish[1],self.taken[1]))

    def _charge(self,mode,watts):
        """Charge the battery with ``watts``, from the grid as far as PV does not suffice."""
        message='The battery does not follow the charging command'
        if not self._deviates('idle',START_S):
            try: return self._keep_within(mode,watts,watts)
            except ModbusError as error:
                if not refused(error): raise
                message='The device refuses the charging command'
        # Control holds the charge instead until the next attempt. That a battery does not take little power says
        # nothing about more.
        if watts>EFFECT_MARGIN_W: self.failures+=1
        self.retry_at=monotonic()+(LATE_S if self.failures>=ATTEMPTS else RETRY_S)
        raise GridChargeUnavailable(message)

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging,self.shared=command.mode=='grid_charge',command.net_demand_w is not None
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.confirm()
        if connection.state==NO_FIGURE: connection.unread('state',STATE)
        if connection.state in FAULTS:
            connection.fail('state',STATE,'The inverter reports a fault','storage_fault')
        if not self._same_device():
            # Another inverter took this address: nothing that was sent or remembered is about it.
            self._begin()
            self.hold_limits(False)
        # The command follows from the measurements: those of another inverter do not count.
        if connection.read_from not in (None,connection.device): connection.unread('identity',SERIAL,SERIAL_COUNT)
        self._expire()
        mode,rated=self._operating_mode(),connection.rated()
        # Without the grid the inverter alone supplies the house; control pauses with the next reading.
        if connection.on_backup(): return self._self_use(mode)
        self._check_kept()
        # In steps of 10 W, the resolution of the measurements.
        charge,discharge=(floor(min(watts,rated or watts)/10)*10 for watts in (command.charge_w,command.discharge_w))
        if charging and charge>=STEP_W: self._charge(mode,charge)
        elif command.mode=='limits' and charge==discharge==rated: self._self_use(mode)
        else: self._keep_within(mode,-discharge if command.mode=='limits' else 0,charge)
        if self._deviates('excess',EFFECT_S):
            if not self._may_repeat():
                connection.fail('battery_power_window',BATTERY_FIRST+POWER,'The battery power stays beyond the limits',
                                'readback_mismatch')
            # The device may have acknowledged something without doing it.
            self._send_again()

    @plugin_operation('release')
    def _release(self,states):
        """Back to the settings the device had before; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.released: return
        connection=self.connection
        connection.confirm()
        if not self._same_device():
            connection.fail('identity',SERIAL,'The settings to be given back are those of another inverter',
                            'device_identity',SERIAL_COUNT)
        mode=self._shown(MODE)[0]
        try: reason=self._driven(mode) if mode==PASSIVE else None
        except ModbusReadError:
            # The device does not say which window it has: its timeout tells a passive mode of this plugin as well.
            if FOREIGN in self.held_settings or not self._own_timeout(self._shown(TIMEOUT)): raise
            reason=None
        if reason is not None:
            # Another control drives the battery and is left alone. Settings of this plugin wait until it has ended.
            if reason=='storage_mode' or self._own_timeout(self._shown(TIMEOUT)): self._refuse(reason)
            return self._end_release()
        # The mark cannot be read, and no command of this plugin is in effect.
        if self.limits_held is None and not self.sent and mode!=PASSIVE: return self._end_release()
        self.deviation=None
        foreign=FOREIGN in self.held_settings and mode!=PASSIVE
        if mode in (SELF_USE,PASSIVE) and not foreign: self._leave(mode)
        # Another control, or a mode chosen at the device meanwhile, has replaced the one of this plugin: it stays.
        else: self.sent.pop(MODE,None)
        # Until the passive mode is over, its timeout stays as a safeguard.
        self._await_former(MODE)
        window=self._former_window()
        if window is not None and (not foreign or self._own_window()):
            # Some firmware takes it only in the passive mode; outside of it the window has no effect.
            if not self._give_back(WINDOW,window): connection.diagnostics['failure']=None
        timeout=self._shown(TIMEOUT)
        own=self._own_timeout(timeout)
        # Any other timeout was set by someone else meanwhile: it stays. After a refusal that is so for none as well.
        if not own and (self.declined.get(TIMEOUT) and not self.steps[TIMEOUT] or not self._without_own(timeout)):
            self.sent.pop(TIMEOUT,None)
        elif not self._give_back(TIMEOUT,self._former_timeout()):
            connection.fail(SETTINGS[TIMEOUT],TIMEOUT,'The device does not take its former timeout back','rejected',
                            SIZES[TIMEOUT])
        self._await_former(WINDOW,TIMEOUT)
        self._end_release()

    def _give_back(self,address,words):
        """Write a former setting; False while the device refuses it. It is offered ATTEMPTS times within LOST_S."""
        now=monotonic()
        known=self.declined[address]=[moment for moment in self.declined.get(address,()) if now-moment<LOST_S]
        if len(known)>=ATTEMPTS: return False
        try: self._set(address,words)
        except ModbusError as error:
            if not refused(error): raise
            known.append(now)
            return False
        return True

    def _end_release(self):
        self.sent.clear()
        self.declined.clear()
        # The next takeover starts without knowing any window.
        self.windows.clear()
        self.calm=False
        self.released=True
        if self.limits_held: self.hold_limits(False)

    def _await_former(self,*addresses):
        """Until the device shows its former settings, they stay remembered and the release is not complete."""
        deadline=monotonic()+CONFIRM_S
        while True:
            late=[address for address in addresses if address in self.sent and (
                self._differs(address) or self.steps.get(address))]
            lost=[address for address in late if self._due(address)]
            # Some firmware ignores the window outside of the passive mode, where it has no effect.
            if not late or late==lost==[WINDOW]: return
            if monotonic()>=deadline: break
            sleep(CONFIRM_STEP_S)
        # After that it is only reported: the user may have changed the setting meanwhile.
        if lost and self.returns<ATTEMPTS-1:
            self.returns+=1
            for address in lost: del self.sent[address]
        self.connection.fail(SETTINGS[late[0]],late[0],'The device does not show its former settings yet',
                             'readback_mismatch',SIZES[late[0]])


PLUGINS=(SofarModbus,)
