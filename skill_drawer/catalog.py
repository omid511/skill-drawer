"""Read-only discovery of public skill sources; local skills never leave this module."""

from __future__ import annotations

import json
import re
from time import monotonic
from urllib.parse import urlencode

from . import package_sources
from .drawer import SkillRecord, _jaccard, _terms

_TIMEOUT = 10
_MAX_BYTES = 2 * 1024 * 1024
_MAX_RESULTS = 100
_OWNER = re.compile(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?')
_REPO = re.compile(r'[a-zA-Z0-9_.-]{1,100}')
_SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')


def _slug(value):
    return isinstance(value, str) and len(value) <= 128 and _SLUG.fullmatch(value) is not None


def _source(value):
    if not isinstance(value, str):
        return None
    owner, _, repo = value.partition('/')
    if _OWNER.fullmatch(owner) and _REPO.fullmatch(repo) and repo not in ('.', '..'):
        return value.lower()
    return None


def _fetch(query, limit, catalog):
    github = catalog == 'github'
    if github:
        endpoint = 'https://api.github.com/search/repositories'
        params = {'q': f'{query} topic:agent-skills', 'per_page': limit}
    elif catalog == 'skills.sh':
        endpoint = 'https://skills.sh/api/search'
        params = {'q': query, 'limit': limit}
    else:
        raise ValueError(f'unknown catalog {catalog!r}; choose skills.sh or github')
    payload, _ = package_sources._download(
        f'{endpoint}?{urlencode(params)}', monotonic() + _TIMEOUT, _MAX_BYTES)
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'invalid {catalog} search response') from exc
    items = data.get('items' if github else 'skills') if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError(f'invalid {catalog} search response')

    rows = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        source = _source(item.get('full_name' if github else 'source'))
        if source is None:
            continue
        if github:
            name = source.partition('/')[2]
            url = f'https://github.com/{source}'
            installs = None
        else:
            name = item.get('skillId')
            if not _slug(name):
                continue
            url = f'https://skills.sh/{source}/{name}'
            count = item.get('installs')
            installs = count if type(count) is int and count >= 0 else None
        if url not in seen:
            seen.add(url)
            rows.append({'name': name, 'source': source, 'url': url, 'installs': installs})
    return rows, len(items) >= limit


def _guidance(rows, active, catalog):
    local = [(slug, _terms(slug), _terms(record.description)) for slug, record in active.items()]
    for row in rows:
        name = row['name']
        terms = _terms(name)
        related = []
        for slug, slug_terms, description_terms in local:
            if slug != name:
                score = max(_jaccard(terms, slug_terms), _jaccard(terms, description_terms))
                if score >= 0.30:
                    related.append((-score, slug))
        row['installed'] = catalog == 'skills.sh' and name in active
        row['overlap'] = [slug for _, slug in sorted(related)[:5]]
        if row['installed']:
            recommendation = 'An active skill already uses this slug; compare sources before replacing it.'
        elif related:
            recommendation = 'Review related active skills before adding another.'
        elif catalog == 'github':
            recommendation = 'Inspect the repository for SKILL.md; this is not a verified skill selector.'
        else:
            recommendation = 'No obvious local overlap; review the skill before adding it.'
        row['recommendation'] = recommendation
    return rows


def search(query: str, limit: int, active: dict[str, SkillRecord],
           catalog: str = 'skills.sh') -> list[dict]:
    """Return ranked source rows with local guidance; GitHub rows are repositories."""
    if not query.strip():
        raise ValueError('catalog query must not be empty')
    if not 1 <= limit <= _MAX_RESULTS:
        raise ValueError(f'catalog limit must be between 1 and {_MAX_RESULTS}')
    rows, _ = _fetch(query.strip(), limit, catalog)
    return _guidance(rows[:limit], active, catalog)


def resolve(name: str, active: dict[str, SkillRecord], catalog: str = 'skills.sh') -> dict:
    """Return one exact selectable slug, never an approximate or ambiguous match."""
    if catalog == 'github':
        raise ValueError('github is search-only; use skills.sh or an explicit source URL')
    if not _slug(name):
        raise ValueError('expected an exact skill slug (lowercase words separated by hyphens)')
    rows, truncated = _fetch(name, _MAX_RESULTS, catalog)
    matches = [row for row in rows if row['name'] == name]
    if len(matches) == 1 and not truncated:
        return _guidance(matches, active, catalog)[0]
    alternatives = ', '.join(row['url'] for row in (matches or rows)[:5])
    if len(matches) > 1:
        problem = f'ambiguous skill slug {name!r}'
    elif matches:
        problem = f'could not verify that skill slug {name!r} is unique in a full result page'
    else:
        problem = f'no exact skill slug {name!r} found'
    if alternatives:
        problem += f'; choose an explicit source URL: {alternatives}'
    else:
        problem += '; try a broader catalog search or provide an explicit source URL'
    raise ValueError(problem)
