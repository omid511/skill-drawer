"""Review approved findings against an existing guide without regenerating it."""

import hashlib
import json
from pathlib import Path
import shutil

from .alignment import align, preserves_instruction
from .drawer import (_LINE_WARN, _TOKEN_WARN, _publish_bundle, _validate_slug, discover_skills,
                     drawer_root, estimate_tokens, rebuild_indexes)
from .reports import changes, evidence_text, snapshot, stored_snapshots, synthesis_record, synthesis_snapshots


def _revision(directory: Path, inputs: list[dict]) -> str:
    digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode())
    for path in sorted(directory.rglob('*')):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f'not a regular bundle member: {path}')
        if path.is_file():
            digest.update(str(path.relative_to(directory)).encode() + b'\0')
            with path.open('rb') as stream:
                digest.update(hashlib.file_digest(stream, 'sha256').digest())
    return digest.hexdigest()


def _key(row: dict) -> str:
    return f"{row['source_id']}#{row['finding_id']}"


def _line(value: str, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value and value.isprintable()


def _review(body: str, rows: list[dict], hints: list[dict], choices: dict) -> tuple[list, list]:
    if not isinstance(choices, dict) or set(choices) != {_key(row) for row in rows}:
        raise ValueError('review must decide every finding exactly once')
    decisions, additions = [], []
    for row, hint in zip(rows, hints, strict=True):
        key = _key(row)
        choice = choices[key]
        if (not isinstance(choice, dict) or not _line(choice.get('reason'), 600)
                or choice.keys() - {'action', 'reason', 'text'}):
            raise ValueError(f'{key}: supply an action and a one-line reason (up to 600 characters)')
        action = choice.get('action')
        allowed = {'reference'} if row['kind'] == 'project' else {'hold', 'covered', 'add'}
        if hint['status'] == 'exact':
            allowed.remove('add')
        elif hint['status'] == 'review':
            allowed = {'hold'}
        if not isinstance(action, str) or action not in allowed or ('text' in choice and action != 'add'):
            raise ValueError(f'{key}: choose {sorted(allowed)}; only add accepts text')
        if action == 'add':
            text = choice.get('text', row['detail'])
            if not _line(text, len(row['detail'])) or '<!--' in text:
                raise ValueError(f'{key}: use one instruction no longer than the original, without control comments')
            if not preserves_instruction(row['detail'], text):
                raise ValueError(f'{key}: rewrite must preserve the instruction, including parameters and polarity')
            additions.append(text)
        decisions.append({'finding': key, **choice})
    if additions:
        proposed = [{'kind': 'technique', 'detail': text, 'source_id': 'review', 'finding_id': str(i)}
                    for i, text in enumerate(additions)]
        if any(h['status'] in {'exact', 'review'} for h in align(body, proposed)):
            raise ValueError('reviewed text duplicates or conflicts with another instruction')
    return decisions, additions


def synthesize(state: Path, slug: str, reports: list[dict], *, review: dict | None = None,
               apply: bool = False) -> dict:
    _validate_slug(slug)
    root = drawer_root(state)
    records, _ = discover_skills([root])
    matches = [r for r in records if r.slug == slug]
    if len(matches) != 1:
        raise ValueError(f'expected one managed guide for {slug}')
    rec = matches[0]
    directory = rec.path.parent
    if (directory.parents[2] != root / 'drawers' or directory.name != slug
            or directory.resolve() != directory.absolute() or rec.path.is_symlink()):
        raise ValueError('expected an unlinked managed guide')
    original = rec.path.read_bytes()
    if original.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n') != rec.raw:
        raise ValueError('guide changed; preview again')
    ledger = synthesis_record(rec.path)
    known = stored_snapshots(rec.path)
    for entry in ledger['sources']:
        if entry['id'] in known or entry['id'] in rec.sources:
            raise ValueError('synthesis overlaps original sources; reconcile the evidence first')
    known.update(synthesis_snapshots(ledger))
    inputs = [snapshot(report) for report in reports]
    if len({item['source']['id'] for item in inputs}) != len(inputs):
        raise ValueError('expected distinct report IDs')
    fresh, existing = [], []
    for entry in inputs:
        source = entry['source']['id']
        if source in known or source in rec.sources:
            if reason := changes(known.get(source), entry):
                raise ValueError(f'{source}: {reason}; reconcile existing evidence before adding findings')
            existing.append(source)
        elif not entry['findings']:
            raise ValueError(f'{source}: no current skill admissions')
        else:
            fresh.append(entry)
    result = dict(slug=slug, skill=str(rec.path), applied=False, existing=existing, before_tokens=rec.tokens)
    if not fresh:
        return result
    revision = _revision(directory, inputs)
    rows = [row for entry in fresh for row in entry['findings']]
    sources = [entry['source'] for entry in fresh]
    hints = align(rec.body, rows)
    if review is None:
        if apply:
            raise ValueError('--apply requires --review FILE')
        return dict(result, description=rec.description, sources=sources,
                    findings=[{**row, **hint} for row, hint in zip(rows, hints, strict=True)],
                    review={'slug': slug, 'revision': revision,
                            'decisions': {_key(row): {'action': '', 'reason': ''} for row in rows}})
    if not isinstance(review, dict) or review.get('revision') != revision or review.get('slug') != slug:
        raise ValueError('stale or mismatched review; preview the guide and reports again')
    decisions, additions = _review(rec.body, rows, hints, review.get('decisions'))
    suffix = ''
    if additions:
        header = '' if '\n## Reviewed additions\n' in rec.body else '\n## Reviewed additions\n'
        suffix = '\n' + header + '\n' + ''.join(f'- {step}\n' for step in additions)
        if any(source['gaps'] for source in sources) and 'references/synthesis.md' not in rec.body:
            suffix += '\nCheck `references/synthesis.md` for source limitations before relying on these steps.\n'
    updated = rec.raw + suffix
    tokens = estimate_tokens(updated)
    if suffix and (tokens > _TOKEN_WARN or len(updated.splitlines()) > _LINE_WARN):
        raise ValueError('additions exceed the entry budget; condense or split by task before applying')
    result.update(additions=additions, decisions=decisions, after_tokens=tokens, appended_text=suffix)
    if apply:
        evidence = evidence_text(ledger['sources'] + sources, ledger['findings'] + rows,
                                 decisions=ledger['decisions'] + decisions)
        with _publish_bundle(directory, force=True) as stage:
            shutil.copytree(directory, stage, symlinks=True, dirs_exist_ok=True)
            if _revision(stage, inputs) != revision or (stage / 'SKILL.md').read_bytes() != original:
                raise ValueError('bundle changed while staging; preview again')
            if suffix:
                (stage / 'SKILL.md').write_bytes(original + suffix.encode())
            refs = stage / 'references'
            refs.mkdir(mode=0o700, exist_ok=True)
            (refs / 'synthesis.md').write_text(evidence, encoding='utf-8')
        rebuild_indexes(state)
        result['applied'] = True
    return result
