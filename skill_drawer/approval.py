"""Local approval; callers hold the shared Drawer writer lock."""

import json
import os
import re
import stat
from datetime import datetime, timezone
from difflib import unified_diff
from hashlib import file_digest
from pathlib import Path

from . import evidence, intake, settings, staging
from ._platform import HAS_POSIX_PERMS, file_lock, is_private_stat
from .cortex_queue import _check_target, _declares_conflict, _procedure, _script_guide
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
    if not is_private_stat(info):
        raise ValueError('approval evidence directory must be private')
    return path


def _read(path, *, private=False):
    try:
        stream, mode = staging._open_regular(path)
    except FileNotFoundError:
        return None
    with stream:
        info = os.fstat(stream.fileno())
        if private and (not is_private_stat(info) or (HAS_POSIX_PERMS and info.st_nlink != 1)):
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
    procedure = _procedure(rec)
    duplicate = procedure and any(_procedure(item) == procedure for item in active.values())
    conflict = (_declares_conflict(rec, active) or any(_declares_conflict(item, {rec.slug}) for item in active.values())
                or any(row[2] == 'conflicts_with' for row in links))
    risks = []
    if duplicate or any(item['same_procedure'] or item['lexical_overlap'] >= 0.25 for item in neighbors):
        risks.append('possible overlapping active procedure')
    if any(not item['evidence_current'] for item in neighbors):
        risks.append('some active neighbors have stale evidence')
    if conflict:
        risks.append('declared conflict with an active guide')
    return dict(revision=ticket['revision'], bundle_digest=ticket['bundle_digest'],
                target=str(staging._target(state, ticket)), base_digest=ticket['base_digest'],
                mode=neighborhood.mode, neighbors=neighbors, relationships=links), base, risks


def _bundle_risks(ticket, rec, staged, broken):
    risks = []
    if ticket['base_digest'] is not None:
        risks.append('replaces an active bundle')
    if any(name != 'SKILL.md' for name in staged):
        risks.append('review supporting files directly; no file is executed')
    if (ticket['kind'] == 'script' or rec.scripts or _script_guide(rec)
            or any(entry.get('executable') for entry in staged.values())):
        risks.append('contains scripts or executable files')
    if any(broken.values()):
        parts = [f"{k}={len(v)}" for k, v in broken.items() if v]
        risks.append(f"contains broken or escaping relative links ({', '.join(parts)})")
    return risks


def _agent_blocker(ticket, rec, risks):
    folder = settings.load()['agent_review_dir']
    if not folder:
        return 'agent review is disabled'
    if ticket['kind'] != 'import' or ticket['force'] or not rec.sources or not _procedure(rec):
        return 'agent review requires a new sourced procedure imported without force'
    root = Path(folder)
    source = root / rec.slug
    if ticket['inputs'].get('path') != str(source):
        return 'not a direct import from the configured agent review directory'
    for path in (root, source):
        if not staging._directory(path):
            return 'missing agent review directory or bundle'
        info = path.stat()
        if not is_private_stat(info):
            return 'agent review directory and bundle must be private and user-owned'
    return '; '.join(risks) or None


def inspect(state: Path, revision: str) -> dict:
    directory, ticket, rec = _proposal(state, revision)
    marker = staging._evidence(state, revision) / 'activation.json'
    if staging._activation_identity(marker) is not None:
        raise ValueError('publication already started; retry the original approval')
    context, base, risks = _context(state, ticket, rec)
    staged = _files(rec.path.parent)
    installed = _files(base.path.parent if base else None)
    comparison = [dict(path=name, staged=str(rec.path.parent / name) if name in staged else None,
                       active=str(base.path.parent / name) if name in installed else None,
                       before=installed.get(name), after=staged.get(name),
                       change=('added' if name not in installed else 'removed' if name not in staged else
                               'unchanged' if installed[name] == staged[name] else 'modified'))
                  for name in sorted(staged.keys() | installed.keys())]
    broken = find_broken_links(rec)
    risks.extend(_bundle_risks(ticket, rec, staged, broken))
    if ticket['kind'] == 'package':
        risks.extend(ticket['inputs']['risks'])
    blocked = _model_blocker(drawer_root(state) / 'reviews', ticket)
    try:
        intake.check_inputs(state, ticket, rec)
    except ValueError as exc:
        blocked = str(exc)
    agent_blocker = blocked or _agent_blocker(ticket, rec, risks)
    receipt = _private(state / 'skill-approvals') / (revision + '.inspection.json')
    _atomic_write(receipt, staging._json(context))
    preflight_cap = settings.load()['budget']
    budget_check = {
        'tokens': rec.tokens,
        'lines': rec.lines,
        'soft_token_cap': 1200,
        'preflight_token_cap': preflight_cap,
        'line_cap': 150,
        'over_soft_cap': rec.tokens > 1200 or rec.lines > 150,
        'over_preflight_cap': rec.tokens > preflight_cap,
    }
    routing_check: dict = {'probe': '', 'matched_self': False, 'selected': [], 'collisions': []}
    probe = re.sub(r'^(?:Use\s+(?:when|for)\s+)', '', _positive(rec.description).strip(), flags=re.I) or rec.name
    if probe:
        routing_check['probe'] = probe[:200]
        try:
            with SkillGraph(state, read_only=True) as graph:
                walked = graph.resolve(probe, hops=0, max_nodes=3, token_budget=preflight_cap,
                                       mark_used=False, preflight=True, preview=rec)
                selected = [n['slug'] for n in walked.get('loaded', [])]
                routing_check['selected'] = selected
                routing_check['matched_self'] = rec.slug in selected
                routing_check['collisions'] = [s for s in selected if s != rec.slug]
        except Exception:
            pass
    suggested_edges = [
        {'slug': item['slug'], 'domain': item.get('domain'), 'similarity': item.get('similarity')}
        for item in context.get('neighbors', [])[:4]
        if item.get('slug') and item['slug'] != rec.slug
    ]
    return dict(**context, inspection=str(receipt), ticket=str(directory / 'ticket.json'), skill=str(rec.path),
                approval_blocker=blocked, agent_blocker=agent_blocker,
                budget_check=budget_check, routing_check=routing_check, suggested_edges=suggested_edges,
                findings=ticket['inputs'].get('findings', []), trust=ticket['inputs'].get('trust', []),
                semantic=ticket['inputs'].get('semantic'),
                package=ticket['inputs'].get('package'), broken_links=broken, files=comparison, risks=risks, guide_diff=list(unified_diff(
                    base.raw.splitlines() if base else [], rec.raw.splitlines(),
                    fromfile=str(base.path) if base else '/dev/null', tofile=str(rec.path), lineterm='')))


def _model_blocker(reviews, ticket):
    if not staging._directory(reviews):
        return None
    index = _read(reviews / 'index.json') or {}
    job = index.get('jobs', {}).get('stage:' + ticket['slug'], {})
    if job.get('stage_revision') != ticket['revision']:
        return
    status = job.get('status')
    if status in {'manual', 'pending'} or (status == 'ready' and job.get('action') == 'keep'):
        return
    return f"current staged model decision does not permit approval: {status} / {job.get('action')}"


def approve(state: Path, revision: str, reason: str, *, by_agent: bool = False, trusted_update: bool = False) -> dict:
    reviewer = 'agent' if by_agent else 'trusted-update' if trusted_update else 'human'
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
    with file_lock(reviews / '.lock', nonblocking=True, mode='w'):
        if blocked := _model_blocker(reviews, ticket):
            raise ValueError(blocked)
        intake.check_inputs(state, ticket, rec)
        marker = staging._evidence(state, revision) / 'activation.json'
        recovering = staging._activation_identity(marker) is not None
        context, base, risks = _context(state, ticket, rec, recovering=recovering)
        if context != inspection:
            raise ValueError('inspection is stale; inspect the exact revision again')
        path = receipts / (revision + '.approval.json')
        if recovering:
            prior = _read(path, private=True)
            if not prior or prior['inspection'] != inspection or prior['reason'] != reason:
                raise ValueError('retry with the original approval reason')
            if prior.get('reviewer', 'human') != reviewer:
                raise ValueError('retry with the original reviewer')
        else:
            if trusted_update:
                from .packages import _risks, _same_header, _authorized

                if (ticket['kind'] != 'package' or not ticket['inputs']['previous'] or not base or risks
                        or not _authorized(ticket['inputs']) or ticket['inputs']['risks']
                        or not _same_header(rec, base) or _risks(rec, base)
                        or set(_files(base.path.parent)) != {'SKILL.md'}
                        or _bundle_risks(ticket, rec, _files(rec.path.parent), find_broken_links(rec)) != ['replaces an active bundle']):
                    raise ValueError('trusted updates require a clean text-only change')
            if by_agent:
                risks.extend(_bundle_risks(ticket, rec, _files(rec.path.parent), find_broken_links(rec)))
                if blocked := _agent_blocker(ticket, rec, risks):
                    raise ValueError(blocked)
            approval = dict(inspection=inspection, reviewer=reviewer, reason=reason,
                            approved_at=datetime.now(timezone.utc).isoformat())
            _atomic_write(path, staging._json(approval))
        result = staging.publish_stage(state, ticket)
        with SkillGraph(state) as graph:
            graph.sync()
    return dict(**result, approval=str(path))
