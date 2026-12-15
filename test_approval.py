import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from skill_drawer.cli import main
from skill_drawer.drawer import drawer_root
from skill_drawer.staging import pending


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / 'state'
        self.sources = self.root / 'incoming'
        self.addCleanup(os.umask, os.umask(0o077))
        encoder = patch('skill_drawer.neighborhood.encoder.available', return_value=False)
        encoder.start()
        self.addCleanup(encoder.stop)

    def cli(self, *args, status=0):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = main(['--state', str(self.state), *args])
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, status, result)
        return result

    def stage(self, slug='export-audit'):
        bundle = self.sources / slug
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / 'SKILL.md').write_text(
            f'---\nname: {slug}\ndescription: Check exported CSV row counts.\n'
            'domain: operations\nsubcategory: checks\n---\n\n'
            f'# {slug}\n\nCompare exported row counts with the expected total.\n', encoding='utf-8')
        (bundle / 'support.txt').write_text('expected total: 4\n', encoding='utf-8')
        result = self.cli('import', str(self.sources), '--apply')
        return next(item['revision'] for item in result['plan'] if item['slug'] == slug)

    def inspect(self, revision):
        return self.cli('review', '--inspect', revision)

    def approve(self, revision, *, reason='Checked exported row procedure and scope', status=0):
        return self.cli('review', '--approve', revision, '--reason', reason, status=status)

    def test_exact_inspection_is_not_approval(self):
        with patch('skill_drawer.cli.SkillGraph', side_effect=AssertionError('sync during staging')):
            revision = self.stage()
        self.assertFalse(drawer_root(self.state).exists())
        self.assertIn('inspect', self.approve(revision, status=2)['error'])
        report = self.inspect(revision)
        files = {item['path']: item for item in report['files']}
        self.assertEqual(Path(files['support.txt']['staged']).read_text(), 'expected total: 4\n')
        receipt = Path(report['inspection'])
        self.assertFalse(receipt.is_relative_to(Path(report['ticket']).parent))
        self.assertEqual(receipt.stat().st_mode & 0o077, 0)
        self.assertFalse((drawer_root(self.state) / 'catalog.json').exists())
        self.assertIn('nonempty reason', self.approve(revision, reason='  ', status=2)['error'])
        published = self.approve(revision)
        self.assertTrue(Path(published['skill']).is_file())
        self.assertTrue((drawer_root(self.state) / 'skill-graph.sqlite3').is_file())
        self.assertEqual(json.loads(Path(published['approval']).read_text())['reason'],
                         'Checked exported row procedure and scope')
        self.assertEqual(list(pending(self.state)), [])

    def test_neighbor_and_intake_edits_invalidate_approval(self):
        neighbor = self.stage('compare-exports')
        self.inspect(neighbor)
        active_neighbor = Path(self.approve(neighbor)['skill'])
        revision = self.stage()
        report = self.inspect(revision)
        self.assertIn(str(active_neighbor), [item['path'] for item in report['neighbors']])
        (active_neighbor.parent / 'support.txt').write_text('different total', encoding='utf-8')
        self.assertIn('inspection is stale', self.approve(revision, status=2)['error'])
        self.inspect(revision)
        (self.sources / 'export-audit' / 'support.txt').write_text('changed upstream', encoding='utf-8')
        self.assertIn('intake sources', self.approve(revision, status=2)['error'])
        self.assertTrue(self.cli('review', '--discard', revision)['discarded'])
        new_revision = self.stage()
        self.assertNotEqual(revision, new_revision)
        self.assertIn('inspect', self.approve(new_revision, status=2)['error'])

    def test_model_hold_and_failure_cannot_be_bypassed(self):
        revision = self.stage()
        self.inspect(revision)
        reviews = drawer_root(self.state) / 'reviews'
        reviews.mkdir(parents=True)
        index = reviews / 'index.json'
        for entry in [{'status': 'ready', 'action': 'hold'}, {'status': 'ready', 'action': 'reject'},
                      {'status': 'failed'}]:
            with self.subTest(entry=entry):
                index.write_text(json.dumps({'jobs': {'stage:export-audit': {
                    'stage_revision': revision, **entry,
                }}}), encoding='utf-8')
                self.assertIn('model decision', self.approve(revision, status=2)['error'])
        index.write_text(json.dumps({'jobs': {'stage:export-audit': {
            'stage_revision': 'a' * 64, 'status': 'ready', 'action': 'hold',
        }}}), encoding='utf-8')
        self.assertTrue(self.approve(revision)['published'])

    def test_retry_finishes_index_and_queue_without_reactivation(self):
        revision = self.stage()
        target = Path(self.inspect(revision)['target'])
        with patch('skill_drawer.staging.rebuild_indexes', side_effect=OSError('index failure')):
            self.assertIn('index failure', self.approve(revision, status=2)['error'])
        prior = target.stat().st_ino
        rename = Path.rename

        def fail_queue_rename(path, dest):
            if dest == self.state / 'skill-sources' / revision / 'completed':
                raise OSError('cleanup failure')
            return rename(path, dest)

        with patch.object(Path, 'rename', fail_queue_rename):
            self.assertIn('cleanup failure', self.approve(revision, status=2)['error'])
        self.assertIn('original approval reason', self.approve(revision, reason='New reason', status=2)['error'])
        self.assertTrue(self.approve(revision)['published'])
        self.assertEqual(target.stat().st_ino, prior)
        self.assertEqual(list(pending(self.state)), [])

    def test_watched_intake_remains_pending_until_approval(self):
        source = self.sources / 'watched-check'
        source.mkdir(parents=True)
        (source / 'SKILL.md').write_text(
            '---\nname: watched-check\ndescription: Check imported invoice totals.\n'
            'domain: operations\nsubcategory: checks\n---\n\nVerify the invoice totals.\n', encoding='utf-8')
        report = self.cli('maintain', '--apply', '--import-new', '--watch-dir', str(self.sources))
        task = next(item for item in report['agent_tasks'] if item['kind'] == 'staged_arrival')
        catalog = json.loads((drawer_root(self.state) / 'catalog.json').read_text())
        self.assertNotIn('watched-check', {entry['slug'] for entry in catalog['skills']})
        config = json.loads((drawer_root(self.state) / 'maintenance-config.json').read_text())
        self.assertNotIn('watched-check', config.get('upstream_hashes', {}))
        revision = task['revision']
        self.assertEqual(task['command'], f'skill-drawer review --inspect {revision}')
        self.inspect(revision)
        self.assertTrue(self.approve(revision)['published'])

    def test_replacement_inspection_warns_about_declared_conflict(self):
        for slug in ('export-audit', 'compare-exports'):
            revision = self.stage(slug)
            self.inspect(revision)
            self.approve(revision)
        self.cli('graph', 'link', 'export-audit', 'conflicts_with', 'compare-exports',
                 '--reason', 'The guides apply incompatible counting rules')
        source = self.root / 'updated.py'
        source.write_text('"""Check the number of exported rows."""\nprint(12)\n', encoding='utf-8')
        replacement = self.cli('from-script', str(source), '--name', 'export-audit',
                               '--domain', 'operations', '--subcategory', 'checks', '--force')
        report = self.inspect(replacement['revision'])
        self.assertIn('declared conflict with an active guide', report['risks'])
        self.assertIn(['export-audit', 'compare-exports', 'conflicts_with', 'manual'],
                      report['relationships'])
