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

Data loggers may show a setting late, so at first what the inverter acknowledged counts. A setting it still shows
otherwise after ``SETTLE_S`` is sent again. A release is complete only when the device shows its former settings.
"""
from dataclasses import replace
from math import floor
import re
from time import monotonic, sleep
from zlib import crc32

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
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
# from, and whether another control was found to drive it.
FORMER_TIMEOUT, FORMER_WINDOW = ('timeout_s','timeout_action'), ('grid_power','least_power','greatest_power')
DEVICE, FOREIGN = 'device', 'another_control'

# Serial numbers of SOFAR start with S, those of the same devices sold as Azzurro by ZCS with Z.
SERIAL_NUMBER = re.compile(rb'[SZ][A-Z][0-9]')
MASK_ITSELF, EVERYTHING = 0xF, 0xFFFFFFFFFFFFFFFF
# What a data logger answers when it is busy, and the timeout of a device on which none was ever set.
NO_FIGURE = 0xFFFF
EMPTY = {0},{NO_FIGURE}
# Running states with the grid and without it; the others, e.g. a check or a fault, do not tell. In the last one the
# inverter charges the battery on its own.
SUPPLY = {2:'grid',3:'backup'}
FAULTS = 4, 5
SELF_CHARGING = 7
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
# How fast the inverter follows is not documented. Beyond the window for this long, a command has no effect.
EFFECT_S = 150
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up, tried again after a pause, but only ATTEMPTS times in a row.
START_S = 180
RETRY_S = 900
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


def made_of(shown,window):
    """Whether a device may show this for a window it carries out: rounded, or cut to what its battery can do."""
    return all(min(0,watts)-STEP_W<=value<=max(0,watts)+STEP_W
               for value,watts in zip(numbers(shown),numbers(window)))


class SofarConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        # The last running state, what the device last said about the grid and a fingerprint of its serial number.
        self.state=self.supply=self.rated_w=self.device=None
        self.pv_inputs=self.batteries=()

    def holdings(self,address,count,stage):
        """A busy data logger answers with 0 or 65535 throughout now and then: that is asked for twice."""
        words=super().holdings(address,count,stage)
        return super().holdings(address,count,stage) if set(words) in EMPTY else words

    def certain(self,address,count,stage):
        """Registers that may be 0 or 65535 throughout: that only counts while the device gives its serial number."""
        words=self.holdings(address,count,stage)
        if set(words) in EMPTY: self.serial()
        return words

    def measured(self,address,count,stage):
        """Measurements; 65535 throughout holds none."""
        words=self.holdings(address,count,stage)
        if set(words)=={NO_FIGURE}: self.unread(stage,address,count)
        return words

    def filled(self,address,count):
        """Registers no hybrid inverter leaves empty: zeros say nothing about the device."""
        words=self.holdings(address,count,'identity')
        if not any(words): self.unread('identity',address,count)
        return words

    def serial(self):
        words=self.filled(SERIAL,SERIAL_COUNT)
        if set(words)=={NO_FIGURE}: self.unread('identity',SERIAL,SERIAL_COUNT)
        return b''.join(word.to_bytes(2,'big') for word in words)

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
        self.batteries=self._inputs(mask,BATTERY_FIRST-BATTERY_BLOCK,BATTERY_SIZE,BATTERY_INPUTS)
        if not self.batteries:
            self.fail('identity',SERIAL,'Expected a SOFAR hybrid inverter','device_identity',SERIAL_COUNT)
        self.pv_inputs=None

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
        """The registers of the connected batteries; without a battery the voltage of an input is 0."""
        rows=self.inputs_of(self.batteries,BATTERY_FIRST,BATTERY_SIZE,'battery')
        return [row for row in rows if row[VOLTAGE]]

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        self.state=self.certain(STATE,1,'state')[0]
        self._note_supply(now)
        batteries=self.storage()
        levels=[row[LEVEL] for row in batteries]
        # Several batteries: the mean of their levels, as the document has no common one.
        soc=round(sum(levels)/len(levels),1) if levels and max(levels)<=100 else None
        watts=total([power(signed(row[POWER])) for row in batteries]) if batteries else None
        inputs=self.solar_inputs()
        solar=None if inputs is None else total([
            power(row[PV_POWER]) for row in self.inputs_of(inputs,PV_FIRST,PV_SIZE,'solar')])
        flow=self.measured(AC_POWER,FLOW_COUNT,'power_flow')
        # The document contradicts itself about the sign of the AC power, so only its amount is used.
        ac=power(abs(signed(flow[0])))
        # Without PV or without the power of a battery its direction is not known.
        if solar is None or batteries and watts is None: ac=None
        elif ac is not None and solar<(watts or 0): ac=-ac
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=power(-signed(flow[GRID_POWER-AC_POWER]))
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
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def _note_supply(self,now):
        """A state that says nothing about the grid leaves the last report in force; no state at all does not."""
        told=SUPPLY.get(self.state)
        if told: self.supply=PowerSupplyReading(told,now)
        elif self.supply is None: return
        elif self.state==NO_FIGURE: self.supply=PowerSupplyReading('unknown',None)
        # A report of backup power keeps its time: only a new one may prolong it.
        elif self.supply.mode=='grid': self.supply=replace(self.supply,sample=now)

    def setting(self,address):
        """A block of settings as the device shows it."""
        words=self.certain(address,SIZES[address],SETTINGS[address])
        if address==MODE and words==[NO_FIGURE]: self.unread(SETTINGS[MODE],MODE)
        # Never set is the same as off.
        return [0 if word==NO_FIGURE else word for word in words] if address==TIMEOUT else words

    def send_setting(self,address,words):
        """Write a block of settings; the device acknowledges it, but may show it late."""
        self._request(SETTINGS[address],address,len(words),lambda: self.client.send(address,words))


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
        # Settings the device has acknowledged: register -> (words, when). When it did not keep them.
        self.sent={}
        # Whether the passive mode may be on without the device having shown it; None: not known since the start.
        # Settings whose display was still behind like that when they were given back: what it shows may be from before
        # the command.
        self.unseen=None
        self.behind=set()
        self.lost=[]
        self.repeated_at=None
        # Windows sent: when, the registers, and what the device made of them if it was something else. A late display
        # goes on showing them.
        self.windows=[]
        self.started_at=monotonic()
        # The widest window the device has taken; how often it refused a wider one since, and when to ask again.
        self.taken,self.refused,self.ask_at=None,0,0
        # How often a release has written something again; whether nothing is left to be released.
        self.returns=0
        self.released=False
        # Since when the battery power does not follow the window, with the last battery power and level;
        # attempts to charge without effect.
        self.deviation=self.watched_at=None
        self.seen=(None,None)
        self.failures=0
        self.retry_at=None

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
        soc,watts,measurements=self.connection.read(now)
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
                        if .6<nominal*10/scale/battery[VOLTAGE]<1.6),0)
            # The settings are those of one battery; for several the sum is not known.
            size=round(amp_hours*volts) if len(batteries)==1 else 0
            # Exactly 0 W, or just its own output, may also be an inverter without a meter: that is not claimed.
            flow=connection.holdings(AC_POWER,FLOW_COUNT,'grid')
            own,grid=signed(flow[0]),flow[GRID_POWER-AC_POWER]
            metered=grid not in (0,NO_FIGURE) and abs(signed(grid))!=abs(own)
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
        before=self.sent.pop(address,None)
        if before is None or before[0]!=words:
            if address==WINDOW: self.windows.append([monotonic(),words,None])
            try: self.connection.send_setting(address,words)
            except ModbusError as error:
                # Refused: the former setting stays. Without an answer it is not known which one is in effect.
                if refused(error):
                    if address==WINDOW: del self.windows[-1]
                    if before is not None: self.sent[address]=before
                raise
            before=(words,monotonic())
        self.sent[address]=before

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
                if watts>=IDLE_W: self.failures=0
                # A nearly full battery takes little power; that is no failure. Discharging is one at any level.
                elif watts<-EFFECT_MARGIN_W or least>EFFECT_MARGIN_W and (soc is None or soc<FULL_SOC): kind='idle'
            elif watts<least-EFFECT_MARGIN_W: kind='excess'
            if watts>greatest+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,now)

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
        return self.connection.setting(address)!=self._acknowledged(address)

    def _overdue(self,address):
        """Whether the device still shows what a setting it acknowledged replaced ``SETTLE_S`` ago, however often the
        setting has changed since."""
        if address==MODE: return self._due(address) and self._differs(address)
        shown,wanted=self.connection.setting(address),self._acknowledged(address)
        if address==TIMEOUT: return self._due(address) and not self._nearly(shown)
        if shown==wanted: return False
        replaced=None
        for when,window,made in reversed(self.windows):
            if shown==made and made_of(shown,wanted): return False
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
        timeout=self.connection.setting(TIMEOUT)
        if self._own_timeout(timeout):
            if self._own_window(): return None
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
        mode=self.connection.setting(MODE)[0]
        reason=self._driven(mode)
        if reason is not None: self._refuse(reason)
        if FOREIGN in self.held_settings:
            self._keep({key:value for key,value in self.held_settings.items() if key!=FOREIGN})
        if mode==PASSIVE: self.unseen=False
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
        """Whether a passive mode with this timeout may be one of this plugin: any other was set by something else."""
        # None or the former one: the device did not take or keep that of this plugin.
        return (shown==OWN_TIMEOUT or bool(self.limits_held) and shown in ([0,0],self._former_timeout())
                or self._acknowledged(TIMEOUT)==OWN_TIMEOUT and self._nearly(shown))

    def _own_window(self):
        """Whether the window of a passive mode may be one of this plugin."""
        now,shown=monotonic(),self.connection.setting(WINDOW)
        # In the passive mode there is one: an empty answer, not the window of another control.
        if set(shown)=={NO_FIGURE}: self.connection.unread(SETTINGS[WINDOW],WINDOW,SIZES[WINDOW])
        while len(self.windows)>1 and now-self.windows[1][0]>=LOST_S: del self.windows[0]
        # Where another control was found, only the last window of this plugin proves that it has gone.
        if FOREIGN in self.held_settings: return bool(self.windows) and shown in self.windows[-1][1:]
        # The device may also have gone back to its former one or to its default.
        if shown in [[0]*SIZES[WINDOW],self._former_window(),*[own for item in self.windows for own in item[1:]]]:
            return True
        # From before a restart: not known, but this plugin never asks for a power at the grid.
        return shown[:2]==[0,0] and (not self.windows or now-self.started_at<SETTLE_S)

    def _remember(self,mode):
        """Keep the settings of the device before the first write, for the release."""
        self.returns=0
        if self.limits_held: return
        connection=self.connection
        own={DEVICE:connection.device}
        self.released=False
        # Unknown whether limits were held, or an own passive mode is left from another address of the device: these
        # settings may be ours, so they are not taken for the user's own.
        if self.limits_held is False and mode==SELF_USE:
            words=connection.setting(WINDOW)
            # A late display goes on showing it.
            self.windows.append([monotonic(),words,None])
            window,timeout=numbers(words),connection.setting(TIMEOUT)
            # Without a figure the window is not written back; outside of the passive mode it has no effect.
            if not any(watts & NO_FIGURE==NO_FIGURE for watts in window): own.update(zip(FORMER_WINDOW,window))
            # One of this plugin is not the user's, wherever it is left from.
            own.update(zip(FORMER_TIMEOUT,[0,0] if timeout==OWN_TIMEOUT else timeout))
        self.hold_limits(True,own)

    def _enter(self):
        self.unseen=True
        self._set(MODE,[PASSIVE])

    def _leave(self,mode):
        """End the passive mode; ``mode`` is what the device shows."""
        if mode==PASSIVE: self.unseen=False
        # Shortly after a restart, too, self-consumption may be what it was before a command.
        elif self.unseen is None: self.unseen=monotonic()-self.started_at<SETTLE_S
        if self._acknowledged(MODE)!=[SELF_USE]: self.behind={MODE} if self.unseen else set()
        self._set(MODE,[SELF_USE])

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
        if present is not None:
            # What decides about the import never waits: a charge from the grid, and more discharging while the battery
            # gives all it may. Control counts on it as soon as the command returns.
            waits=(least<=0>=present[0] and monotonic()-self.sent[WINDOW][1]<MINOR_S
                   and not (wish[0]<present[0] and self._at_limit(present)))
            step=MINOR_W if waits else STEP_W
            # The import limit may be what asks for a smaller charge.
            if not 0<least<present[0] and all(old==new or old and new and abs(new-old)<step
                                              for old,new in zip(present,wish)): return self._watch()
        self._remember(mode)
        self._set(TIMEOUT,OWN_TIMEOUT)
        try: self._offer(wish,present)
        except ModbusError as error:
            if not refused(error) or present is not None: raise
            # Some firmware takes the window only in the passive mode.
            self._enter()
            try: self._offer(wish,None)
            except (OSError,ValueError):
                self._leave(mode)
                raise
        if present is None: self._enter()
        shown,window=self.connection.setting(WINDOW),self._acknowledged(WINDOW)
        if present is None and shown!=window:
            # Ignored outside of the passive mode, or only shown late.
            del self.sent[WINDOW]
            self._set(WINDOW,window)
        # Never sent, so it is what the device makes of this window or, shown late, one from before a restart: none of
        # another control.
        if shown not in [item[1] for item in self.windows]:
            if made_of(shown,window): self.windows[-1][2]=shown
            else: self.windows.insert(0,[monotonic(),shown,None])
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
        # Control holds the charge instead until the next attempt, or until the integration is reloaded.
        self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.identity()
        if connection.state in FAULTS:
            connection.fail('state',STATE,'The inverter reports a fault','storage_fault')
        if not self._same_device():
            # Another inverter took this address: nothing that was sent or remembered is about it.
            self.sent.clear()
            self.windows.clear()
            self.hold_limits(False)
        self._expire()
        mode,rated=self._operating_mode(),connection.rated()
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
        connection.identity()
        if not self._same_device():
            connection.fail('identity',SERIAL,'The settings to be given back are those of another inverter',
                            'device_identity',SERIAL_COUNT)
        mode=connection.setting(MODE)[0]
        reason=self._driven(mode) if mode==PASSIVE else None
        if reason is not None:
            # Another control drives the battery and is left alone. Settings of this plugin wait until it has ended.
            if reason=='storage_mode' or self._nearly(connection.setting(TIMEOUT)): self._refuse(reason)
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
            try: self._set(WINDOW,window)
            except ModbusError as error:
                # Firmware that takes it only in the passive mode; outside of it the window has no effect.
                if not refused(error): raise
                connection.diagnostics['failure']=None
        if self._own_timeout(connection.setting(TIMEOUT)): self._set(TIMEOUT,self._former_timeout())
        # Any other timeout was set by someone else meanwhile: it stays.
        else: self.sent.pop(TIMEOUT,None)
        self._await_former(WINDOW,TIMEOUT)
        self._end_release()

    def _end_release(self):
        self.sent.clear()
        self.released=True
        if self.limits_held: self.hold_limits(False)

    def _await_former(self,*addresses):
        """Until the device shows its former settings, they stay remembered and the release is not complete."""
        deadline=monotonic()+CONFIRM_S
        while True:
            late=[address for address in addresses if address in self.sent and (
                self._differs(address) or address in self.behind and not self._due(address))]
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
