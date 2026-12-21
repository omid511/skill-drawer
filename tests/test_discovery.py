import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from skill_drawer.cli import main
from skill_drawer.drawer import load_skill_file, merge_skills, prune_drawer
from skill_drawer.graph import SkillGraph
from skill_drawer.staging import pending, publish_stage, stage
from tests.test_graph import _write_drawer_skill


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=temp, XDG_CONFIG_HOME=temp))
        self.addCleanup(os.umask, os.umask(0o077))
        self.state = Path(temp) / 'state'
        self.contract = Path(temp) / 'contract.json'
        self.data = dict(workflow='studio', stages={
            'plan': dict(skill='studio', explicit='Plan an exhibition', short='Decide opening order',
                         paraphrase='Choose the opening order for these exhibits'),
            'finish': dict(skill='finish', explicit='Compare paper finishes', short='Pick samples',
                           paraphrase='Choose the samples for this exhibit'),
        }, controls=dict(negative='Do not pick samples', unrelated='Sort ledger columns', ambiguous='Improve it'))
        self.contract.write_text(json.dumps(self.data))
        self.meta = ('branches: ["finish: paper"]\n'
                     'handoffs: ["studio: opening order", "finish: pick|choose samples"]\n')
        self.root = self.write('studio', 'Plan an exhibition.', self.meta)
        self.leaf = self.write('finish', 'Compare paper finishes.')
        with SkillGraph(self.state) as graph:
            graph.sync()

    def write(self, name, description, meta='', state=None, body='Follow the checklist.'):
        return _write_drawer_skill(state or self.state, 'frontend', 'ui-engineering', name,
                                   description=description, body=body, extra_fm='sources: [example]\n' + meta)

    def cli(self, *args, status=0, stdin=''):
        with redirect_stdout(io.StringIO()) as out, patch('sys.stdin', io.StringIO(stdin)):
            code = main(['--state', str(self.state), *map(str, args)])
        result = json.loads(out.getvalue())
        self.assertEqual(code, status, result)
        return result

    def register(self):
        self.assertTrue(self.cli('workflow', '--install', self.contract)['registered'])

    def assert_preserved(self):
        self.assertEqual(self.cli('explain', 'Pick samples', '--workflow', 'studio')['skills'], ['finish'])
        self.assertEqual(self.cli('workflow')['failed'], [])

    def reject(self, path, reason):
        stage(self.state, load_skill_file(path), kind='import', force=True)
        ticket, _ = next(pending(self.state))
        with self.assertRaisesRegex(ValueError, reason):
            publish_stage(self.state, ticket)
        self.assertEqual(next(pending(self.state))[0], ticket)

    def test_bad_contract_cannot_replace_the_registered_inventory(self):
        self.register()
        for field in ('short', 'paraphrase', 'explicit'):
            invalid = json.loads(json.dumps(self.data))
            del invalid['stages']['finish'][field]
            self.contract.write_text(json.dumps(invalid))
            self.cli('workflow', '--install', self.contract, status=2)
        self.data['stages'].pop('finish')
        self.contract.write_text(json.dumps(self.data))
        self.cli('workflow', '--install', self.contract, status=2)
        self.assertEqual(self.cli('workflow')['workflows'], {'studio': 2})

    def test_unregistered_handoffs_and_dropped_cue_block_before_swap(self):
        self.assertEqual(self.cli('workflow', status=1)['failed'], ['studio:missing-contract'])
        original = self.root.read_bytes()
        draft = self.write('studio', 'Plan an exhibition.', self.meta.replace('pick|choose', 'choose'),
                           state=self.state.parent / 'build')
        self.reject(draft, 'register workflow')
        self.register()
        with self.assertRaisesRegex(ValueError, 'short-finish'):
            publish_stage(self.state, next(pending(self.state))[0])
        self.assertEqual(self.root.read_bytes(), original)
        self.assert_preserved()

    def test_missing_branch_blocks_despite_global_match(self):
        self.register()
        draft = self.write('studio', 'Plan an exhibition.', self.meta.split('\n', 1)[1], state=self.state.parent / 'build')
        self.reject(draft, 'missing-branch:finish')
        self.assert_preserved()

    def test_competing_import_cannot_steal_a_handoff(self):
        self.register()
        draft = self.write('rival', 'Pick samples.', state=self.state.parent / 'build')
        stage(self.state, load_skill_file(draft), kind='import', force=True)
        publish_stage(self.state, next(pending(self.state))[0])
        with SkillGraph(self.state) as graph:
            graph.sync()
        self.assertEqual(self.cli('explain', 'Pick samples')['skills'], ['rival'])
        self.assert_preserved()

        competing = self.meta.replace('"finish: paper"', '"finish: paper", "rival: samples"')
        root = self.write('studio', 'Plan an exhibition.', competing, state=self.state.parent / 'build')
        self.reject(root, 'short-finish')
        self.assert_preserved()

    def test_merge_prune_and_redirect_cannot_strand_a_stage(self):
        self.register()
        other = self.write('paint', 'Compare pigment batches.')
        with SkillGraph(self.state) as graph:
            graph.sync()
            with self.assertRaisesRegex(ValueError, 'finish'):
                graph.add_link('paint', 'supersedes', 'finish')
        with self.assertRaisesRegex(ValueError, 'finish'):
            merge_skills(self.state, 'finish', 'paint', into='materials', apply=True)
        with self.assertRaisesRegex(ValueError, 'finish'):
            prune_drawer(self.state, apply=True, min_score=101)
        self.assertTrue(other.is_file() and self.leaf.is_file())
        self.assertFalse((other.parent.parent / 'materials').exists())
        self.assert_preserved()

    def test_ordinary_guide_over_budget_rejected_without_contract(self):
        before = self.leaf.read_bytes()
        draft = self.write('finish', 'Compare paper finishes.', state=self.state.parent / 'build', body='abc ' * 5000)
        self.reject(draft, 'not-discoverable')
        self.assertEqual(self.leaf.read_bytes(), before)

    def test_scoped_recovery_guard_applies_even_without_a_registered_workflow(self):
        self.assertTrue(self.cli('feedback', 'Pick samples', '--workflow', 'studio', '--recovered', 'finish')['passed'])
        draft = self.write('finish', 'Compare paper finishes.', 'invocation: user\n', state=self.state.parent / 'build')
        self.reject(draft, 'feedback:studio:')
        self.assertTrue(self.cli('feedback', '--check')['cases'][0]['passed'])

    def test_omp_payload_only_identifies_a_single_current_root(self):
        route = self.cli('preflight', '--format', 'omp-json', stdin='Plan an exhibition')
        self.assertEqual(route['workflow'], 'studio')
        self.assertIn('<!-- skill:studio ', route['notes'])
        self.assertIsNone(self.cli('preflight', '--format', 'omp-json', stdin='Compare paper finishes')['workflow'])
        self.root.write_text(self.root.read_text() + 'unindexed change')
        self.assertEqual(self.cli('preflight', '--format', 'omp-json', stdin='Plan an exhibition'),
                         dict(notes='', workflow=None))
