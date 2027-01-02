"""Which tests the check script of the project skill runs for a change."""
import importlib.util
import subprocess

import pytest

from helpers.common import ROOT

PATH = ROOT / '.claude/skills/energiezentrale-change/scripts/checks.py'
SPEC = importlib.util.spec_from_file_location('change_checks', PATH)
checks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checks)
CODE = 'custom_components/eos_energiezentrale'
ARCHITECTURE = 'tests/tooling/test_architecture.py'


@pytest.mark.parametrize('files,targets', [
    ([f'{CODE}/energy/checks/part.py'], {'tests/energy/checks', ARCHITECTURE}),
    ([f'{CODE}/energy/plugins/part.py'],
     {'tests/energy/plugins', 'tests/energy/control', 'tests/integration', ARCHITECTURE}),
    ([f'{CODE}/flow/detect.py'], {'tests/integration', ARCHITECTURE}),
    (['tools/release.py'], {'tests/tooling'}),
    (['tests/tooling/test_docs.py', 'changelog.d/entry.fix.md'], {'tests/tooling/test_docs.py'}),
    # Documentation, workflows and texts changed along with the code keep their tests.
    ([f'{CODE}/energy/checks/part.py', 'docs/de/setup.md'],
     {'tests/energy/checks', ARCHITECTURE, 'tests/tooling/test_docs.py'}),
    (['tools/release.py', '.github/workflows/ci.yml'], {'tests/tooling'}),
    ([f'{CODE}/energy/checks/part.py', f'{CODE}/energy/i18n/de.json'],
     {'tests/energy/checks', ARCHITECTURE, 'tests/energy/plugins/test_plugin_translations.py',
      'tests/energy/views', 'tests/integration'}),
])
def test_a_change_runs_the_tests_of_its_areas(files, targets):
    assert set(checks.pytest_targets(files)) == targets


@pytest.mark.parametrize('name', [
    f'{CODE}/energy/sdk/contracts.py', f'{CODE}/energy/model/domain.py', f'{CODE}/energy/control/controller.py',
    f'{CODE}/energy/adapters/eos_api.py', f'{CODE}/energy/new_area/part.py',
    f'{CODE}/energy/eos/guided.py', f'{CODE}/energy/views/writes.py', f'{CODE}/energy/measurements/sources.py',
    'tests/conftest.py', 'tests/helpers/plant.py', 'tests/fixtures/eos/solution.json', 'pyproject.toml', 'uv.lock'])
def test_a_change_used_everywhere_runs_the_full_suite(name):
    assert checks.pytest_targets(['tools/release.py', name]) is None


@pytest.mark.parametrize('name,target', [
    ('.github/workflows/ci.yml', 'tests/tooling'),
    (f'{CODE}/energy/i18n/de.json', 'tests/energy/plugins/test_plugin_translations.py'),
    (f'{CODE}/strings.json', 'tests/integration'),
    ('docs/de/setup.md', 'tests/tooling/test_docs.py'),
    ('frontend/src/stores/forecasts.ts', 'tests/integration/test_websocket_api.py'),
    ('.claude/skills/energiezentrale-change/scripts/checks.py', 'tests/tooling/test_change_checks.py')])
def test_a_change_without_other_python_files_runs_its_tests_too(name, target):
    commands = [command for title, command, _ in checks.plan([name], False) if title == 'pytest (changed areas)']
    assert len(commands) == 1 and target in commands[0]


def test_the_plan_contains_the_full_suite_where_it_is_needed_and_nothing_for_a_changelog_entry():
    def suites(files, everything=False):
        return [title for title, *_ in checks.plan(files, everything) if title.startswith('pytest')]
    assert suites([f'{CODE}/energy/control/controller.py']) == suites([], everything=True) == ['pytest (full suite)']
    assert suites(['changelog.d/entry.fix.md']) == []


def test_every_path_the_selection_names_exists():
    for targets in (*(targets for _, targets in checks.OTHER_TESTS), *checks.AREA_TESTS.values()):
        assert all((ROOT / target).exists() for target in targets)
    assert all((ROOT / CODE / 'energy' / area).is_dir() for area in checks.AREA_TESTS)


def test_a_moved_file_counts_at_its_old_place_as_well(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', *args],
                       cwd=tmp_path, check=True, capture_output=True)
    git('init', '-q')
    (tmp_path / 'old.py').write_text('value = 1\n' * 20, encoding='utf-8')
    git('add', '.')
    git('-c', 'commit.gpgsign=false', 'commit', '-q', '--no-verify', '-m', 'start')
    git('mv', 'old.py', 'new.py')
    monkeypatch.setattr(checks, 'ROOT', tmp_path)
    assert checks.changed('HEAD') == ['new.py', 'old.py']
    git('-c', 'commit.gpgsign=false', 'commit', '-q', '--no-verify', '-m', 'move')
    assert checks.changed('HEAD~1') == ['new.py', 'old.py']
