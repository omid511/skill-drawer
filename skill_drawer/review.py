"""Local change detection and durable advisory reviews, outside the retrieval path."""

from collections import defaultdict
from difflib import unified_diff
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time

from .drawer import DOMAINS, _terms, discover_skills, drawer_root, load_skill_file
from .graph import SkillGraph
from .maintain import _bundle_digest, _scan_knowledge_inbox, _scan_watched_dirs
from .reports import snapshot
from .reviewer import PROMPT, Reviewer, validate


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _guide(rec):
    return dict(slug=rec.slug, description=rec.description[:500], body=rec.body[:4800],
                truncated=len(rec.body) > 4800, invocation=rec.invocation,
                domain=rec.domain, subcategory=rec.subcategory)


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
        if kind != 'upstream':
            scores.pop(subject, None)
        nearby = [subject] if kind == 'upstream' and subject in guides else sorted(scores, key=lambda s: (-scores[s], s))[:2]
        packet = dict(kind=kind, neighbors=[_guide(guides[k]) for k in nearby], detail=detail)
        if kind == 'report':
            packet['taxonomy'] = {name: list(spec['subcategories']) for name, spec in DOMAINS.items()}
        if rec:
            packet.update(subject=_guide(rec), relationships=edges[subject][:12],
                          protected=any(origin != 'inferred' for k in [subject, *nearby] for _, _, origin in edges[k]))
        if kind == 'upstream' and subject in guides:
            local = guides[subject]
            delta = '\n'.join(unified_diff(local.body.splitlines(), rec.body.splitlines(), n=1, lineterm=''))
            packet['subject'].pop('body')
            packet['subject'].update(diff_from_installed=delta[:17000], truncated=len(delta) > 17000)
            packet['protected'] = True
        revision = _hash([PROMPT, packet, version, [versions[k] for k in nearby]])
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
        add('report:' + post_id, 'report', words, detail=dict(findings=findings, gaps=entry['source']['gaps']),
            report=raw, version=_hash(entry))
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
            proposal, provider = runner.ask(packet)
            with locked_state(state, read_only=False):
                _, current, _ = _inventory(state, checkpoint)
                if key not in current or current[key][0] != revision:
                    raise ValueError('inputs changed during review')
                validated = validate(state, packet, proposal, raw)
                record = dict(key=key, revision=revision, provider=provider, proposal=proposal, **validated)
                path = index.parent / (_hash(record) + '.json')
                write_report(path, record)
                entries[key].update(status='ready', action=proposal['action'], file=path.name, provider=provider)
                entries[key].pop('retry_after', None)
                entries[key].pop('error', None)
        except (RuntimeError, ValueError, OSError) as exc:
            # Never persist raw model output or provider diagnostics in the queue or journal.
            safe = {'missing review reason', 'invalid action or target', 'invalid report disposition',
                    'provider quota or rate limit reached', 'agy quota or rate limit reached',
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
