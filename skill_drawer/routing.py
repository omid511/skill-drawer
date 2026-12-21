"""Explain real preflight decisions and replay explicitly saved local corrections."""
import json
import re
from hashlib import sha256

from .drawer import _validate_slug
from .neighborhood import _atomic_write
from .preflight import ENVELOPE_LIMIT, INPUT_LIMIT, normalize_prompt, preflight
from .staging import _open_regular


_PRIVATE_PROMPT = re.compile(
    r'-----BEGIN [^\n-]*PRIVATE KEY-----'
    r'|(?<![a-z0-9])(?:api[-_ ]?key|(?:access|auth|refresh)[-_ ]?token|secret|password|passwd|authorization)'
    r'\s*["\']?\s*[:=]\s*\S'
    r'|\b(?:bearer|basic)\s+[a-z0-9._+/=-]{12,}'
    r'|\b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{12,}|github_pat_[a-z0-9_]{12,}'
    r'|xox[baprs]-[a-z0-9-]{12,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b'
    r'|://[^/\s:@]+:[^/\s@]+@'
    r'|[\w.+-]+@[\w.-]+\.[a-z]{2,}\b'
    r'|(?:^|\n)\s*(?:\[[^\]\n]+\]\s*)?(?:user|assistant|system|developer|human|bot|tool)\s*:'
    r'|</?(?:user_request|user|assistant|system|developer|transcript|conversation|t3_code_instructions'
    r'|runtime_info|pull_request_linking|system_message|additional_metadata)\b'
    r'|<\|(?:im_start|im_end|start_header_id|end_header_id)\|>'
    r'|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]',
    re.IGNORECASE,
)


def _safe_prompt(task):
    return isinstance(task, str) and 0 < len(task) <= INPUT_LIMIT and not _PRIVATE_PROMPT.search(task)


def _case_id(task, workflow):
    digest = sha256(task.encode()).hexdigest()[:16]
    return digest if workflow is None else f'{workflow}:{digest}'


def _slug(name):
    try:
        return _validate_slug(name)
    except ValueError:
        raise ValueError('expected lowercase kebab-case slugs') from None


def _slugs(names):
    if not isinstance(names, list):
        raise ValueError('expected a list of slugs')
    return {_slug(name) for name in names}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate routing case field')
        result[key] = value
    return result


def _explain(state, task, skill, workflow):
    trace = {}
    result = preflight(state, task, trace=trace, workflow=workflow)
    if skill:
        fallback = 'not active' if result['status'] in {'ready', 'empty'} else result['status']
        trace = {_validate_slug(skill): trace.get(skill, dict(reason=fallback))}
    else:
        trace = {name: row for name, row in trace.items() if 'score' in row or 'tokens' in row
                 or row['reason'] == 'excluded by description'}
    return dict(status=result['status'], skills=result['skills'], body_tokens=result['body_tokens'], decisions=trace)


def _cases(path):
    try:
        file, _ = _open_regular(path)
    except FileNotFoundError:
        return {}
    try:
        with file:
            cases = json.load(file, object_pairs_hook=_unique_object)
        if not isinstance(cases, dict):
            raise ValueError
        for key, case in cases.items():
            if not isinstance(case, dict) or case.keys() - {'task', 'workflow', 'missing', 'irrelevant', 'recovered'}:
                raise ValueError
            task = case['task']
            workflow = _validate_slug(case['workflow']) if 'workflow' in case else None
            missing = _slugs(case['missing'])
            irrelevant = _slugs(case['irrelevant'])
            recovered = _slugs(case.get('recovered', []))
            if (not _safe_prompt(task) or normalize_prompt(task).strip() != task or key != _case_id(task, workflow)
                    or not (missing or irrelevant) or missing & irrelevant or not recovered <= missing):
                raise ValueError
    except (ValueError, KeyError, RecursionError):
        raise ValueError('invalid routing cases') from None
    return cases


def _score(state, key, case, *, graph=None):
    result = preflight(state, case['task'], workflow=case.get('workflow'), graph=graph)
    actual = result['skills']
    missing = sorted(set(case['missing']) - set(actual))
    irrelevant = sorted(set(case['irrelevant']).intersection(actual))
    passed = not (missing or irrelevant) and result['status'] not in {'unavailable', 'oversize'}
    return dict(id=key, passed=passed, status=result['status'], actual=actual, missing=missing, irrelevant=irrelevant,
                **{field: case[field] for field in ('workflow', 'recovered') if field in case})


def run(state, args):
    path = state / 'routing-cases.json'
    if args.command == 'explain':
        return _explain(state, args.task, args.skill, args.workflow)
    if args.check:
        if args.task is not None or args.missing or args.irrelevant or args.recovered or args.workflow is not None:
            raise ValueError('--check does not accept a prompt, workflow, or corrections')
        rows = [_score(state, key, case) for key, case in _cases(path).items()]
        return dict(cases=rows, failed=[row['id'] for row in rows if not row['passed']])
    if not args.task or len(args.task) > ENVELOPE_LIMIT or not (args.missing or args.irrelevant or args.recovered):
        raise ValueError('provide a sanitized test prompt and --missing, --irrelevant, or --recovered SLUG')
    task = normalize_prompt(args.task).strip()
    if not _safe_prompt(task) or normalize_prompt(task).strip() != task:
        raise ValueError('provide a nonempty, bounded, sanitized reproduction without secrets or transcripts')
    workflow = _slug(args.workflow) if args.workflow is not None else None
    recovered = _slugs(args.recovered)
    missing = _slugs(args.missing) | recovered
    irrelevant = _slugs(args.irrelevant)
    if missing & irrelevant:
        raise ValueError('a skill cannot be both required and irrelevant')
    key = _case_id(task, workflow)
    cases = _cases(path)
    case = dict(task=task, missing=sorted(missing), irrelevant=sorted(irrelevant))
    if workflow is not None:
        case['workflow'] = workflow
    if recovered:
        case['recovered'] = sorted(recovered)
    cases[key] = case
    score = _score(state, key, case)
    _atomic_write(path, json.dumps(cases, ensure_ascii=False, indent=2).encode())
    return dict(saved=str(path), **score)
