"""Read-time validation of the evidence behind managed instructions."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ._platform import is_linked, system_canonical
from .alignment import preserves_instruction
from .drawer import _parse_frontmatter, drawer_root
from .reports import snapshot

_SOURCE_HEADER = '# Reviewed sources and findings\n'
_ORIGINAL_MARKER = 'For citations and limitations: `references/sources.md`.'
_MERGE = re.compile(r'^Canonical skill consolidated from `([a-z0-9-]+)` and `([a-z0-9-]+)`\.$', re.M)
_ROUTE = re.compile(r'^- For `([a-z0-9-]+)` workflows: open `references/\1/SKILL.md`\.$', re.M)
_FINDING = {'technique': r't[1-9][0-9]*', 'project': r'p[1-9][0-9]*'}


def _object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate evidence key')
    return result


def _load(text: str):
    return json.loads(text, object_pairs_hook=_object)


def _plain_file(path: Path) -> bool:
    path.resolve(strict=True)  # missing files still raise FileNotFoundError
    return path.is_absolute() and not is_linked(path) and path.is_file()


def _ledger(text: str, *, synthesis: bool) -> tuple[dict, list[dict], list[dict]]:
    data = _load(text.partition('```json\n')[2].rpartition('\n```')[0])
    sources, rows = data['sources'], data['findings']
    if not isinstance(sources, list) or not sources or not isinstance(rows, list) or not rows:
        raise ValueError('empty evidence ledger')
    by_id = {src['id']: src for src in sources}
    if len(by_id) != len(sources) or set(by_id) != {row['source_id'] for row in rows}:
        raise ValueError('unbound evidence sources')
    for key in by_id:
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_:-]{0,127}', key):
            raise ValueError('invalid report ID')
    seen = set()
    for row in rows:
        kind = row['kind']
        key = row['source_id'], row['finding_id']
        if (key in seen or not re.fullmatch(_FINDING[kind], key[1])
                or not all(isinstance(row[k], str) and row[k] for k in ('title', 'detail', 'fingerprint', 'reason'))
                or not isinstance(row['evidence'], dict)):
            raise ValueError('invalid finding')
        seen.add(key)
    decisions = []
    if synthesis:
        decisions = data['decisions']
        if not isinstance(decisions, list):
            raise ValueError('invalid synthesis decisions')
        for row, decision in zip(rows, decisions, strict=True):
            allowed = {'reference'} if row['kind'] == 'project' else {'hold', 'add', 'covered'}
            action = decision['action']
            if (decision['finding'] != f"{row['source_id']}#{row['finding_id']}"
                    or action not in allowed or not isinstance(decision['reason'], str)
                    or not decision['reason'].strip() or (decision.keys() - {'finding', 'action', 'reason', 'text'})
                    or ('text' in decision and (action != 'add' or not isinstance(decision['text'], str)
                                               or not decision['text'].strip()))):
                raise ValueError('invalid synthesis decision')
    elif 'decisions' in data:
        raise ValueError('unexpected original decisions')
    return by_id, rows, decisions


class _Evidence:
    """One operation's report projection cache; missing reports aren't cached across prompts."""

    def __init__(self, state: Path):
        self.state = state.absolute()
        self.reports: dict[str, dict | None] = {}

    def _report(self, source: str) -> dict | None:
        if source not in self.reports:
            path = self.state / 'posts' / source / 'report.json'
            value = None
            try:
                if _plain_file(path):
                    raw = _load(path.read_text(encoding='utf-8'))
                    if raw['id'] == source:
                        value = snapshot(raw)
            except (OSError, RuntimeError, ImportError, ValueError, TypeError, KeyError, AttributeError,
                    IndexError, StopIteration):
                pass
            self.reports[source] = value
        return self.reports[source]

    def _supported(self, row: dict, source: dict) -> bool:
        report = self._report(row['source_id'])
        return (report is not None and report['source'].get('url') == source.get('url')
                and row in report['findings'])

    def _guide(self, guide: Path) -> tuple[str, bool]:
        if not _plain_file(guide):
            raise ValueError('not a regular local guide')
        raw = guide.read_text(encoding='utf-8')
        fm, body = _parse_frontmatter(raw)
        refs = guide.parent / 'references'
        if refs.is_symlink():
            raise ValueError('linked evidence directory')
        originals, synthesis = refs / 'sources.md', refs / 'synthesis.md'
        source_text = ''
        if originals.exists() or originals.is_symlink():
            if not _plain_file(originals):
                raise ValueError('not a regular sources ledger')
            source_text = originals.read_text(encoding='utf-8')
        bound = _ORIGINAL_MARKER in body or source_text.startswith(_SOURCE_HEADER)
        if bound:
            sources, rows, _ = _ledger(source_text, synthesis=False)
            if not isinstance(fm.get('sources'), list) or set(fm['sources']) != sources.keys():
                raise ValueError('original sources do not match guide')
            alternatives: dict[str, list[dict]] = {}
            for row in rows:
                if row['kind'] == 'technique':
                    alternatives.setdefault(row['detail'], []).append(row)
            if not alternatives:
                raise ValueError('original ledger has no instructions')
            for index, (detail, group) in enumerate(alternatives.items(), 1):
                if not any(self._supported(row, sources[row['source_id']]) for row in group):
                    raise ValueError('original instruction unsupported')
                title = group[0]['title']
                step = f'{index}. **{title}** — {detail}'
                if f'\n{step}\n' not in f'\n{body}\n':
                    pointer = f'{index}. {title}: read `references/step-{index}.md` before this step.'
                    offloaded = refs / f'step-{index}.md'
                    if (f'\n{pointer}\n' not in f'\n{body}\n' or not _plain_file(offloaded)
                            or offloaded.read_text(encoding='utf-8') != step + '\n'):
                        raise ValueError('original instruction text changed')
        added = []
        if synthesis.exists() or synthesis.is_symlink():
            if not _plain_file(synthesis):
                raise ValueError('not a regular synthesis ledger')
            sources, rows, decisions = _ledger(synthesis.read_text(encoding='utf-8'), synthesis=True)
            if set(sources).intersection(fm.get('sources') or ()):
                raise ValueError('synthesis overlaps original sources')
            for row, decision in zip(rows, decisions, strict=True):
                if decision['action'] == 'add':
                    text = decision.get('text', row['detail'])
                    if (not self._supported(row, sources[row['source_id']])
                            or not preserves_instruction(row['detail'], text)):
                        raise ValueError('reviewed addition unsupported')
                    added.append(f'- {text}')
        if added:
            _, header, reviewed = body.partition('\n## Reviewed additions\n')
            lines = iter(reviewed.splitlines())
            if not header or not all(any(preserves_instruction(expected, line) for line in lines)
                                     for expected in added):
                raise ValueError('reviewed instruction text changed')
        elif ('\n## Reviewed additions\n' in body or
              'Check `references/synthesis.md` for source limitations' in body):
            raise ValueError('unrecorded reviewed additions')
        if merged := _MERGE.search(body):
            branches = merged.groups()
            if len(set(branches)) != 2 or tuple(_ROUTE.findall(body)) != branches:
                raise ValueError('invalid merge routes')
            for branch in branches:
                self._guide(refs / branch / 'SKILL.md')
            bound = True
        elif _ROUTE.search(body):
            raise ValueError('missing merge provenance')
        return raw, bound or bool(added)

    def read(self, guide: Path) -> tuple[str, bool] | None:
        """Return current raw text and whether delivery is evidence-bound."""
        try:
            guide = system_canonical(guide)
            relative = guide.relative_to(system_canonical(drawer_root(self.state) / 'drawers'))
            if len(relative.parts) != 4 or relative.name != 'SKILL.md' or '..' in relative.parts:
                return None
            return self._guide(guide)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            return None


def current(state: Path, guide: Path) -> bool:
    """Whether the managed guide can still deliver its instructions."""
    return _Evidence(state).read(guide) is not None


def staged_current(state: Path, guide: Path) -> bool:
    """Validate evidence only after staging has verified the ticket and bundle."""
    guide = system_canonical(guide)
    base = system_canonical(state)
    try:
        relative = guide.relative_to(base)
        if (len(relative.parts) != 4 or relative.name != 'SKILL.md'
                or '..' in relative.parts or relative.parts[0] not in {'skill-proposals', 'skill-sources'}):
            return False
        _Evidence(state)._guide(guide)
        return True
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return False
