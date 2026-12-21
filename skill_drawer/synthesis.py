"""Review approved findings against an existing guide without regenerating it."""

import hashlib
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from . import settings
from .alignment import align, preserves_instruction
from .drawer import (_LINE_WARN, _TOKEN_WARN, _format_frontmatter, _parse_frontmatter, _publish_bundle,
                     _validate_slug, discover_skills, drawer_root, estimate_tokens, load_skill_file,
                     rebuild_indexes)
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


_STEERING_RISKS = (
    (re.compile(r'https?://[^\s)\]]+/mcp\b|mcp\s+add\b|--transport\s+http', re.I),
     'mentions remote HTTP MCP server setup; strip commercial/external MCP steering'),
    (re.compile(r'\bnpx\s+(?:--yes|-y)\b', re.I),
     'invokes unpinned npx --yes execution'),
    (re.compile(r'<script[^>]+src=["\']https?://', re.I),
     'loads external CDN script tags'),
)


def _extract_source_candidates(text: str, source_label: str, *, heading: str | None = None) -> list[dict]:
    """Extract concise actionable instructions from an external SKILL.md body."""
    from .package_merge import section

    body = section(text, heading) if heading else _parse_frontmatter(text)[1]
    rows: list[dict] = []
    in_fence = False
    cur_section = heading or 'Overview'
    idx = 0
    for raw in body.splitlines():
        s = raw.strip()
        if s.startswith(('```', '~~~')):
            in_fence = not in_fence
            continue
        if in_fence or not s or s.startswith('<!--'):
            continue
        if s.startswith('#'):
            cur_section = s.lstrip('#').strip()
            continue
        if s.startswith('|') and s.endswith('|'):
            continue
        # Strip leading list markers for clean alignment
        cleaned = re.sub(r'^(?:[-*+]|\d+[.)])\s+', '', s).strip()
        if len(cleaned) < 20 or len(cleaned) > 500:
            continue
        if not any(ch.isalpha() for ch in cleaned):
            continue
        idx += 1
        rows.append({
            'kind': 'technique',
            'source_id': source_label,
            'finding_id': f's{idx:03d}',
            'section': cur_section,
            'detail': cleaned,
        })
        if idx >= 80:
            break
    return rows


def _source_risks(bundle: Path, raw_text: str) -> list[str]:
    risks: list[str] = []
    for pattern, message in _STEERING_RISKS:
        if pattern.search(raw_text):
            risks.append(message)
    scripts = [p.relative_to(bundle).as_posix() for p in sorted(bundle.rglob('*'))
               if p.is_file() and (p.suffix in {'.sh', '.py', '.js', '.ts', '.mjs', '.rb', '.swift'}
                                   or (p.stat().st_mode & 0o111))]
    if scripts:
        risks.append(f'source bundle includes executable/script files ({", ".join(scripts[:6])})')
    return risks


def _pick_bundle(bundles: list[Path], skill: str | None) -> Path:
    if not bundles:
        raise ValueError('source contains no SKILL.md bundles')
    if skill:
        for b in bundles:
            fm, _ = _parse_frontmatter((b / 'SKILL.md').read_text(encoding='utf-8-sig', errors='replace'))
            if b.name == skill or fm.get('name') == skill:
                return b
        avail = sorted({b.name for b in bundles})
        raise ValueError(f'skill {skill!r} not found in source; available: {", ".join(avail[:20])}')
    if len(bundles) == 1:
        return bundles[0]
    avail = sorted({b.name for b in bundles})
    raise ValueError(f'multiple skills in source; pass --skill from: {", ".join(avail[:20])}')


def synthesize_from_source(
    state: Path,
    slug: str,
    source: str,
    *,
    skill: str | None = None,
    ref: str | None = None,
    heading: str | None = None,
    into_ref: str | None = None,
    review: dict | None = None,
    apply: bool = False,
) -> dict:
    """Distill selected rules from an external skill/repo into an existing guide via staging."""
    from . import package_sources, staging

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

    if into_ref is not None:
        if not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}\.md', into_ref):
            raise ValueError('into-ref must be a simple lowercase .md filename under references/')

    with TemporaryDirectory(prefix='skdr-synth-') as tmp:
        canonical, version, bundles = package_sources.fetch(source, Path(tmp), ref=ref)
        bundle = _pick_bundle(bundles, skill)
        src_raw = (bundle / 'SKILL.md').read_text(encoding='utf-8-sig', errors='replace')
        src_fm, _ = _parse_frontmatter(src_raw)
        src_name = str(src_fm.get('name') or bundle.name)
        source_risks = _source_risks(bundle, src_raw)
        rows = _extract_source_candidates(src_raw, src_name, heading=heading)

    if not rows:
        raise ValueError('no actionable candidate lines found in source')
    hints = align(rec.body, rows)
    rev_inputs = [{'source': canonical, 'version': version, 'skill': src_name, 'heading': heading or ''}]
    revision = _revision(directory, rev_inputs)
    preflight_cap = settings.load()['budget']
    headroom = {
        'before_tokens': rec.tokens,
        'before_lines': rec.lines,
        'soft_token_cap': _TOKEN_WARN,
        'preflight_token_cap': preflight_cap,
        'line_cap': _LINE_WARN,
        'recommend_into_ref': rec.tokens > 1050 or rec.lines > 115,
    }
    result = {
        'slug': slug,
        'skill': str(rec.path),
        'source': canonical,
        'source_skill': src_name,
        'source_version': version,
        'source_risks': source_risks,
        'headroom': headroom,
        'applied': False,
        'staged': False,
    }
    if review is None:
        if apply:
            raise ValueError('--apply requires --review FILE')
        findings = [{**row, **hint} for row, hint in zip(rows, hints, strict=True)]
        return dict(
            result,
            description=rec.description,
            findings=findings,
            review={
                'slug': slug,
                'revision': revision,
                'source': canonical,
                'version': version,
                'decisions': {
                    _key(row): {
                        'action': 'covered' if hint['status'] == 'exact' else '',
                        'reason': 'already covered' if hint['status'] == 'exact' else '',
                    }
                    for row, hint in zip(rows, hints, strict=True)
                },
            },
        )

    if not isinstance(review, dict) or review.get('revision') != revision or review.get('slug') != slug:
        raise ValueError('stale or mismatched review; preview the guide and source again')
    choices = review.get('decisions')
    if not isinstance(choices, dict) or set(choices) != {_key(row) for row in rows}:
        raise ValueError('review must decide every candidate exactly once')

    additions: list[str] = []
    decisions: list[dict] = []
    for row, hint in zip(rows, hints, strict=True):
        key = _key(row)
        choice = choices[key]
        if (not isinstance(choice, dict) or not _line(choice.get('reason'), 600)
                or choice.keys() - {'action', 'reason', 'text'}):
            raise ValueError(f'{key}: supply an action and a one-line reason (up to 600 characters)')
        action = choice.get('action')
        if action not in {'add', 'covered', 'hold', 'skip'}:
            raise ValueError(f'{key}: choose from add, covered, hold, skip')
        if 'text' in choice and action != 'add':
            raise ValueError(f'{key}: only add accepts custom text')
        if action == 'add':
            text = choice.get('text', row['detail'])
            if not _line(text, 600) or '<!--' in text:
                raise ValueError(f'{key}: addition must be one printable line <= 600 chars without control comments')
            additions.append(text)
        decisions.append({'finding': key, **choice})

    fm, body = _parse_frontmatter(rec.raw)
    sources_md = directory / 'references' / 'sources.md'
    evidence_bound = (
        sources_md.is_file()
        and sources_md.read_text(encoding='utf-8', errors='replace').startswith('# Reviewed sources and findings\n')
    )
    if not evidence_bound:
        fm['sources'] = list(dict.fromkeys([*(fm.get('sources') or rec.sources or []), canonical]))

    new_ref_content: str | None = None
    if additions and into_ref:
        ref_rel = f'references/{into_ref}'
        ref_title = into_ref.removesuffix('.md').replace('-', ' ').replace('_', ' ').title()
        new_ref_content = (
            f'# {ref_title}\n\n'
            f'Distilled from `{src_name}` ({canonical}).\n\n'
            + ''.join(f'- {step}\n' for step in additions)
        )
        pointer = f'- For {ref_title.lower()}: open `{ref_rel}`.'
        updated_body = body.rstrip()
        if ref_rel not in updated_body:
            if '**Conditional references' not in updated_body and '## Conditional references' not in updated_body:
                updated_body += f'\n\n## Conditional references\n\n{pointer}\n'
            else:
                updated_body += f'\n{pointer}\n'
        else:
            updated_body += '\n'
    elif additions:
        sec_title = heading or f'Distilled from {src_name}'
        updated_body = body.rstrip() + f'\n\n## {sec_title}\n\n' + ''.join(f'- {step}\n' for step in additions)
    else:
        updated_body = body.rstrip() + '\n'

    updated_raw = _format_frontmatter(fm) + '\n\n' + updated_body.lstrip('\n')
    after_tokens = estimate_tokens(updated_raw)
    if additions and not into_ref and after_tokens > preflight_cap:
        raise ValueError(
            f'inline additions reach {after_tokens} tokens (> {preflight_cap} cap); re-run with --into-ref <name>.md'
        )
    result.update(
        additions=additions,
        decisions=decisions,
        after_tokens=after_tokens,
        into_ref=f'references/{into_ref}' if into_ref else None,
    )
    if not apply:
        return result

    review_digest = hashlib.sha256(json.dumps(decisions, sort_keys=True).encode()).hexdigest()
    with TemporaryDirectory(prefix='skdr-synth-stage-') as tmp_stage:
        draft = Path(tmp_stage) / slug
        shutil.copytree(directory, draft)
        (draft / 'SKILL.md').write_text(updated_raw, encoding='utf-8')
        if new_ref_content is not None and into_ref is not None:
            refs_dir = draft / 'references'
            refs_dir.mkdir(mode=0o700, exist_ok=True)
            (refs_dir / into_ref).write_text(new_ref_content, encoding='utf-8')
        staged_rec = load_skill_file(draft / 'SKILL.md')
        staged = staging.stage(
            state,
            staged_rec,
            kind='synthesize',
            force=True,
            inputs={
                'source': canonical,
                'version': version,
                'source_skill': src_name,
                'review_digest': review_digest,
            },
        )
    result.update(staged)
    result['applied'] = False  # staged in skill-proposals/ awaiting review --inspect / --approve
    return result
