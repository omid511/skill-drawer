from hashlib import sha1
import io
import json
from pathlib import Path
import socket
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from skill_drawer import package_sources as sources


MARKDOWN = b'---\nname: example\ndescription: An example skill.\n---\n\n# Instructions\n'
SHA = 'a' * 40


def make_zip(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path, body in entries:
            archive.writestr(path, body)
    return stream.getvalue()


class PackageSourcesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dest = self.root / 'out'
        self.dest.mkdir()
        patcher = patch.object(socket, 'getaddrinfo', side_effect=AssertionError('unexpected DNS'))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_local_collection_preserves_bundles_and_executables_not_secrets(self):
        root = self.root / 'source'
        for path in ('.agents/skills/zebra', 'examples/alpha'):
            bundle = root / path
            bundle.mkdir(parents=True)
            (bundle / 'SKILL.md').write_bytes(MARKDOWN)
        parent = root / 'examples/alpha'
        (parent / 'execute.sh').write_text('#!/bin/sh\nexit 0\n')
        (parent / 'execute.sh').chmod(0o751)
        (parent / '.env').write_text('private')
        (root / 'unrelated.txt').write_text('not part of any bundle')

        from skill_drawer._platform import HAS_POSIX_PERMS, system_canonical
        canonical, version, bundles = sources.fetch(str(root), self.dest)
        self.assertEqual(Path(canonical), system_canonical(root))
        self.assertEqual([path.relative_to(self.dest).as_posix() for path in bundles],
                         ['source/.agents/skills/zebra', 'source/examples/alpha'])
        self.assertEqual((bundles[0] / 'SKILL.md').read_bytes(), MARKDOWN)
        if HAS_POSIX_PERMS:
            self.assertEqual((bundles[1] / 'execute.sh').stat().st_mode & 0o111, 0o111)
        self.assertFalse((bundles[1] / '.env').exists())
        self.assertFalse((self.dest / 'source/unrelated.txt').exists())
        replay = self.root / 'replay'
        replay.mkdir()
        self.assertEqual(sources.fetch(canonical, replay, ref=version)[:2], (canonical, version))

    def test_local_symlinks_are_rejected(self):
        root = self.root / 'source'
        root.mkdir()
        (root / 'SKILL.md').write_bytes(MARKDOWN)
        (root / 'escape').symlink_to(self.root)
        with self.assertRaises((ValueError, OSError)):
            sources.fetch(str(root), self.dest)
        alias = self.root / 'alias'
        alias.symlink_to(root)
        with self.assertRaises((ValueError, OSError)):
            sources.fetch(str(alias), self.dest)

    def test_direct_markdown_and_website_archive(self):
        with patch.object(sources, '_download', return_value=(MARKDOWN, 'text/markdown')):
            canonical, version, bundles = sources.fetch('https://EXAMPLE.com/skill.md#top', self.dest)
        self.assertEqual(canonical, 'https://example.com/skill.md')
        self.assertEqual((bundles[0] / 'SKILL.md').read_bytes(), MARKDOWN)
        self.assertRegex(version, r'^[0-9a-f]{64}$')
        dest = self.root / 'zip-out'
        dest.mkdir()
        data = make_zip([('export/.claude/skills/demo/SKILL.md', MARKDOWN),
                         ('export/.claude/skills/demo/references/guide.md', b'guide'),
                         ('export/private.txt', b'outside')])
        with patch.object(sources, '_download', return_value=(data, 'application/octet-stream')):
            _, _, (bundle,) = sources.fetch('https://example.com/download?id=9', dest)
        self.assertEqual((bundle / 'references/guide.md').read_bytes(), b'guide')
        self.assertEqual(sorted(path.name for path in dest.rglob('*') if path.is_file()),
                         ['SKILL.md', 'guide.md'])

    def test_extensionless_public_text_preserves_bytes_and_query(self):
        body = 'Copy the café notes before editing.\r\n'.encode()
        url = 'https://example.com/download?name=skill&format=raw'
        with patch.object(sources, '_download', return_value=(body, 'application/octet-stream')) as download:
            canonical, _, (bundle,) = sources.fetch(url + '#fragment', self.dest)
        self.assertEqual(download.call_args.args[0], url)
        self.assertEqual(canonical, url)
        self.assertEqual((bundle / 'SKILL.md').read_bytes(), body)

    def test_text_source_rejects_empty_shell_login_and_binary(self):
        for body, media_type in (
                (b'<!DOCTYPE html>\n<title>Page</title>', 'text/plain'),
                (b'<div id=\"root\"></div><script>bootstrap()</script>', 'application/octet-stream'),
                (b'<form>Login<input type=\"password\"></form>', 'text/html'),
                (b'\xff\x80', 'text/plain'),
                (b'GIF89a\x01\x00', 'application/octet-stream')):
            with self.subTest(media_type=media_type, body=body):
                with patch.object(sources, '_download', return_value=(body, media_type)):
                    with self.assertRaises(ValueError):
                        sources.fetch('https://example.com/download?raw=1', self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_github_selectors_use_the_revision_and_keep_companion_files(self):
        data = make_zip([(f'project-{SHA}/{path}', body) for path, body in (
            ('skills/one/SKILL.md', MARKDOWN), ('skills/one/tool.sh', b'script'),
            ('skills/one/nested/SKILL.md', MARKDOWN), ('skills/two/SKILL.md', MARKDOWN))])

        def download(url, deadline, limit):
            api = 'https://api.github.com/repos/team/project/commits'
            if url == api + '?per_page=1':
                return json.dumps([{'sha': SHA}]).encode(), 'application/json'
            if url in (f'{api}/{SHA}', f'{api}/feature%2Fdocs', f'{api}/main'):
                return json.dumps({'sha': SHA}).encode(), 'application/json'
            if url.startswith(api + '/'):
                raise sources._HTTPStatus(404)
            self.assertEqual(url, f'https://codeload.github.com/team/project/zip/{SHA}')
            return data, 'application/zip'

        with patch.object(sources, '_download', side_effect=download):
            cases = [
                ('team/project', None, ['nested', 'one', 'two']),
                ('https://github.com/team/project/tree/feature/docs/skills/one', None, ['nested', 'one']),
                ('https://github.com/Team/Project/blob/main/skills/one/SKILL.md', SHA, ['one']),
                ('skills.sh/team/project/two', None, ['two']),
                ('https://www.skills.sh/team/project/two?utm_medium=link', None, ['two']),
                ('www.skills.sh/team/project/two', None, ['two']),
            ]
            for i, (url, ref, expected) in enumerate(cases):
                with self.subTest(url=url):
                    dest = self.dest / str(i)
                    dest.mkdir()
                    canonical, version, bundles = sources.fetch(url, dest, ref=ref)
                    self.assertEqual(version, SHA)
                    self.assertEqual(sorted(path.name for path in bundles), expected)
                    if 'skills.sh/' in url:
                        self.assertEqual(canonical, 'https://skills.sh/team/project/two')
                    if '/blob/' in url:
                        self.assertEqual(canonical,
                                         f'https://github.com/team/project/blob/{SHA}/skills/one/SKILL.md')
                        self.assertEqual((bundles[0] / 'tool.sh').read_bytes(), b'script')
                        self.assertFalse((bundles[0] / 'nested').exists())
                    replay = self.dest / f'replay-{i}'
                    replay.mkdir()
                    _, _, copies = sources.fetch(canonical, replay, ref=version)
                    self.assertEqual([x.relative_to(replay) for x in copies],
                                     [x.relative_to(dest) for x in bundles])

    def test_large_repo_downloads_only_selected_skill_at_resolved_commit(self):
        files = {'skills/one/SKILL.md': MARKDOWN, 'skills/one/tool.sh': b'echo hello'}
        tree = [dict(type='blob', mode='100755', size=len(data), path=path,
                     sha=sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()) for path, data in files.items()]
        tree.append(dict(type='blob', mode='100644', size=500000000, path='movie.mp4', sha='b' * 40))

        def download(url, deadline, limit):
            if '/commits?' in url:
                return json.dumps([dict(sha=SHA)]).encode(), 'application/json'
            if 'codeload.github.com' in url:
                raise sources._DownloadLimit()
            if '/git/trees/' in url:
                return json.dumps(dict(tree=tree, sha=SHA, truncated=False)).encode(), 'application/json'
            base = f'https://raw.githubusercontent.com/team/repo/{SHA}/'
            self.assertTrue(url.startswith(base))
            return files[url.removeprefix(base)], 'text/plain'

        with patch.object(sources, '_download', side_effect=download):
            _, _, (bundle,) = sources.fetch('skills.sh/team/repo/one', self.dest)
            self.assertEqual((bundle / 'tool.sh').read_bytes(), b'echo hello')
            from skill_drawer._platform import HAS_POSIX_PERMS
            if HAS_POSIX_PERMS:
                self.assertTrue((bundle / 'tool.sh').stat().st_mode & 0o100)
            copy = self.root / 'copy'
            copy.mkdir()
            files.clear()  # No raw file is available; both verified blobs must come from the prior bundle.
            _, _, (updated,) = sources.fetch('skills.sh/team/repo/one', copy, prior=bundle)
            self.assertEqual((updated / 'SKILL.md').read_bytes(), MARKDOWN)

    def test_archive_rejects_traversal_links_and_oversize_bundle(self):
        link = zipfile.ZipInfo('bundle/link')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entry in (('../outside', b'escape'), (link, b'../outside')):
            data = make_zip([('bundle/SKILL.md', MARKDOWN), entry])
            with self.subTest(entry=entry), patch.object(sources, '_download', return_value=(data, '')):
                with self.assertRaises(ValueError):
                    sources.fetch('https://example.com/export.zip', self.dest)
        data = make_zip([('bundle/SKILL.md', MARKDOWN), ('bundle/huge', b'x' * 1000)])
        with (patch.object(sources, '_MAX_BYTES', 512),
              patch.object(sources, '_download', return_value=(data, '')),
              self.assertRaisesRegex(ValueError, 'content size')):
            sources.fetch('https://example.com/export.zip', self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_fake_ip_dns_is_opt_in_for_https_names_only(self):
        from time import monotonic
        fake = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('198.18.0.10', 443))
        deadline = monotonic() + 5
        with (patch.object(socket, 'getaddrinfo', return_value=[fake]) as lookup,
              patch('skill_drawer.settings.load', return_value={'fake_ip_dns': False}) as config):
            with self.assertRaises(ValueError):
                sources._resolve('example.org', 443, deadline)
            config.return_value['fake_ip_dns'] = True
            self.assertEqual(sources._resolve('example.org', 443, deadline), [fake])
            with self.assertRaises(ValueError):
                sources._url('https://198.18.0.10/guide')
            with self.assertRaises(ValueError):
                sources._resolve('example.org', 8443, deadline)
            lookup.return_value.append((*fake[:4], ('192.168.10.1', 443)))
            with self.assertRaises(ValueError):
                sources._resolve('example.org', 443, deadline)

    def test_remote_security_validates_credentials_addresses_and_redirects(self):
        for url in ('http://example.com/file.md', 'https://user@example.com/file.md',
                    'https://127.0.0.1/skill.md', 'https://[::ffff:10.1.1.1]/skill.md'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sources.fetch(url, self.dest)

        public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('8.8.8.8', 443))
        private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('192.168.10.1', 443))
        with patch.object(socket, 'getaddrinfo', return_value=[public, private]), self.assertRaises(ValueError):
            sources.fetch('https://example.com/skill.md', self.dest)

        with patch.object(sources, '_PinnedHTTPS') as factory:
            response = factory.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = 'https://10.0.0.1/source.md'
            with self.assertRaises(ValueError):
                sources.fetch('https://example.com/skill.md', self.dest)
            factory.assert_called_once()


if __name__ == '__main__':
    unittest.main()
