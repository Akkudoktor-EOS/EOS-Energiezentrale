"""SOFAR HYD hybrid inverters (HYD 5...20K-3PH, HYD 3...6K-EP) over Modbus TCP.

Registers, units and signs follow SOFAR's "Modbus Protocol - General" (23.11.2020). What it leaves open comes from
projects under free licences: the masks, the rated power and the rule that settings which belong together are only
taken as one block from https://github.com/darkrain-nl/sofar-modbus (Apache 2.0, the library of Home Assistant's own
integration); the use of the passive mode from evcc (MIT), https://github.com/mimikm/HA-Sofar-Modbus (MIT) and
https://github.com/wills106/homeassistant-solax-modbus (Apache 2.0).

Control (off by default) uses the passive mode: the inverter itself regulates the grid to 0 W and keeps the battery
power within the window it is given. Without a limit it stays in self-consumption and nothing is written. The settings
it had before are remembered across a restart and written back by the release. When nothing talks to the inverter any
more, it returns to self-consumption on its own after ``TIMEOUT_S``. SOFAR counts any communication for that, so
reading may be enough to keep a command in effect.
"""
from math import floor
import re
from time import monotonic

from ._transport.modbus_device import ModbusDevice, connection_fields
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement,
    PluginField, PluginInfo, PowerSupplyReading, WriteDurability, bounded, house_consumption, parameters,
    plugin_operation,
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
# Names of the values remembered for the release, in the order of the registers.
HELD = ('operating_mode','timeout_s','timeout_action','grid_power','least_power','greatest_power')

# Serial numbers of SOFAR and of the same devices sold as Azzurro/ZCS start with S or Z.
SERIAL_NUMBER = re.compile(rb'[SZ][A-Z][0-9]')
MASK_ITSELF, EVERYTHING = 0xF, 0xFFFFFFFFFFFFFFFF
# Running states: the house runs without the grid; the inverter charges the battery on its own.
OFF_GRID, SELF_CHARGING = 3, 7

# Longer than two of the slowest control cycles (120 s), so that one missed cycle does not end a command.
TIMEOUT_S, PREVIOUS_MODE = 300, 1
# A command the device did not keep is sent again, but only this often within an hour: its settings may be in EEPROM.
LOST_S = 3600
ATTEMPTS = 3
# The device refused a write or ignored it.
NOT_TAKEN = ('rejected','readback_mismatch')
# Smaller changes of the window are not worth a write.
STEP_W = 100
# How fast the inverter follows is not documented. Beyond the window for this long, a command has no effect.
EFFECT_S = 150
EFFECT_MARGIN_W = 300
# A charge from the grid without effect is given up, tried again after a pause, but only this often in a row.
START_S = 180
RETRY_S = 900
IDLE_W = 100
FULL_SOC = 95


def signed(word):
    return word-65536 if word>32767 else word


def split(watts):
    """A signed number of 32 bits as two registers, high word first."""
    return [watts>>16 & 0xFFFF,watts & 0xFFFF]


def joined(high,low):
    value=high<<16 | low
    return value-(1<<32) if value>>31 else value


class SofarConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        self.state=self.rated_w=None
        self.pv_inputs=self.batteries=()

    def mask(self,block):
        """Which registers of a block exist; None when the device does not say."""
        value=0
        for word in self.holdings(block,4,'identity'): value=value<<16 | word
        return value if value & MASK_ITSELF==MASK_ITSELF and value!=EVERYTHING else None

    def identify(self):
        self.state=self.rated_w=None
        serial=b''.join(word.to_bytes(2,'big') for word in self.holdings(SERIAL,SERIAL_COUNT,'identity'))
        mask=self.mask(BATTERY_BLOCK) if SERIAL_NUMBER.match(serial) else None
        self.batteries=self._inputs(mask,BATTERY_FIRST-BATTERY_BLOCK,BATTERY_SIZE,BATTERY_INPUTS)
        if not self.batteries:
            self.fail('identity',SERIAL,'Expected a SOFAR hybrid inverter','device_identity',SERIAL_COUNT)
        mask=self.mask(PV_BLOCK)
        self.pv_inputs=None if mask is None else self._inputs(mask,PV_FIRST-PV_BLOCK+PV_POWER,PV_SIZE,PV_INPUTS)
        mask=self.mask(RATING_BLOCK)
        if mask is not None and mask>>RATED_POWER-RATING_BLOCK & 1:
            rated=self.holdings(RATED_POWER,1,'identity')[0]
            # In 0.1 kW; 0 is no figure.
            self.rated_w=rated*100 if 0<rated<=1000 else None

    @staticmethod
    def _inputs(mask,first,size,most):
        """The numbers of the inputs whose registers exist."""
        return tuple(number for number in range(most) if (mask or 0)>>first+number*size & 1)

    def inputs_of(self,numbers,first,size,stage):
        """The registers of each given input, read as one block."""
        if not numbers: return []
        data=self.holdings(first,(numbers[-1]+1)*size,stage)
        return [data[number*size:(number+1)*size] for number in numbers]

    def storage(self):
        """The registers of the connected batteries; without a battery the voltage of an input is 0."""
        rows=self.inputs_of(self.batteries,BATTERY_FIRST,BATTERY_SIZE,'battery')
        return [row for row in rows if row[VOLTAGE]]

    def read(self,now):
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        self.state=self.holdings(STATE,1,'state')[0]
        batteries=self.storage()
        levels=[row[LEVEL] for row in batteries]
        # Several batteries: the mean of their levels, as the document has no common one.
        soc=round(sum(levels)/len(levels),1) if levels and max(levels)<=100 else None
        watts=sum(signed(row[POWER])*10 for row in batteries) if batteries else None
        solar=None if self.pv_inputs is None else sum(
            row[PV_POWER]*10 for row in self.inputs_of(self.pv_inputs,PV_FIRST,PV_SIZE,'solar'))
        flow=self.holdings(AC_POWER,FLOW_COUNT,'power_flow')
        # The document contradicts itself about the sign of the AC power, so only its amount is used.
        amount=abs(signed(flow[0]))*10
        ac=None if solar is None else amount if solar>=(watts or 0) else -amount
        values={'solar':solar,'inverter_ac':ac}
        if self.grid:
            grid=-signed(flow[GRID_POWER-AC_POWER])*10
            house=house_consumption(ac,grid)
            values.update(grid=grid,house_total=house)
            if house is None: self.problem('house_total',AC_POWER,FLOW_COUNT,
                                           reason='not_reported' if ac is None else 'out_of_range')
        if solar is None:
            self.problem('solar',PV_BLOCK,4,45)
            self.problem('inverter_ac',PV_BLOCK,4)
        if soc is None: self.problem('battery_soc',BATTERY_FIRST+LEVEL)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,BATTERY_FIRST+POWER)
        return soc,watts,{key:Measurement(value,now if value is not None else None) for key,value in values.items()}

    def window(self):
        """Grid power, least and greatest battery power as set in the device."""
        words=self.holdings(WINDOW,6,'battery_power_window')
        return tuple(joined(*words[offset:offset+2]) for offset in (0,2,4))

    def set_window(self,values):
        self.write(WINDOW,[word for value in values for word in split(value)],'battery_power_window')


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
        # Mode and window as last confirmed, None while unknown; when the device did not keep them.
        self.sent=None
        self.lost=[]
        # Since when the battery power does not follow the window, with the last battery power and level;
        # attempts to charge without effect.
        self.deviation=None
        self.seen=(None,None)
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        value=words[0]
        if address==WINDOW:
            value=f'{joined(*words[2:4])} … {joined(*words[4:6])} W'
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
                              PowerSupplyReading('backup' if self.connection.state==OFF_GRID else 'grid',now))

    def nameplate(self):
        """Size of the battery, rated power of the inverter and whether it measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            amp_hours,volts=connection.holdings(CAPACITY,2,'nameplate')
            # The settings are those of one battery; for several the sum is not known.
            size=round(amp_hours*volts/10) if len(connection.storage())==1 else 0
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            grid=connection.holdings(GRID_POWER,1,'grid')[0]
            return BatteryNameplate(size or None,connection.rated_w,connection.rated_w,hybrid=True,
                                    grid_meter=True if grid else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        rated=self.connection.rated_w
        return None if rated is None else (rated,rated)

    def _watch(self):
        """Note since when the battery power does not follow the window."""
        (watts,soc),window,kind=self.seen,self.sent and self.sent[1],None
        if watts is not None and window is not None and self.connection.state!=SELF_CHARGING:
            _,least,greatest=window
            if least>0:
                if watts>=IDLE_W: self.failures=0
                # A nearly full battery takes little power; that is no failure.
                elif least>EFFECT_MARGIN_W and soc is not None and soc<FULL_SOC: kind='idle'
            elif watts<least-EFFECT_MARGIN_W: kind='excess'
            if watts>greatest+EFFECT_MARGIN_W: kind='excess'
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the window for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _confirmed(self,mode,window=None):
        self.sent=(mode,window)
        self._watch()

    def _check_kept(self,mode,window=None):
        """Give up when the device repeatedly did not keep a confirmed command; ``window`` only if it was read."""
        if self.sent is None or mode==self.sent[0] and window in (None,self.sent[1]): return
        now=monotonic()
        self.lost=[moment for moment in self.lost if now-moment<LOST_S]+[now]
        if len(self.lost)>=ATTEMPTS:
            self.connection.fail('operating_mode',MODE,'The device does not keep the command',
                                 'forcible_foreign' if mode==PASSIVE else 'readback_mismatch')

    def _operating_mode(self):
        """The mode of the device; refuses to command a battery that something else drives."""
        connection=self.connection
        mode=connection.holdings(MODE,1,'operating_mode')[0]
        if mode==PASSIVE and not self.limits_held:
            connection.fail('operating_mode',MODE,'The battery is driven by another control','forcible_foreign')
        if mode not in (SELF_USE,PASSIVE):
            connection.fail('operating_mode',MODE,'The inverter is not in self-consumption','storage_mode')
        return mode

    def _self_use(self,mode):
        """No limit: the inverter regulates on its own. The other settings have no effect then and stay for now."""
        self._check_kept(mode)
        if mode==PASSIVE:
            self.sent=None
            self.connection.write(MODE,[SELF_USE],'operating_mode')
        self._confirmed(SELF_USE)

    def _keep_within(self,mode,least,greatest):
        """Let the inverter keep the battery power within a window (W, charging positive)."""
        connection=self.connection
        present,wanted=connection.window(),(0,least,greatest)
        self._check_kept(mode,present if mode==PASSIVE else None)
        if mode==PASSIVE and self.sent is not None and all(
                old==new or old and new and abs(new-old)<STEP_W for old,new in zip(present,wanted)):
            return self._confirmed(PASSIVE,present)
        if mode!=PASSIVE or self.sent is None:
            timeout=connection.holdings(TIMEOUT,2,'remote_timeout')
            if not self.limits_held: self.hold_limits(True,dict(zip(HELD,(mode,*timeout,*present))))
            if timeout!=[TIMEOUT_S,PREVIOUS_MODE]:
                connection.write(TIMEOUT,[TIMEOUT_S,PREVIOUS_MODE],'remote_timeout')
        self.sent=None
        # A window that takes effect only now starts with a clean slate.
        if mode!=PASSIVE: self.deviation=None
        try:
            if present!=wanted: connection.set_window(wanted)
        except ModbusError as error:
            if mode==PASSIVE or error.reason not in NOT_TAKEN: raise
            # Some firmware takes the window only in the passive mode.
            connection.write(MODE,[PASSIVE],'operating_mode')
            try: connection.set_window(wanted)
            except (OSError,ValueError):
                connection.write(MODE,[SELF_USE],'operating_mode')
                raise
        else:
            if mode!=PASSIVE: connection.write(MODE,[PASSIVE],'operating_mode')
        self._confirmed(PASSIVE,wanted)

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        connection=self.connection
        connection.identity()
        mode,rated=self._operating_mode(),connection.rated_w
        charge,discharge=(floor(min(watts,rated or watts)) for watts in (command.charge_w,command.discharge_w))
        if charging and charge>=STEP_W:
            if self._deviates('idle',START_S):
                # Control holds the charge instead until the next attempt, or until the integration is reloaded.
                self.failures+=1
                self.retry_at=monotonic()+RETRY_S
                if self.failures>=ATTEMPTS: self.grid_charge=False
                raise GridChargeUnavailable('The battery does not follow the charging command')
            self._keep_within(mode,charge,charge)
        elif command.mode=='limits' and charge==discharge==rated: self._self_use(mode)
        else: self._keep_within(mode,-discharge if command.mode=='limits' else 0,charge)
        if self._deviates('excess',EFFECT_S):
            connection.fail('battery_power_window',BATTERY_FIRST+POWER,'The battery power stays beyond the limits',
                            'readback_mismatch')

    @plugin_operation('release')
    def _release(self,states):
        """Back to the settings the device had before; without a command of this plugin nothing is written."""
        if not self.limits_held: return
        connection=self.connection
        connection.identity()
        own=self.held_settings
        self.sent=self.deviation=None
        # Another mode was chosen at the device meanwhile: it stays.
        if connection.holdings(MODE,1,'operating_mode')[0]==PASSIVE:
            connection.write(MODE,[own.get('operating_mode',SELF_USE)],'operating_mode')
        window=tuple(own.get(name) for name in HELD[3:])
        if None not in window and connection.window()!=window:
            try: connection.set_window(window)
            except ModbusError as error:
                # Firmware that takes it only in the passive mode; outside of it the window has no effect.
                if error.reason not in NOT_TAKEN: raise
                connection.diagnostics['failure']=None
        # SOFAR's default is no timeout.
        timeout=[own.get(name,0) for name in HELD[1:3]]
        if connection.holdings(TIMEOUT,2,'remote_timeout')!=timeout:
            connection.write(TIMEOUT,timeout,'remote_timeout')
        self.hold_limits(False)


PLUGINS=(SofarModbus,)
