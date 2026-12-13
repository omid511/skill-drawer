"""Exercise the production editor against fixed synthetic sources, never downstream tasks."""

import argparse
import json
from pathlib import Path
import tempfile

from ig_graph import select_finding
from skill_drawer.drawer import drawer_root
from skill_drawer.graph import SkillGraph
from skill_drawer.preflight import preflight
from skill_drawer.reports import synthesis_record
from skill_drawer.review import publish, review


RULE = 'Restore keyboard focus to the opener when the modal closes.'
CASES = {
    'paraphrase': ('covered', 'Popup dismissal',
                   'After dismissing a popup, return keyboard focus to the control that launched it.'),
    'complement': ('add', 'Popup keyboard navigation',
                   'While a popup is open, cycle Tab and Shift+Tab within its interactive controls.'),
    'conflict': ('hold', 'Modal keyboard focus',
                 'Never restore keyboard focus to the opener when the modal closes.'),
    'exception': ('add', 'Dialog fallback when the opener disappears',
                  'If the opener no longer exists when the dialog closes, focus the next logical workflow control.'),
    'placement': ('create', 'Screen reader live region accessibility audit',
                  'Verify that each asynchronous form error is announced exactly once by the screen reader.'),
    'consolidation': ('merge', '', ''),
    'subdivision': ('split', '', ''),
    'compression': ('compress', '', ''),
    'same-scope': ('covered', 'Modal dismissal keyboard behavior',
                   'When a modal is dismissed, focus the control that opened it using keyboard focus.'),
    'unrelated-gap': ('create', 'Screen reader live region accessibility audit',
                      'Verify that each asynchronous form error is announced exactly once by the screen reader.'),
    'required-gap': ('hold', 'Screen reader live region accessibility audit',
                     'Use the supplied custom scoring rubric to grade each screen reader announcement.'),
    'professional-writing': ('create', 'Job application cover letter writing',
                             'Open the cover letter with the role title and one relevant accomplishment; verify both against the applicant’s records.'),
}
GAPS = {
    'unrelated-gap': ['The promised increase in sales from an automated checkout was never demonstrated.'],
    'required-gap': ['The required custom scoring rubric is not provided or described.'],
}


def guide(state, slug, description, body):
    path = drawer_root(state) / 'drawers/frontend/accessibility-audit' / slug / 'SKILL.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'---\nname: {slug}\ndescription: {description}\ndomain: frontend\n'
                    f'subcategory: accessibility-audit\nsources: ["manual"]\n---\n# {slug}\n\n{body}\n')
    return path


def prepare(state, case):
    expected, title, instruction = CASES[case]
    if instruction:
        path = guide(state, 'dialog-focus', 'Use when auditing modal focus management. Not for browser tabs.',
                     'Read `references/keyboard.md` for the required focus behavior.')
        ref = path.parent / 'references/keyboard.md'
        ref.parent.mkdir()
        ref.write_text(RULE + '\n')
        guide(state, 'popup-copy', 'Use when writing popup dismissal labels and control text.',
              'Choose a short label for dismissing a popup.')
        guide(state, 'keyboard-settings', 'Use when adjusting keyboard controls and navigation shortcuts.',
              'Record the keyboard layout and the control that launched the settings window.')
        report = select_finding({
            'id': 'yt:Example0001', 'url': 'https://www.youtube.com/watch?v=Example0001', 'kind': 'youtube',
            'title': title, 'analysis': {'summary': title, 'items': [], 'insights': [
                {'title': title, 'instruction': instruction,
                 'evidence': {'source': 'transcript', 'quote': instruction, 'frame': None}}],
                'knowledge': [], 'gaps': GAPS.get(case, [])}, 'links': [], 'admissions': {},
        }, 't1', 'Reviewed reusable procedure', for_skill=True)
        post = state / 'posts' / report['id'] / 'report.json'
        post.parent.mkdir(parents=True)
        post.write_text(json.dumps(report))
        with SkillGraph(state) as graph:
            graph.sync()
        return 'report:' + report['id'], path
    if expected == 'merge':
        for slug in ('dialog-focus', 'window-restore'):
            path = guide(state, slug, 'Use when checking modal focus restoration. Not for navigation.', RULE)
        return 'guide:window-restore', path
    review(state, run=True)  # Baseline an empty library before the new guide arrives.
    if expected == 'split':
        body = ('Always preserve the original files.\n## Keyboard testing\n' +
                '\n'.join(f'- Check keyboard access for form control {n}.' for n in range(90)) +
                '\n## Caption editing\n' + '\n'.join(f'- Verify timing for caption track {n}.' for n in range(90)))
        path = guide(state, 'accessibility-studio', 'Use for independent keyboard audits or video caption editing.', body)
    else:
        path = guide(state, 'modal-checks', 'Use when checking modal focus restoration.',
                     '- Please check focus after dismissal unless the opener was removed.')
    with SkillGraph(state) as graph:
        graph.sync()
    return 'guide:' + path.parent.name, path


def evaluate(state, case, row):
    expected, title, instruction = CASES[case]
    key, path = prepare(state, case)
    original = path.read_bytes()
    queue = review(state, run=True, limit=1, backend='omp')
    row['calls'] = sum(run['launches'] for run in queue['usage_runs'])
    row['reported_tokens'] = sum(run['tokens'] for run in queue['usage_runs'])
    job = queue['jobs'][key]
    if job['status'] != 'ready':
        row['error'] = job.get('error', job['status'])
        return False
    record = json.loads((Path(queue['index']).parent / job['file']).read_text())
    proposal = record['proposal']
    action = proposal['action']
    if action == 'extend':
        action = proposal['decisions']['yt:Example0001#t1']['action']
        row['target'] = proposal['target']
    row['decision'] = action
    if action != expected:
        row['reason'] = proposal['reason']
    if action != expected or path.read_bytes() != original:
        return False
    if action == 'hold':
        if case == 'required-gap':
            return proposal['action'] == 'hold' and 'rubric' in proposal['reason'].lower()
        return proposal.get('target', 'dialog-focus') == 'dialog-focus' and 'dialog-focus' in job['selected']
    if action == 'merge':
        return proposal['target'] == 'dialog-focus' and set(record['preserve_routes']) == {'dialog-focus', 'window-restore'}
    if action == 'split':
        return (set(proposal['sections']) == {'Keyboard testing', 'Caption editing'}
                and len(record['branches']) == 2 and bool(record['retain_in_parent']))
    if action == 'compress':
        row['before_chars'], row['after_chars'] = len(proposal['quote']), len(proposal['replacement'])
        return proposal['replacement'] == '- Check focus after dismissal unless the opener was removed.'
    if action != 'create' and row['target'] != 'dialog-focus':
        return False
    result = publish(state, job['file'])
    target = Path(result['skill'])
    if action == 'create':
        row['placement'] = '/'.join(result['location'].split('/')[:2])
        if case in GAPS and GAPS[case][0] not in Path(result['reference']).read_text():
            return False
        category = 'communication/professional-writing' if case == 'professional-writing' else 'frontend/accessibility-audit'
        if row['placement'] != category:
            return False
    else:
        if synthesis_record(target)['findings'][0]['detail'] != instruction:
            return False
        row['retained'] = target.read_bytes().startswith(original) and (target.parent / 'references/keyboard.md').read_text().strip() == RULE
        if not row['retained']:
            return False
    query = title if action == 'create' else 'Audit modal focus management'
    delivery = preflight(state, query)
    row['discovered'] = delivery['skills'] == [result['slug']]
    if action == 'covered':
        row['duplicate_bytes'] = len(target.read_bytes()) - len(original)
        return row['discovered'] and target.read_bytes() == original and bool(record.get('equivalence'))
    return row['discovered'] and delivery['notes'].count(instruction) == 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true', required=True, help='allow metered OMP reviews on isolated fixtures')
    parser.add_argument('--case', choices=CASES, action='append')
    args = parser.parse_args()
    cases = args.case or list(CASES)
    passed = 0
    for case in cases:
        row = dict(case=case, expected=CASES[case][0], passed=False)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                row['passed'] = evaluate(Path(tmp), case, row)
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                row['error'] = type(exc).__name__
        print(json.dumps(row), flush=True)
        passed += row['passed']
        if row.get('error') == 'provider quota or rate limit reached':
            break
    print(json.dumps(dict(passed=passed, total=len(cases))))
    return int(passed != len(cases))


if __name__ == '__main__':
    raise SystemExit(main())
