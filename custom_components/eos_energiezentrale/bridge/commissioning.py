"""EOS commissioning from the panel: load, preview and apply the EOS configuration.

Only while control is off; applying it resets every EOS-derived state, so no plan of the
previous configuration is used afterwards.
"""
from datetime import datetime, timezone

from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.network import NoURLAvailableError, get_url

from ..const import DOMAIN
from ..energy.control.controller import Controller
from ..energy.control.devices import DeviceSite
from ..energy.control.settings import save
from ..energy.eos.measurements import MeasurementSync
from ..energy.eos.setup import EOSSetup, rejected
from ..energy.measurements.plugin_counters import site_meters
from .counter_meters import ISSUE, meter_entities, turn_on
from ..energy.vehicles.limits import current_steps, optional_charger, plan_power

ALLOWED_FIELDS = {'load': {'operation'}, 'preview': {'operation', 'draft'},
                  'apply': {'operation', 'token', 'confirm'}}


def own_url(hass):
    """The local address of this Home Assistant as a suggestion for EOS, empty when it is unknown."""
    try:
        return get_url(hass, allow_external=False, allow_cloud=False)
    except NoURLAvailableError:
        return ''


class Commissioning:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.setup = EOSSetup(coordinator.app.config.eos)

    def storage(self):
        """Capacity and power limits of the configured storage, or None without one.

        The capacity comes from the device list, also for a single storage; an unknown one stays
        None and is entered in the wizard. The power is the common limit: control multiplies the
        EOS factors with it, and the running synchronisation sends the same values.
        """
        app = self.coordinator.app
        options = app.config.options
        capacity = app.battery_group_capacity()
        site = getattr(app.config.battery, 'driver', app.config.battery)
        if isinstance(site, DeviceSite):
            if not site.batteries:
                # A device list without a storage: EOS gets no battery.
                return None
            capacity = site.site_summary['capacity_wh']
        if options.get('battery_type') == 'none' and not (capacity is not None and capacity > 0):
            return None
        return {'capacity_wh': capacity, 'charge_w': options['battery_charge_w'],
                'discharge_w': options['battery_discharge_w']}

    def hardware(self):
        """Batteries and the wallboxes' own vehicles as EOS device rows."""
        app = self.coordinator.app
        options = app.config.options
        rows = []
        storage = self.storage()
        if storage is not None:
            rows.append({'kind': 'batteries', 'resource': options['battery_resource'], 'name': 'battery',
                         **storage,
                         'min_soc': app.config.daily['battery_min_soc'],
                         'max_soc': app.config.daily['battery_max_soc']})
        for vehicle in self.coordinator.vehicle_controllers():
            # The wallbox's own vehicle, not a vehicle that is currently assigned to it.
            values = {**vehicle.config.options, **getattr(vehicle, 'home_car', {})}
            if values.get('wallbox_type') != 'none' and values.get('vehicle_resource'):
                row = {'kind': 'electric_vehicles', 'resource': values['vehicle_resource'],
                       'name': values.get('vehicle_name', values['vehicle_resource']),
                       'capacity_wh': values['capacity_wh'],
                       'charge_w': values.get('max_current_a', 16) * values.get('max_phases', 3) * 230}
                driver = getattr(vehicle.config, 'wallbox', None)
                if getattr(getattr(driver, 'features', None), 'fixed_current', False) is True:
                    # Only off or the charger's own power: EOS must not plan partial power.
                    phases = 1 if values.get('max_phases', 3) == 1 else driver.phase_count
                    row.update(charge_w=driver.amps * phases * 230, charge_rates=[0., 1.])
                elif not optional_charger(driver):
                    # Nothing sends this charger's limits to EOS later: the wizard releases the steps.
                    # The rates are relative to the power the control releases at a factor of 1.
                    row.update(charge_w=plan_power(values), initial_charge_rates=current_steps(values))
                rows.append(row)
        return rows

    def meters(self):
        """The energy counters of the site for EOS (``EOSSetup.meters``); in the event loop.

        Before the first setup ends the integration has no sensors of its own yet."""
        config, slices = self.coordinator.app.config, getattr(self.coordinator, 'energy_slices', None)
        return meter_entities(getattr(self.coordinator, 'hass', None), getattr(self.coordinator, 'entry', None),
                              site_meters(getattr(config.battery, 'driver', config.battery), config.options),
                              slices.totals() if slices is not None else (),
                              slices.edition if slices is not None else lambda name: 1,
                              (getattr(self.coordinator, 'data', None) or {}).get('device_counters'))

    def turn_on_meters(self):
        """Turn on the own energy sensors EOS now reads (event loop); it knows the current ones again."""
        turn_on(self.coordinator.hass, self.setup.bound)
        ir.async_delete_issue(self.coordinator.hass, DOMAIN, ISSUE)

    def reset(self):
        """Persist a plan barrier before a possibly successful external configuration write."""
        coordinator = self.coordinator
        now = datetime.now(timezone.utc)
        save(coordinator.app.config.directory / 'eos_setup.json', {'at': now.isoformat()})
        for app in {coordinator.app, *coordinator.vehicle_controllers()}:
            app.config.eos_configured_at = now
            app.plan = None
            app.resource_plans.clear()
            app.forecast = []
            app.eos_prices.clear()
            app.eos_measurements = MeasurementSync()
            app.battery_limits_confirmed = None
            app.vehicle_profile_confirmed = None
            app.goal_at = None
            app.goal_sync_revision += 1
        coordinator.eos_sync.reset_polling()

    async def async_run(self, values):
        coordinator = self.coordinator
        app = coordinator.app
        async with coordinator.work_lock:
            if coordinator.closing or not isinstance(app, Controller):
                rejected('setup_unsupported')
            operation = values.get('operation')
            if not isinstance(operation, str) or operation not in ALLOWED_FIELDS or values.keys() != ALLOWED_FIELDS[operation]:
                rejected('unknown_fields')
            location = {'latitude': coordinator.hass.config.latitude, 'longitude': coordinator.hass.config.longitude,
                        'timezone': app.config.options['timezone']}

            meters = self.meters() if operation == 'preview' else {}
            token = values['draft'].get('ha_token') if operation == 'preview' and isinstance(values['draft'], dict) else None
            if token and (not isinstance(token, str) or coordinator.hass.auth.async_validate_access_token(token) is None):
                # Checked here, where it was issued: EOS would only fail silently with a wrong one.
                rejected('invalid_type', 'ha_token')

            def run():
                with app.lock:
                    hardware = self.hardware()
                    if app.armed or app.owned:
                        rejected('setup_control_active')
                    if operation == 'load':
                        return self.setup.load(hardware, location)
                    if operation == 'preview':
                        return self.setup.preview(values['draft'], hardware, meters)
                    if values['confirm'] is not True:
                        rejected('invalid_type')
                    return self.setup.apply(values['token'], hardware, self.reset)

            try:
                result = await coordinator.hass.async_add_executor_job(run)
                if operation == 'apply':
                    self.turn_on_meters()
                access = result.get('homeassistant') if operation == 'load' else None
                if access and not access['url'] and not access['connected']:
                    result['draft']['ha_url'] = own_url(coordinator.hass)
                return result
            finally:
                if operation == 'apply':
                    await coordinator.publish_snapshot()
