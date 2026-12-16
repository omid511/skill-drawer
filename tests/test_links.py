"""Tests for relative link integrity across audit, import, approval, graph, and maintenance."""

import tempfile
import unittest
from pathlib import Path

from skill_drawer.approval import inspect as inspect_proposal
from skill_drawer.drawer import (
    audit_skill,
    audit_skills,
    drawer_root,
    find_broken_links,
    import_skills,
    load_skill_file,
    rebuild_indexes,
)
from skill_drawer.graph import SkillGraph
from skill_drawer.maintain import run_maintenance
from skill_drawer.staging import stage


def _write_skill(directory: Path, slug: str, body: str, *, description: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    desc = description or f"Use when running {slug} checks. Not for unrelated tasks."
    path = directory / "SKILL.md"
    path.write_text(
        f"---\nname: {slug}\ndescription: {desc}\ndomain: backend\nsubcategory: security-auth\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


class LinkIntegrityTest(unittest.TestCase):
    def test_detects_missing_escaping_and_dangling_links_without_false_positives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = root / "proto"
            (skill_dir / "references").mkdir(parents=True)
            (skill_dir / "references" / "valid.md").write_text(
                "See `references/other.md` and `../../shared/leaked.md`.\n",
                encoding="utf-8",
            )
            (skill_dir / "references" / "other.md").write_text("# Other\n", encoding="utf-8")
            (skill_dir / "references" / "dangling.md").symlink_to(root / "does-not-exist.md")

            body = "\n".join([
                "# Proto",
                "Read `references/valid.md` and `references/missing.md`.",
                "External ref: `../tool-index.md` and [shared](../../shared/policy.md).",
                "Template placeholders `references/<topic>.md` and `references/*.md` are fine.",
                "User repo image ![hero](assets/hero-banner.svg) and [docs](https://example.com) are fine.",
                "App example (e.g. `scripts/build-sub-pages.js`) is fine.",
                "```bash",
                "cat references/ignored-inside-fence.md ../also-ignored.md",
                "```",
                "Verify output before stopping.",
            ])
            skill_md = _write_skill(skill_dir, "proto", body)
            rec = load_skill_file(skill_md)

            broken = find_broken_links(rec)
            self.assertEqual(broken["missing"], ["references/missing.md"])
            self.assertEqual(
                broken["escaping"],
                [
                    "../../shared/policy.md",
                    "../tool-index.md",
                    "references/valid.md -> ../../shared/leaked.md",
                ],
            )
            self.assertEqual(broken["dangling_symlinks"], ["references/dangling.md"])

            audit = audit_skill(rec)
            codes = {issue["code"] for issue in audit["issues"]}
            self.assertTrue({"broken_link", "escaping_link", "dangling_symlink"}.issubset(codes))
            self.assertLessEqual(audit["score"], 40)

            summary = audit_skills([root])["summary"]
            self.assertEqual(summary["broken_link_skills"], 1)

    def test_import_blocks_skills_with_broken_or_escaping_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            src = Path(tmp) / "incoming"
            _write_skill(
                src / "broken-skill",
                "broken-skill",
                "Read `references/missing.md` and `../sibling.md`.\nVerify before stopping.",
            )
            _write_skill(
                src / "clean-skill",
                "clean-skill",
                "Read `references/guide.md`.\nVerify before stopping.",
            )
            (src / "clean-skill" / "references").mkdir()
            (src / "clean-skill" / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")

            preview = import_skills(state, [src], apply=False)
            by_slug = {item["slug"]: item for item in preview["plan"]}
            self.assertEqual(by_slug["broken-skill"]["conflict"]["reason"], "broken_links")
            self.assertIn("references/missing.md", by_slug["broken-skill"]["broken_links"]["missing"])
            self.assertIn("../sibling.md", by_slug["broken-skill"]["broken_links"]["escaping"])
            self.assertNotIn("conflict", by_slug["clean-skill"])

            applied = import_skills(state, [src], apply=True)
            self.assertEqual(applied["staged"], 1)
            self.assertFalse((state / "skill-proposals" / "broken-skill").exists())
            self.assertTrue((state / "skill-proposals" / "clean-skill").exists())

    def test_approval_inspect_and_maintenance_surface_broken_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            staged_src = Path(tmp) / "staged-src" / "leaky"
            skill_md = _write_skill(
                staged_src,
                "leaky",
                "Read `../../shared/policy.md`.\nVerify before stopping.",
            )
            staged = stage(state, load_skill_file(skill_md), kind="import")
            inspection = inspect_proposal(state, staged["revision"])
            self.assertEqual(inspection["broken_links"]["escaping"], ["../../shared/policy.md"])
            self.assertTrue(any("broken or escaping relative links" in r for r in inspection["risks"]))

            # Also verify graph pathologies + maintenance flag active skills with broken links
            active_dir = drawer_root(state) / "drawers/backend/security-auth/broken-active"
            _write_skill(
                active_dir,
                "broken-active",
                "Read `references/gone.md`.\nVerify before stopping.",
            )
            rebuild_indexes(state)
            with SkillGraph(state) as graph:
                graph.sync()
                pathologies = graph.pathologies()
            self.assertEqual([item["slug"] for item in pathologies["broken_links"]], ["broken-active"])

            maint = run_maintenance(state, apply=False)
            broken_tasks = [t for t in maint["pending_queue"] if t["kind"] == "broken_links"]
            self.assertEqual(len(broken_tasks), 1)
            self.assertEqual(broken_tasks[0]["priority"], "high")
            self.assertIn("broken-active", broken_tasks[0]["summary"])


if __name__ == "__main__":
    unittest.main()
