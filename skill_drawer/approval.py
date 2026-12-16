"""Local human approval; callers hold the shared Drawer writer lock."""

import fcntl
import json
import os
import re
import stat
from datetime import datetime, timezone
from difflib import unified_diff
from hashlib import file_digest
from pathlib import Path

from . import evidence, intake, staging
from .cortex_queue import _check_target
from .drawer import _jaccard, _terms, discover_skills, drawer_root, find_broken_links
from .graph import SkillGraph
from .neighborhood import Neighborhood, _atomic_write, _positive, _prose_blocks


def _proposal(state, revision):
    if not re.fullmatch(r'[0-9a-f]{64}', revision):
        raise ValueError('invalid proposal revision')
    for directory in staging._proposals(state):
        ticket = staging._read_ticket(directory)
        if ticket['revision'] != revision:
            continue
        bundle = staging._pending_bundle(state, directory, ticket)
        if staging._bundle(bundle) != ticket['bundle_digest']:
            raise ValueError('proposal bundle changed')
        return directory, ticket, staging._record(bundle, ticket)
    raise ValueError('no pending proposal for that revision')


def _private(path):
    staging._directory(path)
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError('approval evidence directory must be private')
    return path


def _read(path, *, private=False):
    try:
        stream, mode = staging._open_regular(path)
    except FileNotFoundError:
        return None
    with stream:
        info = os.fstat(stream.fileno())
        if private and (mode & 0o077 or info.st_uid != os.geteuid() or info.st_nlink != 1):
            raise ValueError('approval evidence file must be private')
        return json.load(stream)


def _files(bundle):
    if bundle is None:
        return {}
    result = {}
    for path in sorted(bundle.rglob('*')):
        if path.is_dir():
            result[path.relative_to(bundle).as_posix()] = {'type': 'directory'}
            continue
        stream, mode = staging._open_regular(path)
        with stream:
            result[path.relative_to(bundle).as_posix()] = {
                'type': 'file', 'sha256': file_digest(stream, 'sha256').hexdigest(),
                'executable': mode & 0o111,
            }
    return result


def _context(state, ticket, rec, *, recovering=False):
    root = drawer_root(state)
    records = discover_skills([root])[0] if (root / 'drawers').is_dir() else []
    active = {r.slug: r for r in records}
    if len(active) != len(records) or any(r.path.resolve() != r.path.absolute() for r in records):
        raise ValueError('duplicate or linked active guides; reconcile before approval')
    base = active.pop(rec.slug, None)
    if recovering and base and base.path.parent != staging._target(state, ticket):
        raise ValueError('proposal conflicts with an active guide in another location')
    if not recovering:
        _check_target(state, ticket, base)
    with SkillGraph(state, read_only=True) as graph:
        links = [list(row) for row in graph.db.execute(
            "SELECT src, dst, relation, origin FROM edges WHERE origin != 'inferred' "
            'AND (src = ? OR dst = ?) ORDER BY src, dst, relation, origin', (rec.slug, rec.slug)
        ) if (row[1] if row[0] == rec.slug else row[0]) in active]
    linked = tuple(row[1] if row[0] == rec.slug else row[0] for row in links)
    neighborhood = Neighborhood(state, active)
    ranked = neighborhood.rank([_positive(rec.description), *_prose_blocks(rec.body)], linked=linked)
    terms = _terms(rec.description + '\n' + rec.body)
    neighbors = []
    for slug in dict.fromkeys((*linked, *ranked)):
        item = active[slug]
        neighbors.append(dict(slug=slug, path=str(item.path), description=item.description,
                              digest=staging._bundle(item.path.parent), evidence_current=evidence.current(state, item.path),
                              lexical_overlap=round(_jaccard(terms, _terms(item.description + '\n' + item.body)), 3),
                              same_procedure=rec.body.strip() == item.body.strip()))
    return dict(revision=ticket['revision'], bundle_digest=ticket['bundle_digest'],
                target=str(staging._target(state, ticket)), base_digest=ticket['base_digest'],
                mode=neighborhood.mode, neighbors=neighbors, relationships=links), base


def inspect(state: Path, revision: str) -> dict:
    directory, ticket, rec = _proposal(state, revision)
    marker = staging._evidence(state, revision) / 'activation.json'
    if staging._activation_identity(marker) is not None:
        raise ValueError('publication already started; retry the original approval')
    context, base = _context(state, ticket, rec)
    staged = _files(rec.path.parent)
    installed = _files(base.path.parent if base else None)
    comparison = [dict(path=name, staged=str(rec.path.parent / name) if name in staged else None,
                       active=str(base.path.parent / name) if name in installed else None,
                       before=installed.get(name), after=staged.get(name),
                       change=('added' if name not in installed else 'removed' if name not in staged else
                               'unchanged' if installed[name] == staged[name] else 'modified'))
                  for name in sorted(staged.keys() | installed.keys())]
    risks = []
    if base:
        risks.append('replaces an active bundle')
    if any(name != 'SKILL.md' for name in staged):
        risks.append('review supporting files directly; no file is executed')
    if ticket['kind'] == 'script' or rec.scripts or any(entry.get('executable') for entry in staged.values()):
        risks.append('contains scripts or executable files')
    if any(item['same_procedure'] or item['lexical_overlap'] >= 0.25 for item in context['neighbors']):
        risks.append('possible overlapping active procedure')
    if any(not item['evidence_current'] for item in context['neighbors']):
        risks.append('some active neighbors have stale evidence')
    if any(row[2] == 'conflicts_with' for row in context['relationships']):
        risks.append('declared conflict with an active guide')
    broken = find_broken_links(rec)
    if any(broken.values()):
        parts = [f"{k}={len(v)}" for k, v in broken.items() if v]
        risks.append(f"contains broken or escaping relative links ({', '.join(parts)})")
    receipt = _private(state / 'skill-approvals') / (revision + '.inspection.json')
    _atomic_write(receipt, staging._json(context))
    return dict(**context, inspection=str(receipt), ticket=str(directory / 'ticket.json'), skill=str(rec.path),
                broken_links=broken, files=comparison, risks=risks, guide_diff=list(unified_diff(
                    base.raw.splitlines() if base else [], rec.raw.splitlines(),
                    fromfile=str(base.path) if base else '/dev/null', tofile=str(rec.path), lineterm='')))


def _check_model(reviews, ticket):
    index = _read(reviews / 'index.json') or {}
    job = index.get('jobs', {}).get('stage:' + ticket['slug'], {})
    if job.get('stage_revision') != ticket['revision']:
        return
    status = job.get('status')
    if status in {'manual', 'pending'} or (status == 'ready' and job.get('action') == 'keep'):
        return
    raise ValueError('current staged model decision does not permit manual approval')


def approve(state: Path, revision: str, reason: str) -> dict:
    reason = reason.strip()
    if not reason:
        raise ValueError('approval requires a nonempty reason')
    _, ticket, rec = _proposal(state, revision)
    receipts = _private(state / 'skill-approvals')
    inspection = _read(receipts / (revision + '.inspection.json'), private=True)
    if not inspection:
        raise ValueError('inspect the exact staged revision before approval')
    root = drawer_root(state)
    staging._directory(root)
    reviews = root / 'reviews'
    staging._directory(reviews)
    reviews.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Review checkpoints are also written outside the shared lock, during model runs.
    fd = os.open(reviews / '.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _check_model(reviews, ticket)
        intake.check_inputs(state, ticket, rec)
        marker = staging._evidence(state, revision) / 'activation.json'
        recovering = staging._activation_identity(marker) is not None
        context, _ = _context(state, ticket, rec, recovering=recovering)
        if context != inspection:
            raise ValueError('inspection is stale; inspect the exact revision again')
        path = receipts / (revision + '.approval.json')
        if recovering:
            prior = _read(path, private=True)
            if not prior or prior['inspection'] != inspection or prior['reason'] != reason:
                raise ValueError('retry with the original approval reason')
        else:
            approval = dict(inspection=inspection, reason=reason, approved_at=datetime.now(timezone.utc).isoformat())
            _atomic_write(path, staging._json(approval))
        result = staging.publish_stage(state, ticket)
        with SkillGraph(state) as graph:
            graph.sync()
    return dict(**result, approval=str(path))
