"""LG ESS Home 8 and Home 10 over the HTTPS interface of LG's app.

LG publishes no description of this interface. Paths, fields, signs and the battery settings follow three projects
under the MIT licence: evcc (https://github.com/evcc-io/evcc), ioBroker.lg-ess-home 0.4.1
(https://github.com/Morluktom/ioBroker.lg-ess-home) and pyess (https://github.com/gluap/pyess).

Control (off by default) has three states only, because the device knows no limit in watts: it regulates itself with
its own settings; it keeps the charge for a power cut, which blocks discharging; or it charges from the grid with its
fixed power (off by default as well). A limit in between becomes the state that moves less energy. The device keeps the
last state for ever, also when Home Assistant fails. The settings it had before are therefore remembered across a
restart and written back by the release (``KeptSettings``).

The device presents a certificate of its own making. Its fingerprint is remembered with the first connection; until
the integration is loaded again, nothing is sent to a device with another one.
"""
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import ipaddress
import json
import logging
import re
import ssl
from time import monotonic

from ._transport.kept_settings import LATE_S, KeptSettings
from ._transport.modbus_tcp import checked_host
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PluginParameterError, RequestDeadline, bounded, number,
    parameters, plugin_operation,
)

_LOGGER = logging.getLogger(__name__)
LOGIN, HOME = '/v1/user/setting/login', '/v1/user/essinfo/home'
BATTERY_SETTINGS, SYSTEM = '/v1/user/setting/batt', '/v1/user/setting/systeminfo'
COMMAND = ('PUT', BATTERY_SETTINGS)
# Seconds without an answer, and for a whole exchange.
TIMEOUT_S, DEADLINE_S = 5, 10
# Control reads every 5 s, the device is asked in every second cycle.
POLL_S = 8
# A refused password is tried again only after this time; so is a login refused in other words this often in a row.
RETRY_S, LOGINS = 900, 3
MAX_RESPONSE = 262144
# The password from the factory: the MAC address of the LAN port in lower case, without separators.
MAC = re.compile(r'(?:[0-9a-f]{2}[:-]?){5}[0-9a-f]{2}',re.IGNORECASE)
SOC, PV, BATTERY, GRID, HOUSE = 'bat_user_soc', 'pcs_pv_total_power', 'batconv_power', 'grid_power', 'load_power'
POWERS = (PV, BATTERY, GRID, HOUSE)

# The battery settings as whole numbers: reserve for a power cut on or off, its state of charge, charging from the grid
# up to it. Names in a command (also those remembered for the release), and in an answer.
KEYS = ('backupmode', 'backup_soc', 'autocharge')
SHOWN = ('backup_setting', 'backup_soc', 'auto_charge')
SWITCH = {'off':0,'on':1,'0':0,'1':1}
# With the whole battery as reserve it is not discharged, and the reserve is never near the state of charge: there the
# device goes to standby and may stay in it.
BLOCKED, PULSE = (1, 100, 0), (1, 100, 1)
# Battery settings are changed by commands only since 10.05.7430; the last number counts.
FIRMWARE, FIRST_FIRMWARE = re.compile(r'\.(\d{4})$'), 7430
# The reasons of ``KeptSettings`` whose texts fit this device better.
REASONS = {'battery_settings_invalid':'own_settings_unknown','forcible_foreign':'settings_changed'}

# What was asked for last: the device regulates itself, no discharging, charging from the grid, a short charge that ends
# a standby.
OWN, HOLD, CHARGE, WAKE = 'own', 'hold', 'charge', 'wake'
# The settings may lie in memory that wears out: a block is ended or a charge started only this often.
CHANGE_S = 1800
# There is a notice when the device has not shown for this long what was sent last, however often that has changed.
UNCONFIRMED_S = 1200
# In the setup PV, battery and grid fit the consumption of the house within this much, or this share of PV and battery:
# conversion takes some of their power.
FIT_W, FIT_SHARE = 200, .1
# The entered discharging power counts as reached within this much; also the least power that counts as charging.
STEP_W = 100
# What the battery does against a command, and for how long a charge may take to start.
EFFECT_MARGIN_W, START_S = 300, 300
# So long a battery may discharge although nothing in the house needs it: measurements may be older than a command.
SPILL_S = 30
# Near the end of a charge the device takes little power.
NEAR_SOC = 5
# A charge has no lower target, so that one below is known to be the user's own.
LEAST_TARGET = 50
# A charge without effect is given up and tried again after CHANGE_S, from this often in a row on after LATE_S.
ATTEMPTS = 3
# After a block the battery may stay in standby although the house needs power: a short charge ends that.
STANDBY_S, WAKE_S, STANDBY_SOC, RESERVE_MARGIN = 600, 10, 20, 8


class LGReadError(DeviceReadError):
    """The device answers, but without what was asked for: control pauses as if it could not be reached."""

    def __init__(self,message):
        super().__init__(message,reason='invalid_response')


class LGESSError(HardwareAPIError):
    """The device answers, but refuses or forbids what is asked: one of the reasons in ``sdk/failures.py``.

    Safe text only: no credentials, addresses or answers of the device."""

    def __init__(self,message,reason):
        super().__init__(message,reason=reason)


def encoded(settings):
    """The three battery settings as one number."""
    reserve,level,charging=settings
    return reserve*10000+level*10+charging


def decoded(word):
    return word//10000,word//10%1000,word%10


def charging(word):
    """Whether these settings charge up to a target of this plugin."""
    reserve,level,charge=decoded(word)
    return reserve==charge==1 and level>=LEAST_TARGET


def whole(word):
    """Whether these settings keep the whole battery in reserve."""
    return decoded(word)[:2]==BLOCKED[:2]


def flag(directions,key):
    return directions.get(key)=='1'


def refuses(status,answer):
    """Whether the device clearly says that it has not carried out a command, e.g. as the session has ended."""
    said=answer.get('status')
    return status==405 or status<500 and isinstance(said,str) and said!='success'


class LGConnection:
    """Session, certificate and requests; never two of them at the same time."""

    def __init__(self,values,on_command):
        try: self.host=checked_host(values['host'])
        except ValueError as error: raise PluginParameterError('Invalid host','host') from error
        if values['port']!=int(values['port']) or not 1<=values['port']<=65535:
            raise PluginParameterError('Invalid port','port')
        self.port=int(values['port'])
        self.password=values['password'].strip()
        if not self.password: raise PluginParameterError('Password missing','password')
        if MAC.fullmatch(self.password): self.password=re.sub('[:-]','',self.password).lower()
        self.on_command=on_command
        self.deadline=RequestDeadline('eos-lg-ess-request')
        # Fingerprint of the certificate seen first, and key of the session.
        self.fingerprint=self.session=None
        # Refused logins in a row, the last one that has to wait, and until when.
        self.refusals,self.refusal,self.retry_at=0,None,None
        self.diagnostics={'failure':None}

    def fail(self,stage,address,message,reason):
        raise LGESSError(message,REASONS.get(reason,reason))

    def unread(self,stage,address):
        raise LGReadError('The device does not report its battery settings')

    def _exchange(self,method,path,payload,until):
        """One request on a connection of its own: (HTTP status, JSON object)."""
        # The certificate cannot be verified; it is compared before anything is sent.
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname,context.verify_mode=False,ssl.CERT_NONE
        connection=HTTPSConnection(self.host,self.port,timeout=TIMEOUT_S,context=context)
        # A command counts from the moment it is sent, unless the device says that it refuses it.
        counts=False
        try:
            connection.connect()
            seen=sha256(connection.sock.getpeercert(True)).digest()
            if self.fingerprint not in (None,seen):
                raise LGESSError('The device has another certificate than before','certificate_changed')
            self.fingerprint=seen
            # Whoever has asked does not wait any longer and may want something else by now.
            if monotonic()>=until: raise TimeoutError('Too late to send the request')
            counts=(method,path)==COMMAND
            connection.request(method,path,json.dumps(payload),{'Content-Type':'application/json'})
            response=connection.getresponse()
            answer=json.loads(response.read(MAX_RESPONSE))
            if not isinstance(answer,dict): raise ValueError('Expected a JSON object')
            counts=counts and not refuses(response.status,answer)
            return response.status,answer
        finally:
            connection.close()
            if counts: self.on_command(payload)

    def _request(self,method,path,payload):
        until=monotonic()+DEADLINE_S
        try: return self.deadline.run(lambda: self._exchange(method,path,payload,until),DEADLINE_S)
        except LGESSError: raise
        except (OSError,HTTPException,ValueError) as error:
            # Control repeats a command without a valid answer, like one that did not reach the device.
            if (method,path)==COMMAND: raise ConnectionError('LG ESS does not confirm a command') from None
            if isinstance(error,OSError) and not isinstance(error,ssl.SSLError):
                raise DeviceReadError('LG ESS request failed') from None
            raise LGReadError('LG ESS gives no valid answer') from None

    def _login(self):
        """Open a session. The device may lock the user after too many refused attempts, so these are kept few."""
        if self.retry_at is not None and monotonic()<self.retry_at: raise self.refusal.with_traceback(None)
        status,answer=self._request('PUT',LOGIN,{'password':self.password})
        said,session=answer.get('status'),answer.get('auth_key')
        if said=='success' and session:
            self.session,self.refusals=session,0
            return
        wrong='password' in str(said)  # "password mismatched"
        error=LGESSError('The device refuses the password','credential_rejected') if wrong \
            else LGReadError('The device does not open a session')
        if wrong or refuses(status,answer) or 400<=status<500: self.refusals+=1
        if wrong or self.refusals>=LOGINS: self.refusal,self.retry_at=error,monotonic()+RETRY_S
        raise error

    def ask(self,method,path,values=None):
        """(HTTP status, answer) of a request in the session; one that has ended is opened again once."""
        for _ in range(2):
            if self.session is None: self._login()
            status,answer=self._request(method,path,{'auth_key':self.session,**(values or {})})
            # An ended session: 405 with {"auth": "auth_key failed"}.
            if status!=405 and 'auth' not in answer: return status,answer
            self.session=None
        raise LGReadError('The device does not keep the session')

    def home(self):
        """Statistics and directions of the energy flow, and whether the device is stopped or reports a fault."""
        _,answer=self.ask('POST',HOME)
        statistics,directions=answer.get('statistics'),answer.get('direction')
        if not isinstance(statistics,dict) or not isinstance(directions,dict):
            raise LGReadError('LG ESS gives no measurements')
        values=[statistics.get(key) for key in (*POWERS,SOC)]
        # A house always draws some power: without any the answer is empty.
        if not any(map(number,values)): raise LGReadError('Empty measurements')
        # The Home 15 has other fields, with numbers in steps of 100 W.
        if not any(isinstance(value,str) for value in values[:-1]):
            raise LGESSError('Expected an LG ESS Home 8 or Home 10','device_unsupported')
        operation,fault=(value if isinstance(value,dict) else {}
                         for value in map(answer.get,('operation','pcs_fault')))
        faulty=(operation.get('status')=='stop' or operation.get('mode')=='0'
                or fault.get('pcs_status') not in (None,'','pcs_ok'))
        return statistics,directions,faulty

    def battery_settings(self):
        """The battery settings as whole numbers."""
        _,answer=self.ask('POST',BATTERY_SETTINGS)
        reserve,level,charging=(answer.get(key) for key in SHOWN)
        values=SWITCH.get(str(reserve)),bounded(number(level),0,100),SWITCH.get(str(charging))
        if None in values: self.unread('battery_settings',None)
        return values[0],round(values[1]),values[2]

    def command(self,settings):
        """Write the battery settings together; without a clear answer the device may have them or not."""
        reserve,level,charging=settings
        payload=dict(zip(KEYS,('on' if reserve else 'off',str(level),str(charging))))
        status,answer=self.ask(*COMMAND,payload)
        if refuses(status,answer): raise LGESSError('The device refuses the settings','settings_refused')
        if status>=500 or answer.get('status')!='success': raise ConnectionError('LG ESS does not confirm a command')

    def system(self,part):
        """What the device says about itself, e.g. its ``version`` or its battery (``batt``)."""
        _,answer=self.ask('POST',SYSTEM)
        return answer[part] if isinstance(answer.get(part),dict) else {}

    def controllable(self):
        """Whether the device software takes battery settings."""
        version=str(self.system('version').get('pms_version') or '').strip()
        if not version: raise LGReadError('The device does not report its software')
        match=FIRMWARE.search(version)
        return match is not None and int(match[1])>=FIRST_FIRMWARE


class BatterySettings(KeptSettings):
    """The three battery settings as one, because the device gets them together.

    It may show earlier ones for up to SETTLE_S.
    """
    SETTINGS={0:'battery_settings'}
    RANGES={0:frozenset(encoded((reserve,level,charging)) for reserve in (0,1) for level in range(101)
                        for charging in (0,1))}
    BLOCKS={0:frozenset(word for word in RANGES[0] if whole(word) or charging(word))}
    STAGE='battery_settings'

    def __init__(self,driver,connection):
        super().__init__(driver,connection)
        # The last settings but a block that the device may have received, and when they came.
        self.loosened=self.loosened_at=None
        # Since when the device shows something else than what was sent last.
        self.open_since=None

    def _known(self):
        """What the device may show without anybody else having set it."""
        if not self.settings: return set()
        setting=self.settings[0]
        return {self.own()[0],setting.sent,*setting.maybe}-{None}|(self._noted() if setting.inherited else set())

    def _noted(self):
        """The settings remembered as sent beside those of the user."""
        return {int(name[5:]) for name in self.driver.held_settings if name.startswith('sent_')}

    def read(self,since):
        shown=self.connection.battery_settings()
        word=self._meant(shown)
        # A single answer may be wrong, e.g. only zeros; what nobody expects counts when it comes twice.
        if word is None and self.connection.battery_settings()!=shown:
            self.connection.unread(self.STAGE,0)
        return {0:encoded(shown) if word is None else word}

    def _meant(self,shown):
        """Which of the known settings the device shows, None: none of them."""
        known,word=self._known(),encoded(shown)
        if not known or word in known: return word if known else None
        # The device may switch charging off by itself, but only at the target; before that it was somebody else.
        charge=encoded((*shown[:2],1))
        if charge in known-{self.own()[0]} and self.driver.near(shown[1]): return charge
        # While it takes a command it may show some of the new settings and some of the old ones.
        setting=self.settings[0]
        if not setting.inherited and monotonic()-setting.at<self.SETTLE_S and all(
                value in values for value,values in zip(shown,zip(*map(decoded,known)))): return self.own()[0]
        return None

    def adopt(self,own,foreign,shown):
        """Whoever ends a charge of this plugin does not want its target as a reserve: that is given back."""
        if encoded((*decoded(shown[0])[:2],1)) in self._noted(): return {0:encoded((*decoded(own[0])[:2],0))}
        return shown

    def refused(self,error):
        return not isinstance(error,ConnectionError)

    def unanswered(self):
        """Whether the device has not answered the last command."""
        return bool(self.settings) and self.settings[0].unanswered is not None

    def device(self,since):
        self.driver.check_device()

    def possible(self,address,word,own):
        return word in self._noted()

    def valid(self,own):
        """After a restart not with the whole battery in reserve: that is never taken for the user's own."""
        return bool(self.settings) or not whole(own[0])

    def write(self,words):
        word=words[0]
        self._remember()
        try: self.connection.command(decoded(word))
        except ConnectionError:
            self._sent(word)
            raise
        self._sent(word)

    def _sent(self,word):
        if word==encoded(BLOCKED): self.loosened=None
        elif word!=self.loosened: self.loosened,self.loosened_at=word,monotonic()

    def confirm(self,now):
        super().confirm(now)
        if not self.driver.limits_held or not self.settings: return
        self._remember()
        if self.shown=={0:self.settings[0].sent}: self.open_since=None
        elif self.open_since is None: self.open_since=monotonic()
        elif monotonic()-self.open_since>=UNCONFIRMED_S: self._note(True,now)

    def _remember(self):
        """Keep for a restart, beside the settings of the user, what else the device may have."""
        own=self.own()
        self.driver.hold_limits(True,{self.SETTINGS[0]:own[0],
                                      **{f'sent_{word}':1 for word in sorted(self._known()-{own[0]})}})


class LGESS(BatteryDriver):
    info=PluginInfo('lg_ess','LG ESS Home 8/10 / local HTTPS interface','battery')
    uses_dispatch_context=True
    configuration=(
        PluginField('host','Storage host / IP','text'),
        PluginField('port','HTTPS port','number',default=443),
        PluginField('password','User password (MAC address of the LAN port)','password',default=''),
        PluginField('grid_meter_enabled','Provide common grid meter','boolean',default=True),
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_max_charge_w','Highest charging power, also from the grid (W)','number',required=False),
        PluginField('battery_max_discharge_w','Highest discharging power (W)','number',required=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=LGConnection(values,self._command_sent)
        self.enabled=values['remote_control']
        self.maximum=tuple(values[key] for key in ('battery_max_charge_w','battery_max_discharge_w'))
        for key,watts in zip(('battery_max_charge_w','battery_max_discharge_w'),self.maximum):
            # The device does not say what it can do.
            if watts in (None,''):
                if self.enabled: raise PluginParameterError('Control needs the powers of the battery',key)
            elif not 500<=watts<=100000: raise PluginParameterError('Invalid battery power',key)
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if values['grid_meter_enabled'] else ())
        # The last answer (statistics, directions, fault) with its time, and when it was asked for.
        self.answer=self.asked_at=None
        # Whether the device takes battery settings.
        self.eligible=False
        self.settings=BatterySettings(self,self.connection)
        # What was asked for last, None after a start; up to where a charge goes, and when a short one began.
        self.asked=None
        self.target=self.pulsed_at=0
        # Whether the battery may still charge from the grid because of this plugin.
        self.charged=False
        # Whether it was released early for a vehicle and not blocked since.
        self.supports=False
        # Whether the last command allowed no power at all although there was a need, and since when the battery has
        # discharged although there is none.
        self.nothing=False
        self.spills_since=None
        # Since when it rests although it should work; whether it was blocked and has not worked since, and the state of
        # charge from which on that is no intention of the device.
        self.idle_since=None
        self.rested=False
        self.standby_soc=100
        # The state of charge the user keeps for a power cut.
        self.reserve=0
        # Charges without effect in a row, and when the next one may start.
        self.failures=0
        self.charge_after=None

    @property
    def device_key(self):
        host=self.connection.host.lower()
        try: host=ipaddress.ip_address(host).compressed
        except ValueError: pass
        return f'lg_ess:{host}:{self.connection.port}'

    @property
    def grid_charge_available(self):
        return (self.grid_charge and (self.charge_after is None or monotonic()>=self.charge_after)
                and (self.asked==CHARGE or not self._too_soon()))

    def nameplate(self):
        """Its size, and whether it measures the house connection right now; it does not say its greatest powers."""
        size=bounded(number(self.connection.system('batt').get('capacity')),1,1000)  # In 0.1 kWh.
        self._measure(datetime.now(timezone.utc))
        _,battery,grid=self._flow()
        solar,house=(bounded(number(self.answer[0].get(key)),0,1000000) for key in (PV,HOUSE))
        # Exactly 0 W may also be a device without a meter, and one that does not fit the consumption sits elsewhere.
        metered='grid' in self.measurement_keys and None not in (solar,battery) and bool(grid) and bool(house) \
            and abs(solar-battery+grid-house)<=max(FIT_W,(solar+abs(battery))*FIT_SHARE)
        return BatteryNameplate(size and round(size*100),hybrid=True,grid_meter=metered or None)

    def power_limits(self,states):
        """The powers the user has entered; the device reports none. A battery that keeps its reserve gives nothing."""
        if not self.enabled: return None
        return (self.maximum[0],0) if self._keeps_reserve() else self.maximum

    def _keeps_reserve(self):
        """Whether the user's own reserve keeps the battery from discharging."""
        soc=self._flow()[0] if self.answer else None
        return soc is not None and soc<=self.reserve

    def _command_sent(self,payload):
        for key in KEYS: self.written(key,payload[key])

    # Reading

    def _refresh(self,now):
        """Ask the device for measurements unless the last answer is recent."""
        clock=monotonic()
        if self.answer is not None and clock-self.asked_at<POLL_S: return
        self._measure(now)

    def _measure(self,now):
        clock=monotonic()
        self.answer,self.asked_at=(*self.connection.home(),now),clock
        self._watch(clock)

    def near(self,target):
        """Whether the battery is charged up to there or nearly so; also while its state of charge is missing."""
        soc=self._flow()[0]
        return soc is None or soc>=target-NEAR_SOC

    def _signed(self,key,negative,positive):
        """A power whose direction is given apart; without one, or with both at once, it is no reading."""
        statistics,directions=self.answer[:2]
        value=bounded(number(statistics.get(key)),0,1000000)
        less,more=flag(directions,negative),flag(directions,positive)
        if value is None or less and more: return None
        if not less and not more: return 0. if value<STEP_W else None
        return -value if less else value

    def _flow(self):
        """State of charge, battery power (charging positive) and grid power (import positive)."""
        return (bounded(number(self.answer[0].get(SOC)),0,100),
                self._signed(BATTERY,'is_battery_discharging_','is_battery_charging_'),
                self._signed(GRID,'is_grid_selling_','is_grid_buying_'))

    def _read(self,states,now):
        try: self._refresh(now)
        finally: self.settings.confirm(now)
        statistics,stamp=self.answer[0],self.answer[-1]
        soc,watts,grid=self._flow()
        solar,house=(bounded(number(statistics.get(key)),0,1000000) for key in (PV,HOUSE))
        # The device reports no AC power: it is what the house does not take from the grid.
        values={'solar':solar,'grid':grid,'house_total':house,
                'inverter_ac':None if None in (house,grid) else house-grid}
        measurements={key:Measurement(value,stamp if value is not None else None) for key,value in values.items()
                      if key in self.measurement_keys}
        time=stamp if watts is not None else None
        return BatteryReading(soc,None if watts is None else max(0,watts),None if watts is None else max(0,-watts),
                              stamp if soc is not None else None,time,time,measurements)

    # Checking what the battery does

    def _watch(self,now):
        """Note since when the battery does something else than asked; without a value it needs nothing changes."""
        soc,watts,grid=self._flow()
        if watts is None: return
        imports=False if watts<EFFECT_MARGIN_W else None if grid is None else grid>=EFFECT_MARGIN_W
        # A command without an answer is a lost connection, whatever the battery does.
        if self.asked in (CHARGE,WAKE) or self.settings.unanswered(): self.settings.watch(False)
        else:
            if imports is False: self.charged=False
            self.settings.watch(self.asked==HOLD and watts<=-EFFECT_MARGIN_W or self.charged and imports,watts)
        idle=False
        if self.asked==CHARGE:
            if watts>=STEP_W: self.failures=0
            else: idle=watts<=-EFFECT_MARGIN_W or (None if soc is None else not self.near(self.target))
        elif self.rested and self.asked==OWN:
            # Charging does not tell whether it can discharge again, and until the device shows the settings it may
            # still be blocked.
            if watts<=-STEP_W: self.rested=False
            elif watts<STEP_W and self.settings.open_since is None:
                idle=None if None in (soc,grid) else grid>=EFFECT_MARGIN_W and soc>=self.standby_soc
        if idle is False: self.idle_since=None
        elif idle and self.idle_since is None: self.idle_since=now

    def _idle(self,seconds):
        return self.idle_since is not None and monotonic()-self.idle_since>=seconds

    # Commands

    def check_device(self):
        """Before anything is written, also by a release: today another device may have this address."""
        if self.eligible: return
        if self.answer is None: self._refresh(datetime.now(timezone.utc))
        if not self.connection.controllable():
            raise LGESSError('The device software takes no battery settings','firmware_too_old')
        self.eligible=True

    def _ready(self,charges,since):
        """Fail unless the device has answered since then, runs and, for a charge, knows its battery."""
        if self.answer is None or self.asked_at<since: self._measure(datetime.now(timezone.utc))
        if self.answer[2]: raise LGESSError('The device is stopped or reports a fault','device_fault')
        self.check_device()
        if charges and None in self._flow()[:2]: raise LGReadError('The device gives no measurements')

    def _too_soon(self):
        return self.settings.loosened_at is not None and monotonic()-self.settings.loosened_at<CHANGE_S

    def _set(self,asked,settings=None):
        """Bring the device to these settings, None: the user's own ones."""
        def want(own):
            # Left behind, e.g. by another control or under another address; never taken for the user's own.
            word=own[0]
            if word in self.settings.BLOCKS[0]:
                self.settings.shown=None  # Asked again as soon as the user has changed them.
                raise LGESSError('The own settings of the device are not known','own_settings_unknown')
            reserve,level,_=decoded(word)
            self.reserve=reserve*level
            self.standby_soc=max(STANDBY_SOC,self.reserve+RESERVE_MARGIN)
            return own if settings is None else {0:encoded(settings)}
        charges=asked in (CHARGE,WAKE) and asked!=self.asked
        if asked==OWN and not self.charged: self.settings.watch(False)  # It may discharge.
        try: self.settings.command(lambda since: self._ready(charges,since),want)
        except ConnectionError:
            self._asked(asked)  # The device may have it.
            raise
        self._asked(asked)

    def _asked(self,asked):
        own=self.settings.own()[0]
        if asked==OWN and own is not None and decoded(own)[2]: self.charged=False  # The user wants it to charge.
        if asked==self.asked: return
        self.rested=self.asked==HOLD and asked==OWN
        self.charged=self.charged or asked in (CHARGE,WAKE)
        self.asked,self.idle_since=asked,None
        self.settings.watch(False)

    def _refuse_charge(self,message):
        """Control holds the charge instead until the next attempt."""
        self.charge_after=monotonic()+(CHANGE_S if self.failures<ATTEMPTS else LATE_S)
        raise GridChargeUnavailable(message)

    def _charge(self,command):
        """Charge from the grid up to the state of charge of the command."""
        # Less may be all that the grid connection allows; the device cannot charge with it.
        if round(command.charge_w)<round(self.maximum[0]):
            self._refuse_charge('The device only charges with its full power')
        if self.asked==CHARGE and self._idle(START_S):
            self.failures+=1
            self._refuse_charge('The battery does not follow the charging command')
        target=100 if command.max_soc is None else round(command.max_soc)
        if target<LEAST_TARGET: self._refuse_charge('The highest state of charge is too low for a charge')
        self.target=target
        try: self._set(CHARGE,(1,self.target,1))
        except LGESSError as error:
            if error.reason!='settings_refused': raise
            self._refuse_charge('The device refuses to charge from the grid')

    def _regulate_itself(self):
        """Leave the battery to the device with the user's own settings."""
        if self.asked==WAKE and monotonic()-self.pulsed_at<WAKE_S: return
        if self.asked==OWN and self._idle(STANDBY_S):
            self._measure(datetime.now(timezone.utc))  # It may work again by now.
            if self._idle(STANDBY_S): return self._wake()
        self._set(OWN)

    def _wake(self):
        """End a standby with a short charge, or say that the user has to."""
        if self.grid_charge:
            self.pulsed_at=monotonic()
            try: return self._set(WAKE,PULSE)
            except LGESSError as error:
                if error.reason!='settings_refused': raise
        self.rested,self.idle_since=False,None
        _LOGGER.warning('lg_ess battery_standby: the battery stays in standby after it was blocked; stop and start the '
                        'device in the app of LG')

    def _block_can_wait(self,command):
        """Whether a battery with its own settings may keep them for now although it gets no power to discharge.

        Every block may last CHANGE_S, so none is begun for a moment only. A group gives its storages no power to
        discharge while PV covers the need, and no power at all for a moment before every change of direction.
        """
        repeated,spills_since=self.nothing,self.spills_since
        nothing=command.mode=='limits' and not command.charge_w and not command.discharge_w
        surplus=command.net_demand_w is not None and command.net_demand_w<=0
        self.nothing,self.spills_since=nothing and not surplus,None
        if command.mode!='limits' or not self.settings.returned(): return False
        if not surplus: return nothing and not repeated
        watts=self._flow()[1]
        if command.charge_w or watts is not None and watts>-STEP_W: return True
        # Another storage may be charging from the grid; this one must not supply it.
        self.spills_since=monotonic() if spills_since is None else spills_since
        return monotonic()-self.spills_since<SPILL_S

    def _check_support(self,command):
        """Refuse to support a vehicle with a battery that will not discharge; control then ends the support alone.

        Without a vehicle there is nothing to end and control would switch off. A group sees it in the power limits.
        """
        if command.required_discharge_w>0 and self._keeps_reserve():
            raise LGESSError('The battery keeps its charge as a reserve','support_unavailable')

    @plugin_operation('apply')
    def _apply(self,command,states):
        waits=self._block_can_wait(command)
        if command.mode=='grid_charge':
            if not self.grid_charge_available:
                raise GridChargeUnavailable('Charging from the grid is switched off, has no effect or has to wait')
            return self._charge(command)
        discharge=0 if command.mode=='block_discharge' else command.discharge_w
        # A limit is kept without a command if it covers the whole power, or all that the house needs right now.
        needed=self.maximum[1] if command.net_demand_w is None else min(self.maximum[1],command.net_demand_w)
        limited=self.asked in (HOLD,CHARGE)
        # A group does not pass on that a vehicle counts on it: only then a share is more than the need, but not all.
        # A single battery can get such a limit without a vehicle as well; to release it early does no harm.
        shared=not command.charge_w and command.net_demand_w is not None \
            and max(0,command.net_demand_w)<discharge<self.maximum[1]
        if command.required_discharge_w>0 or shared:
            # A vehicle starts in the belief that the battery supports it, so this does not wait. The next block waits
            # instead: no more writes. After a start the reserve is only known with the settings.
            self._check_support(command)
            self.supports=self.supports or limited
            self._regulate_itself()
            return self._check_support(command)
        if discharge>0 and discharge>=needed-STEP_W and not (limited and self._too_soon()):
            return self._regulate_itself()
        if self.supports and self.asked==OWN and self._too_soon() or waits:
            return self._set(OWN)
        self._set(HOLD,BLOCKED)
        # The next release by the plan counts from here.
        if self.supports: self.supports,self.settings.loosened_at=False,monotonic()

    @plugin_operation('release')
    def _release(self,states):
        """Back to the user's own settings, also when control is switched off by now."""
        self.settings.give_back()
        self._asked(OWN)


PLUGINS=(LGESS,)
