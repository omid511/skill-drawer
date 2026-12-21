"""Offline comparison only. Never load an encoder from a preflight hook."""

import json
from pathlib import Path
from time import monotonic

from skill_drawer import encoder, settings
from skill_drawer.discovery import workflow_cases
from skill_drawer.graph import SkillGraph, _EXCLUDED_USE, _rank_inputs, _scope_terms
from skill_drawer.preflight import preflight
from skill_drawer.query import _QUERY_EXCLUSION


def main():
    contract = json.loads(Path(__file__).with_name('demo-workflow.json').read_text())
    holdout = json.loads(Path(__file__).with_name('workflow_holdout.json').read_text())
    root = contract['workflow']
    if root != holdout['workflow'] or not encoder.available():
        raise ValueError('need matching workflow and installed, verified local encoder')
    state = settings.default_state_dir()
    targets = sorted({stage['skill'] for stage in contract['stages'].values()})
    with SkillGraph(state, read_only=True) as graph:
        parent = graph.resolve(root, hops=0, mark_used=False, preflight=True)['loaded'][0]
        if parent['slug'] != root or set(targets) - {root} - parent['branches'].keys():
            raise ValueError('workflow root or eligible branch missing')
        descriptions, exclusions = [], []
        for slug in targets:
            record = graph.db.execute('SELECT description, tags_json, subcategory FROM skills WHERE slug=?', (slug,)).fetchone()
            descriptions.append(_EXCLUDED_USE.split(record[0], 1)[0] + ' ' + parent['branches'].get(slug, ''))
            exclusions.append(_rank_inputs(slug, *record, True)[4])
        vectors = None
        gains, errors, baseline_errors, times = 0, [], [], []
        for split, cases in [('holdout', holdout['cases']), ('contract', workflow_cases(contract))]:
            for case in cases:
                start = monotonic()
                prompt = case['prompt']
                workflow = root if split == 'holdout' else case.get('workflow')
                trace = {}
                route = preflight(state, prompt, graph=graph, workflow=workflow, trace=trace)
                expected = [case['skill']] if 'skill' in case else []
                candidate = route['skills']
                if (workflow and route['status'] == 'empty' and not _QUERY_EXCLUSION.search(prompt)
                        and not any(item['reason'] == 'ambiguous handoff' for item in trace.values())):
                    if vectors is None:
                        vectors = encoder.encode(descriptions)
                    scores = vectors @ encoder.encode([prompt])[0]
                    first, second = scores.argsort()[-2:][::-1]
                    scope = _scope_terms(prompt)
                    if (scores[first] >= .55 and scores[first] - scores[second] >= .10
                            and not any(group <= scope for group in exclusions[first])):
                        candidate = preflight(state, targets[first], graph=graph)['skills']
                times.append(monotonic() - start)
                if split == 'contract' and route['skills'] != expected:
                    baseline_errors.append(case['id'])
                if candidate != expected and (candidate or not expected or split == 'contract'):
                    errors.append(case['id'])
                if split == 'holdout' and candidate == expected and candidate != route['skills'] and expected:
                    gains += 1
                print(json.dumps(dict(split=split, id=case['id'], expected=expected, baseline=route['skills'],
                                      candidate=candidate, status=route['status'], ms=round(times[-1] * 1000, 1))))
                if route['status'] in {'oversize', 'unavailable'}:
                    errors.append(case['id'])
        print(json.dumps(dict(gains=gains, errors=errors, baseline_errors=baseline_errors, peak_ms=round(max(times)*1000, 1),
                              eligible=gains >= 4 and not errors and not baseline_errors and max(times) < 1.5)))


if __name__ == '__main__':
    main()
