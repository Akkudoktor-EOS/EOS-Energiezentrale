"""Atomic JSON files: a failed write never damages the stored file."""
import json
import os
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.adapters.storage import save_json
from helpers.common import temporary_project_directory


def test_a_saved_file_replaces_the_previous_one_completely():
    with temporary_project_directory() as directory:
        path = directory / 'settings.json'
        save_json(path, {'mode': 'auto', 'limit': 3})
        save_json(path, {'mode': 'off'})
        assert json.loads(path.read_text(encoding='utf-8')) == {'mode': 'off'}
        assert sorted(item.name for item in directory.iterdir()) == ['settings.json']


def test_a_durable_file_is_forced_onto_the_medium_before_it_replaces_the_previous_one():
    with temporary_project_directory() as directory:
        path = directory / 'mark.json'
        save_json(path, {'held': False})
        with patch.object(os, 'fsync', side_effect=OSError(28, 'No space left on device')), pytest.raises(OSError):
            save_json(path, {'held': True}, durable=True)
        assert json.loads(path.read_text(encoding='utf-8')) == {'held': False}
        save_json(path, {'held': True}, durable=True)
        assert json.loads(path.read_text(encoding='utf-8')) == {'held': True}


@pytest.mark.parametrize('invalid', [float('nan'), float('inf')])
def test_an_unserialisable_value_keeps_the_stored_file(invalid):
    with temporary_project_directory() as directory:
        path = directory / 'settings.json'
        save_json(path, {'limit': 3})
        with pytest.raises(ValueError):
            save_json(path, {'limit': invalid})
        assert json.loads(path.read_text(encoding='utf-8')) == {'limit': 3}
