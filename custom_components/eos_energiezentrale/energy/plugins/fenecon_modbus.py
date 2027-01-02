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

from ._transport.falling import Falling
from ._transport.modbus_device import ModbusDevice, ModbusReadError, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    HardwareAPIError, Measurement, PluginField, PluginInfo, PluginParameterError, PowerSupplyReading, WriteDurability,
    bounded, parameters, plugin_operation,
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
# The storage itself: AC power, capacity, rated power of the inverter; lowest and highest AC power possible at present.
RATINGS, RATINGS_COUNT = 604, 102
CAPACITY, RATED, LOWEST, HIGHEST = 616, 618, 702, 704
# Limits of the AC power, discharging positive: at most and at least. 706 (a fixed power) is not used: it would
# switch the regulation of the FEMS off.
UPPER, LOWER = 710, 714
SETTINGS = {UPPER:'max_ac_power',LOWER:'min_ac_power'}
# The sign of a change that weakens each of them; their weakest value is the rated power with this sign.
WEAKER = {UPPER:1,LOWER:-1}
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
# After these attempts the next one waits longer: an empty battery on standby may take power again later.
LATER_S = 21600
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


def enough(watts):
    """The power from which on a charge counts as reached; a battery at rest never does."""
    return max(watts-IDLE_W,watts/2)


class Plant(NamedTuple):
    """One look at the plant, in W: battery charging and grid import positive; ``fits``: a single FENECON Home."""
    soc: float | None
    ac: float
    battery: float
    grid: float | None
    rated: float
    lowest: float | None
    highest: float
    fits: bool

    @property
    def solar(self):
        """PV power as it reaches the AC side, whatever the battery does."""
        return max(0,self.ac+self.battery)

    @property
    def taken(self):
        """What the battery takes, seen from the AC side: without PV its own reading lacks the losses."""
        return self.solar-self.ac


class FeneconConnection(ModbusDevice):
    def __init__(self,values):
        super().__init__(values)
        # 'grid' or 'backup' as told last, None as long as the FEMS has told neither; whether it tells it now.
        self.supply,self.tells=None,False
        # There is another PV inverter, or its power has been told: without a value it is missing, not 0.
        self.others=False
        # Seen for longer than a moment: more than one storage, or no FENECON Home.
        self.unfit=False
        # Blocks that have been read before.
        self.answered=set()

    def holdings(self,address,count,stage):
        """What the FEMS has told before and refuses now it may tell again: control tries again, then pauses."""
        try: data=super().holdings(address,count,stage)
        except ModbusError as error:
            if address not in self.answered or not refused(error): raise
            raise ModbusReadError(str(error),reason='invalid_response') from error
        self.answered.add(address)
        return data

    def missing(self,stage,address,message):
        """Fail because of a value that may come back: control tries again, then pauses, as without any answer."""
        self.fail(stage,address,message,'invalid_response',error=ModbusReadError)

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
        # Without another inverter the FEMS may leave its power out. Only both totals tell that there is none.
        rest=None if None in (watts[SOLAR],watts[OWN_SOLAR]) else watts[SOLAR]-watts[OWN_SOLAR]
        self.others=self.others or watts[OTHER_SOLAR] is not None or (rest or 0)>=IDLE_W
        if not self.others and rest is not None and rest>-IDLE_W: watts[OTHER_SOLAR]=0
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
        """AC power, capacity, rated, lowest and highest present power of the storage; None where it does not say."""
        data=self._filled(RATINGS,RATINGS_COUNT,'storage_ratings')
        own,capacity,rated,lowest,highest=(f32(data,register-RATINGS)
                                           for register in (RATINGS,CAPACITY,RATED,LOWEST,HIGHEST))
        return own,capacity,rated if rated and rated>0 else None,lowest,highest

    def plant(self,rated):
        """The values a command needs, and why there must not be one; ``rated``: as told before."""
        soc,watts=self.telemetry()
        own,_,told,lowest,highest=self.ratings()
        rated=told or rated
        ac,discharge,solar=watts[AC_POWER],watts[BATTERY],watts[OWN_SOLAR]
        margin=max(MATCH_W,MATCH_SHARE*max(abs(value or 0) for value in (ac,discharge,solar)))
        fits=(rated or 0)<=HOME_VA and (None in (own,ac) or abs(own-ac)<=margin)
        plant=Plant(soc,ac,None if discharge is None else -discharge,watts[GRID],rated,lowest,highest,fits)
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
    # FENECON does not say how the FEMS keeps the limits; they expire and are sent again.
    write_durability=WriteDurability(renewed=dict.fromkeys(SETTINGS.values(),RENEW_S))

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
        # What is known about the limits, for every way that changes them. Those acknowledged last (register -> W;
        # None: unknown, the rated power: lifted) and the strictest from before that may still be in effect, as an
        # acknowledged write may not have been carried out. Those lifted once, when the last write may have reached
        # the FEMS, when a command was last complete.
        self.sent,self.old,self.lifted={},{},set()
        self.wrote_at=self.sent_at=-inf
        # AC, battery and grid power seen last, and the limit that alone can be the reason for them.
        self.look,self.bound=(None,)*3,None
        # When the limits were last lifted once more because they are still in effect (or the battery was coming down),
        # and how often.
        self.tried_at,self.repeats=-inf,0
        # The limits are to end, from a release until the next command.
        self.releasing=False
        # Rated power as told last; whether the plant has told all its values, and whether limits from before are
        # accounted for.
        self.rated=None
        self.proven=self.settled=False
        # When the last command was worked out.
        self.seen_at=-inf
        # The battery power the upper limit in effect stands for, charging positive.
        self.least=-inf
        # Since when something has been seen without a break (kind -> time).
        self.since={}
        # How far the battery has come down since it has not kept to a command, and since the end of the last one.
        self.falling,self.ending=Falling(),Falling()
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
            if connection.storage_state() is not None: _,capacity,rated,*_=connection.ratings()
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
        """On its own the FEMS neither charges the battery from the grid nor discharges it into the grid."""
        self.look,self.bound=(ac,battery,grid),None
        if None in self.look: return
        if grid>=IDLE_W and battery>=IDLE_W and ac<=-IDLE_W: self.bound=UPPER
        elif grid<=-IDLE_W and battery<=-IDLE_W: self.bound=LOWER

    def _kept(self):
        """Whether the plant does what a limit makes it do: None, 'maybe' or 'surely'.

        A battery that does less than it could although power is imported or exported may also be empty or full.
        """
        if self.bound: return 'surely'
        _,battery,grid=self.look
        if None in (battery,grid) or abs(grid)<IDLE_W: return None
        charge,discharge=(power or inf for power in self.powers)
        return 'maybe' if (battery<charge-IDLE_W if grid<0 else battery>IDLE_W-discharge) else None

    def _confirm(self,now):
        """Clear the mark once the limits are over. Lifting them is acknowledged, but only that proves nothing."""
        clock=monotonic()
        if self.limits_held is False: return
        # After a pause of the control the next command goes on with them. A release before it is over once the plant
        # keeps to the new ones.
        battery=self.look[1] or 0
        if not self.releasing and any(self._limited(register) for register in self.sent):
            self.ending.start(battery)
            if self.repeats and 'ignored' not in self.since:
                self.repeats=0
                self._note(False,now)
            return
        # Before a restart there may have been a write just now.
        if self.wrote_at==-inf:
            self.wrote_at=clock
            self.ending.start(battery)
        # Some inverters take minutes to come down from a charge. That shows no limit.
        if self.bound and self.ending.goes_on(battery): self.tried_at,self.repeats=clock,0
        if clock-max(self.wrote_at,self.tried_at)<OVER_S: return
        # Without an acknowledged release, as after a restart, even a plant that shows nothing proves no end.
        lifted=self.sent and not any(self._limited(register) for register in self.sent)
        kept=self._kept() or (None if lifted or not self.enabled else 'maybe')
        # With control switched off and no mark this may as well be the FEMS itself.
        if not self.enabled and self.limits_held is None: kept=None
        if kept=='surely' or kept and self.repeats<REPEATS:
            self.tried_at,self.repeats=clock,self.repeats+1
            self._note(self.repeats>REPEATS,now)
            # The measurements are complete; what fails here is tried again, and noted if that goes on.
            try:
                self._plant(clock,release=True)
                self._unknown()
                self._lift()
            except OSError: self.connection.diagnostics['failure']=None
            return
        self._note(False,now)
        self.sent={}
        self.wrote_at,self.repeats=-inf,0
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
        if connection.unfit or self._lasts('doubt',doubt is not None,now)>=DOUBT_S and not self.proven:
            connection.fail('storage_values',AC_POWER,'The values do not fit a FENECON Home',
                            'storage_unsupported' if connection.unfit else doubt,2)
        if doubt or not plant.rated:
            connection.missing('storage_values',AC_POWER,'The values of the FEMS do not fit each other')
        self.rated=plant.rated
        self.proven=True
        self._look(plant.ac,plant.battery,plant.grid)
        if not release and connection.supply=='backup': raise DeviceReadError('The grid has failed')
        return plant

    def _storage_state(self,now):
        """State of the storage; without the app for write access its block is missing for longer than a moment."""
        state=self.connection.storage_state()
        lasting=self._lasts('missing',state is None,now)>=DOUBT_S
        if lasting and not self.proven: self._no_write_access(STORAGE)
        if state is None: self.connection.missing('storage',STORAGE,'The FEMS does not show the storage')
        return state

    def _healthy(self,state,now):
        """No command to a storage with a fault, or to one that does not tell its state."""
        if state==FAULT: self.connection.fail('storage_state',STATE,'The storage reports a fault','storage_fault')
        if self._lasts('health',state not in HEALTHY,now)>=DOUBT_S and not self.proven:
            self.connection.fail('storage_state',STATE,'The storage does not tell its state','telemetry_missing')
        if state not in HEALTHY: self.connection.missing('storage_state',STATE,'The storage does not tell its state')

    def _no_write_access(self,register):
        self.connection.fail('write_access',register,'The app for write access is missing','write_access_missing')

    def _charging_power(self,plant,wanted,now):
        """The power to charge with; asking for more than the battery takes would only hold PV back."""
        most,until=self.most
        watts=wanted if now>=until else min(wanted,most)
        taken=plant.taken
        if taken>=IDLE_W: self.failures=0
        short=self._lasts('short',0<self.least and taken<enough(min(self.least,watts)),now)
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
        return max(0,taken) if taken<watts and (exported or taken>=enough(watts)) else watts

    def _no_charge(self,now,message):
        """Give the charge up for a while, after some attempts in a row for hours."""
        self.failures+=1
        self.retry_at=now+(RETRY_S if self.failures<ATTEMPTS else LATER_S)
        raise GridChargeUnavailable(message)

    def _room(self,plant,least,now):
        """More room above, to find PV that is held back while the battery takes no more.

        If there is some, the inverter delivers more and the next command goes on; if not, the battery gives way
        and the next attempt waits.
        """
        limit=self.sent.get(UPPER) if self._limited(UPPER) else None
        if limit is None: self.probe_at,self.seen=now+PROBE_PAUSE_S,inf
        if abs(plant.taken-least)>=IDLE_W: return 0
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
            wanted=-plant.taken+(max(0,inf if plant.grid is None else plant.grid) if self._limited(UPPER) else 0)
            if wanted<=command.discharge_w+STEP_W: return None,-inf
        else: least=0
        # What PV leaves beyond the house and a limited charge is exported: no risk in that much room, and the lower
        # limit can follow the PV power up without waiting for the upper one.
        spare=0 if command.charge_w>=self.powers[0] else plant.taken-(plant.grid or 0)-command.charge_w
        room=0 if least<0 else spare if spare>=IDLE_W else self._room(plant,least,now)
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
        limit=min(plant.solar-charge-(RETURN_W if self.balance<0 else 0),plant.highest,
                  plant.rated if upper is None else upper)
        # Below 0 W it is the surplus of other PV inverters that may charge the battery, never the grid.
        return max(limit,min(0,0 if plant.grid is None else plant.ac+plant.grid))

    def _limited(self,register):
        """True while a limit may be in effect; one that was lifted is none."""
        if register not in self.sent: return False
        watts=self.sent[register]
        return watts is None or watts*WEAKER[register]<self.rated

    def _unknown(self):
        """Any limit may be in effect, as after a restart."""
        self.sent=dict.fromkeys(SETTINGS)
        self.old={register:-sign*self.rated for register,sign in WEAKER.items()}

    def _strictest(self,register):
        """The strictest value a limit may have at present."""
        sign=WEAKER[register]
        if register not in self.sent: return sign*inf
        return sign*min(sign*watts for watts in (self.sent[register],self.old[register]) if watts is not None)

    def _beyond(self,plant):
        """True when the plant does not keep to the last command."""
        upper,lower=self.sent.get(UPPER),self.sent.get(LOWER)
        # From or into the grid as a limit from before demanded, not as the last one does.
        if self.sent.get(self.bound) is not None:
            old,power,last=(WEAKER[self.bound]*watts for watts in (self.old[self.bound],plant.ac,self.sent[self.bound]))
            # Far enough from the last one it may also be somewhat more than the one before.
            if old<last and power<=last-(IDLE_W if old<=power+IDLE_W else EFFECT_MARGIN_W): return True
        # A battery may take less than asked for, but it must not discharge.
        if self.asked: return plant.battery<=-IDLE_W
        return (upper is not None and plant.ac>upper+EFFECT_MARGIN_W
                or lower is not None and plant.ac<lower-EFFECT_MARGIN_W)

    def _ignored(self,plant,now):
        """Seconds since when the plant has not kept to the last command, without coming down either."""
        beyond=self._beyond(plant)
        # Some inverters take minutes to come down.
        if beyond and ('ignored' not in self.since or self.falling.goes_on(plant.battery)):
            self.falling.start(plant.battery)
            self.since['ignored']=now
        return self._lasts('ignored',beyond,now)

    def _send(self,register,watts):
        """Write a limit. From here on it may be in effect, even if the answer gets lost."""
        sign,first=WEAKER[register],self.limits_held is False
        known,before,old,strictest=(
            register in self.sent,self.sent.get(register),self.old.get(register),self._strictest(register))
        if self.limits_held is not True: self.hold_limits(True,{RATED_POWER:round(self.rated)})
        self.sent[register],self.old[register]=None,sign*min(sign*strictest,sign*watts)
        try: self.connection.limit(register,watts)
        except OSError as error:
            if not isinstance(error,ModbusError) or not refused(error):
                self.wrote_at=monotonic()
                raise
            # Nothing has changed: a limit from before is still there, and no write has renewed it.
            if known: self.sent[register],self.old[register]=before,old
            else: del self.sent[register],self.old[register]
            if first: self.hold_limits(False)
            if error.exception_code in NO_ACCESS: self._no_write_access(register)
            raise
        self.wrote_at=monotonic()
        # Only the value from before may still be there instead, unless the plant shows that an older one is.
        self.sent[register],self.old[register]=watts,strictest if before is None or self.bound==register else before

    def _lift(self):
        """Lift the limits that may be in effect, each once; the mark stays until they are gone (``_confirm``).

        Each write renews both. The upper one, which may be a charge, comes first: when the FEMS refuses that, the
        other one must not go on renewing it.
        """
        if self.limits_held is False: return
        if not self.sent:
            self._unknown()
            self.ending.start(self.look[1] or 0)
        for register,sign in WEAKER.items():
            if self.sent.get(register,sign*self.rated)!=sign*self.rated: self._send(register,sign*self.rated)

    def _limit(self,upper,lower,step):
        """Send both limits, None for none. Changes below ``step`` wait for the next renewal.

        The lower one never exceeds the upper one, whatever of the values from before is still in effect: a limit
        that has to cross the other one waits for the next command, which weakens that one a second time.
        """
        now=monotonic()
        # Limits nobody remembers, e.g. after a new address, may be there as well. Each write would renew them.
        if not self.sent and not self.settled: self._unknown()
        self.settled=True
        free={register:sign*self.rated for register,sign in WEAKER.items()}
        wanted={register:free[register] if watts is None else watts
                for register,watts in ((UPPER,upper),(LOWER,lower)) if watts is not None or register in self.sent}
        if now-self.sent_at<RENEW_S and all(
                watts==self.sent.get(register) or watts!=free[register] and self.sent.get(register) is not None
                and abs(watts-self.sent[register])<step for register,watts in wanted.items()): return
        # What has to give way comes first. An unknown upper limit always does: it may be a charge.
        falls=wanted.get(UPPER,inf)<self._strictest(LOWER) and self.sent.get(UPPER,0) is not None
        for register,other in ((LOWER,UPPER),(UPPER,LOWER)) if falls else ((UPPER,LOWER),(LOWER,UPPER)):
            if register not in wanted: continue
            sign=WEAKER[register]
            watts=sign*max(sign*wanted[register],sign*self._strictest(other))
            self._send(register,watts)
            if watts!=free[register]: self.lifted.discard(register)
            elif register not in self.lifted or self.bound==register: self.lifted.add(register)
            # Lifted twice, in case the first time had no effect; from then on it needs no renewal.
            else: del self.sent[register],self.old[register]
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
            for register in filter(self._limited,self.sent):
                self.sent[register],self.old[register]=None,self._strictest(register)
            self._forget_effects()
        if self._ignored(plant,now)>=EFFECT_S:
            self.connection.fail('power_limits',AC_POWER,'The battery does not follow the limits',
                                 'battery_not_following',2)
        # A battery that has given something takes more again than when it was full.
        if plant.battery<=-IDLE_W: self.most=(inf,-inf)
        wanted=min(command.charge_w,self.powers[0]) if charging else 0
        if charging and not self.asked and plant.lowest is not None and plant.solar-plant.lowest<IDLE_W:
            raise GridChargeUnavailable('The battery takes nothing at present')
        less,self.asked=wanted<self.asked,wanted
        charge=self._charging_power(plant,wanted,now) if charging else 0
        upper,least=self._upper(plant,command,charge,now)
        lower=None if charging else self._lower(plant,command.charge_w,upper,now)
        self.seen_at=now
        if upper is None and lower is None:
            self._lift()
            self._forget_effects()
        else:
            # The limit of the grid connection may be what asks for less charging.
            self._limit(upper,lower,step=0 if less else STEP_W)
            self.least=least

    def _forget_effects(self):
        self.least,self.balance=-inf,0
        for kind in ('ignored','short'): self.since.pop(kind,None)

    @plugin_operation('release')
    def _release(self,states):
        """Lift the limits at once instead of letting them expire; without a command nothing is written."""
        if self.limits_held is False: return
        self.releasing=True
        if self.sent and not any(self._limited(register) for register in self.sent): return
        self._plant(monotonic(),release=True)
        self._lift()
        # The next command starts anew.
        self._forget_effects()


PLUGINS=(FeneconModbus,)
