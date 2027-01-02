"""OCPP 1.6J transport on its own loop; no sockets or schema work in HA's loop."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hmac
import json
import logging
import secrets
import ssl
from collections import deque
from threading import Condition, Event, Thread
from time import monotonic

from aiohttp import WSMsgType, web
from ocpp.routing import on
from ocpp.exceptions import OCPPError as ProtocolError
from ocpp.v16 import ChargePoint, call, call_result
from ocpp.v16.enums import Action

from ...sdk import HardwareAPIError, instant, number, report_write


_LOGGER = logging.getLogger(__name__)
# Protocol frames may contain credentials, identifiers and private measurements.
# Use a private, disabled logger instead of ocpp's raw-frame logging.
WIRE_LOG = logging.Logger(__name__ + '.wire', level=logging.CRITICAL + 1)
WIRE_LOG.propagate = False

STALE_S = 120            # measurements older than this (local receipt) are invalid
SEEN_S = 180             # without any message for this long the charge point counts as offline
TRIGGER_S = 30           # request meter values when none arrived for this long
SAMPLE_INTERVAL_S = 10   # meter value interval written during automatic setup
BOOT_WAIT_S = 5          # wait for a spontaneous BootNotification before running setup
PROFILE_FALLBACK_S = 180 # an unrenewed charging profile drops to 0 A after this
CLOCK_SLACK_S = 60       # absolute profiles start this early; tolerates a charger clock running behind
REBASE_S = 45            # only older charger times for this long: its clock was set back
START_RETRY_S = 30       # a listener that could not start is opened again after this
COMMAND_TIMEOUT_S = 10   # a command without an answer in this time counts as unconfirmed
PHASE_CONFIRM_S = 90     # a charging vehicle must show the requested phases within this time
PHASE_NO_POWER_S = 180   # a released vehicle that draws nothing this long after a switch does not confirm it
PHASE_SAMPLES = 2        # consecutive measurements that confirm or contradict the phases
LEG_ACTIVE_W = 200       # a phase with less power or current than this is not in use
LEG_ACTIVE_A = 1
MEASURANDS = 'Power.Active.Import,Current.Offered'
LEG_CURRENT = 'Current.Import'
PHASE_SWITCH_KEY = 'ConnectorSwitch3to1PhaseSupported'
BOUNDARY_CONTEXTS = ('Transaction.Begin', 'Transaction.End')
ACTIVE = ('Charging', 'SuspendedEV', 'SuspendedEVSE')
CONFIGURATION_KEYS = ('ChargeProfileMaxStackLevel', 'ChargingScheduleAllowedChargingRateUnit',
    'SupportedFeatureProfiles', 'MeterValuesSampledData', 'MeterValueSampleInterval', 'NumberOfConnectors')


def utc_now():
    return datetime.now(timezone.utc)


class OCPPError(HardwareAPIError):
    """Fixed, safe failure text; never include frames or client identifiers."""


class Socket:
    def __init__(self, websocket):
        self.websocket = websocket

    async def send(self, text):
        await self.websocket.send_str(text)

    async def recv(self):
        message = await self.websocket.receive()
        if message.type != WSMsgType.TEXT:
            raise ConnectionError('OCPP connection closed')
        return message.data


def listed(value, item):
    return item.lower() in {part.strip().strip("'").lower() for part in (value or '').split(',')}


class Session(ChargePoint):
    def __init__(self, server, websocket):
        super().__init__('configured-charge-point', Socket(websocket), response_timeout=8, logger=WIRE_LOG)
        self.server = server

    async def route_message(self, raw_msg):
        from ocpp.messages import unpack
        try:
            unpack(raw_msg)
            if self._response_queue.qsize() >= 16:
                raise ValueError('Too many unmatched responses')
        except Exception:
            self.server.connection_error = 'protocol_error'
            await self._connection.websocket.close(code=1002)
            return
        await super().route_message(raw_msg)

    async def _send(self, message):
        if json.loads(message)[0] == 4:
            self.server.connection_error = 'protocol_error'
        await super()._send(message)

    @on(Action.boot_notification)
    async def boot(self, charge_point_model, charge_point_vendor, **kwargs):
        server = self.server
        with server.changed:
            server.seen()
            # A transaction may not survive the reboot; the next conclusive status decides.
            server.rebooted = True
            server.status = 'unknown'
            server.watts = server.watts_at = server.offered = server.limit = None
            server.prepared = server.prepare_tried = False
            server.doubt_phases(rebooted=True)
            server.charger_info = {'vendor':str(charge_point_vendor)[:20], 'model':str(charge_point_model)[:20]}
            server.changed.notify_all()
        server.schedule_setup()
        return call_result.BootNotification(current_time=utc_now().isoformat(), interval=60, status='Accepted')

    @on(Action.heartbeat)
    async def heartbeat(self):
        with self.server.changed:
            self.server.seen()
        return call_result.Heartbeat(current_time=utc_now().isoformat())

    @on(Action.authorize)
    async def authorize(self, id_tag):
        server = self.server
        with server.changed:
            server.seen()
            accepted = server.tag_allowed(id_tag) and not server.foreign_tag(id_tag)
        return call_result.Authorize(id_tag_info={'status':'Accepted' if accepted else 'Invalid'})

    @on(Action.status_notification)
    async def status_notification(self, connector_id, error_code, status, **kwargs):
        server = self.server
        with server.changed:
            server.seen()
            if connector_id == 0:
                server.station_fault = error_code != 'NoError' or status == 'Faulted'
            elif connector_id != server.connector:
                server.other_connectors = True
            else:
                server.status = 'Faulted' if error_code != 'NoError' else status
                if status == 'Preparing' and server.had_session is None:
                    server.had_session = False
                if status == 'Available' and error_code == 'NoError':
                    # Unplugged: any remembered transaction is over, the next vehicle may switch again.
                    server.forget_transaction()
                    server.release_phases()
                    server.had_session = server.prepare_tried = False
                elif server.rebooted and status == 'Preparing':
                    server.forget_transaction()
                if server.rebooted and status in ('Available', 'Preparing') + ACTIVE:
                    server.rebooted = False
            server.changed.notify_all()
        return call_result.StatusNotification()

    @on(Action.start_transaction)
    async def start_transaction(self, connector_id, id_tag, meter_start, timestamp, **kwargs):
        server = self.server
        transaction = secrets.randbelow(2**31 - 1) + 1
        with server.changed:
            server.seen()
            if connector_id == server.connector:
                # Remote or local start (RFID, free charging); the charging profile decides the current.
                server.transaction, server.start_at = transaction, None
                server.transaction_tag, server.had_session = id_tag, True
                server.rebooted = False
                server.changed.notify_all()
            accepted = server.tag_allowed(id_tag)
        return call_result.StartTransaction(transaction_id=transaction,
                                            id_tag_info={'status':'Accepted' if accepted else 'Invalid'})

    @on(Action.stop_transaction)
    async def stop_transaction(self, transaction_id, meter_stop, timestamp, **kwargs):
        server = self.server
        with server.changed:
            server.seen()
            if server.transaction == transaction_id:
                if server.prepared:
                    server.had_session = False  # Ended before any current flowed.
                server.forget_transaction()
            server.finished_transactions.append(transaction_id)
            server.changed.notify_all()
        return call_result.StopTransaction()

    @on(Action.meter_values)
    async def meter_values(self, connector_id, meter_value, **kwargs):
        server = self.server
        with server.changed:
            server.seen()
            if connector_id == server.connector:
                server.meter_values(meter_value, kwargs.get('transaction_id'))
                server.changed.notify_all()
        return call_result.MeterValues()

    @on(Action.data_transfer)
    async def data_transfer(self, vendor_id, **kwargs):
        return call_result.DataTransfer(status='UnknownVendorId')


def phase_legs(values, measurand, units):
    """Valid readings per phase; empty if a phase is reported twice."""
    legs = {}
    for item in values:
        if item.get('measurand') != measurand or item.get('format', 'Raw') != 'Raw':
            continue
        value, scale, phase = number(item.get('value')), units.get(item.get('unit', next(iter(units)))), item.get('phase')
        if value is None or value < 0 or scale is None or phase not in ('L1','L2','L3','L1-N','L2-N','L3-N'):
            continue
        if phase[:2] in legs:
            return {}
        legs[phase[:2]] = value * scale
    return legs


def power_watts(values, phases):
    """Prefer a total; sum only a complete, simultaneous set of phase readings."""
    totals, legs, duplicate = [], {}, False
    for item in values:
        if item.get('measurand') != 'Power.Active.Import' or item.get('format', 'Raw') != 'Raw':
            continue
        value, unit = number(item.get('value')), item.get('unit', 'W')
        if value is None or not 0 <= value <= 1000000 or unit not in ('W', 'kW'):
            continue
        value *= 1000 if unit == 'kW' else 1
        phase = item.get('phase')
        if not phase:
            totals.append(value)
        elif phase in ('L1','L2','L3','L1-N','L2-N','L3-N'):
            phase = phase[:2]
            if phase in legs:
                duplicate = True
            legs[phase] = value
    if len(totals) == 1:
        return totals[0]
    expected = {'L1'} if phases == 1 else {'L1','L2','L3'}
    return sum(legs.values()) if not totals and not duplicate and legs.keys() == expected else None


class Server:
    """One configured charge point/connector per listener, started only at runtime."""
    def __init__(self, settings):
        self.settings = settings
        self.connector = int(settings['connector'])
        self.phases = int(settings['phases'])
        self.switching = settings.get('phase_switching') is True
        # Phases in the last accepted profile (None before the first), in the next positive
        # one, and the ones to calculate with. They differ while a switch is open or failed.
        self.sent = None
        self.target = self.used = self.phases
        # Whether the relay is known to follow ``sent``. If not, it may only be asked while idle.
        self.settled = False
        self.doubts = 0  # counts reboots and reconnects, also during a command
        self.measured = None
        self.phases_pending = self.phases_unconfirmed = False
        self.phases_supported = None
        self.pending_since = self.no_power_since = None
        self.matches = self.contradictions = 0
        self.legs_complete = False
        self.maximum = settings['max_current']
        self.changed = Condition()
        self.ready = Event()
        self.thread = self.loop = self.stop = self.session = None
        self.error = self.connection_error = None
        self.status = 'unknown'
        # Freshness uses the local receipt time: charger clocks may be wrong or lag.
        self.watts = self.watts_at = self.watts_time = self.offered = self.limit = self.transaction = None
        # When a remote start was sent that has no transaction yet; the handlers end the wait,
        # so a session that began and ended between two cycles is no failed start.
        self.start_at = None
        # A session opened ahead at 0 A; no current was released in it yet.
        self.prepared = False
        self.prepare_tried = False  # since the vehicle was plugged in
        self.had_session = None  # likewise; unknown for a vehicle found at the start
        self.unanswered = False  # the last command got no answer, and no message arrived since
        tags = {tag.strip().casefold() for tag in settings.get('allowed_tags', '').split(',') if tag.strip()}
        self.allowed_tags = tags | {settings['id_tag'].casefold()} if tags else None
        self.transaction_tag = None  # the tag that started the running transaction, if known
        self.other_connectors = False
        self.last_seen = self.seen_at = None
        # Newest charger time so far and the receipt of it.
        self.charger_stamp = self.stamp_at = None
        self.failed_at = None
        self.finished_transactions = deque(maxlen=128)
        self.password = None
        self.closed = False
        self.connecting = self.station_fault = self.rebooted = False
        self.stack_level = 1
        self.rate_unit = 'A'
        self.remote_trigger = True
        self.smart_charging = None
        self.charger_info = {}
        self.setup_state = 'pending'
        self.setup_task = None
        self.last_trigger = -1000.
        #: Called with (setting, value) for each command the charger confirmed or may have received.
        self.on_write = None

    # --- state helpers; callers hold self.changed ---
    def seen(self):
        self.last_seen, self.seen_at = monotonic(), utc_now()
        self.unanswered = False

    def forget_transaction(self):
        self.transaction = self.start_at = self.transaction_tag = None
        self.prepared = False
        # Without a transaction nothing is drawn; a known zero is a valid measurement.
        self.watts, self.watts_at, self.watts_time = 0., monotonic(), utc_now()

    def tag_allowed(self, tag):
        """Without a list, access control stays with the charger. Tags ignore case (OCPP 1.6)."""
        return self.allowed_tags is None or tag.casefold() in self.allowed_tags

    def foreign_tag(self, tag):
        """Only the tag that started a transaction may end it. ``Authorize`` names no connector,
        so with several of them the tag may belong to another vehicle."""
        return (self.transaction is not None and self.transaction_tag is not None
                and not self.other_connectors and tag.casefold() != self.transaction_tag.casefold())

    def can_switch(self):
        return self.switching and self.phases_supported is not False

    def used_phases(self):
        """The phases to calculate with."""
        return self.used if self.can_switch() else self.phases

    def kept_phases(self):
        """The phases of a profile that must not move the relay."""
        if not self.can_switch():
            return self.phases
        return self.sent if self.settled and self.sent else self.measured or self.sent or self.phases

    def on_one_phase(self):
        """Whether one phase may be in use, also while control already calculates with three.

        Otherwise the power would stay unknown, and without it the relay is never moved back.
        """
        return self.used_phases() == 1 or self.can_switch() and self.sent == 1

    def phase_problem(self):
        if self.switching and self.phases_supported is False:
            return 'unsupported'
        return 'unconfirmed' if self.phases_unconfirmed else None

    def expect_phases(self):
        """An accepted profile is no proof; measurements per phase have to show the requested phases."""
        self.phases_pending, self.measured = True, None
        self.pending_since = self.no_power_since = None
        self.matches = self.contradictions = 0

    def doubt_phases(self, rebooted=False):
        """After a reboot or reconnect the relay may be back on three phases."""
        self.doubts += 1
        if self.can_switch() and 1 in (self.sent, self.target):
            self.settled = False
            if rebooted:
                self.sent = None
            if self.used == 1:
                self.expect_phases()

    def release_phases(self):
        """Unplugged: the next vehicle starts with all phases; the last one says nothing about it.

        ``sent`` stays, so the relay only moves once a charge on other phases is requested.
        """
        self.expect_phases()
        self.phases_pending = self.phases_unconfirmed = False
        self.target = self.used = self.phases

    def reject_phases(self, used=None, target=None):
        """No further switch until the vehicle is unplugged.

        Only a measured single phase is calculated as one; anything else could draw three
        times the calculated power.
        """
        self.used = used or (1 if self.measured == 1 else self.phases)
        self.target = target or self.target
        self.phases_pending, self.phases_unconfirmed = False, True
        self.pending_since = self.no_power_since = None
        self.matches = self.contradictions = 0

    def watch_phases(self):
        """A charger that ignored the switch may offer too little for any charge (limits in watts)."""
        waiting = (self.can_switch() and self.limit
                   # One phase in use, three requested: the same watts are too little for three.
                   and (self.phases_pending or self.rate_unit == 'W' and self.used < self.target)
                   and self.transaction is not None
                   and self.watts is not None and self.watts < LEG_ACTIVE_W
                   # With limits in amperes the vehicle itself is the cause.
                   and (self.status != 'SuspendedEV' or self.rate_unit == 'W'))
        if not waiting:
            self.no_power_since = None
        elif self.no_power_since is None:
            self.no_power_since = monotonic()
        elif monotonic() - self.no_power_since >= PHASE_NO_POWER_S:
            self.reject_phases(self.phases, self.phases)

    def check_phases(self, values, watts):
        if not self.can_switch():
            return
        measured, readings = None, False
        for measurand, units, active in (('Power.Active.Import', {'W':1, 'kW':1000}, LEG_ACTIVE_W),
                                         (LEG_CURRENT, {'A':1}, LEG_ACTIVE_A)):
            legs = phase_legs(values, measurand, units)
            if len(legs) == 3:
                self.legs_complete = True
            elif not legs or not self.legs_complete:
                continue  # A single phase may be all this charger ever reports.
            readings = True
            count = sum(value >= active for value in legs.values())
            # A vehicle on two phases needs the three-phase connection.
            measured = None if count == 0 else 1 if count == 1 else 3
            break
        if self.limit == 0:
            return  # A late reading after a pause proves nothing.
        if measured is None and (readings or watts is not None and watts < LEG_ACTIVE_W):
            self.pending_since = None  # Nothing flows: only charging time counts.
            return
        if measured is not None:
            self.measured = measured
            if measured == self.used:
                self.matches, self.contradictions = self.matches + 1, 0
                if self.matches >= PHASE_SAMPLES:
                    self.phases_pending = False
                return
            self.matches = 0
            if measured == 3:
                # More power than calculated, also long after a confirmed switch.
                self.contradictions += 1
                if self.contradictions >= PHASE_SAMPLES:
                    self.reject_phases(3, self.phases)
                    return
        if self.phases_pending:
            # A vehicle may start one phase after the other, and power and currents
            # may arrive in separate messages.
            if self.pending_since is None:
                self.pending_since = monotonic()
            elif monotonic() - self.pending_since >= PHASE_CONFIRM_S:
                self.reject_phases(self.measured or self.phases, self.phases)

    def online(self):
        return self.session is not None and self.last_seen is not None and monotonic() - self.last_seen <= SEEN_S

    def fresh(self):
        return self.watts_at is not None and 0 <= monotonic() - self.watts_at < STALE_S

    def power(self):
        """Fresh charging power; an idle connector without transaction draws nothing."""
        if not self.online():
            return None, None
        if self.fresh():
            return self.watts, self.watts_time
        if self.transaction is None and self.status in ('Available', 'Preparing', 'Finishing'):
            return 0., self.seen_at
        if self.limit == 0 and (self.status in ('SuspendedEV', 'SuspendedEVSE') and self.watts_at is None
                                or self.status in ('Preparing', 'SuspendedEV', 'SuspendedEVSE') and self.prepared):
            # Paused by the own 0 A, and the charger reports that nothing flows. Some send no
            # readings then: not in a session opened ahead, nor after a reconnect or restart.
            return 0., self.seen_at
        return None, None

    def meter_values(self, blocks, transaction):
        dated = []
        for block in blocks:
            stamp = instant(block.get('timestamp'))
            dated.append((stamp or utc_now(), block))
        if self.stamp_at is not None and monotonic() - self.stamp_at >= REBASE_S:
            # A single late block does not last this long; the charger clock was set back.
            self.charger_stamp = None
        for stamp, block in sorted(dated, key=lambda item: item[0]):
            # Order by the charger's own clock, but never judge freshness by it.
            if self.charger_stamp is not None and stamp < self.charger_stamp:
                continue
            self.charger_stamp, self.stamp_at = stamp, monotonic()
            values = [value for value in block.get('sampled_value', [])
                      if value.get('context') not in BOUNDARY_CONTEXTS]
            watts = power_watts(values, self.phases)
            if watts is None and self.legs_complete and self.on_one_phase():
                # Some chargers leave out the phases that are switched off.
                watts = power_watts(values, 1)
            self.check_phases(values, watts)
            if watts is not None:
                self.watts, self.watts_at, self.watts_time = watts, monotonic(), utc_now()
            for value in values:
                if (value.get('measurand') == 'Current.Offered' and not value.get('phase')
                        and value.get('unit', 'A') == 'A' and value.get('format', 'Raw') == 'Raw'):
                    amps = number(value.get('value'))
                    if amps is not None and 0 <= amps <= max(self.maximum, 80):
                        self.offered = amps
        if (self.transaction is None and type(transaction) is int and transaction > 0
                and transaction not in self.finished_transactions and self.status in ACTIVE):
            # Restore an ongoing session after a server restart/reconnect.
            self.transaction, self.start_at = transaction, None
            self.transaction_tag, self.had_session = None, True  # The tag is unknown.

    def healthy_for_charging(self):
        watts, _ = self.power()
        return (self.online() and not self.station_fault and watts is not None
                and self.status in ('Preparing', 'Finishing') + ACTIVE)

    # --- listener lifecycle ---
    def start(self, password):
        if self.closed:
            raise OCPPError('OCPP listener is closed')
        if (self.error is not None and self.thread is not None and not self.thread.is_alive()
                and monotonic() - self.failed_at >= START_RETRY_S):
            # The port may be free or the address available by now.
            self.thread = self.error = None
            self.ready.clear()
        if self.thread is None:
            self.password = password
            self.thread = Thread(target=self._run, name='EOS OCPP listener', daemon=True)
            self.thread.start()
        if not self.ready.wait(10) or self.error:
            raise OCPPError('OCPP listener could not start', reason='ocpp_listener_failed') from self.error

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception as error:
            self.error, self.failed_at = error, monotonic()
            self.ready.set()

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.stop = asyncio.Event()
        app = web.Application(client_max_size=65536)
        app.router.add_get('/{identity}', self._connect)
        runner = web.AppRunner(app, access_log=None, logger=WIRE_LOG)
        await runner.setup()
        watchdog = None
        try:
            context = None
            if self.settings['tls_cert']:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                # Never allow OpenSSL to prompt on HA's stdin for an encrypted key.
                context.load_cert_chain(self.settings['tls_cert'], self.settings['tls_key'], password=lambda:'')
            site = web.TCPSite(runner, self.settings['bind_address'], int(self.settings['port']), ssl_context=context)
            await site.start()
            watchdog = asyncio.create_task(self._watchdog())
            self.ready.set()
            await self.stop.wait()
        finally:
            for task in (watchdog, self.setup_task):
                if task is not None and not task.done():
                    task.cancel()
            if self.session:
                await self.session._connection.websocket.close()
            await runner.cleanup()

    async def _connect(self, request):
        expected = base64.b64encode((self.settings['charge_point_id']+':'+self.password).encode()).decode()
        if (request.match_info['identity'] != self.settings['charge_point_id'] or
                not hmac.compare_digest(request.headers.get('Authorization', '').encode(), ('Basic '+expected).encode())):
            self.connection_error = 'authentication_failed'
            return web.Response(status=401, headers={'WWW-Authenticate':'Basic realm="OCPP"'})
        if 'ocpp1.6' not in request.headers.get('Sec-WebSocket-Protocol', '').replace(' ', '').split(','):
            self.connection_error = 'protocol_unsupported'
            return web.Response(status=400)
        if self.session is not None or self.connecting:
            self.connection_error = 'duplicate_connection'
            return web.Response(status=409)
        websocket = web.WebSocketResponse(protocols=('ocpp1.6',), heartbeat=30, max_msg_size=65536)
        self.connecting = True
        try:
            await websocket.prepare(request)
        except Exception:
            self.connecting = False
            raise
        session = Session(self, websocket)
        with self.changed:
            self.session = session
            self.connecting = False
            self.connection_error = None
            self.seen()
            self.status = 'unknown'
            self.watts = self.watts_at = self.offered = self.limit = None
            self.charger_stamp = self.stamp_at = None
            self.setup_state = 'pending'
            self.doubt_phases()
        # Without a spontaneous BootNotification, configure the reconnected charger anyway.
        self.schedule_setup(delay=BOOT_WAIT_S)
        try:
            await session.start()
        except Exception:
            self.connection_error = 'connection_lost' if websocket.closed else 'protocol_error'
        finally:
            if self.setup_task is not None and not self.setup_task.done():
                self.setup_task.cancel()
            with self.changed:
                self.session = None
                self.status = 'unavailable'
                self.watts = self.watts_at = self.offered = self.limit = None
                # A session opened ahead stays at 0 A (``prepared``); an open start is lost.
                self.start_at, self.prepare_tried = None, False
                self.changed.notify_all()
            await websocket.close()
        return websocket

    # --- automatic setup and freshness, all on the listener loop ---
    def schedule_setup(self, delay=0):
        if self.setup_task is not None and not self.setup_task.done():
            if delay:
                return  # A running or scheduled setup already covers this connection.
            self.setup_task.cancel()
        self.setup_task = asyncio.get_running_loop().create_task(self._setup(delay))

    async def _call(self, message):
        session = self.session
        if session is None:
            raise ConnectionError('OCPP charge point is not connected')
        return await session.call(message, suppress=False)

    async def _setup(self, delay):
        if delay:
            await asyncio.sleep(delay)
        try:
            result = await self._call(call.GetConfiguration(
                key=[*CONFIGURATION_KEYS, *((PHASE_SWITCH_KEY,) if self.switching else ())]))
            options = {item.get('key'): item.get('value') for item in result.configuration_key or ()
                       if isinstance(item, dict) and isinstance(item.get('key'), str)}
        except asyncio.CancelledError:
            raise
        except Exception:
            options = None
        configured = []
        if options is not None:
            level = number(options.get('ChargeProfileMaxStackLevel'))
            if level is not None and 0 <= level <= 1000 and level == int(level):
                self.stack_level = int(level)
            units = options.get('ChargingScheduleAllowedChargingRateUnit')
            if units and not (listed(units, 'Current') or listed(units, 'A')) and (listed(units, 'Power') or listed(units, 'W')):
                self.rate_unit = 'W'
            profiles = options.get('SupportedFeatureProfiles')
            if profiles and listed(profiles, 'Core'):
                self.remote_trigger = listed(profiles, 'RemoteTrigger')
                self.smart_charging = listed(profiles, 'SmartCharging')
            self.other_connectors |= (number(options.get('NumberOfConnectors')) or 1) > 1
            supported = str(options.get(PHASE_SWITCH_KEY) or '').strip().lower()
            if supported in ('true', 'false'):
                # Chargers without this optional setting rely on the choice of the user.
                self.phases_supported = supported == 'true'
            if self.settings['configure_meter_values']:
                configured = await self._configure(options)
        self.setup_state = 'configured' if options is not None else 'configuration_unavailable'
        if self.smart_charging is False:
            _LOGGER.warning('OCPP charge point does not report the SmartCharging profile; current limits may be ignored')
        _LOGGER.info('OCPP charge point setup: %s, stack level %s, rate unit %s, remote trigger %s, configured %s',
                     self.setup_state, self.stack_level, self.rate_unit, self.remote_trigger, ', '.join(configured) or 'nothing')
        await self._trigger('StatusNotification')
        await self._trigger('MeterValues')

    async def _configure(self, options):
        changed = []
        current = options.get('MeterValuesSampledData')
        if current is None or not listed(current, 'Power.Active.Import'):
            wanted = (MEASURANDS, 'Power.Active.Import')
            if self.switching:
                wanted = (f'{MEASURANDS},{LEG_CURRENT}', *wanted)
        elif self.switching and not listed(current, LEG_CURRENT):
            wanted = (f"{current.strip().rstrip(',')},{LEG_CURRENT}",)
        else:
            wanted = ()
        for value in wanted:
            if await self._change('MeterValuesSampledData', value):
                changed.append('MeterValuesSampledData')
                break
        interval = number(options.get('MeterValueSampleInterval'))
        if interval is None or not 0 < interval <= TRIGGER_S:
            if await self._change('MeterValueSampleInterval', str(SAMPLE_INTERVAL_S)):
                changed.append('MeterValueSampleInterval')
        return changed

    async def _change(self, key, value):
        connected = self.session is not None
        try:
            result = await self._call(call.ChangeConfiguration(key=key, value=value))
        except asyncio.CancelledError:
            raise
        except ProtocolError:
            return False
        except Exception:
            if connected:  # The answer is missing; the charger may have applied the setting.
                report_write(self.on_write, 'meter_config', key)
            return False
        accepted = result.status in ('Accepted', 'RebootRequired')
        if accepted:
            report_write(self.on_write, 'meter_config', key)
        return accepted

    async def _trigger(self, message):
        if not self.remote_trigger or self.session is None:
            return
        self.last_trigger = monotonic()
        try:
            await self._call(call.TriggerMessage(requested_message=message, connector_id=self.connector))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _watchdog(self):
        while True:
            await asyncio.sleep(2)
            with self.changed:
                due = (self.online() and self.remote_trigger and self.setup_state != 'pending'
                       and (self.watts_at is None or monotonic() - self.watts_at > TRIGGER_S)
                       and monotonic() - self.last_trigger > TRIGGER_S)
            if due:
                await self._trigger('MeterValues')

    # --- commands from the serialized backend ---
    def profile(self, amps, phases=None):
        """A connector default profile; it falls back to 0 A unless renewed in time."""
        start = utc_now() - timedelta(seconds=CLOCK_SLACK_S)
        phases = phases or self.kept_phases()
        if self.rate_unit == 'W':
            # Calculated with the phases in use, but never above the permitted current of the requested ones.
            limit = lambda value: float(round(min(value * self.used_phases(), self.maximum * phases) * 230))
        else:
            limit = float
        periods = [{'startPeriod':0, 'limit':limit(amps), 'numberPhases':phases}]
        if amps > 0:
            periods.append({'startPeriod':CLOCK_SLACK_S + PROFILE_FALLBACK_S, 'limit':0., 'numberPhases':phases})
        return call.SetChargingProfile(connector_id=self.connector, cs_charging_profiles={
            'chargingProfileId':1, 'stackLevel':self.stack_level, 'chargingProfilePurpose':'TxDefaultProfile',
            'chargingProfileKind':'Absolute', 'chargingSchedule':{
                'startSchedule':start.isoformat(), 'chargingRateUnit':self.rate_unit,
                'chargingSchedulePeriod':periods}})

    def _report_command(self, message):
        """Tell the write monitor which command went to the charger; never the RFID tag."""
        if isinstance(message, call.RemoteStartTransaction):
            report_write(self.on_write, 'remote_start', True)
        elif isinstance(message, call.SetChargingProfile):
            schedule = message.cs_charging_profiles['chargingSchedule']
            limit = schedule['chargingSchedulePeriod'][0]['limit']
            report_write(self.on_write, 'charging_profile', f"{limit:g} {schedule['chargingRateUnit']}")

    def request(self, message):
        sent = []

        async def send():
            if self.session is None:
                raise OCPPError('OCPP charge point is not connected', reason='ocpp_not_connected')
            positive = isinstance(message, call.RemoteStartTransaction) or (
                isinstance(message, call.SetChargingProfile) and any(
                    period['limit'] > 0 for period in message.cs_charging_profiles['chargingSchedule']['chargingSchedulePeriod']))
            with self.changed:
                unsafe = positive and not self.healthy_for_charging()
            if unsafe:
                raise OCPPError('OCPP command requires healthy status and fresh measurements', reason='ocpp_unsafe_state')
            sent.append(True)
            with self.changed:
                self.unanswered = False
            result = await self.session.call(message, suppress=False)
            if getattr(result, 'status', None) != 'Accepted':
                raise OCPPError('OCPP command was rejected', reason='ocpp_command_rejected')
            return result
        if self.loop is None or not self.loop.is_running():
            raise OCPPError('OCPP listener is unavailable')
        pending = asyncio.run_coroutine_threadsafe(send(), self.loop)
        try:
            result = pending.result(timeout=COMMAND_TIMEOUT_S)
        except OCPPError:
            pending.cancel()
            raise
        except TimeoutError:
            pending.cancel()
            if sent:
                report_write(self._report_command, message)
                with self.changed:
                    self.unanswered = True
            raise OCPPError('OCPP command timed out', reason='ocpp_command_timeout') from None
        except ProtocolError:
            pending.cancel()
            raise OCPPError('OCPP command was rejected', reason='ocpp_command_rejected') from None
        except Exception:
            pending.cancel()
            if sent:
                report_write(self._report_command, message)
            raise OCPPError('OCPP command was not confirmed') from None
        report_write(self._report_command, message)
        return result

    def close(self):
        self.closed = True
        if self.loop and self.loop.is_running() and self.stop:
            self.loop.call_soon_threadsafe(self.stop.set)
        if self.thread:
            self.thread.join(timeout=12)
            if self.thread.is_alive():
                raise OCPPError('OCPP listener did not stop')
        self.password = None
