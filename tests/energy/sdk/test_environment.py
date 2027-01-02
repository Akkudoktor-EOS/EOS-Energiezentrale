"""Which environment variables a password may come from."""
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.sdk.environment import (
    environment_name, environment_secret, may_save, name_problem,
)

TOKENS = ('SUPERVISOR_TOKEN', 'HASSIO_TOKEN', 'supervisor_token', 'Hassio_Token')


@pytest.mark.parametrize('name', TOKENS)
def test_a_token_of_home_assistant_is_never_read_or_saved(name):
    assert environment_secret(name, {name: 'token'}) == ''
    with patch.dict('os.environ', {name: 'token'}):
        assert environment_secret(name) == ''
    assert not may_save(name) and not may_save(name, name)
    assert name_problem(name) == 'forbidden'


def test_names_of_older_versions_are_read_as_before():
    assert environment_secret('WALLBOX_SECRET', {'WALLBOX_SECRET': 'secret'}) == 'secret'
    assert environment_secret('EOS_WALLBOX', {}) == ''
    for name in ('', None, 'not a name', '1X', 'A-B'):
        assert not environment_name(name)
        assert environment_secret(name, {'not a name': 'secret', '1X': 'secret', 'A-B': 'secret'}) == ''


@pytest.mark.parametrize('name,stored,saved', [
    ('', '', True), ('', 'OLD_NAME', True), ('EOS_WALLBOX', '', True), ('EOS_WALLBOX', 'OLD_NAME', True),
    ('OLD_NAME', 'OLD_NAME', True), ('OLD_NAME', '', False), ('OTHER_NAME', 'OLD_NAME', False),
    ('eos_wallbox', '', False), ('not a name', 'not a name', False),
])
def test_a_form_saves_a_newly_named_variable_only_with_the_prefix(name, stored, saved):
    assert may_save(name, stored) is saved


def test_only_stored_names_without_the_prefix_need_a_note():
    assert [name_problem(name) for name in ('', None, 'EOS_WALLBOX', 'OLD_NAME')] == [None, None, None, 'no_prefix']
