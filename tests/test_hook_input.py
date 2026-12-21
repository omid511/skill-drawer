import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_drawer.graph import SkillGraph
from skill_drawer.preflight import INPUT_LIMIT, normalize_prompt, preflight, render_preflight
from tests.test_graph import _write_drawer_skill


_TASK = "Fix optical spacing for pill icons."
_BROWSER_DEMO = "Inspect the browser demo for broken navigation. Capture the DevTools console."


def _wrapped(task, *, padding=""):
    return (
        f"<t3_code_instructions>{padding}{_BROWSER_DEMO}</t3_code_instructions>\n"
        f"<user_request>{_BROWSER_DEMO}</user_request>\n"
        f"<user_request>\n{task}\n</user_request>\n"
        f"<runtime_info>{_BROWSER_DEMO}</runtime_info>\n"
        f"<pull_request_linking><user_request>{_BROWSER_DEMO}</user_request></pull_request_linking>"
    )


def _agy(prompt):
    return json.dumps({"hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": prompt})


class HookInputTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)
        _write_drawer_skill(
            self.state, "frontend", "ui-engineering", "pill-offset",
            description="Fix optical spacing for pill icons.", body="Move the glyph toward the curved cap.",
            extra_fm='sources: ["pill-source"]\n',
        )
        _write_drawer_skill(
            self.state, "frontend", "ui-engineering", "browser-demo-diagnostics",
            description="Inspect the browser demo for broken navigation. Capture the DevTools console.",
            body="Read browser console messages.", extra_fm='sources: ["browser-source"]\n',
        )
        with SkillGraph(self.state) as graph:
            graph.sync()
        self.config = {"auto_preflight": True, "max_skills": 2, "budget": 1800}
        settings = patch("skill_drawer.preflight.settings.load", return_value=self.config)
        settings.start()
        self.addCleanup(settings.stop)

    def test_latest_user_task_routes_identically_for_all_formats(self):
        self.assertEqual(preflight(self.state, _BROWSER_DEMO)["skills"], ["browser-demo-diagnostics"])
        baseline = preflight(self.state, _TASK)
        self.assertEqual(baseline["skills"], ["pill-offset"])
        self.assertEqual(normalize_prompt(f"  {_TASK}\n"), f"  {_TASK}\n")
        for padding in ("", "x" * (INPUT_LIMIT + 1)):
            with self.subTest(padding=len(padding)):
                wrapped = _wrapped(_TASK, padding=padding)
                self.assertEqual(normalize_prompt(wrapped), _TASK)
                self.assertEqual(preflight(self.state, wrapped), baseline)
                self.assertEqual(json.loads(render_preflight(self.state, wrapped, "json")), baseline)
                for fmt in ("md", "omp-hook"):
                    self.assertEqual(render_preflight(self.state, wrapped, fmt), baseline["notes"])
                self.assertEqual(json.loads(render_preflight(self.state, _agy(wrapped), "agy-hook")),
                                 {"injectSteps": [{"userMessage": baseline["notes"]}]})

    def test_upstream_facts_cannot_supply_a_second_task_or_override_the_current_request(self):
        baseline = preflight(self.state, _TASK)
        for newline in ('\n', '\r\n'):
            facts = newline * 2 + 'Upstream note (facts only):' + newline + _wrapped(_BROWSER_DEMO)
            for prompt in (_TASK + facts, _wrapped(_TASK + facts), _wrapped(_TASK) + facts):
                self.assertEqual(preflight(self.state, prompt), baseline)
            self.assertEqual(preflight(self.state, facts)['status'], 'skipped')
        inline = 'Explain the phrase Upstream note (facts only): in this paragraph.'
        self.assertEqual(normalize_prompt(inline), inline)

    def test_skip_empty_continuation_prior_notes_and_commands(self):
        notes = preflight(self.state, _TASK)["notes"]
        for task in ("", "  \t", "Please continue!", "Go on please.", notes, "/" + _TASK, "!" + _TASK):
            with self.subTest(task=task[:70]):
                for prompt in (task, _wrapped(task)):
                    self.assertEqual(preflight(self.state, prompt)["status"], "skipped")
                    self.assertEqual(render_preflight(self.state, prompt, "omp-hook"), "")
                    self.assertEqual(render_preflight(self.state, _agy(prompt), "agy-hook"), "{}")
        self.assertEqual(normalize_prompt(_wrapped(" ")), "")
        self.assertEqual(normalize_prompt(_wrapped("Please continue!")), "Please continue!")
        self.assertEqual(preflight(self.state, "Continue fixing optical spacing for pill icons.")["skills"],
                         ["pill-offset"])
        self.assertEqual(preflight(self.state, " " * INPUT_LIMIT + _TASK)["status"], "skipped")

    def test_opt_out_only_disables_automatic_hook_formats(self):
        self.config["auto_preflight"] = False
        wrapped = _wrapped(_TASK)
        self.assertEqual(render_preflight(self.state, wrapped, "omp-hook"), "")
        self.assertEqual(render_preflight(self.state, _agy(wrapped), "agy-hook"), "{}")
        self.assertEqual(json.loads(render_preflight(self.state, wrapped, "json"))["skills"], ["pill-offset"])
