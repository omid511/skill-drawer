"""Local change detection and durable advisory reviews, outside the retrieval path."""

from collections import defaultdict
from difflib import unified_diff
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time

from . import settings
from .cortex_queue import _Jobs, _activated, _approved_guides, _check_target, _declares_conflict, _script_guide
from .drawer import DOMAINS, _terms, discover_skills, drawer_root, load_skill_file
from .evidence import current as evidence_current
from .excerpts import excerpts
from .graph import SkillGraph
from .intake import check_inputs
from .maintain import _bundle_digest, _scan_knowledge_inbox, _scan_watched_dirs
from .neighborhood import Neighborhood, _positive, _prose_blocks
from .reports import snapshot
from .reviewer import PROMPT, ROUTE, STAGE, VERIFY, Reviewer, validate
from .staging import pending, publish_stage


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _guide(rec, words, *, installed=True):
    return dict(slug=rec.slug, description=rec.description[:500], body=rec.body[:4800],
                truncated=len(rec.body) > 4800, invocation=rec.invocation,
                domain=rec.domain, subcategory=rec.subcategory,
                references=excerpts(rec, words) if installed and rec.references else [],
                has_assets=bool(rec.scripts or rec.references), sourced=bool(rec.sources),
                triggers=[t for t in rec.tags if t.startswith('trigger:')])


def _procedure(rec):
    return rec.body.partition('\n')[2].strip() if rec.body.startswith('# ') else rec.body.strip()


def _outline(body):
    """Only whole, unambiguous sections can become optional branches."""
    lines = body.splitlines()
    headings = []
    fence = ''
    for i, line in enumerate(lines, 1):
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ''
        elif marker := re.match(r'^ {0,3}(`{3,}|~{3,})', line):
            fence = marker[1]
        elif line.startswith('## ') and line[3:].strip():
            headings.append((i, line[3:].strip()))
    if fence or not 2 <= len(headings) <= 32 or len({h for _, h in headings}) != len(headings):
        return {}
    return {heading: [first, end - 1] for (first, heading), (end, _) in
            zip(headings, headings[1:] + [(len(lines) + 1, '')]) if any(s.strip() for s in lines[first:end - 1])}


def _inventory(state: Path, previous: dict, *, persist: bool = False):
    from ig_state import read_json

    root = drawer_root(state)
    records = discover_skills([root])[0] if (root / 'drawers').is_dir() else []
    guides = {r.slug: r for r in records}
    if len(guides) != len(records):
        raise ValueError('duplicate guide slugs; resolve before review')
    if any(r.path.is_symlink() or r.path.resolve() != r.path.absolute() for r in records):
        raise ValueError('linked guide in managed library')
    rows = {r.slug: dict(slug=r.slug, description=r.description, path=str(r.path), domain=r.domain,
                         subcategory=r.subcategory, sources_json=json.dumps(r.sources)) for r in records}
    versions = {r.slug: _bundle_digest(r.path.parent, r.raw, r.domain, r.subcategory, r.slug) for r in records}
    edges = defaultdict(list)
    issues = defaultdict(set)
    with SkillGraph(state, read_only=True) as graph:
        archived = {r[0] for r in graph.db.execute("SELECT slug FROM skills WHERE status='archived'")}
        for src, dst, relation, origin in graph.db.execute('SELECT src, dst, relation, origin FROM edges ORDER BY src,dst,relation'):
            if src in guides and dst in guides and origin != 'inferred':
                edges[src].append((dst, relation, origin))
                edges[dst].append((src, 'incoming ' + relation, origin))
        problems = graph.pathologies()
    for key in ('overlap_clusters', 'sprawl_families', 'overflows'):
        for group in problems[key]:
            for slug in group['skills']:
                issues[slug].add(key)
    for item in problems['bloated']:
        issues[item['slug']].add('compression')
    for pair in problems['declared_conflicts']:
        for slug in pair:
            issues[slug].add('declared conflict')
    # Exact shared procedures can have entirely different names and descriptions.
    identical = defaultdict(list)
    for rec in records:
        if body := _procedure(rec):
            identical[body].append(rec.slug)
    duplicates = {}
    for group in identical.values():
        if len(group) > 1:
            canonical, *others = sorted(group)
            for slug in others:
                duplicates[slug] = canonical
                issues[slug].add('duplicate procedure')
    current = {slug for slug, rec in guides.items() if evidence_current(state, rec.path)}
    eligible = {slug: rec for slug, rec in guides.items() if slug in current and not _script_guide(rec)}
    neighborhood = Neighborhood(state, eligible, persist=persist)
    approved = _approved_guides(state, guides)
    jobs = _Jobs(neighborhood.mode)
    sources, stages, staged_slugs, staged_reports = {}, {}, set(), set()
    errors = []
    for slug, version in versions.items():
        if slug not in approved and previous and (
                version != previous['versions'].get(slug) or 'guide:' + slug in previous['jobs']):
            issues[slug].add('guide')

    def add(key, kind, task, *, rec=None, detail=None, report=None, version=None, required=()):
        words = _terms(' '.join(task))
        subject = rec.slug if rec else None
        relationships = edges[subject]
        linked = tuple(dict.fromkeys((*required, *(slug for slug, _, _ in relationships))))
        linked = tuple(slug for slug in linked if slug in eligible)
        if kind == 'upstream' and subject in eligible:
            nearby = [subject]
        elif kind == 'guide' and duplicates.get(subject) in eligible:
            nearby = [duplicates[subject]]
        else:
            ranked = neighborhood.rank(task, exclude=subject, linked=linked)
            candidates = list(dict.fromkeys((*linked, *ranked)))
            nearby = candidates[:2]
        context = [neighborhood.mode, version, relationships]
        if kind in {'guide', 'report', 'stage'} and not (kind == 'guide' and duplicates.get(subject) in eligible):
            if len(candidates) <= 2:
                context.append([(slug, versions[slug], edges[slug]) for slug in candidates])
            if len(candidates) > 2:
                route = dict(kind='route', task=[text[:600] for text in task[:8]],
                             candidates={slug: eligible[slug].description[:120] for slug in candidates},
                             priority=list(linked))
                routing_id = _hash([ROUTE, route, context, candidates])
                prior = previous.get('jobs', {}).get(key, {})
                if prior.get('routed_for') != routing_id:
                    jobs[key] = (routing_id, route, report)
                    return
                nearby = list(dict.fromkeys((*linked, *prior['selected'])))[:2]
                context.extend((routing_id, [(slug, edges[slug]) for slug in nearby]))
        if kind == 'upstream' and subject in guides:
            local = guides[subject]
            delta = '\n'.join(unified_diff(local.body.splitlines(), rec.body.splitlines(), n=1, lineterm=''))
            words = _terms('\n'.join(line[1:] for line in delta.splitlines() if line.startswith('+')))
        packet = dict(kind=kind, neighbors=[_guide(eligible[k], words) for k in nearby], detail=detail)
        if kind == 'report':
            packet['taxonomy'] = {name: {sub: definition for sub, (definition, _) in spec['subcategories'].items()}
                                  for name, spec in DOMAINS.items()}
        if rec:
            packet.update(subject=_guide(rec, words, installed=kind not in {'upstream', 'stage'}), relationships=relationships[:12],
                          protected=bool(relationships), protected_neighbors=[s for s in nearby if edges[s]])
        if kind == 'stage':
            subject_guide = packet['subject']
            subject_guide['truncated'] |= len(rec.description) > 500 or any(
                ref not in {'references/sources.md', 'references/projects.md'} for ref in rec.references)
        if kind == 'drift' and subject not in eligible:
            packet['subject'].update(description='', body='', references=[], truncated=True, triggers=[])
        if kind == 'guide':
            subject_guide = packet['subject']
            outline = _outline(rec.body)
            lines = rec.body.splitlines()
            subject_guide.update(outline=outline, body_lines=len(lines))
            if outline and subject_guide['truncated']:
                # Sample the entire outline, not only the first task in a long guide.
                width = 4000 // len(outline)
                subject_guide['samples'] = {h: '\n'.join(lines[start:end])[:width]
                                            for h, (start, end) in outline.items()}
        if kind == 'upstream' and subject in guides:
            packet['subject'].pop('body')
            packet['subject'].update(diff_from_installed=delta[:17000], truncated=len(delta) > 17000)
            packet['protected'] = True
        revision = _hash([STAGE if kind == 'stage' else PROMPT, VERIFY, packet, context, [versions[k] for k in nearby]])
        jobs[key] = (revision, packet, report)

    def guide_task(rec):
        return [_positive(rec.description), *_prose_blocks(rec.body)]

    for ticket, rec in pending(state):
        slug, stage_revision = rec.slug, ticket['revision']
        key = 'stage:' + slug
        jobs.stages[key] = (ticket, rec)
        staged_slugs.add(slug)
        staged_reports.update(ticket['inputs'].get('reports', {}))
        try:
            if ticket['kind'] == 'script' or rec.scripts or _script_guide(rec):
                jobs.blocked[key] = ('manual', 'script proposal requires offline inspection and approval')
            else:
                check_inputs(state, ticket, rec)
                if _activated(state, ticket):
                    prior = previous.get('jobs', {}).get(key, {})
                    if (prior.get('status') == 'ready' and prior.get('action') == 'keep'
                            and prior.get('stage_revision') == stage_revision
                            and (root / 'reviews' / prior['file']).is_file()):
                        jobs[key] = (prior['revision'], dict(kind='activated_stage'), None)
                        continue
                    raise ValueError('activated proposal requires cleanup with its original approval')
                _check_target(state, ticket, guides.get(slug))
                if slug in guides and slug not in eligible:
                    raise ValueError('replacement target has stale or unavailable review evidence')
                if any(s != slug for s in identical.get(_procedure(rec), ())):
                    raise ValueError('proposal duplicates an active procedure')
                others = guides.keys() - {slug}
                if (any(relation.removeprefix('incoming ') == 'conflicts_with' for _, relation, _ in edges[slug])
                        or _declares_conflict(rec, others)
                        or any(_declares_conflict(guides[other], {slug}) for other in others)):
                    raise ValueError('proposal has a declared conflict')
                stages[stage_revision] = rec
        except ValueError as exc:
            jobs.blocked[key] = ('blocked', str(exc))
            errors.append(dict(slug=slug, stage_revision=stage_revision, reason=str(exc)))
        version = [stage_revision, versions.get(slug)]
        if key in jobs.blocked:
            jobs[key] = (_hash([version, jobs.blocked[key]]), dict(kind='stage'), None)
            continue
        add(key, 'stage', guide_task(rec), rec=rec, detail={'replacement': slug in guides},
            version=version, required=(slug,) if slug in guides else ())

    inbox = _scan_knowledge_inbox(state, list(rows.values()))
    if inbox.get('unavailable'):
        raise RuntimeError(inbox['unavailable'])
    for item in inbox['drift_candidates'] + inbox['new_skill_candidates']:
        post_id = item['post_id']
        owner = item.get('closest_skill')
        path = state / 'posts' / post_id / 'report.json'
        if (path.parent.name != post_id or post_id in {'.', '..'} or path.is_symlink()
                or path.parent.is_symlink() or path.parent.parent.is_symlink()):
            raise ValueError('unsafe report path')
        raw = read_json(path) if path.is_file() else None
        entry = snapshot(raw) if raw else None
        if owner in guides:
            if not _script_guide(guides[owner]):
                admitted = [r['detail'] for r in entry['findings'] if r['kind'] == 'technique'] if entry else []
                task = guide_task(guides[owner]) if owner in eligible else admitted
                add(f'drift:{post_id}:{owner}', 'drift', task, rec=guides[owner],
                    detail={'reason': item['reason'], 'currently_admitted': admitted}, version=[versions[owner], entry])
            continue
        if not entry or entry['source']['id'] != post_id:
            raise ValueError('missing or mismatched report')
        sources[post_id] = entry
        if post_id in staged_reports:
            continue
        findings = {f"{post_id}#{row['finding_id']}": {k: row[k] for k in ('kind', 'title', 'detail')}
                    for row in entry['findings']}
        techniques = [row for row in findings.values() if row['kind'] == 'technique']
        task = [row['title'] for row in techniques] + [row['detail'] for row in techniques]
        detail = dict(findings=findings, source_caveats=entry['source']['gaps'])
        if detail['source_caveats']:
            detail['scope'] = ('Only findings are proposed steps. Caveats about other claims, tools or outcomes '
                               'stay in provenance; do not adopt them or veto a self-contained procedure for them. '
                               'Hold if a missing prerequisite prevents performing a proposed step; identify that step. '
                               'No matching neighbor is normal for a new guide.')
        add('report:' + post_id, 'report', task, detail=detail, report=raw, version=_hash(entry))
    cfg_path = root / 'maintenance-config.json'
    config = read_json(cfg_path) if cfg_path.is_file() else {}
    arrivals, upstream = _scan_watched_dirs(state, settings.watch_dirs(config.get('watch_dirs', [])),
                                            rows, archived, config.get('upstream_hashes', {}))
    for item in arrivals:
        rec = load_skill_file(Path(item['source']) / 'SKILL.md')
        if (rec.slug in staged_slugs or rec.scripts or _script_guide(rec)
                or (rec.slug in guides and rec.slug not in eligible)):
            continue
        add('upstream:' + rec.slug, 'upstream', guide_task(rec), rec=rec,
            detail=item['status'], version=upstream[rec.slug])
    for slug in sorted(issues.keys() & guides.keys()):
        if slug not in staged_slugs and slug not in approved and slug in eligible:
            add('guide:' + slug, 'guide', guide_task(guides[slug]), rec=guides[slug],
                detail=sorted(issues[slug] - {'guide'}), version=versions[slug])
    for post_id in staged_reports - sources.keys():
        # Valid staged reports are already pinned by check_inputs.
        if any(post_id in ticket['inputs'].get('reports', {}) and ticket['revision'] in stages
               for ticket, _ in jobs.stages.values()):
            raw = read_json(state / 'posts' / post_id / 'report.json')
            sources[post_id] = snapshot(raw)
    neighborhood.record_sources(sources, stages)
    return versions, jobs, inbox['errors'] + errors


def review(state: Path, *, run: bool = False, limit: int = 3, backend: str | None = None) -> dict:
    if run and backend is None:
        backend = settings.load()['review_backend']
    if (state / 'posts').is_symlink():
        raise ValueError('linked report directory')
    root = drawer_root(state) / 'reviews'
    if root.is_symlink():
        raise ValueError('linked review directory')
    index = root / 'index.json'
    if run:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        # The shared ingestion lock only protects snapshots, not model latency.
        fd = os.open(root / '.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return _process(state, index, limit, backend, persist=True)
    return _process(state, index, 0, backend)


def _process(state, index, limit, backend, *, persist=False):
    from ig_state import read_json, write_report
    from .cli import locked_state

    previous = read_json(index) if index.exists() else {}
    with locked_state(state, read_only=not persist):
        versions, jobs, errors = _inventory(state, previous, persist=persist)
    entries = {}
    for key, (revision, packet, _) in jobs.items():
        old = previous.get('jobs', {}).get(key, {})
        if old.get('revision') == revision and (old.get('status') != 'ready' or
                                                (index.parent / old['file']).is_file()):
            entries[key] = old
        else:
            entries[key] = dict(revision=revision, status='pending')
            if packet['kind'] != 'route' and old.get('routed_for'):
                entries[key].update(selected=old['selected'], routed_for=old['routed_for'])
        if key in jobs.stages:
            entries[key]['stage_revision'] = jobs.stages[key][0]['revision']
        if key in jobs.blocked:
            entries[key]['status'], entries[key]['error'] = jobs.blocked[key]
    checkpoint = dict(versions=versions, jobs=entries)
    if persist:
        write_report(index, checkpoint)
    runner = None
    failed = []
    due = [key for key, entry in entries.items() if entry['status'] in {'pending', 'failed'}
           and entry.get('retry_after', 0) <= time.time()]
    for key in due[:limit]:
        revision, packet, raw = jobs[key]
        runner = runner or Reviewer(state, backend, limit)
        try:
            if packet['kind'] == 'route':
                selected = runner.select(packet)
                with locked_state(state, read_only=False):
                    entries[key].update(selected=selected, routed_for=revision)
                    _, current, _ = _inventory(state, checkpoint)
                    if key not in current or key in current.blocked or current[key][1]['kind'] == 'route':
                        raise ValueError('inputs changed during review')
                    revision, packet, raw = current[key]
                    entries[key]['revision'] = revision
            proposal, provider = runner.ask(packet)
            proof = runner.verify(packet, proposal)
            if proof and proof['disputed']:
                proposal = dict(action='hold', reason='Reviewers disagree about equivalent instructions.')
            with locked_state(state, read_only=False):
                _, current, _ = _inventory(state, checkpoint)
                if key not in current or current[key][0] != revision:
                    raise ValueError('inputs changed during review')
                validated = validate(state, packet, proposal, raw)
                record = dict(key=key, revision=revision, provider=provider, proposal=proposal, **validated)
                if proof:
                    record['equivalence'] = proof
                path = index.parent / (_hash(record) + '.json')
                write_report(path, record)
                entries[key].update(status='ready', action=proposal['action'], file=path.name, provider=provider)
                entries[key].pop('retry_after', None)
                entries[key].pop('error', None)
        except (RuntimeError, ValueError, OSError) as exc:
            # Never persist raw model output or provider diagnostics in the queue or journal.
            safe = {'missing review reason', 'invalid action or target', 'invalid report disposition',
                    'provider quota or rate limit reached', 'agy quota or rate limit reached',
                    'invalid semantic selection', 'unconfirmed equivalence', 'invalid split sections',
                    'coverage lacks an exact local citation', 'invalid proposed scope', 'invalid review JSON',
                    'inputs changed during review', 'unexpected decision fields', 'unexpected review fields',
                    'invalid compression or changed parameters', 'invalid target or protected relationship',
                    'creation blocked by existing coverage or scope', 'review must decide every finding exactly once',
                    'incomplete or unsupported stage recommendation; use hold'}
            error = str(exc) if str(exc) in safe else type(exc).__name__
            entries[key].update(status='failed', error=error, retry_after=int(time.time()) + 3600)
            failed.append(key)
        write_report(index, checkpoint)
        if failed and runner.usage() and runner.usage()[-1]['stopped']:
            break
    return dict(index=str(index), mode=jobs.mode,
                pending=sum(e['status'] in {'pending', 'failed'} for e in entries.values()),
                blocked=sum(e['status'] == 'blocked' for e in entries.values()),
                manual=sum(e['status'] == 'manual' for e in entries.values()),
                reviewed=sum(entries[k]['status'] == 'ready' for k in due[:limit]),
                jobs=entries, failed=failed, errors=errors, usage_runs=runner.usage() if runner else [])


def publish(state: Path, filename: str) -> dict:
    """Caller holds the shared writer lock. Never execute a proposed command."""
    from ig_state import read_json
    from .drawer import _build_from_reports
    from .synthesis import synthesize

    root = drawer_root(state) / 'reviews'
    if root.is_symlink() or Path(filename).name != filename or not filename.endswith('.json'):
        raise ValueError('use a review filename from the current queue')
    record = read_json(root / filename)
    if _hash(record) + '.json' != filename:
        raise ValueError('proposal changed; review again')
    previous = read_json(root / 'index.json')
    key = record['key']
    if previous['jobs'].get(key, {}).get('file') != filename:
        raise ValueError('proposal no longer current')
    _, jobs, _ = _inventory(state, previous)
    if key not in jobs or key in jobs.blocked or jobs[key][0] != record['revision']:
        raise ValueError('stale proposal; review again')
    _, packet, raw = jobs[key]
    proposal = record['proposal']
    checked = {} if packet['kind'] == 'activated_stage' else validate(state, packet, proposal, raw)
    if packet['kind'] in {'stage', 'activated_stage'} and proposal['action'] == 'keep':
        ticket, rec = jobs.stages[key]
        check_inputs(state, ticket, rec)
        result = publish_stage(state, ticket)
    elif packet['kind'] == 'report' and proposal['action'] == 'extend' and checked['review'] == record['review']:
        result = synthesize(state, proposal['target'], [raw], review=checked['review'], apply=True)
    elif packet['kind'] == 'report' and proposal['action'] == 'create':
        result = _build_from_reports(state, proposal['name'], [raw], use_when=proposal['use_when'],
                                           not_for=proposal['not_for'], domain=proposal['domain'],
                                           subcategory=proposal['subcategory'])
        if not result['created']:
            raise ValueError('creation blocked by current library constraints')
    else:
        raise ValueError('advisory or changed proposal; reconcile manually')
    with SkillGraph(state) as graph:
        graph.sync()
    return result
