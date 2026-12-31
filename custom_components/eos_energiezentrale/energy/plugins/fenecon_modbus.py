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
    HardwareAPIError, Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, bounded,
    parameters, plugin_operation,
)
from ..sdk.diagnostics import report_plugin_read

# Names of the block of totals and of the first storage, 16 registers of text each. The storage and its state
# are only there with the app for write access.
TOTALS, STORAGE, STATE, NAME_COUNT = 200, 500, 522, 16
TOTALS_NAME, STORAGE_NAME = '_sum', 'ess0'
# State of the storage: ok, information, warning; a fault. Other values tell nothing.
HEALTHY, FAULT = (0, 1, 2), 3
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
# Kept with the mark: what lifts the limits, also after a restart.
RATED_POWER = 'rated_power'

# Between the Home 30 and the Commercial 50: rated power up to which a storage counts as a FENECON Home.
HOME_VA = 35000
# Totals and storage must agree, and so must PV and battery with the AC power; losses and rounding aside.
MATCH_W, MATCH_SHARE = 300, .1
# Values that do not fit, a missing block and refused limits are not acted on; after this long they end control.
DOUBT_S = 20
# FENECON recommends a new command after half the time limit. The limits share it: each write renews them all.
EXPIRY_S, RENEW_S = 60, 15
# The limits cannot be read back. This long after the last write they are over, unless the plant still does what
# only a limit makes it do: then they are lifted again, this often if a full or empty battery may be the reason.
OVER_S, REPEATS = 65, 3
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
    """One look at the plant, in W: battery charging and grid import positive; ``fits``: a single FENECON Home."""
    soc: float | None
    ac: float
    battery: float
    grid: float | None
    rated: float
    highest: float
    fits: bool

    @property
    def solar(self):
        """PV power as it reaches the AC side, whatever the battery does."""
        return max(0,self.ac+self.battery)


class FeneconConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        # 'grid' or 'backup' as told last, None as long as the FEMS has told neither; whether it tells it now.
        self.supply,self.tells=None,False
        # The power of other PV inverters has been told: without a value it is missing, not 0.
        self.others=False
        # Seen for longer than a moment: more than one storage, or no FENECON Home.
        self.unfit=False

    def _filled(self,address,count,stage):
        """A block that is never empty: only zeros are no answer."""
        data=self.holdings(address,count,stage)
        if not any(data): self.unread(stage,address,count)
        return data

    def identify(self):
        self.unfit=False
        if text(self._filled(TOTALS,NAME_COUNT,'identity'))!=TOTALS_NAME:
            self.fail('identity',TOTALS,'Expected a FENECON energy management system','device_identity',NAME_COUNT)

    def telemetry(self):
        """All totals in one request, so that they belong to the same moment."""
        data=self._filled(TELEMETRY,TELEMETRY_COUNT,'telemetry')
        told=SUPPLIES.get(data[SUPPLY-TELEMETRY])
        self.supply,self.tells=told or self.supply,told is not None
        watts={register:f32(data,register-TELEMETRY) for register in
               (AC_POWER,GRID,SOLAR,OTHER_SOLAR,OWN_SOLAR,HOUSE,BATTERY)}
        self.others=self.others or watts[OTHER_SOLAR] is not None
        # Without another inverter the FEMS may leave its power out.
        if not self.others and (watts[SOLAR] or 0)-(watts[OWN_SOLAR] or 0)<IDLE_W: watts[OTHER_SOLAR]=0
        return bounded(data[SOC-TELEMETRY],0,100),watts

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
        own,capacity,rated,highest=(f32(data,register-RATINGS) for register in (RATINGS,CAPACITY,RATED,HIGHEST))
        return own,capacity,rated if rated and rated>0 else None,highest

    def plant(self,rated):
        """The values a command needs, and why there must not be one; ``rated``: as told before."""
        soc,watts=self.telemetry()
        own,_,told,highest=self.ratings()
        rated=told or rated
        ac,discharge,solar=watts[AC_POWER],watts[BATTERY],watts[OWN_SOLAR]
        margin=max(MATCH_W,MATCH_SHARE*max(abs(value or 0) for value in (ac,discharge,solar)))
        fits=(rated or 0)<=HOME_VA and (None in (own,ac) or abs(own-ac)<=margin)
        plant=Plant(soc,ac,None if discharge is None else -discharge,watts[GRID],rated,highest,fits)
        if fits and None in (own,ac,discharge,solar,rated,highest): return plant,'telemetry_missing'
        return plant,None if fits and abs(ac-discharge-solar)<=margin else 'storage_unsupported'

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
        # What is known about the limits, for every way that changes them. Those that may be in effect (register -> W;
        # None: unknown, the rated power: lifted), those lifted once, when the last write may have reached the FEMS,
        # when a command was last complete.
        self.sent,self.lifted={},set()
        self.wrote_at=self.sent_at=-inf
        # AC, battery and grid power seen last, and the AC power that a raised or lifted limit has to change.
        self.look,self.still=(None,)*3,None
        # When the limits were last lifted once more because of that, and how often.
        self.tried_at,self.repeats=-inf,0
        # The limits are to end, from a release until the next command.
        self.releasing=False
        # Rated power as told last.
        self.rated=None
        # When the last command was worked out.
        self.seen_at=-inf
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
        soc,watts=connection.telemetry()
        ac,other=watts[AC_POWER],watts[OTHER_SOLAR]
        values={'solar':(bounded(watts[SOLAR],0,1000000),SOLAR),
                'inverter_ac':(None if None in (ac,other) else ac+other,AC_POWER if ac is None else OTHER_SOLAR)}
        if connection.grid:
            values.update(grid=(watts[GRID],GRID),house_total=(bounded(watts[HOUSE],0,1000000),HOUSE))
        for key,(value,register) in values.items():
            if value is None: connection.problem(key,register,2)
        discharge=watts[BATTERY]
        if soc is None: connection.problem('battery_soc',SOC)
        if discharge is None:
            for key in ('battery_charge','battery_discharge'): connection.problem(key,BATTERY,2)
        stamp=None if discharge is None else now
        supply=connection.supply and PowerSupplyReading(connection.supply,now)
        # Without a value any more nothing tells that the grid is still there: control bridges that for a moment.
        if connection.supply=='grid' and not connection.tells: supply=PowerSupplyReading('unknown',None)
        self._look(ac,None if discharge is None else -discharge,watts[GRID])
        self._confirm(now)
        return BatteryReading(
            soc,None if discharge is None else max(0,-discharge),None if discharge is None else max(0,discharge),
            None if soc is None else now,stamp,stamp,
            {key:Measurement(value,None if value is None else now) for key,(value,_) in values.items()},
            power_supply=supply)

    def nameplate(self):
        """Capacity, whether PV hangs on the same inverter, and whether the FEMS measures the grid."""
        connection=self.connection
        try:
            connection.identity()
            grid=connection.telemetry()[1][GRID]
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

    def _look(self,ac,battery,grid):
        self.look=ac,battery,grid
        if self.still is not None and ac is not None and abs(ac-self.still)>=IDLE_W: self.still=None

    def _kept(self):
        """Whether the plant still does what only a limit that is gone made it do: None, 'maybe' or 'surely'.

        On its own the FEMS neither charges the battery from the grid nor discharges it into the grid. A battery
        that rests although power is imported or exported may also be empty or full.
        """
        ac,battery,grid=self.look
        if self.still is None or None in (ac,battery,grid) or abs(grid)<IDLE_W: return None
        # With PV held back a battery may charge while power is imported, but not from the AC side.
        charging=battery>=IDLE_W and ac<=-IDLE_W and grid>0
        return 'surely' if charging or battery<=-IDLE_W and grid<0 else 'maybe'

    def _confirm(self,now):
        """Clear the mark once the limits are over. Lifting them is acknowledged, but only that proves nothing."""
        clock=monotonic()
        if self.limits_held is False: return
        # Before a restart there may have been a write just now.
        if self.wrote_at==-inf: self.wrote_at=clock
        if clock-max(self.wrote_at,self.tried_at)<OVER_S: return
        # After a pause of the control the next command goes on with them.
        if not self.releasing and any(self._limited(register) for register in self.sent): return
        kept=self._kept()
        if kept=='surely' or kept and self.repeats<REPEATS:
            self.tried_at,self.repeats=clock,self.repeats+1
            self._note(self.repeats>REPEATS,now)
            self.sent=dict.fromkeys(SETTINGS)
            # The measurements are complete; what fails here is tried again, and noted if that goes on.
            try: self._lift(self._plant(clock,release=True).rated)
            except OSError: self.connection.diagnostics['failure']=None
            return
        self._note(False,now)
        self.sent={}
        self.lifted.clear()
        self.wrote_at,self.still,self.repeats=-inf,None,0
        self.hold_limits(False)

    def _note(self,failing,now):
        """One notice while the limits do not end; it goes when they have."""
        error=HardwareAPIError('The FEMS keeps to limits that were lifted',
                               reason='settings_unconfirmed') if failing else None
        report_plugin_read(self,error=error,group='readback',context={'stage':'readback'} if failing else {},
                           scope=getattr(self,'diagnostic_scope','plugin/battery')+'/readback',
                           include_partial=False,failure_code='plugin_operation_failed',now=now,brief=False)

    def _plant(self,now,release=False):
        """The plant right now. By the same checks for a command and for the release nothing is sent without control
        over it or to another plant; the release needs no more, so it also works with a fault or without the grid.
        """
        connection=self.connection
        connection.identity()
        state=self._storage_state(now)
        if not release: self._healthy(state,now)
        known=self.rated or bounded(self.held_settings.get(RATED_POWER),1,HOME_VA)
        # Between the two requests of one look the values may change.
        plant,doubt=connection.plant(known)
        if doubt: plant,doubt=connection.plant(known)
        if release and plant.fits: doubt=None
        if self._lasts('doubt',doubt is not None,now)>=DOUBT_S and not plant.fits: connection.unfit=True
        if connection.unfit or self._lasts('doubt',doubt is not None,now)>=DOUBT_S:
            connection.fail('storage_values',AC_POWER,'The values do not fit a FENECON Home',
                            'storage_unsupported' if connection.unfit else doubt,2)
        if doubt or not plant.rated: raise DeviceReadError('The values of the FEMS do not fit each other')
        self.rated=plant.rated
        self._look(plant.ac,plant.battery,plant.grid)
        if not release and connection.supply=='backup': raise DeviceReadError('The grid has failed')
        return plant

    def _storage_state(self,now):
        """State of the storage; without the app for write access its block is missing for longer than a moment."""
        state=self.connection.storage_state()
        lasting=self._lasts('missing',state is None,now)>=DOUBT_S
        if lasting: self._no_write_access(STORAGE)
        if state is None: raise DeviceReadError('The FEMS does not show the storage')
        return state

    def _healthy(self,state,now):
        """No command to a storage with a fault, or to one that does not tell its state."""
        if state==FAULT: self.connection.fail('storage_state',STATE,'The storage reports a fault','storage_fault')
        if self._lasts('health',state not in HEALTHY,now)>=DOUBT_S:
            self.connection.fail('storage_state',STATE,'The storage does not tell its state','telemetry_missing')
        if state not in HEALTHY: raise DeviceReadError('The storage does not tell its state')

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
        limit=self.sent.get(UPPER) if self._limited(UPPER) else None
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
            wanted=-plant.battery+(max(0,inf if plant.grid is None else plant.grid) if self._limited(UPPER) else 0)
            if wanted<=command.discharge_w+STEP_W: return None,-inf
        else: least=0
        room=self._room(plant,least,now) if least>=0 else 0
        upper=max(-plant.rated,plant.solar-least+room)
        return upper if upper<plant.rated else None,least

    def _lower(self,plant,charge,upper,now):
        """The lowest AC power that keeps the battery from charging with more than ``charge``.

        None while no limit is needed: when PV fades before the next command, this limit makes the battery
        discharge. So it is only set while the battery takes more, or would without it.
        """
        held=self._limited(LOWER)
        surplus=plant.battery+(max(0,inf if plant.grid is None else -plant.grid) if held else 0)
        if held:
            over=plant.battery-charge if plant.battery>charge else min(0,plant.battery)
            # The last command set the first value; when it changed is unknown, on average halfway.
            self.balance+=((RETURN_W if self.balance<0 else 0)+over)/2*min(now-self.seen_at,EXPIRY_S)
        if charge>=self.powers[0] or surplus<=charge+STEP_W: return None
        limit=min(plant.solar-charge-(RETURN_W if self.balance<0 else 0),plant.highest,inf if upper is None else upper)
        # Below 0 W it is the surplus of other PV inverters that may charge the battery, never the grid.
        return max(limit,min(0,0 if plant.grid is None else plant.ac+plant.grid))

    def _limited(self,register):
        """True while a limit may be in effect; one that was lifted is none."""
        if register not in self.sent: return False
        watts=self.sent[register]
        return watts is None or watts<self.rated if register==UPPER else watts is None or watts>-self.rated

    def _beyond(self,plant):
        """True when the plant does not keep to the last command."""
        upper,lower=self.sent.get(UPPER),self.sent.get(LOWER)
        # Not stopped by the upper limit: as much from the grid as before.
        if self._kept()=='surely' and plant.battery>=max(0,self.least)+IDLE_W: return True
        # A battery may take less than asked for, but it must not discharge.
        if self.asked: return plant.battery<=-IDLE_W
        return (upper is not None and plant.ac>upper+EFFECT_MARGIN_W
                or lower is not None and plant.ac<lower-EFFECT_MARGIN_W)

    def _send(self,register,watts):
        """Write a limit. From here on it may be in effect, even if the answer gets lost."""
        known,before,first=register in self.sent,self.sent.get(register),self.limits_held is False
        if self.limits_held is not True: self.hold_limits(True,{RATED_POWER:round(self.rated)})
        self.sent[register]=None
        try: self.connection.limit(register,watts)
        except OSError as error:
            if not isinstance(error,ModbusError) or not refused(error):
                self.wrote_at=monotonic()
                raise
            # Nothing has changed: a limit from before is still there, and no write has renewed it.
            if known: self.sent[register]=before
            else: del self.sent[register]
            if first: self.hold_limits(False)
            if error.exception_code in NO_ACCESS: self._no_write_access(register)
            raise
        self.wrote_at=monotonic()
        # A limit that held the plant where it is and gives way now has to change that.
        ac,sign=self.look[0],1 if register==UPPER else -1
        if known and self.still is None and ac is not None and (
                before is None or (watts-before)*sign>0 and abs(ac-before)<=EFFECT_MARGIN_W): self.still=ac
        self.sent[register]=watts

    def _lift(self,rated):
        """Lift the limits that may be in effect, each once; the mark stays until they are gone (``_confirm``).

        Each write renews both. The upper one, which may be a charge, comes first: when the FEMS refuses that, the
        other one must not go on renewing it.
        """
        if self.limits_held is False: return
        if not self.sent: self.sent=dict.fromkeys(SETTINGS)
        for register,watts in ((UPPER,rated),(LOWER,-rated)):
            if self.sent.get(register,watts)!=watts: self._send(register,watts)

    def _limit(self,rated,upper,lower,step):
        """Send both limits, None for none; the lower one never exceeds the upper one, not even in between.

        Changes below ``step`` wait for the next renewal.
        """
        now=monotonic()
        # An unknown lower limit, as before a restart, may be above the new upper one.
        if self.limits_held is not False and not self.sent: self.sent=dict.fromkeys(SETTINGS)
        if self.sent.get(LOWER,0) is None:
            if self.sent.get(UPPER,0) is None: self._send(UPPER,rated)
            self._send(LOWER,-rated)
        free={UPPER:rated,LOWER:-rated}
        wanted={register:free[register] if watts is None else watts
                for register,watts in ((UPPER,upper),(LOWER,lower)) if watts is not None or register in self.sent}
        if now-self.sent_at<RENEW_S and all(
                watts==self.sent.get(register) or watts!=free[register] and self.sent.get(register) is not None
                and abs(watts-self.sent[register])<step for register,watts in wanted.items()): return
        for register in SETTINGS if wanted.get(UPPER,rated)>=self.sent.get(LOWER,-rated) else reversed(SETTINGS):
            if register not in wanted: continue
            self._send(register,wanted[register])
            if wanted[register]!=free[register]: self.lifted.discard(register)
            elif register not in self.lifted: self.lifted.add(register)
            # Lifted twice, in case the first time had no effect; from then on it needs no renewal.
            else: del self.sent[register]
        self.sent_at=now

    @plugin_operation('apply')
    def _apply(self,command,states):
        charging=command.mode=='grid_charge'
        if charging and not self.grid_charge_available:
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        self.releasing=False
        now=monotonic()
        try: self._regulate(self._plant(now),command,charging,now)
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

    def _regulate(self,plant,command,charging,now):
        """Set the limits for a command, unless the plant has not kept to those before for too long."""
        if now-self.wrote_at>=EXPIRY_S:
            # The FEMS has regulated alone since, unless its time limit is longer: nothing seen now is an effect.
            self.sent={register:None if self._limited(register) else watts for register,watts in self.sent.items()}
            self._forget_effects()
        if self._lasts('ignored',self._beyond(plant),now)>=EFFECT_S:
            self.connection.fail('power_limits',AC_POWER,'The battery does not follow the limits',
                                 'battery_not_following',2)
        # A battery that has given something takes more again than when it was full.
        if plant.battery<=-IDLE_W: self.most=(inf,-inf)
        wanted=min(command.charge_w,self.powers[0]) if charging else 0
        less,self.asked=wanted<self.asked,wanted
        charge=self._charging_power(plant,wanted,now) if charging else 0
        upper,least=self._upper(plant,command,charge,now)
        lower=None if charging else self._lower(plant,command.charge_w,upper,now)
        self.seen_at=now
        if upper is None and lower is None:
            self._lift(plant.rated)
            self._forget_effects()
            self.balance=0
        else:
            # The limit of the grid connection may be what asks for less charging.
            self._limit(plant.rated,upper,lower,step=0 if less else STEP_W)
            self.least=least

    def _forget_effects(self):
        self.least=-inf
        for kind in ('ignored','short'): self.since.pop(kind,None)

    @plugin_operation('release')
    def _release(self,states):
        """Lift the limits at once instead of letting them expire; without a command nothing is written."""
        if self.limits_held is False: return
        self.releasing=True
        if self.sent and not any(self._limited(register) for register in self.sent): return
        self._lift(self._plant(monotonic(),release=True).rated)


PLUGINS=(FeneconModbus,)
