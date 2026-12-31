"""FENECON storages over the Modbus TCP interface of their energy management system (FEMS).

The plugin talks to the FEMS, never to the inverter. Registers, units and signs are those of FENECON's manuals
"FEMS App Modbus/TCP" for reading and for writing (https://docs.fenecon.de); register 710 is also the one evcc
(MIT) writes. Numbers are 32-bit floats, high word first.

Reading works with every FEMS. Control (off by default) needs FENECON's app for write access, which costs money,
and is limited to a FENECON Home with a single storage. The FEMS keeps regulating self-consumption, within two
limits of the power on the AC side. That power is PV plus battery, so a limit for the battery alone has to follow
the PV power: it is worked out again for every command and is never a fixed 0 W while PV is producing.

The limits are write-only and end on their own after 60 s without a new one (as delivered), also when Home
Assistant fails. Then the FEMS regulates alone again. No setting of the device is changed.
"""
import struct
from math import inf, isfinite
from time import monotonic
from typing import NamedTuple

from ._transport.modbus_device import ModbusDevice, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, bounded, parameters,
    plugin_operation,
)

# Names of the block of totals and of the first storage, 16 registers of text each. The storage and its state
# are only there with the app for write access.
TOTALS, STORAGE, STATE, NAME_COUNT = 200, 500, 522, 16
TOTALS_NAME, STORAGE_NAME, FAULT = '_sum', 'ess0', 3
# Totals: state of charge, AC power of the storage (PV of the hybrid inverter included), grid, PV in all, PV of
# other inverters, PV of the hybrid inverter, house, battery (discharging positive), connection to the grid.
TELEMETRY, TELEMETRY_COUNT = 302, 116
SOC, AC_POWER, GRID, SOLAR, OTHER_SOLAR, OWN_SOLAR, HOUSE, BATTERY, SUPPLY = 302, 303, 315, 327, 331, 339, 343, 415, 417
SUPPLIES = {1:'grid',2:'backup'}
# The storage itself: AC power, capacity, rated power of the inverter; highest AC power possible at present.
RATINGS, RATINGS_COUNT = 604, 102
CAPACITY, RATED, HIGHEST = 616, 618, 704
# Limits of the AC power, discharging positive: at most and at least. 706 (a fixed power) is not used: it would
# switch the regulation of the FEMS off.
UPPER, LOWER = 710, 714
SETTINGS = {UPPER:'max_ac_power',LOWER:'min_ac_power'}

# Between the Home 30 and the Commercial 50: rated power up to which a storage counts as a FENECON Home.
HOME_VA = 35000
# Totals and storage must agree, and so must PV and battery with the AC power; losses and rounding aside.
MATCH_W, MATCH_SHARE = 300, .1
# Values that do not fit, a missing block and refused limits are not acted on; after this long they end control.
DOUBT_S = 20
# FENECON recommends a new command after half the time limit. The limits share it: each write renews them all.
EXPIRY_S, RENEW_S = 60, 15
# Smaller changes of a limit wait for the next renewal; a battery with less power than this rests.
STEP_W = IDLE_W = 100
# Room below the PV power for a battery that must not charge, while it still has to get back what it gave.
RETURN_W = 200
# PV that is held back is not measured. This much more room, tried again after a pause, brings it to light.
PROBE_W, PROBE_PAUSE_S = 300, 300
# An AC power beyond a limit for this long means that the limit has no effect.
EFFECT_S, EFFECT_MARGIN_W = 150, 300
# A battery that takes less than asked for: after SHORT_S no more is asked for, after START_S without any power
# the charge is given up. Both for RETRY_S, the latter only this often in a row.
SHORT_S, START_S, RETRY_S, ATTEMPTS = 30, 120, 900, 3
FULL_SOC = 95
# A refused charging command is sent again after this time, then after two, three ... times of it.
REFUSED_S, REFUSED_MOST_S = 10, 60
# Answers to a write without the app for it: unknown function or address.
NO_ACCESS = (1, 2)


def text(words):
    return struct.pack(f'>{len(words)}H',*words).split(b'\0')[0].decode('ascii','replace').strip()


def f32(words,offset=0):
    """A power or energy, high word first; None when not available."""
    value=struct.unpack('>f',struct.pack('>HH',*words[offset:offset+2]))[0]
    return value if isfinite(value) and abs(value)<=1000000 else None


class Plant(NamedTuple):
    """One look at the plant, in W: battery charging and grid import positive."""
    soc: float | None
    ac: float
    battery: float
    grid: float | None
    rated: float
    highest: float

    @property
    def solar(self):
        """PV power as it reaches the AC side, whatever the battery does."""
        return max(0,self.ac+self.battery)


class FeneconConnection(ModbusDevice):
    def _filled(self,address,count,stage):
        """A block that is never empty: only zeros are no answer."""
        data=self.holdings(address,count,stage)
        if not any(data): self.unread(stage,address,count)
        return data

    def identify(self):
        if text(self._filled(TOTALS,NAME_COUNT,'identity'))!=TOTALS_NAME:
            self.fail('identity',TOTALS,'Expected a FENECON energy management system','device_identity',NAME_COUNT)

    def telemetry(self):
        """All totals in one request, so that they belong to the same moment."""
        data=self._filled(TELEMETRY,TELEMETRY_COUNT,'telemetry')
        return (bounded(data[SOC-TELEMETRY],0,100),data[SUPPLY-TELEMETRY],
                {register:f32(data,register-TELEMETRY) for register in
                 (AC_POWER,GRID,SOLAR,OTHER_SOLAR,OWN_SOLAR,HOUSE,BATTERY)})

    def storage_state(self):
        """State of the storage; None when its block is missing, as without the app for write access."""
        count=STATE-STORAGE+1
        try: data=self.holdings(STORAGE,count,'storage')
        except ModbusError as error:
            if not refused(error): raise
            return None
        return data[-1] if text(data[:NAME_COUNT])==STORAGE_NAME else None

    def ratings(self):
        """AC power, capacity, rated and highest present power of the storage; None where it does not say."""
        data=self._filled(RATINGS,RATINGS_COUNT,'storage_ratings')
        return tuple(f32(data,register-RATINGS) for register in (RATINGS,CAPACITY,RATED,HIGHEST))

    def plant(self):
        """The values a command needs, and why there must not be one."""
        soc,_,watts=self.telemetry()
        own,_,rated,highest=self.ratings()
        ac,discharge,solar=watts[AC_POWER],watts[BATTERY],watts[OWN_SOLAR]
        if None in (ac,discharge,solar,own,highest) or not rated or rated<0: return None,'telemetry_missing'
        margin=max(MATCH_W,MATCH_SHARE*max(abs(ac),abs(discharge),solar))
        fits=rated<=HOME_VA and abs(own-ac)<=margin and abs(ac-discharge-solar)<=margin
        return Plant(soc,ac,-discharge,watts[GRID],rated,highest),None if fits else 'storage_unsupported'

    def limit(self,register,watts):
        """Send a limit (FC16, two registers); it cannot be read back."""
        words=struct.unpack('>HH',struct.pack('>f',watts))
        self._request(SETTINGS[register],register,2,lambda: self.client.send(register,words))


class FeneconModbus(BatteryDriver):
    info=PluginInfo('fenecon_modbus','FENECON FEMS / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('battery_charge_power','Highest charging power of the battery (W)','number',required=False),
        PluginField('battery_discharge_power','Highest discharging power of the battery (W)','number',required=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=FeneconConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        # The FEMS works out the consumption of the whole house itself.
        self.provides_site_consumption=self.connection.grid
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # The FEMS does not tell them: only the user knows from which power on there is nothing to limit.
        self.powers=tuple(values[key] for key in ('battery_charge_power','battery_discharge_power'))
        for key in ('battery_charge_power','battery_discharge_power'):
            if self.enabled and bounded(values[key],STEP_W,1000000) is None:
                raise PluginParameterError('The highest powers of the battery are required',key)
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        # Limits that may be in effect (register -> W); None: the FEMS has not confirmed the last value.
        self.sent={}
        self.sent_at=self.seen_at=-inf
        # The battery power the upper limit in effect stands for, charging positive.
        self.least=-inf
        # Since when something has been seen without a break (kind -> time).
        self.since={}
        # Energy (Ws) the battery took although it must not charge, less what it gave because of the lower limit.
        self.balance=0
        # The next look for PV that is held back, and the PV power seen at the last one.
        self.probe_at,self.seen=-inf,inf
        # The most the battery takes from the grid at present, until when; attempts without any effect.
        self.most=(inf,-inf)
        self.failures=self.refusals=0
        self.retry_at=-inf
        # Charging power commanded last, 0 while there is no charge.
        self.asked=0
        # 'grid' or 'backup' as told last, None as long as the FEMS has told neither.
        self.supply=None

    def _written_register(self,address,words):
        self.written(SETTINGS[address],round(f32(words)))

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        return self.grid_charge and monotonic()>=self.retry_at

    def power_limits(self,states):
        return self.powers if self.enabled else None

    def close(self):
        self.client.close()

    def _read(self,states,now):
        connection=self.connection
        connection.diagnostics['failure']=None
        connection.problems.clear()
        connection.identity()
        soc,supply,watts=connection.telemetry()
        # Without another inverter the FEMS may leave its power out.
        ac=None if watts[AC_POWER] is None else watts[AC_POWER]+(watts[OTHER_SOLAR] or 0)
        values={'solar':(bounded(watts[SOLAR],0,1000000),SOLAR),'inverter_ac':(ac,AC_POWER)}
        if connection.grid:
            values.update(grid=(watts[GRID],GRID),house_total=(bounded(watts[HOUSE],0,1000000),HOUSE))
        for key,(value,register) in values.items():
            if value is None: connection.problem(key,register,2)
        discharge=watts[BATTERY]
        if soc is None: connection.problem('battery_soc',SOC)
        if discharge is None:
            for key in ('battery_charge','battery_discharge'): connection.problem(key,BATTERY,2)
        stamp=None if discharge is None else now
        # What was told last goes on to count: a status that disappears would pause the control.
        self.supply=SUPPLIES.get(supply,self.supply)
        return BatteryReading(
            soc,None if discharge is None else max(0,-discharge),None if discharge is None else max(0,discharge),
            None if soc is None else now,stamp,stamp,
            {key:Measurement(value,None if value is None else now) for key,(value,_) in values.items()},
            power_supply=PowerSupplyReading(self.supply,now) if self.supply else None)

    def nameplate(self):
        """Capacity, whether PV hangs on the same inverter, and whether the FEMS measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            grid=connection.telemetry()[2][GRID]
            capacity=rated=None
            if connection.storage_state() is not None: _,capacity,rated,_=connection.ratings()
            # The powers of the battery are not among the registers: only the user knows them.
            return BatteryNameplate(round(capacity) if capacity and capacity>0 else None,
                                    hybrid=True if rated and 0<rated<=HOME_VA else None,
                                    grid_meter=True if grid else None)
        finally: self.client.close()

    def _lasts(self,kind,seen,now):
        """Seconds since when something has been seen in every command."""
        if not seen:
            self.since.pop(kind,None)
            return 0
        return now-self.since.setdefault(kind,now)

    def _plant(self,now):
        """The plant right now; without control over it or with values that do not fit nothing is sent."""
        connection=self.connection
        connection.identity()
        state=self._storage_state(now)
        if state is None: self._no_write_access(STORAGE)
        if state==FAULT: connection.fail('storage_state',STATE,'The storage reports a fault','storage_fault')
        # Between the two requests of one look the values may change.
        plant,doubt=connection.plant()
        if doubt: plant,doubt=connection.plant()
        if self._lasts('doubt',doubt is not None,now)>=DOUBT_S:
            connection.fail('storage_values',AC_POWER,'The values do not fit a FENECON Home',doubt,2)
        if doubt: raise DeviceReadError('The values of the FEMS do not fit each other')
        return plant

    def _storage_state(self,now):
        """State of the storage; None once its block has been missing for longer than a moment."""
        state=self.connection.storage_state()
        if self._lasts('missing',state is None,now)<DOUBT_S and state is None:
            raise DeviceReadError('The FEMS does not show the storage')
        return state

    def _no_write_access(self,register):
        self.connection.fail('write_access',register,'The app for write access is missing','write_access_missing')

    def _charging_power(self,plant,wanted,now):
        """The power to charge with; asking for more than the battery takes would only hold PV back."""
        most,until=self.most
        watts=wanted if now>=until else min(wanted,most)
        taken=plant.battery
        if taken>=IDLE_W: self.failures=0
        short=self._lasts('short',0<self.least and taken<min(self.least,watts)-IDLE_W,now)
        if short>=SHORT_S and (taken>=IDLE_W or plant.soc is not None and plant.soc>=FULL_SOC):
            watts=max(0,taken)
            self.most,self.probe_at=(watts,now+RETRY_S),now
            # The look for PV that follows takes some of the power away for one command.
            self.since.pop('short')
        elif short>=START_S:
            self.since.pop('short')
            self._no_charge(now,'The battery does not follow the charging command')
        # Power is only exported when the battery takes no more. Almost there counts as reached as well:
        # otherwise the limit would sink on and on, and PV with it.
        exported=plant.grid is not None and plant.grid<=-IDLE_W
        return max(0,taken) if taken<watts and (exported or taken>=watts-IDLE_W) else watts

    def _no_charge(self,now,message):
        """Give the charge up for a while, after some attempts in a row until the integration is reloaded."""
        self.failures+=1
        self.retry_at=now+RETRY_S
        if self.failures>=ATTEMPTS: self.grid_charge=False
        raise GridChargeUnavailable(message)

    def _room(self,plant,least,now):
        """More room above, to find PV that is held back while the battery takes no more.

        If there is some, the inverter delivers more and the next command goes on; if not, the battery gives way
        and the next attempt waits.
        """
        limit=self.sent.get(UPPER)
        if limit is None: self.probe_at,self.seen=now+PROBE_PAUSE_S,inf
        if abs(plant.battery-least)>=IDLE_W: return 0
        # While power is exported the house does not need the battery: there is no risk in more room.
        exported=-(plant.grid or 0)
        if exported>=IDLE_W: return max(PROBE_W,exported)
        found=plant.solar>=self.seen+IDLE_W
        if limit is None or not found and now<self.probe_at: return 0
        self.probe_at,self.seen=now+PROBE_PAUSE_S,plant.solar
        return PROBE_W

    def _upper(self,plant,command,charge,now):
        """The highest AC power, and the battery power it stands for; None while no limit is needed."""
        if charge: least=charge
        elif command.mode=='limits' and command.discharge_w>=STEP_W:
            if command.discharge_w>=self.powers[1]: return None,-inf
            least=-command.discharge_w
            # Without a limit the battery gives what the house needs; with one the rest is imported.
            wanted=-plant.battery+(max(0,inf if plant.grid is None else plant.grid) if UPPER in self.sent else 0)
            if wanted<=command.discharge_w+STEP_W: return None,-inf
        else: least=0
        room=self._room(plant,least,now) if least>=0 else 0
        return max(-plant.rated,min(plant.rated,plant.solar-least+room)),least

    def _lower(self,plant,charge,upper,now):
        """The lowest AC power that keeps the battery from charging with more than ``charge``.

        None while no limit is needed: when PV fades before the next command, this limit makes the battery
        discharge. So it is only set while the battery takes more, or would without it.
        """
        held=LOWER in self.sent
        surplus=plant.battery+(max(0,inf if plant.grid is None else -plant.grid) if held else 0)
        if held:
            over=plant.battery-charge if plant.battery>charge else min(0,plant.battery)
            # The last command set the first value; when it changed is unknown, on average halfway.
            self.balance+=((RETURN_W if self.balance<0 else 0)+over)/2*min(now-self.seen_at,EXPIRY_S)
        if charge>=self.powers[0] or surplus<=charge+STEP_W: return None
        limit=min(plant.solar-charge-(RETURN_W if self.balance<0 else 0),plant.highest,inf if upper is None else upper)
        return limit if limit>0 else None

    def _beyond(self,plant):
        """True when the AC power does not keep to the limits in effect."""
        upper,lower=self.sent.get(UPPER),self.sent.get(LOWER)
        return (upper is not None and plant.ac>upper+EFFECT_MARGIN_W
                or lower is not None and plant.ac<lower-EFFECT_MARGIN_W)

    def _send(self,register,watts):
        # Without an answer the value may be in effect or not.
        self.sent[register]=None
        try: self.connection.limit(register,watts)
        except ModbusError as error:
            if error.exception_code not in NO_ACCESS: raise
            self.sent.pop(register)
            if not self.sent: self.hold_limits(False)
            self._no_write_access(register)
        self.sent[register]=watts

    def _limit(self,rated,upper=None,lower=None,step=STEP_W):
        """Send both limits, None for none; the lower one never exceeds the upper one, not even in between.

        Changes below ``step`` wait for the next renewal.
        """
        now=monotonic()
        # Before a restart there may have been limits, and each write would keep them alive.
        if self.limits_held is not False and not self.sent: self.sent=dict.fromkeys(SETTINGS)
        free={UPPER:rated,LOWER:-rated}
        wanted={register:free[register] if value is None else value
                for register,value in ((UPPER,upper),(LOWER,lower)) if value is not None or register in self.sent}
        unsure=None in self.sent.values()
        if (not unsure and now-self.sent_at<RENEW_S and wanted.keys()==self.sent.keys()
                and all(value==self.sent[register] or value!=free[register] and abs(value-self.sent[register])<step
                        for register,value in wanted.items())): return
        if self.limits_held is not True: self.hold_limits(True)
        if unsure: self._send(LOWER,free[LOWER])
        rising=unsure or wanted.get(UPPER,rated)>=self.sent.get(UPPER,rated)
        for register in SETTINGS if rising else reversed(SETTINGS):
            # A limit that is lifted already needs no renewal.
            if register in wanted and not wanted[register]==self.sent.get(register)==free[register]:
                self._send(register,wanted[register])
        for register,value in ((UPPER,upper),(LOWER,lower)):
            if value is None: self.sent.pop(register,None)
        self.sent_at=now

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        now=monotonic()
        try: ignored=self._regulate(self._plant(now),command,charging,now)
        except ModbusError as error:
            if not refused(error): raise
            if charging:
                self.refusals+=1
                self.retry_at=now+min(REFUSED_S*self.refusals,REFUSED_MOST_S)
                raise GridChargeUnavailable('The FEMS refuses the charging command') from error
            # Refused for the moment: asked and sent again with the next command.
            if self._lasts('refused',True,now)>=DOUBT_S: raise
            raise DeviceReadError('The FEMS refuses a request for the moment') from error
        self.since.pop('refused',None)
        if charging: self.refusals=0
        if ignored>=EFFECT_S:
            self.connection.fail('power_limits',AC_POWER,'The AC power stays beyond the limits',
                                 'battery_not_following',2)

    def _regulate(self,plant,command,charging,now):
        """Set the limits for a command; for how long (s) the AC power has not kept to those before."""
        if now-self.sent_at>=EXPIRY_S:
            # The FEMS has regulated alone since: nothing seen now is the effect of a command.
            self.since.clear()
            self.least=-inf
        ignored=self._lasts('ignored',self._beyond(plant),now)
        # A battery that has given something takes more again than when it was full.
        if plant.battery<=-IDLE_W: self.most=(inf,-inf)
        wanted=min(command.charge_w,self.powers[0]) if charging else 0
        less,self.asked=wanted<self.asked,wanted
        charge=self._charging_power(plant,wanted,now) if charging else 0
        upper,least=self._upper(plant,command,charge,now)
        lower=None if charging else self._lower(plant,command.charge_w,upper,now)
        self.seen_at=now
        if upper is None and lower is None: self._give_back(plant.rated)
        else:
            # The limit of the grid connection may be what asks for less charging.
            self._limit(plant.rated,upper,lower,step=0 if less else STEP_W)
            self.least=least
        return ignored

    def _give_back(self,rated):
        """Lift the limits; the FEMS regulates alone again, and nothing more is sent.

        Without ``rated`` nothing can be written, and the limits end on their own.
        """
        if rated is not None and self.limits_held is not False: self._limit(rated)
        self.sent={}
        self.least=-inf
        self.since.clear()
        self.balance=0
        if self.limits_held is not False: self.hold_limits(False)

    @plugin_operation('release')
    def _release(self,states):
        """Lift the limits at once instead of letting them expire; without a command nothing is written."""
        if self.limits_held is False: return
        connection=self.connection
        connection.identity()
        # The app for write access may have been removed meanwhile.
        state=self._storage_state(monotonic())
        self._give_back(None if state is None else connection.ratings()[2] or HOME_VA)


PLUGINS=(FeneconModbus,)
