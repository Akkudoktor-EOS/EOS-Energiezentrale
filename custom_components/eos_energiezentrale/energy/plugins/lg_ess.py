"""LG ESS Home 8 and Home 10 over the HTTPS interface of LG's app.

LG publishes no description of this interface. Paths, fields, signs and the battery settings follow three projects
under the MIT licence: evcc (https://github.com/evcc-io/evcc), ioBroker.lg-ess-home 0.4.1
(https://github.com/Morluktom/ioBroker.lg-ess-home) and pyess (https://github.com/gluap/pyess).

Control (off by default) has three states only, because the device knows no limit in watts: it regulates itself with
its own settings; it keeps the charge for a power cut, which blocks discharging; or it charges from the grid with its
fixed power (off by default as well). A limit in between becomes the state that moves less energy. The device keeps the
last state for ever, also when Home Assistant fails. The settings it had before are therefore remembered across a
restart and written back by the release.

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

from ._transport.modbus_tcp import checked_host
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PluginParameterError, RequestDeadline, bounded, number,
    parameters, plugin_operation, report_plugin_read,
)

_LOGGER = logging.getLogger(__name__)
LOGIN, HOME = '/v1/user/setting/login', '/v1/user/essinfo/home'
BATTERY_SETTINGS, SYSTEM = '/v1/user/setting/batt', '/v1/user/setting/systeminfo'
COMMAND = ('PUT', BATTERY_SETTINGS)
# Seconds without an answer, and for a whole exchange.
TIMEOUT_S, DEADLINE_S = 5, 10
# Control reads every 5 s, the device is asked in every second cycle.
POLL_S = 8
# A refused password is tried again only after this time.
RETRY_S = 900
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
# Remembered with them: up to where this plugin charges from the grid and did before, which the device may still show.
CHARGED = ('charged_to', 'charged_before')
# With the whole battery as reserve it is not discharged, and the reserve is never near the state of charge: there the
# device goes to standby and may stay in it.
BLOCKED, PULSE = (1, 100, 0), (1, 100, 1)
# Battery settings are changed by commands only since 10.05.7430; the last number counts.
FIRMWARE, FIRST_FIRMWARE = re.compile(r'\.(\d{4})$'), 7430

# What the device does: its own settings, no discharging, charging from the grid, a short charge that ends a standby.
OWN, HOLD, CHARGE, WAKE = 'own', 'hold', 'charge', 'wake'
# The settings may lie in memory that wears out: a block is ended or a charge started only this often.
CHANGE_S = 1800
# The settings are compared with those sent this often, first after SETTLE_S: until then the device may be taking them
# one after the other, after a restart for START_SETTLE_S. It may go on showing earlier ones for SHOWN_S.
CHECK_S, SETTLE_S, START_SETTLE_S, SHOWN_S = 60, 120, 20, 300
# Settings that are acknowledged but not shown are sent again this often, then while control is on only after LATE_S.
# There is a notice when none have been confirmed for UNCONFIRMED_S, however often they were changed.
REPEATS, LATE_S, UNCONFIRMED_S = 3, 21600, 1200
# After the release: a notice when they are still not confirmed after this long because they cannot be read.
UNREAD_S = 1800
# The settings the device had are given back again this much later after each refusal.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# In the setup PV, battery and grid fit the consumption of the house within this much, or this share of PV and battery:
# conversion takes some of their power.
FIT_W, FIT_SHARE = 200, .1
# The entered discharging power counts as reached within this much; also the least power that counts as charging.
STEP_W = 100
# The battery has to follow: no discharge while it is blocked, some charge while it is charged from the grid, and no
# power from the grid afterwards.
EFFECT_MARGIN_W, EFFECT_S, START_S = 300, 120, 300
# Near the end of a charge the device takes little power.
NEAR_SOC = 5
# A charge without effect is given up and tried again after CHANGE_S, but only this often in a row.
ATTEMPTS = 3
# After a block the battery may stay in standby although the house needs power: a short charge ends that.
STANDBY_S, WAKE_S, STANDBY_SOC, RESERVE_MARGIN = 600, 10, 20, 8


class LGESSError(HardwareAPIError):
    """The device answers, but refuses or forbids what is asked: one of the reasons in ``sdk/failures.py``.

    Safe text only: no credentials, addresses or answers of the device."""

    def __init__(self,message,reason):
        super().__init__(message)
        self.reason=reason


def forms(state,settings):
    """How the device may show what it was sent: it may end a charge of this plugin by itself."""
    return {settings} if state==OWN else {settings,(*settings[:2],0)}


def flag(directions,key):
    return directions.get(key)=='1'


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
        # Fingerprint of the certificate seen first, key of the session, and when a refused password may be tried again.
        self.fingerprint=self.session=self.retry_at=None

    def _exchange(self,method,path,payload):
        """One request on a connection of its own: (HTTP status, JSON object)."""
        # The certificate cannot be verified; it is compared before anything is sent.
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname,context.verify_mode=False,ssl.CERT_NONE
        connection=HTTPSConnection(self.host,self.port,timeout=TIMEOUT_S,context=context)
        try:
            connection.connect()
            seen=sha256(connection.sock.getpeercert(True)).digest()
            if self.fingerprint not in (None,seen):
                raise LGESSError('The device has another certificate than before','certificate_changed')
            self.fingerprint=seen
            connection.request(method,path,json.dumps(payload),{'Content-Type':'application/json'})
            try:
                response=connection.getresponse()
                body=response.read(MAX_RESPONSE)
            except (OSError,HTTPException):
                # The device may have carried out a command although its answer is lost.
                if (method,path)==COMMAND: self.on_command(payload)
                raise
        finally: connection.close()
        answer=json.loads(body)
        if not isinstance(answer,dict): raise ValueError('Expected a JSON object')
        return response.status,answer

    def _request(self,method,path,payload):
        try: return self.deadline.run(lambda: self._exchange(method,path,payload),DEADLINE_S)
        except LGESSError: raise
        except (OSError,HTTPException,ValueError):
            # Control repeats a command without a valid answer, like one that did not reach the device.
            if (method,path)==COMMAND: raise ConnectionError('LG ESS does not confirm a command') from None
            raise DeviceReadError('LG ESS request failed') from None

    def _login(self):
        if self.retry_at is not None and monotonic()<self.retry_at:
            raise LGESSError('The device refuses the password','credential_rejected')
        _,answer=self._request('PUT',LOGIN,{'password':self.password})
        if 'password' in str(answer.get('status')):  # "password mismatched"
            self.retry_at=monotonic()+RETRY_S
            raise LGESSError('The device refuses the password','credential_rejected')
        session=answer.get('auth_key')
        if answer.get('status')!='success' or not session:
            raise DeviceReadError('The device does not open a session')
        self.session=session

    def ask(self,method,path,values=None):
        """(HTTP status, answer) of a request in the session; one that has ended is opened again once."""
        for _ in range(2):
            if self.session is None: self._login()
            status,answer=self._request(method,path,{'auth_key':self.session,**(values or {})})
            # An ended session: 405 with {"auth": "auth_key failed"}.
            if status!=405 and 'auth' not in answer: return status,answer
            self.session=None
        raise DeviceReadError('The device does not keep the session')

    def home(self):
        """Statistics and directions of the energy flow, and whether the device is stopped or reports a fault."""
        _,answer=self.ask('POST',HOME)
        statistics,directions=answer.get('statistics'),answer.get('direction')
        if not isinstance(statistics,dict) or not isinstance(directions,dict):
            raise DeviceReadError('LG ESS gives no measurements')
        if not statistics: raise DeviceReadError('Empty measurements')
        # The Home 15 has other fields, with numbers in steps of 100 W.
        if not any(isinstance(statistics.get(key),str) for key in POWERS):
            raise LGESSError('Expected an LG ESS Home 8 or Home 10','device_unsupported')
        # A house always draws some power: without any the answer is empty.
        if not any(number(statistics.get(key)) for key in (*POWERS,SOC)): raise DeviceReadError('Empty measurements')
        operation,fault=(value if isinstance(value,dict) else {}
                         for value in map(answer.get,('operation','pcs_fault')))
        faulty=(operation.get('status')=='stop' or operation.get('mode')=='0'
                or fault.get('pcs_status') not in (None,'','pcs_ok'))
        return statistics,directions,faulty

    def battery_settings(self):
        """The battery settings as whole numbers in the order of ``KEYS``."""
        _,answer=self.ask('POST',BATTERY_SETTINGS)
        mode,level,charge=(answer.get(key) for key in SHOWN)
        values=SWITCH.get(str(mode)),bounded(number(level),0,100),SWITCH.get(str(charge))
        if None in values: raise DeviceReadError('The device does not report its battery settings')
        return values[0],round(values[1]),values[2]

    def command(self,settings):
        """Write the battery settings together; the device acknowledges them."""
        payload=dict(zip(KEYS,('on' if settings[0] else 'off',str(settings[1]),str(settings[2]))))
        status,answer=self.ask(*COMMAND,payload)
        if status>=500: raise ConnectionError('LG ESS does not confirm a command')
        if answer.get('status')!='success': raise LGESSError('The device refuses the settings','settings_refused')
        self.on_command(payload)

    def system(self,part):
        """What the device says about itself, e.g. its ``version`` or its battery (``batt``)."""
        _,answer=self.ask('POST',SYSTEM)
        return answer[part] if isinstance(answer.get(part),dict) else {}

    def controllable(self):
        """Whether the device software takes battery settings."""
        version=self.system('version')
        if not version: raise DeviceReadError('The device does not report its software')
        match=FIRMWARE.search(str(version.get('pms_version')).strip())
        return match is not None and int(match[1])>=FIRST_FIRMWARE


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
        # Whether the device takes battery settings, and whether those found allow the control since it was taken over.
        self.eligible=self.prepared=False
        # What the device does (None: not known), the settings it has or may have since the last command, and the last
        # change but a block. ``lost``: (state, how often in a row) of a command without an answer.
        self.state=self.sent=self.loosened_at=self.lost=None
        # What the device may show; None: what is remembered, as long as no command since a restart is certain.
        self.known=None
        # Since when nothing that was sent has been confirmed, and whether it has to be sent again.
        self.open_since=None
        self.again=False
        # The last command it may have received, and the last with other settings; before a restart there may have been
        # one only seconds ago.
        self.sent_at=self.replaced_at=monotonic()
        # When the settings were compared last, and how often they were sent again.
        self.checked_at=self.repeats=0
        # How often the own settings were refused since they were taken last.
        self.refusals=0
        # What the battery does against the command ('acts' or 'rests') and since when, whether the last measurements
        # tell; whether it was blocked before.
        self.deviation=None
        self.measured=self.rested=False
        self.standby_soc=100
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
        now=monotonic()
        begun=self.state==CHARGE or self.lost is not None and self.lost[0]==CHARGE
        return (self.grid_charge and self.failures<ATTEMPTS and (self.charge_after is None or now>=self.charge_after)
                and (begun or not self._too_soon(now)))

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
        """The powers the user has entered; the device reports none."""
        return self.maximum if self.enabled else None

    def _command_sent(self,payload):
        for key in KEYS: self.written(key,payload[key])

    # Reading

    def _refresh(self,now):
        """Ask the device for measurements unless the last answer is recent."""
        clock=monotonic()
        if self.answer is not None and clock-self.asked_at<POLL_S: return
        self._measure(now)
        if self.state==OWN: self._confirm_own(clock)

    def _measure(self,now):
        clock=monotonic()
        self.answer,self.asked_at=(*self.connection.home(),now),clock
        self._watch(clock)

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
        self._refresh(now)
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

    # Checking what the device does

    def _watch(self,now):
        """Note since when the battery does something else than commanded; without a value it needs nothing changes."""
        soc,watts,grid=self._flow()
        self.measured=watts is not None
        if watts is None: return
        kind=None
        # The own settings may charge from the grid themselves.
        ended=self.state==HOLD or self.state==OWN and not self.sent[2]
        if ended and watts>=EFFECT_MARGIN_W:
            if grid is None: self.measured=False
            elif grid>=EFFECT_MARGIN_W: kind='acts'
        elif self.state==HOLD:
            if watts<=-EFFECT_MARGIN_W: kind='acts'
        elif self.state==CHARGE:
            if watts>=STEP_W: self.failures=0
            elif watts<=-EFFECT_MARGIN_W: kind='rests'
            elif soc is None: self.measured=False
            elif soc<self.sent[1]-NEAR_SOC: kind='rests'
        elif self.rested and self.state in (OWN,None):
            if abs(watts)>=STEP_W: self.rested=False
            elif None in (soc,grid): self.measured=False
            elif grid>=EFFECT_MARGIN_W and soc>=self.standby_soc: kind='rests'
        if not self.measured: return
        if kind is None: self.deviation=None
        elif self.deviation is None or self.deviation[0]!=kind: self.deviation=(kind,now)

    def _deviates(self,seconds,kind,*states):
        """True when the battery has done this against the command in one of these states for this long."""
        return (self.state in states and self.measured and self.deviation is not None and self.deviation[0]==kind
                and monotonic()-self.deviation[1]>=seconds)

    def _known(self):
        """The settings the device may show without anybody else having set them."""
        if self.known is not None: return self.known
        levels=[level for level in map(self.held_settings.get,CHARGED) if level is not None]
        return {self._own(),BLOCKED,*((1,level,charging) for level in levels for charging in (0,1))}

    def _shown(self):
        """The battery settings; unexpected ones are read twice, as one answer alone may be wrong."""
        shown=self.connection.battery_settings()
        return shown if shown in self._known() else self.connection.battery_settings()

    def _certain(self,shown,state,now):
        """True if the device shows these settings since they were sent last, not from a time before that."""
        return shown in forms(state,self.sent) and now-self.replaced_at>=SHOWN_S

    def _compare(self,now):
        """What the device shows: True for the settings sent last, False for earlier ones, 'changed' for those of
        something else; None when it is too soon to say. ``again`` tells whether they have to be sent once more."""
        if now-self.checked_at<CHECK_S or now-self.sent_at<SETTLE_S: return None
        shown=self._shown()
        self.checked_at=now
        if shown not in self._known(): return 'changed'
        if self._certain(shown,self.state,now):
            self.open_since=None
            # Whoever sets earlier ones from now on is somebody else, also after a restart.
            self.known=forms(self.state,self.sent)
            kept=KEYS+CHARGED[:1]*(self.state==CHARGE)
            self.hold_limits(True,{key:value for key,value in self.held_settings.items() if key in kept})
            # As long as the device refuses the own settings, a block it shows does not end the notice.
            if not self.refusals: self._note(False)
            return True
        if shown in forms(self.state,self.sent): return None
        if now-self.open_since>=UNCONFIRMED_S: self._note(True)
        late=now-self.sent_at
        if late>=SHOWN_S:
            # After the release only these few times: the user may set the same by now.
            self.again=self.repeats<REPEATS or self.state!=OWN and late>=LATE_S
            self.repeats+=self.repeats<REPEATS
        return False

    def _note(self,failing):
        """One notice while the settings stay unconfirmed; it ends when they are confirmed."""
        error=HardwareAPIError('The device goes on showing earlier settings',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',include_partial=False,
                           failure_code='plugin_operation_failed',now=datetime.now(timezone.utc),brief=False)

    def _check_settings(self,now):
        """Refuse to go on when something else has changed the settings in effect."""
        if self.state in (HOLD,CHARGE) and self._compare(now)=='changed': self._lost()

    def _forget(self):
        """Nothing is left to be given back, and nothing to be confirmed."""
        self.state=self.sent=self.known=self.lost=self.open_since=None
        self.refusals=0
        self.hold_limits(False)
        self._note(False)

    def _lost(self):
        """These are the settings of the user or of another control now."""
        self._forget()
        raise LGESSError('Something else has changed the battery settings','settings_changed')

    def _confirm_own(self,now):
        """Forget the own settings once the device shows them again, or others the user has chosen meanwhile."""
        try:
            confirmed=self._compare(now)
            if self.again: self._send(OWN)
        except OSError:
            if self.limits_held is False: return  # Changed by something else just now.
            # The measurements are complete; the settings are compared again later.
            self.state,confirmed=OWN,None
            if now-self.open_since>=UNREAD_S: self._note(True)
        if confirmed: self._forget()

    # Writing

    def _check_device(self):
        """Before anything is written, also by a release: today another device may have this address."""
        if self.eligible: return
        if self.answer is None: self._refresh(datetime.now(timezone.utc))
        if not self.connection.controllable():
            raise LGESSError('The device software takes no battery settings','firmware_too_old')
        self.eligible=True

    def _ready(self,charges):
        """Right before a command: the device answers, runs and, for a charge, knows its battery."""
        self._measure(datetime.now(timezone.utc))
        self._check_fault()
        if charges and None in self._flow()[:2]: raise DeviceReadError('The device gives no measurements')

    def _check_fault(self):
        if self.answer[2]: raise LGESSError('The device is stopped or reports a fault','device_fault')

    def _noted(self):
        """The own settings as remembered, None if they are not."""
        noted=tuple(self.held_settings.get(key) for key in KEYS)
        return None if None in noted else noted

    def _own(self):
        """The settings of the device without this plugin."""
        noted=self._noted()
        if noted: return noted
        own=self.connection.battery_settings()
        if self.connection.battery_settings()!=own: raise DeviceReadError('The battery settings change')
        # A whole battery in reserve was left behind, e.g. by another control or under another address. Without a
        # readable note a charge may be one of this plugin as well.
        if own[0] and (own[1]==100 or own[2] and self.limits_held is not False):
            raise LGESSError('The own settings of the device are not known','own_settings_unknown')
        return own

    def _look(self):
        """What the device shows right before a command; refuse to go on when something else has set that."""
        shown,known=self._shown(),self._known()
        if shown in known: return shown
        if self.sent:
            # The device may still be taking the last command, one setting after the other.
            taking=all(value in {settings[place] for settings in known} for place,value in enumerate(shown))
            if not taking or monotonic()-self.sent_at>=SETTLE_S: self._lost()
        elif monotonic()-self.sent_at>=START_SETTLE_S: self._lost()
        else: raise DeviceReadError('The battery settings change')
        return shown

    def _remember(self,own,charge_to):
        """Keep the own settings of the device, also across a restart, before a command changes them."""
        targets=[self.held_settings.get(key) for key in CHARGED]
        if charge_to not in (None,targets[0]): targets=[charge_to,targets[0]]
        self.hold_limits(True,{key:value for key,value in zip((*KEYS,*CHARGED),(*own,*targets)) if value is not None})
        self.standby_soc=max(STANDBY_SOC,own[0]*own[1]+RESERVE_MARGIN)

    def _send(self,state,settings=None):
        """The only way to write: these battery settings, or the own ones of the device.

        Without an answer the state is not known afterwards; after a refusal everything is as before."""
        if state!=OWN: self._ready(settings[2])
        own,shown=self._noted(),None
        if own: shown=self._look()
        else: own=self._own()
        settings=settings or own
        if self.lost is not None and settings==self.sent:
            # The memory of the device may wear out: what was carried out is not repeated, the rest not in every cycle.
            if self._certain(shown,state,monotonic()): return self._taken(state,settings)
            if self.lost[1]>=REPEATS and monotonic()-self.sent_at<CHECK_S:
                raise ConnectionError('LG ESS does not confirm a command')
        held,noted=self.limits_held,self.held_settings
        self._remember(own,settings[1] if state in (CHARGE,WAKE) else None)
        try: self.connection.command(settings)
        except LGESSError:  # Nothing was changed.
            self.again=False
            self.hold_limits(bool(held),noted)
            raise
        except OSError:
            times=self.lost[1] if self.lost is not None else 0
            self._taken(state,settings)
            self.state,self.lost=None,(state,times+1)
            raise
        self._taken(state,settings)

    def _taken(self,state,settings):
        """The device has these settings now, or may have them."""
        if settings!=self.sent:
            self.replaced_at,self.repeats=self.sent_at,0
            if self.known is not None: self.known=self.known|forms(state,settings)
            if state in (OWN,CHARGE): self.loosened_at=monotonic()
        if state!=self.state: self.deviation=None
        self.state,self.sent,self.sent_at=state,settings,monotonic()
        self.lost,self.again=None,False
        if self.open_since is None: self.open_since=self.sent_at

    def _too_soon(self,now):
        return self.loosened_at is not None and now-self.loosened_at<CHANGE_S

    def _change(self,state,settings):
        """Block the battery or charge it."""
        same=self.state==state and self.sent==settings
        if same and not self.again: return
        try: self._send(state,settings)
        except LGESSError as error:
            if not same or error.reason!='settings_refused': raise
            # Acknowledged before, but neither shown nor taken again: it stays unconfirmed. Whether the battery follows
            # is checked anyway.
            return

    def _give_back(self):
        """Write back the own settings; without a command of this plugin nothing is written."""
        if self.limits_held is False or self.state==OWN: return
        woken=self.state==WAKE
        self._send(OWN)
        self.refusals=0
        self.rested=not woken

    def _wake(self):
        """End a standby with a short charge, or say that the user has to."""
        self.rested=False
        if self.grid_charge:
            try: return self._send(WAKE,PULSE)
            except LGESSError as error:
                if error.reason!='settings_refused': raise
        _LOGGER.warning('lg_ess battery_standby: the battery stays in standby after it was blocked; stop and start the '
                        'device in the app of LG')

    # Commands

    def _refuse_charge(self,message):
        """Control holds the charge instead until the next attempt."""
        self.charge_after=monotonic()+CHANGE_S
        raise GridChargeUnavailable(message)

    def _charge(self,command):
        """Charge from the grid up to the state of charge of the command."""
        # Less may be all that the grid connection allows; the device cannot charge with it.
        if round(command.charge_w)<round(self.maximum[0]):
            self._refuse_charge('The device only charges with its full power')
        if self._deviates(START_S,'rests',CHARGE):
            self.failures+=1
            self._refuse_charge('The battery does not follow the charging command')
        try: self._change(CHARGE,(1,100 if command.max_soc is None else round(command.max_soc),1))
        except LGESSError as error:
            if error.reason!='settings_refused': raise
            self._refuse_charge('The device refuses to charge from the grid')

    def _regulate_itself(self,now):
        """Leave the battery to the device with its own settings."""
        if self.state==WAKE and now-self.sent_at<WAKE_S: return
        # Not before the device shows its own settings again: until then it may still be blocked.
        if self._deviates(STANDBY_S,'rests',None): return self._wake()
        self._check_effect(OWN)
        try: self._give_back()
        except LGESSError as error:
            if error.reason!='settings_refused': raise
            # The battery stays blocked. Nothing was written, so the next attempt follows soon, then less often.
            self.refusals+=1
            if self.refusals>=REPEATS: self._note(True)
            self.loosened_at=now-CHANGE_S+min(REFUSED_MOST_S,self.refusals*REFUSED_STEP_S)
            self._change(HOLD,BLOCKED)

    def _check_effect(self,state):
        if self._deviates(EFFECT_S,'acts',state):
            raise LGESSError('The battery does not follow the battery settings','readback_mismatch')

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off, has no effect or has to wait')
        self._refresh(datetime.now(timezone.utc))
        self._check_fault()
        self._check_device()
        if not self.prepared:
            # A block that was found has to be known also when nothing is limited.
            self._own()
            self.prepared=True
        now=monotonic()
        self._check_settings(now)
        if command.mode=='grid_charge': return self._charge(command)
        discharge=0 if command.mode=='block_discharge' else command.discharge_w
        # A limit is kept without a command if it covers the whole power, or all that the house needs right now.
        needed=self.maximum[1] if command.net_demand_w is None else min(self.maximum[1],command.net_demand_w)
        waits=self.state in (HOLD,CHARGE) and self._too_soon(now)
        if discharge>0 and discharge>=needed-STEP_W and not waits: return self._regulate_itself(now)
        self._change(HOLD,BLOCKED)
        self._check_effect(HOLD)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the own settings of the device, also when control is switched off by now."""
        self.prepared=False
        if self.limits_held is False: return
        self._check_device()
        try: self._give_back()
        except LGESSError as error:
            # What something else has set stays.
            if error.reason!='settings_changed': raise


PLUGINS=(LGESS,)
