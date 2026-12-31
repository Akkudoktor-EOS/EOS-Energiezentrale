"""Anker SOLIX storages over Modbus TCP: Solarbank Max, Max AC and 4, XE, XE AC and X1; the Power Dock only for reading.

Registers, units and signs are those of Anker's documents "Anker SOLIX Modbus Protocol" (V1.0.0 of 26.10.2026) and "X1
Series Modbus Protocol" (V1.0.0 of 07.08.2025). The product codes, the Solarbank 4 and the Power Dock follow Anker's
integration (https://github.com/anker-charging/ha-anker-solix-official), the word order of the X1 and its additional
work mode follow https://github.com/afewyards/anker-x1-ha; evcc (https://github.com/evcc-io/evcc) uses the same
registers. All three are under the MIT licence.

These devices have no limit for charging or discharging, only a power they are told in the mode for third-party control.
Control (off by default) therefore knows two states: the storage regulates itself for self-consumption, or it rests at
0 W. A limit in between becomes the state that stays within it, judged by what the house needs at the moment. If Home
Assistant fails, a Solarbank goes on resting until it runs again; the X1 returns to self-consumption after a time limit.

Charging from the grid is not offered. A Solarbank has no time limit: it would go on charging until it is full. For the
X1 the document names one (register 10080), but evcc reports that it does not take effect.
"""
from dataclasses import replace
from math import floor
from time import monotonic
from zlib import crc32

from ._transport.modbus_device import ModbusDevice, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, bounded, house_consumption,
    parameters, plugin_operation, report_plugin_read,
)

# Model name (X1) and serial number, whose characters 4 to 7 are the product code (Solarbank).
MODEL, MODEL_WORDS, IDENTITY_WORDS = 10090, 10, 22
# Input registers: state of the plant (+0), PV (+2), AC (+6), battery (+8) and grid power (+12), state of charge (+14).
PLANT, PLANT_WORDS, X1_PV, CAPACITY = 10000, 15, 10183, 10250
STANDBY, FAULT = 3, 4
# States that say whether there is a grid; standby and a fault do not. Others are not documented.
SUPPLY = {1:'grid',2:'backup'}
# Anker does not say that a storage without the grid is never in standby: that only confirms a grid reported within
# this time, after which control no longer relies on a report either.
SUPPLY_S = 120
# Holding registers: clock (+0), work mode (+4) and the power in W of third-party control, output positive (+11).
CLOCK, SETTINGS_WORDS, WORK_MODE, SETPOINT = 10060, 13, 10064, 10071
SELF_CONSUMPTION, THIRD_PARTY = 0, 3
# What the X1 shows once the app has chosen its mode; it cannot be chosen again over Modbus.
SET_BY_APP = 20
# Names of the settings in the write monitor, and in the values remembered for the release.
SETTINGS = {WORK_MODE:'work_mode',SETPOINT:'power_setpoint'}
# Besides the power, a fingerprint of the serial number is remembered: which storage is to be released.
DEVICE = 'device'

# Product codes: storages without PV inputs of their own, those with them, and the Power Dock of older storages.
AC_STORAGES = frozenset({'DMWH','DMXU','E25H','DNMS','DPP4','DNN3'})
PV_STORAGES = frozenset({'DMY6','DN9U','DPTK','DNMT','DPP5','DNN4','DRE4','E3DS','DN7M','DPM4'})
DOCKS = frozenset({'DLSF','DKL5','DM4F'})

HIGHEST_READING_W, HIGHEST_CAPACITY_WH = 100000, 1000000
# The greatest powers the user may enter; the largest device of the maker has 12 kW.
LOWEST_W, HIGHEST_W = 100, 15000
# Limits count as reached within this much.
STEP_W = 100
# A resting storage regulates itself again only from this surplus or demand on, so that it does not swing around 0 W.
MARGIN_W = 200
# Whether the work mode wears out memory is not known: a rest is ended at most this often as long as the discharge is
# limited. It starts at once.
CHANGE_S = 600
# Settings may be all 0, but so is an empty answer: without a clock that counts when it is seen this often in a row.
DOUBTS = 3
# Until then a setting may still be shown as before. One that is not shown by then is written again, this often in a
# row, then reported and, while control is on, written again only after LATE_S.
SETTLE_S, REPEATS, LATE_S = 360, 3, 21600
# After the release the settings are read this often until the storage shows it.
CHECK_S = 60
# A release that cannot be read back is reported after this long.
UNREAD_S = 1800
# If the storage refuses to regulate itself, that is tried again with the next command, and after each further refusal
# this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# A battery that does not rest is told so once more, then reported.
EFFECT_MARGIN_W, REPEAT_S, EFFECT_S = 300, 75, 150


def text(words,order='big'):
    return b''.join(word.to_bytes(2,order) for word in words).decode('ascii','replace')


class AnkerConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        # The X1 sends the low word of a number first, all others the high word.
        self.x1=False
        # Whether the storage has PV inputs of its own (None: not known), and whether it can be controlled.
        self.own_pv=None
        self.controllable=False
        # The last state, what the storage has said last about the grid, and when it was read last (clock of control).
        self.state=self.supply=self.now=None
        # A fingerprint of model and serial number.
        self.device=None
        # A device without a meter shows 0 W for the grid all the time, one without a clock no time.
        self.metered=self.clocked=False
        self.empty=0

    def identify(self):
        try: words=self.inputs(MODEL,IDENTITY_WORDS,'identity')
        except ModbusError as error:
            if not refused(error): raise
            words=None
        if words is not None and not any(words): self.unread('identity',MODEL,IDENTITY_WORDS)
        code=text(words[MODEL_WORDS:])[3:7] if words else ''
        self.x1=bool(words) and text(words[:MODEL_WORDS],'little').startswith('X1-')
        if not self.x1 and code not in AC_STORAGES|PV_STORAGES|DOCKS:
            self.fail('identity',MODEL,'Expected an Anker SOLIX storage','device_identity',IDENTITY_WORDS)
        self.own_pv=None if self.x1 or code in DOCKS else code in PV_STORAGES
        self.controllable=self.x1 or code not in DOCKS
        # What was seen of the same storage before goes on to count.
        device=crc32(b''.join(word.to_bytes(2,'big') for word in words))
        if device!=self.device: self.device,self.metered,self.clocked,self.empty=device,False,False,0

    def confirm(self):
        """Before anything is written: which storage answers right now, and what it does.

        ``identity`` alone may be some minutes old, and a device that is only read may have the address by now."""
        self.identified=None
        self.identity()
        if not self.controllable:
            self.fail('identity',MODEL,'This device is only read','device_identity',IDENTITY_WORDS)
        self.note_state(self.inputs(PLANT,1,'state')[0])

    def note_state(self,state):
        """Everything that depends on the state is noted here, whoever has asked for it."""
        if not state: self.unread('telemetry',PLANT)
        self.state=state
        told,known=SUPPLY.get(state),self.supply
        # A report without a time would pause the control; the first reading follows soon.
        if self.now is None: return
        if told: self.supply=PowerSupplyReading(told,self.now)
        elif known is None or state==FAULT: return
        # Backup keeps the time of its report; the pause for it lasts until the grid is reported again.
        elif state!=STANDBY: self.supply=PowerSupplyReading('unknown',None)
        elif known.mode=='grid' and (self.now-known.sample).total_seconds()<SUPPLY_S:
            self.supply=replace(known,sample=self.now)

    def on_backup(self):
        """Whether the storage supplies the house without the grid, as far as it has said so."""
        return (SUPPLY.get(self.state) or self.supply is not None and self.supply.mode)=='backup'

    def number(self,words,*,signed=True):
        """Two words in the order of the device as one value."""
        low,high=words if self.x1 else reversed(words)
        value=high<<16 | low
        return value-(1<<32) if signed and value>>31 else value

    def read(self,now=None):
        """State of charge and the powers of PV, AC side, battery (output positive) and grid (import positive)."""
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        words=self.inputs(PLANT,PLANT_WORDS,'telemetry')
        self.now=now
        self.note_state(words[0])
        values={'battery_soc':(bounded(words[14],0,100),PLANT+14)}
        for key,address in (('solar',PLANT+2),('inverter_ac',PLANT+6),('battery',PLANT+8),('grid',PLANT+12)):
            values[key]=self.number(words[address-PLANT:address-PLANT+2]),address
        if self.x1: values['solar']=self.number(self.inputs(X1_PV,2,'solar')),X1_PV
        elif self.own_pv is False: values['solar']=0,PLANT+2
        self.metered=self.metered or values['grid'][0]!=0
        result={}
        for key,(value,address) in values.items():
            least=0 if key=='solar' else -HIGHEST_READING_W
            result[key]=value if key=='battery_soc' else bounded(value,least,HIGHEST_READING_W)
            if key=='grid' and (not self.grid or not self.metered): result[key]=None
            if result[key] is None and (key!='grid' or self.grid):
                for name in ('battery_charge','battery_discharge') if key=='battery' else (key,):
                    self.problem(name,address,1 if key=='battery_soc' else 2,45,
                                 'out_of_range' if value else 'not_reported')
        return result

    def settings(self):
        """The work mode and the power set for third-party control."""
        words=self.holdings(CLOCK,SETTINGS_WORDS,'settings')
        self.clocked=self.clocked or any(words[:2])
        self.empty=0 if any(words) else self.empty+1
        if self.empty and (self.clocked or self.empty<DOUBTS): self.unread('settings',CLOCK,SETTINGS_WORDS)
        return words[WORK_MODE-CLOCK],self.number(words[SETPOINT-CLOCK:])

    def set_mode(self,mode):
        self.send(WORK_MODE,mode,SETTINGS[WORK_MODE])

    def stop(self):
        """Set the power of third-party control to 0 W."""
        self._request(SETTINGS[SETPOINT],SETPOINT,2,lambda: self.client.send(SETPOINT,[0,0]))


class AnkerModbus(BatteryDriver):
    info=PluginInfo('anker_modbus','Anker SOLIX / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_max_charge_w','Greatest charging power (W)','number',required=False),
        PluginField('battery_max_discharge_w','Greatest discharging power (W)','number',required=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    uses_dispatch_context=True
    #: The storage would refuse it: see the head of this file.
    grid_charge_available=False

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=AnkerConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        self.most=[]
        for key in ('battery_max_charge_w','battery_max_discharge_w'):
            watts=values[key]
            if watts in (None,''):
                if self.enabled: raise PluginParameterError('Control needs the powers of the battery',key)
            elif not LOWEST_W<=watts<=HIGHEST_W: raise PluginParameterError('Invalid battery power',key)
            else: self.most.append(floor(watts))
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self._begin()

    def _begin(self):
        """Nothing is known about commands to the storage at this address."""
        # Whether the storage rests at a command of this plugin; None: a command may not have arrived.
        self.resting=False
        # When something was written last, when a rest was ended last, and when the settings were compared last.
        self.sent_at=self.ended_at=self.checked_at=None
        # Since when control has given the storage back, so that a later change is the user's.
        self.released_at=None
        # How often in a row the storage did not show the last command.
        self.repeats=0
        # Until when the end of a rest waits after a refusal, and how often in a row it was refused.
        self.refusals=(0,0)
        # Since when the battery does not rest, and whether that was sent once more.
        self.moving_since=None
        self.repeated=False

    def _written_register(self,address,words):
        self.written(SETTINGS.get(address,f'register_{address}'),
                     self.connection.number(words) if address==SETPOINT else words[0])

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def _read(self,states,now):
        connection=self.connection
        try: values=connection.read(now)
        except OSError as error: return supply_alone(self,error,connection.supply,now)
        soc,battery=values.pop('battery_soc'),values.pop('battery')
        self._watch(battery,values['solar'])
        self._confirm_release(now)
        values['house_total']=house_consumption(values['inverter_ac'],values['grid'])
        charge,discharge,stamp=(None,)*3 if battery is None else (max(0,-battery),max(0,battery),now)
        return BatteryReading(soc,charge,discharge,None if soc is None else now,stamp,stamp,
                              {key:Measurement(value,None if value is None else now)
                               for key,value in values.items() if key in self.measurement_keys},connection.supply)

    def nameplate(self):
        """Capacity, whether PV hangs on the storage as well, and whether it measures the grid."""
        connection=self.connection
        try:
            values=connection.read()
            words=connection.optional(connection.inputs,CAPACITY,2,'nameplate')
            size=bounded(connection.number(words,signed=False)*100,1,HIGHEST_CAPACITY_WH) if words else None
            return BatteryNameplate(size,hybrid=connection.own_pv,grid_meter=True if values['grid'] else None)
        finally: self.client.close()

    def power_limits(self,states):
        """The powers the user has entered: what the storage says itself follows the command of the moment."""
        return tuple(self.most) if self.enabled else None

    # What the storage does

    def _watch(self,battery,solar):
        """Note since when the battery does not rest; a Solarbank goes on charging from its own PV inputs."""
        # A value that is missing says nothing about the battery.
        if self.resting and (battery is None or solar is None and battery<-EFFECT_MARGIN_W): return
        moving=self.resting and (battery>EFFECT_MARGIN_W or solar is not None and -battery>solar+EFFECT_MARGIN_W)
        if not moving: self.moving_since,self.repeated=None,False
        elif self.moving_since is None: self.moving_since=monotonic()

    def _moves(self,seconds):
        return self.moving_since is not None and monotonic()-self.moving_since>=seconds

    def _driven_elsewhere(self,mode,power):
        """The reason why the storage follows something else than this plugin and its self-consumption, or None.

        'not_acknowledged': it may be this plugin or another control."""
        if mode==THIRD_PARTY:
            if not self.limits_held: return 'forcible_foreign'
            # This plugin only ever sets 0 W; until that is shown, the power that was set before may be, but not later.
            if not power:
                self._hold(0)
                return None
            before=self.held_settings.get(SETTINGS[SETPOINT])
            # Without the remembered power it is not known whose power this is.
            if before is None: return 'not_acknowledged'
            return None if abs(power)==before else 'forcible_foreign'
        return None if mode==SELF_CONSUMPTION or self.connection.x1 and mode==SET_BY_APP else 'storage_mode'

    def _compare(self,mode,power,now):
        """Compare the settings with the last command; one that was not carried out counts as not sent."""
        if self.sent_at is None or self.resting is None or monotonic()-self.sent_at<SETTLE_S: return
        late=(mode,power)!=(THIRD_PARTY,0) if self.resting else mode==THIRD_PARTY
        self._note(late and self.repeats>=REPEATS,now)
        if not late:
            self.repeats=0
            if not self.resting: self._forget()
        # After the release only the few times: the user may have chosen that mode meanwhile.
        elif self.repeats<REPEATS or self.released_at is None and monotonic()-self.sent_at>=LATE_S:
            self.repeats=min(self.repeats+1,REPEATS)
            self.resting=None

    def _note(self,failing,now):
        """One notice while the storage does not show the last command."""
        error=HardwareAPIError('The storage goes on showing another mode',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _confirm_release(self,now):
        """After the release: write it again if the storage does not show it, and clear the mark once it does."""
        clock=monotonic()
        if (self.released_at is None or not self.limits_held or self.sent_at is None or clock-self.sent_at<SETTLE_S
                or self.checked_at is not None and clock-self.checked_at<CHECK_S): return
        self.checked_at=clock
        try:
            self._confirm_device()
            mode,power=self.connection.settings()
            # So long after the release another power is not this plugin's, also if the one before is not known.
            if self._driven_elsewhere(mode,power): return self._forget()
            self._compare(mode,power,now)
            if self.resting is None: self._give_back()
        except OSError:
            # The measurements are complete; the settings are compared again later.
            self.connection.diagnostics['failure']=None
            if clock-self.released_at>=UNREAD_S: self._note(True,now)

    def _hold(self,power):
        """Mark that this storage may rest at a command of this plugin; ``power``: what may be shown until 0 W are."""
        self.hold_limits(True,{SETTINGS[SETPOINT]:power,DEVICE:self.connection.device})

    def _same_device(self):
        """Whether the storage that is to be released is the one that answers at this address today."""
        return self.held_settings.get(DEVICE,self.connection.device)==self.connection.device

    def _forget(self):
        """Nothing of this plugin is in the storage any more."""
        self.resting,self.sent_at=False,None
        self.hold_limits(False)

    # Commands

    def _fits(self,command):
        """True when the storage stays within the limits of the command if it is left to regulate itself."""
        charge,discharge=command.charge_w,0 if command.mode=='block_discharge' else command.discharge_w
        need=command.net_demand_w
        margin=MARGIN_W if self.resting else 0
        for limit,most,flow in ((charge,self.most[0],None if need is None else -need),(discharge,self.most[1],need)):
            if flow is None: fits=limit>=most-STEP_W
            elif limit<STEP_W: fits=flow<-margin
            else: fits=min(most,flow)<=limit+STEP_W
            if not fits: return False
        return True

    def _rest(self,power):
        """Keep the battery at 0 W; ``power``: what is set for third-party control so far."""
        if self.resting: return
        connection=self.connection
        self._hold(abs(power))
        self.sent_at,self.resting=monotonic(),None
        # The mode puts the power that is set into effect: where possible, that is 0 W before.
        if power:
            try: connection.stop()
            except ModbusError as error:
                # Outside of third-party control a Solarbank takes no power, so it gets 0 W right afterwards.
                if not refused(error): raise
        connection.set_mode(THIRD_PARTY)
        try: connection.stop()
        except ModbusError as error:
            if not refused(error): raise
            # With 0 W set already the storage rests nevertheless; any other power must not take effect.
            if power:
                self._give_back()
                connection.fail(SETTINGS[SETPOINT],SETPOINT,'The storage does not take the power','not_acknowledged',2)
        self.resting=True

    def _give_back(self):
        """Back to self-consumption, with a power of 0 W for the next time."""
        self.sent_at,self.resting=monotonic(),None
        try: self.connection.stop()
        except ModbusError as error:
            # Outside of third-party control a Solarbank takes no power.
            if not refused(error): raise
        self.connection.set_mode(SELF_CONSUMPTION)
        self.resting,self.ended_at=False,self.sent_at

    def _regulate_itself(self,command):
        now,(until,tries)=monotonic(),self.refusals
        if self.resting is False: return
        # The control counts on a discharge it allows in full, and without the grid the house needs the storage; with
        # any other command the rest may go on for a while.
        waits=not self.connection.on_backup() and (
            command.mode=='block_discharge' or command.discharge_w<self.most[1]-STEP_W)
        if waits and (now<until or self.resting and self.ended_at is not None and now-self.ended_at<CHANGE_S): return
        try: self._give_back()
        except ModbusError as error:
            if not refused(error): raise
            if not waits:
                self.connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'The storage does not end the rest',
                                     'not_acknowledged')
            self.refusals=(now+min(REFUSED_MOST_S,tries*REFUSED_STEP_S),tries+1)
        else: self.refusals=(0,0)

    def _confirm_device(self):
        """Before the release: only the storage that rests at a command of this plugin gets it."""
        self.connection.confirm()
        if not self._same_device():
            self.connection.fail('identity',MODEL,'Another storage than the one that rests has this address',
                                 'device_identity',IDENTITY_WORDS)

    @plugin_operation('apply')
    def _apply(self,command,states):
        self.released_at=None
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not offered')
        connection=self.connection
        connection.confirm()
        if connection.state==FAULT:
            connection.fail('telemetry',PLANT,'The storage reports a fault','telemetry_missing')
        # Another storage has this address: nothing that was sent or remembered is about it.
        if not self._same_device():
            self._begin()
            self.hold_limits(False)
        mode,power=connection.settings()
        reason=self._driven_elsewhere(mode,power)
        if reason:
            # Nothing of this plugin is left then, so the release must not touch the storage either.
            if self.limits_held and reason!='not_acknowledged': self._forget()
            connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'The storage is driven by something else',reason)
        # A rest from before a restart is sent again, or ended.
        if self.limits_held and self.sent_at is None: self.resting=None
        self._compare(mode,power,None)
        # Without the grid the storage alone supplies the house; control pauses with the next reading.
        if connection.on_backup() or self._fits(command): return self._regulate_itself(command)
        if self._moves(EFFECT_S):
            connection.fail(SETTINGS[SETPOINT],SETPOINT,'The battery does not rest','readback_mismatch',2)
        if self._moves(REPEAT_S) and not self.repeated: self.resting,self.repeated=None,True
        self._rest(power)

    @plugin_operation('release')
    def _release(self,states):
        """Back to self-consumption; without a command of this plugin nothing is written."""
        if self.released_at is None: self.released_at=monotonic()
        if self.limits_held is False or self.resting is False and self.sent_at is not None: return
        connection=self.connection
        self._confirm_device()
        mode,power=connection.settings()
        if self.limits_held is None:
            # The remembered marks cannot be read: whether the storage rests at a command of this plugin is not known.
            if mode==THIRD_PARTY:
                connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'Unknown who controls the storage','forcible_foreign')
            return self._forget()
        # Chosen in the app or taken over by another control meanwhile: that stays.
        reason=self._driven_elsewhere(mode,power)
        if reason=='not_acknowledged':
            connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'Not known who controls the storage',reason)
        if reason: return self._forget()
        self._give_back()


PLUGINS=(AnkerModbus,)
