"""E3/DC home power stations (S10, S20, E3/DC one) over Modbus TCP with the protocol "E3DC".

Register numbers are those of E3/DC's documentation; the address on the wire is one lower. Numbers of 32 bits have
their low word first. Sources: E3/DC, "Kurzanleitung Modbus/TCP" V1.6 (2017) for the measurements;
https://github.com/AlCalzone/e3dc-ess-modbus (Apache-2.0) for battery control, limits and capacity; evcc (MIT) for
the sum of PV and additional generators.

Control (off by default) needs a device that knows register 40199. The only command is a battery power, which the
device drops 30 s after the last write; then, and after a failure of Home Assistant, it regulates itself again.
Limits are therefore left to the device as long as its battery keeps them. Only beyond a limit does the plugin set
the power, following the need of the house, and gives control back once the need is within the limits again.
"""
from datetime import datetime, timezone
from math import floor
from time import monotonic
from typing import NamedTuple

from ._transport.falling import Falling
from ._transport.modbus_device import ILLEGAL_ADDRESS, ModbusDevice, ModbusReadError, connection_fields, refused
from ._transport.modbus_tcp import ModbusError
from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryNameplate, BatteryReading, DeviceReadError, GridChargeUnavailable,
    Measurement, PluginField, PluginInfo, PowerSupplyReading, WriteDurability, bounded, parameters, plugin_operation,
)

# Identification; a block of measurements from PV power to backup status.
IDENTITY, E3DC = 40001, 0xE3DC
TELEMETRY, TELEMETRY_COUNT = 40068, 17
PV, BATTERY, HOUSE, GRID, FEEDERS, LEVEL, BACKUP = 40068, 40070, 40072, 40074, 40076, 40083, 40084
# Battery power to follow (write only), and the end of remote control; since firmware 2025_40.
SETPOINT, STOP = 40197, 40199
# What the battery takes and gives at present, stored energy and capacity; since firmware 2026_04.
ALLOWED, ALLOWED_COUNT, CAPACITY = 40202, 8, 40208
# Names of the settings in the write monitor.
SETTINGS = {SETPOINT:'power_setpoint',STOP:'power_setpoint_active'}
# Backup status: 1 active, 2 not active. The others do not renew the last report of these two, as E3/DC does not say
# that they cannot appear while the grid is down: 3 (not available), 4 (its switch is off or in the wrong position),
# and 0 (a device without backup power, or an empty answer once it has reported one).
SUPPLIES = {1:'backup',2:'grid'}
# More than any device can move: such a measurement is none.
MOST_W = 1000000
ILLEGAL_FUNCTION, REFUSED = 1, (3, 4)

# E3/DC allows ten requests per second.
PAUSE_S = .1
# The device drops a battery power after EXPIRY_S; it may have received it a little later than it was sent.
# Control runs every 3 to 11 s, so it is repeated after 8 to 16 s: once may fail.
EXPIRY_S, LAPSED_S, RENEW_S = 30, 40, 8
# Smaller changes of the battery power wait for the next repetition.
STEP_W = 100
# Beyond a limit by more than this the plugin takes over. It gives control back after the need has been
# END_MARGIN_W within the limits for END_S.
TOLERANCE_W = 50
END_MARGIN_W, END_S = 200, 30
# The battery power has to follow within a tenth, at least IDLE_W and at most EFFECT_MARGIN_W. The device may show its
# measurements up to a minute late: what fits any own power of the last SHOWN_S is right, and all times are longer.
IDLE_W, EFFECT_MARGIN_W, EFFECT_S, SHOWN_S = 100, 300, 120, 90
# A charge from the grid without effect is given up and tried again after RETRY_S, from this often in a row on after
# LATE_S.
START_S, RETRY_S, ATTEMPTS, LATE_S = 180, 900, 3, 6*3600
FULL_SOC = 95
# Something else drives the battery: for EFFECT_S it charges from or discharges into the grid with this much, and that
# fits none of the own powers it may still be shown with. That is longer than an own charge from before a restart lasts
# and is shown. A nearly empty battery may charge from the grid to protect itself. Only the time between two readings
# counts, and without one for GAP_S it starts anew.
FOREIGN_W, LOW_SOC, GAP_S = 300, 10, 60


def s32(words,address,start):
    """A signed value of a block that begins at register ``start``, low word first."""
    value=words[address-start] | words[address-start+1]<<16
    return value-(1<<32) if value>>31 else value


def margin(watts):
    """How far the battery power may be from the one it was set to."""
    return min(EFFECT_MARGIN_W,max(IDLE_W,abs(watts)/10))


def fits(watts,target):
    """True if this can be the power of a battery that was set to ``target``; it may also give or take less."""
    low,high=min(0,target),max(0,target)
    return low-margin(low)<=watts<=high+margin(high)


class Flow(NamedTuple):
    """One reading in W; charging the battery, import from the grid and consumption are positive."""
    solar: int
    battery: int
    house: int
    grid: int
    feeders: int
    soc: int
    backup: int


class E3dcConnection(ModbusDevice):
    ADDRESS_OFFSET=-1

    def __init__(self,values):
        super().__init__(values,pause=PAUSE_S)
        # Whether the device has reported what its battery can do.
        self.limits_known=False

    def identify(self):
        words=self.optional(self.holdings,IDENTITY,1,'identity')
        if words==[0]: self.unread('identity',IDENTITY)
        if words!=[E3DC]:
            self.fail('identity',IDENTITY,'Expected an E3/DC power station with the protocol E3DC','device_identity')

    def flow(self):
        self.identity()
        data=self.holdings(TELEMETRY,TELEMETRY_COUNT,'telemetry')
        if not any(data): self.unread('telemetry',TELEMETRY,TELEMETRY_COUNT)
        powers=(s32(data,address,TELEMETRY) for address in (PV,BATTERY,HOUSE,GRID,FEEDERS))
        return Flow(*powers,data[LEVEL-TELEMETRY],data[BACKUP-TELEMETRY])

    def allowed(self):
        """What the battery takes and gives at present (W) and its capacity (Wh, 0: not said); None: older firmware."""
        if self.limits_known: words=self.holdings(ALLOWED,ALLOWED_COUNT,'battery_limits')
        else: words=self.optional(self.holdings,ALLOWED,ALLOWED_COUNT,'battery_limits')
        if words is None: return None
        # Discharging is negative in the device.
        values=[sign*s32(words,address,ALLOWED) for address,sign in ((ALLOWED,1),(ALLOWED+2,-1),(CAPACITY,1))]
        # Some firmware answers with zeros only, but not once it has reported them.
        if any(bounded(value,0,MOST_W) is None for value in values) or self.limits_known and not any(values):
            self.unread('battery_limits',ALLOWED,ALLOWED_COUNT)
        self.limits_known=any(values)
        return tuple(values) if self.limits_known else None

    def command(self,watts):
        """Set the battery power, charging positive. It cannot be read back."""
        words=[watts & 0xFFFF,watts>>16 & 0xFFFF]
        self._request(SETTINGS[SETPOINT],SETPOINT,2,lambda: self.client.send(SETPOINT+self.ADDRESS_OFFSET,words))

    def unsupported(self):
        self.fail(SETTINGS[SETPOINT],SETPOINT,'The device takes no battery power','remote_control_missing',2)


class E3dcModbus(BatteryDriver):
    info=PluginInfo('e3dc_modbus','E3/DC home power station / Modbus TCP','battery')
    configuration=connection_fields(1)+(
        PluginField('remote_control','Enable battery control','boolean',default=False),
        PluginField('grid_charge_supported','Allow charging from the grid','boolean',default=False),
    )
    ids=dict.fromkeys(('soc','charge_power','discharge_power','mode'),'')
    # Whether a vehicle counts on the battery; without the own grid meter also what the house needs.
    uses_dispatch_context=True
    # E3/DC does not say how the device keeps a battery power; it expires and is sent again.
    write_durability=WriteDurability(renewed={SETTINGS[SETPOINT]:RENEW_S})

    def __init__(self,ha,params):
        values=parameters(self.configuration,params)
        self.connection=E3dcConnection(values)
        self.connection.owner=self
        self.read_diagnostics=self.connection.diagnostics
        self._source_problems=self.connection.problems
        self.client=self.connection.client
        self.client.on_write=self._written_register
        self.measurement_keys=BatteryDriver.measurement_keys+('solar','inverter_ac')+(
            ('grid','house_total') if self.connection.grid else ())
        self.enabled=values['remote_control']
        # Grid charging is declared, so that a planned one holds the charge instead of ending control.
        self.features=BatteryFeatures(self.enabled,self.enabled,self.enabled)
        self.grid_charge=self.enabled and values['grid_charge_supported']
        # The battery power that may be in effect (charging positive), when it was sent, and whether the device has
        # acknowledged it; None: it regulates itself. ``charging``: it is a charge from the grid, no limit.
        self.setpoint=self.sent_at=None
        # Those before with the time of their end, as long as they may be shown; and the start, as there may have been
        # one right before it.
        self.past=[]
        self.started_at=monotonic()
        self.confirmed=self.charging=False
        # What supplies the house, as far as the device has said it, and when.
        self.supply=self.supply_at=None
        # What the house needed beyond PV at the last reading.
        self.need=None
        # Since when the need has been within the limits.
        self.free_since=None
        # When the battery was looked at last, and the own power it was shown with last.
        self.watched_at=self.followed=None
        # Whether its power was another one than it should have, and how far it has come down since.
        self.beyond,self.falling=False,Falling()
        # Since when it has fitted no own power although one is set, an own charge has not begun, and something else has
        # driven it.
        self.excess_since=self.idle_since=self.foreign_since=None
        # Whether it is certain that it does not keep its limit: until it does, or until the release.
        self.ignored=False
        self.failures=0
        self.retry_at=None

    def _written_register(self,address,words):
        address-=self.connection.ADDRESS_OFFSET
        self.written(SETTINGS[address],s32(words,address,address) if address==SETPOINT else words[0])

    @property
    def device_key(self):
        return self.connection.device_key

    @property
    def grid_charge_available(self):
        # A group asks before it commands any of its storages. A running charge goes on until another control is
        # certain.
        return self._may_charge() and (self.charging or self.foreign_since is None)

    def _may_charge(self):
        return self.grid_charge and (self.retry_at is None or monotonic()>=self.retry_at)

    def close(self):
        self.client.close()

    def _ask(self,read,*args):
        """Read before a command; if the answer is a refusal or empty, e.g. by a busy device, nothing was sent.

        Control waits then, and pauses if that lasts."""
        try: return read(*args)
        except ModbusError as error:
            if error.reason not in ('rejected','invalid_response'): raise
            raise ModbusReadError('The device gives no measurements',reason='invalid_response') from error

    def _flow(self,now=None):
        flow=self.connection.flow()
        if flow.backup in SUPPLIES:
            self.supply,self.supply_at=SUPPLIES[flow.backup],now or datetime.now(timezone.utc)
        return flow

    def _read(self,states,now):
        connection=self.connection
        connection.diagnostics['failure']=None
        connection.problems.clear()
        flow=self._flow(now)
        soc=bounded(flow.soc,0,100)
        watts=bounded(flow.battery,-MOST_W,MOST_W)
        house,grid=bounded(flow.house,0,MOST_W),bounded(flow.grid,-MOST_W,MOST_W)
        modules,feeders=bounded(flow.solar,0,MOST_W),bounded(flow.feeders,-MOST_W,MOST_W)
        # Generation of additional feeders is negative in the device; what they draw at night is no PV power.
        # The sign of its AC power is not documented: that is what the house does not take from the grid.
        values={'solar':None if None in (modules,feeders) else modules+max(0,-feeders),
                'inverter_ac':None if None in (house,grid) else house-grid}
        if connection.grid: values.update(grid=grid,house_total=house)
        for key,address in (('solar',PV if modules is None else FEEDERS),
                            ('inverter_ac',HOUSE if house is None else GRID),('grid',GRID),('house_total',HOUSE)):
            if key in values and values[key] is None: connection.problem(key,address,2,45,'out_of_range')
        self.need=None if None in (grid,watts) else grid-watts
        if soc is None: connection.problem('battery_soc',LEVEL,reason='out_of_range')
        if watts is None:
            for key in ('battery_charge','battery_discharge'): connection.problem(key,BATTERY,2,reason='out_of_range')
        measurements={key:Measurement(value,now if value is not None else None) for key,value in values.items()}
        stamp=now if watts is not None else None
        supply=None if self.supply is None else PowerSupplyReading(self.supply,self.supply_at)
        return BatteryReading(soc,None if watts is None else max(0,watts),None if watts is None else max(0,-watts),
                              now if soc is not None else None,stamp,stamp,measurements,supply)

    def nameplate(self):
        """Size of the battery, and what the device measures right now.

        Its powers are those of this moment, less for a cold, full or empty battery, so the user is asked for them."""
        try:
            flow,allowed=self.connection.flow(),self.connection.allowed()
            return BatteryNameplate(allowed and allowed[2] or None,
                                    hybrid=True if bounded(flow.solar,1,MOST_W) else None,
                                    grid_meter=True if bounded(flow.grid,-MOST_W,MOST_W) else None)
        finally: self.client.close()

    @plugin_operation('power_limits')
    def power_limits(self,states):
        self._ask(self.connection.identity)
        allowed=self._ask(self.connection.allowed)
        return allowed and allowed[:2]

    def _look(self):
        """What the device measures right now and what else drives the battery, before a command and before its end."""
        flow=self._ask(self._flow)
        # One impossible value makes the others doubtful as well; an own battery power lapses if that lasts.
        if None in (bounded(flow.battery,-MOST_W,MOST_W),bounded(flow.grid,-MOST_W,MOST_W),bounded(flow.soc,0,100)):
            self.connection.unread('telemetry',TELEMETRY,TELEMETRY_COUNT)
        # Without the grid the battery shows nothing about other controls.
        if self.supply!='backup': self._watch(flow)
        return flow

    def _watch(self,flow):
        """Note since when the battery does something else than its own powers of the last SHOWN_S."""
        now,target=monotonic(),self.setpoint
        # An own power has lapsed by then, and with it what was seen of that.
        if self.watched_at is not None and now-self.watched_at>=GAP_S: self.foreign_since=None
        self.watched_at=now
        self.past=[(watts,ended) for watts,ended in self.past if now-ended<SHOWN_S]
        # Some inverters take minutes to come down. What is left then counts like an own power that has just ended.
        # Right after a start that may be a charge from before, which looks like another control.
        since_start=self.foreign_since is not None and self.foreign_since-self.started_at<SHOWN_S
        before,self.beyond=self.beyond,(not fits(flow.battery,target) if target is not None
                                        else bool(self.past) or since_start)
        if not (before and self.beyond): self.falling.start(flow.battery)
        elif self.falling.goes_on(flow.battery): self.past.append((flow.battery,now))
        own=[watts for watts in (target,*(watts for watts,_ in self.past))
             if watts is not None and fits(flow.battery,watts)]
        if own: self.followed=own[0]
        elif target is None: self.followed=None

        def since(before,applies):
            return (now if before is None else before) if applies else None
        self.excess_since=since(self.excess_since,target is not None and not own)
        if own: self.ignored=False
        elif not self.charging and self._lasted(self.excess_since,EFFECT_S): self.ignored=True
        # Whatever else the battery does, and only while it has room: a nearly full one takes little power.
        begun=target is not None and flow.battery>=min(IDLE_W,target/2)
        self.idle_since=since(self.idle_since,self.charging and not begun and flow.soc<FULL_SOC)
        if self.charging and target and begun: self.failures=0
        # On its own the device never moves energy between battery and grid. A battery that stays at an own power of
        # before does not follow the one that is set now; that is no other control.
        both=min(flow.battery,flow.grid) if flow.battery>0 else min(-flow.battery,-flow.grid)
        stays=self.followed is not None and fits(flow.battery,self.followed)
        self.foreign_since=since(self.foreign_since,both>=FOREIGN_W and flow.soc>=LOW_SOC and not own and not stays)

    def _lasted(self,since,seconds):
        """True when something has been seen for this long, up to the last reading."""
        return since is not None and self.watched_at-since>=seconds

    def _check_followed(self):
        """A battery that ignores its limit gets no other power, but the end of a charge; its release is always
        allowed."""
        if self.ignored: self.connection.fail(
            'power_setpoint',BATTERY,'The battery does not follow its power','readback_mismatch',2)

    def _foreign(self):
        """True once it is certain that something else drives the battery, until that ends."""
        return self._lasted(self.foreign_since,EFFECT_S)

    def _judge_anew(self):
        self.excess_since=self.idle_since=None
        self.ignored=False

    def _state(self):
        return (self.setpoint,self.sent_at,self.charging,self.confirmed,self.excess_since,self.idle_since,
                self.ignored)

    def _write(self,before,write,*args):
        """Until the device acknowledges a write, it may be in effect or not. Only a clear refusal leaves all as
        ``before``: a gateway may also have missed the answer."""
        self.confirmed=False
        try: write(*args)
        except ModbusError as error:
            if refused(error):
                (self.setpoint,self.sent_at,self.charging,self.confirmed,self.excess_since,self.idle_since,
                 self.ignored)=before
            # Control sends the command again for a while, then it pauses.
            elif error.exception_code is not None:
                raise ModbusReadError('The device is busy',reason='invalid_response') from error
            raise
        self.confirmed=True

    def _command(self,watts,*,charging=False):
        """Set the battery power and keep it alive; ``charging`` from the grid or to keep a limit."""
        now=monotonic()
        # A charge is lowered at once: the limit of the grid connection or less sun may be the reason.
        if self.confirmed and now-self.sent_at<RENEW_S and (watts==self.setpoint or (
                abs(watts-self.setpoint)<STEP_W and watts*self.setpoint>0 and not 0<watts<self.setpoint)): return
        connection=self.connection
        if self.setpoint is None and self._ask(
                connection.optional,connection.holdings,STOP,1,'remote_control') is None: connection.unsupported()
        before=self._state()
        if charging!=self.charging:
            self.charging=charging
            self._judge_anew()
        if self.setpoint not in (None,watts): self.past.append((self.setpoint,now))
        self.setpoint,self.sent_at=watts,now
        try: self._write(before,connection.command,watts)
        except ModbusError as error:
            if error.exception_code in (ILLEGAL_FUNCTION,ILLEGAL_ADDRESS): connection.unsupported()
            raise

    def _in_effect(self):
        return self.setpoint is not None and monotonic()-self.sent_at<LAPSED_S

    def _end(self):
        """Let the device regulate itself again. A battery power that has lapsed needs no command, and neither does one
        that something else has replaced: the command would end that as well."""
        if self.setpoint is not None:
            if self._in_effect() and not self._foreign():
                self._ask(self.connection.identity)
                self._write(self._state(),self.connection.send,STOP,1,'remote_control')
            self.past.append((self.setpoint,min(monotonic(),self.sent_at+LAPSED_S)))
        self.setpoint=self.sent_at=self.free_since=None
        self.confirmed=self.charging=False

    def _leave(self):
        """Like ``_end`` while control goes on; False where the device refuses that and needs another battery power."""
        try: self._end()
        except ModbusError as error:
            if not refused(error): raise
            # The next cycle tries again.
            self.free_since=monotonic()-END_S
            return False
        return True

    def _give_up_charging(self,message):
        """Control holds the charge instead until the next attempt."""
        self.failures+=1
        self.retry_at=monotonic()+(RETRY_S if self.failures<ATTEMPTS else LATE_S)
        raise GridChargeUnavailable(message)

    def _charge(self,watts,flow):
        """Charge the battery with ``watts``, from PV first and the rest from the grid.

        After a refusal control holds the charge in the same cycle, which ends a charge that is still running."""
        if self.foreign_since is not None and not self.charging:
            raise GridChargeUnavailable('Something else charges or discharges the battery')
        if self.charging and (self._lasted(self.idle_since,START_S) or self._lasted(self.excess_since,EFFECT_S)):
            self._give_up_charging('The battery does not follow the charging command')
        self._check_followed()
        allowed=self._ask(self.connection.allowed)
        if allowed is not None: watts=min(watts,allowed[0])
        # A nearly full battery takes nothing; that is no failure.
        if not watts and flow.soc<FULL_SOC: raise GridChargeUnavailable('The battery takes no power at present')
        try: self._command(watts,charging=True)
        except ModbusError as error:
            if error.exception_code not in REFUSED: raise
            self._give_up_charging('The device refuses the charging power')

    def _limit(self,flow,incoming,outgoing,surplus):
        """Keep charging and discharging below the limits; ``surplus`` is what the house leaves over, None: unknown."""
        now=monotonic()
        # The battery may still be shown with an own power that has ended: then the need counts as well.
        shown=self.past or now-self.started_at<SHOWN_S
        within=-outgoing-TOLERANCE_W<=flow.battery<=incoming+TOLERANCE_W
        if self.setpoint is None and not shown and within: return self._judge_anew()
        most=self._ask(self.connection.allowed) or (MOST_W,MOST_W)
        # By itself the device follows its own meter, whatever the common need is.
        needs=surplus,flow.battery-flow.grid

        def kept(room):
            """True if the device keeps the limits by itself: the battery can do no more, or no more is needed."""
            return all((incoming>=most[0] or need is not None and need<=incoming-room)
                       and (outgoing>=most[1] or need is not None and need>=room-outgoing) for need in needs)
        if self.setpoint is None:
            if within and kept(-TOLERANCE_W): return self._judge_anew()
        else:
            free=kept(END_MARGIN_W)
            self.free_since=(self.free_since or now) if free else None
            if free and (self.charging or self.ignored or now-self.free_since>=END_S) and self._leave(): return
        self._check_followed()
        surplus=round(surplus or 0)
        try: self._command(max(-min(outgoing,most[1]),min(incoming,most[0],surplus)))
        except ModbusError as error:
            # The next cycle tries again as long as the power before is certainly in effect, keeps the limits as well
            # and moves nothing between battery and grid.
            if error.exception_code not in REFUSED: raise
            if (not self.confirmed or not -outgoing<=self.setpoint<=incoming
                    or not min(0,surplus)-TOLERANCE_W<=self.setpoint<=max(0,surplus)+TOLERANCE_W
                    or monotonic()-self.sent_at>=EXPIRY_S):
                self.connection.fail(SETTINGS[SETPOINT],SETPOINT,'The device refuses the power','command_refused',2)

    @plugin_operation('apply')
    def _apply(self,command,states):
        if command.mode=='grid_charge' and not self._may_charge():
            raise GridChargeUnavailable('Charging from the grid is switched off or has no effect')
        if not self._in_effect(): self._end()
        flow=self._look()
        if self.supply=='backup':
            # Without the grid the device alone supplies the house. Control pauses with the next reading; until then
            # nothing may count on this command.
            self._leave()
            raise ModbusReadError('The device runs without the grid',reason='invalid_response')
        if self._foreign():
            self.connection.fail('telemetry',BATTERY,'The battery is driven by another control','forcible_foreign',2)
        charge=floor(command.charge_w)
        if command.mode=='grid_charge' and charge>=STEP_W: return self._charge(charge,flow)
        discharge=0 if command.mode in ('block_discharge','grid_charge') else floor(command.discharge_w)
        if command.required_discharge_w>0:
            allowed=self._ask(self.connection.allowed)
            if allowed is not None and allowed[1]<command.required_discharge_w:
                self.connection.fail('battery_limits',ALLOWED+2,'The battery gives less than a vehicle needs',
                                     'support_unavailable',2)
        # In a group of storages the need is this device's share of the common one. If it is what this device has
        # reported itself, its measurement of right now is the better one.
        need=command.net_demand_w
        if self.connection.grid and need in (None,self.need): need=flow.grid-flow.battery
        self._limit(flow,charge,discharge,None if need is None else -need)

    @plugin_operation('release')
    def _release(self,states):
        """Back to the device's own regulation; without a battery power of this plugin nothing is written."""
        if self._in_effect():
            # What was seen in the last cycle may be over; without measurements it has to do.
            try: self._look()
            except DeviceReadError: pass
        self._end()
        self._judge_anew()


PLUGINS=(E3dcModbus,)
