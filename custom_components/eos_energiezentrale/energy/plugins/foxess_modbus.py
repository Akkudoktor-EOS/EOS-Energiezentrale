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
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import floor, inf
import re
from time import monotonic
from zlib import crc32

from ._transport.falling import Falling
from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, WriteDurability, bounded, house_consumption, parameters,
    plugin_operation, report_plugin_read,
)

MODEL, MODEL_COUNT, SERIAL = 30000, 16, 30016
ILLEGAL_FUNCTION, DEVICE_FAILURE = 1, 4
# Remote control of the H3 Pro and Smart: on/off, seconds it lasts, AC power (32 bits), seconds left.
REMOTE, TIMEOUT, REMOTE_POWER, REMAINING = 46001, 46002, 46003, 46007
# Rated capacity in 10 Wh; only the H3 Smart has it.
CAPACITY = 37635
# Status 1 to 3 (bit 0 off-grid, in the last word on an H3 Smart), and the bits of status 1 for operation and fault.
STATUS, OPERATION, FAULT = 39063, 1<<2, 1<<6
# Connection of a second battery (1: online), whose share of the currents FoxESS does not explain.
SECOND = 37700
# Writable registers and their names in the write monitor.
SETTINGS = {41007: 'max_charge_current', 41008: 'max_discharge_current', 46607: 'max_charge_current',
            46608: 'max_discharge_current', REMOTE: 'remote_mode', TIMEOUT: 'remote_timeout',
            REMOTE_POWER: 'remote_power'}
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
# So long a battery may take the share of another one of its group before it is limited to its own.
SHARE_S = 30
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
# A little less proves that the device shows the last change and not one from before.
LEASES = range(LEASE_S-9,LEASE_S+1)
# Longer than any charge of this plugin.
UNKNOWN_S = 0xFFFF
# Until the device is seen to count the time of a charge down it is renewed only this late, and three times. Control
# comes by every 3 to 11 s, so that is at 44 s at the latest.
PROOF_S, STUCK_S = 38, 3*38
# So long the device may show the power of something else, or a charge that would last too long.
DOUBT_S = 15
# A charge without effect is given up and tried again after a pause; after so many in a row only every LATE_S, for an
# inverter in standby with an empty battery does not charge, but one that is awake does.
IDLE_W, START_S, RETRY_S, ATTEMPTS, FULL_SOC = 100, 180, 900, 3, 95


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
    # Charging from the grid by remote control; whether the device tells an outage, a fault and a second battery.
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


def same_device(one,other):
    """False when both name another device; the model counts only while a serial number is missing."""
    key='serial' if one.get('serial') and other.get('serial') else 'model'
    return one.get(key,0)==other.get(key,one.get(key,0))


class Shown:
    """The values the device may show of a setting: the last one and, for SETTLE_S at most, those before it.

    It may show them late, but in their order: once it shows the last one, any other is from something else, also
    one this plugin has set before. Commands, release and restart all judge by it. After a restart of Home Assistant
    anything shown until ``recalled_until`` may be from before it."""

    def __init__(self,value,recalled_until=0):
        self.until={value:inf}
        self.recalled_until=recalled_until
        # Until then the last value may be shown from before, when it was set earlier too. Since when it is shown.
        self.doubtful_until,self.seen_since=recalled_until,None
        # What is shown last. A write without an answer: its value and what was shown before.
        self.looked=self.open=None
        # What the device may have in effect: the last value it has acknowledged and those without an answer since.
        self.possible={value}

    def replace(self,value):
        """Another value is on its way: those before it may be shown only for a while now."""
        now=monotonic()
        # What was in effect before a restart was so until now.
        if now<self.recalled_until: self.recalled_until=now+SETTLE_S
        if (earlier:=self.until.get(value,0))!=inf:
            # Shown already, it is an old display: that may catch up only now.
            if value==self.looked: earlier=now+SETTLE_S
            self.doubtful_until,self.seen_since=max(self.recalled_until,earlier),None
        self.until={**{known:now+SETTLE_S if known in self.possible else end for known,end in self.until.items()},
                    value:inf}

    def new(self,value,step):
        """The value or, as long as that may be shown from before, one near it: shown, it proves the last write."""
        while monotonic()<self.until.get(value,0)<inf: value+=step
        return value

    def allow(self,value):
        """Found before the first command: it may be shown until that one takes effect."""
        self.until[value]=max(self.until.get(value,0),monotonic()+SETTLE_S)

    def send(self,value,write):
        """Write a value. One that the device refuses has never been in effect."""
        before=self.until,self.recalled_until,self.doubtful_until,self.seen_since
        self.replace(value)
        try: write()
        except OSError as error:
            if refused(error): self.until,self.recalled_until,self.doubtful_until,self.seen_since=before
            else:
                self.possible.add(value)
                if self.open is None or self.open[0]!=value: self.open=value,self.looked
            raise
        self.open,self.possible=None,{value}

    def expects(self,value):
        """False for a value that something else has set."""
        now,self.looked=monotonic(),value
        if now<self.recalled_until: self.until.setdefault(value,self.recalled_until)
        if self.until.get(value)!=inf: self.seen_since=None
        else:
            if self.seen_since is None: self.seen_since=now
            # A 0 may be an empty answer and has to last.
            if self.moved(value) and now>=self.doubtful_until and (value or now-self.seen_since>=ZERO_S):
                self.until,self.recalled_until,self.possible={value:inf},0,{value}
        return value in self.until

    def moved(self,value):
        """False while a value shown all along proves nothing: the last write got no answer, and some devices go on
        showing an old value."""
        return self.open is None or self.open[1]!=value

    def late(self,value):
        """True for an earlier value that should be gone: the last one was not carried out."""
        return monotonic()>=self.until.get(value,inf)

    def settled(self):
        """True once only the last value can be shown."""
        return monotonic()>=max(self.recalled_until,*(end for end in self.until.values() if end<inf),0)

    def confirms(self,value):
        """True when the device shows the last value, and not from before."""
        return self.expects(value) and self.until[value]==inf and self.settled() and self.moved(value)


class FoxessConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S,connect_delay=CONNECT_DELAY_S)
        self.profile=None
        self.name=''
        self.rated_w=None
        # The device says that the battery is not connected; how often in a row there was none, or an empty one.
        self.disconnected=False
        self.empty=EMPTY_READS
        # The switch of the remote control is on, and when the time it was last seen to have left is over.
        self.remote_on,self.runs_out=False,inf
        # What tells this device from another one that gets its address: checksums, for the mark of its limits.
        self.device={}
        # Since when it tells neither the switch of the remote control nor a time for it.
        self.empty_since=None
        # Whether it is on the grid and when it has last said so, whether it reports a fault or a second battery.
        self.supply=None
        self.fault=self.second=False

    def verify(self):
        """Ask again who answers, right before the mark is set or something is given back."""
        self.identified=None
        self.identity()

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
        device={'model':crc32(self.name.encode())}
        if profile.limits:
            try: words=self.holdings(SERIAL,MODEL_COUNT,'identity')
            except ModbusError as error:
                if not refused(error): raise
                self.diagnostics['failure']=None
                words=()
            # 0: it has a serial number, but does not tell it at the moment.
            if words: device['serial']=crc32(repr(words).encode()) if any(words) else 0
        if not same_device(device,self.device): self.supply,self.fault,self.second=None,False,False
        self.device=device

    def inputs(self,*block):
        return self._certain(super().inputs,block)

    def holdings(self,*block):
        return self._certain(super().holdings,block)

    def _certain(self,read,block):
        """The registers of a block; zeros only may be the answer of a busy device and are asked again."""
        try:
            words=read(*block)
            return words if any(words) else read(*block)
        except ModbusError as error:
            # The device fails for the moment: that is no refusal of a command, for which this is read.
            if error.exception_code!=DEVICE_FAILURE: raise
            address,count,stage=block
            self.unread(stage,address,count)

    def telemetry(self):
        """State of charge, battery voltage and power (charging positive), PV, AC and grid power (import positive)."""
        profile=self.profile
        data={}
        for start,count in profile.reads:
            data.update(enumerate((self.inputs if profile.inputs else self.holdings)(start,count,'measurements'),start))
        # Even without a battery something is known: zeros only are the answers of a busy device.
        if not any(data.values()): self.unread('measurements',profile.soc)
        def power(address):
            return register_value([data[address],data[address+1]] if profile.wide else [data[address]])
        def total(values): return bounded(sum(values),-LARGEST_POWER_W,LARGEST_POWER_W)
        # Small negative values at night are no power.
        solar=total(max(0,power(address)) for address in profile.solar)
        ac=total(map(power,profile.ac))
        grid=total(-power(address)/(10 if profile.wide else 1) for address in profile.grid)
        volts,soc=data[profile.voltage],data[profile.soc]
        connected=data[profile.connected] not in DISCONNECTED
        # A 0 may be an empty answer.
        self.disconnected=not connected and data[profile.connected]>0
        self.empty=0 if connected and volts and soc else self.empty+1
        if 0<self.empty<=EMPTY_READS: self.unread('measurements',profile.soc)
        if not connected: return None,None,None,solar,ac,grid
        return (bounded(soc,0,100),volts/10 if 0<volts<=LARGEST_VOLTAGE else None,
                total([-power(profile.battery)]),solar,ac,grid)

    def status(self,now):
        """Ask for an outage, a fault and a second battery; returns the supply, None before the device has told any.

        An answer without content or a fault changes nothing, but does not count as a new report either. An outage has
        a word of its own, which every other state would show as well: without it, the last report still holds."""
        if not self.profile.status: return None
        words=self.optional(self.holdings,STATUS,4,'measurements')
        if words is not None and any(words):
            self.fault=bool(words[0]&FAULT)
            if (words[2]|words[3])&1: self.supply=PowerSupplyReading('backup',now)
            elif words[0]&(OPERATION|FAULT)==OPERATION: self.supply=PowerSupplyReading('grid',now)
            elif not self.fault and self.supply is not None and self.supply.mode=='grid':
                self.supply=replace(self.supply,sample=now)
        self.second=self.second or (self.optional(self.holdings,SECOND,1,'measurements') or [0])[0]==1
        return self.supply

    def setting(self,address):
        """A setting as the device shows it now."""
        return self.holdings(address,1,SETTINGS.get(address,'work_mode'))[0]

    def currents(self):
        """The largest charging and discharging current as set in the device (register -> 0.1 A)."""
        found={address:self.setting(address) for address in self.profile.limits}
        for address,word in found.items():
            if word>LARGEST_CURRENT:
                self.fail(SETTINGS[address],address,'Invalid battery current limit','power_limits_invalid')
        return found

    def change(self,address,word):
        """Write one setting. Its acknowledgement counts; what the device shows may lag behind."""
        self.send(address,word,SETTINGS[address])

    def remote_left(self):
        """Seconds a remote control goes on for, 0 without one. The switch alone may be on without one."""
        # With the time next to it an empty answer is told from a switch that is off.
        switch=self.optional(self.holdings,REMOTE,2,'remote_mode')
        self.remote_on=switch is not None and bool(switch[0]&1)
        if switch is None: return 0
        now=monotonic()
        self.empty_since=None if any(switch) else self.empty_since if self.empty_since is not None else now
        if self.empty_since is not None and now-self.empty_since<ZERO_S: self.unread('remote_mode',REMOTE,2)
        if not self.remote_on: return 0
        left=self.optional(self.holdings,REMAINING,1,'remote_timeout')
        if left is None: return UNKNOWN_S
        if left[0]: self.runs_out=now+left[0]
        return left[0]

    def remote_shown(self):
        """True while the device shows a remote control that goes on.

        A time of 0 with the switch on is the end only once the time before it has run out."""
        return self.remote_left()>0 or self.remote_on and monotonic()<self.runs_out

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
    # FoxESS does not say how the device keeps its settings; the power of a charge expires and is sent again.
    write_durability=WriteDurability(renewed={SETTINGS[REMOTE_POWER]:RENEW_S})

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
        # How many charges in a row have failed.
        self.failures=0
        # Battery voltage, PV power and battery power last read.
        self.volts=self.solar=self.flow=None
        # Whether the house needed power when a group last allotted none at all, and when the battery last kept to its
        # share.
        self.stopping,self.beyond=None,{}
        # Settings the device had before the first command (register -> value), None while it has them, and the device
        # they belong to; those it has acknowledged since, all it may still show, those something else has set.
        self.own=self.owner=None
        self.sent,self.shown,self.taken={},{},set()
        # When each last changed, how many changes are left, currents at 0 A for want of one, how often in a row the
        # device has refused one and when, and how often and when one was written again because it shows an earlier one.
        self.changed_at,self.changes,self.resting,self.refusals,self.repeats={},{},set(),{},{}
        # Settings whose last write got no answer: the device may have carried it out.
        self.unanswered=set()
        # The mark says that there may be limits, but not which: what the device has now may be one of them.
        self.unclear=False
        # The release has told that the mark belongs to another device, which had this address before.
        self.told=False
        # The own settings are back; they are forgotten once the device shows them.
        self.given_back=False
        self.zero_since=self.unread_since=None
        # Until then the device may show a charge that has ended, at first one from before a restart of Home Assistant;
        # whether it has acknowledged the end and when, when the charge ends on its own at the latest, and whether the
        # device has shown it.
        self.leftover_until,self.stopped=monotonic()+SETTLE_S,False
        self.stopped_at=self.ends_at=0
        self.visible=True
        # A charge has ended on its own: its switch is still on.
        self.left_on=False
        # The device has counted down the time of a charge at some time.
        self.counted=False
        # The powers of a charge that the device may show, once it is known whether some are from before a restart.
        self.powers=None
        self._forget_charge()
        # How and since when the battery power does not follow the command, and whether it was sent once more for that.
        self.repeated=False
        self.falling=Falling()

    def _forget_charge(self):
        """No charge from the grid (any more)."""
        # Battery power it is to reach and the share taken from the grid; when that was acknowledged, None while it is
        # not, and when the charge ends unless it is renewed; False when the device has refused the start. Whether it
        # has acknowledged the start; the power it has to show before that, and when that was sent.
        self.target=self.charging=self.renewed_at=None
        self.expires,self.started=0,True
        self.switched,self.armed,self.armed_at=False,None,0
        # The proof that it would end: the time last shown, whether it has fallen since the power was last sent, for how
        # long it was not seen to and when it was last looked at.
        self.left,self.fell,self.unproven,self.looked_at=0,False,0,0
        # Since when the device shows the power of something else, or far too long a time.
        self.foreign_since=self.long_since=None
        self.deviation=(None,0)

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
        # A command after a failed reading asks again.
        self.volts=self.solar=self.flow=None
        connection.identity()
        profile=connection.profile
        supply=connection.status(now)
        try: soc,self.volts,watts,solar,ac,grid=connection.telemetry()
        except OSError as error: return supply_alone(self,error,supply,now)
        self.solar,self.flow=solar,watts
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
                              power_supply=supply)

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
                                    hybrid=not connection.name.startswith('AC'),
                                    grid_meter=True if grid and connection.grid else None)
        finally: self.client.close()

    def _measure(self):
        """The state and what a command needs of the measurements, when no reading has just succeeded."""
        if self.volts is not None: return
        self.connection.status(datetime.now(timezone.utc))
        _,self.volts,self.flow,self.solar,_,_=self.connection.telemetry()

    def _most(self,current):
        """Largest battery power (W) with a current of the device (0.1 A)."""
        return min(self.connection.rated_w,current/10*self.volts)

    def _refuse(self,stage,address,word,message,reason):
        """End control for what the device says; a 0 may be an empty answer and has to last."""
        if not word:
            if self.zero_since is None: self.zero_since=monotonic()
            if monotonic()-self.zero_since<ZERO_S: self.connection.unread(stage,address)
        if reason=='forcible_foreign': self.taken.add(address)
        self.connection.fail(stage,address,message,reason)

    def _check_mark(self,command):
        """Refuse a device that is not the one with the limits, unless control was taken over again after that."""
        connection=self.connection
        if self.owner is None and self.limits_held: self.owner=dict(self.held_settings)
        if self.owner and 'serial' in self.owner and connection.device.get('serial')==0:
            connection.unread('identity',SERIAL,MODEL_COUNT)
        if self.owner is None or connection.profile.limits and same_device(connection.device,self.owner): return
        if command and self.told:
            self.own,self.owner,self.given_back,self.unclear=None,None,False,False
            self._forget_charge()
            return
        self.told=not command
        connection.fail('identity',MODEL,'Another inverter answers at this address','device_identity',MODEL_COUNT)

    def _recall(self):
        """After a restart: the settings from before the first limit."""
        if self.own is not None or self.told: return
        limits=self.connection.profile.limits
        held={address:self.held_settings[SETTINGS[address]] for address in (*limits,TIMEOUT)
              if SETTINGS[address] in self.held_settings}
        if not set(limits)<=held.keys(): return
        shown={address:Shown(word,monotonic()+SETTLE_S) for address,word in held.items()}
        # What it has now is from before the restart, however long it takes until it can be given back.
        for address,known in shown.items():
            present=self.connection.setting(address)
            # Of a time its length tells whose it is.
            if address!=TIMEOUT: known.expects(present)
        self.own,self.shown=held,shown

    def _own(self,present):
        """The settings of the device without this plugin (register -> 0.1 A), at first those it has now."""
        if self.own is not None: return self.own
        for address,word in present.items():
            # Left behind by another control: the value to give back later is unknown.
            if not word: self._refuse(SETTINGS[address],address,word,'A battery current is set to 0 A','limit_zero')
        return present

    def _shown(self,address,own):
        return self.shown.setdefault(address,Shown(own))

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self.connection.identity()
        limits=self.connection.profile.limits
        if not limits: return None
        self._measure()
        if not self.volts: return None
        self._recall()
        own=self._own(self.connection.currents())
        return tuple(self._most(own[address]) for address in limits)

    def _watch(self,watts,soc):
        """Note since when the battery power does not follow the command."""
        kind=None
        # What is missing proves nothing: the time goes on.
        if watts is None or self.charging is None and self.own is not None and not self.volts: return
        if self.charging is not None:
            if watts>self.target+EFFECT_MARGIN_W: kind='excess'
            # A nearly full battery takes little power; that is no failure, but it does not discharge.
            elif watts<-IDLE_W or watts<min(IDLE_W,self.target/2) and (soc is None or soc<FULL_SOC): kind='idle'
        elif self.own is not None:
            # Only a lowered current is a limit.
            charge,discharge=(limit/10*self.volts if (limit:=self.sent.get(address,own))<own else LARGEST_POWER_W
                              for address,own in self.own.items() if address!=TIMEOUT)
            if not -discharge-EFFECT_MARGIN_W<=watts<=charge+EFFECT_MARGIN_W: kind='excess'
        if self.deviation[0]!=kind:
            self.deviation,self.repeated=(kind,monotonic()),False
            if kind=='excess': self.falling.start(watts)
        # Some inverters take minutes to come down.
        elif kind=='excess' and self.falling.goes_on(watts): self.deviation,self.repeated=(kind,monotonic()),False
        # Only a battery that charges as told proves that this works again, not one that is full.
        elif (kind is None and self.charging is not None and watts>=IDLE_W
              and monotonic()-self.deviation[1]>=EFFECT_S): self.failures=0

    def _deviates(self,kind,seconds):
        """True when the battery power has not followed the command for this long."""
        return self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _check_device(self):
        """Refuse a device that regulates in another way, is driven by something else or cannot follow."""
        connection=self.connection
        if connection.fault: connection.fail('storage_state',STATUS,'The inverter reports a fault','storage_fault')
        if connection.second:
            connection.fail('power_limits',SECOND,'Only read with a second battery','control_unsupported')
        register,self_consumption=connection.profile.mode
        mode=connection.setting(register)
        if mode!=self_consumption:
            self._refuse('work_mode',register,mode,'The inverter is not in self-consumption','storage_mode')
        self._end_former_charge()

    def _end_former_charge(self):
        """End a charge from before a restart; a remote control of something else is refused."""
        connection=self.connection
        if not connection.profile.remote or self.charging is not None: return
        left=connection.remote_left()
        now=monotonic()
        # The mark counts until the device has acknowledged an end, however long that takes after a restart.
        marked=bool(self.limits_held) and SETTINGS[REMOTE] in self.held_settings
        former=marked or self.limits_held is None and now<self.leftover_until
        if self.stopped and now>=self.leftover_until: marked=former=self._remember_charge(False)
        if self.powers is None: self.powers=Shown(0,now+SETTLE_S if former else 0)
        if left:
            power=connection.remote_power()
            # An own charge takes power from the grid. Its time proves nothing: something else may have changed that.
            if (not former or power>0 or power and not self.powers.expects(power)
                    or left>LEASE_S and not marked): self._taken_over()
        if self.stopped:
            # One that has ended may be shown a little longer, or go on.
            if self._goes_on() and now-self.stopped_at>=RENEW_S: self._switch_off()
        # That the device shows none proves nothing: it may show the charge only later.
        elif left or marked:
            # Whether this device counts the time of a charge down is not known yet.
            if left or connection.remote_on: self.ends_at,self.visible=now+SETTLE_S,True
            self._switch_off()

    def _taken_over(self):
        """Something else uses the remote control: it is not ended, and nothing of it counts as own any more."""
        self._forget_charge()
        self._remember_charge(False)
        self.ends_at=0
        self.connection.fail('remote_mode',REMOTE_POWER,'The battery is driven by another control','forcible_foreign',2)

    def _check_power(self):
        """Nothing else may have set the power of a charge; the command stays unconfirmed while it looks like that."""
        power=self.connection.remote_power()
        if self.powers.expects(power):
            # A 0 may be an empty answer.
            if power: self.foreign_since=None
            return power
        now=monotonic()
        if self.foreign_since is None: self.foreign_since=now
        if now-self.foreign_since>=DOUBT_S: self._taken_over()
        self.connection.fail('remote_mode',REMOTE_POWER,'The inverter does not show the commanded power',
                             'readback_mismatch',2)

    def _remember_charge(self,running):
        """Keep in the mark whether a charge may be one of this plugin, for a restart of Home Assistant."""
        if self.limits_held:
            settings={key:value for key,value in self.held_settings.items() if key!=SETTINGS[REMOTE]}
            self.hold_limits(True,{**settings,**({SETTINGS[REMOTE]:1} if running else {})})
        return running

    def _switch_off(self,refusable=False):
        """End a charge. Refused, it goes on: only a device that has not even started one may do that."""
        now=monotonic()
        self.leftover_until,self.stopped,self.stopped_at=now+SETTLE_S,False,now
        try: self.connection.change(REMOTE,0)
        except ModbusError as error:
            if not refusable or not refused(error): raise
        self.stopped,self.left_on=True,False

    def _goes_on(self):
        """True while a charge that was ended may still run: the device shows it, and its time is not over."""
        if monotonic()>=self.ends_at: return False
        shown=self.connection.remote_shown()
        # Nothing shown proves the end only once the charge was shown: it may be from before.
        if self.visible and not shown: self.ends_at=0
        self.visible=self.visible or shown
        return self.ends_at>0

    def _lapse(self):
        """A charge that was not renewed in time has ended on its own, if the device counts its time down."""
        if self.charging is None or not self.counted or monotonic()<self.expires: return
        self.leftover_until,self.stopped,self.left_on=self.expires+SETTLE_S,True,True
        self._forget_charge()

    def _current(self,watts,own):
        """The current (0.1 A) for a power, never above that of the device."""
        return own if watts>=OPEN_SHARE*self._most(own) else min(own,floor(watts/self.volts*10))

    def _set(self,address,word):
        """Write one setting; without an answer the device may have either value and it is sent again."""
        before=self.sent.pop(address,None)
        try: self.shown[address].send(word,lambda: self.connection.change(address,word))
        except OSError as error:
            if not refused(error):
                self.changed_at[address]=monotonic()
                self.unanswered.add(address)
            elif before is not None: self.sent[address]=before
            raise
        self.sent[address],self.changed_at[address]=word,monotonic()
        self.unanswered.discard(address)

    def _arrived(self,address,present):
        """Take a write without an answer for acknowledged once the device shows it: it is not sent again then."""
        self.shown[address].looked=present
        if address in self.unanswered and self.shown[address].confirms(present):
            self.sent[address]=present
            self.unanswered.discard(address)

    def _next(self,address,word,own,urgent,shared):
        """The current to send now for a wish, or None to leave it."""
        before=self.sent.get(address)
        # Sent without an answer or effect, or from before a restart.
        if before is None: return word
        if word==before: return None
        # A block is never late, nor is the way to a charge from the grid.
        if not word or urgent: return word
        now=monotonic()
        count,refused_at=self.refusals.get(address,(0,-inf))
        if (abs(word-before)<CURRENT_STEP and word!=own and before
                # A share of a group is opened for good.
                or not (shared and word==own) and now-self.changed_at.get(address,-inf)<CURRENT_PAUSE_S
                # Only for more: less never waits for a refusal.
                or word>before and now-refused_at<min(CURRENT_PAUSE_S,count*REFUSED_STEP_S)): return None
        # Without a change left the limit stays; one of more than twice the wish makes way for a rest.
        return word if self._left(self._kind(address))>=1 else None if word>=before/2 else 0

    def _allotted(self,command,own):
        """The currents for a share of a group (register -> 0.1 A), None to leave one as it is.

        A group hands out what the house needs or has left at the moment, so one direction always gets nothing. That is
        no limit of the plan: to follow it would hold the battery back after every change, and cost writes."""
        need,flow=command.net_demand_w,self.flow or 0
        # A group stops all its storages before another direction, and sends the new one at once. To stay stopped it
        # says so twice.
        stop=None if command.charge_w or command.discharge_w else need>0
        held,self.stopping=stop is None or stop==self.stopping,stop
        charge,discharge=self.connection.profile.limits
        return {charge: self._allot(charge,command.charge_w,own[charge],flow,held and need<0),
                discharge: self._allot(discharge,command.discharge_w,own[discharge],-flow,
                                       held and need>0 or command.mode=='block_discharge',
                                       command.discharge_w<need-1)}

    def _allot(self,address,share,own,flow,blocked,limited=False):
        before,word,now=self.sent.get(address),self._current(share,own),monotonic()
        if flow<=share+EFFECT_MARGIN_W: self.beyond[address]=now
        kept=self.beyond.setdefault(address,now)
        if not share: return 0 if blocked else None
        if limited: return word
        if not before or before<=word-CURRENT_STEP: return own
        # The battery takes the share of another one. The last change is kept for the way back.
        far=now-kept>=SHARE_S and self._left(self._kind(address))>=2
        return word if far else None

    def _kind(self,address):
        """The end of a block has changes of its own: limits must not use them up."""
        return address,self.sent.get(address)!=0 or address in self.resting

    def _left(self,kind):
        left,since=self.changes.get(kind,(CHANGES,0))
        return min(CHANGES,left+(monotonic()-since)/CHANGE_S)

    def _remember(self,own):
        """Keep what the device had before the first change, or before a charge that changes no current."""
        if self.own is None: self.own,self.unclear=dict(own),bool(self.limits_held) and not self.told
        # While the mark does not say which limits there may be, these values may be some and are not kept.
        if self.limits_held is False or self.limits_held and self.told:
            self.connection.verify()
            self.owner,self.told={key:value for key,value in self.connection.device.items() if value},False
            self._mark({SETTINGS[key]:value for key,value in own.items()})
        self.given_back=False

    def _mark(self,settings):
        self.hold_limits(True,{**settings,**(self.owner or {})})

    def _check_currents(self,present,own):
        """Refuse currents that something else has set."""
        for address,word in present.items():
            if not self._shown(address,own[address]).expects(word):
                self._refuse(SETTINGS[address],address,word,'Another control changed the current','forcible_foreign')
            self.taken.discard(address)
            self._arrived(address,word)
            if self._not_carried_out(address,word): self.sent.pop(address,None)
        self.zero_since=None

    def _limit(self,wanted,own,urgent,shared):
        """Set the currents (register -> 0.1 A, None: as it is) as far as they are worth a write."""
        client=self.client
        # A blocked discharge matters most.
        for address,wish in reversed(wanted.items()):
            if wish is None: continue
            if not wish: self.resting.discard(address)
            word=self._next(address,wish,own[address],urgent,shared)
            if word is None: continue
            self._remember(own)
            before,kind=self.sent.get(address,own[address]),self._kind(address)
            opened,error=client.opened,None
            try: self._set(address,word)
            except OSError as failure: error=failure
            if error is not None and refused(error):
                # Full, empty or cold the battery takes nothing, and a device may refuse any limit then: that changes
                # nothing at the moment, and the next command sends it again.
                if word<before and self._rests(address): continue
                # A device that does not take more at the moment is asked again later, but charges little until then.
                if word<before or urgent: raise error
                self.refusals[address]=self.refusals.get(address,(0,0))[0]+1,monotonic()
                continue
            # On a connection that broke, the transport has sent it twice. A block is never short of changes.
            if word: self.changes[kind]=self._left(kind)-(2 if client.opened>opened else 1),monotonic()
            elif wish: self.resting.add(address)
            if error is not None: raise error
            self.refusals.pop(address,None)

    def _rests(self,address):
        """True while the battery takes nothing in the direction of this current; it is measured anew for that."""
        flow=self.connection.telemetry()[2]
        if flow is None: return False
        return (flow if address==self.connection.profile.limits[0] else -flow)<=IDLE_W

    def _give_back(self):
        """Write back what the device had before; its last acknowledgement counts, not what it shows."""
        refusal=None
        for address in self.connection.profile.limits:
            word=self.own[address]
            if address in self.taken or self.sent.get(address)==word: continue
            shown,present=self._shown(address,word),self.connection.setting(address)
            # What something else has changed meanwhile stays.
            if present and not shown.expects(present):
                self.taken.add(address)
                continue
            self._arrived(address,present)
            if self.sent.get(address)==word: continue
            self.repeats.pop(address,None)
            try: self._return(address,word)
            except ModbusError as error:
                if not refused(error): raise
                refusal=error
        # The mark stays, and the release is tried again.
        if refusal is not None: raise refusal
        self.given_back=True
        self._settle()

    def _return(self,address,word):
        """Write one own setting back to the device it belongs to."""
        self.connection.verify()
        self._check_mark(command=False)
        self._set(address,word)

    def _not_carried_out(self,address,present):
        """True when a setting is to be written again: the device goes on showing an earlier one."""
        if not self.shown[address].late(present):
            if present==self.sent.get(address): self.repeats.pop(address,None)
            return False
        count,at=self.repeats.get(address,(0,-inf))
        if monotonic()-at<(SETTLE_S if count<REPEATS else LATE_S): return False
        self.repeats[address]=(count+1,monotonic())
        return True

    def _note(self,now):
        """One notice while a setting stays without effect, cannot be read back or may be a limit left behind."""
        failing=(self.unclear or any(count>=REPEATS for count,_ in self.repeats.values())
                 or self.unread_since is not None and monotonic()-self.unread_since>=UNREAD_S)
        error=HardwareAPIError('The inverter does not show the currents it was given',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _settle(self):
        """Forget the own settings once the device shows them; until then a limit could pass for one of them."""
        if (own:=self.own.get(TIMEOUT)) and TIMEOUT not in self.taken:
            kept=self.sent.get(TIMEOUT)!=own
            # A charge still shown would pass for a foreign one after a restart, and with its time now set anew it, or
            # that of something else, would go on for longer.
            if (kept or monotonic()<self.leftover_until) and self.connection.remote_left(): return
            if kept:
                present=self.connection.setting(TIMEOUT)
                # Such a short time is an own one, however late after a restart the device shows it.
                if self._shown(TIMEOUT,own).expects(present) or not present or present in LEASES:
                    return self._return(TIMEOUT,own)
                self.taken.add(TIMEOUT)
        for address,word in self.own.items():
            if address in self.taken: continue
            shown,present=self._shown(address,word),self.connection.setting(address)
            # The user has set another one, or the device shows the own one, and not only from before the last limit.
            if present and not shown.expects(present) or present==word and shown.settled(): continue
            # Only these few times: later it may be the user who has set it.
            before=self.repeats.get(address,(0,-inf))
            if before[0]<REPEATS and self._not_carried_out(address,present):
                try: self._return(address,word)
                except ModbusError as error:
                    # A refused one was none of them: the device still has the limit.
                    if refused(error): self.repeats[address]=before
                    raise
            return
        self.own=self.owner=None
        self.given_back=False
        self.taken.clear()
        self.repeats.clear()
        if self.limits_held: self.hold_limits(False)

    def _prepare(self,watts,own,shared):
        """The power to take from the grid; nothing else is changed before a charge would end on its own.

        None: a storage of a group waits with its battery held. Refused, control would release the whole group, and
        the next attempt would start from the beginning."""
        if self.charging is not None and (self._deviates('idle',START_S) or self._deviates('excess',EFFECT_S)):
            self._give_up_charging('The battery does not follow the charging command')
        power=self._share(watts)
        # Without an answer the device may have ended the charge, also if it is not seen to count.
        if monotonic()>=self.expires: self.renewed_at=None
        if power<STEP_W or self.renewed_at is not None: return power
        self._remember(own)
        # Nothing is charged yet: control goes on with the held battery.
        if self._shortened(): return power
        if shared: return None
        raise GridChargeUnavailable('The device does not show yet that a charge would end')

    def _charge(self,watts,power,shared):
        """Charge the battery with ``watts``, ``power`` of it from the grid."""
        # Without a share of the grid the inverter charges from PV on its own.
        if power<STEP_W: return self._stop_charging()
        self.target=watts
        if self.charging is not None:
            age=inf if self.renewed_at is None else monotonic()-self.renewed_at
            # An import limit may be what asks for less; more has to be worth a write.
            due=(power<self.charging or power-self.charging>=STEP_W or age>=(RENEW_S if self.fell else PROOF_S))
            if due or not self.fell: self._check_charge()
            if not due: return
        if self.renewed_at is None and (not self.switched or monotonic()>=self.expires):
            # The switch makes the power count that the device has: at first it has to show that this is the one meant.
            if not self._armed(power):
                if shared: return
                raise GridChargeUnavailable('The device does not show the power of the charge yet')
            self._start()
        self._order(power)
        # What the device counts down from; whether it does is seen until the next power.
        self.left=self.connection.holdings(REMAINING,1,'remote_timeout')[0]
        self.visible=self.visible or bool(self.connection.holdings(REMOTE,1,'remote_mode')[0]&1)

    def _share(self,watts):
        """The power to take from the grid."""
        if self.solar is not None: return floor(min(watts-self.solar,self.connection.rated_w))
        # Without the PV power a charge is neither started nor raised.
        if self.charging is None: self.connection.unread('measurements',self.connection.profile.solar[0])
        return floor(min(watts,self.charging))

    def _start(self):
        """Switch the remote control on, also again after a lost answer."""
        # From here on the device may charge, even if an answer gets lost.
        self._remember_charge(True)
        if self.charging is None: self.looked_at,self.deviation=monotonic(),(None,monotonic())
        # One sent before without an answer may be running.
        running=self.charging is not None and self.started
        self.charging,self.started,self.expires=-self.armed,True,monotonic()+LEASE_S
        self.visible,self.connection.runs_out=False,inf
        try: self.connection.change(REMOTE,1)
        except OSError as error:
            self.started=running or not refused(error)
            raise
        self.switched,self.armed=True,None

    def _armed(self,power):
        """True once the device shows the power a charge starts with, which is only sent anew for less."""
        connection,now=self.connection,monotonic()
        shown=connection.remote_power()
        # Not asked for a while.
        if self.charging is None and now-self.looked_at>=LEASE_S: self.armed=None
        self.looked_at=now
        if self.armed is None or -self.armed-power>=STEP_W:
            # With the switch on, e.g. from a charge that has ended on its own, the power would start the charge.
            if connection.remote_on or self.left_on if self.charging is None else now>=self.expires:
                self._switch_off()
            self.armed,watts=None,self.powers.new(-power,1)
            self.powers.send(watts,lambda: connection.set_power(watts))
            self.armed,self.armed_at=watts,now
            shown=connection.remote_power()
        if shown==self.armed: return True
        if now-self.armed_at>=SETTLE_S:
            self._give_up_charging('The device does not take over the power of the charge')
        return False

    def _order(self,power):
        """Send the power of a charge, which starts its time anew."""
        # Without an answer the device may have either power, and it is sent again.
        self.renewed_at,self.expires=None,monotonic()+LEASE_S
        self.powers.send(-power,lambda: self.connection.set_power(-power))
        self.charging,self.renewed_at,self.fell=power,monotonic(),False

    def _shortened(self):
        """True once the remote control ends soon: set to an hour it would go on that long without Home Assistant."""
        if TIMEOUT not in self.own:
            seconds=self.connection.setting(TIMEOUT)
            if not seconds: self._give_up_charging('The device does not say how long a charge lasts')
            self.own[TIMEOUT]=self.sent[TIMEOUT]=seconds
            if self.limits_held and not self.unclear:
                self.hold_limits(True,{**self.held_settings,SETTINGS[TIMEOUT]:seconds})
        shown,present=self._shown(TIMEOUT,self.own[TIMEOUT]),self.connection.setting(TIMEOUT)
        shown.expects(present)
        self._arrived(TIMEOUT,present)
        if self.sent.get(TIMEOUT) not in LEASES:
            self._set(TIMEOUT,shown.new(LEASE_S,-1))
            present=self.connection.setting(TIMEOUT)
        # Acknowledged is not carried out: the device has to show it.
        if present==self.sent[TIMEOUT]: return True
        if monotonic()-self.changed_at[TIMEOUT]>=SETTLE_S:
            self.sent.pop(TIMEOUT)
            self._give_up_charging('The device does not take over how long a charge lasts')
        return False

    def _check_charge(self):
        """The device has to count down the time of a charge, and nothing else may set its power."""
        connection,now=self.connection,monotonic()
        if self.powers.late(self._check_power()):
            self._give_up_charging('The device does not take over the power of the charge')
        left,before=connection.holdings(REMAINING,1,'remote_timeout')[0],self.left
        if 0<left<before<=LEASE_S:
            self.fell=self.counted=True
            self.unproven=0
        elif not self.fell:
            # All the time counts, also after a lost answer, but a gap no longer than a charge lasts.
            self.unproven+=min(now-self.looked_at,LEASE_S)
        self.left,self.looked_at=left or before,now
        if left>LEASE_S: self.long_since=now if self.long_since is None else self.long_since
        # An empty answer proves nothing.
        elif left: self.long_since=None
        long=self.long_since is not None and now-self.long_since>=DOUBT_S
        stuck=before>0 and self.unproven>=STUCK_S
        if not long and not stuck and self.unproven<SETTLE_S: return
        # Something else may have set a longer time. The charge has the own power all the same and is ended.
        changed=long and (present:=connection.setting(TIMEOUT)) and not self.shown[TIMEOUT].expects(present)
        # Not tried again: it would go on charging if Home Assistant failed during the attempt.
        if stuck or long and not self.counted and not changed: self.grid_charge=False
        self._give_up_charging('The device would not end the charge on its own')

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt."""
        # First of all: even if the device refuses to end this one, no further power is sent.
        self.failures+=1
        self.retry_at=monotonic()+(RETRY_S if self.failures<ATTEMPTS else LATE_S)
        self._stop_charging()
        raise GridChargeUnavailable(message)

    def _stop_charging(self):
        """End a charge of this plugin."""
        if self.charging is None: return
        # Without an answer it does not count as running any more.
        self.renewed_at,self.switched=None,False
        # Without a charge the device may hold no power.
        if monotonic()>=self.expires: self.powers.allow(0)
        self._check_power()
        # Its time ends it only if the device is known to count that down. One it goes on showing is running then.
        self.ends_at=self.expires if self.counted or not self.visible else monotonic()+SETTLE_S
        self._switch_off(refusable=not self.started)
        self._forget_charge()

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
        self._check_mark(command=True)
        self._recall()
        self._lapse()
        # Every command looks at all of this anew before it writes anything.
        self._measure()
        self._check_device()
        if not charging: self._stop_charging()
        if not self.volts:
            # Both may come back on their own.
            if connection.disconnected:
                connection.fail('battery',profile.connected,'The battery is not connected','storage_fault')
            connection.unread('battery_voltage',profile.voltage)
        present=connection.currents()
        own=self._own(present)
        if self.own is None: self.sent,self.shown=dict(own),{}
        self._check_currents(present,own)
        charge,discharge=profile.limits
        blocked=command.mode=='block_discharge'
        shared=command.net_demand_w is not None
        wanted=self._allotted(command,own) if shared and not charging else {
            charge:own[charge] if charging else self._current(command.charge_w,own[charge]),
            discharge:0 if blocked else self._current(command.discharge_w,own[discharge])}
        if not charging and self._deviates('excess',EFFECT_S):
            if self._deviates('excess',2*EFFECT_S):
                connection.fail('power_limits',profile.battery,'The battery power stays beyond the limits',
                                'readback_mismatch')
            if not self.repeated: self.sent,self.repeated={},True
        watts=min(command.charge_w,own[charge]/10*self.volts)
        power=self._prepare(watts,own,shared) if charging else 0
        self._limit(wanted,own,charging,shared)
        if power is None: return
        if charging: return self._charge(watts,power,shared)
        if self.own is not None and all(self.sent.get(address)==own[address] for address in profile.limits):
            self._give_back()

    @plugin_operation('release')
    def _release(self,states):
        """Back to the inverter's own regulation; without a command of this plugin nothing is written."""
        self.zero_since=None
        returned=self.given_back or self.own is None and self.limits_held is False
        if self.charging is None and returned and monotonic()>=self.ends_at: return
        connection=self.connection
        connection.verify()
        self._check_mark(command=False)
        self._recall()
        self._lapse()
        # First the charge: its time would start anew with the one from before.
        try:
            self._stop_charging()
            self._end_former_charge()
        except ModbusError as error:
            if error.reason!='forcible_foreign': raise
        if not returned:
            if self.own is None:
                connection.fail('power_limits',MODEL,'Unknown which limits are still set','power_limits_invalid')
            self._give_back()
        # An acknowledgement alone does not prove the end.
        if self._goes_on():
            connection.fail('remote_mode',REMOTE,'The inverter still shows the charge','readback_mismatch')


PLUGINS=(FoxessModbus,)
