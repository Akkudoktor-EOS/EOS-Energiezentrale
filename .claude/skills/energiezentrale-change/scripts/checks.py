"""Select and run the checks a change needs; print one line per check and only failure details.

Usage (project interpreter, from the repository root):
    python .claude/skills/energiezentrale-change/scripts/checks.py            # show plan + consistency
    python .claude/skills/energiezentrale-change/scripts/checks.py --run      # also run the checks
    python .claude/skills/energiezentrale-change/scripts/checks.py --run --all --base origin/main

pytest runs the tests of the changed areas (changed test files, tests/energy/<area> for
energy/<area> and the folders of AREA_TESTS, tests/integration for the HA layer, tests/tooling
for tools/, and the tests of documentation, texts, workflows and the frontend changed along with
the code), without coverage. The full suite with coverage, as in the CI, runs with --all or when
a change cannot be narrowed down (energy/sdk, model, control, adapters, eos, views and
measurements, conftest.py, tests/helpers, tests/fixtures, pyproject.toml, uv.lock, pytest.ini, other Python
files). The CI runs the full suite on every push anyway.
"""
import argparse
import json
import posixpath
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if ROOT.drive[:1].islower():  # Vitest on Windows needs an upper-case drive letter
    ROOT = Path(ROOT.drive.upper() + str(ROOT)[len(ROOT.drive):])
PY = sys.executable
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
INTEGRATION = 'custom_components/eos_energiezentrale'
DOC_ONLY = re.compile(r'(\.md$|^docs/|^\.claude/|^LICENSE|^NOTICE)')


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True, encoding='utf-8').stdout


def changed(base):
    # Without rename detection a moved file counts at its old place as well.
    names = set(git('diff', '--name-only', '--no-renames', f'{base}...HEAD').split())
    names |= set(git('diff', '--name-only', '--no-renames', 'HEAD').split())
    names |= set(git('ls-files', '--others', '--exclude-standard').split())
    return sorted(names)


# Used by the tests of other areas as well: a fault there shows outside the tests of its own area.
FULL_SUITE = re.compile(r'(^|/)conftest\.py$|^tests/(helpers|fixtures)/|^(pyproject\.toml|uv\.lock|pytest\.ini)$|'
                        rf'^{INTEGRATION}/energy/(sdk|model|control|adapters|eos|views|measurements)/.*\.py$')
# Folders besides tests/energy/<area> that run code of the area its own tests do not reach
# (measured with the coverage per test folder).
AREA_TESTS = {
    'accounting': ('tests/energy/eos', 'tests/energy/views', 'tests/integration'),
    'plugins': ('tests/energy/control', 'tests/integration'),
    'vehicles': ('tests/energy/control',),
    'whatif': ('tests/energy/views',),
}
TEST_FILE = re.compile(r'^tests/(.*/)?(test_[^/]*|[^/]*_test)\.py$')


# Files without Python that have tests of their own.
OTHER_TESTS = (
    (re.compile(r'^docs/|^README'), ('tests/tooling/test_docs.py',)),
    (re.compile(r'^\.github/workflows/'), ('tests/tooling',)),
    (re.compile(r'^\.claude/skills/energiezentrale-change/scripts/'), ('tests/tooling/test_change_checks.py',)),
    (re.compile(rf'^{INTEGRATION}/(energy/i18n/|translations/|strings\.json$)'),
     ('tests/energy/plugins/test_plugin_translations.py', 'tests/energy/views', 'tests/integration')),
    # Python tests that read the source of the panel.
    (re.compile(r'^frontend/src/'),
     ('tests/energy/views/test_localization.py', 'tests/energy/views/test_forecast_facts.py',
      'tests/integration/test_websocket_api.py')),
)


def pytest_targets(files):
    """Test paths for the changed files; None if the change cannot be narrowed down."""
    targets = set()
    for name in files:
        if FULL_SUITE.search(name):
            return None
        for pattern, tests in OTHER_TESTS:
            if pattern.search(name):
                targets.update(tests)
        if DOC_ONLY.search(name) or not name.endswith('.py'):
            continue
        if TEST_FILE.match(name):
            if (ROOT / name).exists():
                targets.add(name)
            continue
        area = re.match(rf'{INTEGRATION}/energy/([^/]+)/', name)
        if area and (ROOT / 'tests/energy' / area.group(1)).is_dir():
            targets.update((f'tests/energy/{area.group(1)}', *AREA_TESTS.get(area.group(1), ())))
        elif name.startswith(f'{INTEGRATION}/') and not name.startswith(f'{INTEGRATION}/energy/'):
            targets.add('tests/integration')
        elif name.startswith('tools/'):
            targets.add('tests/tooling')
        else:
            return None
        if name.startswith(f'{INTEGRATION}/'):
            # Import rules between the layers (energy/ stays free of HA).
            targets.add('tests/tooling/test_architecture.py')
    return sorted(targets)


def plan(files, everything):
    def any_(pattern):
        return everything or any(re.search(pattern, f) for f in files)
    python = any_(r'\.py$|^pyproject\.toml$|^uv\.lock$|^pytest\.ini$|^ruff\.toml$|^mypy\.ini$')
    backend = any_(rf'^{INTEGRATION}/.*\.py$|^{INTEGRATION}/energy/i18n/')
    npm = shutil.which('npm') or 'npm'
    head = git('rev-parse', 'HEAD').strip()
    checks = [
        ('HACS metadata', [PY, 'tools/validate_hacs_metadata.py'], ROOT),
        ('release metadata', [PY, 'tools/release.py', 'validate', '--check-local-tag', '--commit', head], ROOT),
        ('whitespace', ['git', 'diff', '--check', 'HEAD'], ROOT),
    ]
    targets = None if everything else pytest_targets(files)
    if targets is None:
        checks.append(('pytest (full suite)', [PY, '-m', 'pytest', '-q', '-n', 'auto', '-p', 'no:cacheprovider',
                                               '--cov=custom_components.eos_energiezentrale', '--cov-branch',
                                               '--cov-report=term'], ROOT))
    elif targets:
        checks.append(('pytest (changed areas)', [PY, '-m', 'pytest', '-q', '-n', 'auto', '-p', 'no:cacheprovider',
                                                  '--no-cov', *targets], ROOT))
    if python:
        checks += [
            ('ruff', [PY, '-m', 'ruff', 'check', 'custom_components', 'tools'], ROOT),
            ('mypy', [PY, '-m', 'mypy'], ROOT),
            ('bandit', [PY, '-m', 'bandit', '-q', '-r', 'custom_components', 'tools', '-ll'], ROOT),
        ]
    if any_(r'^(pyproject\.toml|uv\.lock)$'):
        uv, exported = shutil.which('uv') or 'uv', '.security-results/requirements.txt'
        checks += [
            ('uv.lock (network)', [uv, 'lock', '--check'], ROOT),
            ('uv export', [uv, 'export', '--locked', '--all-groups', '--no-emit-project', '--quiet',
                           '--output-file', exported], ROOT),
            ('pip-audit (network)', [PY, '-m', 'pip_audit', '-r', exported, '--require-hashes', '--disable-pip',
                                     '--strict'], ROOT),
        ]
    # tests/js/release_workflow.test.cjs also checks the CI workflow.
    if backend or any_(r'panel/web/.*\.js$|^tests/js/|^tools/.*\.cjs$|^\.github/workflows/'):
        checks += [
            ('node --check', ['node', '--check', f'{INTEGRATION}/panel/web/loader.js'], ROOT),
            ('node --check panel', ['node', '--check', f'{INTEGRATION}/panel/web/panel.js'], ROOT),
            ('node --test', ['node', '--test', *sorted(str(p.relative_to(ROOT)) for p in
                                                   (ROOT / 'tests/js').glob('*.test.cjs'))], ROOT),
        ]
    if backend or any_(r'^frontend/'):
        front = ROOT / 'frontend'
        if any_(r'^frontend/package(-lock)?\.json$') or not (front / 'node_modules').exists():
            checks.append(('npm ci', [npm, 'ci', '--ignore-scripts'], front))
        checks += [
            ('typecheck', [npm, 'run', 'typecheck'], front),
            ('vitest', [npm, 'test'], front),
            ('build', [npm, 'run', 'build'], front),
        ]
        if any_(r'^frontend/package(-lock)?\.json$'):
            checks.append(('npm audit (network)', [npm, 'audit', '--audit-level=moderate'], front))
    return checks


SUMMARY = re.compile(r'(\d+ passed|All checks passed|no issues found|\d+ failed|^ℹ (pass|fail) \d+|Tests +\d+ passed|checked|built in|'
                     r'found \d+ vuln)')


def summary(output):
    found = [line.strip() for line in output.splitlines() if SUMMARY.search(line.strip())]
    return ' | '.join(found[-2:])[:160]


def failure(output):
    """Only the part of a failed check's output that explains the failure."""
    lines = output.splitlines()
    for marker in ('short test summary info', '# fail', 'FAIL ', 'error TS', 'ERR!'):
        hits = [index for index, line in enumerate(lines) if marker in line]
        if hits:
            start = hits[0] if marker == 'short test summary info' else max(0, hits[0] - 5)
            return '\n'.join(lines[start:start + 30])
    return '\n'.join(lines[-30:])


def run(checks):
    failed = 0
    for label, command, cwd in checks:
        started = time.monotonic()
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding='utf-8',
                                errors='replace')
        took = time.monotonic() - started
        output = result.stdout + result.stderr
        if result.returncode == 0:
            print(f'OK   {label} ({took:.0f}s) {summary(output)}')
        else:
            failed += 1
            print(f'FAIL {label} ({took:.0f}s)')
            print(failure(output))
    return failed


def flat(value, prefix=''):
    if isinstance(value, dict):
        keys = set()
        for key, item in value.items():
            keys |= flat(item, f'{prefix}{key}.')
        return keys
    return {prefix.rstrip('.')}


def consistency(files):
    """Cheap repository rules that the CI does not check; returns warnings."""
    warnings = []
    for directory in (f'{INTEGRATION}/energy/i18n', f'{INTEGRATION}/translations'):
        en = flat(json.loads((ROOT / directory / 'en.json').read_text(encoding='utf-8')))
        for lang in ('de', 'es'):
            other = flat(json.loads((ROOT / directory / f'{lang}.json').read_text(encoding='utf-8')))
            if other != en:
                warnings.append(f'{directory}: {lang}/en keys differ ({len(other - en)} only {lang}, {len(en - other)} only en)')
    strings = flat(json.loads((ROOT / INTEGRATION / 'strings.json').read_text(encoding='utf-8')))
    english = flat(json.loads((ROOT / INTEGRATION / 'translations/en.json').read_text(encoding='utf-8')))
    if strings != english:
        warnings.append('strings.json and translations/en.json have different keys')
    for name in git('ls-files', '*.md').split():
        if name.startswith('frontend/node_modules') or not (ROOT / name).exists():
            continue
        for match in re.finditer(r'\]\(([^)\s]+)\)', (ROOT / name).read_text(encoding='utf-8')):
            target = match.group(1)
            if re.match(r'^[a-z]+:', target) or target.startswith('#'):
                continue
            path = posixpath.normpath(posixpath.join(posixpath.dirname(name), target.split('#')[0]))
            if not (ROOT / path).exists():
                warnings.append(f'{name}: broken link {target}')
    code = [f for f in files if not DOC_ONLY.search(f)]
    if code and not any(f.startswith('changelog.d/') for f in files):
        warnings.append('code/CI/dependencies changed but changelog.d/ has no new entry')
    if any(f.startswith(f'{INTEGRATION}/energy/plugins/') for f in files) and 'docs/PLUGINS.md' not in files:
        warnings.append('plugins changed: check docs/PLUGINS.md and translations')
    if any(f.startswith('.github/workflows/') for f in files):
        warnings.append('workflow changed: CI-only checks (hassfest, HACS, Trivy, CodeQL, SARIF) run on push')
    return warnings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base', default='origin/main')
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--all', action='store_true',
                        help='run every check regardless of the diff, pytest as the full suite (as the CI)')
    args = parser.parse_args()
    files = changed(args.base)
    print(f'{len(files)} changed files against {args.base}')
    for warning in consistency(files):
        print(f'WARN {warning}')
    checks = plan(files, args.all)
    if not args.run:
        for label, command, cwd in checks:
            print(f'PLAN {label}: {" ".join(command[1:] if command[0] == PY else command)}')
        return 0
    return 1 if run(checks) else 0


if __name__ == '__main__':
    sys.exit(main())
