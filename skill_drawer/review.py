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

from .drawer import DOMAINS, _terms, discover_skills, drawer_root, load_skill_file
from .excerpts import excerpts
from .graph import SkillGraph
from .maintain import _bundle_digest, _scan_knowledge_inbox, _scan_watched_dirs
from .reports import snapshot
from .reviewer import PROMPT, ROUTE, VERIFY, Reviewer, validate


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


def _inventory(state: Path, previous: dict):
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
    terms = {r.slug: _terms(f'{r.slug} {r.description} {r.body[:1600]}') for r in records}
    postings = defaultdict(set)
    for slug, words in terms.items():
        for word in words:
            postings[word].add(slug)
    edges = defaultdict(list)
    issues = defaultdict(set)
    with SkillGraph(state, read_only=True) as graph:
        archived = {r[0] for r in graph.db.execute("SELECT slug FROM skills WHERE status='archived'")}
        for src, dst, relation, origin in graph.db.execute('SELECT src, dst, relation, origin FROM edges ORDER BY src,dst,relation'):
            if src in guides and dst in guides:
                edges[src].append((dst, relation, origin))
                if origin != 'inferred':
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
    for slug, version in versions.items():
        if previous and (version != previous['versions'].get(slug) or 'guide:' + slug in previous['jobs']):
            issues[slug].add('guide')

    jobs = {}
    def add(key, kind, words, *, rec=None, detail=None, report=None, version=None):
        subject = rec.slug if rec else None
        scores = defaultdict(float)
        for term in sorted(words):
            hits = postings.get(term, ())
            for hit in hits:
                scores[hit] += 1 / len(hits)
        for slug, relation, origin in edges[subject]:
            scores[slug] += 5 if origin != 'inferred' else 1
        scores.pop(subject, None)
        ranked = sorted(scores, key=lambda s: (-scores[s], s))
        nearby = ranked[:2]
        if kind == 'upstream' and subject in guides:
            nearby = [subject]
        elif kind == 'guide' and subject in duplicates:
            nearby = [duplicates[subject]]
        elif kind in {'guide', 'report'}:
            # Include zero-overlap tasks. Only the routing pass sees these compact cards.
            candidates = (ranked + sorted(guides.keys() - scores.keys() - {subject}))[:48]
            nearby = candidates[:2]
            if len(candidates) > 2:
                task = [rec.slug, rec.description[:500], rec.body[:600]] if rec else detail['findings']
                route = dict(kind='route', task=task, candidates={s: guides[s].description[:120] for s in candidates})
                routing_id = _hash([ROUTE, route])
                prior = previous.get('jobs', {}).get(key, {})
                if prior.get('routed_for') != routing_id:
                    jobs[key] = (routing_id, route, report)
                    return
                nearby = prior['selected']
        if kind == 'upstream' and subject in guides:
            local = guides[subject]
            delta = '\n'.join(unified_diff(local.body.splitlines(), rec.body.splitlines(), n=1, lineterm=''))
            words = _terms('\n'.join(line[1:] for line in delta.splitlines() if line.startswith('+')))
        packet = dict(kind=kind, neighbors=[_guide(guides[k], words) for k in nearby], detail=detail)
        if kind == 'report':
            packet['taxonomy'] = {name: {sub: definition for sub, (definition, _) in spec['subcategories'].items()}
                                  for name, spec in DOMAINS.items()}
        if rec:
            packet.update(subject=_guide(rec, words, installed=kind != 'upstream'), relationships=edges[subject][:12],
                          protected=any(origin != 'inferred' for _, _, origin in edges[subject]),
                          protected_neighbors=[s for s in nearby if any(o != 'inferred' for _, _, o in edges[s])])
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
        revision = _hash([PROMPT, VERIFY, packet, version, [versions[k] for k in nearby]])
        jobs[key] = (revision, packet, report)

    inbox = _scan_knowledge_inbox(state, list(rows.values()))
    if inbox.get('unavailable'):
        raise RuntimeError(inbox['unavailable'])
    for item in inbox['drift_candidates'] + inbox['new_skill_candidates']:
        post_id = item['post_id']
        owner = item.get('closest_skill')
        path = state / 'posts' / post_id / 'report.json'
        if path.parent.name != post_id or post_id in {'.', '..'} or path.parent.is_symlink() or path.parent.parent.is_symlink():
            raise ValueError('unsafe report path')
        raw = read_json(path) if path.is_file() else None
        entry = snapshot(raw) if raw else None
        if owner in guides:
            current = [r['detail'] for r in entry['findings']] if entry else []
            add(f'drift:{post_id}:{owner}', 'drift', terms[owner], rec=guides[owner],
                detail={'reason': item['reason'], 'currently_admitted': current}, version=[versions[owner], entry])
            continue
        if not entry or entry['source']['id'] != post_id:
            raise ValueError('missing or mismatched report')
        findings = {f"{post_id}#{row['finding_id']}": {k: row[k] for k in ('kind', 'title', 'detail')}
                    for row in entry['findings']}
        words = _terms(' '.join(f"{row['title']} {row['detail']}" for row in findings.values()))
        detail = dict(findings=findings, source_caveats=entry['source']['gaps'])
        if detail['source_caveats']:
            detail['scope'] = ('Only findings are proposed steps. Caveats about other claims, tools or outcomes '
                               'stay in provenance; do not adopt them or veto a self-contained procedure for them. '
                               'Hold if a missing prerequisite prevents performing a proposed step; identify that step. '
                               'No matching neighbor is normal for a new guide.')
        add('report:' + post_id, 'report', words, detail=detail, report=raw, version=_hash(entry))
    cfg_path = root / 'maintenance-config.json'
    config = read_json(cfg_path) if cfg_path.is_file() else {}
    arrivals, upstream = _scan_watched_dirs(state, [Path(p) for p in config.get('watch_dirs', [])],
                                            rows, archived, config.get('upstream_hashes', {}))
    for item in arrivals:
        rec = load_skill_file(Path(item['source']) / 'SKILL.md')
        add('upstream:' + rec.slug, 'upstream', _terms(rec.slug + ' ' + rec.description), rec=rec,
            detail=item['status'], version=upstream[rec.slug])
    for slug in sorted(issues.keys() & guides.keys()):
        add('guide:' + slug, 'guide', terms[slug], rec=guides[slug],
            detail=sorted(issues[slug] - {'guide'}), version=versions[slug])
    return versions, jobs, inbox['errors']


def review(state: Path, *, run: bool = False, limit: int = 3, backend: str = 'auto') -> dict:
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
            return _process(state, index, limit, backend)
    return _process(state, index, 0, backend)


def _process(state, index, limit, backend):
    from ig_state import read_json, write_report
    from .cli import locked_state

    previous = read_json(index) if index.exists() else {}
    with locked_state(state, read_only=not limit):
        versions, jobs, errors = _inventory(state, previous)
    entries = {}
    for key, (revision, packet, _) in jobs.items():
        old = previous.get('jobs', {}).get(key, {})
        if old.get('revision') == revision and (old.get('status') != 'ready' or
                                                (index.parent / old['file']).is_file()):
            entries[key] = old
        else:
            entries[key] = dict(revision=revision, status='pending')
            if packet['kind'] != 'route' and 'selected' in old:
                entries[key].update(selected=old['selected'], routed_for=old['routed_for'])
    checkpoint = dict(versions=versions, jobs=entries)
    if limit:
        write_report(index, checkpoint)
    runner = None
    failed = []
    due = [key for key, entry in entries.items() if entry['status'] != 'ready' and entry.get('retry_after', 0) <= time.time()]
    for key in due[:limit]:
        revision, packet, raw = jobs[key]
        runner = runner or Reviewer(state, backend, limit)
        try:
            if packet['kind'] == 'route':
                selected = runner.select(packet)
                with locked_state(state, read_only=False):
                    entries[key].update(selected=selected, routed_for=revision)
                    _, current, _ = _inventory(state, checkpoint)
                    if key not in current or current[key][1]['kind'] == 'route':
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
                    'creation blocked by existing coverage or scope', 'review must decide every finding exactly once'}
            error = str(exc) if str(exc) in safe else type(exc).__name__
            entries[key].update(status='failed', error=error, retry_after=int(time.time()) + 3600)
            failed.append(key)
        write_report(index, checkpoint)
        if failed and runner.usage() and runner.usage()[-1]['stopped']:
            break
    return dict(index=str(index), pending=sum(e['status'] != 'ready' for e in entries.values()),
                reviewed=sum(entries[k]['status'] == 'ready' for k in due[:limit]),
                jobs=entries, failed=failed, errors=errors, usage_runs=runner.usage() if runner else [])


def publish(state: Path, filename: str) -> dict:
    """Caller holds the shared writer lock. Never execute a proposed command."""
    from ig_state import read_json
    from .drawer import create_skill_from_reports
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
    if key not in jobs or jobs[key][0] != record['revision']:
        raise ValueError('stale proposal; review again')
    _, packet, raw = jobs[key]
    proposal = record['proposal']
    checked = validate(state, packet, proposal, raw)
    if proposal['action'] == 'extend' and checked['review'] == record['review']:
        result = synthesize(state, proposal['target'], [raw], review=checked['review'], apply=True)
    elif proposal['action'] == 'create':
        result = create_skill_from_reports(state, proposal['name'], [raw], use_when=proposal['use_when'],
                                           not_for=proposal['not_for'], domain=proposal['domain'],
                                           subcategory=proposal['subcategory'])
        if not result['created']:
            raise ValueError('creation blocked by current library constraints')
    else:
        raise ValueError('advisory or changed proposal; reconcile manually')
    with SkillGraph(state) as graph:
        graph.sync()
    return result
