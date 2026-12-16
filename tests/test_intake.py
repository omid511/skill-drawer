import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skill_drawer import drawer, evidence, staging
from skill_drawer.intake import check_inputs


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"

    def bundle(self, name):
        bundle = self.root / "upstream" / name
        bundle.mkdir(parents=True)
        (bundle / "SKILL.md").write_text(
            f'---\nname: {name}\ndescription: "Use when validating release manifests. Not for deployments."\n'
            'domain: devops\nsubcategory: automation\n---\n\n# Release manifests\n\nVerify each manifest entry.\n',
            encoding="utf-8",
        )
        return bundle

    def test_import_retries_keep_revision_and_pins_non_guide_assets(self):
        bundle = self.bundle("release-manifest")
        attachment = bundle / "checklist.txt"
        attachment.write_text("Compare against the previous release.", encoding="utf-8")
        roots = [bundle.parent]
        preview = drawer.import_skills(self.state, roots)
        self.assertNotIn("staged", preview)
        self.assertFalse(self.state.exists())

        first = drawer.import_skills(self.state, roots, apply=True)
        again = drawer.import_skills(self.state, roots, apply=True)
        self.assertEqual((first["imported"], first["staged"], again["staged"]), (0, 1, 0))
        self.assertEqual(first["plan"][0]["revision"], again["plan"][0]["revision"])
        self.assertTrue(again["plan"][0]["already_pending"])
        self.assertFalse((drawer.drawer_root(self.state) / "drawers").exists())
        [(ticket, rec)] = staging.pending(self.state)
        self.assertFalse(evidence.current(self.state, rec.path))
        check_inputs(self.state, ticket, rec)

        attachment.write_text("Changed after review.", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "stale"):
            check_inputs(self.state, ticket, rec)
        changed = drawer.import_skills(self.state, roots, apply=True)
        self.assertEqual(changed["plan"][0]["conflict"], {"reason": "pending_slug", "revision": ticket["revision"]})

    def test_import_refuses_linked_bundle_members(self):
        bundle = self.bundle("linked-manifest")
        private = self.root / "outside.txt"
        private.write_text("not part of the import", encoding="utf-8")
        (bundle / "reference.txt").symlink_to(private)
        result = drawer.import_skills(self.state, [bundle.parent], apply=True)
        self.assertEqual(result["staged"], 0)
        self.assertEqual(result["plan"][0]["conflict"]["reason"], "invalid_bundle")
        self.assertEqual(list(staging.pending(self.state)), [])

    def test_force_stages_replacement_and_keeps_source_lines_and_hash(self):
        source = self.root / "verify.sh"
        content = b"#!/bin/sh\n# Verify the original manifest.\n"
        source.write_bytes(content)
        old = drawer._build_from_scripts(self.state, "manifest-verify", [source], domain="devops", subcategory="automation")
        active = Path(old["skill"])
        before = active.read_bytes()
        updated = content.replace(b"original", b"revised")
        source.write_bytes(updated)
        staged = drawer.create_skill_from_scripts(
            self.state, "manifest-verify", [source], domain="devops", subcategory="automation", force=True,
        )
        self.assertFalse(staged["created"])
        self.assertTrue(staged["staged"])
        self.assertEqual(active.read_bytes(), before)
        path = Path(staged["skill"])
        self.assertEqual((path.parent / "scripts/verify.sh").read_bytes(), updated)
        self.assertIn("`scripts/verify.sh`, line 2", path.read_text(encoding="utf-8"))
        self.assertIn(hashlib.sha256(updated).hexdigest(),
                      (path.parent / "references/script-reference.md").read_text(encoding="utf-8"))
        [(ticket, rec)] = staging.pending(self.state)
        check_inputs(self.state, ticket, rec)
        source.unlink()
        with self.assertRaisesRegex(ValueError, "stale"):
            check_inputs(self.state, ticket, rec)

    def test_script_stages_in_nonempty_bucket_but_not_full_bucket(self):
        source = self.root / "verify.txt"
        source.write_text("Verify the release manifest.\n", encoding="utf-8")
        kwargs = dict(domain="devops", subcategory="automation", force=True)
        bucket = drawer.drawer_root(self.state) / "drawers/devops/automation"

        def seed(index):
            name = f"existing-{index}"
            guide = bucket / name / "SKILL.md"
            guide.parent.mkdir(parents=True)
            guide.write_bytes((self.bundle(name) / "SKILL.md").read_bytes())

        seed(0)
        result = drawer.create_skill_from_scripts(self.state, "verify-manifest", [source], **kwargs)
        self.assertTrue(result["staged"])
        self.assertFalse(result["created"])
        self.assertEqual(result["total_drawer_skills"], 1)
        self.assertEqual(len(list(bucket.glob("*/SKILL.md"))), 1)
        self.assertTrue(staging.discard(self.state, result["revision"]))

        for index in range(1, drawer._MAX_SKILLS_PER_SUBCATEGORY):
            seed(index)
        result = drawer.create_skill_from_scripts(self.state, "verify-manifest", [source], **kwargs)
        self.assertTrue(result["blocked_by_capacity"])
        self.assertEqual(result["existing_in_bucket"], sorted(p.name for p in bucket.iterdir()))
        self.assertEqual(list(staging.pending(self.state)), [])

    def test_source_edit_during_compilation_does_not_stage(self):
        source = self.root / "manifest.md"
        source.write_text("Verify the first manifest.\n", encoding="utf-8")
        inspect = drawer._inspect_raw_script

        def changed(path, text):
            source.write_text("Verify the second manifest.\n", encoding="utf-8")
            return inspect(path, text)

        with patch.object(drawer, "_inspect_raw_script", side_effect=changed), self.assertRaisesRegex(ValueError, "stale"):
            drawer.create_skill_from_scripts(self.state, "manifest-verify", [source])
        self.assertEqual(list(staging.pending(self.state)), [])

    @unittest.skipUnless(importlib.util.find_spec("ig_graph"), "requires optional yt-cortex")
    def test_report_withdrawal_blocks_approval_and_removes_active_discovery(self):
        from ig_graph import select_finding

        step = "Verify the artifact checksum before accepting a release."
        report = select_finding({
            "id": "yt:Release0001", "url": "https://www.youtube.com/watch?v=Release0001",
            "kind": "youtube", "title": "Release checksums", "links": [], "admissions": {},
            "analysis": {"summary": "Release checksum verification.", "items": [], "knowledge": [], "gaps": [],
                         "insights": [{"title": "Verify release checksums", "instruction": step,
                                       "evidence": {"source": "transcript", "quote": step, "frame": None}}]},
        }, "t1", "Executable release check", for_skill=True)
        report_path = self.state / "posts" / report["id"] / "report.json"
        report_path.parent.mkdir(parents=True)
        report_path.write_text(json.dumps(report), encoding="utf-8")
        kwargs = dict(domain="devops", subcategory="automation", use_when="verifying release checksums")
        drawer._build_from_reports(self.state, "release-checksums", [report], **kwargs)
        result = drawer.create_skill_from_reports(self.state, "release-checksums", [report], force=True, **kwargs)
        self.assertFalse(result["created"])
        self.assertIn("skill-proposals", Path(result["reference"]).parts)
        [(ticket, rec)] = staging.pending(self.state)
        check_inputs(self.state, ticket, rec)
        self.assertEqual(drawer.find_skills(self.state, "release checksums")["total_matches"], 1)

        report_path.write_text(json.dumps({**report, "admissions": {}}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "stale"):
            check_inputs(self.state, ticket, rec)
        self.assertEqual(drawer.find_skills(self.state, "release checksums")["total_matches"], 0)
        self.assertEqual(drawer.list_drawers(self.state)["total_skills"], 0)
