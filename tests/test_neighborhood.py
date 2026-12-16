import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_drawer import neighborhood
from skill_drawer.drawer import drawer_root, load_skill_file
from skill_drawer.neighborhood import Neighborhood
from skill_drawer.reports import evidence_text


class NeighborhoodTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / 'state'
        self.reviews = drawer_root(self.state) / 'reviews'

    def guide(self, slug, description, body='', tags='[]'):
        folder = self.root / 'guides' / slug
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'SKILL.md'
        path.write_text(f'---\nname: {slug}\ndescription: "{description}"\ntags: {tags}\n---\n{body}\n', encoding='utf-8')
        return load_skill_file(path)

    def test_persists_instruction_provenance_without_held_findings_project_or_script(self):
        guide = self.guide('notes', 'Use when preparing specimens. Not for payroll processing.',
                           '# Notes\n\nMedia body should not stand in for source instructions.')
        refs = guide.path.parent / 'references'
        refs.mkdir()
        scripts = guide.path.parent / 'scripts'
        scripts.mkdir()
        (scripts / 'hidden.py').write_text('script_canary', encoding='utf-8')

        def finding(origin, fid, detail, kind='technique'):
            return dict(source_id=origin, finding_id=fid, fingerprint=f'fp-{fid}', detail=detail, kind=kind)

        original = finding('alpha', 't7', 'Keep  original spacing.\nObserve exact order.')
        project = finding('alpha', 'p2', 'Project canary', 'project')
        add = finding('beta', 't0', 'Label control samples.')
        hold = finding('beta', 't1', 'Held canary')
        covered = finding('beta', 't2', 'Keep comparison samples.')
        (refs / 'sources.md').write_text(evidence_text([{'id': 'alpha'}], [original, project]), encoding='utf-8')
        (refs / 'synthesis.md').write_text(evidence_text([{'id': 'beta'}], [add, hold, covered], decisions=[
            dict(finding=f'beta#{row["finding_id"]}', action=action, reason='Reviewed.')
            for row, action in [(add, 'add'), (hold, 'hold'), (covered, 'covered')]
        ]), encoding='utf-8')
        with patch.object(neighborhood.encoder, 'available', return_value=False):
            Neighborhood(self.state, {'notes': guide}, persist=True)
        content = (self.reviews / 'instruction-index.json').read_text(encoding='utf-8')
        units = json.loads(content)['guides']['notes']
        self.assertEqual([(u['origin_id'], u['finding_id'], u['order'], u['fingerprint'], u['instruction'])
                          for u in units if u['kind'] == 'instruction'], [
            ('alpha', 't7', 1, 'fp-t7', original['detail']),
            ('beta', 't0', 2, 'fp-t0', add['detail']),
            ('beta', 't2', 3, 'fp-t2', covered['detail']),
        ])
        self.assertIn('spacing', units[1]['terms'])
        for token in ('payroll', 'Project canary', 'Held canary', 'script_canary', 'Media body'):
            self.assertNotIn(token, content)

    def test_lexical_mode_keeps_relevant_prose_and_links_without_padding(self):
        guides = {
            'a': self.guide('a', 'Use when repairing windmills. Not for xylophone tuning.'),
            'b': self.guide('b', 'Use when baking bread.', '# Bread\n\nAdjust xylophone tuning.\n\n'
                            '```python\nthrowaway_canary()\n```'),
            'c': self.guide('c', 'Use when writing contracts.'),
            'd': self.guide('d', 'Use when traveling.', tags='["trigger: downhill skiing"]'),
        }
        with patch.object(neighborhood.encoder, 'available', return_value=False):
            index = Neighborhood(self.state, guides)
        self.assertEqual(index.mode, 'lexical')
        self.assertEqual(index.rank(['xylophone tuning'], linked=('c', 'missing')), ['c', 'b'])
        self.assertEqual(index.rank(['downhill skiing']), ['d'])
        self.assertEqual(index.rank(['xylophone tuning'], exclude='b'), [])
        self.assertEqual(index.rank(['throwaway_canary']), [])
        self.assertFalse(self.state.exists())

    def test_unrelated_guides_do_not_promote_weak_lexical_overlap(self):
        descriptions = {
            'weak': 'Xylophone repair covers damage diagnostics, tuning, and bar replacement.',
            'strong': 'Xylophone mallet selection.',
        }
        guides = {slug: self.guide(slug, text) for slug, text in descriptions.items()}
        task = ['Xylophone mallet selection with calibrated material']
        with patch.object(neighborhood.encoder, 'available', return_value=False):
            self.assertEqual(Neighborhood(self.state, guides).rank(task), ['strong'])
            guides.update((f'extra-{i}', self.guide(f'extra-{i}', 'Varnish antique furniture.'))
                          for i in range(12))
            self.assertEqual(Neighborhood(self.state, guides).rank(task), ['strong'])

    def test_relative_semantic_shortlist_prefers_description_and_ignores_distant_additions(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('semantic dependency is not installed')
        descriptions = ['Violet', 'Yellow', 'Orange', 'Silver', 'Purple', 'Indigo']
        guides = {f'procedure-{i}': self.guide(f'procedure-{i}', text)
                  for i, text in enumerate(descriptions[:5])}
        task = ['Restore finials.', 'Apply wax.']
        scores = dict(zip(descriptions, [.31, .29, .21, .12, .08, .18], strict=True))
        scores.update({'Restore finials.': 1., 'Apply wax.': 0.})

        def encode(texts):
            rows = np.zeros((len(texts), 384), dtype='float32')
            for row, text in zip(rows, texts, strict=True):
                row[0] = scores[text]
                row[1 if text in {'Apply wax.', 'Purple'} else 2] = np.sqrt(1 - row[0] ** 2)
            return rows

        with patch.object(neighborhood.encoder, 'available', return_value=True), \
                patch.object(neighborhood.encoder, 'encode', side_effect=encode):
            expected = ['procedure-0', 'procedure-1', 'procedure-2']
            self.assertEqual(Neighborhood(self.state, guides).rank(task), expected)
            guides['procedure-5'] = self.guide('procedure-5', 'Indigo')
            self.assertEqual(Neighborhood(self.state, guides).rank(task), expected)
            self.assertEqual(Neighborhood(self.state, guides).rank(task, linked=('procedure-5',)),
                             ['procedure-5', *expected])
            sparse = {slug: guides[slug] for slug in ('procedure-0', 'procedure-5')}
            self.assertEqual(Neighborhood(self.state, sparse).rank(task), ['procedure-0', 'procedure-5'])

    def test_semantic_similarity_beats_unrelated_and_reuses_versioned_cache(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest('semantic dependency is not installed')
        guides = {
            'a': self.guide('a', 'Use when drawing portraits.'),
            'z': self.guide('z', 'Use when reassembling bicycles.'),
        }
        requests = []

        def encode(texts):
            requests.extend(texts)
            rows = np.zeros((len(texts), 384), dtype='float32')
            for i, text in enumerate(texts):
                rows[i, 0 if 'bicycles' in text or 'two-wheelers' in text else 1] = 1.
            return rows

        task = ['Repair two-wheelers. Not for drawing portraits.']
        with patch.object(neighborhood.encoder, 'available', return_value=True), \
             patch.object(neighborhood.encoder, 'encode', side_effect=encode):
            first = Neighborhood(self.state, guides, persist=True)
            self.assertEqual(first.mode, 'minilm')
            self.assertEqual(first.rank(task), ['z'])
            self.assertEqual(first.rank(task), ['z'])
            self.assertEqual(len(requests), 3)
            requests.clear()
            with patch.object(neighborhood, '_HOT_VECTORS', {}):
                self.assertEqual(Neighborhood(self.state, guides).rank(task), ['z'])
                self.assertEqual(requests, [])
                with patch.object(neighborhood.encoder, 'MODEL_ID', 'new-test-model'):
                    before = set(self.reviews.rglob('*'))
                    self.assertEqual(Neighborhood(self.state, guides).rank(task), ['z'])
                    self.assertEqual(len(requests), 3)
                    self.assertEqual(set(self.reviews.rglob('*')), before)

    def test_incoming_index_refresh_neither_promotes_nor_retains_pending_sources(self):
        stage = self.guide('pending', 'Use when tuning xylophones.')
        reports = {'post': {'source': {'id': 'post'}, 'findings': [
            dict(source_id='post', finding_id='p0', kind='project', detail='Project-only canary', fingerprint='p'),
            dict(source_id='post', finding_id='t2', kind='technique', detail='Compare\n  calibrated samples.',
                 fingerprint='t'),
        ]}}
        path = self.reviews / 'incoming-index.json'
        with patch.object(neighborhood.encoder, 'available', return_value=False):
            Neighborhood(self.state, {}).record_sources(reports, {'revision': stage})
            self.assertFalse(path.exists())
            index = Neighborhood(self.state, {}, persist=True)
            index.record_sources(reports, {'revision': stage})
            content = path.read_text(encoding='utf-8')
            value = json.loads(content)
            row, = value['reports']['post']
            self.assertEqual((row['origin_id'], row['finding_id'], row['order'], row['instruction'],
                              row['fingerprint']), ('post', 't2', 0, 'Compare\n  calibrated samples.', 't'))
            self.assertIn('calibrated', row['terms'])
            self.assertEqual(value['stages']['revision'][0]['origin_id'], 'stage:revision')
            self.assertNotIn('Project-only canary', content)
            self.assertEqual(index.rank(['tuning xylophones'], linked=('pending',)), [])
            index.record_sources({}, {})
            refreshed = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual((refreshed['reports'], refreshed['stages']), ({}, {}))
