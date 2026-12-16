import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from evals.eval_skill_navigation import MODEL, grade, main, summarize, summarize_knowledge


def event(role, content, **fields):
    return {"type": "message_end", "message": {"role": role, "content": content, **fields}}


def ready(answer="READY"):
    provider, model = MODEL.split("/", 1)
    return [event("assistant", [{"type": "text", "text": answer}], provider=provider,
                  model=model, stopReason="stop"), {"type": "agent_end", "isTerminal": True}]


def call(id_, name, **args):
    return {"type": "toolCall", "id": id_, "name": name, "arguments": args}


def result(id_, text, **fields):
    return event("toolResult", [{"type": "text", "text": text}], toolCallId=id_, **fields)


class SkillNavigationScoringTests(unittest.TestCase):
    def test_preflight_native_and_manual_bodies_are_deduplicated(self):
        case = {"id": "mixed/1", "family": "mixed", "required": {"layout": ["first"],
                "verify": ["second", "alternative"]}, "optional": []}
        provider, model = MODEL.split("/", 1)
        body = "<!-- skill:first (frontend/css, ~100 tok) -->\n# First\nApply the documented correction."
        trace = [
            event("custom", body, customType="skill-drawer-preflight"),
            event("assistant", [call("a", "read", path="skill://alternative"),
                                call("b", "bash", command="skill-drawer resolve --no-mark-used -- x")],
                  provider=provider, model=model, stopReason="toolUse"),
            result("a", "[Skill file: /skills/alternative/SKILL.md]\n---\nname: alternative\n---\nConfirm the pixel layout."),
            result("b", body + "\n<!-- skill:extra (frontend/ui, ~100 tok) -->\nUnrelated guidance."),
            *ready(),
        ]
        row = grade(case, trace, 0, 1)
        self.assertEqual(row["terminal"], "ready")
        self.assertEqual(row["retrieved"]["first"], ["manual-lookup", "preflight"])
        self.assertEqual((row["precision"], row["recall"], row["duplicate_reads"]), (2 / 3, 1, 1))
        self.assertEqual(row["unexpected"], ["extra"])
        self.assertEqual(row["manual_drawer_calls"], 1)
        self.assertFalse(row["clean_complete"])

    def test_pointers_and_failed_reads_do_not_count(self):
        case = {"id": "none/1", "family": "none", "required": {}, "optional": []}
        provider, model = MODEL.split("/", 1)
        trace = [
            event("custom", "## Skill pointers (not loaded)\n- `extra` with a description",
                  customType="skill-drawer-preflight"),
            event("assistant", [call("a", "read", path="skill://extra"),
                                call("b", "read", path="skill://metadata:1-3")],
                  provider=provider, model=model, stopReason="toolUse"),
            result("a", "[Skill file: /skills/extra/SKILL.md]\nBody omitted by read error.", isError=True),
            result("b", "[Skill file: /skills/metadata/SKILL.md]\n---\nname: metadata\n---"),
            *ready(),
        ]
        row = grade(case, trace, 0, 1)
        self.assertEqual(row["terminal"], "ready")
        self.assertEqual(row["retrieved"], {})
        self.assertTrue(row["quiet_control"])
        self.assertEqual(grade(case, trace[:-1], 0, 1)["terminal"], "unavailable")

    def test_graph_receipt_and_answer_are_independent(self):
        case = {"id": "graph/1", "family": "graph", "required": {}, "optional": [],
                "knowledge": ["Good"], "answer": [r"Good", r"layout"]}
        provider, model = MODEL.split("/", 1)
        finished = [event("assistant", [{"type": "text", "text": "Good supports layout."}],
                          provider=provider, model=model, stopReason="stop"),
                    {"type": "agent_end", "isTerminal": True}]
        guessed = grade(case, finished, 0, 1)
        graph = [
            event("assistant", [call("k", "bash", command="saved-sync graph find 'layout'")],
                  provider=provider, model=model, stopReason="toolUse"),
            result("k", '$ saved-sync graph find layout\n{"matches":[{"label":"Good"},{"label":"Noise"}]}\n[exit code 0]'),
            *finished,
        ]
        looked_up = grade(case, graph, 0, 1)
        self.assertEqual(looked_up["knowledge_retrieved"], {"Good": ["manual-graph"], "Noise": ["manual-graph"]})
        report = summarize_knowledge([guessed, looked_up])
        self.assertEqual((report["precision"], report["recall"]), (0.5, 0.5))
        self.assertEqual((report["answer_signals_passed"], report["retrieved_and_answered"]), (2, 1))
        retrieval_case = {**case, "retrieval_only": True}
        self.assertEqual(grade(retrieval_case, finished, 0, 1)["terminal"], "out-of-protocol")
        delivery = grade(retrieval_case, [*graph[:2], *ready()], 0, 1)
        self.assertEqual(delivery["terminal"], "ready")
        self.assertIsNone(summarize_knowledge([delivery])["answer_signals_passed"])
        self.assertEqual(summarize_knowledge([delivery])["recall"], 1)
        self.assertFalse(guessed["clean_complete"])
        self.assertFalse(looked_up["clean_complete"])
        self.assertFalse(delivery["clean_complete"])

    def test_skill_reference_cost_is_separate_from_body(self):
        case = {"id": "read/1", "family": "read", "required": {"design": ["design"]}, "optional": []}
        provider, model = MODEL.split("/", 1)
        skill = "[Skill file: /skills/design/SKILL.md]\n---\nname: design\n---\nUse the layout workflow."
        ref = "Use grid for rows and columns."
        trace = [
            event("assistant", [call("a", "read", path="skill://design"),
                                call("b", "read", path="skill://design/reference/layout.md")],
                  provider=provider, model=model, stopReason="toolUse"),
            result("a", skill), result("b", ref), *ready(),
        ]
        row = grade(case, trace, 0, 1)
        self.assertEqual(row["native_skill_chars"], {"design": len(skill)})
        self.assertEqual(row["reference_read_chars"], {"design": len(ref)})
        self.assertEqual(row["required_found"], 1)

    def test_scenario_requires_both_reference_delivery_and_answer_signals(self):
        case = {"id": "scenario/1", "family": "scenario", "required": {"design": ["design"]},
                "optional": [], "references": ["design/references/method.md", "design/references/grid.md"],
                "answer": [r"\bgrid\b", r"\bcontrol\b"]}
        provider, model = MODEL.split("/", 1)
        calls = event("assistant", [
            call("a", "bash", command="skill-drawer --state '/temp/state path' preflight -- layout"),
            call("b", "read", path="skill://design/references/method.md:1-3"),
            call("c", "bash", command="cat -- '/skills/design/references/grid.md'"),
        ], provider=provider, model=model, stopReason="toolUse")
        trace = [
            calls,
            result("a", "<!-- skill:design (frontend/css, ~100 tok) -->\nUse the layout workflow."),
            result("b", "[/skills/design/references/method.md#ABCD]\n1: Keep a control."),
            result("c", "$ cat -- '/skills/design/references/grid.md'\nCompare using a grid.\n[exit code 0]"),
        ]
        answer = "Use a grid and keep a control."
        row = grade(case, [*trace, *ready(answer)], 0, 1)
        self.assertTrue(row["clean_complete"])
        self.assertTrue(row["answer_signals_passed"])
        self.assertEqual(row["references_retrieved"], sorted(case["references"]))
        self.assertEqual(row["manual_drawer_calls"], 1)
        self.assertNotIn(answer, str(row))
        missed = grade(case, [*trace[:-1], *ready("Use a grid.")], 0, 1)
        self.assertEqual(missed["references_missing"], ["design/references/grid.md"])
        self.assertEqual(missed["missing_answer_signals"], [2])
        self.assertFalse(missed["clean_complete"])
        self.assertEqual(grade(case, [*trace, *ready()], 0, 1)["terminal"], "out-of-protocol")
        noisy = grade({**case, "references": case["references"][:1]}, [*trace, *ready(answer)], 0, 1)
        self.assertEqual(noisy["reference_noise"], ["design/references/grid.md"])
        self.assertFalse(noisy["clean_complete"])

    def test_empty_failed_and_indirect_reads_do_not_deliver_reference(self):
        ref = "design/references/method.md"
        case = {"id": "read/2", "family": "read", "required": {}, "optional": [], "references": [ref]}
        provider, model = MODEL.split("/", 1)
        trace = [
            event("assistant", [
                call("a", "read", path=f"skill://{ref}"),
                call("b", "bash", command=f"cat /skills/{ref}"),
                call("c", "bash", command=f"echo 'cat /skills/{ref}'"),
                call("d", "bash", command=f"cat /skills/{ref}"),
            ], provider=provider, model=model, stopReason="toolUse"),
            result("a", f"[/skills/{ref}#ABCD]\n1:   "),
            result("b", "$ cat fixture\n[exit code 0]"),
            result("c", f"cat /skills/{ref}"),
            result("d", "[exit code 1]\ncat: file not found"),
            *ready(),
        ]
        row = grade(case, trace, 0, 1)
        self.assertEqual(row["references_retrieved"], [])
        self.assertEqual(row["references_missing"], [ref])
        self.assertFalse(row["clean_complete"])

    def test_cli_retrieval_only_skips_answer_regex_but_keeps_reference(self):
        ref = "design/references/method.md"
        manifest = {"scenario": {"required": {}, "optional": [], "references": [ref],
                                 "answer": ["["], "prompts": ["Design this."]}}
        provider, model = MODEL.split("/", 1)
        read = event("assistant", [call("r", "read", path=f"skill://{ref}")],
                     provider=provider, model=model, stopReason="toolUse")
        trace = [read, result("r", "Compare against a control."), *ready()]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            args = ["eval_skill_navigation", "--manifest", str(path), "--retrieval-only"]
            with patch("sys.argv", args), redirect_stdout(io.StringIO()) as output, patch(
                "evals.eval_skill_navigation.run", side_effect=lambda case, **_: grade(case, trace, 0, 1)
            ):
                self.assertEqual(main(), 0)
        row = json.loads(output.getvalue().splitlines()[1])
        self.assertIsNone(row["answer_signals_passed"])
        self.assertEqual(row["references_retrieved"], [ref])
        case = {**manifest["scenario"], "id": "scenario/1", "family": "scenario", "retrieval_only": True}
        self.assertFalse(grade(case, [read, *ready()], 0, 1)["clean_complete"])
        self.assertEqual(grade(case, [*trace[:2], *ready("READY\n")], 0, 1)["terminal"], "out-of-protocol")

    def test_skill_and_knowledge_are_independent_requirements(self):
        case = {"id": "mixed/1", "family": "mixed", "required": {"design": ["design"]}, "optional": [],
                "expected_knowledge": ["Good"], "knowledge_allow": ["Related"]}
        provider, model = MODEL.split("/", 1)
        preflight = event("custom", "- **[technique] Related**", customType="skill-drawer-preflight")
        drawer = event("assistant", [call("d", "bash", command="skill-drawer resolve -- x"),
                                    call("g", "bash", command="saved-sync graph find x")],
                       provider=provider, model=model, stopReason="toolUse")
        skill = result("d", "<!-- skill:design (frontend/css, ~100 tok) -->\nUse the layout workflow.")
        graph = result("g", '{"matches":[{"label":"Good"}]}')
        row = grade(case, [preflight, drawer, skill, graph, *ready()], 0, 1)
        self.assertTrue(row["clean_complete"])
        self.assertEqual(row["knowledge_retrieved"], {"Good": ["manual-graph"], "Related": ["preflight"]})
        failed = result("g", '{"matches":[{"label":"Good"}]}', details={"exitCode": 1})
        for trace in ([preflight, drawer, skill], [preflight, drawer, skill, failed]):
            missing = grade(case, [*trace, *ready()], 0, 1)
            self.assertEqual(missing["knowledge_missing"], ["Good"])
            self.assertFalse(missing["clean_complete"])
        self.assertFalse(grade(case, [preflight, drawer, graph, *ready()], 0, 1)["clean_complete"])

        unscored = {k: v for k, v in case.items() if k not in ("expected_knowledge", "knowledge_allow")}
        row = grade(unscored, [preflight, drawer, skill, graph, *ready()], 0, 1)
        self.assertTrue(row["clean_complete"])
        self.assertIn("Good", row["knowledge_retrieved"])
        allowed = grade({**unscored, "knowledge_allow": ["Related"]},
                        [preflight, drawer, skill, graph, *ready()], 0, 1)
        self.assertEqual(allowed["knowledge_noise"], ["Good"])
        self.assertFalse(allowed["clean_complete"])

    def test_end_to_end_uses_planned_denominators_and_clean_controls(self):
        case = {"id": "mixed/1", "family": "mixed", "required": {"design": ["design"]}, "optional": [],
                "references": ["design/references/method.md"], "expected_knowledge": ["Good"]}
        control = {"id": "control/1", "family": "control", "required": {}, "optional": [],
                   "expected_knowledge": []}
        provider, model = MODEL.split("/", 1)
        trace = [
            event("custom", "<!-- skill:design (frontend/css, ~100 tok) -->\nUse the workflow.\n"
                  "- **[technique] Good**", customType="skill-drawer-preflight"),
            event("assistant", [call("r", "read", path="skill://design/references/method.md")],
                  provider=provider, model=model, stopReason="toolUse"),
            result("r", "Compare using a control."),
        ]
        noisy = event("custom", "- **[technique] Noise**", customType="skill-drawer-preflight")
        rows = [grade(case, [*trace, *ready()], 0, 1), grade(case, [*trace, *ready()], 1, 1),
                {"terminal": "TimeoutExpired", "required_total": 1,
                 "references_expected": case["references"], "knowledge_expected": ["Good"]},
                grade(control, ready(), 0, 1), grade(control, [noisy, *ready()], 0, 1),
                grade(control, [], 1, 1)]
        report = summarize(rows)
        self.assertEqual(report["recall"], 1)
        self.assertEqual(report["controls_quiet"], 2)
        self.assertEqual(report["end_to_end"], {
            "planned": 9, "found": 3, "recall": 1 / 3,
            "skill": {"planned": 3, "found": 1, "recall": 1 / 3},
            "reference": {"planned": 3, "found": 1, "recall": 1 / 3},
            "knowledge": {"planned": 3, "found": 1, "recall": 1 / 3},
            "clean_complete": 2, "controls_planned": 3, "controls_clean": 1,
        })
