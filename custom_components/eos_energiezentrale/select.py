"""One-time, recurring or disabled departure planning, and the programs of household appliances."""
from homeassistant.components.select import SelectEntity

from .energy.control.appliances import SELECTS, domain
from .entity import ApplianceEntity, EnergyEntity, add_entities, track_appliances


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    add_entities(async_add_entities, [ScheduleSelect(coordinator, "schedule")])
    track_appliances(coordinator, entry, async_add_entities, lambda row: [ApplianceProgram(coordinator, row, "program")],
                     wanted=lambda row: domain(row['entity']) in SELECTS)


class ScheduleSelect(EnergyEntity, SelectEntity):
    _attr_options = ["off", "once", "weekly"]

    @property
    def available(self):
        return super().available and (self.coordinator.data or {}).get('settings', {}).get('charge_plans') is None

    @property
    def current_option(self):
        return (self.coordinator.data or {}).get("settings", {}).get("schedule")

    async def async_select_option(self, option):
        await self.change_setting(option)


class ApplianceProgram(ApplianceEntity, SelectEntity):
    """The program of an appliance that starts through a selection, shown by its Home Assistant name."""

    @property
    def available(self):
        return super().available and domain(self.row['entity']) in SELECTS

    def _names(self):
        """{program: shown name}; empty while the appliance has no program selection."""
        row = self.row
        if row is None or domain(row['entity']) not in SELECTS:
            return {}
        return self.coordinator.appliances.program_choices(row['entity'], row['program'])

    @property
    def options(self):
        return list(self._names().values())

    @property
    def current_option(self):
        row = self.row
        return None if row is None else self._names().get(row['program'])

    async def async_select_option(self, option):
        program = next((program for program, name in self._names().items() if name == option), None)
        await self.change(program=program)
