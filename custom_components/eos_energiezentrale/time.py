"""Times of day of household appliances: from when a run may start and when it has to be finished."""
from datetime import time

from homeassistant.components.time import TimeEntity

from .entity import ApplianceEntity, track_appliances


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    track_appliances(coordinator, entry, async_add_entities,
                     lambda row: [ApplianceTime(coordinator, row, key) for key in ('window_start', 'window_end')])


class ApplianceTime(ApplianceEntity, TimeEntity):
    """One bound of the allowed time of day; the other one follows where only one reading makes sense."""

    @property
    def native_value(self):
        row = self.row
        return None if row is None else time.fromisoformat(row[self.key])

    async def async_set_value(self, value):
        await self.change(**{self.key: value.strftime('%H:%M')})
