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

from ._transport.kept_settings import DEVICE, KeptSettings
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused, supply_alone
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement, PluginField,
    PluginInfo, PluginParameterError, PowerSupplyReading, bounded, house_consumption, parameters, plugin_operation,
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
# Stands for third-party control with another power than 0 W, which this plugin never sets.
DRIVEN = 0x10000
# What the X1 shows once the app has chosen its mode; it cannot be chosen again over Modbus.
SET_BY_APP = 20
# Names of the settings in the write monitor; the mode is remembered for the release.
SETTINGS = {WORK_MODE:'work_mode',SETPOINT:'power_setpoint'}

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
# The same for its share of the demand in a group.
SHARE_W = 50
# Whether the work mode wears out memory is not known: a rest is ended at most this often as long as the discharge is
# limited. It starts at once.
CHANGE_S = 600
# Settings may be all 0, but so is an empty answer: without a clock that counts when it is seen this often in a row.
DOUBTS = 3
# If the storage refuses to regulate itself, that is tried again with the next command, and after each further refusal
# this much later.
REFUSED_STEP_S, REFUSED_MOST_S = 10, 60
# A battery with more power than this does not rest.
EFFECT_MARGIN_W = 300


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
        # A fingerprint of model and serial number, and when the storage was asked for it and its state right away last.
        self.device=self.confirmed_at=None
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

    def confirm(self,since):
        """Before anything is written: which storage answers since ``since``, and what it does.

        ``identity`` alone may be some minutes old, and a device that is only read may have the address by now."""
        if self.confirmed_at is not None and self.confirmed_at>=since: return
        self.identified=None
        self.identity()
        if not self.controllable:
            self.fail('identity',MODEL,'This device is only read','device_identity',IDENTITY_WORDS)
        self.note_state(self.inputs(PLANT,1,'state')[0])
        self.confirmed_at=monotonic()

    def note_state(self,state):
        """Everything that depends on the state is noted here, whoever has asked for it."""
        if not state: self.unread('telemetry',PLANT)
        self.state=state
        told,known=SUPPLY.get(state),self.supply
        # Without a time, before the first reading, a report would count as an old one; the reading follows soon.
        if told:
            if self.now is not None: self.supply=PowerSupplyReading(told,self.now)
        # May be a power cut: no control until the grid is reported.
        elif state not in (STANDBY,FAULT): self.supply=PowerSupplyReading('unknown',None)
        # Backup keeps the time of its report; the pause for it lasts until the grid is reported again.
        elif (state==STANDBY and known is not None and known.mode=='grid'
              and (self.now-known.sample).total_seconds()<SUPPLY_S):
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
        self.metered=self.metered or bool(bounded(values['grid'][0],-HIGHEST_READING_W,HIGHEST_READING_W))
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


class AnkerSettings(KeptSettings):
    """The work mode: third-party control at 0 W for a rest, then the one of the user again.

    The power is no setting of the user. The mode puts the one that is set into effect, so it has to be 0 W before.
    """
    SETTINGS={WORK_MODE:SETTINGS[WORK_MODE]}
    RANGES={WORK_MODE:range(DRIVEN+1)}
    # Without the remembered values nobody knows whether another control rests or drives the storage.
    BLOCKS={WORK_MODE:(THIRD_PARTY,DRIVEN)}
    STAGE='power_limits'
    # A reading and the command that follows it ask once.
    MAX_AGE_S,SETTLE_S=5,360

    def __init__(self,driver,connection):
        super().__init__(driver,connection)
        # Whether the mode of the last write may have reached the storage.
        self.sent=False
        # Without usable remembered values: whether the release waits for the storage to show that it regulates itself,
        # and since when it does.
        self.looking,self.free_since=False,None

    def own(self):
        """Without the storage they belong to, remembered values may be those of another plugin at this address."""
        return super().own() if DEVICE in self.driver.held_settings else dict.fromkeys(self.SETTINGS)

    def read(self,since):
        mode,power=self.connection.settings()
        if self.connection.x1 and mode==SET_BY_APP: mode=SELF_CONSUMPTION
        return {WORK_MODE:DRIVEN if mode==THIRD_PARTY and power else mode}

    def write(self,words):
        mode,self.sent=words[WORK_MODE],False
        if mode==THIRD_PARTY: self._clear_power()
        # Taken over by another control, or chosen by the user and in effect already.
        elif mode==DRIVEN or mode!=SELF_CONSUMPTION and self.read(monotonic())[WORK_MODE]==mode: return
        else: self._stop()
        self.sent=True
        self.connection.set_mode(mode)
        if mode==THIRD_PARTY: self._stop()

    def _clear_power(self):
        """The mode must not put a power from before into effect, not even for as long as an answer gets lost."""
        if not self.connection.settings()[1]: return
        taken=self._stop()
        if self.connection.settings()[1]:
            self.connection.fail(SETTINGS[SETPOINT],SETPOINT,'A power from another control is still set',
                                 'readback_mismatch' if taken else 'forcible_foreign',2)

    def _stop(self):
        """Set 0 W; False when the storage refuses that, as a Solarbank does outside of third-party control."""
        try: self.connection.stop()
        except ModbusError as error:
            if not refused(error): raise
            return False
        return True

    def refused(self,error):
        return not self.sent or refused(error)

    def possible(self,address,word,own):
        return word==THIRD_PARTY

    def device(self,since):
        self.connection.confirm(since)
        return self.connection.device

    def give_back(self):
        """Without usable remembered values nothing is written, but self-consumption leaves nothing to be given back.

        A rest from before may be shown late, so the mark only ends when the storage has shown nothing else for that
        long; ``confirm`` goes on looking."""
        if self.driver.limits_held is not False and None in self.own().values():
            self.looking,since=True,monotonic()
            self.device(since)
            if self.read(since)[WORK_MODE]==SELF_CONSUMPTION:
                if self.free_since is None: self.free_since=since
                if since-self.free_since<self.SETTLE_S: return
                self._note(False,self.connection.now)
                self.driver.hold_limits(False)
            self.free_since=None
        super().give_back()

    def confirm(self,now):
        if not self.looking or self.driver.limits_held is False or None not in self.own().values():
            return super().confirm(now)
        failure=self.connection.diagnostics['failure']
        try: self.give_back()
        except OSError as error:
            self.connection.diagnostics['failure']=failure
            # The rest has turned up: the user has to end it.
            if getattr(error,'reason',None)=='power_limits_invalid': self._note(True,now)

    def leave(self):
        """Once another control drives the storage, nothing of this plugin is left in it to be given back."""
        if self.driver.limits_held and self.own()[WORK_MODE]==DRIVEN:
            self._note(False,self.connection.now)
            self.driver.hold_limits(False)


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
        self.limits=AnkerSettings(self,self.connection)
        # When a rest was ended last, until when its end waits after a refusal, and how often in a row it was refused.
        self.ended_at=None
        self.refusals=(0,0)
        # How many commands in a row were a rest, whether the storage was read since the last one, whether it belongs to
        # a group, and whether the present command has told that and ends a rest nobody has asked for.
        self.rests,self.fresh,self.grouped,self.joined=0,True,False,False

    def _written_register(self,address,words):
        self.written(SETTINGS.get(address,f'register_{address}'),
                     self.connection.number(words) if address==SETPOINT else words[0])

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def _read(self,states,now):
        connection,self.fresh=self.connection,True
        try:
            values=connection.read(now)
            soc,battery=values.pop('battery_soc'),values.pop('battery')
            self.limits.watch(self._moves(battery,values['solar']),battery)
        except OSError as error: return supply_alone(self,error,connection.supply,now)
        finally:
            # What was sent is compared also when the measurements are missing.
            self.limits.confirm(now)
            self.limits.leave()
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

    @property
    def resting(self):
        """True while the storage has acknowledged a rest of this plugin, and not its end."""
        return self.limits.limit(WORK_MODE) is not None

    def _moves(self,battery,solar):
        """Whether the battery does not rest although it should; None if the reading does not tell."""
        if not self.resting: return False
        # The power of the X1 is that of its battery; a Solarbank goes on charging from its own PV inputs.
        if self.connection.x1: solar=0
        if battery is None or solar is None and battery<-EFFECT_MARGIN_W: return None
        return battery>EFFECT_MARGIN_W or solar is not None and -battery>solar+EFFECT_MARGIN_W

    # Commands

    def _passing(self,command):
        """Whether the command is only the rest a group sends before every new direction.

        The share of each storage follows without a reading in between, which tells that there is a group. Carried out
        every time, all of them would rest whenever the house changes between surplus and demand."""
        rest=not command.charge_w and not command.discharge_w
        rests,self.rests=self.rests,self.rests+1 if rest else 0
        told=rests>0 and not self.fresh
        self.fresh=False
        # The first rest of all was carried out before that was known.
        self.joined=told and not self.grouped
        self.grouped=self.grouped or told
        # Without any demand of the house nothing flows anyway.
        return rest and self.grouped and (not rests or command.net_demand_w==0 and not self.resting)

    def _counted_on(self,command):
        """Whether the storage is to cover the house or a vehicle, and only has to regulate itself for that.

        The vehicle may not draw its power yet; until then the storage may go on charging from the surplus. In a group
        the storage follows the meter of the whole house, of which the command names only its share."""
        return 0<command.required_discharge_w<=self.most[1] or (
            self.grouped and command.mode!='block_discharge' and command.discharge_w>0)

    def _fits(self,command):
        """True when the storage stays within the limits of the command if it is left to regulate itself."""
        if self._counted_on(command): return True
        charge,discharge=command.charge_w,0 if command.mode=='block_discharge' else command.discharge_w
        need=command.net_demand_w
        margin=MARGIN_W if self.resting and not self.joined else 0
        for limit,most,flow in ((charge,self.most[0],None if need is None else -need),(discharge,self.most[1],need)):
            # A block holds whatever is known of the demand.
            if not limit: fits=flow is not None and flow<-margin
            # In a group the limit is only the share of this storage in a surplus that it follows as a whole.
            elif self.grouped or limit>=most-STEP_W: fits=True
            elif flow is None: fits=False
            else: fits=flow<=limit+STEP_W
            if not fits: return False
        return True

    def _may_wait(self,command):
        """Whether a rest may go on for a while: not when the control or, without the grid, the house counts on it."""
        # Nor for its share in a group, unless that is so small that it may be gone again with the next command.
        if self.connection.on_backup() or self.joined or self._counted_on(command) and not (
                not command.required_discharge_w and 0<(command.net_demand_w or 0)<SHARE_W): return False
        return command.mode=='block_discharge' or command.discharge_w<self.most[1]-STEP_W

    def _regulates_itself(self,command):
        """Whether the storage is to regulate itself; else it rests."""
        # Without the grid the storage alone supplies the house; control pauses with the next reading.
        if not self.connection.on_backup():
            if command.required_discharge_w>self.most[1]:
                self.connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'The storage cannot discharge that much',
                                     'not_acknowledged')
            if not self._fits(command): return False
        now=monotonic()
        return not (self.resting and self._may_wait(command) and (
            now<self.refusals[0] or self.ended_at is not None and now-self.ended_at<CHANGE_S))

    def _check(self,since):
        """Fail while the storage must not get a command."""
        connection=self.connection
        connection.confirm(since)
        if connection.state==FAULT:
            # It may soon pass: control only pauses.
            connection.fail('telemetry',PLANT,'The storage reports a fault','invalid_response',error=ModbusReadError)
        if connection.state not in (*SUPPLY,STANDBY): connection.unread('telemetry',PLANT)

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not offered')
        if self._passing(command): return
        rested,ends=self.resting,False

        def wanted(own):
            nonlocal ends
            if own[WORK_MODE]!=SELF_CONSUMPTION:
                self.connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'The storage does not regulate itself',
                                     'forcible_foreign' if own[WORK_MODE] in (THIRD_PARTY,DRIVEN) else 'storage_mode')
            ends=self._regulates_itself(command)
            # That the battery did not rest does not matter for its end.
            if ends: self.limits.watch(False)
            return own if ends else {WORK_MODE:THIRD_PARTY}
        try: self.limits.command(self._check,wanted)
        except ModbusError as error:
            if not (rested and ends and refused(error)): raise
            if not self._may_wait(command):
                self.connection.fail(SETTINGS[WORK_MODE],WORK_MODE,'The storage does not end the rest',
                                     'not_acknowledged')
            tries=self.refusals[1]
            self.refusals=(monotonic()+min(REFUSED_MOST_S,tries*REFUSED_STEP_S),tries+1)
        else:
            if ends:
                self.refusals=(0,0)
                if rested: self.ended_at=monotonic()
        finally: self.limits.leave()

    @plugin_operation('release')
    def _release(self,states):
        """Back to the mode of the user; without a command of this plugin nothing is written."""
        rested,self.rests=self.resting,0
        self.limits.give_back()
        if rested: self.ended_at=monotonic()
        self.limits.leave()


PLUGINS=(AnkerModbus,)
