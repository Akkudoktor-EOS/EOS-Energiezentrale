"""Every message the plant check can produce has a text in all panel languages, with the same placeholders."""
import json
import re

import pytest

from helpers.common import ROOT

CHECKS = ('M1', 'M2', 'M5', 'W2', 'S1', 'S5', 'M9', 'D13', 'G1', 'A13', 'E1')
IN_ORDER = ('measurements_ok', 'night_ok', 'no_daily_gap', 'no_drops', 'yielding', 'no_drop', 'peak_ok',
            'baseload_ok', 'no_standby_import', 'not_curtailed', 'meters_ok', 'meters_unneeded')
NOT_CHECKABLE = ('not_checked_yet', 'no_data', 'too_few_hours', 'no_sensors', 'no_statistics', 'too_few_days',
                 'single_sensor', 'no_producers', 'one_producer', 'winter', 'planes_unreadable', 'no_planes',
                 'entry_unknown', 'coarse_yield', 'no_house', 'charging_at_night', 'too_few_nights', 'measurements', 'no_battery',
                 'no_soc', 'no_grid', 'discharge_limited', 'fluctuating', 'storage_days', 'no_partner',
                 'not_calculated', 'no_export', 'whole_kwh', 'held_back',
                 'own_storage', 'meters_external', 'meters_unreachable', 'meters_pending', 'meters_unmeasured')
FINDINGS = ('gap_daily', 'drops', 'no_yield', 'yield_drop', 'peak_high', 'peak_low', 'baseload_up', 'standby_import',
            'storage_in_yield', 'storage_on_meter',
            'meters_double', 'meters_mixed', 'meters_outdated', 'meters_missing', 'meters_own_sensor', 'meters_unused',
            'curtailed_recent', 'curtailed_unwanted', 'curtailed_wanted', 'curtailed_limited', 'curtailed_uncounted')
# The parts of the finding about curtailing: its sentences, its chart and the reasons of the times it names.
CURTAILED = ('year', 'since', 'whole_hint', 'part_hint', 'money_hint', 'storage_hint', 'unwanted', 'meant', 'kwh_week',
             'week', 'label', 'times', *(f'why.{why}' for why in ('silent', 'blocked', 'full', 'idle', 'open', 'price')))
PROBLEMS = ('recorder_missing', 'timeout', 'recorder_failed')
# The findings of one system are named shortly on its card.
SHORT = ('no_yield', 'yield_drop', 'peak_high', 'peak_low', 'storage_in_yield', 'storage_on_meter')
HINTS = ('causes', 'limited', 'storage_gone', 'snow', 'heating', 'curtailed', 'inverter', 'load_unused', 'solar_unused')
POTENTIAL = ('potential_title', 'potential_little_title', 'potential_unknown_title', 'potential_little_base',
             'potential_little_money')
# The card of the check on the start page.
CARD = ('card', 'card_one', 'card_none', 'card_unchecked', 'card_waiting')
PLACEHOLDER = re.compile(r'\{\w+\}')


def texts(language):
    path = ROOT / 'custom_components' / 'eos_energiezentrale' / 'energy' / 'i18n' / f'{language}.json'
    return json.loads(path.read_text(encoding='utf-8'))['messages']


@pytest.mark.parametrize('language', ['de', 'en', 'es'])
def test_every_check_message_has_a_text(language):
    messages = texts(language)
    needed = ([f'plant_check.check.{check}' for check in CHECKS]
              + [f'plant_check.ok.{code}' for code in IN_ORDER]
              + [f'plant_check.unknown.{code}' for code in NOT_CHECKABLE]
              + [f'plant_check.{part}_of.{code}' for part in ('title', 'text') for code in FINDINGS]
              + [f'plant_check.problem.{code}' for code in PROBLEMS]
              + [f'plant_check.curtailed.{key}' for key in CURTAILED]
              + [f'plant_check.short_of.{code}' for code in SHORT]
              + [f'plant_check.{hint}_hint' for hint in HINTS]
              + [f'plant_check.{key}' for key in POTENTIAL + CARD]
              + [f'plant_check.legend.{state}' for state in ('ok', 'warning', 'info', 'unknown')]
              + ['plant_check.text_of.no_yield_silent', 'plant_check.title_of.measurement', 'plant_check.title_of.pv_at_night', 'plant_check.meters_link', 'action.plant_check',
                 'error.invalid_plant_check', 'error.plant_check_unavailable'])
    assert [key for key in needed if not messages.get(key, '').strip()] == []


@pytest.mark.parametrize('language', ['en', 'es'])
def test_the_languages_name_the_same_numbers(language):
    german, other = texts('de'), texts(language)
    keys = [key for key in german if key.startswith('plant_check.')]
    assert keys and set(keys) == {key for key in other if key.startswith('plant_check.')}
    for key in keys:
        assert sorted(PLACEHOLDER.findall(german[key])) == sorted(PLACEHOLDER.findall(other[key])), key
