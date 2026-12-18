"""A reviewer picks exactly one release choice per push run; the others end with the run."""
from pathlib import Path

import pytest
import yaml

from tools import release

ROOT = Path(__file__).resolve().parents[2]
OWN = 'Release choice: stable release vX.Y.Z'
RC = 'Release choice: release candidate vX.Y.ZrcN'
NONE = 'Release choice: no release'


class Jobs:
    def __init__(self, jobs):
        self.jobs = jobs
        self.paths = []

    def request(self, path, method='GET', data=None):
        self.paths.append((method, path))
        return {'jobs': self.jobs}


def job(name, status, steps=()):
    return {'name': name, 'status': status, 'steps': [{'name': step} for step in steps]}


def test_waiting_and_rejected_choices_leave_the_approved_one_free():
    github = Jobs([job('Tests', 'completed', ['Run']), job(OWN, 'in_progress', ['Set up job']),
                   job(RC, 'waiting'), job(NONE, 'completed')])
    assert release.started_choice(github, '42', OWN) is None
    assert github.paths == [('GET', '/actions/runs/42/jobs?per_page=100')]


@pytest.mark.parametrize('other', [job(RC, 'in_progress', ['Set up job']), job(NONE, 'completed', ['Set up job'])],
                         ids=['running', 'finished'])
def test_a_second_choice_of_the_same_run_stops(other):
    github = Jobs([job(OWN, 'in_progress', ['Set up job']), other])
    assert release.started_choice(github, '42', OWN) == other['name']


@pytest.mark.parametrize('run,own,jobs', [
    ('x', OWN, [job(OWN, 'in_progress')]),
    ('42', 'Publish', [job('Publish', 'in_progress')]),
    ('42', OWN, [job(RC, 'waiting')]),
    ('42', OWN, None),
], ids=['run_id', 'foreign_name', 'own_job_missing', 'unreadable'])
def test_an_unverifiable_choice_stops(run, own, jobs):
    github = Jobs(jobs)
    with pytest.raises(ValueError):
        release.started_choice(github, run, own)


def test_each_choice_waits_in_its_own_protected_environment_and_ends_the_run():
    jobs = yaml.safe_load((ROOT/'.github/workflows/ci.yml').read_text(encoding='utf-8'))['jobs']
    publish, skip = jobs['publish'], jobs['no_release']
    matrix = publish['strategy']['matrix']['include']
    # main offers stable and rc, working branches a development build; both also no release.
    for choice in ('"channel":"stable","environment":"release"', '"channel":"rc","environment":"release-candidate"',
                   '"channel":"dev","environment":"release-dev"'):
        assert choice in matrix
    assert publish['strategy']['fail-fast'] is False
    assert publish['environment'] == '${{ matrix.environment }}' and skip['environment'] == 'no-release'
    assert publish['permissions'] == {'contents': 'write', 'actions': 'write'}
    assert skip['permissions'] == {'contents': 'read', 'actions': 'write'}
    # Sibling choices never share a concurrency group, or one would cancel the other.
    assert publish['concurrency']['group'] == 'publish-${{ github.ref }}-${{ matrix.channel }}'
    assert skip['concurrency']['group'] == 'publish-${{ github.ref }}-none'
    for key, choice in (('publish', publish), ('no_release', skip)):
        assert choice['needs'] == 'required' and choice['if'] == publish['if'], key
        assert choice['name'].startswith(release.CHOICE_PREFIX), key
        assert choice['steps'][0]['with']['persist-credentials'] is False, key
        guard = next(step for step in choice['steps'] if step.get('name', '').startswith('Require'))
        assert 'require-reviewers' in guard['run'] and 'claim-choice' in guard['run'], key
        assert choice['steps'].index(guard) == 2, key
        assert choice['steps'][-1]['run'] == 'gh api -X POST "repos/$REPOSITORY/actions/runs/$RUN/cancel"', key
    assert publish['steps'][2]['env']['JOB'] == publish['name']
    assert '--channel "$CHANNEL" --build "$BUILD"' in publish['steps'][-2]['run']
    assert publish['steps'][-2]['env']['CHANNEL'] == '${{ matrix.channel }}'
    assert not any('publish' in step.get('run', '') for step in skip['steps'])
    assert "'stable' || 'dev'" in jobs['release_metadata']['steps'][-1]['env']['CHANNEL']
