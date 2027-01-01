"""Charging plan of the vehicles while the EOS configuration is kept (``eos_planning`` = ``keep``).

Two pages, shared by the first setup and the options: whether the Energiezentrale may send the
charging goal, and per vehicle what EOS lacks for that. EOS's own values are taken over and never
changed; missing ones are written only for a vehicle the user agreed to.
"""
import logging

import probatio as vol

from ..energy.control.drivers import WALLBOX_DRIVERS
from ..energy.eos.vehicle_values import CAPACITY, POWER, RATES, charge_steps, missing_values
from ..energy.sdk.failures import BackendError
from ..energy.sdk.planning import VEHICLE_GOALS_OPTION
from ..energy.vehicles.limits import optional_charger, plan_power
from ..bridge.first_setup import eos_client
from .plugin_forms import FoldedSchema
from .subentry_flows import choice, number, option_texts
from .translations import flow_language

_LOGGER = logging.getLogger(__name__)
ANSWERS = ('yes', 'no')


def charger(data):
    """(power [W], fixed) of the wallbox of a vehicle: what EOS should plan with when it has no value."""
    driver = WALLBOX_DRIVERS[data['wallbox_type']](None, dict(data.get('wallbox_parameters') or {}))
    if getattr(getattr(driver, 'features', None), 'fixed_current', False) is True:
        phases = 1 if data.get('max_phases', 3) == 1 else driver.phase_count
        return driver.amps * phases * 230, True
    if optional_charger(driver):
        # Its own limits apply, not the 11 kW of a wallbox without them (``Commissioning.hardware``).
        return data.get('max_current_a', 16) * data.get('max_phases', 3) * 230, False
    return plan_power(data), False


class VehicleValuesMixin:
    """Subclasses provide ``goal_options``, ``goal_vehicles`` and ``after_vehicle_values``."""

    # Whether the goal is sent, the vehicles still to ask about, what EOS has and what the user agreed to write.
    goals = False
    incomplete = ()
    eos_values = None
    agreed = None
    # Agreed values of a try that failed: they may be in EOS already, but not in its saved configuration.
    unsaved = None

    def goal_options(self):
        """Global options with the address of EOS."""
        raise NotImplementedError

    def goal_vehicles(self):
        """``[(name, data)]`` of the vehicles with a wallbox."""
        raise NotImplementedError

    async def after_vehicle_values(self):
        raise NotImplementedError

    def goal_client(self):
        return eos_client({**self.goal_options(), VEHICLE_GOALS_OPTION: True})

    async def async_step_vehicle_goals(self, user_input=None, errors=None):
        if user_input is not None and not errors:
            self.goals = user_input.get(VEHICLE_GOALS_OPTION) is True
            self.agreed, self.eos_values, self.incomplete = {}, {}, []
            if self.goals:
                self.agreed.update(self.unsaved or {})
            if not self.goals:
                return await self.after_vehicle_values()
            vehicles = self.goal_vehicles()

            def read():
                eos = self.goal_client()
                return {data['resource']: eos.vehicle_values(data['resource']) for _, data in vehicles}
            try:
                self.eos_values = await self.hass.async_add_executor_job(read)
            except (BackendError, OSError, ValueError) as error:
                _LOGGER.warning('EOS vehicle values could not be read: %s', getattr(error, 'reason', None) or type(error).__name__)
                errors = {'base': 'cannot_connect'}
            else:
                self.incomplete = [(name, data) for name, data in vehicles if missing_values(self.eos_values[data['resource']])]
                return await self.next_vehicle()
        return self.async_show_form(step_id='vehicle_goals', last_step=False, errors=errors or {}, data_schema=FoldedSchema({
            vol.Required(VEHICLE_GOALS_OPTION, default=self.goals): bool}))

    async def next_vehicle(self):
        return await (self.async_step_vehicle_values() if self.incomplete else self.after_vehicle_values())

    async def async_step_vehicle_values(self, user_input=None):
        """What EOS lacks for one vehicle, with the values of its wallbox, and whether to write them."""
        if not self.incomplete:
            return await self.async_step_vehicle_goals()
        name, data = self.incomplete[0]
        resource = data['resource']
        known = self.eos_values[resource]
        missing = missing_values(known)
        power, fixed = charger(data)
        errors = {}
        if user_input is not None:
            answer = user_input.get('write')
            if answer not in ANSWERS:
                errors['write'] = 'pick_choice'
            else:
                if answer == 'yes':
                    power = float(user_input['max_power_kw']) * 1000 if POWER in missing else known[POWER]
                    self.agreed[resource] = {
                        CAPACITY: round(float(user_input['capacity_kwh']) * 1000) if CAPACITY in missing else None,
                        POWER: power if POWER in missing else None,
                        RATES: [0., 1.] if fixed else charge_steps(power, data.get('max_current_a', 16), data.get('max_phases', 3))}
                else:
                    self.agreed.pop(resource, None)
                self.incomplete = self.incomplete[1:]
                return await self.next_vehicle()
        texts = await self.hass.async_add_executor_job(option_texts, flow_language(self), 'vehicle_values')
        fields, given = {}, user_input or {}
        if CAPACITY in missing:
            fields[vol.Required('capacity_kwh', default=given.get('capacity_kwh') or data['capacity_wh'] / 1000)] = number(1, 300, 0.1, 'kWh')
        if POWER in missing:
            fields[vol.Required('max_power_kw', default=given.get('max_power_kw') or round(power / 1000, 2))] = number(0.1, 50, 0.01, 'kW')
        fields[vol.Required('write')] = choice(list(ANSWERS), 'write_values')
        steps = texts['steps_fixed' if fixed else 'steps'].format(current=f"{data.get('max_current_a', 16):g}", phases=data.get('max_phases', 3))
        lines = [texts[key] + (f': {steps}' if key == RATES else '') for key in missing]
        return self.async_show_form(
            step_id='vehicle_values', last_step=False, errors=errors, data_schema=FoldedSchema(fields),
            description_placeholders={'name': name, 'resource': resource, 'missing': '\n'.join('- ' + line for line in lines)})

    def write_agreed(self):
        """Write what was agreed to (blocking, executor); raises when EOS does not take it."""
        # A vehicle may have been removed from the setup since the user agreed.
        present = {data['resource'] for _, data in self.goal_vehicles()}
        self.agreed = {resource: values for resource, values in (self.agreed or {}).items() if resource in present}
        if self.agreed:
            self.unsaved = dict(self.agreed)
            eos = self.goal_client()
            for resource, values in self.agreed.items():
                eos.complete_vehicle(resource, values)
                _LOGGER.info('Missing vehicle values added to EOS after confirmation: resource=%s', resource)
            self.unsaved = None
