"""Every text the money, base load, comparison and tariff parts of the check page build from a code exists in all panel
languages, with the same placeholders."""
import json
import re

import pytest

from custom_components.eos_energiezentrale.energy.views.what_if import FRACTIONS
from custom_components.eos_energiezentrale.energy.whatif.inputs import LIMITS
from custom_components.eos_energiezentrale.energy.whatif.year import MODES
from helpers.common import ROOT

# The codes of ``inputs.missing`` and of a recorder that could not be read.
MISSING = ('no_grid', 'solar_meter', 'battery_meter', 'capacity', 'gaps', 'too_few_days', 'recorder')
TARIFFS = ('fixed', 'dynamic', 'section14a', 'marketing', 'own')
PLACEHOLDER = re.compile(r'\{\w+\}')


def texts(language):
    path = ROOT / 'custom_components' / 'eos_energiezentrale' / 'energy' / 'i18n' / f'{language}.json'
    return json.loads(path.read_text(encoding='utf-8'))['messages']


@pytest.mark.parametrize('language', ['de', 'en', 'es'])
def test_every_code_has_a_text(language):
    messages = texts(language)
    needed = ([f'check.note.{code}' for code in MISSING]
              # 'own' is never the cheapest while today's tariff is unknown, and never cheaper than itself.
              + [f'check.tariff.{what}.{key}' for what in ('best', 'was') for key in TARIFFS if key != 'own']
              + [f'check.tile.by.{key}' for key in TARIFFS if key != 'own']
              + [f'check.{part}.without.{key}' for part in ('tile', 'tariff') for key in ('marketing', 'section14a')]
              + [f'check.name.{key}' for key in TARIFFS]
              + [f'check.bar.{key}' for key in TARIFFS]
              + [f'check.assume.{name}' for name in LIMITS]
              + [f'check.base.fraction.{name}' for name, _ in FRACTIONS]
              + [f'check.base.{code}' for code in ('over', 'under', 'even', 'good', 'part', 'much')]
              + [f'check.money.{part}' for part in ('both', 'solar', 'storage')]
              + ['check.note.export_missing']
              + [f'check.what.{key}' for key in ('curtailed_year', 'curtailed_months', 'uncounted', 'uncounted_abroad',
                                                    'uncounted_size', 'uncounted_storage', 'curtailed_open')]
              + [f'check.{part}.mode.{mode}' for part in ('what', 'assume') for mode in MODES]
              + [f'check.what.work_{case}' for case in ('less', 'same', 'more')]
              + [f'check.what.row.{name}' for name in ('bought', 'sold', 'unused', 'given', 'per_kwh', 'high_hours')]
              + [f'check.what.assumed.{name}' for name in ('window', 'power', 'grid')]
              + [f'check.tariff.exchange{case}' for case in ('', '_premium', '_more', '_less', '_left', '_even', '_loss')]
              + ['plant_check.unknown.curtailed_unclear', 'check.assume.storage_mode'])
    assert [key for key in needed if not messages.get(key, '').strip()] == []


@pytest.mark.parametrize('language', ['en', 'es'])
def test_the_languages_name_the_same_numbers(language):
    german, other = texts('de'), texts(language)
    keys = [key for key in german if key.startswith('check.')]
    assert keys and set(keys) == {key for key in other if key.startswith('check.')}
    for key in keys:
        assert sorted(PLACEHOLDER.findall(german[key])) == sorted(PLACEHOLDER.findall(other[key])), key
