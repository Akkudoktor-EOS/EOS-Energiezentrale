"""Tidying up after a stable release: released entries go, the released history comes."""
import pytest

from tools import release

from helpers.release import DRAFT, EMPTY, NOTES, plan, Repository


class Local:
    """The latest stable release as the public API reports it."""

    def __init__(self, github):
        self.github = github

    def request(self, path, method='GET', data=None):
        assert method == 'GET'
        return self.github.request(path, method, data)

    def tag_commit(self, tag):
        return self.github.tag_commit(tag)


def released_branch(project, notes=None):
    github = Repository()
    release.publish_build(github, plan(project, github, 'stable'))
    text = DRAFT.replace(release.render_notes(NOTES),
                         release.render_notes(notes or {**NOTES, 'Bugfixes': ['- A new fix.']}))
    (project / 'CHANGELOG.md').write_bytes(text.replace('\n', '\r\n').encode('utf-8'))
    return Local(github), text


def test_the_cleanup_removes_released_bullets_and_takes_the_released_history(project):
    github, text = released_branch(project)
    calls = []
    assert release.clean_local_changelog(project, github, lambda *args: calls.append(args) or 0)
    raw = (project / 'CHANGELOG.md').read_bytes().decode('utf-8')
    assert '\r\n' in raw and '\n' not in raw.replace('\r\n', '')
    result = raw.replace('\r\n', '\n')
    assert release.draft_sections(result) == {**EMPTY, 'Bugfixes': ['- A new fix.']}
    assert result.startswith(text[:text.index('## New Version')])
    assert release.version_history(result) == release.stable_baseline(github)['history']
    assert release.version_history(result).startswith('## 0.20.0 - ')
    assert release.version_history(result).endswith(release.version_history(text))
    assert calls[0][:2] == ('merge-base', '--is-ancestor') and calls[0][3] == 'HEAD'
    # A second run finds nothing left to remove.
    assert not release.clean_local_changelog(project, github, lambda *args: 0)


def test_reworded_and_new_bullets_stay(project):
    notes = {**EMPTY, 'Features': ['- Adds improved automatic releases.'], 'Security': ['- Fix a security issue.']}
    github, _ = released_branch(project, notes)
    assert release.clean_local_changelog(project, github, lambda *args: 0)
    assert release.draft_sections((project / 'CHANGELOG.md').read_text(encoding='utf-8')) == notes


def test_the_cleanup_needs_the_stable_source_in_the_branch(project):
    github, text = released_branch(project)
    with pytest.raises(ValueError, match='latest stable source'):
        release.clean_local_changelog(project, github, lambda *args: 1)
    assert (project / 'CHANGELOG.md').read_bytes().decode('utf-8').replace('\r\n', '\n') == text


def test_old_bullets_stay_excluded_after_later_stable_source_drafts_are_cleaned(project):
    github, _ = released_branch(project)
    release.clean_local_changelog(project, github, lambda *args: 0)
    repository, cleaned_source = github.github, 'd'*40
    repository.files[cleaned_source, 'CHANGELOG.md'] = (project/'CHANGELOG.md').read_text(encoding='utf-8')
    repository.files[cleaned_source, release.MANIFEST] = '{"version":"0.0.0"}'
    repository.commits[cleaned_source] = {'sha': cleaned_source, 'tree': {'sha': '2'*40}, 'parents': []}
    release.publish_build(repository, plan(project, repository, 'stable', source=cleaned_source, bump='patch'))
    next_notes = {**NOTES, 'Bugfixes': ['- Another new fix.']}
    (project/'CHANGELOG.md').write_text('## New Version\n\n'+release.render_notes(next_notes), encoding='utf-8')
    next_plan = plan(project, repository, 'stable', source='f'*40, bump='patch')
    assert next_plan['version'] == '0.20.2'
    assert 'automatic releases' not in next_plan['notes']
    assert 'Another new fix' in next_plan['notes']
