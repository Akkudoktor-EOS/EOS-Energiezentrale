"""SolarMax MAX.STORAGE and MAX.STORAGE Ultimate, also sold as AMPERE.Storage, over Modbus TCP.

Registers, units and signs are those of SolarMax's document "MAX.STORAGE / MAX.STORAGE Ultimate ModbusTCP
Datenpunktliste" (11.09.2024, firmware 3.4.4 and later). evcc (https://github.com/evcc-io/evcc) and OpenAmpere
(https://github.com/Gr33ndev/OpenAmpere) read the same ones; both are under the MIT licence. How the life sign works is
quoted from SolarMax's support in https://github.com/evcc-io/evcc/discussions/10768, where owners report on it as well.

Control (off by default) needs "Connectivity+", which only SolarMax could unlock. SolarMax describes registers 140 and
141 as one power for the battery, evcc uses them as two limits. Only 0 means the same in both, so that the battery
rests; nothing else is ever written there. Control therefore knows two states: the storage regulates itself for
self-consumption, or it rests. A limit in between becomes the state that stays within it, judged by what the house needs
at the moment. Charging from the grid is not offered: an owner reports that the storage did not charge in the dark.

The storage only rests while a life sign changes all the time. If Home Assistant fails, it regulates itself again after
10 s according to SolarMax, after up to 60 s according to owners. The life sign comes with the cycle of the control,
every 2.6 to 11 s. A storage that waits only 10 s therefore regulates itself for a moment whenever a cycle takes longer.
Its life sign is gone then; when that happens in more than every third cycle, the rest is reported as failed.
"""
from math import floor
from time import monotonic

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, HardwareAPIError,
    Measurement, PluginField, PluginInfo, PluginParameterError, WriteDurability, bounded, parameters, plugin_operation,
    report_plugin_read,
)

# Input registers: firmware (+0), state (+1) and rated AC power in W (+3); then PV of this inverter (+0) and of the
# whole plant (+2), battery, charging positive (+4), house (+6), grid, export positive (+8), state of charge (+12) and
# usable capacity in kWh (+13).
FIRMWARE, STATE, IDENTITY_WORDS, TELEMETRY, TELEMETRY_WORDS = 102, 103, 4, 110, 14
UNKNOWN, GOOD, STATES = 0, 1, range(4)
# The mains frequency in 0.1 Hz; without Connectivity+ this register and the settings below are 0.
FREQUENCY, FREQUENCIES = 143, range(450,651)
# Holding registers: two words for the power of the battery, and the life sign.
SETPOINT, LIFE_SIGN, SETTINGS_WORDS = 140, 142, 3
# The life signs of this plugin in turn; other controllers use small or random numbers.
LIFE = (23001,23002)
# Names of the settings in the write monitor.
SETTINGS = {SETPOINT:'power_setpoint',SETPOINT+1:'power_setpoint',LIFE_SIGN:'life_sign'}

HIGHEST_READING_W = 100000
# The greatest powers the user may enter; the largest device of the maker has 15 kW.
LOWEST_W, HIGHEST_W = 100, 20000
# Limits count as reached within this much.
STEP_W = 100
# A resting storage regulates itself again only from this surplus or demand on, and at most this often as long as its
# discharge is limited.
MARGIN_W, CHANGE_S = 200, 120
# Zeros may be an empty answer: they count when they are seen this often in a row.
DOUBTS = 3
# This long after the last life sign every storage regulates itself again, according to owners.
LAPSED_S = 60
# A life sign that came too late counts twice, one in time takes one off; at this sum the storage does not rest.
LAPSES = 6
# A battery that does not rest is reported after this long.
EFFECT_MARGIN_W, EFFECT_S = 300, 150


class SolarMaxConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        # Whether Connectivity+ was seen, and how often in a row it was not.
        self.unlocked=False
        self.locked=0

    def identify(self):
        self.unlocked=False
        try: words=self.inputs(FIRMWARE,IDENTITY_WORDS,'identity')
        except ModbusError as error:
            if not refused(error): raise
            words=None
        if words is not None and not any(words): self.unread('identity',FIRMWARE,IDENTITY_WORDS)
        if words is None or not (100<=words[0]<=999 and words[1] in STATES and 1000<=words[3]<=30000):
            self.fail('identity',FIRMWARE,'Expected a SolarMax MAX.STORAGE','device_identity',IDENTITY_WORDS)

    def read(self):
        """State of charge, capacity and the powers of PV, AC side, battery (output), grid (import) and house."""
        self.diagnostics['failure']=None
        self.problems.clear()
        self.identity()
        words=self.inputs(TELEMETRY,TELEMETRY_WORDS,'telemetry')
        if not any(words): self.unread('telemetry',TELEMETRY,TELEMETRY_WORDS)

        def number(offset):
            # The low word comes first.
            value=words[offset+1]<<16 | words[offset]
            return value-(1<<32) if value>>31 else value

        solar,plant,charging,house,export=(number(offset) for offset in (0,2,4,6,8))
        result={'solar':(solar,0),'battery':(-charging,4),'grid':(-export,8),'house_total':(house,6),
                # What this inverter gives to the house and the grid, without the other inverters of the plant.
                'inverter_ac':(house+export-(plant-solar),6)}
        for key,(value,offset) in result.items():
            least=0 if key in ('solar','house_total') else -HIGHEST_READING_W
            result[key]=bounded(value,least,HIGHEST_READING_W)
            if result[key] is None:
                for name in ('battery_charge','battery_discharge') if key=='battery' else (key,):
                    self.problem(name,TELEMETRY+offset,2,45,'out_of_range')
        # Without a capacity there is no battery the storage could tell the charge of.
        result['capacity']=words[13]
        result['battery_soc']=bounded(words[12],0,100) if words[13] else None
        if result['battery_soc'] is None: self.problem('battery_soc',TELEMETRY+12,reason='out_of_range')
        return result

    def check_state(self):
        """Never command a storage with a fault, or one its seller has switched off."""
        state=self.inputs(STATE,1,'state')[0]
        if state==UNKNOWN: self.unread('state',STATE)
        if state!=GOOD: self.fail('state',STATE,'The storage reports a warning or a fault','telemetry_missing')

    def check_unlocked(self):
        """Refuse control without Connectivity+: the storage would confirm nothing and do nothing."""
        if self.unlocked: return
        words=self.optional(self.inputs,FREQUENCY,1,'frequency')
        self.unlocked=words is not None and words[0] in FREQUENCIES
        self.locked=0 if self.unlocked else self.locked+1
        if 0<self.locked<DOUBTS: self.unread('frequency',FREQUENCY)
        if self.locked: self.fail('frequency',FREQUENCY,'Connectivity+ is not unlocked','remote_block_unreadable')

    def settings(self,sure=True):
        """The two words of the power, and the life sign; ``sure``: ask again when all are 0, as in an empty answer."""
        words=self.holdings(SETPOINT,SETTINGS_WORDS,'settings')
        if sure and not any(words): words=self.holdings(SETPOINT,SETTINGS_WORDS,'settings')
        return words[:2],words[2]


class SolarMaxModbus(BatteryDriver):
    info=PluginInfo('solarmax_modbus','SolarMax MAX.STORAGE / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_max_charge_w','Greatest charging power (W)','number',required=False),
        PluginField('battery_max_discharge_w','Greatest discharging power (W)','number',required=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    uses_dispatch_context=True
    #: The storage would refuse it: see the head of this file.
    grid_charge_available=False
    # The life sign has to change all the time, so it is no stored setting. There is no word about the others.
    write_durability=WriteDurability(maker='SolarMax',source_url='https://github.com/evcc-io/evcc/discussions/10768',
                                     volatile=frozenset({SETTINGS[LIFE_SIGN]}))

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=SolarMaxConnection(values)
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
        # Whether the storage is to rest, when a rest was ended last, and since when the storage refuses to end one.
        self.resting=False
        self.ended_at=self.refused_at=None
        # The last life sign of this rest, its time, and how often it came too late, see LAPSES.
        self.sent=self.lapses=0
        self.sent_at=None
        # Since when the battery does not rest.
        self.moving_since=None

    def _written_register(self,address,words):
        self.written(SETTINGS.get(address,f'register_{address}'),words[0])

    @property
    def device_key(self):
        return self.connection.device_key

    def close(self):
        self.client.close()

    def _read(self,states,now):
        values=self.connection.read()
        soc,battery=values.pop('battery_soc'),values.pop('battery')
        # A value that is missing says nothing about the battery.
        if not self.resting or battery is not None and abs(battery)<=EFFECT_MARGIN_W: self.moving_since=None
        elif battery is not None and self.moving_since is None: self.moving_since=monotonic()
        self._follow_end(now)
        charge,discharge,stamp=(None,)*3 if battery is None else (max(0,-battery),max(0,battery),now)
        return BatteryReading(soc,charge,discharge,None if soc is None else now,stamp,stamp,
                              {key:Measurement(value,None if value is None else now)
                               for key,value in values.items() if key in self.measurement_keys})

    def nameplate(self):
        """The usable capacity; the rated power is that of the inverter, not of the battery."""
        try: values=self.connection.read()
        finally: self.client.close()
        # Nothing says whether there is a meter; without one its power stays 0.
        return BatteryNameplate(bounded(values['capacity']*1000,1000,100000),hybrid=True,
                                grid_meter=True if values['grid'] else None)

    def power_limits(self,states):
        """The powers the user has entered: what the storage says itself is what it can do at the moment."""
        return tuple(self.most) if self.enabled else None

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

    @staticmethod
    def _foreign(power,life):
        """True for a life sign of another control, or for a power that this plugin never sets."""
        return bool(life) and (life not in LIFE or any(power))

    def _check_foreign(self,power,life):
        """Leave a storage alone that another control drives; without a life sign nothing drives it."""
        # Without a mark of this plugin its life sign is that of another Home Assistant.
        if self._foreign(power,life) or life and self.limits_held is False:
            # Nothing of this plugin is left, so the release must not touch the storage either.
            self._ended()
            self.connection.fail(SETTINGS[LIFE_SIGN],LIFE_SIGN,'The storage is driven by another control',
                                 'forcible_foreign')

    def _rest(self,power,life):
        """Keep the battery at 0 W, or go on doing so with the next life sign."""
        connection,now=self.connection,monotonic()
        # After a longer break it is no wonder that the life sign is gone.
        if self.resting and now-self.sent_at<=LAPSED_S: self.lapses=max(0,self.lapses+(-1 if life else 2))
        if self.lapses>=LAPSES:
            connection.fail(SETTINGS[LIFE_SIGN],LIFE_SIGN,'The storage does not go on resting','readback_mismatch')
        if not self.limits_held: self.hold_limits(True,{})
        if not life and (not self.resting or any(power)):
            # A life sign puts the power that is set into effect, so set 0 before, also when 0 was read: that may be an
            # empty answer. During a rest it is still set, and a late life sign no reason to write it again.
            for address in (SETPOINT,SETPOINT+1): connection.write(address,[0],SETTINGS[address])
        self.sent=LIFE[(life or self.sent)==LIFE[0]]
        connection.write(LIFE_SIGN,[self.sent],SETTINGS[LIFE_SIGN])
        self.resting,self.sent_at,self.refused_at=True,now,None

    def _regulate_itself(self,power,life,command):
        now=monotonic()
        # The control counts on a discharge it allows in full, so only the other commands wait.
        waits=command.mode=='block_discharge' or command.discharge_w<self.most[1]-STEP_W
        if waits and self.resting and self.ended_at is not None and now-self.ended_at<CHANGE_S:
            return self._rest(power,life)
        self._end(life)
        if self.resting: self.ended_at=now
        self.resting=False

    def _end(self,life):
        """Take the life sign away, also one that was not seen; without one the storage regulates itself."""
        if life or self.limits_held:
            try: self.connection.write(LIFE_SIGN,[0],SETTINGS[LIFE_SIGN])
            except ModbusError as error:
                if not refused(error): raise
                # The storage does so soon nevertheless; until then the life sign is still the own one.
                if life:
                    if self.refused_at is None: self.refused_at=monotonic()
                    return
        self._ended()

    def _ended(self):
        """Nothing of this plugin is in effect any more."""
        self.sent,self.refused_at=0,None
        if self.limits_held is not False: self.hold_limits(False)

    def _follow_end(self,now):
        """See whether a rest that the storage refused to end has ended by itself, and report it if it has not."""
        failure=self.read_diagnostics['failure']
        if self.refused_at is not None:
            try: power,life=self.connection.settings()
            except OSError: self.read_diagnostics['failure']=failure
            else:
                if not life or self._foreign(power,life): self._ended()
        late=self.refused_at is not None and monotonic()-self.refused_at>LAPSED_S
        error=HardwareAPIError('The storage does not end the rest',reason='settings_unconfirmed') if late else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if late else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',include_partial=False,
                           failure_code='plugin_operation_failed',now=now,brief=False)

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not offered')
        connection=self.connection
        connection.identity()
        connection.check_state()
        connection.check_unlocked()
        fits=self._fits(command)
        # Without anything to write an empty answer does no harm.
        power,life=connection.settings(not fits or self.limits_held is not False)
        self._check_foreign(power,life)
        if fits: return self._regulate_itself(power,life,command)
        if self.moving_since is not None and monotonic()-self.moving_since>=EFFECT_S:
            connection.fail(SETTINGS[SETPOINT],SETPOINT,'The battery does not rest','readback_mismatch',2)
        self._rest(power,life)

    @plugin_operation('release')
    def _release(self,states):
        """End a rest of this plugin; the storage would do so itself soon."""
        self.resting,self.lapses=False,0
        if self.limits_held is False: return
        connection=self.connection
        connection.identity()
        power,life=connection.settings()
        if self._foreign(power,life): self._ended()
        else: self._end(life)


PLUGINS=(SolarMaxModbus,)
