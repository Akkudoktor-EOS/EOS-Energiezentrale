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


def job(name, status, steps=(), conclusion=None):
    return {'name': name, 'status': status, 'conclusion': conclusion, 'steps': [{'name': step} for step in steps]}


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


def test_no_release_ends_a_run_whose_publication_failed():
    failed = job(OWN, 'completed', ['Set up job', 'Publish'], 'failure')
    github = Jobs([failed, job(NONE, 'in_progress', ['Set up job']), job(RC, 'waiting')])
    assert release.started_choice(github, '42', NONE, after_failure=True) is None
    # Without the option, e.g. for another publication, the failed choice still blocks.
    assert release.started_choice(github, '42', NONE) == OWN


@pytest.mark.parametrize('other', [job(OWN, 'completed', ['Set up job'], 'success'),
                                   job(OWN, 'in_progress', ['Set up job'])], ids=['published', 'running'])
def test_no_release_never_follows_a_successful_or_running_choice(other):
    github = Jobs([other, job(NONE, 'in_progress', ['Set up job'])])
    assert release.started_choice(github, '42', NONE, after_failure=True) == OWN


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
        last = choice['steps'][-1]['run'].strip().splitlines()
        assert last[-1] == 'gh api -X POST "repos/$REPOSITORY/actions/runs/$RUN/cancel"', key
        # The run summary names the result even when the cancellation marks this job.
        assert last[0].endswith('>> "$GITHUB_STEP_SUMMARY"'), key
    assert publish['steps'][2]['env']['JOB'] == publish['name']
    assert '--after-failure' in skip['steps'][2]['run'] and '--after-failure' not in publish['steps'][2]['run']
    assert '--channel "$CHANNEL" --build "$BUILD"' in publish['steps'][-2]['run']
    assert publish['steps'][-2]['env']['CHANNEL'] == '${{ matrix.channel }}'
    assert publish['steps'][-2]['id'] == 'publish'
    assert publish['steps'][-1]['env']['TAG'] == '${{ steps.publish.outputs.tag }}'
    assert not any('publish' in step.get('run', '') for step in skip['steps'])
    assert "'stable' || 'dev'" in jobs['release_metadata']['steps'][-1]['env']['CHANNEL']


def test_the_write_token_job_publishes_the_build_of_the_read_only_frontend_job():
    workflow = yaml.safe_load((ROOT/'.github/workflows/ci.yml').read_text(encoding='utf-8'))
    jobs = workflow['jobs']
    frontend, publish = jobs['frontend'], jobs['publish']
    assert 'permissions' not in frontend and workflow['permissions'] == {'contents': 'read'}
    upload = next(step for step in frontend['steps'] if step.get('uses', '').startswith('actions/upload-artifact@'))
    assert frontend['steps'].index(upload) == len(frontend['steps']) - 1
    assert upload['if'] == "github.event_name == 'push'"
    assert upload['with']['name'] == 'release-bundle' and upload['with']['if-no-files-found'] == 'error'
    assert upload['with']['path'].rstrip('/') == release.BUNDLE_DIR
    # Approval may take GitHub's full waiting period of 30 days.
    assert upload['with']['retention-days'] > 30
    # No package manager or build runs next to the write token.
    assert not any(word in step.get('run', '') + step.get('uses', '')
                   for step in publish['steps'] for word in ('npm', 'setup-node', 'vite'))
    download = next(step for step in publish['steps'] if step.get('uses', '').startswith('actions/download-artifact@'))
    assert download['with'] == {'name': 'release-bundle', 'path': '${{ runner.temp }}/release-bundle'}
    steps = publish['steps']
    assert steps.index(download) == len(steps) - 3
    assert '--bundle-dir "$RUNNER_TEMP/release-bundle"' in steps[-2]['run']


def test_waiting_release_choices_on_main_never_hold_back_later_runs():
    concurrency = yaml.safe_load((ROOT/'.github/workflows/ci.yml').read_text(encoding='utf-8'))['concurrency']
    assert concurrency['group'] == ("ci-${{ github.workflow }}-${{ github.event_name }}-"
                                    "${{ github.ref == 'refs/heads/main' && github.run_id || github.ref }}")
    assert concurrency['cancel-in-progress'] == "${{ github.ref != 'refs/heads/main' }}"


@pytest.mark.parametrize('name', ['ci.yml', 'codeql.yml'])
def test_workflow_scripts_receive_expressions_only_through_the_environment(name):
    # An expression in run: is pasted into the shell script before it runs (template injection).
    jobs = yaml.safe_load((ROOT/'.github/workflows'/name).read_text(encoding='utf-8'))['jobs']
    for key, job in jobs.items():
        for step in job.get('steps', []):
            assert '${{' not in step.get('run', ''), (key, step.get('name'))
