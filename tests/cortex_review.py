"""Semantic review integration with the optional Cortex runtime."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

try:
    from tests import cortex_synthesis_maintenance as fixtures
except ImportError:
    import cortex_synthesis_maintenance as fixtures
from skill_drawer.drawer import _build_from_reports, _import_approved
from skill_drawer.graph import SkillGraph
from skill_drawer.preflight import preflight
from skill_drawer.review import publish, review
from skill_drawer.reviewer import Reviewer, validate


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.report = fixtures.SynthesisMaintenanceTests.reviewed_report(
            'NewCache001', 'Reject samples containing automatic retries.')
        self.path = self.state / 'posts' / self.report['id'] / 'report.json'
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(self.report))
        self.create = dict(action='create', name='cache-retries', use_when='auditing prompt cache retries',
                           domain='ai-research', subcategory='evals',
                           not_for='network debugging', reason='No existing workflow covers this check.')

    def test_rewrite_requires_exact_local_anchor_and_consistency_verdict(self):
        from skill_drawer.semantic_update import reconcile
        edit = dict(line=2, before='Review receipts.', after='Review invoices.', reason='Document changed.')
        old, new, local = 'Check receipts.', 'Check invoices.', '# Local\nReview receipts.\nKeep copies.'
        for changes, verdict, error in [
                ([dict(edit, line=1)], True, 'unanchored'),
                ([edit], False, 'contradiction'),
                ([edit], True, None)]:
            responses = [json.dumps({'edits': changes}), json.dumps({'consistent': verdict})]
            with patch('ig_enrich._omp', side_effect=responses):
                runner = Reviewer(self.state, 'omp', 1)
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        reconcile(old, new, local, runner)
                else:
                    revised, evidence = reconcile(old, new, local, runner)
                    self.assertEqual(revised, '# Local\nReview invoices.\nKeep copies.')
                    self.assertTrue(evidence['review_only'])

    def guide(self):
        original = fixtures.SynthesisMaintenanceTests.reviewed_report('OldCache001', 'Measure cached tokens per request.')
        path = self.path.parent.parent / original['id'] / 'report.json'
        path.parent.mkdir()
        path.write_text(json.dumps(original))
        made = _build_from_reports(self.state, 'cache-audit', [original], use_when='auditing prompt cache hits')
        return Path(made['skill'])

    def test_create_requires_current_approval_and_never_charges_for_discovery(self):
        with patch.object(Reviewer, 'ask', return_value=(self.create, 'omp')) as ask:
            self.assertEqual(review(self.state)['pending'], 1)
            result = review(self.state, run=True)
            self.assertEqual(result['reviewed'], 1)
            self.assertEqual(review(self.state, run=True)['usage_runs'], [])
            job = result['jobs']['report:yt:NewCache001']
            query = 'Audit prompt cache retries'
            self.assertEqual(preflight(self.state, query)['skills'], [])
            made = publish(self.state, job['file'])
            self.assertEqual(made['location'], 'ai-research/evals/cache-retries')
            self.assertIn('Reject samples containing automatic retries.', Path(made['skill']).read_text())
            self.assertEqual(preflight(self.state, query)['skills'], ['cache-retries'])
            with self.assertRaisesRegex(ValueError, 'stale'):
                publish(self.state, job['file'])
            self.assertEqual(ask.call_count, 1)

    def test_changed_guide_invalidates_extension_and_only_current_decision_publishes(self):
        guide = self.guide()
        proposal = dict(action='extend', target='cache-audit', reason='Related cache measurement.',
                        decisions={'yt:NewCache001#t1': dict(action='add', reason='Avoid retry bias.')})
        with patch.object(Reviewer, 'ask', return_value=(proposal, 'omp')):
            result = review(self.state, run=True, limit=1)
            old = result['jobs']['report:yt:NewCache001']['file']
            guide.write_text(guide.read_text() + '\nUse the staging dataset.\n')
            with self.assertRaisesRegex(ValueError, 'stale'):
                publish(self.state, old)
            result = review(self.state, run=True, limit=1)
            new = result['jobs']['report:yt:NewCache001']['file']
            self.assertNotEqual(old, new)
            self.assertTrue(publish(self.state, new)['applied'])
            self.assertIn('Use the staging dataset.', guide.read_text())
            self.assertEqual(guide.read_text().count('Reject samples containing automatic retries.'), 1)
            self.path.write_text(json.dumps({**self.report, 'admissions': {}}))
            self.assertIn('drift:yt:NewCache001:cache-audit', review(self.state)['jobs'])

    def test_invalid_claims_and_changed_admissions_do_not_publish(self):
        guide = self.guide()
        before = guide.read_bytes()
        invalid = dict(action='extend', target='cache-audit', reason='Duplicate.', decisions={
            'yt:NewCache001#t1': dict(action='covered', reason='Already present.', quote='Invented rule.')})
        with patch.object(Reviewer, 'ask', return_value=(invalid, 'omp')):
            result = review(self.state, run=True)
            self.assertEqual(result['failed'], ['report:yt:NewCache001'])
            self.assertEqual(result['jobs']['report:yt:NewCache001']['error'], 'coverage lacks an exact local citation')
        def withdraw(packet):
            self.path.write_text(json.dumps({**self.report, 'admissions': {}}))
            return self.create, 'omp'
        self.report['title'] = 'Changed evidence'
        self.path.write_text(json.dumps(self.report))
        with patch.object(Reviewer, 'ask', side_effect=withdraw):
            self.assertEqual(review(self.state, run=True, limit=1)['failed'], ['report:yt:NewCache001'])
        self.assertEqual(guide.read_bytes(), before)
        self.assertEqual(list((self.state / 'skill-drawer/reviews').glob('?' * 64 + '.json')), [])

    def test_upstream_review_includes_late_change_without_duplicate_bodies(self):
        self.path.unlink()
        src = self.state / 'source'
        folder = src / 'layout-check'
        folder.mkdir(parents=True)
        path = folder / 'SKILL.md'
        path.write_text('---\nname: layout-check\ndescription: Check rendering time.\n---\n' +
                        'Measure rendering time.\n' * 240)
        _import_approved(self.state, [src], apply=True)
        (self.state / 'skill-drawer/maintenance-config.json').write_text(json.dumps({'watch_dirs': [str(src)]}))
        path.write_text(path.read_text() + 'Report cold and warm runs separately.\n')
        with patch.object(Reviewer, 'ask', return_value=({'action': 'reconcile', 'reason': 'Add cold runs.'}, 'omp')) as ask:
            review(self.state, run=True, limit=1)
            packet = ask.call_args.args[0]
            self.assertIn('+Report cold and warm runs separately.', packet['subject']['diff_from_installed'])
            self.assertNotIn('body', packet['subject'])
            self.assertEqual([g['slug'] for g in packet['neighbors']], ['layout-check'])

    def test_only_changed_neighborhood_is_sent_and_no_scripts_are_read_into_prompts(self):
        self.path.unlink()
        review(self.state, run=True)
        src = self.state / 'upstream'
        for slug in ['check-latency', 'verify-paints', 'audit-fonts', 'count-pixels']:
            folder = src / slug
            (folder / 'scripts').mkdir(parents=True)
            (folder / 'scripts' / 'tool.sh').write_text('private payload')
            (folder / 'SKILL.md').write_text(f'---\nname: {slug}\ndescription: Check rendering time for {slug}.\n'
                                            'sources: ["manual"]\n---\nMeasure the rendering time.\n')
        _import_approved(self.state, [src], apply=True)
        with SkillGraph(self.state) as graph:
            graph.sync()
        def decide(packet):
            if packet['kind'] == 'route':
                return {'selected': list(packet['candidates'])[:2]}, 'omp'
            return {'action': 'keep', 'reason': 'Distinct scope.'}, 'omp'
        with patch.object(Reviewer, 'ask', side_effect=decide) as ask:
            result = review(self.state, run=True, limit=8)
            self.assertEqual(result['reviewed'], 4)
            for call in ask.call_args_list:
                self.assertLessEqual(len(call.args[0].get('neighbors', [])), 2)
                self.assertNotIn('private payload', json.dumps(call.args[0]))
            calls = ask.call_count
            self.assertEqual(review(self.state, run=True)['reviewed'], 0)
            self.assertEqual(ask.call_count, calls)

    def test_reference_coverage_requires_blind_equivalence_and_current_evidence(self):
        guide = self.guide()
        guide.write_text(guide.read_text() + '\nRead `references/retries.md`.\n')
        ref = guide.parent / 'references/retries.md'
        ref.write_text('Discard observations that were retried automatically.')
        key = 'yt:NewCache001#t1'
        decision = dict(action='covered', reason='Same rule.', quote=ref.read_text())
        proposal = dict(action='extend', target='cache-audit', reason='Already documented.', decisions={key: decision})
        with patch.object(Reviewer, 'ask', side_effect=[(proposal, 'omp'), ({key: False}, 'omp')]):
            result = review(self.state, run=True, limit=1)
            held = result['jobs']['report:yt:NewCache001']
            self.assertEqual(held['action'], 'hold')
            self.assertEqual(review(self.state, run=True)['usage_runs'], [])
            with self.assertRaisesRegex(ValueError, 'advisory'):
                publish(self.state, held['file'])
        ref.write_text(ref.read_text() + '\nVerify exclusions.')
        with patch.object(Reviewer, 'ask', side_effect=[(proposal, 'omp'), ({key: True}, 'omp')]) as ask:
            result = review(self.state, run=True, limit=1)
            pair = ask.call_args.args[0]
            self.assertIn('auditing prompt cache hits', pair['scope'])
            self.assertEqual(set(pair), {'kind', 'scope', 'pairs'})
            self.assertEqual(pair['pairs'], {key: ['Reject samples containing automatic retries.', decision['quote']]})
            name = result['jobs']['report:yt:NewCache001']['file']
            ref.write_text('Include all retries.')
            with self.assertRaisesRegex(ValueError, 'stale'):
                publish(self.state, name)

    def test_split_covers_whole_body_and_merge_respects_explicit_links(self):
        from skill_drawer.review import _inventory
        self.path.unlink()
        guide = self.guide()
        guide.write_text(guide.read_text() + '\n## Prepare\nCheck inputs.\n```\n## Example\n```\n'
                         '## Shared\nDo not publish.\n## Analyze\nReport variance.\n')
        _, jobs, _ = _inventory(self.state, {'versions': {}, 'jobs': {}})
        packet = jobs['guide:cache-audit'][1]
        proposal = dict(action='split', reason='Distinct tasks.',
                        sections={'Prepare': 'preparing a dataset', 'Analyze': 'estimating variance'})
        plan = validate(self.state, packet, proposal, None)
        ranges = plan['retain_in_parent'] + [branch['body_lines'] for branch in plan['branches']]
        lines = packet['subject']['body'].splitlines()
        self.assertEqual([i for a, b in sorted(ranges) for i in range(a, b + 1)], list(range(1, len(lines) + 1)))
        self.assertIn('Do not publish.', [lines[i-1] for a, b in plan['retain_in_parent'] for i in range(a, b+1)])
        proposal['sections']['Example'] = 'example task'
        with self.assertRaisesRegex(ValueError, 'invalid split'):
            validate(self.state, packet, proposal, None)
        packet['subject']['has_assets'] = False
        packet['neighbors'] = [dict(packet['subject'], slug='cache-stats')]
        packet['protected_neighbors'] = ['cache-stats']
        with self.assertRaisesRegex(ValueError, 'protected'):
            validate(self.state, packet, dict(action='merge', target='cache-stats', reason='Same.'), None)

    def test_exhausted_fallback_leaves_a_private_pending_job(self):
        primary = subprocess.CompletedProcess(['omp'], 1, '', 'usage_limit_reached')
        fallback = subprocess.CompletedProcess(['agy'], 3, '', 'private diagnostic: quota (429)')
        with patch('subprocess.run', side_effect=[primary, fallback]) as launch:
            result = review(self.state, run=True)
            self.assertEqual(result['pending'], 1)
            self.assertEqual(result['jobs']['report:yt:NewCache001']['error'], 'agy quota or rate limit reached')
            self.assertNotIn('private diagnostic', json.dumps(result))
            self.assertEqual(review(self.state, run=True)['usage_runs'], [])
            self.assertEqual(launch.call_count, 2)

    def test_quota_falls_back_once_and_malformed_content_does_not_switch_provider(self):
        ok = subprocess.CompletedProcess(['agy'], 0, json.dumps({'result': '{"action":"hold","reason":"Conflict."}'}), '')
        denied = subprocess.CompletedProcess(['omp'], 1, '', 'usage_limit_reached')
        with patch('subprocess.run', side_effect=[denied, ok, ok]) as launch:
            runner = Reviewer(self.state, 'auto', 2)
            for _ in range(2):
                self.assertEqual(runner.ask({'kind': 'guide'}), ({'action': 'hold', 'reason': 'Conflict.'}, 'agy'))
            self.assertEqual([Path(c.args[0][0]).name for c in launch.call_args_list], ['omp', 'agy', 'agy'])
            self.assertEqual([r['launches'] for r in runner.usage()], [1, 2])
        with patch('ig_enrich._omp', return_value='{"action":"keep","action":"hold"}'), patch('ig_agy.launch') as agy:
            with self.assertRaisesRegex(ValueError, 'invalid review JSON'):
                Reviewer(self.state, 'auto', 1).ask({})
            agy.assert_not_called()
