"""Approval and locality regressions with a disposable Drawer and no model calls."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

try:
    from tests import cortex_synthesis_maintenance as fixtures
except ImportError:
    import cortex_synthesis_maintenance as fixtures
from skill_drawer.cli import locked_state
from skill_drawer.drawer import _import_approved, create_skill_from_reports, drawer_root, import_skills, load_skill_file
from skill_drawer.intake import _file_digest
from skill_drawer.review import publish, review
from skill_drawer.reviewer import Reviewer
from skill_drawer.staging import _bundle, _target, pending, stage


KEEP = {'action': 'keep', 'reason': 'Complete and distinct procedure.'}
HOLD = {'action': 'hold', 'reason': 'The complete procedure is not visible.'}


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.root / 'state'
        self.encoder = self.enterContext(patch('skill_drawer.neighborhood.encoder.available', return_value=False))

    def guide(self, slug, body, *, desc='Inspect cache replay ordering.', group='incoming', extra='', subcategory='evals'):
        bundle = self.root / group / slug / slug
        bundle.mkdir(parents=True)
        (bundle / 'SKILL.md').write_text(
            f'---\nname: {slug}\ndescription: {desc}\ndomain: ai-research\nsubcategory: {subcategory}\n'
            f'{extra}---\n\n# {slug}\n\n{body}\n', encoding='utf-8')
        return bundle

    def install(self, bundle):
        outcome = _import_approved(self.state, [bundle.parent], apply=True)
        self.assertEqual(outcome['imported'], 1)
        self.assertEqual([entry['source'] for entry in outcome['plan']], [str(bundle)])
        return Path(outcome['plan'][0]['target'])

    def queue(self, bundle, *, force=False, kind='import'):
        if force:
            stage(self.state, load_skill_file(bundle / 'SKILL.md'), kind=kind, force=force,
                  inputs={'path': str(bundle), 'digest': _bundle(bundle)})
        elif kind == 'script':
            script = bundle / 'scripts' / 'source.py'
            script.parent.mkdir()
            script.write_text('private source payload')
            stage(self.state, load_skill_file(bundle / 'SKILL.md'), kind=kind,
                  inputs={'files': {str(script): _file_digest(script)}})
        else:
            outcome = import_skills(self.state, [bundle.parent], apply=True)
            self.assertEqual(outcome['staged'], 1)
            self.assertEqual([entry['source'] for entry in outcome['plan']], [str(bundle)])

    def recommend(self, proposal=KEEP):
        with patch.object(Reviewer, 'ask', return_value=(proposal, 'fixture')):
            return review(self.state, run=True, limit=1)

    def approve(self, filename):
        with locked_state(self.state, read_only=False):
            return publish(self.state, filename)

    def test_assisted_approval_publishes_only_after_explicit_approval(self):
        self.queue(self.guide('cache-order', 'Record replay order before changing the cache.'))
        ticket, _ = next(pending(self.state))
        target = _target(self.state, ticket)
        self.assertFalse(target.exists())
        result = self.recommend()
        self.assertEqual((result['pending'], result['reviewed']), (0, 1))
        filename = result['jobs']['stage:cache-order']['file']
        self.assertFalse(target.exists())
        self.assertTrue(self.approve(filename)['published'])
        self.assertIn('Record replay order', (target / 'SKILL.md').read_text())
        self.assertEqual(list(pending(self.state)), [])
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(filename)

    def test_duplicate_and_declared_conflict_do_not_reach_reviewer(self):
        self.install(self.guide('active', 'Record the configuration before running.'))
        self.queue(self.guide('duplicate', 'Record the configuration before running.'))
        self.queue(self.guide('competing', 'Delete the configuration before running.', extra='conflicts_with: active\n'))
        with patch.object(Reviewer, 'ask') as ask:
            result = review(self.state, run=True)
        self.assertEqual((result['pending'], result['blocked'], result['manual']), (0, 2, 0))
        self.assertIn('duplicates', result['jobs']['stage:duplicate']['error'])
        self.assertIn('declared conflict', result['jobs']['stage:competing']['error'])
        ask.assert_not_called()

    def test_changed_source_and_changed_replacement_target_are_stale(self):
        old = self.install(self.guide('cache-order', 'Read replay order.', group='original'))
        source = self.guide('cache-order', 'Read replay order. Then record it.')
        self.queue(source, force=True)
        filename = self.recommend()['jobs']['stage:cache-order']['file']
        original = (source / 'SKILL.md').read_bytes()
        (source / 'SKILL.md').write_bytes(original + b'Changed source.\n')
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(filename)
        (source / 'SKILL.md').write_bytes(original)
        (old / 'SKILL.md').write_text('Changed active target.')
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(filename)
        self.assertEqual((old / 'SKILL.md').read_text(), 'Changed active target.')

    def test_exact_activation_retry_finishes_index_and_queue_cleanup(self):
        active = self.install(self.guide('cache-order', 'Read replay order.', group='original'))
        self.queue(self.guide('cache-order', 'Read replay order. Then record it.'), force=True)
        filename = self.recommend()['jobs']['stage:cache-order']['file']
        with patch('skill_drawer.staging.rebuild_indexes', side_effect=OSError('index failed')):
            with self.assertRaisesRegex(OSError, 'index failed'):
                self.approve(filename)
        self.assertIn('Then record it.', (active / 'SKILL.md').read_text())
        inode = active.stat().st_ino
        with patch.object(Reviewer, 'ask') as ask:
            result = review(self.state, run=True)
        ask.assert_not_called()
        self.assertEqual(result['jobs']['stage:cache-order']['file'], filename)
        self.assertTrue(self.approve(filename)['published'])
        self.assertEqual(active.stat().st_ino, inode)
        self.assertEqual(list(pending(self.state)), [])
        backup, = (drawer_root(self.state) / 'archive').glob('replace-*/cache-order')
        self.assertNotIn('Then record it.', (backup / 'SKILL.md').read_text())

    def test_retry_cannot_touch_a_modified_activated_target(self):
        self.queue(self.guide('cache-order', 'Record the replay order.'))
        ticket, _ = next(pending(self.state))
        filename = self.recommend()['jobs']['stage:cache-order']['file']
        with patch('skill_drawer.staging.rebuild_indexes', side_effect=OSError('index failed')):
            with self.assertRaisesRegex(OSError, 'index failed'):
                self.approve(filename)
        guide = _target(self.state, ticket) / 'SKILL.md'
        guide.write_text(guide.read_text() + 'Superseding local change.\n')
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(filename)
        self.assertTrue(guide.read_text().endswith('Superseding local change.\n'))
        self.assertEqual(next(pending(self.state))[0]['revision'], ticket['revision'])

    def test_script_tickets_and_script_imports_never_supply_model_material(self):
        imported = self.guide('script-import', 'Read private-script-name.py to find private procedure.')
        (imported / 'scripts').mkdir()
        (imported / 'scripts/private-script-name.py').write_text('private payload')
        self.queue(imported)
        self.queue(self.guide('script-stage', '## Source Cues\nPrivate source cue.'), kind='script')
        self.queue(self.guide('cache-order', 'Record the replay order.'))
        with patch.object(Reviewer, 'ask', return_value=(KEEP, 'fixture')) as ask:
            result = review(self.state, run=True)
        self.assertEqual((result['pending'], result['manual'], result['reviewed']), (0, 2, 1))
        self.assertEqual(ask.call_count, 1)
        packet = json.dumps(ask.call_args.args[0])
        for secret in ('private-script-name.py', 'private payload', 'private procedure', 'Private source cue'):
            self.assertNotIn(secret, packet)

    def test_incomplete_keep_is_failed_and_pending_through_cooldown(self):
        self.queue(self.guide('cache-order', 'Record replay order.\n' * 300))
        result = self.recommend()
        self.assertEqual(result['failed'], ['stage:cache-order'])
        self.assertEqual(result['pending'], 1)
        self.assertEqual(result['jobs']['stage:cache-order']['status'], 'failed')
        with patch.object(Reviewer, 'ask') as ask:
            cooled = review(self.state, run=True)
        self.assertEqual((cooled['pending'], cooled['reviewed'], cooled['failed']), (1, 0, []))
        ask.assert_not_called()
        with patch('skill_drawer.review.time.time', return_value=result['jobs']['stage:cache-order']['retry_after'] + 1):
            held = self.recommend(HOLD)
        self.assertEqual((held['pending'], held['reviewed']), (0, 1))
        with self.assertRaisesRegex(ValueError, 'advisory'):
            self.approve(held['jobs']['stage:cache-order']['file'])

    def test_unrelated_addition_keeps_approval_but_related_and_selected_content_changes_do_not(self):
        self.queue(self.guide('cache-order', 'Record replay order before clearing the cache.'))
        filename = self.recommend()['jobs']['stage:cache-order']['file']
        self.install(self.guide('dry-bread', 'Toast the stale loaf.', desc='Prepare sourdough breadcrumbs.'))
        self.assertEqual(review(self.state)['jobs']['stage:cache-order']['file'], filename)
        selected = self.install(self.guide('cache-inspect', 'Compare replay order across cache snapshots.'))
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(filename)
        revised = self.recommend()['jobs']['stage:cache-order']['file']
        guide = selected / 'SKILL.md'
        guide.write_text(guide.read_text() + 'Repeat after warming the cache.\n')
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(revised)

    def test_four_way_route_reuses_selection_on_selected_body_edit(self):
        desc = 'Inspect cache replay ordering.'
        selected = self.install(self.guide('alpha', 'Count zebra tracks.', desc=desc))
        for slug, token in [('beta', 'walrus'), ('gamma', 'rabbit'), ('delta', 'falcon')]:
            self.install(self.guide(slug, f'Count {token} tracks.', desc=desc))
        self.queue(self.guide('cache-order', 'Record the cache replay order.'))
        with patch.object(Reviewer, 'ask', side_effect=[({'selected': ['alpha']}, 'fixture'), (KEEP, 'fixture')]) as ask:
            filename = review(self.state, run=True, limit=1)['jobs']['stage:cache-order']['file']
        self.assertEqual(list(ask.call_args_list[0].args[0]['candidates']), ['alpha', 'beta', 'delta', 'gamma'])
        self.install(self.guide('unrelated', 'Count lemon peels.', desc='Inventory lemon rinds.', subcategory='research-notes'))
        self.assertEqual(review(self.state)['jobs']['stage:cache-order']['file'], filename)
        guide = selected / 'SKILL.md'
        guide.write_text(guide.read_text().replace('zebra', 'heron'))
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(filename)
        with patch.object(Reviewer, 'ask', return_value=(KEEP, 'fixture')) as ask:
            revised = review(self.state, run=True, limit=1)['jobs']['stage:cache-order']['file']
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(ask.call_args.args[0]['kind'], 'stage')
        self.install(self.guide('related', 'Count otter tracks.', desc='Record the cache replay order.'))
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.approve(revised)

    def test_withdrawn_report_is_not_sent_as_approved_evidence(self):
        instruction = 'Discard runs with an invalid replay checksum.'
        report = fixtures.SynthesisMaintenanceTests.reviewed_report('Private0001', instruction)
        path = self.state / 'posts' / report['id'] / 'report.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(report))
        create_skill_from_reports(self.state, 'cache-order', [report], use_when='auditing cache replay')
        filename = self.recommend()['jobs']['stage:cache-order']['file']
        self.approve(filename)
        path.write_text(json.dumps({**report, 'admissions': {}}))
        with patch.object(Reviewer, 'ask', return_value=({'action': 'reconcile', 'reason': 'Evidence changed.'}, 'fixture')) as ask:
            result = review(self.state, run=True, limit=1)
        self.assertEqual(result['reviewed'], 1)
        packet = ask.call_args.args[0]
        self.assertEqual(packet['kind'], 'drift')
        self.assertNotIn(instruction, json.dumps(packet))

    def test_report_create_review_dry_run_does_not_stage_or_install(self):
        instruction = 'Discard runs with an invalid replay checksum.'
        report = fixtures.SynthesisMaintenanceTests.reviewed_report('Private0002', instruction)
        path = self.state / 'posts' / report['id'] / 'report.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(report))
        proposal = dict(action='create', reason='No installed guide covers this procedure.', name='cache-order',
                        use_when='auditing cache replay', not_for='network debugging',
                        domain='ai-research', subcategory='evals')
        result = self.recommend(proposal)
        self.assertEqual((result['pending'], result['reviewed']), (0, 1))
        self.assertEqual(list(pending(self.state)), [])
        self.assertFalse(list((drawer_root(self.state) / 'drawers').glob('*/*/*/SKILL.md')))
        published = self.approve(result['jobs']['report:yt:Private0002']['file'])
        self.assertIn(instruction, Path(published['skill']).read_text())

    def test_stage_maintenance_action_cannot_make_an_approval(self):
        self.queue(self.guide('cache-order', 'Record replay order.'))
        result = self.recommend({'action': 'reconcile', 'reason': 'Make a change.'})
        self.assertEqual(result['failed'], ['stage:cache-order'])
        self.assertNotIn('file', result['jobs']['stage:cache-order'])
        ticket, _ = next(pending(self.state))
        self.assertFalse(_target(self.state, ticket).exists())
