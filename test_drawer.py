"""Tests for the Skill Drawer progressive-disclosure skill system."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skill_drawer.drawer import (
    _import_approved,
    audit_skills,
    create_skill_from_scripts,
    drawer_root,
    export_router_skill,
    find_overlaps,
    find_skills,
    import_skills,
    list_drawers,
    load_skill_file,
    merge_skills,
    optimize_skill,
    prune_drawer,
)


class SkillDrawerTests(unittest.TestCase):
    def _approve(self, state, revision):
        command = [sys.executable, "-m", "skill_drawer", "--state", str(state), "review"]
        subprocess.check_output([*command, "--inspect", revision], text=True, timeout=5)
        subprocess.check_output(
            [*command, "--approve", revision, "--reason", "Checked fixture scope and evidence"],
            text=True, timeout=5,
        )

    def _write_script(self, directory: Path, name: str, content: str) -> Path:
        path = directory / name
        path.write_text(content, encoding="utf-8")
        return path

    def _write_skill(self, directory: Path, slug: str, metadata: str = "") -> Path:
        directory.mkdir(parents=True)
        skill = directory / "SKILL.md"
        skill.write_text(
            f"---\nname: {slug}\ndescription: CSS typography and responsive layout.\n{metadata}"
            "---\n\n# Style guide\n\nCheck CSS and layout.\n",
            encoding="utf-8",
        )
        return skill

    def test_import_preserves_explicit_and_managed_placement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            flat = root / "flat"
            managed = root / "managed"
            explicit = self._write_skill(
                flat / "styled", "styled",
                "domain: backend\nsubcategory: delivery\ndisable-model-invocation: true\n",
            )
            self._write_skill(managed / "drawers" / "communication" / "notes" / "managed",
                              "managed", "invocation: user\n")
            self._write_skill(flat / "inferred", "inferred")
            source_text = explicit.read_text(encoding="utf-8")

            preview = import_skills(state, [flat, managed])
            self.assertFalse(drawer_root(state).exists())
            applied = import_skills(state, [flat, managed], apply=True)
            self.assertEqual((applied["imported"], applied["staged"]), (0, 3))
            self.assertFalse(drawer_root(state).exists())
            self.assertEqual(preview["plan"], [
                {key: entry[key] for key in planned}
                for planned, entry in zip(preview["plan"], applied["plan"], strict=True)
            ])
            self.assertTrue(all(entry["revision"] for entry in applied["plan"]))
            plan = {entry["slug"]: entry for entry in applied["plan"]}
            for slug, domain, subcategory in (
                ("styled", "backend", "delivery"),
                ("managed", "communication", "notes"),
            ):
                entry = plan[slug]
                self.assertEqual((entry["domain"], entry["subcategory"], entry["confidence"]),
                                 (domain, subcategory, 1.0))
                copied = Path(entry["skill"])
                self.assertEqual(load_skill_file(copied).invocation, "user")
                self._approve(state, entry["revision"])
                self.assertEqual(load_skill_file(Path(entry["target"]) / "SKILL.md").invocation, "user")
            self.assertEqual(plan["inferred"]["domain"], "frontend")
            self.assertLess(plan["inferred"]["confidence"], 1.0)
            self.assertEqual(explicit.read_text(encoding="utf-8"), source_text)

    def test_import_preserves_existing_slugs_and_reserves_new_slugs_across_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            drawer = drawer_root(state) / "drawers"
            existing = self._write_skill(drawer / "backend" / "original" / "existing", "existing")
            source_text = existing.read_text(encoding="utf-8")
            flat, other = root / "flat", root / "other"
            self._write_skill(flat / "existing", "existing", "domain: frontend\nsubcategory: alternative\n")
            self._write_skill(flat / "new", "new", "domain: backend\nsubcategory: original\n")
            self._write_skill(other / "new", "new", "domain: frontend\nsubcategory: alternative\n")
            self._write_skill(other / "same-target", "new", "domain: backend\nsubcategory: original\n")
            (flat / "managed-link").symlink_to(existing.parent)

            preview = import_skills(state, [flat, other])
            applied = import_skills(state, [flat, other], apply=True)
            self.assertEqual(preview["unique_skills"], applied["unique_skills"] + 1)
            self.assertEqual(preview["skipped_existing"], 1)  # Link points into the drawer.
            self.assertEqual(applied["skipped_existing"], 2)
            self.assertEqual((applied["imported"], applied["staged"]), (0, 1))
            accepted, = [entry for entry in applied["plan"] if "revision" in entry]
            self.assertEqual(Path(accepted["source"]), flat / "new")
            self.assertEqual(
                [(entry["slug"], entry["conflict"]["reason"]) for entry in applied["plan"] if "conflict" in entry],
                [("new", "planned_slug"), ("existing", "existing_slug"), ("new", "planned_slug")],
            )
            self.assertEqual(set(drawer.glob("*/*/*/SKILL.md")), {existing})
            self.assertEqual(existing.read_text(encoding="utf-8"), source_text)
            self._approve(state, accepted["revision"])
            self.assertEqual(set(drawer.glob("*/*/*/SKILL.md")),
                             {existing, drawer / "backend" / "original" / "new" / "SKILL.md"})

    def test_merge_keeps_both_relative_bundles_and_stricter_invocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            bucket = drawer_root(state) / "drawers" / "frontend" / "visual-design"
            for slug, access in (("lights", "model"), ("tones", "user")):
                guide = self._write_skill(bucket / slug, slug, f"invocation: {access}\nsources: [\"book\"]\n")
                ref = guide.parent / "references/setup.md"
                ref.parent.mkdir()
                ref.write_text(slug)
            with self.assertRaises(ValueError):
                merge_skills(state, "lights", "tones", into="lights", apply=True)
            result = merge_skills(state, "lights", "tones", into="studio", apply=True)
            merged = load_skill_file(Path(result["target"]))
            self.assertEqual(merged.invocation, "user")
            for slug in ("lights", "tones"):
                branch = merged.path.parent / "references" / slug
                self.assertTrue((branch / "SKILL.md").is_file())
                self.assertEqual((branch / "references/setup.md").read_text(), slug)

    def test_import_accounts_for_existing_and_planned_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            drawer = drawer_root(state) / "drawers" / "backend"
            for i in range(4):
                self._write_skill(drawer / "a" / f"existing-a-{i}", f"existing-a-{i}")
            for sub in ("b", "c", "d", "e"):
                self._write_skill(drawer / sub / f"existing-{sub}", f"existing-{sub}")
            flat = root / "flat"
            for slug, sub in (("fill-bucket", "a"), ("overflow-bucket", "a"),
                              ("fill-domain", "f"), ("overflow-domain", "g")):
                self._write_skill(flat / slug, slug, f"domain: backend\nsubcategory: {sub}\n")

            preview = import_skills(state, [flat])
            self.assertEqual(len(list(drawer.glob("*/*/SKILL.md"))), 8)
            applied = import_skills(state, [flat], apply=True)
            self.assertEqual((applied["imported"], applied["staged"]), (0, 2))
            self.assertEqual({entry["slug"] for entry in applied["plan"] if "revision" in entry},
                             {"fill-bucket", "fill-domain"})
            self.assertEqual(applied["skipped_existing"], 0)
            self.assertEqual(
                {entry["slug"]: entry["conflict"] for entry in applied["plan"] if "conflict" in entry},
                {
                    "overflow-bucket": {"reason": "capacity", "scope": "subcategory", "limit": 5},
                    "overflow-domain": {"reason": "capacity", "scope": "domain", "limit": 6},
                },
            )
            self.assertEqual(len(list((drawer / "a").glob("*/SKILL.md"))), 4)
            self.assertEqual({p.name for p in drawer.iterdir() if p.is_dir()}, set("abcde"))
            for entry in applied["plan"]:
                if "revision" in entry:
                    self._approve(state, entry["revision"])
            self.assertEqual(len(list((drawer / "a").glob("*/SKILL.md"))), 5)
            self.assertEqual({p.name for p in drawer.iterdir() if p.is_dir()}, set("abcdef"))

    def test_from_script_extracts_structure_and_scopes_drawers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()

            eval_script = self._write_script(
                root,
                "run_eval.py",
                '"""Run LLM benchmark evaluation harness and compare accuracy regressions."""\n'
                "import os\n"
                "import argparse\n"
                "API_KEY = os.environ.get('OPENAI_API_KEY')\n"
                "def run_benchmark(dataset, model):\n"
                "    # --dataset --model --apply --threshold --output --seed --workers --verbose\n"
                + ("    result = evaluate_sample_row(dataset, model, metric='exact_match')\n" * 80),
            )
            ui_script = self._write_script(
                root,
                "check_contrast.py",
                '"""Check WCAG typography color contrast for CSS design tokens."""\n'
                "def check_wcag():\n"
                "    return True\n",
            )

            res_ai = create_skill_from_scripts(
                state,
                "running-llm-evals",
                [eval_script],
                use_when="running LLM benchmark eval suites to catch accuracy regressions",
            )
            self.assertFalse(res_ai["created"])
            self.assertTrue(res_ai["staged"])
            self.assertTrue(res_ai["location"].startswith("ai-research/evals/"))
            self.assertIn("scripts/run_eval.py", res_ai["scripts"])
            self.assertIn("references/script-reference.md", res_ai["references"])
            self.assertGreaterEqual(res_ai["audit_score"], 90)
            self.assertGreater(res_ai["context_reduction_pct"], 0)
            self.assertEqual(list_drawers(state)["total_skills"], 0)
            self._approve(state, res_ai["revision"])

            res_fe = create_skill_from_scripts(
                state,
                "auditing-wcag-contrast",
                [ui_script],
                use_when="auditing frontend CSS typography and color contrast accessibility",
            )
            self.assertFalse(res_fe["created"])
            self.assertTrue(res_fe["staged"])
            self.assertTrue(res_fe["location"].startswith("frontend/"))
            self._approve(state, res_fe["revision"])

            # Tier 0 drawer map exists and lists both domains
            tier0 = list_drawers(state)
            self.assertEqual(tier0["tier"], 0)
            self.assertEqual(tier0["total_skills"], 2)
            self.assertTrue((drawer_root(state) / "DRAWERS.md").is_file())

            # Scoped search in ai-research MUST NOT return frontend skills
            ai_hits = find_skills(state, "eval contrast audit", domain="ai-research")
            self.assertEqual([m["slug"] for m in ai_hits["matches"]], ["running-llm-evals"])

            # Pre-create overlap guard blocks near-duplicate
            dup = create_skill_from_scripts(
                state,
                "running-llm-evals-copy",
                [eval_script],
                use_when="running LLM benchmark eval suites to catch accuracy regressions",
            )
            self.assertFalse(dup["created"])
            self.assertTrue(dup["blocked_by_overlap"])

            # Export Tier-0 router meta-skill
            router = export_router_skill(state)
            self.assertTrue(Path(router["router_skill"]).is_file())
            self.assertEqual(router["total_skills_routed"], 2)
            self.assertLess(router["tokens"], 400)

    def test_audit_overlaps_optimize_merge_and_prune(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            flat = root / "flat-skills"
            flat.mkdir()

            # Create a bloated UI skill with boilerplate, kitchen-sink description, large code block
            bloated_dir = flat / "ui-bloat"
            bloated_dir.mkdir()
            long_code = "\n".join(f"echo line {i}" for i in range(40))
            (bloated_dir / "SKILL.md").write_text(
                "---\n"
                "name: ui-bloat\n"
                f"description: {'design polish animate layout color typography dashboard landing form ' * 6}\n"
                "---\n\n"
                "# UI Bloat\n\n"
                "## Prerequisites\n\n"
                "Check if Python is installed:\n```bash\npython3 --version\nbrew install python3\n```\n\n"
                "## Examples\n\n"
                + ("Example detail line.\n" * 50)
                + "\n## Script\n\n```bash\n"
                + long_code
                + "\n```\n"
                + ("Filler line about frontend styling.\n" * 120),
                encoding="utf-8",
            )

            # Create an overlapping frontend design skill
            fe2 = flat / "frontend-style"
            fe2.mkdir()
            (fe2 / "SKILL.md").write_text(
                "---\n"
                "name: frontend-style\n"
                "description: Visual design polish layout color typography for landing pages and dashboards.\n"
                "---\n\n# Frontend Style\n\nMake distinctive typography and layout choices.\n",
                encoding="utf-8",
            )

            # Create a 3-skill prefix sprawl family (caveman*)
            for suffix in ("", "-commit", "-review"):
                cdir = flat / f"caveman{suffix}"
                cdir.mkdir()
                (cdir / "SKILL.md").write_text(
                    f"---\nname: caveman{suffix}\ndescription: Terse concise output style{suffix}.\n---\n\nBe brief.\n",
                    encoding="utf-8",
                )

            # Create a symlink duplicate to verify deduplication
            os.symlink(fe2, flat / "frontend-style-link")

            # Audit external flat directory (read-only)
            report = audit_skills([flat])
            self.assertEqual(report["summary"]["unique_skills"], 5)
            self.assertEqual(report["summary"]["symlink_duplicates_skipped"], 1)
            bloat_audit = next(s for s in report["skills"] if s["slug"] == "ui-bloat")
            issue_codes = {i["code"] for i in bloat_audit["issues"]}
            self.assertIn("line_budget", issue_codes)
            self.assertIn("kitchen_sink_description", issue_codes)
            self.assertIn("setup_boilerplate", issue_codes)
            self.assertIn("inline_code_bloat", issue_codes)

            # Overlaps detect both the frontend pair and caveman sprawl family
            ov = find_overlaps([flat], threshold=0.20)
            self.assertTrue(any(f["prefix"] == "caveman" and f["count"] == 3 for f in ov["sprawl_families"]))
            self.assertTrue(any({p["a"], p["b"]} == {"frontend-style", "ui-bloat"} for p in ov["overlaps"]))

            # Import into managed drawer
            preview = import_skills(state, [flat], apply=False)
            self.assertFalse(preview["applied"])
            self.assertEqual(preview["imported"], 0)

            applied = import_skills(state, [flat], apply=True)
            self.assertTrue(applied["applied"])
            self.assertEqual((applied["imported"], applied["staged"]), (0, 5))
            self.assertEqual({entry["slug"] for entry in applied["plan"] if "revision" in entry},
                             {"frontend-style", "ui-bloat", "caveman", "caveman-commit", "caveman-review"})
            self.assertEqual(_import_approved(state, [flat], apply=True)["imported"], 5)

            # Optimize ui-bloat
            opt = optimize_skill(state, "ui-bloat", apply=True)
            self.assertGreater(opt["tokens_saved"], 100)
            self.assertGreater(opt["after_score"], opt["before_score"])
            self.assertTrue(any(f.startswith("references/") for f in opt["extracted_files"]))
            self.assertTrue(any(f.startswith("scripts/") for f in opt["extracted_files"]))

            # Merge frontend-style + ui-bloat -> frontend-craft
            merged = merge_skills(state, "frontend-style", "ui-bloat", into="frontend-craft", apply=True)
            self.assertTrue(merged["applied"])
            self.assertTrue(Path(merged["target"]).is_file())
            self.assertTrue(Path(merged["archived_to"]).is_dir())
            self.assertGreater(merged["tokens_saved_on_load"], 0)

            # Prune preview + apply (set min_score high enough to catch stubs)
            pr_preview = prune_drawer(state, min_score=75, apply=False)
            self.assertFalse(pr_preview["applied"])
            self.assertGreater(pr_preview["candidate_count"], 0)

            pr_apply = prune_drawer(state, min_score=75, apply=True)
            self.assertTrue(pr_apply["applied"])
            self.assertEqual(len(pr_apply["archived"]), pr_preview["candidate_count"])



    def test_optimize_discloses_examples_without_hiding_procedure(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            directory = drawer_root(state) / "drawers/frontend/visual-design/safe-disclosure"
            directory.mkdir(parents=True)
            skill = directory / "SKILL.md"
            frontmatter = (
                "---\nname: safe-disclosure\ndescription: >-\n"
                "  Use when designing interfaces. Not for production deploys.\n"
                "disable-model-invocation: true\n# Keep the original metadata.\n---\n\n"
            )
            sample = (
                "## Examples: Homepage layouts\n\n~~~~markdown\n"
                "## Prerequisites\n\n```text\nexample fence\n```\n"
                + "".join(f"Sample header variant {i}\n" for i in range(25))
                + "~~~~\n\n"
            )
            code = "".join(f"echo sample-{i}\n" for i in range(25))
            core = (
                "## Prerequisites\n\nCheck installed tooling.\n\n"
                "## Safety\n\nNever run without approval.\n\n"
                "## Workflow\n\n<!-- branch: layout-only -->\n"
                "### Branch A\n\nUse this sequence only for drafts.\n\n"
                f"```bash\n{code}```\n\n"
                + "".join(f"{i}. Check draft field {i}.\n" for i in range(50))
                + "\n## Completion Check\n\nVerify the layout artifact.\n\n"
                + "## Examples: Published drafts\n\n"
                + "<!-- branch: published -->\n"
                + "".join(f"Draft item {i}.\n" for i in range(20))
            )
            original = frontmatter + "# Design\n\n" + sample + f"## Script\n\n```bash\n{code}```\n\n" + core
            skill.write_text(original, encoding="utf-8")
            for rel, content in (
                ("references/examples-homepage-layouts.md", "Handwritten reference"),
                ("scripts/extracted-1.sh", "Handwritten script"),
            ):
                existing = directory / rel
                existing.parent.mkdir()
                existing.write_text(content, encoding="utf-8")

            preview = optimize_skill(state, "safe-disclosure")
            self.assertEqual(skill.read_text(encoding="utf-8"), original)
            reference = "references/examples-homepage-layouts-2.md"
            script = "scripts/extracted-1-2.sh"
            self.assertEqual(preview["extracted_files"], [reference, script])
            self.assertFalse((directory / reference).exists())

            first = optimize_skill(state, "safe-disclosure", apply=True)
            text = skill.read_text(encoding="utf-8")
            self.assertTrue(first["applied"])
            self.assertTrue(text.startswith(frontmatter))
            self.assertTrue(text.endswith(core))
            self.assertIn(f"[Examples: Homepage layouts]({reference})", text)
            self.assertIn(f"See [the script listing]({script}).", text)
            self.assertNotIn("Execute", text)
            self.assertEqual((directory / reference).read_text(encoding="utf-8"), sample)
            self.assertEqual((directory / script).read_text(encoding="utf-8"), code)
            self.assertEqual((directory / "references/examples-homepage-layouts.md").read_text(),
                             "Handwritten reference")
            self.assertEqual((directory / "scripts/extracted-1.sh").read_text(), "Handwritten script")

            os.utime(skill, ns=(1_000_000_000, 1_000_000_000))
            second = optimize_skill(state, "safe-disclosure", apply=True)
            self.assertFalse(second["applied"])
            self.assertEqual(second["extracted_files"], [])
            self.assertEqual(skill.stat().st_mtime_ns, 1_000_000_000)

    def test_optimize_refinement_is_advisory_for_unchanged_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            directory = drawer_root(state) / "drawers/frontend/visual-design/advisory"
            path = self._write_skill(directory, "advisory")
            with path.open("a", encoding="utf-8") as file:
                file.write("\n## Examples\n\n"
                           + "Optional layout information.\n" * 10
                           + "Read `references/current.md` for the established variants.\n"
                           + "\n## Examples: Incomplete\n\n````markdown\n"
                           + "## Internal heading\n" * 15)
            original = path.read_text(encoding="utf-8")
            with patch("skill_drawer.drawer._refine_with_model", return_value={
                "description": "Use when laying out dashboards.",
                "workflow": [],
                "quick_start": "   ",
                "completion_check": "...",
            }):
                result = optimize_skill(state, "advisory", apply=True, refine=True)
            self.assertEqual(result["refinement_suggestion"], {
                "description": "Use when laying out dashboards.",
            })
            self.assertFalse(result["applied"])
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertFalse((directory / "references").exists())


if __name__ == "__main__":
    unittest.main()
