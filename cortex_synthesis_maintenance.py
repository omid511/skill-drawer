"""Run with `python -m unittest cortex_synthesis_maintenance` when yt-cortex is installed."""

import json
import tempfile
import unittest
from pathlib import Path

from ig_graph import select_finding
from skill_drawer.drawer import _build_from_reports, create_skill_from_reports
from skill_drawer.graph import SkillGraph
from skill_drawer.maintain import run_maintenance
from skill_drawer.preflight import preflight
from skill_drawer.reports import snapshot
from skill_drawer.synthesis import synthesize


class SynthesisMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.original = self.reviewed_report("OrigEval001", "Log prompt cache hit ratio on golden eval sets.")
        self.additional = self.reviewed_report("MoreEval001", "Measure prompt cache hit ratio on held-out eval sets.")
        self.save_report(self.original)
        made = _build_from_reports(
            self.state, "prompt-cache-eval", [self.original],
            use_when="measuring prompt cache hit ratio on golden eval sets",
        )
        self.guide = Path(made["skill"])
        self.sources = self.guide.parent / "references" / "sources.md"
        self.ledger = self.sources.with_name("synthesis.md")
        self.save_report(self.additional)

    @staticmethod
    def reviewed_report(video_id, instruction):
        return select_finding({
            "id": f"yt:{video_id}",
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "kind": "youtube",
            "title": "Prompt cache eval",
            "analysis": {
                "summary": "Prompt cache eval techniques.",
                "items": [],
                "insights": [{
                    "title": "Measure prompt cache hit ratio on golden eval sets",
                    "instruction": instruction,
                    "evidence": {"source": "transcript", "quote": instruction, "frame": None},
                }],
                "knowledge": [],
                "gaps": [],
            },
            "links": [],
            "admissions": {},
        }, "t1", "Actionable cache evaluation check", for_skill=True)

    def save_report(self, report):
        path = self.state / "posts" / report["id"] / "report.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report), encoding="utf-8")
        return path

    def ledger_text(self):
        stored = snapshot(self.additional)
        data = {"sources": [stored["source"]], "findings": stored["findings"], "decisions": [
            {"finding": self.additional["id"] + "#t1", "action": "covered", "reason": "See cache check."},
        ]}
        return f"# Synthesis ledger\n\n```json\n{json.dumps(data)}\n```\n"

    def test_review_binds_assets_and_admissions_then_preserves_authored_content(self):
        original = self.guide.read_bytes() + b"\r\nKeep this local exception.\r\n"
        self.guide.write_bytes(original)
        evidence = self.sources.read_bytes()
        asset = self.sources.with_name("local.txt")
        asset.write_bytes(b"v1")
        extra = self.reviewed_report("MoreEval002", "Validate the cache manifest before publication.")
        self.save_report(extra)
        polite = self.reviewed_report("MoreEval001", "Please measure prompt cache hit ratio on held-out eval sets.")
        self.save_report(polite)
        inputs = [polite, extra]

        def run(**kwargs):
            return synthesize(self.state, "prompt-cache-eval", inputs, **kwargs)

        review = run()["review"]
        with self.assertRaisesRegex(ValueError, "requires --review"):
            run(apply=True)
        with self.assertRaisesRegex(ValueError, "reason"):
            run(review=review, apply=True)
        review["decisions"] = {
            "yt:MoreEval001#t1": {"action": "add", "reason": "Check generalization too.",
                                 "text": "Measure prompt cache hit ratio on held-out eval sets."},
            "yt:MoreEval002#t1": {"action": "add", "reason": "Check the manifest separately."},
        }
        asset.write_bytes(b"v2")
        with self.assertRaisesRegex(ValueError, "stale"):
            run(review=review, apply=True)
        asset.write_bytes(b"v1")
        inputs[1] = self.reviewed_report("MoreEval002", "Use a different manifest.")
        with self.assertRaisesRegex(ValueError, "stale"):
            run(review=review, apply=True)
        inputs[1] = extra
        preview = run(review=review)
        self.assertEqual(self.guide.read_bytes(), original)
        self.assertFalse(self.ledger.exists())
        self.assertTrue(run(review=review, apply=True)["applied"])
        self.assertEqual(self.guide.read_bytes(), original + preview["appended_text"].encode())
        self.assertEqual(self.sources.read_bytes(), evidence)
        self.assertEqual(asset.read_bytes(), b"v1")
        self.assertIn("- Measure prompt cache hit ratio on held-out eval sets.", self.guide.read_text())
        self.assertIn("Validate the cache manifest", self.guide.read_text())
        self.assertIn("Please measure prompt cache hit ratio on held-out eval sets.", self.ledger.read_text())
        self.assertFalse(run(review=review, apply=True)["applied"])
        self.assertEqual(run_maintenance(self.state)["inbox"]["drift_candidates"], [])
        self.assertTrue(create_skill_from_reports(self.state, "check-manifests", [extra])["blocked_by_overlap"])

    def test_conflict_stays_in_maintenance_and_duplicate_stays_out_of_body(self):
        self.guide.write_bytes(self.guide.read_bytes() + b"\n- Keep cache snapshots for 7 days.\n")
        original = self.guide.read_bytes()
        conflict = self.reviewed_report("MoreEval001", "Keep cache snapshots for 3 days.")
        duplicate = self.reviewed_report("MoreEval003", "Log prompt cache hit ratio on golden eval sets.")
        for report in (conflict, duplicate):
            self.save_report(report)
        args = self.state, "prompt-cache-eval", [conflict, duplicate]
        with SkillGraph(self.state) as graph:
            graph.sync()
        query = "Measure prompt cache hit ratio on golden eval sets"
        before = preflight(self.state, query)
        self.assertEqual(before["skills"], ["prompt-cache-eval"])
        plan = synthesize(*args)
        self.assertEqual([row["status"] for row in plan["findings"]], ["review", "exact"])
        review = plan["review"]
        choices = review["decisions"]
        choices["yt:MoreEval001#t1"] = {"action": "add", "reason": "Different retention period."}
        choices["yt:MoreEval003#t1"] = {"action": "covered", "reason": "First step."}
        with self.assertRaisesRegex(ValueError, "hold"):
            synthesize(*args, review=review, apply=True)
        choices["yt:MoreEval001#t1"]["action"] = "hold"
        synthesize(*args, review=review, apply=True)
        self.assertEqual(self.guide.read_bytes(), original)
        self.assertEqual([item["reason"] for item in run_maintenance(self.state)["inbox"]["drift_candidates"]],
                         ["unresolved findings: t1"])
        self.assertEqual(preflight(self.state, query)["notes"], before["notes"])
        with SkillGraph(self.state) as graph:
            loaded, = graph.resolve("prompt-cache-eval", hops=0, mark_used=False)["loaded"]
        self.assertIn(str(self.ledger), loaded["references"])

    def test_compression_cannot_drop_parameters_or_exceed_entry_budget(self):
        report = self.reviewed_report("MoreEval001", "Verify `--dry-run` output for at least 30 seconds.")
        args = self.state, "prompt-cache-eval", [report]
        review = synthesize(*args)["review"]
        choice = {"action": "add", "text": "Inspect output.", "reason": "Check runtime."}
        review["decisions"]["yt:MoreEval001#t1"] = choice
        with self.assertRaisesRegex(ValueError, "parameters"):
            synthesize(*args, review=review, apply=True)
        self.guide.write_bytes(self.guide.read_bytes() + b"\nLocal rule.\n" * 80)
        review = synthesize(*args)["review"]
        del choice["text"]
        review["decisions"]["yt:MoreEval001#t1"] = choice
        with self.assertRaisesRegex(ValueError, "budget"):
            synthesize(*args, review=review, apply=True)
        self.assertFalse(self.ledger.exists())

    def test_manual_rewrite_cannot_remove_a_prerequisite(self):
        report = self.reviewed_report("MoreEval001", "Validate the manifest after the reviewer signs off.")
        args = self.state, "prompt-cache-eval", [report]
        review = synthesize(*args)["review"]
        review["decisions"]["yt:MoreEval001#t1"] = {
            "action": "add", "text": "Validate the manifest.", "reason": "Shorten the check.",
        }
        before = self.guide.read_bytes()
        with self.assertRaisesRegex(ValueError, "preserve the instruction"):
            synthesize(*args, review=review, apply=True)
        self.assertEqual(self.guide.read_bytes(), before)
        self.assertFalse(self.ledger.exists())

    def test_related_report_proposes_read_only_synthesis(self):
        guide_before = self.guide.read_bytes()
        report = run_maintenance(self.state)
        self.assertEqual(report["inbox"]["new_skill_candidates"], [])
        tasks = [task for task in report["agent_tasks"] if task["kind"] == "knowledge_drift"]
        self.assertEqual([task.get("command") for task in tasks], [
            "skill-drawer synthesize prompt-cache-eval yt:MoreEval001",
        ])
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.guide.read_bytes(), guide_before)

    def test_original_and_synthesis_sources_are_tracked_independently(self):
        self.ledger.write_text(self.ledger_text(), encoding="utf-8")
        preserved = {path: path.read_bytes() for path in (self.guide, self.sources, self.ledger)}
        self.assertEqual(run_maintenance(self.state)["inbox"], {
            "new_skill_candidates": [], "drift_candidates": [], "errors": [],
        })

        self.additional["analysis"]["insights"].append({
            "title": "Exclude retries",
            "instruction": "Do not count retry attempts.",
            "evidence": {"source": "caption", "quote": "exclude retries", "frame": None},
        })
        self.additional = select_finding(self.additional, "t2", "Avoid double counting", for_skill=True)
        self.save_report(self.additional)
        self.assertEqual(run_maintenance(self.state)["inbox"]["drift_candidates"], [{
            "post_id": self.additional["id"], "closest_skill": "prompt-cache-eval", "reason": "added: t2",
        }])

        self.save_report({**self.additional, "admissions": {}})
        self.save_report({**self.original, "admissions": {}})
        inbox = run_maintenance(self.state)["inbox"]
        self.assertEqual(inbox["new_skill_candidates"], [])
        self.assertEqual({row["post_id"]: row["reason"] for row in inbox["drift_candidates"]}, {
            self.original["id"]: "admission withdrawn or stale",
            self.additional["id"]: "admission withdrawn or stale",
        })
        for path, before in preserved.items():
            self.assertEqual(path.read_bytes(), before)

    def test_synthesis_covers_report_without_frontmatter_sources(self):
        self.save_report(self.original).unlink()
        lines = self.guide.read_text(encoding="utf-8").splitlines(keepends=True)
        self.guide.write_text("".join(line for line in lines if not line.startswith("sources: ")), encoding="utf-8")
        self.sources.unlink()
        self.ledger.write_text(self.ledger_text(), encoding="utf-8")
        self.assertEqual(run_maintenance(self.state)["inbox"], {
            "new_skill_candidates": [], "drift_candidates": [], "errors": [],
        })

    def test_invalid_or_linked_synthesis_is_an_actionable_inbox_error(self):
        target = self.state / "external-ledger.md"
        target.write_text(self.ledger_text(), encoding="utf-8")
        for linked in (False, True):
            with self.subTest(linked=linked):
                if linked:
                    self.ledger.symlink_to(target)
                else:
                    self.ledger.write_text("```json\n{invalid}\n```\n", encoding="utf-8")
                report = run_maintenance(self.state)
                errors = report["inbox"]["errors"]
                self.assertEqual([(error["skill"], error["path"]) for error in errors], [
                    ("prompt-cache-eval", str(self.ledger)),
                ])
                self.assertIn("Repair or restore", errors[0]["reason"])
                self.assertEqual([row["post_id"] for row in report["inbox"]["drift_candidates"]], [
                    self.additional["id"],
                ])
                self.assertIn("inbox_incomplete", [task["kind"] for task in report["agent_tasks"]])
                self.ledger.unlink()
