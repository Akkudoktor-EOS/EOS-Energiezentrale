"""A synthetic Home Assistant for the heat area: climate entities that answer service calls like a brand device."""
from copy import deepcopy
from datetime import timedelta

from helpers.common import NOW

HVAC_MODES = ['off', 'heat', 'cool', 'auto']
FAN_MODES = ['Auto', 'Min', 'Medium', 'Max']


def climate(state='heat', temperature=21.0, fan_mode='Max', **attributes):
    return {'state': state, 'attributes': {
        'friendly_name': 'Living room unit', 'hvac_modes': HVAC_MODES, 'fan_modes': FAN_MODES, 'fan_mode': fan_mode,
        'temperature': temperature, 'min_temp': 16, 'max_temp': 30, 'target_temp_step': 1,
        'supported_features': 1 | 8, **attributes}}


def sensor(value, at=NOW, unit='°C', state=None):
    stamp = at.isoformat()
    return {'state': str(value) if state is None else state, 'attributes': {'unit_of_measurement': unit},
            'last_reported': stamp, 'last_updated': stamp}


def plan(power_w, target_c=21.0, at=NOW, minutes=15, electric_w=None, minimum_c=None):
    """A heat plan like ``thermal.plan_rows``: the current block, then an hour of the same power.

    ``power_w`` is the planned heat; ``electric_w`` adds the planned electrical input the climate
    rules prefer. The room minimum is one kelvin below the target unless ``minimum_c`` says otherwise.
    """
    rows = []
    for index in range(4):
        begin = at - timedelta(minutes=5) + timedelta(minutes=minutes * index)
        row = {'time': begin.isoformat(), 'end': (begin + timedelta(minutes=minutes)).isoformat(),
               'heat_planned': power_w, 'room_target': target_c,
               'room_min': target_c - 1 if minimum_c is None else minimum_c, 'room_max': target_c + 2}
        if electric_w is not None:
            row['electric_planned'] = electric_w
        rows.append(row)
    return rows


class FakeHA:
    """``read`` and ``call_service`` like the adapter; a call changes the entity as the device would."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.reads = []
        self.error = None
        self.unreadable = False
        self.echo = True

    def read(self, entities):
        if self.unreadable:
            raise OSError('Home Assistant not reachable')
        self.reads.append(list(entities))
        return {entity: deepcopy(self.rows[entity]) for entity in entities if entity in self.rows}

    def call_service(self, domain, service, data):
        if self.error is not None:
            raise self.error
        self.calls.append((service, {key: value for key, value in data.items() if key != 'entity_id'}, data['entity_id']))
        context = f'ctx{len(self.calls)}'
        if self.echo:
            row = self.rows[data['entity_id']]
            if service == 'set_temperature':
                row['attributes']['temperature'] = data['temperature']
            elif service == 'set_hvac_mode':
                row['state'] = data['hvac_mode']
            elif service == 'set_fan_mode':
                row['attributes']['fan_mode'] = data['fan_mode']
            row['context_id'] = context
        return context

    def services(self):
        return [(service, data) for service, data, _ in self.calls]

    def by_hand(self, entity, **changes):
        """Someone else changes the device: another context and the new values."""
        row = self.rows[entity]
        for key, value in changes.items():
            if key == 'state':
                row['state'] = value
            else:
                row['attributes'][key] = value
        row['context_id'] = 'hand'
