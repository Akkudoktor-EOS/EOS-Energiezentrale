"""Shared test helpers (release); no tests are defined here."""
import base64
from copy import deepcopy
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from tools import release

from helpers.common import temporary_project_directory


BASE, SOURCE = 'b'*40, 'a'*40


EMPTY = {key:[] for key in release.SECTIONS}


NOTES = {**EMPTY, 'Features':['- Adds automatic releases.']}


DRAFT = '# Changelog\n\n## New Version\n\n'+release.render_notes(NOTES)+'\n## 0.19.0 - 2026-11-16\n\n'+release.render_notes(EMPTY)


class Repository:
    def __init__(self):
        self.files = {(SOURCE,'CHANGELOG.md'):DRAFT, (SOURCE,release.MANIFEST):'{"version":"0.0.0","requirements":["example==1"]}',
                      (BASE,'CHANGELOG.md'):'# Changelog\n\n## 0.19.0 - 2026-11-16\n\n'+release.render_notes(EMPTY)}
        self.commits = {value:{'sha':value,'tree':{'sha':'1'*40},'parents':[]} for value in (SOURCE,BASE)}
        self.tags = {'v0.19.0':BASE}
        self.releases = [{'tag_name':'v0.19.0','draft':False,'prerelease':False,'body':'old notes'}]
        self.writes = []
        self.trees = {}
        self.comparison = 'ahead'
        self.comparison_commits = []

    def tag_commit(self, tag):
        return self.tags.get(tag)

    def request(self, path, method='GET', data=None):
        if method != 'GET':
            self.writes.append((path,deepcopy(data)))
        if path == '/releases/latest':
            return next((row for row in reversed(self.releases) if not row['prerelease']),None)
        if path.startswith('/contents/'):
            parsed=urlsplit(path);ref=parse_qs(parsed.query)['ref'][0]
            path=unquote(parsed.path.removeprefix('/contents/'))
            names=[name.removeprefix(path+'/') for commit,name in self.files if commit==ref and name.startswith(path+'/')]
            if names:
                return [{'type':'file','name':name} for name in sorted(names)]
            value=self.files.get((ref,path))
            return {'type':'file','encoding':'base64','content':base64.b64encode(value.encode()).decode()} if value is not None else None
        if path.startswith('/compare/'):
            page = int(parse_qs(urlsplit(path).query).get('page', ['1'])[0])
            return {'status':self.comparison, 'commits':self.comparison_commits[(page-1)*100:page*100]}
        if path == '/git/matching-refs/tags/v':
            return [{'ref':'refs/tags/'+tag,'object':{'sha':sha,'type':'commit'}} for tag,sha in self.tags.items()]
        if path == '/git/trees':
            sha=f'{len(self.trees)+100:040x}';self.trees[sha]=data
            return {'sha':sha}
        if path == '/git/commits' and method == 'POST':
            sha=f'{len(self.commits)+200:040x}'
            self.commits[sha]={'sha':sha,'parents':[{'sha':value} for value in data['parents']], 'tree':{'sha':data['tree']}}
            for (ref, path), content in list(self.files.items()):
                if ref == data['parents'][0]:
                    self.files[sha, path] = content
            for item in self.trees[data['tree']]['tree']:
                self.files[sha,item['path']]=item['content']
            return self.commits[sha]
        if path.startswith('/git/commits/'):
            return self.commits[path.rsplit('/',1)[1]]
        if path == '/git/refs':
            assert data['ref'].startswith('refs/tags/')
            self.tags[data['ref'].removeprefix('refs/tags/')]=data['sha']
            return {}
        if path.startswith('/releases/tags/'):
            return next((row for row in self.releases if row['tag_name']==path.rsplit('/',1)[1]),None)
        if path == '/releases' and method == 'POST':
            self.releases.append(data);return data
        raise AssertionError((path,method,data))


@pytest.fixture
def project():
    with temporary_project_directory() as root:
        path=root/release.MANIFEST;path.parent.mkdir(parents=True)
        path.write_text('{"version":"0.0.0"}',encoding='utf-8')
        (root/'CHANGELOG.md').write_text(DRAFT,encoding='utf-8')
        yield root


def plan(root, github, channel='dev', build='123', source=SOURCE, bump='minor'):
    # The draft's feature is released as a chosen minor step (0.19.0 -> 0.20.0); the default
    # step patch is covered by its own tests.
    return release.build_plan(root,github,source,channel,build if channel != 'stable' else None,
                              'feature/releases' if channel=='dev' else 'main',today='2026-11-17',bump=bump)
