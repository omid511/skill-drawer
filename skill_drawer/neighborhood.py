"""Private derived instruction index for local review candidate selection."""

from __future__ import annotations

from collections import Counter, defaultdict
from hashlib import sha256
import json
from itertools import islice
from math import sqrt
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

from . import encoder, settings
from .drawer import SkillRecord, _terms, drawer_root
from .reports import stored_snapshots, synthesis_record

if TYPE_CHECKING:
    from numpy import ndarray

_LIMIT = 16
_SEMANTIC_MIN_HITS = 2
_SEMANTIC_RELATIVE_FLOOR = 2 / 3
_VECTOR_SIZE = 384
_HOT_VECTORS: dict[tuple[Path, str, str], ndarray] = {}
_GENERIC = frozenset('guide guidance example examples note notes step steps overview instructions information '
                     'general common ensure check verify avoid best practice practices instead first'.split())
_EXCLUSION = re.compile(
    r"(?:^|[.;:!?()\n]\s*|,\s*|\s+(?:but|and)\s+|\s+)"
    r"(?:do not use|don['’]t use|never use for|not (?:intended )?for|not when|avoid (?:using|when)|"
    r"skip when|excludes?|except(?: when| for)?|out of scope)\b",
    re.IGNORECASE,
)
_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
_HEADING = re.compile(r'^ {0,3}#{1,6}\s')


def _digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def _normalize(text: str) -> str:
    return ' '.join(text.split())


def _positive(text: str) -> str:
    match = _EXCLUSION.search(text)
    return text[:match.start()].rstrip() if match else text


def _concepts(text: str) -> set[str]:
    return _terms(text) - _GENERIC


def _prose_blocks(body: str):
    """Keep bounded exact prose blocks, not fenced or indented examples."""
    lines = []
    fence = ''
    for line in body.splitlines(keepends=True):
        plain = line.rstrip('\r\n')
        marker = _FENCE.match(plain)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ''
            continue
        if marker or not plain.strip() or plain.startswith(('    ', '\t')) or _HEADING.match(plain):
            if lines:
                yield ''.join(lines).rstrip('\r\n')[:1200]
                lines.clear()
            if marker:
                fence = marker[1]
            continue
        lines.append(line)
    if lines:
        yield ''.join(lines).rstrip('\r\n')[:1200]


class _Units:
    def __init__(self, origin: str):
        self.origin = origin
        self.rows: list[dict] = []
        self.occurrences: Counter[str] = Counter()

    def add(self, kind: str, original: str, *, origin: str | None = None, finding: str | None = None,
            fingerprint: str | None = None) -> None:
        normalized = _normalize(original)
        if not normalized:
            return
        content = _digest(normalized)
        if finding is None:
            key = f'{kind}:{content}'
            self.occurrences[key] += 1
            finding = f'{key}:{self.occurrences[key]}'
        self.rows.append(dict(kind=kind, origin_id=origin or self.origin, finding_id=finding, order=len(self.rows),
                              instruction=original, normalized=normalized,
                              fingerprint=fingerprint or content, terms=sorted(_concepts(normalized))))

    def admit(self, row: dict, *, origin: str | None = None) -> None:
        finding = row.get('finding_id') or row.get('id')
        if row.get('kind') == 'technique' and isinstance(finding, str) and isinstance(row.get('detail'), str):
            self.add('instruction', row['detail'], origin=origin, finding=finding, fingerprint=row.get('fingerprint'))


def _units(rec: SkillRecord, *, origin: str | None = None) -> list[dict]:
    units = _Units(origin or f'guide:{rec.slug}')
    units.add('description', _positive(rec.description))
    originals = stored_snapshots(rec.path)
    for source, entry in originals.items():
        for row in entry['findings']:
            units.admit(row, origin=source)
    ledger = synthesis_record(rec.path)
    for row, decision in zip(ledger['findings'], ledger['decisions'], strict=True):
        if decision['action'] in {'add', 'covered'}:
            units.admit(row, origin=row['source_id'])
    if not originals and 'references/sources.md' not in rec.references:
        # shortcut: sample body prose instead of parsing arbitrary guide formats, extend if longer guides need broader recall
        for block in islice(_prose_blocks(rec.body), 16):
            units.add('body', block)
        for tag in rec.tags:
            if tag.startswith('trigger:'):
                units.add('trigger', tag.removeprefix('trigger:'))
    return units.rows


def _profiles(units: list[dict]) -> list[tuple[str, bool]]:
    description = [(u['normalized'][:600], True) for u in units if u['kind'] == 'description']
    procedure = dict.fromkeys(u['normalized'][:280] for u in units if u['kind'] != 'description')
    # Use two bounded samples, not one embedding per near-duplicate bullet.
    samples = list(procedure)
    evidence = ['\n'.join(samples[:3])[:680]] if samples else []
    if len(samples) > 3:
        evidence.append('\n'.join(samples[-min(3, len(samples) - 3):])[:680])
    return description + [(text, False) for text in evidence]


def _private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f'linked review index directory: {path.name}')


def _atomic_write(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix='.index-', delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


class Neighborhood:
    """Rank installed guide slugs without exposing the private index or source ledgers."""

    def __init__(self, state: Path, guides: dict[str, SkillRecord], *, persist: bool = False):
        self._reviews = drawer_root(state).absolute() / 'reviews'
        self._persist = persist
        _private_dir(self._reviews)
        self.mode = 'minilm' if settings.load()['profile'] != 'core' and encoder.available() else 'lexical'
        units = {slug: _units(rec) for slug, rec in sorted(guides.items())}
        self._terms = {slug: {term for unit in rows for term in unit['terms']} for slug, rows in units.items()}
        self._postings: dict[str, list[str]] = defaultdict(list)
        for slug, terms in self._terms.items():
            for term in terms:
                self._postings[term].append(slug)
        self._profiles = {slug: _profiles(rows) for slug, rows in units.items()} if self.mode == 'minilm' else {}
        self._vectors: dict[str, ndarray] = {}
        if persist:
            self._reviews.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            self._reviews.mkdir(mode=0o700, exist_ok=True)
            self._write_index('instruction-index.json', guides=units)

    def _write_index(self, filename: str, **sections) -> None:
        index = self._reviews / filename
        data = json.dumps({'version': 1, **sections}, ensure_ascii=False).encode()
        if index.is_symlink() or not index.is_file() or index.read_bytes() != data:
            _atomic_write(index, data)

    def record_sources(self, reports: dict[str, dict], stages: dict[str, SkillRecord]) -> None:
        """Replace the incoming snapshot without adding pending candidates to ranking."""
        if not self._persist:
            return
        incoming = {}
        for post_id, report in sorted(reports.items()):
            units = _Units(post_id)
            for row in report['findings']:
                units.admit(row)
            incoming[post_id] = units.rows
        self._write_index(
            'incoming-index.json',
            reports=incoming,
            stages={revision: _units(rec, origin=f'stage:{revision}') for revision, rec in sorted(stages.items())},
        )

    def _embed(self, texts: list[str]) -> None:
        import numpy as np

        directory = self._reviews / 'embeddings' / _digest(encoder.MODEL_ID)
        _private_dir(directory.parent)
        _private_dir(directory)
        missing = {}
        for text in dict.fromkeys(texts):
            if text in self._vectors:
                continue
            digest = _digest(text)
            path = directory / digest
            key = (self._reviews, encoder.MODEL_ID, digest)
            if not path.is_symlink() and path.is_file() and path.stat().st_size == 4 * _VECTOR_SIZE:
                row = np.frombuffer(path.read_bytes(), dtype='<f4')
                if row.shape == (_VECTOR_SIZE,) and np.isclose(row @ row, 1, atol=1e-4):
                    self._vectors[text] = row
                    continue
            if (row := _HOT_VECTORS.get(key)) is not None:
                self._vectors[text] = row
                if self._persist:
                    directory.parent.mkdir(mode=0o700, exist_ok=True)
                    directory.mkdir(mode=0o700, exist_ok=True)
                    _atomic_write(path, row.astype('<f4', copy=False).tobytes())
            else:
                missing[text] = key
        if missing:
            rows = encoder.encode(list(missing))
            if self._persist:
                directory.parent.mkdir(mode=0o700, exist_ok=True)
                directory.mkdir(mode=0o700, exist_ok=True)
            for (text, key), row in zip(missing.items(), rows, strict=True):
                self._vectors[text] = row
                if len(_HOT_VECTORS) >= 2048:
                    del _HOT_VECTORS[next(iter(_HOT_VECTORS))]
                _HOT_VECTORS[key] = row
                if self._persist:
                    _atomic_write(directory / key[-1], row.astype('<f4', copy=False).tobytes())

    def rank(self, task: list[str], *, exclude: str | None = None, linked: tuple[str, ...] = ()) -> list[str]:
        """Return at most 16 plausible local candidates; task contains prose, not slug labels."""
        candidates = [s for s in self._terms if s != exclude]
        if not candidates:
            return []
        links = set(linked)
        parts = [_normalize(_positive(text)) for text in task if text]
        parts = list(dict.fromkeys(part for part in parts if part))
        terms = _concepts(' '.join(parts))
        overlaps: Counter[str] = Counter()
        for term in terms:
            overlaps.update(self._postings.get(term, ()))

        semantic = {}
        if parts and self.mode == 'minilm':
            # Keep the positive task description separate so a long task body cannot drown it out.
            queries = [parts[0][:600]]
            if len(parts) > 1:
                queries.append('\n'.join(part[:280] for part in parts[1:4])[:680])
            profiles = [(slug, text, primary) for slug in candidates for text, primary in self._profiles[slug]]
            if profiles:
                import numpy as np

                self._embed(queries + [text for _, text, _ in profiles])
                scores = np.stack([self._vectors[q] for q in queries]) @ np.stack(
                    [self._vectors[t] for _, t, _ in profiles]).T
                # Rank by description-to-description similarity first; support breaks ties
                # or substitutes when no positive guide description exists.
                descriptions: dict[str, float] = {}
                support: dict[str, float] = {}
                for i, (slug, _, primary) in enumerate(profiles):
                    if primary:
                        descriptions[slug] = float(scores[0, i])
                    evidence = scores[1:, i] if primary else scores[:, i]
                    if evidence.size:
                        support[slug] = max(float(evidence.max()), support.get(slug, -1.))
                semantic = {
                    slug: (descriptions.get(slug, support.get(slug, 0.)), support.get(slug, 0.))
                    for slug, _, _ in profiles
                }

        # A new guide cannot change another guide's lexical score.
        lexical = {
            slug: hits / sqrt(len(terms) * len(self._terms[slug]))
            for slug, hits in overlaps.items() if slug != exclude
        }
        semantic_rank = sorted(
            (slug for slug in semantic if semantic[slug][0] > 0),
            key=lambda slug: (-semantic[slug][0], -semantic[slug][1], -lexical.get(slug, 0.), slug),
        )
        if semantic_rank:
            floor = _SEMANTIC_RELATIVE_FLOOR * semantic[semantic_rank[0]][0]
            semantic_rank = [
                slug for i, slug in enumerate(semantic_rank)
                if i < _SEMANTIC_MIN_HITS or semantic[slug][0] >= floor
            ]
        lexical_rank = sorted(
            (slug for slug, score in lexical.items() if overlaps[slug] >= 2 or score >= 0.16),
            key=lambda slug: (-lexical[slug], slug),
        )
        explicit = (slug for slug in candidates if slug in links)
        return list(islice(dict.fromkeys((*explicit, *semantic_rank, *lexical_rank)), _LIMIT))
