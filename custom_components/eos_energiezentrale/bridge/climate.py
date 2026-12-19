"""Heat area: climate devices set from the EOS heat plan, and the presence sent to EOS.

The decisions live in ``energy/control/climate.py`` (no Home Assistant imports). This service
owns the glue: it reads and commands the devices through the adapter in the executor, keeps
the last good heat plan for a short EOS hiccup, tells the controller the presence to report,
and answers the panel's ``climate`` requests. Every step and every change runs under the
coordinator's work lock and the controller lock, so cycles, settings and the panel never
interleave.
"""
from datetime import datetime, timezone
import logging
from pathlib import Path
from time import monotonic

from ..energy.control.climate import MODES, ClimateControl
from ..energy.control.controller import Controller
from ..energy.eos.measurements import PRESENCE_KEY
from ..energy.sdk.failures import BackendError
from .adapter import HomeAssistantAdapter

CHANGE_SOURCES = ('panel', 'entity:user', 'entity:automation', 'entity:system')

_LOGGER = logging.getLogger(__name__)
# Panel operations; every request names exactly one of them.
OPERATIONS = ('load', 'mode', 'devices')


class ClimateService:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        # Created in the executor on first use: it reads the stored settings.
        self.climate = None
        # The last heat plan that was fetched, kept while EOS briefly fails to answer.
        self.rows, self.fetched = [], None
        self.view = None
        # The rated power EOS knows of the heat source, read when the panel loads (never in a control cycle).
        self.rated = None

    @property
    def app(self):
        return self.coordinator.app

    def available(self):
        """Only the real controller has a heat plan and a presence channel; a test double has neither."""
        return isinstance(self.app, Controller)

    def control(self):
        """The heat area controller (executor only: its settings come from a file)."""
        if self.climate is None:
            self.climate = ClimateControl(Path(self.app.config.directory), HomeAssistantAdapter(self.coordinator.hass))
        return self.climate

    # Control cycle -------------------------------------------------------------------------------
    def remember_plan(self, planning):
        """The current plan, or the last one fetched while EOS does not answer (its age is checked per device)."""
        app = self.app
        if not planning:
            self.rows, self.fetched = [], None
        elif app.thermal and app.thermal_at is not None:
            self.rows, self.fetched = list(app.thermal), app.thermal_at
        return self.rows, self.fetched

    def step(self, now, clock):
        """One cycle after the controller's own (executor, controller lock held); the view for the snapshot."""
        if not self.available() or self.coordinator.closing:
            return None
        try:
            control = self.control()
            planning = self.app.heat_planning_configured()
            rows, fetched = self.remember_plan(planning)
            view = control.step(now, clock, rows, fetched, planning)
            self.app.climate_occupied = control.occupied
            self.view = {**view, 'presence': self.presence(control)}
            self.coordinator.report_success('climate')
        except Exception as error:
            # A fault in the heat area must never stop battery and vehicle control.
            self.coordinator.report_failure('climate', error, 'climate_failed')
            self.app.climate_occupied = None
            devices = getattr(self.climate, 'devices', [])
            self.view = {'mode': getattr(self.climate, 'mode', 'off'), 'devices': [], 'planning': True, 'storage_error': False,
                         'occupied': None, 'configured': [device['entity'].split('.', 1)[1] for device in devices],
                         'failed': True, 'presence': {'state': 'unknown', 'key': PRESENCE_KEY}}
        return self.view

    def presence(self, control):
        """What happens to the presence of the occupancy sensors: sent to EOS, or why not."""
        if not control.occupancy_entities():
            state = 'none'
        elif control.occupied is None:
            state = 'unknown'
        else:
            diagnostics = self.app.eos_measurements.diagnostics()
            if PRESENCE_KEY in diagnostics['missing']:
                state = 'channel_missing'
            elif PRESENCE_KEY in diagnostics['keys']:
                state = 'sent'
            else:
                state = 'pending'
        # One deduplicated notice and log line per change; a configured channel resolves it.
        if state == 'channel_missing':
            self.coordinator.report_notice('climate_presence', 'climate_presence_channel_missing', {})
        else:
            self.coordinator.report_success('climate_presence')
        return {'state': state, 'key': PRESENCE_KEY}

    def rated_power(self):
        """Maximum electrical input of the EOS heat source in W, or None (executor only: it asks EOS)."""
        if not self.app.heat_planning_configured():
            return None
        try:
            return self.app.config.eos.heat_source_power()
        except Exception as error:
            # An optional default: the panel starts from the built-in rated power instead.
            _LOGGER.debug('EOS heat source power not readable: exception=%s', type(error).__name__)
            return None

    # Panel ---------------------------------------------------------------------------------------
    async def async_request(self, values, source='panel'):
        """``{'load': True}``, ``{'mode': 'off|shadow|on'}`` or ``{'devices': [...]}``; the settings and choices as answer."""
        coordinator = self.coordinator
        if coordinator.closing:
            raise ValueError('Integration is stopping')
        if source not in CHANGE_SOURCES:
            raise ValueError('Unknown change source')
        if not isinstance(values, dict) or len(values) != 1 or not values.keys() <= set(OPERATIONS):
            raise BackendError('Unknown heat area request', reason='unknown_fields')
        if not self.available():
            raise BackendError('Heat control is not available', reason='invalid_type')
        operation = next(iter(values))
        if operation == 'load' and values['load'] is not True:
            raise BackendError('Unknown heat area request', reason='invalid_type')
        if operation == 'mode' and values['mode'] not in MODES:
            raise BackendError('Invalid heat control mode', reason='invalid_mode', fields=('mode',))
        if operation == 'devices' and not isinstance(values['devices'], list):
            raise BackendError('Devices must be a list', reason='invalid_type', fields=('devices',))
        if operation == 'load':
            # Outside the locks: a slow EOS must not hold up the control cycle or other requests.
            self.rated = await coordinator.hass.async_add_executor_job(self.rated_power)
        async with coordinator.work_lock:
            if coordinator.closing:
                raise ValueError('Integration is stopping')

            def run():
                with self.app.lock:
                    control = self.control()
                    if operation == 'mode':
                        changed = control.set_mode(values['mode'])
                        if changed:
                            _LOGGER.info('Control changed: area=heat mode=%s source=%s', values['mode'], source)
                    elif operation == 'devices':
                        control.set_devices(values['devices'])
                    if operation != 'load':
                        # The answer and the next snapshot show the new settings at once, before the next cycle.
                        self.step(datetime.now(timezone.utc), monotonic())
                    states = HomeAssistantAdapter(coordinator.hass).states()
                    return control.load_view(states, self.app.config.options, self.rated)
            view = await coordinator.hass.async_add_executor_job(run)
        if operation != 'load' and coordinator.data:
            coordinator.async_set_updated_data({**coordinator.data, 'climate': self.view})
        return {**view, 'status': self.view}
