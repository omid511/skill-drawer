import unittest

from skill_drawer.alignment import align, preserves_instruction


def technique(detail, source_id='report-a', finding_id='t2'):
    return dict(kind='technique', title='Procedure', detail=detail,
                source_id=source_id, finding_id=finding_id)


class InstructionFidelityTests(unittest.TestCase):
    def test_accepts_unchanged_text_or_removal_of_leading_courtesy(self):
        for original, replacement in (
            ('Keep the cache.', 'Keep the cache.'),
            ('- Please record the hit rate.', '- Record the hit rate.'),
            ('Please,  verify the value of `Cache Key`.', 'Verify the value of `Cache Key`.'),
        ):
            with self.subTest(original=original):
                self.assertTrue(preserves_instruction(original, replacement))

    def test_rejects_changes_to_instruction_meaning_and_syntax(self):
        for original, replacement in (
            ('Run the check if the cache is cold.', 'Run the check.'),
            ('Run the check immediately before publishing.', 'Run the check before publishing.'),
            ('Verify, then publish.', 'Publish, then verify.'),
            ('Publish except on Fridays.', 'Publish on Fridays.'),
            ('Never publish drafts.', 'Publish drafts.'),
            ('Wait at least 30 seconds.', 'Wait 30 minutes.'),
            ('Run with `--verify`.', 'Run with `--force`.'),
            ('Please use `Cache Key`.', 'Use `cache key`.'),
            ('Please use "a  b".', 'Use "a b".'),
            ('Please use “a  b”.', 'Use “a b”.'),
            ('Use mode A, not mode B.', 'Use mode A: not mode B.'),
            ('The reviewer approves; the author publishes.', 'The author approves; the reviewer publishes.'),
            ('Measure prompt cache hit ratio on held-out eval sets.', 'Measure the same ratio on held-out eval sets.'),
            ('- Please record the hit rate.', 'Record the hit rate.'),
            ('Please set  flag=x.', 'Set flag=x.'),
        ):
            with self.subTest(original=original, replacement=replacement):
                self.assertFalse(preserves_instruction(original, replacement))


class AlignmentTests(unittest.TestCase):
    def test_exact_uses_complete_instruction_and_preserves_literal_case_and_spacing(self):
        body = '## Procedure\n\n1. **Compare**  `Cache Key` against `"a  b"` before publishing.\n'
        exact = 'Compare `Cache Key` against `"a  b"` before publishing.'
        hints = align(body, [technique(exact), technique(exact.replace('Cache', 'cache')),
                             technique(exact.replace('a  b', 'a b')),
                             technique('Compare `Cache Key` against `"a  b"`.')])
        self.assertEqual(hints[0], {'status': 'exact', 'matches': [
            {'line': 3, 'text': body.splitlines()[2]},
        ], 'risks': []})
        self.assertNotIn('exact', [hint['status'] for hint in hints[1:]])

    def test_changed_parameters_and_polarity_take_priority_over_exact(self):
        guide = 'Copy snapshots with `--verify` every 3 hours.'
        for detail, risk in (
            (guide.replace('3', '5'), 'changed numbers'),
            (guide.replace('--verify', '--force'), 'changed flags'),
            (guide.replace('Copy', 'Never copy'), 'changed polarity'),
            (guide.replace('with', 'without'), 'changed polarity'),
        ):
            with self.subTest(detail=detail):
                [hint] = align(f'- {guide}\n- {detail}', [technique(detail)])
                self.assertEqual(hint['status'], 'review')
                self.assertEqual(hint['risks'], [risk])
                self.assertEqual([match['line'] for match in hint['matches']], [1, 2])

    def test_polar_opposites_with_a_short_shared_target_need_review(self):
        [hint] = align('Enable caching.', [technique('Disable caching.')])
        self.assertEqual(hint['status'], 'review')
        self.assertEqual(hint['risks'], ['changed polarity'])

    def test_stable_incoming_order_prior_ids_and_match_cap(self):
        detail = 'Validate the cache manifest before publication.'
        hints = align('', [technique(detail, 'report-a', 't4'),
                           dict(kind='project', detail=detail),
                           technique(detail, 'report-b', 't7'),
                           technique(detail, 'report-c', 't1'),
                           technique(detail, 'report-d', 't9')])
        self.assertEqual([hint['status'] for hint in hints],
                         ['new', 'reference', 'exact', 'exact', 'exact'])
        self.assertEqual(hints[2]['matches'], [{'finding': 'report-a#t4', 'text': detail}])
        self.assertEqual(hints[4]['matches'], [
            {'finding': 'report-a#t4', 'text': detail},
            {'finding': 'report-b#t7', 'text': detail},
        ])

    def test_ignores_headings_and_fenced_examples(self):
        body = ('# Archive daily snapshots.\n'
                'Rotate deployment certificates.\n-------------------------------\n'
                '````text\nPublish the private key.\n```\nDisable backup retention.\n````\n'
                '> ~~~text\n> Download old snapshots.\n> ~~~\n'
                '- Verify the release manifest.\n')
        hints = align(body, [technique(detail) for detail in (
            'Archive daily snapshots.', 'Rotate deployment certificates.',
            'Publish the private key.', 'Disable backup retention.',
            'Download old snapshots.', 'Verify the release manifest.',
        )])
        self.assertEqual([hint['status'] for hint in hints], ['new'] * 5 + ['exact'])
        self.assertEqual(hints[-1]['matches'], [{'line': 12, 'text': '- Verify the release manifest.'}])

    def test_related_requires_more_than_a_common_topic(self):
        body = 'Inspect the deployment manifest before publishing.'
        hints = align(body, [technique('Inspect the deployment manifest immediately before publishing.'),
                             technique('Archive deployment manifest revisions for auditing.'),
                             technique('Use the published manifest for reference.')])
        self.assertEqual(hints, [
            {'status': 'related', 'matches': [{'line': 1, 'text': body}], 'risks': []},
            {'status': 'new', 'matches': [], 'risks': []},
            {'status': 'new', 'matches': [], 'risks': []},
        ])
