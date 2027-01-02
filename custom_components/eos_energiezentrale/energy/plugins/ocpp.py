"""Direct OCPP 1.6J central system, independent of HA charger entities.

Charging is paused and resumed with a connector default charging profile (0 A or
the target current); a running transaction stays open, so vehicles keep their
charging session. A transaction is only started remotely while a connected
vehicle waits for authorization.
"""
import ipaddress
import logging
import os
import re
from datetime import timedelta
from time import monotonic

from ..sdk import (
    HardwareAPIError, PluginField, PluginInfo, PluginParameterError, WallboxDriver, WallboxFeatures, WallboxReading,
    parameters, plugin_operation, report_plugin_read,
)

_LOGGER = logging.getLogger(__name__)
PROFILE_RENEW_S = 30  # renew a running limit long before its fallback to 0 A
START_CONFIRM_S = 30    # a charger may handle a remote start only in its own control cycle
PHASE_IDLE_W = 200      # above the standby of a wallbox, far below any charge (6 A are 1380 W)
PHASE_SETTLE_S = 5      # the idle measurement must be this much newer than the pause
PHASE_IDLE_WAIT_S = 120 # wait this long for a vehicle to stop
UNCONFIRMED_A = 6       # single-phase charging may still run on three phases until measured


class OCPPWallbox(WallboxDriver):
    info = PluginInfo('ocpp', 'OCPP 1.6J – direct connection', 'wallbox')
    features = WallboxFeatures(phase_switching=False, optional_connection=True)
    configuration = (
        PluginField('bind_address', 'Local HA IP address for the OCPP server', 'text', default='127.0.0.1'),
        PluginField('port', 'OCPP WebSocket port (one port per charge point)', 'number', default=9000),
        PluginField('charge_point_id', 'Charge point identity (URL and Basic Auth username)', 'text', default='wallbox'),
        PluginField('password', 'OCPP password (at least 16 characters; empty when editing: unchanged)', 'password', required=False, default=''),
        PluginField('password_env', 'Alternative: environment variable with OCPP password', 'text', required=False, default='EOS_OCPP_PASSWORD'),
        PluginField('connector', 'Connector ID', 'number', default=1),
        PluginField('phases', 'Connected phases', 'choice', default='3', choices=('1','3')),
        PluginField('phase_switching', 'Wallbox can switch between one and three phases', 'boolean', default=False),
        PluginField('max_current', 'Maximum permitted current per phase (A)', 'number', default=16),
        PluginField('id_tag', 'Authorization tag for remote charging', 'text', default='EOS'),
        PluginField('allowed_tags', 'Permitted tags, separated by commas (empty: any)', 'text', required=False, default=''),
        PluginField('configure_meter_values', 'Configure meter values in the charger automatically', 'boolean', default=True),
        PluginField('tls_cert', 'Optional TLS certificate file', 'text', required=False, default=''),
        PluginField('tls_key', 'Optional TLS private key file', 'text', required=False, default=''),
    )

    def __init__(self, ha, params):
        self.settings = values = parameters(self.configuration, params)
        # First: its field is always visible, those checked below may be in a folded section.
        if values['password'] and not 16 <= len(values['password']) <= 200:
            raise PluginParameterError('OCPP password must contain 16 to 200 characters', 'password')
        try:
            address = ipaddress.ip_address(values['bind_address'])
            if address.version != 4:
                raise ValueError('IPv4 required')
        except ValueError:
            raise PluginParameterError('OCPP requires a local IPv4 bind address', 'bind_address') from None
        if values['phase_switching'] and values['phases'] != '3':
            raise PluginParameterError('Phase switching requires a three-phase connection', 'phase_switching')
        for field, minimum, maximum in (('port',1024,65535), ('connector',1,32), ('max_current',6,80)):
            if not minimum <= values[field] <= maximum or values[field] != int(values[field]):
                raise PluginParameterError('Invalid OCPP numeric setting', field)
        for field, pattern in (('charge_point_id',r'[A-Za-z0-9_-]{1,48}'),
                               ('password_env',r'[A-Za-z_][A-Za-z0-9_]*'), ('id_tag',r'[A-Za-z0-9_-]{1,20}')):
            if field == 'password_env' and not values[field]:
                continue
            if not re.fullmatch(pattern, values[field]):
                raise PluginParameterError('Invalid OCPP identifier', field)
        tags = [tag.strip() for tag in values['allowed_tags'].split(',') if tag.strip()]
        if any(len(tag) > 20 or not tag.isprintable() for tag in tags):
            raise PluginParameterError('Invalid OCPP identifier', 'allowed_tags')
        if bool(values['tls_cert']) != bool(values['tls_key']):
            raise PluginParameterError('Configure both OCPP TLS certificate and key', 'tls_cert')
        if not values['password'] and not values['password_env']:
            raise PluginParameterError('Configure an OCPP password or environment variable', 'password')
        self.ids = dict.fromkeys(('power','status','enable','current','phases'), '')
        # A listener cannot be shared by independently controlled vehicle plugins.
        self.device_key = f"ocpp:{address}:{int(values['port'])}"
        self.server = None
        self.profile_at = -1000.
        self.features = self._features(values['phase_switching'])
        self.phase_paused = None  # (monotonic, UTC) of the pause before the relay may move

    @staticmethod
    def _features(switching):
        return WallboxFeatures(phase_switching=switching, optional_connection=True)

    def _ensure_server(self):
        # Constructors/configuration validation must not bind ports or load schemas.
        from ._transport.ocpp_server import Server, OCPPError
        if self.server is None:
            self.server = Server(self.settings)
            self.server.on_write = self.written
        password = self.settings['password'] or os.environ.get(self.settings['password_env'] or '', '')
        if not 16 <= len(password) <= 200:
            raise OCPPError('OCPP password is unavailable', reason='credential_unavailable', fields=('password_env',))
        if self.server.thread is None:
            self.read_diagnostics = {'protocol':'ocpp1.6', 'failure':{'stage':'listener_start'}}
        self.server.start(password)
        return self.server

    def _read(self, states, now):
        server = self._ensure_server()
        with server.changed:
            connected = server.online()
            status = {'Available':'disconnected', 'Preparing':'connected', 'Charging':'charging',
                'SuspendedEV':'connected', 'SuspendedEVSE':'connected', 'Finishing':'connected',
                'Reserved':'disconnected', 'Unavailable':'unavailable', 'Faulted':'error'}.get(server.status, 'unknown')
            if not connected:
                status = 'unavailable'
            elif server.station_fault:
                status = 'error'
            watts, sample = server.power()
            # The confirmed own limit; after a reconnect the charger's offered current.
            amps = server.limit if server.limit is not None else server.offered
            if amps is None and server.transaction is None:
                amps = 0.
            elif amps is None and watts is not None:
                # A session found running without a limit of its own: the measured current, so
                # control takes it over without a pause.
                amps = min(server.maximum, watts / (230 * (server.measured or server.used_phases())))
            enabled = connected and server.transaction is not None and (amps or 0) > 0
            server.watch_phases()
            if server.status == 'Available':
                self.phase_paused = None  # The wait belonged to the unplugged vehicle.
            phases, self.phase_problem = server.used_phases(), server.phase_problem()
            switching = server.switching and self.phase_problem is None
            self.features = self._features(switching)
            self.read_diagnostics = {'protocol':'ocpp1.6', 'server_running':server.thread.is_alive() and server.error is None,
                'connected':connected, 'connector':server.connector, 'setup':server.setup_state,
                'stack_level':server.stack_level, 'rate_unit':server.rate_unit, 'remote_trigger':server.remote_trigger,
                'smart_charging':server.smart_charging, 'phase_switching':server.switching,
                'phase_switching_reported':server.phases_supported, 'phases_measured':server.measured,
                'phases_pending':server.phases_pending, **server.charger_info,
                'connection_status':server.connection_error or ('connected' if connected else 'waiting')}
            report_plugin_read(self, group='connection', status='unavailable' if server.connection_error else None,
                stage=server.connection_error, include_partial=False)
            if connected:
                # A rejected second client must not leave the healthy session in alarm.
                server.connection_error = None
            self.ocpp_status, self.ocpp_transaction = server.status, server.transaction
            self.ocpp_session = server.had_session
            return WallboxReading(watts, status, enabled, phases, amps, 1., server.maximum, sample,
                max_phases=server.phases if switching else phases, nominal_voltage=230.)

    def _limit(self, amps, phases=None):
        self._operation_context = {'stage':'set_charging_profile'}
        server = self.server
        with server.changed:
            requested = phases or server.kept_phases()
            # No current so far, but without a reading of it (see ``Server.power``).
            assumed = server.status in ('SuspendedEV', 'SuspendedEVSE') and not server.fresh() and server.power()[0] == 0
        try:
            server.request(server.profile(amps, requested))
        except HardwareAPIError as error:
            if (amps != 0 or phases is not None or requested == server.phases
                    or error.reason != 'ocpp_command_rejected'):
                raise
            # A charger that refuses one phase must still stop.
            requested = server.phases
            server.request(server.profile(amps, requested))
            with server.changed:
                server.reject_phases(requested, requested)
        with server.changed:
            server.limit = float(amps)
            if server.can_switch():
                server.sent = requested
            if amps == 0:
                server.pending_since = None  # Only charging time counts.
            else:
                server.prepared = False
                if assumed:
                    # Nothing flowed until now; the readings of the charge follow.
                    server.watts, server.watts_at, server.watts_time = 0., monotonic(), server.seen_at
        self.profile_at = monotonic()

    def _cautious(self, amps, state):
        """The least current while the charger may use more phases than calculated."""
        server = self.server
        with server.changed:
            phases = server.used_phases()
            unproven = server.can_switch() and server.phases_pending and phases == 1
            changed = server.can_switch() and phases > (state.phases or 1)
        return min(amps, UNCONFIRMED_A) if unproven or changed else amps

    def _idle(self, state):
        """Pause and wait for a newer measurement without power; True once the relay may move."""
        from ._transport.ocpp_server import utc_now
        server = self.server
        with server.changed:
            drawing = (server.transaction is not None and not server.prepared or server.status == 'Charging'
                       or state.watts is None or state.watts > PHASE_IDLE_W)
            paused = server.limit == 0
        if not drawing:
            return True
        if self.phase_paused is None or not paused:
            self._limit(0)
            self.phase_paused = (monotonic(), utc_now())
            return False
        return (state.watts is not None and state.watts <= PHASE_IDLE_W and state.sample is not None
                and state.sample >= self.phase_paused[1] + timedelta(seconds=PHASE_SETTLE_S))

    def _idle_expired(self):
        return self.phase_paused is not None and monotonic() - self.phase_paused[0] >= PHASE_IDLE_WAIT_S

    def _relay_ready(self, state):
        """Whether a current may be sent: a profile that could move the relay needs an idle vehicle first."""
        server = self.server
        with server.changed:
            if not server.can_switch() or server.settled and server.sent == server.target:
                return True
        idle = self._idle(state)
        if not idle and not self._idle_expired():
            return False
        with server.changed:
            if not idle:
                # A vehicle that ignores the pause is regulated all the same, without moving the relay.
                server.reject_phases(target=server.kept_phases())
            server.settled, server.sent = True, server.target
        return True

    @plugin_operation('charge')
    def _charge(self, amps, state):
        from ocpp.v16 import call
        from ._transport.ocpp_server import OCPPError
        server = self._ensure_server()
        if not self._relay_ready(state):
            return  # Paused; control repeats the charge once the vehicle is idle.
        self.phase_paused = None
        limited = self._cautious(amps, state)
        repeated, amps = limited < amps, limited
        with server.changed:
            transaction, waiting = server.transaction, server.status == 'Preparing'
            if server.limit is None:
                server.start_at = None  # Connected anew.
            overdue = server.start_at is not None and monotonic() - server.start_at >= START_CONFIRM_S
            unconfirmed = overdue and bool(server.limit)
            if overdue:
                server.start_at = None  # After a pause in between this is a new start.
            starting = server.start_at is not None
            idle = ((repeated if transaction is not None else starting or not waiting)
                    and server.limit == amps
                    and monotonic() - self.profile_at < PROFILE_RENEW_S)
        if unconfirmed:
            self._without_late_start()
            self._operation_context = {'stage':'remote_start_transaction'}
            raise OCPPError('OCPP transaction start was not confirmed', reason='ocpp_start_unconfirmed')
        if idle:
            return  # Without a vehicle session, or held at the least current, the profile is already in place.
        self._limit(amps)
        if transaction is not None or not waiting or starting:
            # A running transaction resumes with the new limit; a vehicle that has not yet
            # requested a session starts by itself once it does (the default profile applies).
            return
        with server.changed:
            # Before the command: the transaction may arrive ahead of the answer.
            server.start_at = monotonic()
        try:
            self._operation_context = {'stage':'remote_start_transaction'}
            server.request(call.RemoteStartTransaction(connector_id=server.connector, id_tag=self.settings['id_tag']))
        except Exception as error:
            error._plugin_failure_context = dict(self._operation_context)
            with server.changed:
                server.start_at = None
            self._without_late_start()
            raise
        # The transaction is checked in the following cycles: waiting here would block all control.

    def prepare(self, state):
        """Open the session of a waiting vehicle at 0 A, once per plugging in.

        Some chargers wait only for a short time (``ConnectionTimeOut``) and then refuse any start
        until the vehicle is plugged in again; a later charge only raises the limit.
        """
        from ocpp.v16 import call
        server = self.server
        if server is None:
            return
        with server.changed:
            if (server.status != 'Preparing' or server.transaction is not None or server.start_at is not None
                    or server.prepare_tried or not server.healthy_for_charging()):
                return
            server.prepare_tried = True
            paused = server.limit == 0
        try:
            if not paused:
                self._limit(0)
            with server.changed:
                server.prepared, server.start_at = True, monotonic()
            server.request(call.RemoteStartTransaction(connector_id=server.connector, id_tag=self.settings['id_tag']))
        except HardwareAPIError as error:
            # No failure of control: the charge itself starts the session again and reports it.
            _LOGGER.info('OCPP charge point did not open the session ahead: %s', error.reason)
            with server.changed:
                server.start_at = None

    def stops_by_itself(self):
        # A charger that is out of reach gets no renewal: its profile falls back to 0 A.
        return self.server is None or not self.server.online() or self.server.unanswered

    def _without_late_start(self):
        """No late start may inherit a positive default profile."""
        try:
            self._limit(0)
        except Exception:  # The failed start is reported; the profile itself falls back to 0 A.
            _LOGGER.debug('OCPP profile was not reset after a failed start')

    def stop_holds(self):
        # Without its own confirmed 0 A profile (after a reconnect or reboot) a vehicle could start.
        return self.server is not None and self.server.limit == 0

    @plugin_operation('pause')
    def _pause(self, state):
        # Pausing keeps the transaction open; only the offered current becomes 0 A.
        self._ensure_server()
        self.phase_paused = None
        self._limit(0)

    @plugin_operation('phase')
    def _phase(self, phases, state):
        """Pause, wait for an idle measurement, then request the phases, still with 0 A.

        The next reading reports the requested phases, so control can start charging;
        the measurements per phase confirm them afterwards (``Server.check_phases``).
        """
        server = self._ensure_server()
        if state.phases == phases:
            return True
        if not self._idle(state):
            if self._idle_expired():
                self.phase_paused = None
                with server.changed:
                    server.reject_phases(target=server.kept_phases())
            return False
        with server.changed:
            doubts = server.doubts
        try:
            self._limit(0, phases)
        except HardwareAPIError as error:
            if error.reason != 'ocpp_command_rejected':
                raise
            # The charger refuses these phases: continue with the ones it accepted.
            with server.changed:
                server.reject_phases(target=server.kept_phases())
            return False
        with server.changed:
            # A reboot or reconnect during the command leaves the relay unknown.
            server.settled, server.target, server.used = server.doubts == doubts, phases, phases
            server.expect_phases()
        self.phase_paused = None
        return False

    @plugin_operation('keepalive')
    def _hold(self, amps, state):
        # Only renew while the reading is valid; stale data must not extend a limit.
        from ._transport.ocpp_server import utc_now
        if (not self.server or not state.enabled or state.watts is None or state.sample is None
                or not 0 <= (utc_now()-state.sample).total_seconds() < 120
                or state.status not in ('connected','charging')):
            return
        if not self._relay_ready(state):
            return
        if monotonic() - self.profile_at >= PROFILE_RENEW_S:
            self._limit(self._cautious(min(amps, self.server.maximum), state))

    def idle_reason(self):
        """Why a released, connected vehicle takes no power, from the last OCPP status."""
        status, transaction = getattr(self, 'ocpp_status', None), getattr(self, 'ocpp_transaction', None)
        if status == 'Preparing' and transaction is None:
            return 'access_control'
        if status == 'Finishing' and transaction is None and getattr(self, 'ocpp_session', None) is False:
            return 'replug_needed'
        return {'SuspendedEV':'vehicle_waiting', 'SuspendedEVSE':'charger_logic',
                'Finishing':'vehicle_complete', 'Faulted':'charger_error'}.get(status)

    def close(self):
        if self.server:
            self.server.close()
            self.server = None


PLUGINS = (OCPPWallbox,)
