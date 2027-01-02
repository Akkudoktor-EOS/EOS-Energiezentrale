"""EOS planned by another tool: the integration reads the plan, switches by it and writes nothing to EOS."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale import const
from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.energy.control.controller import Controller
from custom_components.eos_energiezentrale.energy.control.settings import Configuration
from custom_components.eos_energiezentrale.flow.validation import validate_options
from helpers.common import DEFAULTS
from helpers.homeassistant import HomeAssistantCase
from test_appliance_service import DISHWASHER, PLUG, ApplianceCase

PACKAGE = Path(const.__file__).parent
WRITES = ('put_measurements', 'set_battery_limits', 'set_vehicle_charging_limits', 'set_vehicle_goal', 'set_home_appliances')
PLAN_RESOURCE = 'dishwasher_plan'


class ExternalAppliances(ApplianceCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app.config.options['eos_planning'] = 'external'
        # Loaded again, now in the external mode.
        self.coordinator.appliances.appliances = None
        self.appliance = {**DISHWASHER, 'plan_resource': PLAN_RESOURCE}

    def ordered(self, start_minutes):
        now = datetime.now(timezone.utc)
        self.app.plan = {'generated_at': now.isoformat(), 'instructions': [
            {'type': 'DDBCInstruction', 'resource_id': PLAN_RESOURCE, 'operation_mode_factor': 1,
             'execution_time': (now + timedelta(minutes=at)).isoformat(), 'operation_mode_id': mode}
            for at, mode in ((start_minutes, 'RUN'), (start_minutes + 119, 'OFF'))]}

    async def test_the_plan_starts_the_appliance_and_nothing_is_written_to_eos(self):
        saved = (await self.send(save=self.appliance))['result']['appliances'][0]
        self.assertEqual(saved['plan_resource'], PLAN_RESOURCE)
        self.ordered(-1)
        row = (await self.poll(self.coordinator))['appliances'][0]
        self.assertEqual(row['state'], 'starting')
        await self.settle()
        self.assertEqual((self.coordinator.data['appliances'][0]['state'], self.calls), ('running', [('turn_on', PLUG)]))
        for name in WRITES:
            getattr(self.eos, name).assert_not_called()

    async def test_a_request_is_refused_with_the_fixed_reason(self):
        await self.send(save=self.appliance)
        answer = await self.send(schedule='dishwasher')
        self.assertEqual(answer['error']['translation_placeholders']['reason'], 'eos_external_planning')
        self.eos.set_home_appliances.assert_not_called()

    async def test_a_planned_run_in_the_future_waits_for_its_time(self):
        await self.send(save=self.appliance)
        self.ordered(30)
        row = (await self.poll(self.coordinator))['appliances'][0]
        self.assertEqual((row['state'], self.calls), ('planned', []))
        self.eos.set_home_appliances.assert_not_called()


class ExternalSync(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        config = Configuration({**DEFAULTS, 'eos_planning': 'external'}, Mock(), self.directory)
        config.eos = Mock()
        self.app = Controller(Mock(), config)
        self.app.vehicle_profile = (2300., 1380., (0., .6, 1.), True)
        self.app.config.daily['battery_min_soc'] = 30
        self.coordinator = EnergyCoordinator(self.hass, self.entry, self.app)

    async def test_no_limit_or_goal_is_sent_and_the_battery_limits_are_not_managed(self):
        self.app.battery_limits_managed = True
        self.app.config.battery_limits_managed = True
        self.coordinator.eos_sync.schedule()
        await self.settle()
        for name in WRITES:
            getattr(self.app.config.eos, name).assert_not_called()
        self.assertFalse(self.app.battery_sync_managed())
        self.assertNotIn('battery_limits', self.app.errors)
        self.assertEqual(self.coordinator.data['eos_planning'], 'external') if self.coordinator.data else None


def test_the_option_is_validated_and_has_a_default():
    assert const.DEFAULTS['eos_planning'] == 'own' and 'eos_planning' in const.GROUPS['connection']
    validate_options({**DEFAULTS, 'eos_planning': 'external'})
    with pytest.raises(ValueError):
        validate_options({**DEFAULTS, 'eos_planning': 'both'})


@pytest.mark.parametrize('name', ['strings.json', 'translations/de.json', 'translations/en.json', 'translations/es.json'])
def test_the_option_and_the_new_reason_are_translated_everywhere(name):
    texts = json.loads((PACKAGE / name).read_text(encoding='utf-8'))
    step = texts['options']['step']['connection']
    assert step['data']['eos_planning'] and step['data_description']['eos_planning']
    assert set(texts['selector']['eos_planning']['options']) == {'own', 'keep', 'external'}
    assert all(texts['selector']['eos_planning']['options'].values())
    assert texts['config']['error']['reason_eos_external_planning']
    assert texts['options']['abort']['eos_external_planning']
    # Pages both flows show: Home Assistant looks for their texts in the section of the flow.
    for name in ('vehicle_goals', 'vehicle_values'):
        assert texts['config']['step'][name] == texts['options']['step'][name]
    control = texts['config_subentries']['appliance']['step']['control']
    assert control['data']['plan_resource'] and control['data_description']['plan_resource']


@pytest.mark.parametrize('language', ['de', 'en', 'es'])
def test_the_panel_texts_exist_in_every_language(language):
    messages = json.loads((PACKAGE / 'energy' / 'i18n' / f'{language}.json').read_text(encoding='utf-8'))['messages']
    for key in ('notice.eos_external_planning', 'wizard.error_eos_external_planning',
                'appliances.hint_plan_resource_missing', 'appliances.error_eos_external_planning'):
        assert messages[key]
