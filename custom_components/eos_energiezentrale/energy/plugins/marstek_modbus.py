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
Assistant fails meanwhile, the storage may go on charging until it is full. It is a sequence of its own, apart from
the limits, and every step of it starts from what the storage shows at that moment.
"""
from collections import deque
from dataclasses import dataclass
from math import ceil, floor
from time import monotonic
from typing import NamedTuple
from zlib import crc32

from ._transport.kept_settings import DEVICE, LATE_S, REPEATS, UNREAD_S, KeptSettings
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
# Remote control, its command and charging power; the working mode chosen in the app.
REMOTE, COMMAND, CHARGE_POWER, WORK_MODE = 42000, 42010, 42020, 43000
REMOTE_ON, REMOTE_OFF = 0x55AA, 0x55BB
STOP, CHARGE, DISCHARGE = 0, 1, 2
# Manual may also be left from the remote control, unlike the mode for trading, which the app calls AI on newer models:
# that is always the user's choice.
MANUAL, SELF_CONSUMPTION, TRADING = 0, 1, 2
# Names of the settings in the write monitor, and in the values remembered for the release.
SETTINGS = {MAX_CHARGE:'max_charge_power',MAX_DISCHARGE:'max_discharge_power',REMOTE:'remote_mode',
            COMMAND:'forcible_command',CHARGE_POWER:'forcible_charge_power',WORK_MODE:'operating_mode'}
MAC_WORDS = 6

# Power classes of the app. A limit of this plugin never has such a value, so a class found in the storage after a
# restart is the user's choice.
CLASSES = (800, 2200, 2500)
LOWEST_W, HIGHEST_READING_W = 50, 10000
# Limits are multiples of 50 W; smaller changes than 100 W are not worth a write.
GRID_W, STEP_W = 50, 100
# The storage keeps its limits in permanent memory. Lowering one is never put off, raising one waits this long
# after the last raise, and after this many writes of one limit in 24 hours the battery rests instead.
RAISE_S, DAY_S, DAY_WRITES = 300, 86400, 100
# A limit the storage refuses to raise is tried again this much later after each further refusal.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# A setting of 0 may be meant, but is also in an empty answer: it counts when it is read this often in a row.
DOUBTS = 3
# Answers of nothing but zeros count as empty for this long, where the storage is not known to have such values.
EMPTY_S = 120
# Power beyond a limit by which it has no effect (at a limit of 0: IDLE_W).
EFFECT_MARGIN_W, IDLE_W = 300, 100
# So long the battery may go on in the direction in which the house needs nothing, e.g. until it has followed a change.
DRIFT_S = 30
# A nearly full battery takes little power; that is no failure of a charge.
FULL_SOC = 95
# A charge without effect for longer, or ended by the storage itself before it was stable, is given up. It is tried
# again after a pause, and after this many attempts in a row only every LATE_S.
IDLE_S, STABLE_S, RETRY_S, ATTEMPTS = 180, 300, 900, 3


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
        # When it was asked for that right away last.
        self.confirmed_at=None
        # Whether the storage has shown its remote control; that is never 0 then.
        self.tells_remote=False
        # Register -> since when it has been answered with nothing but zeros.
        self.zeros={}

    def identify(self):
        words=self.holdings(DEVICE_NAME,NAME_WORDS,'identity')
        if not any(words): self.unread('identity',DEVICE_NAME,NAME_WORDS)
        name=b''.join(word.to_bytes(2,'big') for word in words).split(b'\0')[0].decode('ascii','replace').strip()
        fits=name.startswith(self.model.name) if self.model.name else (
            name.isascii() and name.isprintable() and not name.startswith(NEW_NAMES))
        if not name or not fits:
            self.fail('identity',DEVICE_NAME,'Expected the chosen Marstek model','device_identity',NAME_WORDS)
        self.device=self._fingerprint()
        # What was seen of the same storage before goes on to count.
        if (name,self.device)!=self.known: self.known,self.tells_remote=(name,self.device),False

    def _fingerprint(self):
        try: words=self.optional(self.holdings,self.model.mac,MAC_WORDS,'identity')
        except OSError:
            # Some firmware answers in a broken way when it does not have a register.
            self.diagnostics['failure']=words=None
        return crc32(b''.join(word.to_bytes(2,'big') for word in words)) if words and any(words) else None

    def confirm(self,since):
        """Before anything is written: which storage answers since ``since``; ``identity`` may be minutes old."""
        if self.confirmed_at is not None and self.confirmed_at>=since: return
        self.identified=None
        self.identity()
        self.confirmed_at=monotonic()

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

    def setting(self,address,count=1):
        """The words from ``address``; asked again while they are 0, as in an empty answer."""
        for _ in range(DOUBTS):
            words=self.holdings(address,count,SETTINGS[address])
            if any(words): break
        return words

    def doubt(self,stage,address,words):
        """Fail as for an empty answer while there have been nothing but zeros for a short time only."""
        if any(words): self.zeros.pop(address,None)
        elif monotonic()-self.zeros.setdefault(address,monotonic())<EMPTY_S: self.unread(stage,address,len(words))

    def remote(self):
        value,=self.setting(REMOTE)
        # Some storages never tell it; the others never show 0.
        if value: self.tells_remote=True
        elif self.tells_remote: self.unread(SETTINGS[REMOTE],REMOTE)
        return value

    def command(self,address,value):
        self.send(address,value,SETTINGS[address])


class MarstekLimits(KeptSettings):
    """The two limits. What is remembered are those the storage had, at most what the user has entered.

    The models D and A do not show them. What they have acknowledged counts there instead, and what they had before is
    not known: ``more`` stands for it, as for every limit above what this plugin may write.
    """
    # The block of the discharge comes first: a command ends with the first refusal.
    SETTINGS={address:SETTINGS[address] for address in (MAX_DISCHARGE,MAX_CHARGE)}
    STAGE='power_limits'
    SETTLE_S=120

    def __init__(self,driver,connection,entered):
        super().__init__(driver,connection)
        self.entered,self.more=entered,connection.model.highest_w+1
        self.RANGES=dict.fromkeys(self.SETTINGS,range(self.more+1))
        # What this plugin may have written as a limit. The app sets a class, and another power the user has entered.
        self.BLOCKS={address:frozenset(range(most or 1)).difference(CLASSES) for address,most in entered.items()}
        # Which storage the acknowledged limits belong to.
        self.told=None
        # Register -> the last limit acknowledged and how often in a row, when one was raised last, and all writes of
        # the last 24 hours.
        self.last,self.raised_at,self.writes={},{},{address:deque() for address in self.SETTINGS}
        # The limit refused last, with its register. Register -> until when a refused raise waits, and how often in a
        # row it was refused.
        self.declined,self.refusals=None,{}

    def own(self):
        """At most what the user has entered. Only a higher limit chosen in the app that the storage has stays."""
        own=super().own()
        for address,most in self.entered.items():
            chosen=self.settings and self.settings[address].sent==own[address]
            if None not in (own[address],most) and not chosen: own[address]=min(own[address],most)
        return own

    def read(self,since):
        if not self.connection.model.shows_limits: return self._acknowledged()
        words=self.connection.setting(MAX_CHARGE,2)
        shown={address:min(words[address-MAX_CHARGE],self.more) for address in self.SETTINGS}
        # While there are limits, both can only be 0 at a command of this plugin; else the answer is empty.
        if self.driver.limits_held is False or not self.settings: self.connection.doubt(self.STAGE,MAX_CHARGE,words)
        elif not any(words) and not all(setting.inherited or 0 in (setting.sent,*setting.maybe)
                                        for setting in self.settings.values()):
            self.connection.unread(self.STAGE,MAX_CHARGE,2)
        return shown

    def _acknowledged(self):
        if not self.driver.limits_held and self.told!=self.connection.device: self.settings,self.last={},{}
        self.told=self.connection.device
        shown,own={},self.own()
        for address in self.SETTINGS:
            setting=self.settings.get(address)
            if setting is None: shown[address]=self.more
            # Without an answer an earlier limit may be in effect. The user's own ones are sent twice for that reason.
            elif self.driver.limits_held and (setting.sent is None or setting.maybe and self.last[address][1]<2
                                              and setting.sent==own[address]):
                # Whatever else is not known either: any other value than the one without an answer.
                shown[address]=min(setting.maybe-{setting.sent,setting.unanswered,None},
                                   default=own[address] if setting.unanswered==0 else 0)
            else: shown[address]=setting.sent
        return shown

    def write(self,words):
        (address,word),=words.items()
        now,client=monotonic(),self.connection.client
        opened=client.opened
        self.writes[address].append(now)
        try: self.connection.command(address,word)
        except ModbusError as error:
            if refused(error):
                self.writes[address].pop()
                self.declined=address,word
            raise
        finally:
            # On a connection that was closed meanwhile the request was sent twice.
            if opened!=client.opened: self.writes[address].append(now)
        self.refusals.pop(address,None)
        last,times=self.last.get(address,(word,0))
        if word>last: self.raised_at[address]=now
        self.last[address]=word,times+1 if word==last else 1

    def refused(self,error):
        return refused(error)

    def possible(self,address,word,own):
        if word<own[address]: return word not in CLASSES
        # Above what was entered it may be the limit from before the first command, which is shown for a while.
        return own[address]==self.entered[address] and monotonic()-self.settings[address].at<self.SETTLE_S

    def device(self,since):
        connection=self.connection
        connection.confirm(since)
        if connection.device is None and DEVICE in self.driver.held_settings:
            connection.confirmed_at=None
            connection.unread('identity',connection.model.mac,MAC_WORDS)
        return connection.device

    def _send(self,words,own,since,limiting):
        # What is changed from now on is given back only up to what was entered.
        for address in words: own={**own,address:min(own[address],self.entered[address] or own[address])}
        super()._send(words,own,since,limiting)

    def keep(self):
        """Remember the limits of the user also when only something else is going to be changed."""
        if not self.driver.limits_held:
            own,_=self._compare(self._since(monotonic()))
            self._mark(own,self.connection.device)

    def users(self):
        """The greatest powers within the limits of the user."""
        own=self.own() if self._usable() else self._shown(monotonic())
        return {address:min(own[address],most) for address,most in self.entered.items()}

    def ineffective(self,watts,required):
        """Whether the storage has acknowledged a discharge of ``watts``, but goes on showing less than needed."""
        setting=self.settings[MAX_DISCHARGE]
        return (self.connection.model.shows_limits and watts==setting.sent and self.shown[MAX_DISCHARGE]<required
                and (setting.repeats>0 or monotonic()-setting.at>=self.SETTLE_S))

    def put_off(self):
        """Whether the storage has only refused to raise a limit; that is tried again soon, then less often."""
        if self.declined is None: return False
        (address,word),self.declined=self.declined,None
        before=self.settings[address].sent
        if before is None or before>=word: return False
        tries=self.refusals.get(address,(0,0))[1]+1
        self.refusals[address]=monotonic()+min(REFUSED_MOST_S,tries*REFUSED_STEP_S),tries
        return True

    def _exhausted(self,address):
        writes=self.writes[address]
        while writes and monotonic()-writes[0]>=DAY_S: writes.popleft()
        return len(writes)>=DAY_WRITES

    def word(self,address,most,watts,required=0):
        """The limit for ``watts``: the one in effect as long as a change is not worth a write or has to wait.

        ``required``: what the control relies on as soon as the command has returned; that does not wait."""
        before=self.settings[address].sent
        if watts>=most: word=most
        else:
            word=floor(watts/GRID_W)*GRID_W
            if word in CLASSES: word-=GRID_W
            if word<required:
                word=ceil(watts)
                if word in CLASSES: word+=1
            word=min(word,most)
        if before is None or word==before: return word
        small=abs(word-before)<STEP_W and word not in (0,most)
        if word>before:
            if address in self.refusals and monotonic()<self.refusals[address][0]: return before
            waits=before>=required and (small or address in self.raised_at
                                        and monotonic()-self.raised_at[address]<RAISE_S)
            return before if waits or self._exhausted(address) else word
        if small and before<=most: return before
        return 0 if self._exhausted(address) else word


class State(NamedTuple):
    """What the storage shows about its remote control, and the mode chosen in the app."""
    remote: int
    command: int
    power: int
    mode: int

    @property
    def driven(self):
        """Whether the remote control is on; a storage that never tells that is judged by its command."""
        return self.remote==REMOTE_ON or not self.remote and self.command!=STOP

    @property
    def charging(self):
        return self.driven and self.command==CHARGE


class ForcedCharge:
    """A charge from the grid: remote control, its command and power.

    Its power is remembered beside the limits from before the first write until the storage shows that it is over.
    """
    SETTLE_S=MarstekLimits.SETTLE_S

    def __init__(self,driver,connection,limits):
        self.driver,self.connection,self.limits=driver,connection,limits
        # What the storage showed last, and when.
        self.state=self.seen_at=None
        # The powers it may show, each with the time it was sent, the latest one last, and whether that was
        # acknowledged. None after a restart, until the storage has shown its state.
        self.sent=None
        self.acknowledged=False
        # Until when other powers from before a restart may be shown.
        self.unknown_until=0
        # The power remote control was switched on for, until the charge starts; when it started; when it was ended.
        self.prepared=self.since=self.ended_at=None
        # When the storage has acknowledged its end for the first time, and how often it has been ended since.
        self.ending_since,self.stops=None,0

    @property
    def watts(self):
        """The power remembered; None when there is no charge of this plugin."""
        return self.driver.held_settings.get(SETTINGS[COMMAND]) if self.driver.limits_held else None

    @property
    def wanted(self):
        return self.watts is not None and self.ended_at is None

    def look(self,since):
        """What the storage that answers shows at ``since`` or later."""
        connection=self.connection
        if self.seen_at is None or self.seen_at<since:
            self.limits._check_device(since)
            state=State(connection.remote(),*(connection.setting(address)[0]
                                              for address in (COMMAND,CHARGE_POWER,WORK_MODE)))
            connection.doubt(SETTINGS[REMOTE],REMOTE,state)
            if state.mode: connection.zeros.pop(WORK_MODE,None)
            self.state,self.seen_at=state,monotonic()
        return self.state

    def check(self,since,ending=False):
        """Fail when something else drives the storage; nothing of a charge of this plugin is left in it then.

        ``ending``: another mode chosen in the app is no reason to keep the end from the storage."""
        state=self.look(since)
        if self.watts is None:
            # Also after the storage has been exchanged.
            self.forget()
            foreign=state.driven
        else:
            if self.sent is None:
                # A charge from before may have another power than the one remembered, which may not have been sent.
                clock=monotonic()
                self.sent,self.unknown_until=[],clock+self.SETTLE_S
                if state.charging: self.since,self.sent=clock,[(state.power,clock),(self.watts,clock)]
            foreign=state.driven and (state.command==DISCHARGE or state.command==CHARGE
                                      and state.power not in (0,self.watts,*(power for power,_ in self.sent))
                                      and monotonic()>=self.unknown_until)
        chosen=not (ending or state.driven or state.mode==SELF_CONSUMPTION) and (
            self.watts is None or state.mode==TRADING)
        if foreign or chosen: self.seen_at=None
        if foreign:
            self.forget()
            self.connection.fail(SETTINGS[REMOTE],REMOTE,'Another control drives the storage','forcible_foreign')
        if chosen:
            # 0 is the mode manual, but may be an empty answer as well.
            if any(state): self.connection.doubt(SETTINGS[WORK_MODE],WORK_MODE,(state.mode,))
            self.connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'The storage is not in self-consumption','storage_mode')
        return state

    def forget(self):
        self.sent=[]
        self.prepared=self.since=self.ended_at=self.ending_since=None
        if self.watts is not None:
            self.driver.hold_limits(True,{name:value for name,value in self.driver.held_settings.items()
                                          if name!=SETTINGS[COMMAND]})

    def _remember(self,watts):
        """Mark the storage before anything is written."""
        self.limits.keep()
        self.driver.hold_limits(True,{**self.driver.held_settings,SETTINGS[COMMAND]:watts})

    def _set_power(self,watts):
        self._remember(watts)
        self.sent,self.acknowledged=[*self.sent,(watts,monotonic())],False
        self.connection.command(CHARGE_POWER,watts)
        self.acknowledged=True

    def _taken_over(self,power,clock):
        """Whether ``power`` may be shown by now; whatever was replaced before it is forgotten then."""
        replaced=[at for _,at in self.sent[1:]]+[clock]
        recent=[entry for entry,at in zip(self.sent,replaced,strict=True) if at+self.SETTLE_S>clock]
        if power and power not in (watts for watts,_ in recent): return False
        self.sent=recent
        return True

    def go_on(self,watts):
        """Start the charge, or adjust the one that runs; returns why it has to be given up, if so."""
        # Before every change and every start.
        clock=monotonic()
        state=self.check(clock)
        if self.since is not None:
            if state.charging:
                if not self._taken_over(state.power,clock): return 'The storage does not take over the charging power'
                # Less is set at once: the limit of the grid connection may be the reason.
                if not 0<=watts-self.watts<STEP_W or not self.acknowledged and state.power!=self.watts:
                    self._set_power(watts)
                return None
            ran=clock-self.since
            if ran<self.SETTLE_S:
                # Not shown yet.
                if watts<self.watts: self._set_power(watts)
                return None
            if ran<STABLE_S: return 'The storage ends a charge by itself'
        self._start(watts,state)
        return None

    def _start(self,watts,state):
        """Switch the charge on once neither a former command nor a former power can take effect with it."""
        connection,power=self.connection,state.power
        self.ended_at=None
        # From now on the battery is expected to charge soon.
        self._remember(watts if self.prepared is None else self.prepared)
        if state.command!=STOP:
            connection.command(COMMAND,STOP)
            if connection.setting(COMMAND)[0]!=STOP: return
        if self.prepared is None or watts<self.prepared:
            self.prepared=None
            connection.command(REMOTE,REMOTE_ON)
            self._set_power(watts)
            self.prepared=watts
            power,=connection.setting(CHARGE_POWER)
        if power!=self.prepared: return
        connection.command(COMMAND,CHARGE)
        self.prepared,self.since=None,monotonic()

    def stop(self):
        """End the charge of this plugin, whatever the limits and whatever is shown of it: that may be an old state.

        What something else does by now stays."""
        if not self.wanted: return
        self._end()
        self.ended_at=self.ending_since=monotonic()
        self.stops=1

    def _end(self):
        try: mode=self.check(monotonic(),ending=True).mode
        except ModbusError as error:
            # A storage that does not tell may be charging.
            if not refused(error): raise
            mode=None
        self.prepared=self.since=None
        failures={}
        for address,value in ((COMMAND,STOP),(WORK_MODE,SELF_CONSUMPTION),(REMOTE,REMOTE_OFF)):
            if address==WORK_MODE and mode==TRADING: continue
            # Each of the others may end it as well.
            try: self.connection.command(address,value)
            except ModbusError as error: failures[address]=error
        # Without the remote control a storage may refuse the command, but does not carry out one either. So what
        # matters is whether that is off.
        if COMMAND in failures and refused(failures[COMMAND]): del failures[COMMAND]
        if failures: raise next(iter(failures.values()))

    def confirm(self,now):
        """Once the storage shows that the charge is over, forget it; else end it again.

        After a few times only a charge that goes on, and that seldom: what else is shown may be a new choice."""
        clock=monotonic()
        if self.watts is None or self.ended_at is None:
            # Over, replaced by something else, or a new one: there is nothing left to report.
            self._note(False,now)
            return
        if clock-self.ended_at<self.SETTLE_S: return
        self.ended_at=clock
        # That of the measurements stays, whatever happens here.
        failure=self.connection.diagnostics['failure']
        try:
            state=self.check(clock,ending=True)
            seldom=(clock-self.ending_since)//LATE_S if state.charging else 0
            if not state.driven and state.mode!=MANUAL: self.forget()
            elif self.stops<=REPEATS+seldom:
                self.stops+=1
                self._end()
            else: self._note(True,now)
        except OSError:
            # ``check`` has forgotten a charge that something else has replaced.
            self.connection.diagnostics['failure']=failure
            if self.watts is not None and clock-self.ending_since>=UNREAD_S: self._note(True,now)

    def _note(self,failing,now):
        error=HardwareAPIError('The storage does not show the end of a charge',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self.driver,error=error,group='charge_end',context={'stage':'charge_end'} if failing else {},
                           scope=getattr(self.driver,'diagnostic_scope','plugin/battery')+'/charge_end',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)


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
    #: For the discharge the control relies on.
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
        for address,key in ((MAX_CHARGE,'battery_max_charge_w'),(MAX_DISCHARGE,'battery_max_discharge_w')):
            watts=values[key]
            if watts in (None,''):
                if self.enabled: raise PluginParameterError('Control needs the powers of the battery',key)
                watts=None
            elif not LOWEST_W<=watts<=model.highest_w: raise PluginParameterError('Invalid battery power',key)
            self.entered[address]=None if watts is None else floor(watts)
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        self.limits=MarstekLimits(self,self.connection,self.entered)
        self.charge=ForcedCharge(self,self.connection,self.limits)
        # Since when the battery does not follow a charge; attempts without effect in a row, and when the next one is
        # allowed.
        self.idle_since=None
        self.failures=0
        self.retry_at=None
        # How many commands in a row were a rest, and whether the house had demand or a surplus then; whether the
        # storage was read since, whether it belongs to a group, and whether the present command has told that and
        # ends a rest nobody has asked for.
        self.rests,self.way,self.fresh,self.grouped,self.joined=0,None,True,False,False
        # The last AC power, and since when the battery goes in the direction in which the house needs nothing.
        self.ac=None
        self.drifting={}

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
        self.fresh=True
        try:
            soc,ac,solar=self.connection.read()
            power=None if None in (ac,solar) else ac-solar
            self._watch(soc,ac,power)
        finally:
            # What was sent is compared also when the measurements are missing.
            self.charge.confirm(now)
            self.limits.confirm(now)
        stamp=now if power is not None else None
        measurements={key:Measurement(value,now if value is not None else None)
                      for key,value in (('solar',solar),('inverter_ac',ac)) if key in self.measurement_keys}
        return BatteryReading(soc,None if power is None else max(0,-power),None if power is None else max(0,power),
                              now if soc is not None else None,stamp,stamp,measurements)

    @plugin_operation('power_limits')
    def power_limits(self,states):
        """The powers the user has entered, or less if the storage is set to less."""
        if not self.enabled: return None
        self.connection.identity()
        most=self.limits.users()
        return most[MAX_CHARGE],most[MAX_DISCHARGE]

    def _watch(self,soc,ac,power):
        """Note since when the battery does not follow the command. A value that is missing says nothing about it."""
        self.ac=ac
        charge=self.charge
        if charge.wanted:
            self.limits.watch(False)
            follows=ac is not None and ac<=-min(IDLE_W,charge.watts/2)
            if follows and charge.since is not None and monotonic()-charge.since>=STABLE_S: self.failures=0
            if follows or soc is not None and soc>=FULL_SOC and None not in (ac,power) and power<=IDLE_W:
                self.idle_since=None
            elif self.idle_since is None and None not in (ac,soc): self.idle_since=monotonic()
            return
        def beyond(address,watts):
            limit=self.limits.limit(address)
            return limit is not None and watts>limit+(EFFECT_MARGIN_W if limit else IDLE_W)
        if ac is None: return self.limits.watch(None)
        # Whether the limits also count for the own PV inputs is not documented: those are left out.
        charges=beyond(MAX_CHARGE,-ac)
        excess=charges or power is not None and beyond(MAX_DISCHARGE,power)
        self.limits.watch(None if power is None and not excess else excess,ac if charges else power)

    # Commands

    def _give_up_charging(self,watts,message):
        """Control holds the charge instead until the next attempt."""
        # That a battery does not take little power says nothing about more.
        if watts>EFFECT_MARGIN_W: self.failures+=1
        self.retry_at=monotonic()+(RETRY_S if self.failures<ATTEMPTS else LATE_S)
        try: self.charge.stop()
        except ModbusError as error:
            # Tried again with the next command, which then fails.
            if not refused(error): raise
        raise GridChargeUnavailable(message)

    def _charge(self,watts):
        """Charge the battery with ``watts`` from the grid."""
        # A charge that starts now has its own time, also in a storage that has just taken the place of another one.
        if not self.charge.wanted: self.idle_since=None
        if self.idle_since is not None and monotonic()-self.idle_since>=IDLE_S:
            self._give_up_charging(watts,'The battery does not follow the charging command')
        try: failure=self.charge.go_on(watts)
        except ModbusError as error:
            if not refused(error): raise
            failure='The storage refuses to charge from the grid'
        if failure is not None: self._give_up_charging(watts,failure)

    def _passing(self,command):
        """Whether the command is only the rest a group sends before every new direction.

        The share of each storage follows without a reading in between, which tells that there is a group. Carried out
        every time, both limits would be written whenever the house changes between surplus and demand."""
        rest=command.mode=='limits' and not command.charge_w and not command.discharge_w
        need=command.net_demand_w or 0
        rests,self.rests=self.rests,self.rests+1 if rest else 0
        before,self.way=self.way,(need>0)-(need<0)
        told=rests>0 and not self.fresh
        self.fresh=False
        # The first rest of all was carried out before that was known.
        self.joined=told and not self.grouped and command.mode=='limits'
        self.grouped=self.grouped or told
        return rest and self.grouped and (not rests or before!=self.way)

    def _drifts(self,address,idle):
        """Whether the battery goes on in a direction in which it should not: one of the group may feed another one."""
        watts=0 if self.ac is None else self.ac if address==MAX_DISCHARGE else -self.ac
        if idle and watts>IDLE_W: return monotonic()-self.drifting.setdefault(address,monotonic())>=DRIFT_S
        self.drifting.pop(address,None)
        return False

    def _share(self,address,most,watts,need):
        """The limit for the share ``watts`` of this storage in a group whose house takes ``need``.

        Each storage follows the meter of the whole house. A share that covers the need is no limit, and neither is a 0
        for the direction in which nothing flows: written, they would have to change with every load."""
        before,flow=self.limits.settings[address].sent,need if address==MAX_DISCHARGE else -need
        if self._drifts(address,not watts and flow<=0): return self.limits.word(address,most,0)
        if not watts and flow<=0: enough=0
        elif watts and address==MAX_CHARGE: enough=most
        # Also for a vehicle that does not draw its power yet.
        elif watts and watts>=flow-1: enough=watts+STEP_W
        else: return self.limits.word(address,most,watts)
        if before is not None and before>=enough and not self.joined: return before
        return self.limits.word(address,most,HIGHEST_READING_W)

    @plugin_operation('apply')
    def _apply(self,command,states):
        limits,charging=self.limits,command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        self.connection.identity()
        watts=min(floor(command.charge_w),limits.users()[MAX_CHARGE]) if charging else 0
        charging=charging and watts>=STEP_W
        # First of all, and also when the limits cannot be read.
        if self.charge.wanted and not charging: self.charge.stop()
        if self._passing(command): return

        def wanted(own):
            for address,word in own.items():
                if not word or not self.limits_held and word in limits.BLOCKS[address]:
                    self.connection.fail(limits.STAGE,address,'The storage may still have a limit of this plugin',
                                         'power_limits_invalid')
            most={address:min(own[address],self.entered[address]) for address in own}
            if charging:
                # A lower limit for charging holds back a forced charge as well.
                before=limits.settings[MAX_DISCHARGE].sent
                return {MAX_DISCHARGE:most[MAX_DISCHARGE] if before is None else min(most[MAX_DISCHARGE],before),
                        MAX_CHARGE:limits.word(MAX_CHARGE,most[MAX_CHARGE],HIGHEST_READING_W,watts)}
            discharge=0 if command.mode in ('block_discharge','grid_charge') else command.discharge_w
            if self.grouped and command.net_demand_w is not None:
                return {address:self._share(address,most[address],watts,command.net_demand_w)
                        for address,watts in ((MAX_DISCHARGE,discharge),(MAX_CHARGE,command.charge_w))}
            required=command.required_discharge_w
            discharge=limits.word(MAX_DISCHARGE,most[MAX_DISCHARGE],discharge,required)
            if discharge<required or limits.ineffective(discharge,required):
                self.connection.fail(limits.STAGE,MAX_DISCHARGE,'The storage may not discharge as much',
                                     'not_acknowledged')
            return {MAX_DISCHARGE:discharge,MAX_CHARGE:limits.word(MAX_CHARGE,most[MAX_CHARGE],command.charge_w)}
        # Once more for each limit that may be put off.
        for last in (False,False,True):
            try: limits.command(self.charge.check,wanted)
            except ModbusError:
                # With a limit that is still lower the battery stays within the command. The other limit counts as well.
                if last or not limits.put_off(): raise
            else: break
        if charging: self._charge(watts)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's limits; without a command of this plugin nothing is written."""
        self.rests=0
        try: self.charge.stop()
        except ModbusError as error:
            # Taken over by another control: that stays, and is no failure of the release.
            if error.reason!='forcible_foreign': raise
        # A charge that cannot be ended must not keep the limits from being given back.
        finally: self.limits.give_back()


PLUGINS=(MarstekModbus,)
