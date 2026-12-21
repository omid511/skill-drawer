import json
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from skill_drawer import catalog


def skill(source, slug, installs=None):
    return {'source': source, 'skillId': slug, 'installs': installs}


class CatalogTests(unittest.TestCase):
    def setUp(self):
        patcher = patch('skill_drawer.package_sources._download')
        self.download = patcher.start()
        self.addCleanup(patcher.stop)

    def reply(self, **data):
        self.download.return_value = json.dumps(data).encode(), 'application/json'

    def test_search_validates_selectors_and_annotates_using_only_local_data(self):
        self.reply(skills=[
            None, skill('owner/..', 'frontend-design'),
            skill('git.example', 'frontend-design'), skill('owner/repo', '..'),
            skill('owner/repo', 'foo%2fbar'), skill('owner/repo', 'x?ref=dev'),
            skill('owner/repo#tag', 'frontend-design'),
            {**skill('Acme/Skills', 'frontend-design', 123), 'url': 'https://evil.example/'},
            skill('acme/skills', 'frontend-design'),
            skill('acme/skills', 'frontend-design-review', True),
        ])
        active = {'frontend-design': SimpleNamespace(description='PRIVATE LOCAL DESCRIPTION')}
        before = monotonic()
        rows = catalog.search('design & theme', 10, active)
        self.assertEqual([(r['name'], r['url'], r['installs'], r['installed']) for r in rows], [
            ('frontend-design', 'https://skills.sh/acme/skills/frontend-design', 123, True),
            ('frontend-design-review', 'https://skills.sh/acme/skills/frontend-design-review', None, False),
        ])
        self.assertEqual(rows[1]['overlap'], ['frontend-design'])
        self.assertIn('related active skills', rows[1]['recommendation'])
        url, deadline, limit = self.download.call_args.args
        parsed = urlsplit(url)
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path), ('https', 'skills.sh', '/api/search'))
        self.assertEqual(parse_qs(parsed.query), {'q': ['design & theme'], 'limit': ['10']})
        self.assertGreater(deadline, before)
        self.assertLessEqual(deadline, monotonic() + 10)
        self.assertLessEqual(limit, 2 * 1024 * 1024)

    def test_resolve_uses_slug_not_display_name_and_deduplicates(self):
        self.reply(skills=[
            {**skill('owner/repo', 'testing-tools'), 'name': 'testing'},
            skill('owner/repo', 'testing'), skill('OWNER/REPO', 'testing'),
        ])
        self.assertEqual(catalog.resolve('testing', {})['url'], 'https://skills.sh/owner/repo/testing')

    def test_resolve_rejects_ambiguous_and_fuzzy_matches_with_alternatives(self):
        self.reply(skills=[skill('one/repo', 'testing'), skill('two/repo', 'testing')])
        with self.assertRaisesRegex(ValueError, 'ambiguous.*skills.sh/one/repo/testing.*skills.sh/two/repo/testing'):
            catalog.resolve('testing', {'testing': SimpleNamespace(description='local only')})
        self.reply(skills=[skill('one/repo', 'testing-tools')])
        with self.assertRaisesRegex(ValueError, 'no exact.*skills.sh/one/repo/testing-tools'):
            catalog.resolve('testing', {})
        self.reply(skills=[skill('one/repo', 'testing')] * 100)
        with self.assertRaisesRegex(ValueError, 'could not verify.*unique'):
            catalog.resolve('testing', {})

    def test_bad_top_level_is_not_an_empty_search(self):
        for payload in (b'not JSON', b'null', b'{"skills":{}}'):
            with self.subTest(payload=payload):
                self.download.return_value = payload, 'application/json'
                with self.assertRaisesRegex(ValueError, 'invalid skills.sh search response'):
                    catalog.search('testing', 10, {})

    def test_github_search_returns_repository_not_skill_and_never_resolves(self):
        self.reply(items=[{'full_name': 'Acme/Testing', 'html_url': 'https://evil.example/'}])
        rows = catalog.search('testing', 1, {'testing': SimpleNamespace(description='')}, 'github')
        self.assertEqual(rows[0]['url'], 'https://github.com/acme/testing')
        self.assertIsNone(rows[0]['installs'])
        self.assertFalse(rows[0]['installed'])
        parsed = urlsplit(self.download.call_args.args[0])
        self.assertEqual((parsed.netloc, parsed.path), ('api.github.com', '/search/repositories'))
        self.assertEqual(parse_qs(parsed.query), {'q': ['testing topic:agent-skills'], 'per_page': ['1']})
        with self.assertRaisesRegex(ValueError, 'search-only'):
            catalog.resolve('testing', {}, 'github')
        self.download.assert_called_once()

    def test_invalid_queries_and_catalogs_do_not_call_network(self):
        for query, limit, provider in [('  ', 1, 'skills.sh'), ('x', 0, 'skills.sh'), ('x', 1, 'unknown')]:
            with self.subTest(query=query, limit=limit, provider=provider), self.assertRaises(ValueError):
                catalog.search(query, limit, {}, provider)
        with self.assertRaisesRegex(ValueError, 'exact skill slug'):
            catalog.resolve('../testing', {})
        self.download.assert_not_called()
