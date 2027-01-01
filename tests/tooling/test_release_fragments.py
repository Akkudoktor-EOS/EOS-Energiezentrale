"""Changelog fragments: one file per entry, released once, checked against the source commit."""
import os
from unittest.mock import patch

import pytest

from tools import release

from helpers.common import ROOT
from helpers.release import DRAFT, EMPTY, NOTES, plan, Repository, SOURCE

ONLY_FRAGMENTS = DRAFT.replace(release.render_notes(NOTES), release.render_notes(EMPTY))


def add(project, github=None, source=SOURCE, **fragments):
    """Write fragments to the checkout and, with ``github``, to its source commit."""
    folder = project/release.FRAGMENTS
    folder.mkdir(exist_ok=True)
    for key, text in fragments.items():
        name = key.replace('__', '.').replace('_', '-')+'.md'
        (folder/name).write_text(text, encoding='utf-8')
        if github is not None:
            github.files[source, release.FRAGMENTS+'/'+name] = text


def changelog(project, github, text, source=SOURCE):
    (project/'CHANGELOG.md').write_text(text, encoding='utf-8')
    github.files[source, 'CHANGELOG.md'] = text


def next_source(github, text):
    source = 'd'*40
    github.commits[source] = {'sha': source, 'tree': {'sha': '2'*40}, 'parents': [{'sha': SOURCE}]}
    github.files[source, release.MANIFEST] = '{"version":"0.0.0"}'
    github.files[source, 'CHANGELOG.md'] = text
    return source


def test_fragments_become_entries_of_their_category_in_name_order(project):
    github = Repository()
    changelog(project, github, ONLY_FRAGMENTS)
    add(project, github, b_wallbox__fix='Zweiter Fix.\n', a_panel__fix='Erster Fix.\n\nMehr dazu:\n- Punkt\n',
        grid__security='Lücke geschlossen.')
    notes = plan(project, github)['notes']
    assert '### Bugfixes\n\n- Erster Fix.\n\n  Mehr dazu:\n  - Punkt\n- Zweiter Fix.\n' in notes
    assert '### Security\n\n- Lücke geschlossen.\n' in notes
    assert '### Features\n\n- Keine.' in notes


def test_entries_of_new_version_and_fragments_are_released_together(project):
    github = Repository()
    add(project, github, more__feature='Noch eine Funktion.')
    assert '- Adds automatic releases.\n- Noch eine Funktion.' in plan(project, github)['notes']


def test_a_breaking_fragment_raises_the_major_version(project):
    github = Repository()
    changelog(project, github, ONLY_FRAGMENTS)
    add(project, github, api__breaking='Der Dienst entfällt.')
    assert plan(project, github, bump='patch')['version'] == '1.0.0dev1'


def test_a_released_fragment_that_stays_in_the_branch_is_not_released_again(project):
    github = Repository()
    changelog(project, github, ONLY_FRAGMENTS)
    long = 'Erste Zeile.\n\nZweiter Absatz.'
    add(project, github, old__fix=long)
    release.publish_build(github, plan(project, github, 'stable'))
    source = next_source(github, ONLY_FRAGMENTS)
    add(project, github, source, old__fix=long)
    with pytest.raises(release.NothingToRelease):
        plan(project, github, 'stable', source=source)
    add(project, github, source, new__fix='Neuer Fix.')
    notes = plan(project, github, 'stable', source=source)['notes']
    assert 'Neuer Fix.' in notes and 'Erste Zeile.' not in notes


def test_a_pre_release_does_not_use_up_a_fragment(project):
    github = Repository()
    changelog(project, github, ONLY_FRAGMENTS)
    add(project, github, item__feature='Neue Funktion.')
    release.publish_build(github, plan(project, github, 'rc'))
    assert 'Neue Funktion.' in plan(project, github, 'stable')['notes']


@pytest.mark.parametrize('change', ['edited', 'missing', 'added'])
def test_only_the_fragments_of_the_source_commit_are_published(project, change):
    github = Repository()
    add(project, github, item__fix='Ein Fix.')
    if change == 'edited':
        add(project, item__fix='Ein anderer Fix.')
    elif change == 'missing':
        del github.files[SOURCE, release.FRAGMENTS+'/item.fix.md']
    else:
        github.files[SOURCE, release.FRAGMENTS+'/other.fix.md'] = 'Nur im Commit.'
    with pytest.raises(ValueError, match='checked source commit'):
        release.publish_build(github, plan(project, github))
    assert not github.writes


def test_the_cleanup_deletes_only_released_fragments(project):
    github = Repository()
    changelog(project, github, ONLY_FRAGMENTS)
    add(project, github, old__fix='Ein Fix.', reworded__fix='Alter Text.')
    release.publish_build(github, plan(project, github, 'stable'))
    add(project, reworded__fix='Neuer Text.', new__feature='Neu.')
    (project/release.FRAGMENTS/'README.md').write_text('# Hinweise', encoding='utf-8')
    assert release.clean_local_changelog(project, github, lambda *args: 0)
    assert sorted(path.name for path in (project/release.FRAGMENTS).iterdir()) == [
        'README.md', 'new.feature.md', 'reworded.fix.md']
    assert '- Ein Fix.' in release.version_history((project/'CHANGELOG.md').read_text(encoding='utf-8'))


@pytest.mark.parametrize('name, text, message', [
    ('fix.md', 'Text', 'expected <name>'), ('Panel.fix.md', 'Text', 'expected <name>'),
    ('panel.bugfix.md', 'Text', 'expected <name>'), ('panel.fix.txt', 'Text', 'expected <name>'),
    ('panel.fix.md', ' \n', 'empty'), ('panel.fix.md', '- Text', 'list marker'), ('panel.fix.md', '1. Text', 'list marker'),
    ('panel.fix.md', 'Text\n\n## 9.9.9 - 2026-01-01', 'headings'),
], ids=['no_name', 'upper_case', 'category', 'suffix', 'empty', 'bullet', 'number', 'heading'])
def test_an_invalid_fragment_stops_the_metadata_check(project, name, text, message):
    (project/release.FRAGMENTS).mkdir()
    (project/release.FRAGMENTS/name).write_text(text, encoding='utf-8')
    with pytest.raises(ValueError, match=message):
        release.release_metadata(project)


def test_a_hidden_file_of_the_system_is_no_entry(project):
    github = Repository()
    add(project, github, item__fix='Ein Fix.')
    (project/release.FRAGMENTS/'.DS_Store').write_bytes(b'\x00\x80')
    github.files[SOURCE, release.FRAGMENTS+'/.DS_Store'] = 'x'
    assert list(release.read_fragments(project)) == ['item.fix.md']
    release.publish_build(github, plan(project, github))


def test_an_incomplete_fragment_list_stops_the_publication():
    class Truncated(Repository):
        def request(self, path, method='GET', data=None):
            return [{'name': f'{number}.fix.md'} for number in range(1000)]
    with pytest.raises(ValueError, match='complete list'):
        release.fragments_at(Truncated(), SOURCE)


def run_plan(project, github, command):
    arguments = ['release.py', command, '--root', str(project), '--repository', 'owner/repo', '--commit', SOURCE,
                 '--channel', 'stable']
    with patch('sys.argv', arguments), patch.object(release, 'GitHub', return_value=github), \
            patch.object(release, 'bundle_files', return_value={}), patch.dict(os.environ, {'GITHUB_OUTPUT': ''}):
        release.main()


def test_a_branch_without_new_entries_passes_the_check_but_is_not_published(project, capsys):
    github = Repository()
    changelog(project, github, ONLY_FRAGMENTS)
    run_plan(project, github, 'plan')
    assert 'No changelog entries' in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run_plan(project, github, 'publish')
    assert not github.writes


def test_the_fragments_of_this_repository_are_valid():
    for name, text in release.read_fragments(ROOT).items():
        release.fragment_entry(name, text)
