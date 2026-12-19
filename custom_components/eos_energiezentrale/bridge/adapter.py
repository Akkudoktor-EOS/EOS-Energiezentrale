"""Synchronous driver interface to HA's event loop, only used in an executor."""
from asyncio import run_coroutine_threadsafe
from datetime import datetime, timezone

from ..energy.sdk.states import ENTITY
from ..energy.sdk.values import number

# Longest wait of a driver for HA's event loop (state reads and blocking service calls).
CALL_TIMEOUT_S = 15


# Most entities one read may name (a heat area has a handful).
MAX_READ_ENTITIES = 64
# The only service calls of the heat area, with a check per field.
CLIMATE_COMMANDS = {
    ("climate", "set_temperature"): {"temperature": lambda value: isinstance(value, (int, float)) and type(value) is not bool and number(value) is not None},
    ("climate", "set_hvac_mode"): {"hvac_mode": lambda value: isinstance(value, str) and 0 < len(value) <= 40},
    ("climate", "set_fan_mode"): {"fan_mode": lambda value: isinstance(value, str) and 0 < len(value) <= 40},
}


class StateSnapshot(dict):
    """State batch with the time at which the HA loop finished reading it."""
    captured_at = None
    fronius_backup_modes = None


class HomeAssistantAdapter:
    def __init__(self, hass):
        self.hass = hass

    def _wait(self, coroutine):
        pending = run_coroutine_threadsafe(coroutine, self.hass.loop)
        try:
            return pending.result(timeout=CALL_TIMEOUT_S)
        except BaseException:
            # Also on a timeout: the call must not complete later, after control has moved on.
            pending.cancel()
            raise

    @staticmethod
    def _snapshot(state):
        # HA mutates last_reported for identical reports, but State.as_dict()
        # may still contain the time cached by an earlier consumer. Read the
        # public properties directly so idle power remains fresh when reported.
        return {"entity_id": state.entity_id, "state": state.state,
                "attributes": dict(state.attributes),
                "last_changed": state.last_changed.isoformat(),
                "last_updated": state.last_updated.isoformat(),
                "last_reported": state.last_reported.isoformat()}

    @classmethod
    def _identified(cls, state):
        """A snapshot with the context of the last change: it tells our own commands from a hand."""
        context = state.context
        return {**cls._snapshot(state), "context_id": context.id, "context_parent_id": context.parent_id,
                "context_user_id": context.user_id}

    async def _read(self, entities):
        result = {}
        for entity in entities:
            state = self.hass.states.get(entity)
            if state is not None:
                result[entity] = self._identified(state)
        return result

    async def _states(self, entity=None):
        if entity is not None:
            state = self.hass.states.get(entity)
            return self._snapshot(state) if state else {}
        result=StateSnapshot({state.entity_id:self._snapshot(state) for state in self.hass.states.async_all()})
        # Registry identity survives entity renaming and keeps distinct SolarNet
        # installations apart. Registry access stays on HA's loop, without I/O.
        from homeassistant.helpers import entity_registry as er
        registry = er.async_get(self.hass)
        entries = tuple(getattr(registry, 'entities', {}).values())
        backup = {}
        ambiguous = set()
        for entry in entries:
            if (entry.platform == 'fronius' and entry.domain == 'binary_sensor'
                    and entry.unique_id.endswith('-power_flow-backup_mode')):
                if entry.config_entry_id in backup:
                    ambiguous.add(entry.config_entry_id)
                backup[entry.config_entry_id] = entry.entity_id
        result.fronius_backup_modes = {entry.entity_id:backup[entry.config_entry_id]
            for entry in entries if entry.platform == 'fronius'
            and entry.config_entry_id in backup and entry.config_entry_id not in ambiguous}
        result.captured_at=datetime.now(timezone.utc)
        return result

    def states(self):
        return self._wait(self._states())

    def state(self, entity):
        return self._wait(self._states(entity))

    def set(self, entity, value):
        if not isinstance(entity, str) or not ENTITY.fullmatch(entity):
            raise ValueError("Invalid control entity")
        domain = entity.split(".", 1)[0]
        if domain in {"switch","input_boolean"} and type(value) is bool:
            service, extra = ("turn_on" if value else "turn_off"), {}
        elif domain in {"select","input_select"} and isinstance(value, str):
            service, extra = "select_option", {"option": value}
        elif domain in {"number","input_number"} and type(value) is not bool and number(value) is not None:
            service, extra = "set_value", {"value": value}
        else:
            raise ValueError("Unsupported driver command")
        self._wait(self.hass.services.async_call(domain, service,
                   {"entity_id": entity, **extra}, blocking=True))

    def read(self, entities):
        """The named entities with the context of their last change; a missing one is left out (executor only)."""
        if (not isinstance(entities, (list, tuple, set, frozenset)) or len(entities) > MAX_READ_ENTITIES
                or not all(isinstance(entity, str) and ENTITY.fullmatch(entity) for entity in entities)):
            raise ValueError("Invalid entity list")
        return self._wait(self._read(sorted(set(entities))))

    def call_service(self, domain, service, data):
        """One climate command in a context of its own; returns that context's id (executor only).

        Only the three commands of the heat area are accepted, with checked values, so a
        wrong value never becomes a service call.
        """
        entity = data.get("entity_id") if isinstance(data, dict) else None
        checks = CLIMATE_COMMANDS.get((domain, service))
        if (checks is None or not isinstance(entity, str) or not ENTITY.fullmatch(entity)
                or not entity.startswith("climate.") or set(data) != {"entity_id", *checks}
                or not all(check(data[key]) for key, check in checks.items())):
            raise ValueError("Unsupported climate command")
        from homeassistant.core import Context
        context = Context()
        self._wait(self.hass.services.async_call(domain, service, dict(data), blocking=True, context=context))
        return context.id

    def publish_soc(self, value, measured):
        # The coordinator-backed sensor owns its state and entity registry identity.
        pass
