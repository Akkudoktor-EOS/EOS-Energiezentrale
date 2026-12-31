"""Marstek Venus storages (E, C, D, A) over Modbus TCP.

Registers follow the protocol of the Duravolt storage, which is built like the Venus E (maker's document), the
templates of evcc (https://github.com/evcc-io/evcc) and the register lists of ViperRNMC/marstek_venus_modbus and
sphings79/marstek-modbus-suite, all three under the MIT licence. They are holding registers, numbers of 32 bits
have their high word first, and the storage counts power it gives off as positive.

Control (off by default) leaves self-consumption to the storage and only sets its two limits for charging and
discharging. The storage keeps them for good, and the one for discharging is also the power class chosen in the
maker's app, e.g. 800 W for a storage at a socket. The user therefore enters the greatest powers, a lower limit
found in the storage counts as the user's as well, and nothing above either is written, also not by the release.
If Home Assistant fails, the last limits stay in effect until it runs again.

Charging from the grid (off by default as well) is a forced command without a documented time limit: if Home
Assistant fails meanwhile, the storage may go on charging until it is full.
"""
from dataclasses import dataclass
from math import floor
from time import monotonic
from zlib import crc32

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError, register_value
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, GridChargeUnavailable, HardwareAPIError, Measurement, PluginField,
    PluginInfo, PluginParameterError, bounded, parameters, plugin_operation, report_plugin_read,
)

DEVICE_NAME, NAME_WORDS = 31000, 10
# PV inputs of the models D and A, each in 0.1 W.
PV_INPUTS, PV_COUNT, UNSET = 30037, 4, 0xFFFF
MAX_CHARGE, MAX_DISCHARGE = 44002, 44003
LIMITS = (MAX_CHARGE, MAX_DISCHARGE)
WHERE = (MAX_CHARGE, len(LIMITS))
# Remote control, its command and charging power; the working mode chosen in the app.
REMOTE, COMMAND, CHARGE_POWER, WORK_MODE = 42000, 42010, 42020, 43000
REMOTE_ON, REMOTE_OFF = 0x55AA, 0x55BB
STOP, CHARGE, DISCHARGE = 0, 1, 2
# Remembered instead of a command after the values with the mark of the storage were lost: it may be charging.
UNKNOWN = -1
# The third one is manual. It may also be left from the remote control, unlike the one for trading, which the app calls
# AI on newer models: that is always the user's choice.
SELF_CONSUMPTION, TRADING = 1, 2
# Names of the settings in the write monitor, and in the values remembered for the release.
SETTINGS = {MAX_CHARGE:'max_charge_power',MAX_DISCHARGE:'max_discharge_power',REMOTE:'remote_mode',
            COMMAND:'forcible_command',CHARGE_POWER:'forcible_charge_power',WORK_MODE:'operating_mode'}
# Besides them, a fingerprint of the Bluetooth address is remembered: which storage is to be released.
DEVICE, MAC_WORDS = 'device', 6

# Power classes of the app. A limit of this plugin never has such a value, so a class found in the storage is
# always the user's choice; the lowest one is what every storage at a socket may do.
CLASSES = (800, 2200, 2500)
SOCKET_W = min(CLASSES)
LOWEST_W, HIGHEST_READING_W = 50, 10000
# Limits are multiples of 50 W; smaller changes than 100 W are not worth a write.
GRID_W, STEP_W = 50, 100
# The storage keeps its limits in permanent memory. Lowering one is never put off, raising one waits this long
# after the last raise, and after this many writes of one limit in 24 hours the battery rests instead.
RAISE_S, DAY_S, DAY_WRITES = 300, 86400, 100
SETTINGS_MAX_AGE_S = 60
# Until then a written value may still be shown as before. A limit that is not shown by then is written again, this
# often in a row, then reported and, while control is on, written again only after LATE_S.
SETTLE_S, REPEATS, LATE_S = 120, 3, 21600
# A refused raise is tried again with the next command, and after each further refusal this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# A setting of 0 may be meant, but is also in an empty answer: it counts when it is seen this often in a row, but never
# as proof that the storage is given back.
DOUBTS = 3
# Beyond a limit for longer, by more than this margin (at a limit of 0 by more than IDLE_W), the limit is sent once
# more, then reported.
REPEAT_S, EFFECT_S = 75, 150
EFFECT_MARGIN_W = 300
# Some storages end a forced charge by themselves: it is started again, but only this often in a row.
RESTART_S, STABLE_S, RESTARTS = 60, 300, 3
# A charge without effect is given up, tried again after a pause, but only this often in a row.
START_S, RETRY_S, ATTEMPTS = 180, 900, 3
# A release that cannot be read back is reported after this long.
UNREAD_S = 1800
IDLE_W, FULL_SOC = 100, 95


@dataclass(frozen=True)
class Model:
    """Where a model keeps its measurements, and the greatest power it may be given."""
    #: How the device name starts; '': a name of its own, unlike the newer models.
    name: str
    soc: int
    soc_scale: float
    #: First register and number of words of the AC power.
    ac: tuple
    highest_w: int
    #: First register of its Bluetooth address.
    mac: int = 30304
    pv: bool = False
    #: The limits can be read; other models show 0 for them.
    shows_limits: bool = True


NEW_NAMES = 'VNS'
MODELS = {
    'venus_e3': Model('VNSE3', 34002, .1, (30006,1), 2500),
    'venus_e': Model('', 32104, 1, (32202,2), 2500, mac=30402),
    'venus_d': Model('VNSD', 32104, 1, (30006,1), 2200, pv=True, shows_limits=False),
    'venus_a': Model('VNSA', 32104, 1, (30006,1), 1200, pv=True, shows_limits=False),
}


class MarstekConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__({**values,'grid_meter_enabled':False})
        self.model=MODELS[values['device_model']]
        # What the storage said that it is, and a fingerprint of it that no other one has (None: not told).
        self.known=self.device=None
        self.shown=self.shown_at=None
        # How often in a row the limits were read as 0.
        self.blank=0
        # Whether the storage has shown its remote control; that is never 0 then.
        self.tells_remote=False

    def identify(self):
        self.shown=None
        words=self.holdings(DEVICE_NAME,NAME_WORDS,'identity')
        if not any(words): self.unread('identity',DEVICE_NAME,NAME_WORDS)
        name=b''.join(word.to_bytes(2,'big') for word in words).split(b'\0')[0].decode('ascii','replace').strip()
        fits=name.startswith(self.model.name) if self.model.name else (
            name.isascii() and name.isprintable() and not name.startswith(NEW_NAMES))
        if not name or not fits:
            self.fail('identity',DEVICE_NAME,'Expected the chosen Marstek model','device_identity',NAME_WORDS)
        self.device=self._fingerprint()
        # What was seen of the same storage before goes on to count.
        if (name,self.device)!=self.known: self.known,self.blank,self.tells_remote=(name,self.device),0,False

    def _fingerprint(self):
        try: words=self.optional(self.holdings,self.model.mac,MAC_WORDS,'identity')
        except OSError:
            # Some firmware answers in a broken way when it does not have a register.
            self.diagnostics['failure']=words=None
        return crc32(b''.join(word.to_bytes(2,'big') for word in words)) if words and any(words) else None

    def confirm(self):
        """Before anything is written: which storage answers right now; ``identity`` alone may be some minutes old. The
        limits are read again as well."""
        self.identified=None
        self.identity()

    def read(self):
        """State of charge, AC power (output positive) and power of the own PV inputs."""
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        model=self.model
        level=self.holdings(model.soc,1,'telemetry')[0]
        # The storage keeps a reserve of more than 10 %.
        if not level: self.unread('telemetry',model.soc)
        soc=bounded(round(level*model.soc_scale,1),0,100)
        ac=bounded(register_value(self.holdings(*model.ac,'telemetry')),-HIGHEST_READING_W,HIGHEST_READING_W)
        solar=0
        if model.pv:
            inputs=self.holdings(PV_INPUTS,PV_COUNT,'solar')
            solar=None if UNSET in inputs else bounded(sum(inputs)/10,0,HIGHEST_READING_W)
        if soc is None: self.problem('battery_soc',model.soc,reason='out_of_range')
        if solar is None: self.problem('solar',PV_INPUTS,PV_COUNT,45,'out_of_range')
        if ac is None and model.pv: self.problem('inverter_ac',*model.ac,reason='out_of_range')
        if ac is None or solar is None:
            for key in ('battery_charge','battery_discharge'): self.problem(key,*model.ac,reason='out_of_range')
        return soc,ac,solar

    def limits(self):
        """The two limits as the storage shows them, 0 where it does not say; asked again after a while."""
        if self.shown is None or monotonic()-self.shown_at>=SETTINGS_MAX_AGE_S:
            words=self.optional(self.holdings,MAX_CHARGE,len(LIMITS),'power_limits') or (0,)*len(LIMITS)
            self.blank=0 if any(words) else self.blank+1
            # An empty answer is not kept where the limits can be read; those known before stand in for it.
            if self.model.shows_limits and 0<self.blank<DOUBTS: return self.shown or dict.fromkeys(LIMITS,0)
            self.shown,self.shown_at=dict(zip(LIMITS,words)),monotonic()
        return self.shown

    def setting(self,address):
        return self.holdings(address,1,SETTINGS[address])[0]

    def remote(self):
        """The remote control; asked again while it is 0, as in an empty answer."""
        for _ in range(DOUBTS):
            value=self.setting(REMOTE)
            if value:
                self.tells_remote=True
                return value
        if self.tells_remote: self.unread(SETTINGS[REMOTE],REMOTE)
        return 0

    def command(self,address,value):
        self.send(address,value,SETTINGS[address])


class MarstekModbus(BatteryDriver):
    info=PluginInfo('marstek_modbus','Marstek Venus / Modbus TCP','battery')
    configuration=connection_fields(1)[:1]+(
        PluginField('device_model','Model','choice',choices=tuple(MODELS)),
    )+connection_fields(1)[1:3]+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_max_charge_w','Greatest charging power (W)','number',required=False),
        PluginField('battery_max_discharge_w','Greatest discharging power (W)','number',required=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    #: For the discharge the control relies on, see ``_limit``.
    uses_dispatch_context=True

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=MarstekConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        model=self.connection.model
        self.measurement_keys=BatteryDriver.measurement_keys+(('solar','inverter_ac') if model.pv else ())
        self.enabled=values['remote_control']
        self.entered={}
        for address,key in zip(LIMITS,('battery_max_charge_w','battery_max_discharge_w')):
            watts=values[key]
            if watts in (None,''):
                if self.enabled: raise PluginParameterError('Control needs the powers of the battery',key)
                watts=None
            elif not LOWEST_W<=watts<=model.highest_w: raise PluginParameterError('Invalid battery power',key)
            self.entered[address]=None if watts is None else floor(watts)
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        self._begin()

    def _begin(self):
        """Nothing is known about commands to the storage at this address."""
        # Limits the storage has acknowledged; all this plugin may have left in it since it is marked; when each
        # was written last, and all writes of the last 24 hours.
        self.sent={}
        self.ours={address:set() for address in LIMITS}
        self.written_at={}
        self.writes={address:[] for address in LIMITS}
        # When a limit was raised last; until when a refused raise waits, and how often in a row it was refused;
        # limits whose user's value the storage takes.
        self.raised_at={}
        self.refusals={}
        self.returnable=set()
        # When the user's limits were written back; the mark is kept until the storage shows them.
        self.returned_at=None
        # Whether control has given the storage back, so that a later change is the user's.
        self.released=False
        # How often in a row a limit was written again because the storage does not show it, and when the release was
        # compared last.
        self.repeats=0
        self.compared_at=None
        # When self-consumption was seen last, and how often in a row something else since then.
        self.checked_at=None
        self.doubts=0
        # When the limits were asked for first, and whether those from before a restart are known.
        self.began=None
        self.known=False
        # From when the storage shows a charge that has ended no longer.
        self.settled_from=0
        # Power of the forced charge that may be in effect, when it was started and when its power was acknowledged;
        # whether the storage has acknowledged the whole start.
        self.charging=self.started_at=self.power_at=None
        self.running=False
        # Since when a start waits until the storage shows no higher power from before.
        self.waits_since=None
        # Whether the storage may be charging at a command from before a restart that is not remembered.
        self.unclear=False
        self.restarts=0
        # All charging powers sent or found before a start, and how often in a row one was sent again because the
        # storage does not show it.
        self.powers=set()
        self.resent=0
        # How often a charge was ended since the storage last showed that it is over.
        self.stops=0
        # Since when the battery does not follow, and whether the limits were sent once more for that.
        self.deviation=None
        self.repeated=False
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        self.written(SETTINGS.get(address,f'register_{address}'),words[0])

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    def close(self):
        self.client.close()

    def _read(self,states,now):
        soc,ac,solar=self.connection.read()
        power=None if None in (ac,solar) else ac-solar
        self._watch(soc,ac,power)
        self._confirm(now)
        stamp=now if power is not None else None
        measurements={key:Measurement(value,now if value is not None else None)
                      for key,value in (('solar',solar),('inverter_ac',ac)) if key in self.measurement_keys}
        return BatteryReading(soc,None if power is None else max(0,-power),None if power is None else max(0,power),
                              now if soc is not None else None,stamp,stamp,measurements)

    # The user's limits

    def _own(self):
        """The greatest limits this plugin may write (register -> W)."""
        connection,now=self.connection,monotonic()
        shown=connection.limits()
        # What is held at another storage says nothing about the limits of this one.
        same=self._same_device()
        left,remembered=self.limits_held is not False and same,self.held_settings if same else {}
        readable=connection.model.shows_limits
        if readable and not left and 0<connection.blank<DOUBTS and not any(shown.values()):
            connection.unread('power_limits',MAX_CHARGE,len(LIMITS))
        if self.began is None:
            self.began,self.known=now,not left
            self.unclear=self.limits_held is True and (SETTINGS[MAX_CHARGE] not in self.held_settings
                                                       or self.held_settings.get(SETTINGS[COMMAND])==UNKNOWN)
        if not self.known:
            # From before a restart, maybe shown late.
            for address in LIMITS: self.ours[address].add(shown[address])
            self.known=connection.shown is not None and connection.shown_at-self.began>=SETTLE_S
        own={}
        for address in LIMITS:
            held,found=remembered.get(SETTINGS[address]),shown[address]
            most=min((watts for watts in (held,self.entered[address]) if watts),default=None)
            if most is None:
                connection.fail('power_limits',address,'The user\'s limits are not known','power_limits_invalid')
            if not held and (left or readable and not found):
                # The power class may be lower than what was entered: only the lowest one is allowed for sure.
                most=min(most,max(found,SOCKET_W))
            elif found and not self._sent_before(address,found): most=min(most,found)
            own[address]=most
        if self.limits_held and same and any(remembered.get(SETTINGS[address])!=own[address] for address in LIMITS):
            self._hold(own)
        return own

    def _sent_before(self,address,found):
        """True when a limit found in the storage may be one of this plugin, which sends no power class."""
        return found not in CLASSES and any(abs(found-watts)<STEP_W for watts in self.ours[address])

    def _raised_by_user(self,address,own):
        """True when the storage shows a higher limit than the user's former one, and none of this plugin."""
        found=(self.connection.shown or {}).get(address) or 0
        return found>own[address] and not self._sent_before(address,found)

    def _same_device(self):
        """False when another storage answers than the one something is held at, as far as they have told."""
        device=self.connection.device
        return device is None or self.held_settings.get(DEVICE,device)==device

    def _confirm_device(self):
        """Ask right before something is written whether this is the storage something is held at."""
        connection=self.connection
        connection.confirm()
        if connection.device is None and DEVICE in self.held_settings:
            connection.identified=None
            connection.unread('identity',connection.model.mac,MAC_WORDS)
        return self._same_device()

    def _demand_device(self):
        """The release is only for the storage something is held at."""
        if not self._confirm_device():
            self.connection.fail('identity',self.connection.model.mac,'Another storage has this address',
                                 'device_identity',MAC_WORDS)

    def _hold(self,own):
        """Mark the storage before a command of this plugin is sent, also with a charge that may not be over yet."""
        charge={SETTINGS[COMMAND]:CHARGE} if self.stops or self._charge_left() else (
            {SETTINGS[COMMAND]:UNKNOWN} if self.unclear else {})
        self.returned_at=None
        device=self.held_settings.get(DEVICE,self.connection.device)
        self.hold_limits(True,{**{SETTINGS[address]:own[address] for address in LIMITS},**charge,
                               **({} if device is None else {DEVICE:device})})

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """The powers the user has entered, or less if the storage is set to less."""
        if not self.enabled: return None
        self.connection.identity()
        return tuple(self._own().values())

    def _confirm(self,now):
        """Compare the limits in the storage with those meant; clear the mark once the user's are back.

        An acknowledged limit may be shown late, or not be carried out: then it is written again, a few times only, and
        while control is on only by its next command. After the release any value but those of this plugin is newer, and
        the user's.
        """
        clock,returned=monotonic(),self.returned_at is not None
        since=max((*self.written_at.values(),*((self.returned_at,) if returned else ())),default=clock)
        if not self.limits_held or self._charge_left() or clock-since<SETTLE_S: return
        connection=self.connection
        # As long as control is on, only its next command writes something again.
        if not self.released and (self.stops or returned and any(
                self.ours[address] and address not in self.sent for address in LIMITS)): return
        if returned:
            if self.compared_at is not None and self.compared_at>clock-SETTINGS_MAX_AGE_S: return
            self.compared_at=clock
        try:
            if returned: self._demand_device()
            if self.stops and not self._remote_ended(now): return
            if returned and not self._no_charge_unknown(): return self._note(True,now)
            meant={address:self.held_settings.get(SETTINGS[address]) if returned else self.sent.get(address)
                   for address in LIMITS}
            if not connection.model.shows_limits:
                # Without a reading, the user's limits are sent twice.
                if not returned: return
                late=[address for address in LIMITS
                      if self.ours[address] and (not self.repeats or address not in self.sent)]
            else:
                if connection.shown is not None and connection.shown_at-since<SETTLE_S: connection.shown=None
                shown=connection.limits()
                # An empty answer confirms nothing.
                if connection.shown is None: return
                late=[address for address,watts in shown.items() if meant[address] is not None and (
                    watts!=meant[address] and self._sent_before(address,watts) if returned
                    else abs(watts-meant[address])>=STEP_W)]
                self._note(late and self.repeats>=REPEATS,now)
                if returned and not late and not any(shown.values()): connection.unread('power_limits',*WHERE)
            if late:
                # After the release only the few times: the user may have chosen that value meanwhile.
                if self.repeats<REPEATS or not self.released and clock-since>=LATE_S: self._repeat(late,meant,returned)
                return
        except OSError:
            # The measurements are complete; the settings are compared again with the next ones.
            connection.diagnostics['failure']=None
            if clock-since>=UNREAD_S: self._note(True,now)
            return
        self.repeats=0
        if returned:
            self._note(False,now)
            self._forget()
        else:
            # Shown for long enough: earlier limits of this plugin are over, and such a value is the user's from now on.
            for address,watts in self.sent.items(): self.ours[address]={watts}

    def _remote_ended(self,now):
        """True once the storage shows that a charge of this plugin is over; else it is ended again."""
        if monotonic()<self.settled_from: return False
        remote,command,power=self._forced()
        if remote!=REMOTE_ON and command!=CHARGE or self._taken_over(remote,command,power):
            self._forget_charge()
            self._note(False,now)
            return True
        self._note(self.stops>REPEATS,now)
        if self.stops<=REPEATS:
            try: self._send_stop()
            except OSError:
                self._stop_sent()
                raise
        return False

    def _forced(self):
        """Remote control, command and charging power as the storage shows them; the power only while it is on."""
        remote,command=self.connection.remote(),self.connection.setting(COMMAND)
        return remote,command,self.connection.setting(CHARGE_POWER) if remote==REMOTE_ON else 0

    def _taken_over(self,remote,command,power):
        """True when something else drives the storage, no longer the charge of this plugin.

        A power this plugin has never sent may be shown late from before a restart, else something else has set it.
        """
        if command==DISCHARGE: return True
        # The end of a charge would replace the mode the user has chosen in the app meanwhile.
        if remote!=REMOTE_ON: return self.connection.setting(WORK_MODE)==TRADING
        return bool(self.powers) and power not in (0,*self.powers) and monotonic()-self.began>=SETTLE_S

    def _no_charge_unknown(self):
        """False while the storage is charging and it is not known whether by this plugin."""
        if self.unclear:
            if self.connection.remote()==REMOTE_ON: return False
            # A charge started right before the restart may be shown late.
            if monotonic()-self.began>=SETTLE_S:
                self.unclear=False
                self._forget_charge()
        return True

    def _forget_charge(self):
        self.stops=0
        self.hold_limits(True,{key:value for key,value in self.held_settings.items() if key!=SETTINGS[COMMAND]})

    def _repeat(self,late,meant,returned):
        """Write limits again: at once after the release, else with the next command."""
        self.repeats=min(self.repeats+1,REPEATS)
        for address in late:
            if returned and self.released: self._set_limit(address,meant[address])
            elif self._writes_left(address)>0: self.sent.pop(address)

    def _note(self,failing,now):
        """One notice while a limit stays unconfirmed; it ends when it is confirmed."""
        error=HardwareAPIError('The storage goes on showing another limit',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _given_back(self):
        """The storage has acknowledged the user's limits; from now on they are to be confirmed."""
        self.returned_at=monotonic()
        self.returnable.update(self.sent)

    def _forget(self):
        """Nothing of this plugin is in the storage any more."""
        self.known=True
        self.returned_at=None
        # The user may choose another power class before control starts again.
        if self.released: self.returnable.clear()
        self.sent.clear()
        for limits in self.ours.values(): limits.clear()
        self.hold_limits(False)

    # Checking what the storage does

    def _watch(self,soc,ac,power):
        """Note since when the battery does not follow the command."""
        kind=None
        # A value that is missing says nothing about the battery.
        if self.charging is not None:
            if ac is None: return
            if ac<=-min(IDLE_W,self.charging/2): self.failures=0
            elif power is not None and power>IDLE_W: kind='idle'
            # A nearly full battery takes little power; that is no failure.
            elif soc is None: return
            elif soc<FULL_SOC: kind='idle'
        elif self.limits_held:
            if ac is None: return
            # Whether the limits also count for the own PV inputs is not documented: those are left out.
            if -ac>self._judged(MAX_CHARGE): kind='excess'
            elif power is None: return
            elif power>self._judged(MAX_DISCHARGE): kind='excess'
        if kind is None: self.deviation,self.repeated=None,False
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,monotonic())

    def _judged(self,address):
        """The power beyond which a limit of this plugin has no effect; the storage's own regulation is not judged."""
        watts=self.sent.get(address)
        if watts in (None,self.held_settings.get(SETTINGS[address])): return HIGHEST_READING_W
        return watts+(EFFECT_MARGIN_W if watts else IDLE_W)

    def _deviates(self,kind,seconds):
        """True when the battery has not followed the command for this long."""
        return self.deviation is not None and self.deviation[0]==kind and monotonic()-self.deviation[1]>=seconds

    def _check_foreign(self,fresh):
        """Refuse to command a storage that is not in self-consumption or that something else drives."""
        connection,now=self.connection,monotonic()
        if now<self.settled_from: return
        if not fresh and self.checked_at is not None and now-self.checked_at<SETTINGS_MAX_AGE_S: return
        self.checked_at=None
        if connection.remote()==REMOTE_ON:
            connection.fail(SETTINGS[REMOTE],REMOTE,'The storage is driven by another control','forcible_foreign')
        if connection.setting(WORK_MODE)==SELF_CONSUMPTION:
            self.checked_at,self.doubts=now,0
            return
        self.doubts+=1
        if self.doubts<DOUBTS: connection.unread(SETTINGS[WORK_MODE],WORK_MODE)
        connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'The storage is not in self-consumption','storage_mode')

    # Writing the limits

    def _writes_left(self,address):
        """How many times this limit may still be written within 24 hours."""
        now=monotonic()
        self.writes[address]=[at for at in self.writes[address] if now-at<DAY_S]
        return DAY_WRITES-len(self.writes[address])

    def _set_limit(self,address,watts):
        """Write one limit; without an acknowledgement it is unknown and written again by the next command."""
        before,written_at=self.sent.pop(address,None),self.written_at.get(address)
        raised=before is not None and watts>before
        now=self.written_at[address]=monotonic()
        opened=self.client.opened
        earlier=watts in self.ours[address]
        self.ours[address].add(watts)
        self.writes[address].append(now)
        # A refused raise says nothing about the next one after a lower limit.
        tries=self.refusals.pop(address,(0,0))[1]
        try: self.connection.command(address,watts)
        except ModbusError as error:
            if refused(error):
                self.writes[address].pop()
                if not earlier: self.ours[address].discard(watts)
                if before is not None: self.sent[address],self.written_at[address]=before,written_at
                if raised: self.refusals[address]=(now+min(REFUSED_MOST_S,tries*REFUSED_STEP_S),tries+1)
            raise
        finally:
            # On a connection that was closed meanwhile the request was sent twice.
            if opened!=self.client.opened: self.writes[address].append(now)
        self.sent[address]=watts
        if raised: self.raised_at[address]=now

    def _raise_waits(self,address):
        """True while a limit was raised, or refused to be raised, too recently."""
        now,raised_at=monotonic(),self.raised_at.get(address)
        return raised_at is not None and now-raised_at<RAISE_S or now<self.refusals.get(address,(0,0))[0]

    def _to_start(self,address):
        """Whether the storage does not show the user's own limit, or shows a block, before the first change."""
        if address in self.sent or self.ours[address]: return False
        if self.connection.model.shows_limits: return (self.connection.shown or {}).get(address)==0
        return address not in self.returnable

    def _start(self,address,own):
        """Write the user's own limit before the first change where that is needed.

        A block left behind, e.g. by another control, is lifted by that. And a power the storage refuses could not be
        given back later: then nothing is changed at all.
        """
        if not self._to_start(address): return
        self._hold(own)
        try: self._set_limit(address,own[address])
        except ModbusError as error:
            if not refused(error): raise
            if not any(self.ours.values()): self._forget()
            self.connection.fail(SETTINGS[address],address,'The storage refuses the power entered by the user',
                                 'power_limits_invalid')
        self.returnable.add(address)

    def _due(self,address,watts,own,repeat):
        """Whether a limit differs enough from the one in effect to be written."""
        before=self.sent.get(address)
        # Nothing of this plugin is in effect: the storage regulates within the user's own limit.
        if before is None: return bool(self.ours[address]) or watts!=own[address]
        if watts==before: return repeat and watts!=own[address]
        return abs(watts-before)>=STEP_W or watts in (0,own[address])

    def _put_off(self,address,watts,required):
        """Whether a limit cannot be raised yet. The discharge the control relies on does not wait."""
        before=self.sent.get(address)
        if before is None or watts<=before: return False
        return self._writes_left(address)<=0 or self._raise_waits(address) and not self._needed(address,required)

    def _needed(self,address,required):
        before=self.sent.get(address)
        return address==MAX_DISCHARGE and before is not None and before<required

    def _limit(self,own,wanted,*,required=0,repeat=False):
        """Set the limits (register -> W); unchanged ones and small changes are not written.

        ``required``: the discharge the control relies on as soon as the command has returned.
        """
        refusal,unmet=None,False
        for address in LIMITS:
            self._start(address,own)
            watts,before=wanted[address],self.sent.get(address)
            if not self._due(address,watts,own,repeat): continue
            raised,needed=before is not None and watts>before,self._needed(address,required)
            if self._put_off(address,watts,required):
                unmet=needed
                continue
            self._hold(own)
            try: self._set_limit(address,watts if self._writes_left(address)>0 else 0)
            except ModbusError as error:
                if not refused(error): raise
                # A refused raise leaves a lower limit in effect and is tried again; anything else is a failure.
                if not raised: refusal=error
                unmet=needed
            # The user's limits are to be sent twice again after this one.
            else: self.repeats=self.repeats if self.connection.model.shows_limits or watts==own[address] else 0
        if refusal is not None: raise refusal
        if unmet:
            self.connection.fail(SETTINGS[MAX_DISCHARGE],MAX_DISCHARGE,'The storage may not discharge as much yet',
                                 'not_acknowledged')
        if self.limits_held and self.returned_at is None and not self._to_return(own): self._given_back()

    def _to_return(self,own):
        """The limits this plugin has changed and not yet written back.

        Only an acknowledged write counts, never that the storage shows the value.
        """
        return [address for address in LIMITS if self.ours[address] and self.sent.get(address)!=own[address]]

    def _give_back(self,own):
        """Write back the user's limits, both also when one is refused."""
        # A higher one the user has chosen meanwhile stays. If it was only shown late, see ``_confirm``.
        chosen=[address for address in LIMITS if self._raised_by_user(address,own)]
        self._hold(own)
        refusal=None
        for address in self._to_return(own):
            if address in chosen: continue
            try: self._set_limit(address,own[address])
            except ModbusError as error:
                if not refused(error): raise
                refusal=error
        if refusal is not None: raise refusal
        if not self._charge_left(): self._given_back()

    @staticmethod
    def _rounded(most,watts):
        """A limit up to ``most`` that cannot be taken for a power class."""
        if watts>=most: return most
        watts=floor(watts/GRID_W)*GRID_W
        return watts-GRID_W if watts in CLASSES else watts

    # Charging from the grid

    def _charge_left(self):
        """True while a forced charge of this plugin has not been ended, also from before a restart."""
        return self.charging is not None or bool(
            not self.stops and self.limits_held and self.held_settings.get(SETTINGS[COMMAND])==CHARGE)

    def _give_up_charging(self,watts,message):
        """Control holds the charge instead until the next attempt, or until the integration is reloaded."""
        # That a battery does not take little power says nothing about more.
        if watts>EFFECT_MARGIN_W: self.failures+=1
        self.retry_at=monotonic()+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _charge(self,watts,own):
        """Charge the battery with ``watts`` from the grid."""
        if self.charging is not None and self._deviates('idle',START_S):
            self._stop_charging(own)
            self._give_up_charging(watts,'The battery does not follow the charging command')
        if self._still_charging(watts,own): return
        self._start(MAX_CHARGE,own)
        # A lower charging limit of this plugin holds back a forced charge as well.
        if self.ours[MAX_CHARGE] and self.sent.get(MAX_CHARGE,0)<watts:
            if self._writes_left(MAX_CHARGE)<=0: self._give_up_charging(watts,'The limits were written too often today')
            self._hold(own)
            self._try_to_charge(watts,own,lambda: self._set_limit(MAX_CHARGE,own[MAX_CHARGE]))
        connection,now=self.connection,monotonic()
        remote,left=connection.remote(),connection.setting(COMMAND)
        # The power left from an earlier charge, maybe from before a restart, is no sign of another control.
        self.powers.add(connection.setting(CHARGE_POWER))
        prepared=self.waits_since is not None and self.power_at is not None and self.charging==watts
        self.charging,self.started_at,self.running,self.unclear=watts,now,False,False
        self._hold(own)
        def start():
            if not prepared: self._prepare(watts,remote,left)
            # The switch must not put a higher power from before into effect. A single 0 may be an empty answer.
            if (connection.setting(CHARGE_POWER) or connection.setting(CHARGE_POWER))>watts:
                if self.waits_since is None: self.waits_since=now
                return now-self.waits_since<SETTLE_S
            connection.command(COMMAND,CHARGE)
            self.running,self.waits_since=True,None
            return True
        if not self._try_to_charge(watts,own,start):
            self._stop_charging(own)
            self._give_up_charging(watts,'The storage does not take over the charging power')

    def _prepare(self,watts,remote,left):
        """Remote control and the charging power. A command left from before must not take effect with them."""
        connection=self.connection
        if remote!=REMOTE_ON and left!=STOP:
            try: connection.command(COMMAND,STOP)
            except ModbusError as error:
                # Maybe only possible under remote control.
                if not refused(error): raise
            left=connection.setting(COMMAND)
        connection.command(REMOTE,REMOTE_ON)
        if remote!=REMOTE_ON and left!=STOP: connection.command(COMMAND,STOP)
        self._set_charging_power(watts)

    def _try_to_charge(self,watts,own,action):
        """Do a step of a charge; when the storage refuses it, the charge ends."""
        try: return action()
        except ModbusError as error:
            if not refused(error): raise
            if self._charge_left(): self._stop_charging(own,refusable=True)
            self._give_up_charging(watts,'The storage refuses to charge from the grid')

    def _set_charging_power(self,watts):
        self.power_at=None
        earlier=watts in self.powers
        self.powers.add(watts)
        try: self.connection.command(CHARGE_POWER,watts)
        except ModbusError as error:
            if refused(error) and not earlier: self.powers.discard(watts)
            raise
        self.charging,self.power_at=watts,monotonic()

    def _still_charging(self,watts,own):
        """Adjust the running charge; False when it has to be started (again)."""
        if self.charging is None: return False
        now=monotonic()
        remote,command,power=self._forced()
        if self._taken_over(remote,command,power): self._leave_charge(own)
        # An answer to the start was lost: it is sent again as a whole.
        if not self.running: return False
        late=(remote==REMOTE_ON and power not in (0,self.charging)
              and self.power_at is not None and now-self.power_at>=SETTLE_S)
        # Less is set at once: the limit of the grid connection may be the reason. A power without an answer is unknown.
        change=late or self.power_at is None or watts<self.charging or watts-self.charging>=STEP_W
        if (remote,command)==(REMOTE_ON,CHARGE):
            if now-self.started_at>=STABLE_S: self.restarts=0
            if power==self.charging: self.resent=0
            if late and self.resent>=REPEATS:
                self._stop_charging(own)
                self._give_up_charging(watts,'The storage does not take over the charging power')
            self.resent+=late
            if change:
                self._try_to_charge(watts,own,lambda: self._set_charging_power(watts))
            return True
        # Not shown yet, or ended by the storage itself.
        if now-self.started_at<RESTART_S: return not change
        self.restarts+=1
        if self.restarts>RESTARTS:
            self._stop_charging(own)
            self._give_up_charging(watts,'The storage ends a charge by itself')
        return False

    def _stop_charging(self,own,*,refusable=False):
        """Back to self-consumption after a charge of this plugin, unless something else drives the storage by now."""
        self._demand_device()
        try:
            if self._taken_over(*self._forced()): self._leave_charge(own)
        except ModbusError as error:
            # A storage that does not tell is still charging at the command of this plugin.
            if not refused(error): raise
        self.stops=0
        self._send_stop(refusable)
        self._charge_ended(own)

    def _leave_charge(self,own):
        """Something else drives the storage: nothing of a charge of this plugin is left to be ended."""
        self._forget_charge()
        self._charge_ended(own)
        self.connection.fail(SETTINGS[COMMAND],COMMAND,'The storage is driven by another control','forcible_foreign')

    def _send_stop(self,refusable=False):
        for address,value in ((COMMAND,STOP),(WORK_MODE,SELF_CONSUMPTION),(REMOTE,REMOTE_OFF)):
            try:
                # Chosen by the user meanwhile, see ``_taken_over``.
                if address==WORK_MODE and self.connection.setting(WORK_MODE)==TRADING: continue
                self.connection.command(address,value)
            except ModbusError as error:
                # A storage that has refused to charge may refuse to end it as well, unless it does charge.
                if not refusable or not refused(error): raise
                if address==COMMAND and self.connection.setting(COMMAND)==CHARGE: raise
        self._stop_sent()

    def _stop_sent(self):
        self.stops+=1
        self.settled_from=monotonic()+SETTLE_S

    def _charge_ended(self,own):
        self.charging=self.waits_since=self.deviation=None
        self.restarts=self.resent=0
        self.checked_at=None
        self._hold(own)
        if not self._to_return(own): self._given_back()

    # Commands

    @plugin_operation('apply')
    def _apply(self,command,states):
        self.released=False
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        own=self._ready()
        if not self._no_charge_unknown():
            self.connection.fail(SETTINGS[REMOTE],REMOTE,'Not known who charges the storage','not_acknowledged')
        forced,wanted=self._wanted(own,command)
        if self._charge_left() and not (forced and self.charging is not None): self._stop_charging(own)
        elif self.stops: self._remote_ended(None)
        required=command.required_discharge_w
        repeat=self._deviates('excess',REPEAT_S) and not self.repeated
        # Before anything is written, nothing of this must be known from before only.
        writes=self.charging is None if forced else any(
            self._to_start(address) or self._due(address,watts,own,repeat) and not self._put_off(address,watts,required)
            for address,watts in wanted.items())
        if writes:
            own=self._ready(fresh=True)
            forced,wanted=self._wanted(own,command)
        if self.charging is None: self._check_foreign(writes)
        if forced: return self._charge(wanted[MAX_CHARGE],own)
        self._limit(own,wanted,required=required,repeat=repeat)
        self.repeated=self.repeated or repeat
        if self._deviates('excess',EFFECT_S):
            self.connection.fail('power_limits',MAX_CHARGE,'The battery power stays beyond the limits',
                                 'readback_mismatch',len(LIMITS))

    def _ready(self,fresh=False):
        """The user's limits at the storage that has this address."""
        if fresh: self._confirm_device()
        else: self.connection.identity()
        if not self._same_device():
            # It has taken the place of another one: nothing that was sent or remembered is about it.
            self._begin()
            self.hold_limits(False)
        return self._own()

    def _wanted(self,own,command):
        """Whether the storage is to be charged from the grid, and the limits for the command."""
        charge=self._rounded(own[MAX_CHARGE],command.charge_w)
        discharge=0 if command.mode in ('block_discharge','grid_charge') else command.discharge_w
        return (command.mode=='grid_charge' and charge>=STEP_W,
                {MAX_CHARGE:charge,MAX_DISCHARGE:self._rounded(own[MAX_DISCHARGE],discharge)})

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's limits; without a command of this plugin nothing is written."""
        self.released=True
        if self.limits_held is False or self.returned_at is not None: return
        connection=self.connection
        if self.limits_held is None:
            # The remembered marks cannot be read: the limits may be the user's own, and are not touched.
            connection.fail('power_limits',MAX_CHARGE,'Unknown whether limits are still set','power_limits_invalid',
                            len(LIMITS))
        self._demand_device()
        own=self._own()
        try:
            if self._charge_left(): self._stop_charging(own)
        except ModbusError as error:
            # Taken over by another control: that stays, and is no failure of the release.
            if error.reason!='forcible_foreign': raise
        finally:
            # A charge that cannot be ended must not keep the limits from being given back.
            if self.limits_held: self._give_back(own)


PLUGINS=(MarstekModbus,)
