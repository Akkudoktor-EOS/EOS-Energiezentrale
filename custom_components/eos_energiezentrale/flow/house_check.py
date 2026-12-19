"""The page "Messwerte geprüft" of the setup and of the settings: what the check says, in one to three sentences.

The page only shows the result. It never changes anything by itself.
"""
import logging

import voluptuous as vol
from homeassistant.helpers import selector

from ..bridge.measurement_check import async_check
from ..energy.sdk.measurements import GRID_SIGN_OPTION, GRID_SIGNS, grid_factor
from ..energy.sdk.values import number
from .plugin_forms import FoldedSchema
from .subentry_flows import option_texts
from .translations import flow_language

_LOGGER = logging.getLogger(__name__)
# More than this many findings would not be read; the most important come first (warnings before notes).
MAX_LINES = 3
NAMES = {'solar': 'name_solar', 'grid': 'name_grid', 'house': 'name_house', 'battery': 'name_battery'}
APPLY = 'apply_suggestion'


def battery_sensor(rows):
    """``(entity, sign factor)`` of the signed battery power sensor in the storage rows, or ``('', 1)``."""
    for row in rows:
        parameters = row.get('parameters') if isinstance(row.get('parameters'), dict) else row
        entity = parameters.get('battery_power')
        if isinstance(entity, str) and entity:
            return entity, -1 if parameters.get('battery_power_sign') == 'discharging_positive' else 1
    return '', 1


def sign_proposal(result, options):
    """The grid sign the check proposes, or None: only a reversed grid sensor with one clear explanation."""
    for item in result.get('findings') or ():
        if item.get('code') == 'grid_sign' and (item.get('suggestion') or {}).get('kind') == 'invert_grid':
            return GRID_SIGNS[0] if grid_factor(options) < 0 else GRID_SIGNS[1]
    return None


def result_text(language, result, proposal=None):
    """The result as plain lines (file access: executor)."""
    texts = option_texts(language, 'measurement_check')
    if result.get('status') == 'no_data':
        return texts['no_data']
    lines = []
    for item in (result.get('findings') or ())[:MAX_LINES]:
        names = ', '.join(texts[NAMES[field]] for field in item.get('fields') or () if field in NAMES)
        watts = round(number((item.get('numbers') or {}).get('mean_w')) or 0)
        lines.append('- ' + texts['finding_' + item['code']].format(name=names, watts=watts))
    if not lines:
        full = {'balance', 'consumption'} & set(result.get('checks') or ())
        lines.append('- ' + texts['ok' if full else 'ok_partial'])
        if result.get('house') == 'computed':
            lines.append('- ' + texts['house_computed'])
    if proposal:
        lines.append(texts['sign_offer'])
    return '\n'.join(lines)


class HouseCheckMixin:
    """The result page for a flow; ``check_sensors``, ``check_frame`` and ``check_history`` come from the flow."""

    house_result = None
    proposal = None

    def check_options(self):
        """The options the check is about (the sign of the grid sensor among them)."""
        raise NotImplementedError

    def check_sensors(self):
        raise NotImplementedError

    def check_frame(self):
        raise NotImplementedError

    def check_history(self):
        return None

    async def run_house_check(self):
        """Check the measurements; the result never fails the flow, a missing check only says so."""
        try:
            self.house_result = await async_check(self.hass, self.check_sensors(), self.check_frame(),
                                                  history=self.check_history())
        except Exception as error:  # noqa: BLE001 - the page is a help: whatever fails here must not stop the setup
            _LOGGER.warning('Measurement check could not run (%s)', type(error).__name__)
            self.house_result = {'status': 'no_data', 'findings': [], 'checks': [], 'hours': 0, 'house': 'none'}
        self.proposal = sign_proposal(self.house_result, self.check_options())
        return self.house_result

    def house_check_changes(self, user_input):
        """What the page changes: only with the ticked box, and only the sign of the grid sensor."""
        if self.proposal and (user_input or {}).get(APPLY) is True:
            return {GRID_SIGN_OPTION: self.proposal}
        return {}

    async def house_check_form(self, *, last_step):
        text = await self.hass.async_add_executor_job(result_text, flow_language(self), self.house_result, self.proposal)
        # The box is off: nothing changes unless the person ticks it and submits.
        schema = (vol.Schema({vol.Optional(APPLY, default=False): selector.BooleanSelector()}) if self.proposal
                  else FoldedSchema({}))
        return self.async_show_form(step_id='house_check', last_step=last_step, data_schema=schema,
                                    description_placeholders={'result': text})
