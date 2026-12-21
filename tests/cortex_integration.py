"""Run with `python -m unittest cortex_integration` when yt-cortex is installed."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ig_graph import KnowledgeGraph, select_finding
from skill_drawer.drawer import _build_from_reports, create_skill_from_reports
from skill_drawer.graph import SkillGraph, format_resolved_markdown
from skill_drawer.maintain import run_maintenance
from skill_drawer.preflight import preflight
from tests.test_graph import _write_drawer_skill


class CortexIntegrationTests(unittest.TestCase):
    def _approve_revision(self, state, revision, reason):
        command = [sys.executable, "-m", "skill_drawer", "--state", str(state), "review"]
        subprocess.check_output([*command, "--inspect", revision], text=True, timeout=5)
        approved = json.loads(subprocess.check_output(
            [*command, "--approve", revision, "--reason", reason], text=True, timeout=5,
        ))
        self.assertTrue(approved["published"])

    def test_inbox_requires_reviewed_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            # Add an admitted report in state/posts/yt:NewVid12345/report.json not covered by any skill yet
            post_dir = state / "posts" / "yt:NewVid12345"
            post_dir.mkdir(parents=True)
            rep = {
                "id": "yt:NewVid12345",
                "url": "https://www.youtube.com/watch?v=NewVid12345",
                "kind": "youtube",
                "title": "Prompt Caching Eval Techniques",
                "analysis": {
                    "summary": "Prompt caching eval tips.",
                    "items": [],
                    "insights": [{
                        "title": "Measure prompt cache hit ratio on golden eval sets",
                        "instruction": "Log cache-read tokens per turn and assert >=70% hit rate.",
                        "evidence": {"source": "transcript", "quote": "log cache read tokens", "frame": None},
                    }],
                    "knowledge": [],
                    "gaps": [],
                },
                "links": [],
                "admissions": {},
            }
            rep = select_finding(rep, "t1", "Actionable eval check", for_skill=True)
            (post_dir / "report.json").write_text(json.dumps(rep), encoding="utf-8")

            preview = run_maintenance(state, apply=False)
            self.assertEqual(len(preview["inbox"]["new_skill_candidates"]), 1)

            made = _build_from_reports(state, "prompt-cache-eval", [rep],
                                       use_when="measuring prompt cache hit ratio on golden eval sets")
            self.assertTrue(made["created"])
            self.assertFalse(run_maintenance(state)["inbox"]["drift_candidates"])
            self.assertEqual(preflight(state, "Measure prompt cache hit ratio on golden eval sets")["skills"],
                             ["prompt-cache-eval"])
            self.assertFalse(preflight(state, "Design a golden wedding invitation")["skills"])
            report_path = post_dir / "report.json"
            original = Path(made["skill"]).read_bytes()
            rep["analysis"]["insights"].append({
                "title": "Exclude retries", "instruction": "Do not count retry attempts.",
                "evidence": {"source": "caption", "quote": "exclude retries", "frame": None},
            })
            rep = select_finding(rep, "t2", "Avoid double counting.", for_skill=True)
            report_path.write_text(json.dumps(rep))
            drift = run_maintenance(state, apply=True)["inbox"]
            self.assertEqual(drift["drift_candidates"][0]["reason"], "added: t2")
            self.assertEqual(drift["new_skill_candidates"], [])
            rep["admissions"] = {}
            report_path.write_text(json.dumps(rep))
            self.assertIn("withdrawn", run_maintenance(state)["inbox"]["drift_candidates"][0]["reason"])
            report_path.unlink()
            self.assertEqual(run_maintenance(state)["inbox"]["drift_candidates"][0]["reason"], "source unavailable")
            self.assertEqual(Path(made["skill"]).read_bytes(), original)

    def test_long_workflow_keeps_exact_steps_and_sparse_citations(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            reports = []
            for i in range(8):
                entry = {"title": f"Check partition {i}", "instruction": f"Never skip partition {i}. " + "Data example. " * 70,
                         "evidence": {"source": "frame", "quote": f"partition {i}", "frame": i + 1}}
                report = {"id": f"video{i}", "url": f"https://www.instagram.com/reel/video{i}/", "kind": "video",
                          "analysis": {"items": [], "insights": [dict(entry, instruction="Unapproved advice."), entry],
                                       "gaps": ["Version unknown."]}, "links": []}
                reports.append(select_finding(report, "t2", "Required partition check.", for_skill=True))
            reports.append(dict(reports[0], id="corroboration"))
            for report in reports:
                report_path = state / "posts" / report["id"] / "report.json"
                report_path.parent.mkdir(parents=True)
                report_path.write_text(json.dumps(report), encoding="utf-8")
            created = create_skill_from_reports(state, "partition-checks", reports + [reports[0]])
            self.assertFalse(created["created"])
            self.assertTrue(created["staged"])
            guide = Path(created["skill"])
            self.assertLessEqual(created["skill_md_tokens"], 1200)
            self.assertEqual(created["unique_steps"], 8)
            text = guide.read_text()
            for step in (guide.parent / "references").glob("step-*.md"):
                self.assertIn("references/" + step.name, text)
                text += step.read_text()
            for report in reports:
                self.assertEqual(text.count(report["analysis"]["insights"][1]["instruction"]), 1)
            self.assertNotIn("Unapproved advice", text)
            evidence = json.loads(Path(created["reference"]).read_text().split("```json\n")[1].split("\n```")[0])
            self.assertEqual([(r["source_id"], r["finding_id"], r["fingerprint"], r["evidence"]) for r in evidence["findings"]],
                             [(r["id"], "t2", r["admissions"]["t2"]["fingerprint"], r["analysis"]["insights"][1]["evidence"])
                              for r in reports])
            self.assertEqual(evidence["sources"][0]["gaps"], ["Version unknown."])
            self._approve_revision(state, created["revision"], "Verified partition steps and source citations")
            duplicate = create_skill_from_reports(state, "unrelated-slug", [reports[0]], use_when="checking a data segment")
            self.assertTrue(duplicate["blocked_by_overlap"])
            self.assertEqual(duplicate["overlaps"][0]["slug"], "partition-checks")

    def test_resolve_surfaces_knowledge_graph_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            projects = (
                ("MotionReel1", "Motion", "Animation and motion library for React with scroll effects.", "https://motion.dev/"),
                ("JitterReel1", "Jitter", "Browser-based motion design with real-time collaboration.", "https://jitter.video/"),
                ("StoreReel1", "Cloudflare R2", "S3-compatible object storage with no egress fees.",
                 "https://developers.cloudflare.com/r2/"),
                ("SoupReel1", "Soup", "Fine-tuning AI models from a YAML configuration.", "https://example.org/soup"),
                ("ToolReel1", "Astryx", "Batch multiple calls into one tool.", "https://example.org/astryx"),
            )
            with KnowledgeGraph(state) as kg:
                for reel, name, detail, url in projects:
                    rep = {
                        "id": f"ig:{reel}",
                        "url": f"https://www.instagram.com/reel/{reel}/",
                        "kind": "video",
                        "analysis": {
                            "summary": detail,
                            "items": [{
                                "name": name, "useful_for": detail,
                                "evidence": {"source": "transcript", "quote": detail, "frame": None},
                            }],
                            "insights": [], "knowledge": [], "gaps": [],
                        },
                        "links": [{
                            "status": "verified", "name": name, "url": url,
                            "source_url": url, "reason": "Official site",
                        }],
                        "project_gate": {"p1": {
                            "status": "keep", "url": url, "capability": detail,
                            "evidence": [{"url": url, "quote": detail}],
                            "reason": "Verified project", "priority": 5,
                        }},
                        "admissions": {},
                    }
                    kg.record(select_finding(rep, "p1", "Useful project", for_skill=False))
                lora = "LoRA fine-tuning rank selection transformer language model"
                self.assertEqual([m["label"] for m in kg.find(lora)["matches"]], ["Soup"])
                denied = "Find motion design for editing together in a browser; exclude React libraries."
                for compact in (True, False):
                    self.assertEqual([m["label"] for m in kg.find(denied, compact=compact)["matches"]], ["Jitter"])

            with SkillGraph(state) as sg:
                self.assertEqual(preflight(state, denied)["knowledge"], ["Jitter"])
                storage_paraphrase = "Need an S3-compatible bucket where outbound transfer won't add a fee."
                self.assertEqual(preflight(state, storage_paraphrase)["knowledge"], ["Cloudflare R2"])
                self.assertEqual(preflight(state, "Which saved tool supports real-time collaboration?")["knowledge"],
                                 ["Jitter"])
                res = sg.resolve("react scroll animation", domain="frontend")
                self.assertEqual(len(res["knowledge_matches"]), 1)
                self.assertEqual(res["knowledge_matches"][0]["label"], "Motion")
                md = format_resolved_markdown(res)
                self.assertIn("Curated Knowledge Graph Matches", md)
                self.assertIn("https://motion.dev/", md)
                self.assertEqual(sg.resolve(lora)["knowledge_matches"], [])
                self.assertEqual(sg.resolve(f"{lora}? Advice only, at most three tool calls.")["knowledge_matches"], [])
                storage = sg.resolve("low cost S3 compatible object storage no egress fees")
                self.assertEqual([(m["label"], m["url"]) for m in storage["knowledge_matches"]],
                                 [("Cloudflare R2", "https://developers.cloudflare.com/r2/")])
                exact = sg.resolve("  MOTION  ")
                self.assertEqual([m["label"] for m in exact["knowledge_matches"]], ["Motion"])

                _write_drawer_skill(state, "frontend", "ui-engineering", "studio",
                                    description="Plan an exhibition.", body="Check the venue.",
                                    extra_fm='sources: [example]\nhandoffs: ["studio: bucket outbound"]\n')
                sg.sync()
                scoped = preflight(state, storage_paraphrase, workflow="studio")
                self.assertEqual(scoped["skills"], ["studio"])
                self.assertEqual(scoped["knowledge"], [])
                result = preflight(state, "Show what happens to outbound transfers when the bucket is saved.",
                                   workflow="studio")
                self.assertEqual(result["skills"], ["studio"])
                self.assertEqual(result["knowledge"], [])
                combined = preflight(state, "Choose a bucket for outbound transfers. "
                                     "Which saved tool supports real-time collaboration?", workflow="studio")
                self.assertEqual(combined["skills"], ["studio"])
                self.assertEqual(combined["knowledge"], ["Jitter"])

                _write_drawer_skill(state, "frontend", "ui-engineering", "buckets",
                                    description="Configure S3-compatible storage.", body="Check the region.",
                                    extra_fm='sources: [example]\ntags: ["trigger:s3 storage"]\n')
                sg.sync()
                direct = preflight(state, "Configure S3 compatible object storage with no egress fees.")
                self.assertEqual(direct["skills"], ["buckets"])
                self.assertEqual(direct["knowledge"], [])
                choice = preflight(state, "Which S3 compatible object storage has no egress fees?")
                self.assertEqual(choice["skills"], ["buckets"])
                self.assertEqual(choice["knowledge"], ["Cloudflare R2"])

            result = subprocess.run(
                [sys.executable, "-B", "-m", "skill_drawer", "--state", str(state),
                 "resolve", "--no-mark-used", "--format", "json", "--", "-"],
                input="What S3-compatible object storage would you pick with no egress fees?",
                text=True, capture_output=True, check=True, timeout=5,
            )
            self.assertEqual([m["label"] for m in json.loads(result.stdout)["knowledge_matches"]],
                             ["Cloudflare R2"])
            self.assertEqual(result.stderr, "")

            find = [sys.executable, "-B", "-m", "ig_sync",
                    "--state", str(state), "graph", "find"]
            query = "s3 compatible object storage no egress fees"
            original = subprocess.check_output([*find, "--", query], text=True, timeout=5)
            brief = subprocess.check_output([*find, "--brief", "--", query], text=True, timeout=5)
            self.assertIn("neighbors", json.loads(original)["matches"][0])
            matches = json.loads(brief)["matches"]
            self.assertEqual([(m["label"], m["url"]) for m in matches],
                             [("Cloudflare R2", "https://developers.cloudflare.com/r2/")])
            self.assertTrue(matches[0]["sources"])
            self.assertNotIn("neighbors", matches[0])
            self.assertGreater(len(brief.splitlines()), 1)
            empty = subprocess.check_output([*find, "--brief", "--", "sourdough ferment"], text=True, timeout=5)
            self.assertEqual(json.loads(empty), {"matches": []})

    def test_from_report_creates_cited_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            fake_report = {
                "id": "yt:Test1234567",
                "url": "https://www.youtube.com/watch?v=Test1234567",
                "kind": "youtube",
                "title": "Codebase Mapping with Floor Plan",
                "analysis": {
                    "summary": "Map codebases locally.",
                    "items": [{
                        "name": "Floor Plan",
                        "useful_for": "Generates local interactive plain-English codebase maps.",
                        "evidence": {"source": "transcript", "quote": "open source plugin called floor plan", "frame": None},
                    }],
                    "insights": [{
                        "title": "Zero-token static scan before LLM summaries",
                        "instruction": "Scan files deterministically and fingerprint them before calling a model.",
                        "evidence": {"source": "transcript", "quote": "takes zero tokens", "frame": None},
                    }],
                    "knowledge": [],
                    "gaps": [],
                },
                "links": [{
                    "status": "verified",
                    "name": "haydenschmitty/floorplan",
                    "url": "https://github.com/haydenschmitty/floorplan",
                    "source_url": "https://github.com/haydenschmitty/floorplan",
                    "reason": "Verified GitHub repo.",
                }],
                "project_gate": {
                    "p1": {
                        "status": "keep",
                        "url": "https://github.com/haydenschmitty/floorplan",
                        "capability": "Generates local interactive plain-English codebase maps.",
                        "evidence": [{"url": "https://github.com/haydenschmitty/floorplan", "quote": "open-source plugin"}],
                        "reason": "First-party open-source plugin",
                        "priority": 5,
                    }
                },
                "admissions": {},
            }
            fake_report = select_finding(fake_report, "p1", "Useful tool", for_skill=True)
            knowledge = create_skill_from_reports(state, "project-only", [fake_report])
            self.assertTrue(knowledge["reference_only"])
            self.assertFalse(knowledge["created"])
            fake_report = select_finding(fake_report, "t1", "Useful technique", for_skill=True)
            report_path = state / "posts" / fake_report["id"] / "report.json"
            report_path.parent.mkdir(parents=True)
            report_path.write_text(json.dumps(fake_report), encoding="utf-8")

            res = create_skill_from_reports(
                state,
                "mapping-codebases-with-floorplan",
                [fake_report],
                use_when="orienting inside an unfamiliar codebase with a local map",
                not_for="financial data",
            )
            self.assertFalse(res["created"])
            self.assertTrue(res["staged"])
            self.assertGreater(res["skill_md_tokens"], 0)
            self.assertEqual(res["location"], "agent-ops/codebase-mapping/mapping-codebases-with-floorplan")
            self.assertTrue(Path(res["skill"]).is_file())
            self.assertTrue(Path(res["reference"]).is_file())
            self.assertGreaterEqual(res["audit_score"], 90)
            guide = Path(res["skill"])
            self.assertIn("Scan files deterministically", guide.read_text())
            self.assertIn("references/projects.md", guide.read_text())
            self.assertIn("https://github.com/haydenschmitty/floorplan",
                          (guide.parent / "references/projects.md").read_text())
            title = fake_report["analysis"]["insights"][0]["title"]
            self.assertEqual(preflight(state, title)["skills"], [])
            self._approve_revision(state, res["revision"], "Checked the cited mapping technique")
            self.assertEqual(preflight(state, title)["skills"], ["mapping-codebases-with-floorplan"])
            for query in ("Run a static scan", title + " for financial data"):
                self.assertEqual(preflight(state, query)["skills"], [])
