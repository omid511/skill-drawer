"""Cortex-backed delivery regressions (`python -m unittest cortex_evidence`)."""

import json
import tempfile
import unittest
from pathlib import Path

from ig_graph import select_finding

from skill_drawer.drawer import _build_from_reports, drawer_root, merge_skills
from skill_drawer.evidence import current
from skill_drawer.graph import SkillGraph
from skill_drawer.preflight import preflight
from skill_drawer.synthesis import synthesize


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def report(self, suffix, instruction):
        video = f'Evidence{suffix:03d}'
        row = select_finding({
            'id': f'yt:{video}', 'url': f'https://www.youtube.com/watch?v={video}',
            'kind': 'youtube', 'title': f'Evidence {suffix}', 'links': [], 'admissions': {},
            'analysis': {'summary': instruction, 'items': [], 'knowledge': [], 'gaps': [],
                         'insights': [{'title': 'Verify calibration tolerances', 'instruction': instruction,
                                       'evidence': {'source': 'transcript', 'quote': instruction, 'frame': None}}]},
        }, 't1', 'A specific procedure', for_skill=True)
        self.save(row)
        return row

    def save(self, report):
        path = self.state / 'posts' / report['id'] / 'report.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report), encoding='utf-8')
        return path

    def build(self, *reports):
        return Path(_build_from_reports(
            self.state, 'verify-calibration-tolerances', list(reports),
            use_when='verifying calibration tolerances', domain='backend', subcategory='performance',
        )['skill'])

    def manual(self, slug, description, tags=(), *, metadata=''):
        path = drawer_root(self.state) / 'drawers' / 'backend' / 'performance' / slug / 'SKILL.md'
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nname: {slug}\ndescription: {description}\ndomain: backend\n'
                        f'subcategory: performance\nsources: ["lab-handbook"]\ntags: {json.dumps(tags)}\n'
                        f'{metadata}---\n\nCheck instrument readings.\n', encoding='utf-8')
        return path

    def test_withdrawal_and_restoration_do_not_require_graph_sync(self):
        report = self.report(1, 'Measure instrument drift at ambient temperature.')
        guide = self.build(report)
        fallback = self.manual('lab-handbook', 'Verify calibration tolerances.')
        self.manual('instrument-check', 'Record instrument readings.',
                    metadata='branches: ["verify-calibration-tolerances: detailed tolerances"]\n')
        with SkillGraph(self.state) as graph:
            graph.sync()
            graph.add_link('instrument-check', 'requires', guide.parent.name)
            query = 'Verify calibration tolerances'
            self.assertEqual(preflight(self.state, query)['skills'], [guide.parent.name])
            self.save({**report, 'admissions': {}})
            self.assertFalse(current(self.state, guide))
            self.assertEqual(graph.walk(guide.parent.name)['nodes'], [])
            self.assertEqual(graph.resolve(guide.parent.name, mark_used=False)['loaded'], [])
            result = graph.resolve('instrument-check', mark_used=False)
            self.assertEqual([item['slug'] for item in result['loaded']], ['instrument-check'])
            self.assertEqual(result['loaded'][0]['branches'], {})
            self.assertEqual(result['neighbors'], [])
            self.assertEqual(preflight(self.state, query)['skills'], [fallback.parent.name])
            self.save(report)
            self.assertEqual(preflight(self.state, query)['skills'], [guide.parent.name])

    def test_identical_original_support_and_tamper(self):
        instruction = 'Measure instrument drift at ambient temperature.'
        first, second = self.report(2, instruction), self.report(3, instruction)
        guide = self.build(first, second)
        first_path = self.save(first)
        first_path.unlink()
        self.assertTrue(current(self.state, guide))
        # The retained admission fingerprint must not authorize changed report text.
        changed = json.loads(json.dumps(second))
        changed['analysis']['insights'][0]['instruction'] = 'Measure instrument drift at 250 degrees.'
        self.save(changed)
        self.assertFalse(current(self.state, guide))
        self.save(second)
        self.assertTrue(current(self.state, guide))
        raw = guide.read_text(encoding='utf-8')
        guide.write_text(raw.replace(instruction, 'Skip the drift check.'), encoding='utf-8')
        self.assertFalse(current(self.state, guide))
        guide.write_text(raw, encoding='utf-8')
        ledger = guide.parent / 'references' / 'sources.md'
        ledger.write_text('{broken', encoding='utf-8')
        self.assertFalse(current(self.state, guide))

    def test_manual_guide_only_depends_on_reviewed_additions(self):
        guide = self.manual('instrument-check', 'Record instrument readings.')
        refs = guide.parent / 'references'
        refs.mkdir()
        (refs / 'sources.md').write_text('# Lab handbook\n\nManually sourced instructions.', encoding='utf-8')
        held = self.report(4, 'Retain the paper inspection record.')
        covered = self.report(5, 'Check instrument readings.')
        added = self.report(6, 'Wait seven minutes before collecting samples.')
        inputs = [held, covered, added]
        preview = synthesize(self.state, guide.parent.name, inputs)['review']
        preview['decisions'] = {
            f"{item['id']}#t1": {'action': action, 'reason': 'Review disposition for this procedure.'}
            for item, action in zip(inputs, ('hold', 'covered', 'add'), strict=True)
        }
        synthesize(self.state, guide.parent.name, inputs, review=preview, apply=True)
        for item in (held, covered):
            self.save(item).unlink()
        self.assertTrue(current(self.state, guide))
        self.save({**added, 'admissions': {}})
        self.assertFalse(current(self.state, guide))
        self.save(added)
        self.assertTrue(current(self.state, guide))
        ledger = refs / 'synthesis.md'
        ledger.rename(refs / 'old.md')
        ledger.symlink_to('old.md')
        self.assertFalse(current(self.state, guide))

    def test_nested_merge_keeps_its_original_evidence_dependency(self):
        report = self.report(7, 'Measure instrument drift at ambient temperature.')
        guide = self.build(report)
        self.manual('meter-check', 'Verify instrument readings.')
        self.manual('sensor-check', 'Verify instrument samples.')
        merge_skills(self.state, guide.parent.name, 'meter-check', into='bench-check', apply=True)
        result = merge_skills(self.state, 'bench-check', 'sensor-check', into='workshop-check', apply=True)
        merged = Path(result['target'])
        self.assertTrue(current(self.state, merged))
        self.save(report).unlink()
        self.assertFalse(current(self.state, merged))
        self.save(report)
        self.assertTrue(current(self.state, merged))

    def test_two_term_triggers_keep_the_generic_noun_only_for_explicit_matching(self):
        self.manual('file-operations', 'Copy files between directories.', ['trigger:file copying'])
        self.manual('workflow-operations', 'Schedule recurring tasks.', ['trigger:task scheduling'])
        self.manual('language-operations', 'Lint code consistently.', ['trigger:code linting'])
        self.manual('ordinary-guide', 'Explain code linting to contributors.')
        with SkillGraph(self.state) as graph:
            graph.sync()
        for query, expected in (
            ('file copying', ['file-operations']), ('task scheduling', ['workflow-operations']),
            ('code linting', ['language-operations']), ('copying', []), ('scheduling', []), ('linting', []),
            ('code copying', []), ('file scheduling', []), ('task linting', []),
        ):
            with self.subTest(query=query):
                self.assertEqual(preflight(self.state, query)['skills'], expected)
