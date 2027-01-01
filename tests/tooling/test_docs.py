"""User documentation: German and English pages stay in step, relative links resolve."""
import posixpath
import re

import pytest

from helpers.common import ROOT

DOCS = ROOT / 'docs'
PAGES = sorted({path.name for language in ('de', 'en') for path in (DOCS / language).glob('*.md')})
CHECKED = sorted(path.relative_to(ROOT).as_posix()
                 for path in (ROOT / 'README.md', ROOT / 'README.de.md', *DOCS.rglob('*.md')))
LINK = re.compile(r'\]\(([^)\s]+)\)|(?:src|srcset)="([^"]+)"')


def headings(path):
    """(level, text) of every heading outside code blocks."""
    found, fenced = [], False
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.lstrip().startswith('```'):
            fenced = not fenced
        elif not fenced and (match := re.match(r'(#+) (.*)', line)):
            found.append((len(match[1]), match[2].strip()))
    return found


def anchors(path):
    """Heading anchors as GitHub builds them; repeated headings get -1, -2, ..."""
    seen, found = {}, set()
    for _, text in headings(path):
        text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text).lower()
        slug = re.sub(r'[^\w\- ]', '', text).replace(' ', '-')
        found.add(f'{slug}-{seen[slug]}' if slug in seen else slug)
        seen[slug] = seen.get(slug, 0) + 1
    return found


def broken_links(name):
    broken = []
    for match in LINK.finditer((ROOT / name).read_text(encoding='utf-8')):
        target = match[1] or match[2]
        if re.match(r'[a-z]+:', target):
            continue
        file, _, anchor = target.partition('#')
        path = ROOT / (posixpath.normpath(posixpath.join(posixpath.dirname(name), file)) if file else name)
        if not path.exists() or anchor and path.suffix == '.md' and anchor not in anchors(path):
            broken.append(target)
    return broken


@pytest.mark.parametrize('page', PAGES)
def test_page_has_the_same_sections_in_both_languages(page):
    german, english = DOCS / 'de' / page, DOCS / 'en' / page
    assert german.exists() and english.exists(), f'{page} must exist in docs/de and docs/en'
    assert [level for level, _ in headings(german)] == [level for level, _ in headings(english)]


def test_landing_pages_have_the_same_sections():
    english, german = headings(ROOT / 'README.md'), headings(ROOT / 'README.de.md')
    assert [level for level, _ in english] == [level for level, _ in german]


@pytest.mark.parametrize('name', CHECKED)
def test_relative_links_and_anchors_resolve(name):
    assert broken_links(name) == []
