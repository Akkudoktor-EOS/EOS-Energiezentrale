"""FoxESS inverters and storages (H1, AC1, H3, AC3, H3 Pro, H3 Smart), Solarwatt Vision three, over Modbus TCP.

FoxESS uses another register map for each series, and the same address means different things on two of them;
the model name of the device decides, unknown ones are refused. Registers, scales and signs follow foxess_modbus
(MIT licence, https://github.com/nathanmarlor/foxess_modbus), the templates ``fox-ess-h1``, ``-h3`` and
``-h3-smart`` of evcc (MIT) and, for the H3 Pro and Smart, FoxESS' "Modbus definition" V1.05.04.00.

Control (off by default, H3 and AC3, H3 Pro and Smart only) leaves self-consumption to the inverter and lowers
its largest charging and discharging current. The inverter keeps them until they are changed, so the values it
had before are remembered across a restart and written back by the release. Charging from the grid (off by
default as well, H3 Pro and Smart only) uses the remote control of the device, which ends by itself.
"""
from collections import deque
from dataclasses import dataclass
from math import floor
import re
from time import monotonic

from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, bounded, house_consumption, parameters, plugin_operation,
    report_plugin_read,
)

MODEL, MODEL_COUNT = 30000, 16
ILLEGAL_FUNCTION = 1
# Remote control of the H3 Pro and Smart: on/off, seconds it lasts, AC power (32 bits), seconds left.
REMOTE, TIMEOUT, REMOTE_POWER, REMAINING = 46001, 46002, 46003, 46007
# Rated capacity in 10 Wh; only the H3 Smart has it.
CAPACITY = 37635
# Status 1 to 3 (bit 0 off-grid, in the last word on an H3 Smart), and the bits of status 1 for operation and fault.
STATUS, OPERATION, FAULT = 39063, 1<<2, 1<<6
# Writable registers and their names in the write monitor.
SETTINGS = {41007: 'max_charge_current', 41008: 'max_discharge_current', 46607: 'max_charge_current',
            46608: 'max_discharge_current', REMOTE: 'remote_mode', TIMEOUT: 'remote_timeout',
            REMOTE_POWER: 'remote_power'}
SETTINGS_MAX_AGE_S = 60
# So long a device may show a setting as it was before the last change, on slow connections 5 minutes. An answer
# of 0 that would end control has to last this long: a busy device answers with zeros now and then.
SETTLE_S, ZERO_S = 360, 20
PAUSE_S, CONNECT_DELAY_S = .03, 1
LARGEST_POWER_W = 100000
# In 0.1 V and 0.1 A. Without a battery the voltage may be negative.
LARGEST_VOLTAGE, LARGEST_CURRENT = 10000, 500
# States of the battery management: 0 starting, 2 not connected; an H3 reports 247 with a battery.
DISCONNECTED = (0, 2)
# A battery that was there a moment ago is missing only after so many readings.
EMPTY_READS = 2

# FoxESS does not say where the device stores the currents, so they are written rarely. A change of less than 1 A
# (0.1 A each) is left out, any other than to 0 A waits this long after the last one, and of those the device
# gets CHANGES at first and then one more every CHANGE_S, 48 a day. From this share of the largest power on the
# current stays as it was: the same power is a little less current at a higher voltage.
CURRENT_STEP, CURRENT_PAUSE_S, OPEN_SHARE = 10, 60, .9
CHANGES, CHANGE_S = 20, 1800
# A device that still shows an earlier current after SETTLE_S may not have carried out the last change: it is
# written again this often, then with a notice and, while control is on, only a few times a day.
REPEATS, LATE_S = 3, 6*3600
# A change the device has refused is tried again after this time, after each further refusal this much later.
REFUSED_STEP_S = 10
# When the currents cannot be read back for this long after the release, that is reported.
UNREAD_S = 1800
STEP_W = 100
# Battery power beyond a limit, or beyond a commanded charge: this much for this long means no effect. A limit is
# sent once more then and reported after the same time again.
EFFECT_MARGIN_W, EFFECT_S = 300, 90
# A charge from the grid ends this long after the last power sent to the device.
LEASE_S, RENEW_S = 60, 15
# Longer than any charge of this plugin.
UNKNOWN_S = 0xFFFF
# Until the device is seen to count the time of a charge down it is renewed only this late, and three times.
PROOF_S = 45
# So long the device may show a charge as one that is not its own, that would last too long, or none at all.
DOUBT_S = 15
DOUBTS = {'foreign': DOUBT_S, 'long': DOUBT_S, 'stuck': 3*PROOF_S, 'none': SETTLE_S}
# A charge without effect is given up and tried again after a pause.
IDLE_W, START_S, RETRY_S, FULL_SOC = 100, 180, 900, 95


@dataclass(frozen=True)
class Profile:
    """Register map of one series. Several registers of a value (strings, phases) add up."""
    names: str
    reads: tuple
    solar: tuple
    ac: tuple
    # Export positive.
    grid: tuple
    # Discharging positive.
    battery: int
    soc: int
    voltage: int
    connected: int
    # Measurements in input registers (FC04).
    inputs: bool=False
    # Powers of 32 bits, high word first; the one at the grid in 0.1 W.
    wide: bool=False
    # Largest charging and discharging current; the working mode and its value for self-consumption.
    limits: tuple=()
    mode: tuple=()
    # Charging from the grid by remote control; whether the device tells an outage.
    remote: bool=False
    status: bool=False


NUMBER = r'(\d+(?:\.\d+)?)'
# Without its space, as every name is compared.
VISION = 'VSNTHREE'
H1 = Profile(rf'(?:H1|AC1|AIO-H1)-{NUMBER}(?:-E)?', ((11002, 10), (11021, 1), (11034, 3), (11058, 1)),
             (11002, 11005), (11011,), (11021,), 11008, 11036, 11034, 11058, inputs=True)
# The same devices at their LAN socket.
H1_LAN = Profile(H1.names, ((31002, 13), (31020, 10)),
                 (31002, 31005), (31008,), (31014,), 31022, 31024, 31020, 31029)
PROFILES = (
    H1,
    # Second generation; PV power has 32 bits here, but only the low word is valid.
    Profile(rf'(?:H1|AC1)-{NUMBER}-E\d?-G2.*', ((31008, 7), (31020, 9), (39280, 3)),
            (39280, 39282), (31008,), (31014,), 31022, 31024, 31020, 31028),
    # Other names that start like these are other series with another map.
    Profile(rf'(?:H3|AC3)-{NUMBER}(?:-E)?', ((31002, 13), (31026, 17)),
            (31002, 31005), (31012, 31013, 31014), (31026, 31027, 31028), 31036, 31038, 31034, 31042,
            limits=(41007, 41008), mode=(41000, 0)),
    # An H3 Smart answers its battery registers one by one only. Solarwatt sells it as Vision three; other renamed
    # series are refused, for nobody has reported their map.
    Profile(rf'(?:[HP]3-PRO-{NUMBER}|H3-{NUMBER}-(?:SMART|M)|P3-{NUMBER}-SH).*|{VISION}{NUMBER}KW',
            ((37002, 1), (37609, 1), (37612, 1), (38814, 2), (39134, 2), (39237, 2), (39279, 12)),
            tuple(range(39279, 39291, 2)), (39134,), (38814,), 39237, 37612, 37609, 37002,
            wide=True, limits=(46607, 46608), mode=(49203, 1), remote=True, status=True),
)


class FoxessConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S,connect_delay=CONNECT_DELAY_S)
        self.profile=None
        self.name=''
        self.rated_w=None
        # Settings of the device by register, with the time they were read.
        self.settings={}
        # How often in a row there was no battery, or an empty one.
        self.empty=EMPTY_READS
        # 'grid' or 'backup' as the device has last said it.
        self.supply=None

    def identify(self):
        try: words=self.holdings(MODEL,MODEL_COUNT,'identity')
        except ModbusError as error:
            if error.exception_code!=ILLEGAL_ADDRESS: raise
            words=[]
        else:
            if not any(words): self.unread('identity',MODEL,MODEL_COUNT)
        # Two characters per register, on some firmware one; a few start with a space.
        self.name=''.join(chr(byte) for word in words for byte in word.to_bytes(2) if 32<byte<127).upper()
        for profile in PROFILES:
            match=re.fullmatch(profile.names,self.name)
            if match: break
        else: self.fail('identity',MODEL,'Expected a supported FoxESS inverter','device_identity',MODEL_COUNT)
        self.rated_w=round(float(next(filter(None,match.groups())))*1000)
        if profile is H1:
            try: self.inputs(H1.soc,1,'identity')
            except ModbusError as error:
                if error.exception_code not in (ILLEGAL_FUNCTION,ILLEGAL_ADDRESS): raise
                self.diagnostics['failure']=None
                profile=H1_LAN
        self.profile=profile

    def inputs(self,*block):
        return self._certain(super().inputs,block)

    def holdings(self,*block):
        return self._certain(super().holdings,block)

    @staticmethod
    def _certain(read,block):
        """The registers of a block; zeros only may be the answer of a busy device and are asked again."""
        words=read(*block)
        return words if any(words) else read(*block)

    def telemetry(self):
        """State of charge, battery voltage and power (charging positive), PV, AC and grid power (import positive)."""
        profile=self.profile
        data={}
        for start,count in profile.reads:
            data.update(enumerate((self.inputs if profile.inputs else self.holdings)(start,count,'measurements'),start))
        def power(address):
            return register_value([data[address],data[address+1]] if profile.wide else [data[address]])
        def total(values): return bounded(sum(values),-LARGEST_POWER_W,LARGEST_POWER_W)
        # Small negative values at night are no power.
        solar=total(max(0,power(address)) for address in profile.solar)
        ac=total(map(power,profile.ac))
        grid=total(-power(address)/(10 if profile.wide else 1) for address in profile.grid)
        volts,soc=data[profile.voltage],data[profile.soc]
        connected=data[profile.connected] not in DISCONNECTED
        self.empty=0 if connected and volts and soc else self.empty+1
        if 0<self.empty<=EMPTY_READS: self.unread('measurements',profile.soc)
        if not connected: return None,None,None,solar,ac,grid
        return (bounded(soc,0,100),volts/10 if 0<volts<=LARGEST_VOLTAGE else None,
                total([-power(profile.battery)]),solar,ac,grid)

    def outage(self):
        """'backup' in an outage, 'grid' without one, None before the device has said either.

        A state that tells nothing about the grid leaves the last word: without one, control would pause."""
        words=self.optional(self.holdings,STATUS,4,'measurements') if self.profile.status else None
        if words is not None:
            if (words[2]|words[3])&1: self.supply='backup'
            elif words[0]&(OPERATION|FAULT)==OPERATION: self.supply='grid'
        return self.supply

    def setting(self,address,stage):
        """A setting of the device, read again after SETTINGS_MAX_AGE_S; a 0 is not kept."""
        cached=self.settings.pop(address,None)
        if cached is None or monotonic()-cached[0]>=SETTINGS_MAX_AGE_S:
            cached=monotonic(),self.holdings(address,1,stage)[0]
        if cached[1]: self.settings[address]=cached
        return cached[1]

    def currents(self):
        """The largest charging and discharging current as set in the device (register -> 0.1 A)."""
        found={address:self.setting(address,SETTINGS[address]) for address in self.profile.limits}
        for address,word in found.items():
            if word>LARGEST_CURRENT:
                self.fail(SETTINGS[address],address,'Invalid battery current limit','power_limits_invalid')
        return found

    def change(self,address,word):
        """Write one setting. Its acknowledgement counts; what the device shows may lag behind."""
        self.send(address,word,SETTINGS[address])

    def remote_left(self):
        """Seconds a remote control goes on for, 0 without one. The switch alone may be on without one."""
        switch=self.optional(self.holdings,REMOTE,1,'remote_mode')
        if switch is None or not switch[0]&1: return 0
        left=self.optional(self.holdings,REMAINING,1,'remote_timeout')
        return UNKNOWN_S if left is None else left[0]

    def remote_power(self):
        """AC power the remote control is set to (export positive)."""
        return register_value(self.holdings(REMOTE_POWER,2,'remote_power'))

    def set_power(self,watts):
        """AC power of the inverter under remote control (export positive); restarts its time."""
        words=[watts>>16&0xFFFF,watts&0xFFFF]
        self._request('remote_power',REMOTE_POWER,2,lambda: self.client.send(REMOTE_POWER,words))


class FoxessModbus(BatteryDriver):
    info=PluginInfo('foxess_modbus','FoxESS inverter / Modbus TCP','battery')
    configuration=connection_fields(247)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=FoxessConnection(values)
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
        self.retry_at=None
        # Battery voltage and PV power last read.
        self.volts=self.solar=None
        # Settings the device had before the first command (register -> value), None while it has them; those it
        # has acknowledged since, all it may still show, when each last changed and how many changes are left.
        self.own=None
        self.sent,self.shown,self.changed_at,self.changes={},{},{},{}
        # Currents at 0 A for want of a change; how often one was written again because the device shows an earlier one.
        self.resting,self.repeats=set(),{}
        # How often in a row the device has refused a change.
        self.refusals={}
        # Until then the device may show limits from before a restart of Home Assistant, one after the other.
        self.recalled_until=0
        # The own settings are back; they are forgotten once the device shows them.
        self.given_back=False
        self.zero_since=self.unread_since=None
        # Battery power of a charge from the grid, the share taken from the grid, and when it was last sent.
        self.target=self.charging=self.renewed_at=None
        # The powers sent for it, whether the device counts its time down and has ever done so, when that was last
        # checked, and what is wrong with it since when.
        self.powers=deque(maxlen=100)
        self.counting,self.counted,self.checked_at,self.doubt=False,False,0,(None,0)
        # The time last shown since the power was last sent.
        self.left=None
        # Until then the device may show a charge that has ended, at first one from before a restart of Home Assistant.
        self.leftover_until,self.stopped=monotonic()+SETTLE_S,False
        # How and since when the battery power does not follow the command, and whether it was sent once more for that.
        self.deviation=(None,0)
        self.repeated=False

    def _written_register(self,address,words):
        value=register_value(words)
        self.written(SETTINGS[address],value/10 if address in self.connection.profile.limits else value)

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        profile=self.connection.profile
        return (self.grid_charge and (profile is None or profile.remote)
                and (self.retry_at is None or monotonic()>=self.retry_at))

    def close(self):
        self.client.close()

    def _read(self,states,now):
        connection=self.connection
        connection.diagnostics['failure']=None
        connection.problems.clear()
        connection.identity()
        profile=connection.profile
        soc,self.volts,watts,solar,ac,grid=connection.telemetry()
        self.solar=solar
        self._watch(watts,soc)
        if self.given_back:
            try:
                self._settle()
                self.unread_since=None
            except OSError:
                # The measurements are complete; the settings are asked again with the next ones.
                connection.diagnostics['failure']=None
                if self.unread_since is None: self.unread_since=monotonic()
        # With control on, the next command reports it.
        else: self.unread_since=None
        self._note(now)
        supply=connection.outage()
        values={'solar':solar,'inverter_ac':ac}
        addresses={'solar':profile.solar[0],'inverter_ac':profile.ac[0],'grid':profile.grid[0]}
        if connection.grid:
            values.update(grid=grid,house_total=house_consumption(ac,grid))
            if values['house_total'] is None:
                missing=ac is None or grid is None
                connection.problem('house_total',profile.ac[0],reason='not_reported' if missing else 'out_of_range')
        for key,address in addresses.items():
            if key in values and values[key] is None: connection.problem(key,address,reason='out_of_range')
        if soc is None: connection.problem('battery_soc',profile.soc)
        if watts is None:
            for key in ('battery_charge','battery_discharge'): connection.problem(key,profile.battery)
        charge=max(0,watts) if watts is not None else None
        discharge=max(0,-watts) if watts is not None else None
        stamp=now if watts is not None else None
        measurements={key:Measurement(value,now if value is not None else None) for key,value in values.items()}
        return BatteryReading(soc,charge,discharge,now if soc is not None else None,stamp,stamp,measurements,
                              power_supply=PowerSupplyReading(supply,now) if supply else None)

    def nameplate(self):
        """Size and maximum powers of the battery, whether PV hangs on it and whether it measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            _,self.volts,_,_,_,grid=connection.telemetry()
            # A user of a Vision read twice the energy it can hold.
            known=connection.profile.wide and not connection.name.startswith(VISION)
            words=connection.optional(connection.holdings,CAPACITY,1,'capacity') if known else None
            # Far less than the inverter can do is a limit that something has set, not the size of the battery.
            powers=[floor(most) if word and self.volts and (most:=self._most(word))>=connection.rated_w/2 else None
                    for word in connection.currents().values()] or [None,None]
            # Exactly 0 W may also be an inverter without a meter: that is not claimed.
            return BatteryNameplate(words[0]*10 if words and 0<words[0]<0xFFFF else None,*powers,
                                    hybrid=not connection.name.startswith('AC'),grid_meter=True if grid else None)
        finally: self.client.close()

    def _voltage(self):
        """Battery voltage last read; a command may come before the first reading."""
        if self.volts is None: self.volts=self.connection.telemetry()[1]
        return self.volts

    def _most(self,current):
        """Largest battery power (W) with a current of the device (0.1 A)."""
        return min(self.connection.rated_w,current/10*self.volts)

    def _refuse(self,stage,address,word,message,reason):
        """End control for what the device says; a 0 has to last."""
        if not word:
            if self.zero_since is None: self.zero_since=monotonic()
            if monotonic()-self.zero_since<ZERO_S: self.connection.unread(stage,address)
        self.connection.fail(stage,address,message,reason)

    def _recall(self):
        """After a restart: the settings from before the first limit. Without them the notice of the mark stays."""
        if self.own is not None: return
        limits=self.connection.profile.limits
        held={address:self.held_settings[SETTINGS[address]] for address in (*limits,TIMEOUT)
              if SETTINGS[address] in self.held_settings}
        if set(limits)<=held.keys(): self.own,self.recalled_until=held,monotonic()+SETTLE_S

    def _own(self):
        """The settings of the device without this plugin (register -> 0.1 A)."""
        if self.own is not None: return self.own
        present=self.connection.currents()
        for address,word in present.items():
            # Left behind by another control: the value to give back later is unknown.
            if not word: self._refuse(SETTINGS[address],address,word,'A battery current is set to 0 A','limit_zero')
        return present

    def _shown(self,address,own,present):
        """The values the device may show without another control having set them."""
        shown=self.shown.setdefault(address,{own,present})
        if monotonic()<self.recalled_until: shown.add(present)
        return shown

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        limits=self.connection.profile.limits
        if not limits or not self._voltage(): return None
        self._recall()
        own=self._own()
        return tuple(self._most(own[address]) for address in limits)

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        if watts is not None and self.charging is not None:
            if watts>self.target+EFFECT_MARGIN_W: kind='excess'
            # A nearly full battery takes little power; that is no failure.
            elif self.charging>EFFECT_MARGIN_W and watts<IDLE_W and soc is not None and soc<FULL_SOC: kind='idle'
        elif watts is not None and self.volts and self.own is not None:
            # Only a lowered current is a limit.
            charge,discharge=(limit/10*self.volts if (limit:=self.sent.get(address,own))<own else LARGEST_POWER_W
                              for address,own in self.own.items() if address!=TIMEOUT)
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if self.deviation[0]!=kind: self.deviation,self.repeated=(kind,monotonic()),False

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _check_device(self):
        """Refuse a device that regulates in another way or is driven by something else."""
        connection=self.connection
        register,self_consumption=connection.profile.mode
        mode=connection.setting(register,'work_mode')
        if mode!=self_consumption:
            self._refuse('work_mode',register,mode,'The inverter is not in self-consumption','storage_mode')
        self._end_former_charge()

    def _end_former_charge(self):
        """End a charge from before a restart; a remote control of something else is refused."""
        connection=self.connection
        if not connection.profile.remote or self.charging is not None: return
        left=connection.remote_left()
        former=self.limits_held is None or SETTINGS[REMOTE] in self.held_settings
        if monotonic()>=self.leftover_until: former=self._remember_charge(False)
        if not left:
            # The device may show it only later.
            if former and self.limits_held and not self.stopped: self._switch_off()
            return
        # One of its own that has ended is known by its power, except those from before a restart.
        other=self.stopped and monotonic()>=self.recalled_until and connection.remote_power() not in (0,*self.powers)
        if left>LEASE_S and not self.stopped or not former or other:
            connection.fail('remote_mode',REMOTE,'The battery is driven by another control','forcible_foreign')
        # A charge from before a restart is ended; one that has ended may be shown a little longer.
        if not self.stopped: self._switch_off()

    def _remember_charge(self,running):
        """Keep in the mark whether a charge may be one of this plugin, for a restart of Home Assistant."""
        if self.limits_held:
            settings={key:value for key,value in self.held_settings.items() if key!=SETTINGS[REMOTE]}
            self.hold_limits(True,{**settings,SETTINGS[REMOTE]:1} if running else settings)
        return running

    def _switch_off(self):
        """End a charge. A device that refuses that has not started one, or is asked again until it ends by itself."""
        self.leftover_until,self.stopped=monotonic()+SETTLE_S,False
        try: self.connection.change(REMOTE,0)
        except ModbusError as error:
            if not refused(error): raise
        else: self.stopped=True

    def _current(self,watts,own):
        """The current (0.1 A) for a power, never above that of the device."""
        if not self._voltage():
            self._refuse('battery_voltage',self.connection.profile.voltage,self.volts,'No battery voltage',
                         'telemetry_missing')
        return own if watts>=OPEN_SHARE*self._most(own) else min(own,floor(watts/self.volts*10))

    def _set(self,address,word):
        """Write one setting; without an answer the device may have either value and it is sent again."""
        before=self.sent.pop(address,None)
        self.shown[address].add(word)
        self.changed_at[address]=monotonic()
        try: self.connection.change(address,word)
        except ModbusError as error:
            if refused(error) and before is not None: self.sent[address]=before
            raise
        self.sent[address]=word

    def _next(self,address,word,own,urgent):
        """The current to send now for a wish, or None to leave it."""
        before=self.sent.get(address)
        if not word: self.resting.discard(address)
        # Sent without an answer or effect, or from before a restart.
        if before is None: return word
        if word==before: return None
        # A block is never late, nor is the way to a charge from the grid.
        if not word or urgent: return word
        now=monotonic()
        pause=min(CURRENT_PAUSE_S,self.refusals.get(address,0)*REFUSED_STEP_S or CURRENT_PAUSE_S)
        if (abs(word-before)<CURRENT_STEP and word!=own and before
                or address in self.changed_at and now-self.changed_at[address]<pause): return None
        # The end of a block has changes of its own: limits must not use them up.
        kind=address,bool(before) or address in self.resting
        left,since=self.changes.get(kind,(CHANGES,now))
        left=min(CHANGES,left+(now-since)/CHANGE_S)
        if left>=1:
            self.changes[kind]=(left-1,now)
            return word
        # Without a change left the limit stays; one of more than twice the wish makes way for a rest.
        if word>=before/2: return None
        self.resting.add(address)
        return 0

    def _remember(self,own):
        """Keep what the device had before the first change, or before a charge that changes no current."""
        if self.own is None: self.own=dict(own)
        # While the mark cannot be read these values may be limits themselves and are not kept.
        if self.limits_held is False: self.hold_limits(True,{SETTINGS[key]:value for key,value in own.items()})
        self.given_back=False

    def _limit(self,wanted,own,urgent):
        """Set the currents (register -> 0.1 A) as far as they are worth a write."""
        connection=self.connection
        present=connection.currents()
        if self.own is None: self.sent,self.shown=dict(own),{}
        for address in wanted:
            if present[address] not in self._shown(address,own[address],present[address]):
                self._refuse(SETTINGS[address],address,present[address],'Another control changed the current',
                             'forcible_foreign')
            # A 0 may also be an empty answer.
            if present[address] and present[address]==self.sent.get(address) and self._settled(address):
                self.shown[address]={present[address]}
            if self._without_effect(address,present[address]): self.sent.pop(address,None)
        self.zero_since=None
        # A blocked discharge matters most.
        for address,wish in reversed(wanted.items()):
            changes=dict(self.changes)
            word=self._next(address,wish,own[address],urgent)
            if word is None: continue
            self._remember(own)
            before=self.sent.get(address,own[address])
            try: self._set(address,word)
            except ModbusError as error:
                # A device that does not take more at the moment is asked again later, but charges little until then.
                if not refused(error) or word<before or urgent: raise
                self.refusals[address]=self.refusals.get(address,0)+1
                self.changes=changes
            else: self.refusals.pop(address,None)

    def _give_back(self):
        """Write back what the device had before; its last acknowledgement counts, not what it shows."""
        if self.own is None: return
        refusal=None
        for address,word in self.own.items():
            if self.sent.get(address)==word: continue
            present=self.connection.setting(address,SETTINGS[address])
            shown=self._shown(address,word,present)
            # What something else has changed meanwhile stays.
            if present and present not in shown: continue
            self.repeats.pop(address,None)
            try: self._set(address,word)
            except ModbusError as error:
                if not refused(error): raise
                refusal=error
        # The mark stays, and the release is tried again.
        if refusal is not None: raise refusal
        self.given_back=True
        self._settle()

    def _without_effect(self,address,present):
        """True when a setting is to be written again: the device goes on showing an earlier one."""
        if address not in self.changed_at or present==self.sent.get(address):
            self.repeats.pop(address,None)
            return False
        repeats=self.repeats.get(address,0)
        if not self._settled(address) or repeats>=REPEATS and monotonic()-self.changed_at[address]<LATE_S: return False
        self.repeats[address]=repeats+1
        return True

    def _note(self,now):
        """One notice while a setting stays without effect or cannot be read back."""
        failing=(any(repeats>=REPEATS for repeats in self.repeats.values())
                 or self.unread_since is not None and monotonic()-self.unread_since>=UNREAD_S)
        error=HardwareAPIError('The inverter does not show the currents it was given',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _settled(self,address):
        return monotonic()-self.changed_at.get(address,float('-inf'))>=SETTLE_S

    def _settle(self):
        """Forget the own settings once the device shows them; until then a limit could pass for one of them."""
        # A charge still shown would pass for a foreign one after a restart.
        if TIMEOUT in self.own and monotonic()<self.leftover_until and self.connection.remote_left(): return
        for address,word in self.own.items():
            present=self.connection.setting(address,SETTINGS[address])
            # What it shows earlier may be from before the last limit.
            back=present==word and self._settled(address)
            if not back and (not present or present in self.shown.get(address,{word})
                             or monotonic()<self.recalled_until):
                # Only these few times: later it may be the user who has set it.
                if self.repeats.get(address,0)<REPEATS and self._without_effect(address,present):
                    self._set(address,word)
                return
        self.own,self.given_back=None,False
        self.repeats.clear()
        if self.limits_held: self.hold_limits(False)

    def _charge(self,watts,own):
        """Charge the battery with ``watts``; the grid adds what PV does not give."""
        if self.charging is not None and (self._deviates('idle',START_S) or self._deviates('excess',EFFECT_S)):
            self._give_up_charging('The battery does not follow the charging command')
        power=floor(min(watts-(self.solar or 0),self.connection.rated_w))
        # Without a share of the grid the inverter charges from PV on its own.
        if power<STEP_W: return self._stop_charging()
        now=monotonic()
        running=self.renewed_at is not None and now-self.renewed_at<LEASE_S
        self.target=watts
        connection=self.connection
        if running:
            # An import limit may be what asks for less. More has to be worth a write, and to wait for the proof
            # that the charge would end on its own: every power sent starts its time anew.
            due=(power<self.charging or power-self.charging>=STEP_W and self.counting
                 or now-self.renewed_at>=(RENEW_S if self.counting else PROOF_S))
            if (due or not self.counting or now-self.checked_at>=RENEW_S) and not self._check_charge(): return
            if not due: return
        else:
            self._remember(own)
            if not self._shortened(): return
            self.powers.extend((connection.remote_power(),-power))
            # From here on the device may charge, even if an answer gets lost.
            self._remember_charge(True)
            self.charging,self.renewed_at=power,None
            # The power before the start replaces an old one, the one after it is known to count.
            connection.set_power(-power)
            connection.change(REMOTE,1)
            self.checked_at,self.doubt,self.counting=now,(None,0),False
        self.powers.append(-power)
        connection.set_power(-power)
        self.charging,self.renewed_at,self.left=power,now,None

    def _shortened(self):
        """True once the remote control ends soon: set to an hour it would go on that long without Home Assistant."""
        if TIMEOUT not in self.own:
            seconds=self.connection.setting(TIMEOUT,'remote_timeout')
            if not seconds: self._give_up_charging('The device does not say how long a charge lasts')
            self.own[TIMEOUT]=self.sent[TIMEOUT]=seconds
            if self.limits_held: self.hold_limits(True,{**self.held_settings,SETTINGS[TIMEOUT]:seconds})
        self.shown.setdefault(TIMEOUT,{self.own[TIMEOUT]})
        if self.sent.get(TIMEOUT)!=LEASE_S: self._set(TIMEOUT,LEASE_S)
        # Acknowledged is not carried out: the device has to show it.
        self.connection.settings.pop(TIMEOUT,None)
        if self.connection.setting(TIMEOUT,'remote_timeout')==LEASE_S: return True
        if self._settled(TIMEOUT):
            self.sent.pop(TIMEOUT)
            self._give_up_charging('The device does not take over how long a charge lasts')
        return False

    def _check_charge(self):
        """The device has to count down the time of a charge, and nothing else may set its power.

        False while it looks as if something else did."""
        connection=self.connection
        now=monotonic()
        foreign=connection.remote_power() not in self.powers
        left=connection.holdings(REMAINING,1,'remote_timeout')[0]
        before,self.left=self.left,left
        # A time that stands still would never end the charge, wherever it does.
        if before is not None and 0<left<before<=LEASE_S: self.counting=self.counted=True
        kind='foreign' if foreign else 'long' if left>LEASE_S else 'none' if not left else 'stuck'
        if kind=='stuck' and self.counting:
            self.checked_at,self.doubt=now,(None,0)
            return True
        # Checked in every cycle now: it may be an empty answer, or what the device showed before the charge.
        if self.doubt[0]!=kind: self.doubt=(kind,now)
        if now-self.doubt[1]<DOUBTS[kind]: return not foreign
        if not foreign:
            # Not tried again: it would go on charging if Home Assistant failed during the attempt.
            if not self.counted: self.grid_charge=False
            self._give_up_charging('The device would not end the charge on its own')
        # The command of the other control is not ended.
        self._forget_charge()
        self._remember_charge(False)
        connection.fail('remote_mode',REMOTE_POWER,'The battery is driven by another control','forcible_foreign',2)

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt."""
        self._stop_charging()
        self.retry_at=monotonic()+RETRY_S
        raise GridChargeUnavailable(message)

    def _stop_charging(self):
        """End a charge of this plugin."""
        if self.charging is None: return
        # Without an answer it does not count as running any more.
        self.renewed_at=None
        self._switch_off()
        self._forget_charge()

    def _forget_charge(self):
        self.target=self.charging=self.renewed_at=None
        self.deviation=(None,0)

    @plugin_operation('apply')
    def _apply(self,command,states):
        try: self._command(command)
        except ModbusError as error:
            if command.mode!='grid_charge' or not refused(error): raise
            self._give_up_charging('The device refuses the charging command')

    def _command(self,command):
        connection=self.connection
        connection.identity()
        profile=connection.profile
        if not profile.limits:
            connection.fail('power_limits',MODEL,'This series is only read','control_unsupported',MODEL_COUNT)
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        self._recall()
        # A charge does not rely on what the device said a while ago.
        if charging: connection.settings.pop(profile.mode[0],None)
        self._check_device()
        if not charging: self._stop_charging()
        own=self._own()
        charge,discharge=profile.limits
        blocked=command.mode=='block_discharge'
        wanted={charge:own[charge] if charging else self._current(command.charge_w,own[charge]),
                discharge:0 if blocked else self._current(command.discharge_w,own[discharge])}
        if not charging and self._deviates('excess',EFFECT_S):
            if self._deviates('excess',2*EFFECT_S):
                connection.fail('power_limits',profile.battery,'The battery power stays beyond the limits',
                                'readback_mismatch')
            if not self.repeated: self.sent,self.repeated={},True
        self._limit(wanted,own,charging)
        if charging: return self._charge(min(command.charge_w,own[charge]/10*self.volts),own)
        if all(self.sent.get(address)==own[address] for address in profile.limits): self._give_back()

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        self.zero_since=None
        if self.charging is None and (self.given_back or self.own is None and not self.limits_held): return
        self.connection.identity()
        self._recall()
        self._stop_charging()
        # Its time would start anew with the one from before.
        try: self._end_former_charge()
        except ModbusError as error:
            if error.reason!='forcible_foreign': raise
        self.connection.settings.clear()
        self._give_back()


PLUGINS=(FoxessModbus,)
