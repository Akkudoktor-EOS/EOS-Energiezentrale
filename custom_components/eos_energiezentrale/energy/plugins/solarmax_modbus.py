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
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, GridChargeUnavailable, Measurement, PluginField,
    PluginInfo, PluginParameterError, WriteDurability, bounded, parameters, plugin_operation,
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
# So long after the last life sign a storage regulates itself again: at the earliest according to SolarMax, at the
# latest according to owners.
LASTS_S, LAPSED_S = 10, 60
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

        solar,plant,house=(bounded(number(offset),0,HIGHEST_READING_W) for offset in (0,2,6))
        battery,grid=(bounded(-number(offset),-HIGHEST_READING_W,HIGHEST_READING_W) for offset in (4,8))
        # What this inverter gives to the house and the grid, without the other inverters of the plant.
        ac=None if None in (solar,plant,house,grid) else bounded(
            house-grid-(plant-solar),-HIGHEST_READING_W,HIGHEST_READING_W)
        result={}
        for key,value,offset in (('solar',solar,0),('battery',battery,4),('grid',grid,8),('house_total',house,6),
                                 ('inverter_ac',ac,6)):
            result[key]=value
            if value is None:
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
        """The two words of the power, and the life sign; ``sure``: ask again while all are 0, as in an empty answer."""
        for _ in range(DOUBTS if sure else 1):
            words=self.holdings(SETPOINT,SETTINGS_WORDS,'settings')
            if any(words): break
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
        self.provides_site_consumption=self.connection.grid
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
        # Whether the storage is to rest, and when a rest was ended last.
        self.resting=False
        self.ended_at=None
        # The last life sign, its time at the latest, and how often it came too late, see LAPSES.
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
            # A block holds whatever is known of the demand.
            if not limit: fits=flow is not None and flow<-margin
            elif limit>=most-STEP_W: fits=True
            # Without a charge the demand may be only the share of this storage in a group, but it follows the meter of
            # the whole house.
            elif flow is None or not charge: fits=False
            else: fits=flow<=limit+STEP_W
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
        if self.resting:
            age=now-self.sent_at
            # After a longer break it is no wonder that the life sign is gone.
            if age<=LAPSED_S: self.lapses=max(0,self.lapses+(-1 if life else 2))
            if self.lapses>=LAPSES:
                connection.fail(SETTINGS[LIFE_SIGN],LIFE_SIGN,'The storage does not go on resting','readback_mismatch')
            # No storage gives up that soon. The answer is empty, so nothing is known, and the rest must not go on.
            if age<LASTS_S and not life and not any(power): connection.unread('settings',SETPOINT,SETTINGS_WORDS)
        if not self.limits_held: self.hold_limits(True,{})
        if not life:
            # A life sign puts the power that is set into effect, so set 0 before, also when 0 was read: that may be an
            # empty answer.
            for address in (SETPOINT,SETPOINT+1): connection.write(address,[0],SETTINGS[address])
        self.sent,self.sent_at=LIFE[(life or self.sent)==LIFE[0]],now
        connection.write(LIFE_SIGN,[self.sent],SETTINGS[LIFE_SIGN])
        self.resting=True

    def _regulate_itself(self,power,life,command):
        now=monotonic()
        # The control counts on a discharge it allows in full, so only the other commands wait.
        waits=not command.required_discharge_w and (
            command.mode=='block_discharge' or command.discharge_w<self.most[1]-STEP_W)
        if waits and self.resting and self.ended_at is not None and now-self.ended_at<CHANGE_S:
            return self._rest(power,life)
        rested=self.resting
        self._end(life)
        if rested: self.ended_at=now

    def _end(self,life):
        """Take the life sign away, also one that was not seen; without one the storage regulates itself."""
        if life or self.limits_held:
            try: self.connection.write(LIFE_SIGN,[0],SETTINGS[LIFE_SIGN])
            except ModbusError as error:
                if not refused(error): raise
                # The storage will do so by itself. Zeros read before that may be an empty answer.
                now=monotonic()
                if self.sent_at is None: self.sent_at=now
                if life or now-self.sent_at<=LAPSED_S:
                    self.connection.fail(SETTINGS[LIFE_SIGN],LIFE_SIGN,'The storage may still rest','not_acknowledged')
        self._ended()

    def _ended(self):
        """Nothing of this plugin is in effect any more; before that is certain no rest counts as ended."""
        self.resting,self.sent,self.lapses=False,0,0
        if self.limits_held is not False: self.hold_limits(False)

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge': raise GridChargeUnavailable('Charging from the grid is not offered')
        connection=self.connection
        connection.identity()
        connection.check_state()
        connection.check_unlocked()
        fits=self._fits(command)
        if command.required_discharge_w>(self.most[1] if fits else 0):
            connection.fail(SETTINGS[SETPOINT],SETPOINT,'The storage cannot discharge within the limits',
                            'not_acknowledged',2)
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
        if self.limits_held is False: return
        connection=self.connection
        connection.identity()
        power,life=connection.settings()
        if self._foreign(power,life): self._ended()
        else: self._end(life)


PLUGINS=(SolarMaxModbus,)
