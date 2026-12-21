"""Reviewed workflow expectations live outside the guides they protect."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from .drawer import load_skill_file
from .evidence import _Evidence
from .graph import SkillGraph, _EXCLUDED_USE, _trigger_groups
from .neighborhood import _atomic_write
from .packages import _active
from .preflight import preflight
from .routing import _cases, _safe_prompt, _score, _slug, _unique_object
from .staging import _json, _open_regular


def _read(path):
    stream, _ = _open_regular(path)
    with stream:
        data = json.load(stream, object_pairs_hook=_unique_object)
    if not isinstance(data, dict):
        raise ValueError('expected workflow object')
    return data


def workflow_cases(contract):
    """Expand a stage inventory, not the set of cues that happen to exist today."""
    if contract.keys() != {'workflow', 'stages', 'controls'}:
        raise ValueError('expected workflow, stages and controls')
    root = _slug(contract['workflow'])
    stages, controls = contract['stages'], contract['controls']
    if root == 'off' or not isinstance(stages, dict) or not stages or not isinstance(controls, dict):
        raise ValueError('invalid workflow or empty stages')
    cases = []
    for name, stage in stages.items():
        _slug(name)
        if not isinstance(stage, dict) or stage.keys() != {'skill', 'explicit', 'short', 'paraphrase'}:
            raise ValueError(f'{name}: expected skill, explicit, short and paraphrase')
        skill = _slug(stage['skill'])
        for kind in ('explicit', 'short', 'paraphrase'):
            case = dict(id=f'{kind}-{name}', prompt=stage[kind], skill=skill)
            if kind != 'explicit':
                case['workflow'] = root
            cases.append(case)
    if root not in {case['skill'] for case in cases}:
        raise ValueError('include a stage for the workflow root')
    if not {'negative', 'unrelated', 'ambiguous'} <= controls.keys():
        raise ValueError('missing negative, unrelated or ambiguous control')
    cases.extend(dict(id=f'control-{_slug(name)}', prompt=text, workflow=root) for name, text in controls.items())
    seen = set()
    for case in cases:
        text = case['prompt']
        if not _safe_prompt(text) or not text.strip() or len(text) > 2000:
            raise ValueError('expected short, sanitized workflow examples')
        normalized = ' '.join(text.lower().split()).rstrip('.?!')
        if normalized in seen or normalized == case.get('skill'):
            raise ValueError('use distinct requests, not exact guide names')
        seen.add(normalized)
    return cases


def _contracts(state):
    try:
        contracts = _read(state / 'workflows.json')
    except FileNotFoundError:
        return {}
    for root, contract in contracts.items():
        if not isinstance(contract, dict) or contract.get('workflow') != root:
            raise ValueError('invalid workflow registry')
        workflow_cases(contract)
    return contracts


def _failures(graph, contracts):
    failed = []
    for root, contract in contracts.items():
        targets = {stage['skill'] for stage in contract['stages'].values()}
        branches = {row[0] for row in graph.db.execute(
            "SELECT dst FROM edges WHERE src=? AND relation='branch' AND origin='branch'", (root,))}
        failed.extend(f'{root}:missing-branch:{slug}' for slug in sorted(targets - branches - {root}))
        for case in workflow_cases(contract):
            target = case.get('skill')
            trace = {}
            route = preflight(graph.state, case['prompt'], workflow=case.get('workflow'), graph=graph, trace=trace)
            if (route['status'] in {'oversize', 'unavailable'} or route['skills'] != ([target] if target else [])
                    or route['knowledge']
                    or (target == root and route.get('workflow') != root)
                    or (case['id'].startswith('short-') and trace.get(target, {}).get('workflow') != root)):
                failed.append(f"{root}:{case['id']}")
    return failed


def _feedback_failures(graph, cases):
    for key, case in cases.items():
        row = _score(graph.state, key, case, graph=graph)
        if not row['passed']:
            yield f'feedback:{key}'


def check_workflows(state: Path, install: Path | None = None):
    contracts = _contracts(state)
    if install:
        contract = _read(install)
        workflow_cases(contract)
        root = contract['workflow']
        prior = contracts.get(root, {})
        if prior.get('stages', {}).keys() - contract['stages'].keys():
            raise ValueError('cannot drop required workflow stages')
        contracts[root] = contract
    records = _active(state)
    pending = sorted(contracts.keys() - records.keys())
    with SkillGraph(state, read_only=True) as graph:
        failed = _failures(graph, {k: v for k, v in contracts.items() if k not in pending})
        failed.extend(_feedback_failures(graph, _cases(state / 'routing-cases.json')))
    failed.extend(f'{slug}:missing-contract' for slug, rec in records.items()
                  if 'handoffs' in rec.frontmatter and slug not in contracts)
    if install and not failed:
        # A new workflow can be registered before its first approval, never reported as ready.
        _atomic_write(state / 'workflows.json', _json(contracts))
    return dict(workflows={k: len(v['stages']) for k, v in contracts.items()}, pending=pending,
                registered=bool(install and not failed), failed=failed + [f'{slug}:missing-root' for slug in pending])


def _probes(rec):
    description = _EXCLUDED_USE.split(rec.description, 1)[0].strip()
    if description:
        yield description
    for tag in rec.tags:
        if tag.startswith('trigger:'):
            groups = _trigger_groups(tag[8:])
            if len(groups) >= 2:
                yield ' '.join(min(group) for group in groups)
    # Distinguish overlapping descriptions without invoking the exact-slug shortcut.
    if description:
        yield f"{rec.slug.replace('-', ' ')}: {description}"


def guard_links(graph):
    contracts = _contracts(graph.state)
    cases = _cases(graph.state / 'routing-cases.json')
    if not contracts and not cases:
        return
    with SkillGraph(graph.state, read_only=True) as live:
        failed = set(_failures(graph, contracts)) - set(_failures(live, contracts))
        failed.update(set(_feedback_failures(graph, cases)) - set(_feedback_failures(live, cases)))
    if failed:
        raise ValueError('discovery regression: ' + ', '.join(sorted(failed)))


def guard_change(state: Path, *, draft=None, target=None, removed=()):
    """Project the exact proposed tree into an isolated copy, retaining manual graph edges."""
    records = _active(state)
    contracts = _contracts(state)
    cases = _cases(state / 'routing-cases.json')
    previous = None
    if draft is not None:
        rec = load_skill_file(draft / 'SKILL.md', inferred_domain=target.parent.parent.name,
                              inferred_subcategory=target.parent.name)
        previous = records.get(rec.slug)
        if rec.slug != target.name or (previous and previous.path.parent != target):
            raise ValueError('discovery: inconsistent guide identity')
        if 'handoffs' in rec.frontmatter and rec.slug not in contracts:
            raise ValueError('discovery: register workflow stages before activating handoffs')
        if rec.sources and rec.invocation == 'model':
            _Evidence(state)._guide(rec.path.absolute())
    active = {k: v for k, v in contracts.items() if k in records or (target and k == target.name)}
    if not active and not cases and (draft is None or not rec.sources or rec.invocation != 'model'):
        return
    for slug in removed:
        records.pop(slug, None)
    projected = SkillGraph(state, read_only=True)
    with SkillGraph(state, read_only=True) as live, closing(sqlite3.connect(':memory:')) as db:
        live.db.backup(db)
        db.row_factory = sqlite3.Row
        projected.db = db
        if draft is not None:
            projected._draft = records[rec.slug] = replace(rec, path=target / 'SKILL.md')
        projected._sync_records(list(records.values()))
        failed = _failures(projected, active)
        # An outstanding miss must not prevent unrelated fixes. Never regress a passing correction.
        if cases:
            failed.extend(sorted(set(_feedback_failures(projected, cases)) - set(_feedback_failures(live, cases))))
        if draft is not None and rec.sources and rec.invocation == 'model':
            def delivers(graph, prompt):
                return rec.slug in preflight(state, prompt, graph=graph)['skills']

            if not any(delivers(projected, prompt) for prompt in _probes(rec)):
                failed.append(f'{rec.slug}:not-discoverable')
            if previous:
                for prompt in _probes(previous):
                    if delivers(live, prompt) and not delivers(projected, prompt):
                        failed.append(f'{rec.slug}:lost-route')
                        break
        if failed:
            raise ValueError('discovery regression: ' + ', '.join(failed))
