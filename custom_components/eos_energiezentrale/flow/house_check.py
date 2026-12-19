"""The page "Messwerte geprüft" of the setup and of the settings: what the check says, in one to three sentences.

The page only shows the result. It never changes anything by itself.
"""
import logging

from ..bridge.measurement_check import async_check
from ..energy.sdk.values import number
from .plugin_forms import FoldedSchema
from .subentry_flows import option_texts
from .translations import flow_language

_LOGGER = logging.getLogger(__name__)
# More than this many findings would not be read; the most important come first (warnings before notes).
MAX_LINES = 3
NAMES = {'solar': 'name_solar', 'grid': 'name_grid', 'house': 'name_house', 'battery': 'name_battery'}


def battery_sensor(rows):
    """``(entity, sign factor)`` of the signed battery power sensor in the storage rows, or ``('', 1)``."""
    for row in rows:
        parameters = row.get('parameters') if isinstance(row.get('parameters'), dict) else row
        entity = parameters.get('battery_power')
        if isinstance(entity, str) and entity:
            return entity, -1 if parameters.get('battery_power_sign') == 'discharging_positive' else 1
    return '', 1


def result_text(language, result):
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
    return '\n'.join(lines)


class HouseCheckMixin:
    """The result page for a flow; ``check_sensors``, ``check_frame`` and ``check_history`` come from the flow."""

    house_result = None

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
        return self.house_result

    async def house_check_form(self, *, last_step):
        text = await self.hass.async_add_executor_job(result_text, flow_language(self), self.house_result)
        return self.async_show_form(step_id='house_check', last_step=last_step, data_schema=FoldedSchema({}),
                                    description_placeholders={'result': text})
