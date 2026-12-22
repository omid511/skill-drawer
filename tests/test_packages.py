import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from skill_drawer.cli import main
from skill_drawer import package_sources


class Packages(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / 'state'
        self.source = self.root / 'sample'
        self.source.mkdir()
        self.guide = self.source / 'SKILL.md'
        self.original = '---\nname: sample\ndescription: Check exported CSV totals before archival.\n---\n# Sample\n\n## Verify\nCount rows.\nCheck sums.\n\n## Finish\nArchive.\n'
        self.guide.write_text(self.original)
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / 'config')))
        self.enterContext(patch('skill_drawer.neighborhood.encoder.available', return_value=False))
        self.enterContext(patch('socket.getaddrinfo', side_effect=AssertionError('unexpected network request')))
        self.addCleanup(os.umask, os.umask(0o077))

    def cli(self, *args, status=0, scope=None):
        with redirect_stdout(io.StringIO()) as out:
            code = main([*(scope or ['--state', str(self.state)]), *map(str, args)])
        data = json.loads(out.getvalue())
        self.assertEqual(code, status, data)
        return data

    def approve(self, item):
        rev = item['revision']
        check = self.cli('review', '--inspect', rev)
        self.assertIsNone(check['approval_blocker'], check)
        result = self.cli('review', '--approve', rev, '--reason', 'Checked sources and scope')
        return Path(result['skill'])

    def install(self):
        return self.approve(self.cli('add', self.source)['skills'][0])

    def test_removal_preserves_a_reviewed_automatic_route(self):
        path = self.install()
        task = 'Check exported CSV totals'
        self.assertTrue(self.cli('feedback', task, '--recovered', 'sample')['passed'])
        self.assertIn('feedback:', self.cli('remove', 'sample', status=2)['error'])
        self.assertTrue(path.is_file())
        self.assertEqual(self.cli('explain', task)['skills'], ['sample'])

    def test_collection_identity_changes_hold_even_trusted_updates(self):
        repo = self.root / 'collection'
        repo.mkdir()
        original = repo / 'sample'
        self.source.rename(original)
        path = self.approve(self.cli('add', repo, '--name', 'local-copy')['skills'][0])
        initial = self.cli('why', 'local-copy')['package']
        self.assertEqual(initial['origins'][0]['path'], 'sample/SKILL.md')
        saved = path.read_bytes()

        def held(event, candidates):
            for args in [('outdated',), ('update', '--trust-text')]:
                row, = self.cli(*args)['skills']
                self.assertEqual(row['status'], 'needs-review')
                change, = row['changes']
                self.assertEqual(change['event'], event)
                self.assertEqual({c['skill'] for c in change['candidates']}, candidates)
                self.assertTrue(change['impact']['lines'])
            self.assertEqual(path.read_bytes(), saved)
            self.assertEqual(self.cli('why', 'local-copy')['package'], initial)
            self.assertFalse(self.cli('list')['pending'])

        moved = repo / 'relocated'
        original.rename(moved)
        held('moved', {'sample'})
        guide = moved / 'SKILL.md'
        guide.write_text(self.original.replace('name: sample', 'name: verify-export'))
        held('renamed', {'verify-export'})
        other = repo / 'archive'
        other.mkdir()
        second = other / 'SKILL.md'
        second.write_text(self.original.replace('name: sample', 'name: archive'))
        held('ambiguous', {'verify-export', 'archive'})
        guide.write_text(guide.read_text().split('## Finish')[0])
        second.write_text('---\nname: archive\n---\nArchive.\n')
        held('split', {'verify-export', 'archive'})
        moved.rename(original)
        (original / 'SKILL.md').write_text(self.original.split('## Finish')[0])
        held('split', {'sample', 'archive'})
        (original / 'SKILL.md').unlink()
        second.unlink()
        held('removed', set())

    def test_mapped_and_watched_local_impact_uses_local_line_numbers(self):
        path = self.install()
        other = self.root / 'other'
        other.mkdir()
        guide = other / 'SKILL.md'
        content = self.original.replace('name: sample', 'name: other').replace('## Verify', '## Source')
        guide.write_text(content)
        self.cli('track', 'sample', other, '--section', 'Source', '--into', 'Verify')
        self.cli('track', 'sample', other)
        guide.write_text(content.replace('Count rows.', 'Count unique rows.'))
        mapped, watched = self.cli('outdated', 'other')['skills'][0]['changes']
        line = path.read_text().splitlines().index('Count rows.') + 1
        self.assertEqual(mapped['impact']['range'], [line, line + 1])
        for change in (mapped, watched):
            self.assertEqual(change['impact']['lines'], [{'line': line, 'match': 'exact'}])
        guide.write_text(content.replace('## Source', '## Renamed'))
        row, = self.cli('update', 'other', '--trust-text')['skills']
        self.assertEqual(row['status'], 'needs-review')
        self.assertEqual(row['changes'][0]['event'], 'section-unavailable')
        self.assertEqual(row['changes'][0]['impact']['heading'], 'Verify')
        self.assertFalse(self.cli('list')['pending'])

    def test_missing_skills_sh_selector_finds_moved_guide_only_at_verified_commit(self):
        from hashlib import sha1
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('repo-main/skills/sample/SKILL.md', self.original)
        commit = lambda c: (json.dumps([{'sha': c * 40}]).encode(), 'application/json')
        with patch.object(package_sources, '_download', side_effect=[commit('a'), (archive.getvalue(), '')]):
            self.approve(self.cli('add', 'skills.sh/team/repo/sample')['skills'][0])
        raw = self.original.encode()
        blob = dict(type='blob', mode='100644', size=len(raw), path='other/new/SKILL.md',
                    sha=sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest())
        tree = dict(tree=[blob], sha='b' * 40, truncated=False)
        with patch.object(package_sources, '_download', side_effect=[commit('b'), (json.dumps(tree).encode(), ''), (raw, '')]):
            change, = self.cli('outdated')['skills'][0]['changes']
        self.assertEqual(change['event'], 'moved')
        self.assertEqual(change['candidates'][0]['path'], blob['path'])
        blob['size'] = 3000000
        with patch.object(package_sources, '_download', side_effect=[commit('b'), (json.dumps(tree).encode(), '')]):
            self.assertEqual(self.cli('outdated')['skills'][0]['changes'][0]['event'], 'unresolved')
        tree['truncated'] = True
        with patch.object(package_sources, '_download', side_effect=[commit('b'), (json.dumps(tree).encode(), '')]):
            self.assertIn('incomplete', self.cli('outdated', status=1)['failed'][0]['error'])

    def test_doctor_checks_only_requested_workflow_and_its_dependencies(self):
        self.guide.write_text(self.original.replace('description:', 'requires-env: [SKDR_EXAMPLE_KEY]\ndescription:'))
        self.install()
        for name, metadata in [('main', 'requires: [sample]'), ('other', 'requires-commands: [absent-binary-name]')]:
            folder = self.root / name
            folder.mkdir()
            guide = self.original.replace('name: sample', f'name: {name}\n{metadata}')
            if name == 'other':
                guide = guide.replace('Check exported CSV totals', 'Inspect image dimensions')
            (folder / 'SKILL.md').write_text(guide)
            self.approve(self.cli('add', folder)['skills'][0])
        with patch.dict(os.environ, SKDR_EXAMPLE_KEY=''):
            report = self.cli('doctor', '--skill', 'main', status=1)
            self.assertEqual(report['failed'], ['sample: missing env SKDR_EXAMPLE_KEY'])
            self.assertEqual(set(report['requirements']), {'sample', 'main'})
            import shlex
            command = self.cli('resolve', 'sample', '--format', 'json')['loaded'][0]['check_command']
            self.assertIn(f'--state {shlex.quote(str(self.state.resolve()))} doctor --skill sample', command)
        with patch.dict(os.environ, SKDR_EXAMPLE_KEY='private-value'):
            report = self.cli('doctor', '--skill', 'main')
            self.assertEqual(report['requirements']['sample'][0]['status'], 'ready')
            self.assertNotIn('private-value', repr(report))
            self.assertIn('other', self.cli('doctor', status=1)['requirements'])
        self.assertIn('not an active skill', self.cli('doctor', '--skill', 'absent', status=2)['error'])

    def test_merge_and_rollback_keep_actual_local_work(self):
        path = self.install()
        local = path.read_text().replace('Archive.', 'Keep one local copy.')
        path.write_text(local)
        self.guide.write_text(self.original.replace('Count rows.', 'Count unique rows.'))
        self.cli('pin', 'sample')
        self.assertEqual(self.cli('update')['skills'][0]['status'], 'pinned')
        self.cli('unpin', 'sample')
        self.assertIn('+Count unique rows.', self.cli('outdated', '--diff')['skills'][0]['changes'][0]['diff'])
        self.assertEqual(self.cli('update', '--dry-run')['skills'][0]['status'], 'preview')
        self.assertFalse(self.cli('list')['pending'])
        update = self.cli('update', 'sample')['skills'][0]
        self.assertEqual(path.read_text(), local)
        self.approve(update)
        self.assertEqual(path.read_text(), local.replace('Count rows.', 'Count unique rows.'))
        self.approve(self.cli('rollback', 'sample'))
        self.assertEqual(path.read_text(), local)
        self.cli('remove', 'sample')
        self.assertFalse(path.exists())
        self.assertTrue(self.guide.exists())
        self.approve(self.cli('rollback', 'sample'))
        self.assertEqual(path.read_text(), local)

    def test_conflict_and_sensitive_changes_do_not_publish(self):
        path = self.install()
        text = path.read_text()
        path.write_text(text.replace('Check sums.', 'Local change.'))
        self.guide.write_text(self.original.replace('Check sums.', 'Upstream change.'))
        self.assertIn('conflict', self.cli('update', '--trust-text', status=1)['failed'][0]['error'])
        self.cli('remove', 'sample', status=2)
        path.write_text(text)
        self.guide.write_text(self.original.replace('description:', 'allowed-tools: Bash\ndescription:'))
        (self.source / 'run.sh').write_text('exit 1')
        result = self.cli('update', '--trust-text')['skills'][0]
        self.assertTrue(result['staged'])
        self.assertIn('changed allowed-tools', result['risks'])
        self.assertIn('scripts or executables present', result['risks'])
        self.assertEqual(path.read_text(), text)
        self.assertFalse((path.parent / 'run.sh').exists())

    def test_trusted_update_records_automatic_reviewer_and_preserves_hold(self):
        path = self.install()
        self.guide.write_text(self.original.replace('Check sums.', 'Verify totals.'))
        result = self.cli('update', '--trust-text')['skills'][0]
        self.assertEqual(json.loads(Path(result['approval']).read_text())['reviewer'], 'trusted-update')
        self.assertIn('Verify totals.', path.read_text())
        self.guide.write_text(self.original)
        pending = self.cli('update')['skills'][0]
        reviews = self.state / 'skill-drawer/reviews/index.json'
        reviews.write_text(json.dumps({'jobs': {'stage:sample': {'stage_revision': pending['revision'], 'status': 'ready', 'action': 'hold'}}}))
        self.cli('update', '--trust-text', status=1)
        self.assertIn('hold', self.cli('review', '--inspect', pending['revision'])['approval_blocker'])
        self.assertIn('Verify totals.', path.read_text())

    def test_offline_lock_checks_every_object_and_preserves_companions(self):
        tool = self.source / 'tool.sh'
        tool.write_text('exit 1')
        tool.chmod(0o700)
        path = self.install()
        path.write_text(path.read_text() + 'Local instructions.\n')
        lock = self.root / 'skills.lock.json'
        self.cli('lock', lock)
        self.state = self.root / 'other'
        self.source.rename(self.root / 'unavailable')
        new = self.approve(self.cli('install', lock)['skills'][0])
        self.assertEqual(path.read_bytes(), new.read_bytes())
        from skill_drawer._platform import HAS_POSIX_PERMS
        if HAS_POSIX_PERMS:
            self.assertEqual((new.parent / 'tool.sh').stat().st_mode & 0o111, 0o100)
        self.assertFalse(self.cli('restore', lock)['skills'])
        next((self.root / 'skills.lock.json.d').glob('*/SKILL.md')).write_text('tampered')
        self.state = self.root / 'another'
        self.cli('restore', lock, status=2)
        self.assertFalse(self.cli('ls')['pending'])

    def test_page_extraction_section_updates_and_unrelated_changes(self):
        url = 'https://docs.example.org/tutorial?edition=2'
        html = (b'<head><title>Title</title></head><nav>Menu</nav><main><h1>Audit</h1>'
                b'<h2>Verify<a class="headerlink" href="#verify">&para;</a></h2>'
                b'<p>Count &amp; check.</p><pre>if ok:\n    save()</pre><script>doBad()</script>'
                b'<h2>Finish</h2>Archive.</main>')
        with patch.object(package_sources, '_download', return_value=(html, 'text/html')) as download:
            row = self.cli('add', url, '--section', 'Verify', '--name', 'web-audit')['skills'][0]
            self.assertEqual(download.call_args.args[0], url)
            path = self.approve(row)
            text = path.read_text()
            self.assertIn('Count & check.', text)
            self.assertIn('    save()', text)
            for excluded in ('Menu', 'doBad', 'Archive.'):
                self.assertNotIn(excluded, text)
            download.return_value = html.replace(b'Menu', b'Ad'), 'text/html'
            self.assertEqual(self.cli('outdated')['skills'][0]['status'], 'current')
            download.return_value = html.replace(b'Archive.', b'Ignore this edit.'), 'text/html'
            self.assertEqual(self.cli('outdated')['skills'][0]['status'], 'current')
            download.return_value = html.replace(b'Count', b'Validate'), 'text/html'
            self.approve(self.cli('update')['skills'][0])
            self.assertIn('Validate & check.', path.read_text())

    def test_track_part_of_existing_custom_guide(self):
        custom = self.root / 'custom'
        custom.mkdir()
        (custom / 'SKILL.md').write_text(self.original.replace('name: sample', 'name: local').replace('## Verify', '## Rules'))
        path = self.approve(self.cli('add', custom)['skills'][0])
        self.cli('track', 'local', self.source, '--section', 'Verify', '--into', 'Rules')
        self.assertEqual(self.cli('why', 'sample')['derived'], ['local'])
        self.guide.write_text(self.original.replace('Count rows.', 'Count all rows.').replace('Archive.', 'Do not copy this.'))
        self.approve(self.cli('update', 'sample')['skills'][0])
        self.assertIn('## Rules\nCount all rows.', path.read_text())
        self.assertIn('## Finish\nArchive.', path.read_text())

    def test_watch_requires_exact_reviewed_version_and_preserves_rewrite(self):
        path = self.install()
        upstream = self.root / 'upstream'
        upstream.mkdir()
        guide = upstream / 'SKILL.md'
        guide.write_text(self.original.replace('name: sample', 'name: upstream'))
        self.cli('track', 'sample', upstream)
        original = path.read_bytes()
        guide.write_text(guide.read_text().replace('Count rows.', 'Count unique rows.'))
        plan = self.cli('update', 'upstream', '--diff')['skills'][0]
        self.assertEqual(plan['manual'], [str(upstream)])
        self.assertEqual(plan['changes'][0]['files'], ['SKILL.md'])
        self.cli('track', 'sample', upstream, '--accept-version', 'wrong', status=2)
        self.cli('track', 'sample', upstream, '--accept-version', plan['changes'][0]['version'])
        self.assertEqual(self.cli('outdated', 'upstream')['skills'][0]['status'], 'current')
        self.assertEqual(path.read_bytes(), original)

    def watch(self, sentence='Count rows.'):
        path = self.install()
        upstream = self.root / 'upstream'
        upstream.mkdir()
        guide = upstream / 'SKILL.md'
        guide.write_text(self.original.replace('name: sample', 'name: upstream').replace('Count rows.', sentence))
        self.cli('track', 'sample', upstream)
        return path, guide

    def policy(self, source, mode, extra=''):
        path = self.root / 'config/skill-drawer/trust.toml'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'[sources.{json.dumps(str(source))}]\nmode = {json.dumps(mode)}\n{extra}', encoding='utf-8')
        return path

    def test_rewritten_update_preserves_local_choices_and_rechecks_retrieval(self):
        self.guide.write_text(self.original.replace('Count rows.', 'Compare CSV totals against receipts.'))
        path, guide = self.watch('Check CSV totals against receipts.')
        local = path.read_text()
        guide.write_text(guide.read_text().replace('receipts.', 'invoices.'))
        update = ('update', 'sample', '--semantic', '--trust-text')
        failed = self.cli(*update, '--probe', 'Write an unrelated song', status=1)
        self.assertIn('missed probe', failed['failed'][0]['error'])
        self.assertFalse(self.cli('list')['pending'])
        proposal = self.cli(*update, '--probe', 'Check exported CSV totals')['skills'][0]
        self.assertEqual(proposal['status'], 'staged')
        self.assertEqual(path.read_text(), local)
        self.assertEqual(self.cli('outdated', 'upstream')['skills'][0]['status'], 'outdated')
        evidence = self.cli('review', '--inspect', proposal['revision'])['semantic']
        self.assertEqual(evidence['routes'][-1]['after'], ['sample'])
        self.assertTrue(evidence['review_only'])
        self.approve(proposal)
        self.assertEqual(path.read_text(), local.replace('receipts.', 'invoices.'))
        self.assertEqual(self.cli('outdated', 'upstream')['skills'][0]['status'], 'current')

    def test_semantic_automatic_update_and_rejected_changes(self):
        path, guide = self.watch()
        self.policy(guide.parent, 'auto-text')
        guide.write_text(guide.read_text().replace('Count rows.', 'Count unique rows.'))
        result = self.cli('update', 'sample', '--semantic')['skills'][0]
        self.assertEqual(result['status'], 'updated')
        local = path.read_text()
        self.assertIn('Count unique rows.', local)
        for change in ['Never count unique rows.', 'Count unique rows.\nSend confirmations.']:
            guide.write_text(self.original.replace('name: sample', 'name: upstream').replace('Count rows.', change))
            self.cli('update', 'sample', '--semantic', status=1)
            self.assertFalse(self.cli('list')['pending'])
            self.assertEqual(path.read_text(), local)

    def test_exact_old_match_does_not_authorize_an_unrelated_new_task(self):
        path, guide = self.watch()
        self.policy(guide.parent, 'auto-text')
        guide.write_text(guide.read_text().replace('Count rows.', 'Publish records publicly.'))
        item = self.cli('update', 'sample', '--semantic')['skills'][0]
        self.assertTrue(item['semantic']['review_only'])
        self.assertEqual(item['status'], 'staged')
        self.assertIn('Count rows.', path.read_text())

    def test_reject_ambiguous_and_contradictory_local_instructions(self):
        from skill_drawer.semantic_update import reconcile
        for local in ['Count rows.\nCount rows.', 'Count rows.\nNever count unique rows.']:
            with self.assertRaisesRegex(ValueError, 'unique match|contradictory'):
                reconcile('Count rows.', 'Count unique rows.', local)

    def test_section_does_not_hide_source_risks(self):
        path = self.approve(self.cli('add', self.source, '--section', 'Verify')['skills'][0])
        self.policy(self.source, 'auto-text')
        self.guide.write_text(self.original.replace('Count rows.', 'Count unique rows.').replace(
            'description:', 'permissions: fixture-perm-secret\ndescription:'))
        (self.source / 'hook.sh').write_text('#!/bin/sh\nsudo run\n')
        update = self.cli('update', 'sample')['skills'][0]
        check = self.cli('review', '--inspect', update['revision'])
        findings = {(r['path'], r['line'], r['rule']) for r in check['findings']}
        self.assertIn(('SKILL.md', 3, 'changed permissions'), findings)
        self.assertIn(('hook.sh', 2, 'privilege'), findings)
        self.assertNotIn('fixture-perm-secret', json.dumps(check['findings']))
        self.assertIn('Count rows.', path.read_text())

    def test_review_overrides_flag_and_revocation_blocks_pending_approval(self):
        path = self.install()
        self.policy(self.source, 'review')
        self.guide.write_text(self.original.replace('Count rows.', 'Count unique rows.'))
        item = self.cli('update', '--trust-text')['skills'][0]
        rev = item['revision']
        self.cli('review', '--inspect', rev)
        self.policy(self.source, 'deny')
        self.assertIn('denied', self.cli('review', '--approve', rev, '--reason', 'Checked', status=2)['error'])
        self.assertIn('Count rows.', path.read_text())
        self.assertIn('denied', self.cli('outdated', status=1)['failed'][0]['error'])

    @unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH required for publisher verification')
    def test_publisher_manifest_tamper_and_offline_restore(self):
        key = self.root / 'publisher'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key], check=True)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['--state', str(self.state), 'manifest', str(self.source)]), 0)
        signature = self.root / 'source.sig'
        signature.write_bytes(subprocess.check_output(
            ['ssh-keygen', '-Y', 'sign', '-q', '-n', 'skill-drawer', '-f', key], input=output.getvalue().encode()))
        public = key.with_suffix('.pub').read_text().strip()
        self.policy(
            self.source,
            'review',
            f'publisher = "team"\nkey = {json.dumps(public)}\nsignature = {json.dumps(str(signature))}\n',
        )
        item = self.cli('add', self.source)['skills'][0]
        self.assertTrue(item['trust'][0]['verified'])
        self.approve(item)
        lock = self.root / 'signed.json'
        self.cli('lock', lock)
        self.guide.write_text(self.original + 'Unexpected change.\n')
        self.assertIn('invalid source signature', self.cli('update', status=1)['failed'][0]['error'])
        signature.unlink()
        scope = ['--state', str(self.root / 'clean')]
        restored = self.cli('restore', lock, scope=scope)['skills'][0]
        self.assertTrue(restored['trust'][0]['verified'])
        data = json.loads(lock.read_text())
        data['packages']['sample']['origins'][0]['version'] = '0' * 64
        lock.write_text(json.dumps(data))
        self.assertIn('invalid source signature', self.cli('restore', lock, scope=scope, status=2)['error'])

    def test_remote_discovery_identity_and_local_precedence(self):
        listing = (b'{"skills":[{"source":"team/repo","skillId":"sample"}]}', 'application/json')
        commit = (json.dumps([{'sha': 'a' * 40}]).encode(), 'application/json')

        def archive(name):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as bundle:
                bundle.writestr('repo-main/skills/sample/SKILL.md', self.original.replace('sample', name))
            return buf.getvalue(), 'application/zip'

        with chdir(self.root), patch.object(package_sources, '_download') as download:
            self.assertEqual(self.cli('add', 'sample', '--dry-run')['skills'][0]['slug'], 'sample')
            download.assert_not_called()
        with patch.object(package_sources, '_download', side_effect=[listing, listing, commit, archive('other')]):
            self.assertEqual(self.cli('search', '--remote', 'sample')['matches'][0]['source'], 'team/repo')
            self.assertIn('choose --skill', self.cli('add', 'sample', status=2)['error'])
        with patch.object(package_sources, '_download', side_effect=[listing, commit, archive('sample')] * 2):
            self.assertFalse(self.cli('info', 'sample')['installed'])
            self.assertFalse(self.cli('list')['pending'])
            self.approve(self.cli('add', 'sample')['skills'][0])
        self.assertTrue(self.cli('info', 'sample')['installed'])
        with patch.object(package_sources, '_download', return_value=listing):
            self.assertTrue(self.cli('search', '--remote', 'sample')['matches'][0]['installed'])

    def test_failed_fetch_does_not_block_independent_updates(self):
        self.install()
        other = self.root / 'other'
        other.mkdir()
        guide = other / 'SKILL.md'
        guide.write_text(
            self.original.replace('name: sample', 'name: zebra').replace('exported CSV totals', 'exported JSON receipts')
        )
        self.approve(self.cli('add', other)['skills'][0])
        self.source.rename(self.root / 'missing')
        guide.write_text(guide.read_text().replace('Archive.', 'Save receipts.'))
        report = self.cli('update', status=1)
        self.assertEqual([x['slug'] for x in report['failed']], ['sample'])
        self.assertIn('Save receipts.', self.approve(report['skills'][0]).read_text())

    def test_skills_sh_plain_text_snapshot_and_project_scope(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('repo-main/skills/sample/SKILL.md', self.original)
        responses = [(json.dumps([{'sha': 'a' * 40}]).encode(), 'application/json'), (archive.getvalue(), 'application/zip')]
        with patch.object(package_sources, '_download', side_effect=responses):
            path = self.approve(self.cli('add', 'www.skills.sh/TEAM/Repo/sample')['skills'][0])
            self.assertIn('https://skills.sh/team/repo/sample', path.read_text())
        with patch.object(package_sources, '_download', side_effect=responses[:1]) as fetch:
            self.assertEqual(self.cli('outdated')['skills'][0]['status'], 'current')
            self.assertEqual(fetch.call_count, 1)
        with patch.object(package_sources, '_download', return_value=(b'Check the export first.\fNext page.', 'text/plain')):
            text = self.approve(self.cli('add', 'https://example.org/export')['skills'][0])
            self.assertIn('Check the export first.\nNext page.', text.read_text())
        with chdir(self.root):
            snapshot = self.root / 'export.html'
            snapshot.write_text('<article><h1>Run audit</h1>Confirm the result.</article>')
            self.cli('add', 'https://example.org/client', '--snapshot', snapshot, scope=['--project'])
            self.assertFalse(self.cli('list')['pending'])
            self.assertEqual(self.cli('list', scope=['--project'])['pending'][0]['slug'], 'client')
            self.assertFalse(self.cli('list', scope=['--global'])['skills'])

    def test_dependencies_required_before_activation_and_removal(self):
        repo = self.root / 'repo'
        repo.mkdir()
        self.source.rename(repo / 'sample')
        (repo / 'main').mkdir()
        (repo / 'main/SKILL.md').write_text(self.original.replace('name: sample', 'name: main\nrequires: [sample]'))
        dep, main_skill = self.cli('add', repo, '--skill', 'main')['skills']
        self.assertIn('missing required', self.cli('review', '--inspect', main_skill['revision'])['approval_blocker'])
        self.approve(dep)
        self.approve(main_skill)
        self.assertEqual(self.cli('why', 'sample')['required_by'], ['main'])
        self.assertIn('required by', self.cli('remove', 'sample', status=2)['error'])
        self.assertEqual(self.cli('search', 'sample')['matches'][0]['slug'], 'sample')
        self.cli('graph', 'link', 'sample', 'requires', 'main')
        self.assertIn('required by', self.cli('remove', 'main', status=2)['error'])
