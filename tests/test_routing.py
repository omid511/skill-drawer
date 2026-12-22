import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from skill_drawer.cli import main
from skill_drawer.graph import SkillGraph
from skill_drawer.preflight import INPUT_LIMIT
from skill_drawer.routing import _cases
from tests.test_graph import _write_drawer_skill


class RoutingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HOME=temp.name, XDG_CONFIG_HOME=temp.name))
        self.addCleanup(os.umask, os.umask(0o077))
        self.task = 'Inspect browser navigation'
        self.wrapped = ('<t3_code_instructions>' + 'x' * INPUT_LIMIT + ' record product video demos'
                        '</t3_code_instructions><user_request>' + self.task + '</user_request>')
        self.write('browser-guide', 'Inspect browser navigation. Not for security audits.')
        self.write('manual', self.task, 'invocation: user\n')
        self.write('video', 'Record product video demos.')
        self.sync()

    def write(self, name, description, extra='', body='Private procedure.'):
        return _write_drawer_skill(self.state, 'frontend', 'ui-engineering', name, description=description,
                                   body=body, extra_fm='sources: [example]\n' + extra)

    def sync(self):
        with SkillGraph(self.state) as graph:
            graph.sync()

    def cli(self, *args, status=0, stdin=''):
        with redirect_stdout(io.StringIO()) as out, patch('sys.stdin', io.StringIO(stdin)):
            code = main(['--state', str(self.state), *args])
        result = json.loads(out.getvalue())
        self.assertEqual(code, status, result)
        return result

    def test_explanation_matches_hook_and_reports_exclusions_and_budget(self):
        hook = self.cli('preflight', '--format', 'json', stdin=self.wrapped)
        result = self.cli('explain', '-', stdin=self.wrapped)
        self.assertEqual(result['skills'], ['browser-guide'])
        self.assertEqual(hook['skills'], result['skills'])
        self.assertNotIn('Private procedure', str(result))
        selected = result['decisions']['browser-guide']
        self.assertEqual(selected['reason'], 'selected')
        self.assertIn('navigation', selected['matched'])
        self.assertGreater(selected['score'], 0)
        self.assertEqual(self.cli('explain', self.task, '--skill', 'manual')['decisions']['manual']['reason'], 'manual-only')
        excluded = self.cli('explain', self.task + ' security audits', '--skill', 'browser-guide')
        self.assertEqual(excluded['decisions']['browser-guide']['reason'], 'excluded by description')
        self.write('browser-guide', self.task, body='Long instruction. ' * 2000)
        self.sync()
        over = self.cli('explain', self.task)
        self.assertFalse(over['skills'])
        self.assertEqual(over['decisions']['browser-guide']['reason'], 'over token budget')

    def test_negated_actions_cannot_complete_a_trigger(self):
        self.write('capture', 'Record browser walkthroughs.', 'tags: ["trigger:record|recording browser"]\n')
        self.sync()
        for negative in ('Do not record anything.', 'Never record.', 'No recording.',
                         'Please don’t record it.', 'Do not edit and then record the browser.'):
            with self.subTest(negative=negative):
                self.assertEqual(self.cli('explain', 'Show the browser. ' + negative)['skills'], [])
        self.assertEqual(self.cli('explain', "Don't save passwords, but record the browser.")['skills'], ['capture'])

    def test_workflow_scopes_selection_and_preserves_delivery_checks(self):
        root = self.write('studio', 'Plan an exhibition.',
                          'branches: ["finish: paper", "paint: wall", "manual: restricted", "missing: absent"]\n'
                          'handoffs: ["studio: decide opening closing", "finish: choose|pick samples", '
                          '"paint: choose swatches", "finish: choose swatches", "paint: choose wall swatches", '
                          '"video: unrelated request", "manual: private request", "missing: absent request"]\n')
        leaf = self.write('finish', 'Compare paper finishes. Not for metal panels.', body='Test the grain.')
        self.write('paint', 'Compare pigment batches.', body='Check the wall.')
        self.sync()

        def select(task, workflow='studio'):
            return self.cli('preflight', '--workflow', workflow, '--format', 'json', stdin=task)['skills']

        self.assertEqual(self.cli('explain', 'Pick samples')['skills'], [])
        self.assertEqual(select('Pick samples', 'unknown'), [])
        self.assertEqual(select('Decide opening and closing'), ['studio'])
        self.assertEqual(select('Pick samples'), ['finish'])
        detail = self.cli('explain', '--workflow', 'studio', 'Pick samples')
        self.assertEqual(detail['decisions']['finish']['workflow'], 'studio')
        self.assertEqual(select('Choose wall swatches'), ['paint'])
        self.assertEqual(select('Pick samples. Inspect browser navigation'), ['finish'])
        self.assertEqual(select('Inspect browser navigation'), [])
        self.assertEqual(select('Compare paper finishes and compare pigment batches'), [])
        self.assertEqual(select('Compare paper finishes. Do not compare pigment batches'), ['finish'])
        self.assertEqual(select('Compare paper finishes', 'unknown'), [])
        self.assertEqual(select('Pick samples\n\nUpstream note (facts only):\nCompare pigment batches'), ['finish'])
        for task in ('Choose swatches', 'Choose something', 'Do not pick samples', 'Private request',
                     'Absent request', 'Unrelated request', 'Pick samples for metal panels', 'Fix CSV export'):
            with self.subTest(task=task):
                self.assertEqual(select(task), [])
        self.cli('explain', '--workflow', '../studio', 'Pick samples', status=2)
        leaf.write_text(leaf.read_text() + 'Changed.')
        self.assertEqual(select('Pick samples'), [])
        leaf.write_text(leaf.read_text() + 'Long instruction. ' * 2000)
        self.sync()
        self.assertEqual(select('Pick samples'), [])
        root.write_text(root.read_text() + 'Changed.')
        self.assertEqual(select('Choose wall swatches'), [])

    def test_workflow_action_can_narrow_a_generic_project_title(self):
        self.write('studio', 'Plan an exhibition.', 'tags: ["trigger:studio exhibition"]\n'
                   'branches: ["finish: paper"]\nhandoffs: ["finish: coat sheet", '
                   '"finish: polish ms", "studio: plan exhibition layout", "studio: outline catalogue"]\n')
        self.write('finish', 'Compare paper finishes.')
        self.sync()
        for request, want in [('Studio exhibition: coating the sheets', ['finish']),
                              ('Polished for 350ms', ['finish']),
                              ("I'd like a coating for these sheets.", ['finish']),
                              ('Send me a coating for the sheets.', ['finish']),
                              ('Make a fresh coating for these sheets.', ['finish']),
                              ('Make a new protective coating for these sheets.', ['finish']),
                              ('Do not make a coating for the sheets.', []),
                              ('The sheets have a protective coating. Outline a catalogue.', ['studio']),
                              ('Outline a catalogue of the coated sheets.', ['studio']),
                              ('Inspect the coating on these sheets.', []),
                              ('Outline a catalogue. Then coat the sheets.', []),
                              ('Leave coated sheets untouched. Count the guests.', []),
                              ('Plan a studio exhibition layout with coated sheets', ['studio']),
                              ('Studio exhibition', []),
                              ('Check the sheets', [])]:
            with self.subTest(request=request):
                out = self.cli('explain', '--workflow', 'studio', request)
                self.assertEqual(out['skills'], want)
        self.assertEqual(self.cli('explain', 'Polished for 350ms')['skills'], [])

    def test_scoped_deliverables_do_not_dispatch_source_actions(self):
        self.write('studio', 'Plan an exhibition.', 'branches: ["finish: paper"]\n'
                   'handoffs: ["studio: draft catalogue", "finish: seal sample"]\n')
        self.write('finish', 'Compare paper finishes. Not for metal panels.',
                   'tags: ["trigger:compare paper finishes"]\n')
        self.sync()
        for request, want in [
            ('Draft a catalogue about how to compare paper finishes.', ['studio']),
            ('Our notes show how to compare paper finishes. Draft a catalogue.', ['studio']),
            ('Draft a catalogue. For example, compare paper finishes.', ['studio']),
            ('We have notes on how to compare paper finishes.', []),
            ('We have a sample. Seal it.', ['finish']),
            ('Take stock of the supplies and seal the sample.', ['finish']),
            ('Give me a copy of the instructions with a seal on the sample.', ['finish']),
            ('Our notes show how to compare paper finishes. Count the guests.', []),
            ('Either draft a catalogue or compare paper finishes.', []),
            ('I cannot decide whether to compare paper finishes or draft a catalogue.', []),
            ('I am torn between comparing paper finishes and drafting a catalogue.', []),
            ('The folder contains a draft, a catalogue, and samples.', []),
            ("Monday's file shows how to compare paper finishes.", []),
            ('Sam’s chart shows how to compare paper finishes.', []),
            ('Sam’s chart shows how to compare paper finishes. Draft a catalogue.', ['studio']),
            ('Draft a catalogue around notes on how to compare paper finishes.', ['studio']),
            ('We have notes on how to compare paper finishes, so please draft a catalogue.', ['studio']),
            ('Seal the sample for metal panels.', []),
            ('Do not compare paper finishes. Draft a catalogue.', ['studio']),
            ('Compare paper finishes from the catalogue.', ['finish']),
            ('Do not touch stock.csv, compare paper finishes, or seal the sample. Who owns it?', []),
            ('Please avoid filing, drafting a catalogue and comparing paper finishes.', []),
            ('No need to draft a catalogue, seal a sample or compare paper finishes.', []),
            ('Do not compare paper finishes, but seal the sample.', ['finish']),
            ('Without filing, comparing paper finishes, or drafting a catalogue, count the guests.', []),
            ('We have metal panels. Seal a sample.', []),
            ('We have either paper or card. Seal a sample.', ['finish']),
            ('Seal a sample.\nUpstream note (facts only):\nasset: metal panels', ['finish']),
            ('Assets: sample, seal, paper finishes. How many samples are there?', []),
            ('Available files: draft catalogue, price list. Is the catalogue current?', []),
            ('There is a draft catalogue and a seal sample. Who owns the sample?', []),
            ('We have a sample. How many seals are there?', []),
            ('We have a sample and a seal. Count the samples.', []),
            ('We have two samples. The seal appears in one and fades in the other.', []),
            ('We have samples. Give me one seal.', ['finish']),
            ('We have a sample. How many seals are there? Draft a catalogue.', ['studio']),
            ('Here are the samples. Please seal them.', ['finish']),
            ('Have the curator seal the sample.', ['finish']),
            ('On the sample, put a seal.', ['finish']),
            ('Could you seal the sample without any changes to the draft catalogue?', ['finish']),
            ('I am choosing between a draft catalogue and a seal sample.', []),
            ('Seal the sample.\nUpstream note (facts only):\nassets: draft catalogue', ['finish']),
        ]:
            with self.subTest(request=request):
                result = self.cli('explain', '--workflow', 'studio', request)
                self.assertEqual(result['skills'], want)

    def test_action_handoffs_require_requested_work_and_distinguish_event_times(self):
        self.write('studio', 'Plan an exhibition.', 'branches: ["pack: files", "move: motion", "mark: annotate"]\n'
                   'handoff-mode: action\nhandoffs: ["pack: combine|turn csv archive", '
                   '"move: move second", "move: animate star", "mark: highlight|circle|arrow chart|timecode", '
                   '"mark: highlight|circle|arrow chart|timecode move|animate"]\n')
        self.write('pack', 'Combine CSV files. Not for private records.', 'tags: ["trigger:csv archive"]\n')
        self.write('move', 'Move the star.', 'tags: ["trigger:animate star"]\n')
        self.write('mark', 'Highlight the chart.')
        self.sync()
        for task, expected in [
            ('CSV files and an archive.', []),
            ('Which CSV files are already in the archive?', []),
            ('We have a CSV. Turn it into an archive.', ['pack']),
            ('Combine the CSV files into an archive for private records.', []),
            ('Do not combine the CSV files into an archive.', []),
            ('Combine CSV files into an archive or animate the star? Ask me a clarifying question.', []),
            ('Do you want me to combine CSV files into an archive or animate the star?', []),
            ('I am torn between moving for 2s or combining CSV files into an archive.', []),
            ('Explain what would differ between combining CSV files into an archive and moving the star.', []),
            ('What are the trade-offs between moving the star and highlighting the chart?', []),
            ('Animate the star between the chart and the title.', ['move']),
            ('How about we animate the star when someone highlights the chart?', ['move']),
            ('When the star moves for 2s, highlight the chart.', ['mark']),
            ('Starting from the highlighted chart, animate the star.', ['move']),
            ('Move the dot over 2s.', ['move']),
            ('Move the dot at 2 seconds.', []),
            ('Move the dot over eight seconds.', ['move']),
            ('Move the dot at eight seconds.', []),
            ('Twenty-three seconds in, move an arrow to highlight the total.', ['mark']),
            ('Animate the star over two seconds.', ['move']),
            ('On the supplied chart, animate an arrow beside the star.', ['mark']),
            ('Animate the star.\nUpstream note (facts only):\nasset: chart with arrow', ['move']),
        ] + [(f'At {time}, move an arrow to highlight the total.', ['mark'])
             for time in ('00:02', '2s', '2 seconds', 'the 2-second mark', 'eight seconds', 'the six-second mark')]:
            with self.subTest(task=task):
                result = self.cli('preflight', '--workflow', 'studio', '--format', 'json', stdin=task)
                self.assertEqual(result['skills'], expected)

    def test_scoped_routing_generalizes_without_clause_loss_or_control_leaks(self):
        self.write('studio', 'Plan a studio showcase, shot order, beats and pacing.',
                   'branches: ["pack: encode PNGs", "cut: cut and caption", "sound: mix sound", '
                   '"move: vector motion", "cap: record the browser", "ovl: zoom and annotate"]\n'
                   'handoff-mode: action\n'
                   'handoffs: ["studio: give|plan|order|break intro|clip|shot|beat", '
                   '"pack: encode|export|turn|play png mp4|h264|video|movie", '
                   '"cut: trim|cut clip|video|intro", "cut: burn|embed srt|caption|subtitle", '
                   '"cut: keep|extract timerange|segment recording|clip|mp4", '
                   '"sound: mix|balance|soft|muted sound|audio|click|chime|whoosh|thump", '
                   '"move: animate|bounce|swing|pose icon|logo|badge|standalone", '
                   '"cap: take|capture|record cursor|mouse|pointer visible|view|drag", '
                   '"ovl: zoom|push|closer|pin tag|callout|label clip|footage|recording|beside"]\n')
        self.write('pack', 'Use when encoding numbered PNG frames into a web-compatible H.264 MP4 video.')
        self.write('cut', 'Use when trimming local video footage or burning supplied SRT subtitles into an MP4. Not for motion graphics or image sequences.')
        self.write('sound', 'Use for sound design: balance clicks, chimes and foley audio cues under narration.')
        self.write('move', 'Use when choreographing standalone vector animations, keyframe poses and easing. Not for exporting static diagrams.')
        self.write('cap', 'Use when recording a fresh browser screencast with a visible cursor or pointer.')
        self.write('ovl', 'Use when adding zooms, callouts, tags or overlays to recorded demo footage. Not for browser capture.')
        self.sync()

        upstream = '\n\nUpstream note (facts only):\nassets: 500 PNG frames, captions.srt, chime audio, vector icon'
        for task, expected in [
            # Multi-term domain match decisively beats weak 2-term noise (no flat 2.5 tie-abstention).
            ('Give me a trimmed cut of the intro clip and burn in captions.srt.', ['cut']),
            # Preserves introductory asset-context sentences even without pronoun back-references.
            ('We have 360 sequential PNG frames rendered from the scene. Export a web-ready 30fps H.264 MP4.', ['pack']),
            ('I have foo_01.png through foo_50.png to play as a two-second movie.', ['pack']),
            # Preserves object/coordinated clauses after "of" and strips preservation & checklist modifiers.
            ('Trim the first 4 seconds of the finished video and burn in captions.srt, preserving the existing sounds.', ['cut']),
            ('Keep the existing sounds intact while cutting the first 3 seconds of the finished video and burning in captions.srt.', ['cut']),
            ('Trim the first 4 seconds of the demo video, burn in captions.srt, and list the export checks.', ['cut']),
            ('Keep only 00:08 through 00:19 of the recording with the original sound.', ['cut']),
            ('Make a subtle bounce animation of our shipping icon over 1.2s.', ['move']),
            # Upstream input-asset references must not veto downstream specialists via Not-for stage exclusions.
            ('Take the raw browser capture clip and zoom in with a compact tag beside it.', ['ovl']),
            ('Take the rendered motion graphics clip, trim the first 3 seconds, and burn in captions.srt.', ['cut']),
            ('Take the exported static diagram SVG and animate our vector badge over 1.2s.', ['move']),
            # Currency in UI actions stays active; no trailing comma clipping on leading prepositional overlays.
            ('Get a fresh take of someone dragging the budget slider to $500 with the pointer in view, and list the operator checks.', ['cap']),
            ('On the existing footage zoom in on the $500 invoice total and pin a compact tag beside it, without obscuring the controls.', ['ovl']),
            # Readability phrasing ("keep ... clear") does not trigger range-trim cues.
            ('At 0:08 on the existing clip, pin a callout and keep the label clear and readable.', ['ovl']),
            # Passive-subject timing ("as the card swings open") does not collide with motion.
            ('Layer a soft whoosh as the card swings open and a muted click on the confirm press.', ['sound']),
            # Specialist capability profiles match unseen phrasing without exact cue keywords.
            ('Choreograph keyframe poses and gentle easing for our standalone vector emblem.', ['move']),
            ('Preserve the existing narration while balancing the click and chime audio cues softly underneath.', ['sound']),
            # Coordinated Skip prohibition keeps remaining work while filtering skipped stage.
            ('Trim the first 3 seconds of demo.mp4 and skip adding sound effects.', ['cut']),
            # Non-production controls: folder counts, framed manifests, unit conversions, billing, Skip/Avoid, two-stage ambiguity.
            ('Our export folder lists 120 PNG frames, 3 MP4 clips, and 2 SRT files. How many items are in the archive?', []),
            ('Two folders hold 140 PNG frames and 85 PNG frames. How many PNG frames do we have altogether?', []),
            ('According to the manifest, the bundle contains 120 PNG frames, 3 MP4 clips, and 2 SRT files. How many assets are listed?', []),
            ('Convert 360 PNG frames at 24 fps into seconds.', []),
            ('At 30 fps, how many seconds are 450 PNG frames?', []),
            ('Skip recording the browser and just count the slides.', []),
            ('Skip sound design, avoid animation, and do not edit the clip. What is the total duration?', []),
            ('Production estimate: $400 for browser recording, $250 for sound mixing, and $150 for caption burn-in. What is the combined subtotal?', []),
            ('Invoice draft: $300 trimming, $180 sound design. Calculate the total cost.', []),
            ('The invoice line item for trimming is $500. What is the tax at 8%?', []),
            ('On the estimate, browser capture is $500 and audio mixing is $250. What is the combined total?', []),
            ('Before deciding whether to burn in captions or mix sound cues, what criterion should guide our choice?', []),
            ('Do not trim, mix, or encode anything. Sum the durations of the clips: 12s, 18s, and 9s.', []),
            ('Do not trim or encode anything. Just list the export checks we discussed.', []),
            ('Debug why the confirmation chime fails to play in the checkout React component.', []),
            ('Trim demo.mp4 with captions.srt and mix subtle click and chime sound effects.', []),
        ]:
            with self.subTest(task=task):
                base = self.cli('preflight', '--workflow', 'studio', '--format', 'json', stdin=task)
                with_note = self.cli('preflight', '--workflow', 'studio', '--format', 'json', stdin=task + upstream)
                self.assertEqual(base['skills'], expected)
                self.assertEqual(base, with_note)

    def test_unscoped_catalog_routing_balances_capability_recall_and_control_restraint(self):
        # Populate > 6 curated skills across diverse domains to exercise real-catalog IDF & anchor gates.
        self.write('ssrf-url-fetch-audit',
                   'Use when auditing backend URL fetching to prevent SSRF requests to internal networks, webhooks or link previews. Not for static sites.',
                   'tags: ["trigger:ssrf audit|prevent|url", "trigger:link preview|webhook server|backend"]\n')
        self.write('python-pypi-oidc-release',
                   'Use when packaging a Python CLI or library with uv and Hatchling, wheel stdlib CI checks, or publishing to PyPI with OIDC Trusted Publishing. Not for routine Python coding.',
                   'tags: ["trigger:pypi publish|wheel", "trigger:hatchling wheel"]\n')
        self.write('page-states-checklist',
                   'Use when building or reviewing web pages to ensure custom 404, loading, empty, and error states are handled. Not for CLI tools.',
                   'tags: ["trigger:404|loading state|empty state page|web|ui"]\n')
        self.write('landing-page-ab-testing',
                   'Use for landing-page A/B experiments with a hero control, headline variants, and primary CTA conversion in PostHog. Not for static docs.',
                   'tags: ["trigger:ab test landing", "trigger:posthog conversion"]\n')
        self.write('resume-review',
                   'Use when reviewing, structuring, or tailoring a software engineering or internship resume. Not for code execution.')
        self.write('caveman',
                   'Use for Caveman output-style mode, terse replies, text compression, and compact commits. Not for code execution.')
        self.write('mapping-codebases-with-floorplan',
                   'Use when mapping the architecture or routes of an unfamiliar repository or codebase, or running defensive health checks. Not for visual styling.')
        self.sync()

        for task, expected in [
            # Natural paraphrases that miss a literal trigger word still resolve via capability profiles.
            ('Harden our webhook image downloader against requests to internal networks and metadata IPs.', ['ssrf-url-fetch-audit']),
            ('Set up GitHub Actions to build a Python wheel with uv and verify stdlib imports before release.', ['python-pypi-oidc-release']),
            ('Review our frontend screens for loading skeletons, empty placeholders, error banners, and 404 views.', ['page-states-checklist']),
            ('Design a split experiment comparing two hero headlines and measuring signup CTA conversion.', ['landing-page-ab-testing']),
            ('Map the architecture and routes of this unfamiliar repository before making changes.', ['mapping-codebases-with-floorplan']),
            ('Review and tailor my software engineering internship resume bullets.', ['resume-review']),
            ('Enable caveman output-style mode for terse replies.', ['caveman']),
            # trig=0 restraint & everyday coding/SQL/Docker/git/math/chat controls stay empty.
            ('Help me review and structure our software engineering design notes for the payments service.', []),
            ('Check the health of our backend HTTP routes and return 200 OK.', []),
            ('Write a concise git commit message summarizing this migration.', []),
            ('Write a Python script to fetch a JSON endpoint and print the top 5 keys.', []),
            ('Write a SQL query to count daily active users grouped by signup cohort.', []),
            ('Build a multi-stage Dockerfile for a FastAPI backend with Redis.', []),
            ('Convert 72 degrees Fahrenheit to Celsius.', []),
        ]:
            with self.subTest(task=task):
                res = self.cli('preflight', '--format', 'json', stdin=task)
                self.assertEqual(res['skills'], expected)

    def test_replay_does_not_override_real_routing_or_save_wrappers(self):
        saved = self.cli('feedback', '-', '--irrelevant', 'browser-guide', '--missing', 'video', stdin=self.wrapped)
        self.assertFalse(saved['passed'])
        path = Path(saved['saved'])
        from skill_drawer._platform import HAS_POSIX_PERMS
        if HAS_POSIX_PERMS:
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(json.loads(path.read_text())[saved['id']]['task'], self.task)
        failed = self.cli('feedback', '--check', status=1)
        self.assertEqual(failed['failed'], [saved['id']])
        self.assertEqual(failed['cases'][0]['irrelevant'], ['browser-guide'])
        self.assertEqual(failed['cases'][0]['missing'], ['video'])
        self.assertNotIn(self.task, str(failed))
        self.write('video', self.task)
        self.write('browser-guide', 'Check layout spacing.')
        self.sync()
        passed = self.cli('feedback', '--check')
        self.assertEqual(passed['cases'][0]['actual'], ['video'])
        self.assertTrue(passed['cases'][0]['passed'])
        self.cli('feedback', self.task, '--missing', 'video', '--irrelevant', 'video', status=2)
        self.assertEqual(self.cli('feedback', '--check'), passed)

    def test_scoped_recovery_requires_automatic_delivery_and_keeps_unscoped_case(self):
        self.write('studio', 'Plan an exhibition.',
                   'branches: ["finish: paper", "manual: restricted"]\n'
                   'handoffs: ["finish: choose|pick samples", "manual: private request"]\n')
        self.write('finish', 'Compare paper finishes.')
        self.sync()

        task = 'Pick samples'
        unscoped = self.cli('feedback', task, '--irrelevant', 'finish')
        scoped = self.cli('feedback', '  ' + task + '  ', '--workflow', 'studio',
                          '--missing', 'finish', '--recovered', 'finish', '--recovered', 'finish')
        missed = self.cli('feedback', 'Private request', '--workflow', 'studio', '--recovered', 'manual')
        self.assertEqual(unscoped['id'], sha256(task.encode()).hexdigest()[:16])
        self.assertNotEqual(scoped['id'], unscoped['id'])
        self.assertTrue(scoped['passed'])
        self.assertEqual(scoped['actual'], ['finish'])
        self.assertEqual(scoped['recovered'], ['finish'])
        self.assertEqual(missed['actual'], [])
        self.assertEqual(missed['missing'], ['manual'])
        self.assertEqual(missed['recovered'], ['manual'])
        self.assertFalse(missed['passed'])
        cases = _cases(Path(scoped['saved']))
        self.assertEqual(cases[unscoped['id']], dict(task=task, missing=[], irrelevant=['finish']))
        self.assertEqual(cases[scoped['id']], dict(task=task, workflow='studio', missing=['finish'], irrelevant=[],
                                                 recovered=['finish']))
        check = self.cli('feedback', '--check', status=1)
        self.assertEqual(check['failed'], [missed['id']])
        self.assertEqual(next(row for row in check['cases'] if row['id'] == scoped['id'])['workflow'], 'studio')
        self.assertNotIn(task, str(check))

    def test_feedback_rejects_private_or_unbounded_reproductions_without_echoing_them(self):
        path = self.state / 'routing-cases.json'
        for task in ('Inspect browser with password=mock-private-value',
                     'User: inspect private account\nAssistant: opening it',
                     'Inspect browser for mock@example.test',
                     'Inspect browser ' + 'x' * INPUT_LIMIT):
            with self.subTest(kind=task[:8]), redirect_stderr(io.StringIO()) as err:
                self.cli('feedback', '-', '--missing', 'video', stdin=task, status=2)
                self.assertNotIn(task, err.getvalue())
                self.assertFalse(path.exists())

    def test_check_disallows_workflow_and_recovery_flags(self):
        for flag, value in (('--workflow', 'studio'), ('--recovered', 'manual')):
            with self.subTest(flag=flag), redirect_stderr(io.StringIO()):
                self.cli('feedback', '--check', flag, value, status=2)
        with redirect_stderr(io.StringIO()):
            self.cli('feedback', self.task, '--recovered', 'manual', '--irrelevant', 'manual', status=2)
            self.cli('feedback', self.task, '--workflow', '../studio', '--missing', 'manual', status=2)
        self.assertFalse((self.state / 'routing-cases.json').exists())

    def test_invalid_store_fails_closed_on_replay_and_save(self):
        saved = self.cli('feedback', self.task, '--missing', 'browser-guide')
        path = Path(saved['saved'])
        baseline = json.loads(path.read_text())
        key = saved['id']
        for change in (dict(missing='browser-guide'), dict(recovered=['manual']), dict(workflow='studio'),
                       dict(task='User: private transcript'), dict(irrelevant=['browser-guide'])):
            with self.subTest(fields=tuple(change)), redirect_stderr(io.StringIO()) as err:
                payload = json.dumps({key: {**baseline[key], **change}})
                path.write_text(payload)
                with self.assertRaisesRegex(ValueError, '^invalid routing cases$'):
                    _cases(path)
                self.cli('feedback', '--check', status=2)
                self.cli('feedback', self.task, '--recovered', 'manual', status=2)
                self.assertEqual(path.read_text(), payload)
                self.assertNotIn(self.task, err.getvalue())
