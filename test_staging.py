import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_drawer.drawer import _build_from_scripts, discover_skills, drawer_root, load_skill_file
from skill_drawer.staging import discard, pending, publish_stage, stage


class StagingTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"

    def build(self, state, *, revision=1, force=False, subcategory="checks"):
        source = self.root / "check.py"
        source.write_text(
            f'"""Check migration output against the expected result."""\nprint({revision})\n',
            encoding="utf-8",
        )
        result = _build_from_scripts(
            state, "migration-check", [source],
            domain="operations", subcategory=subcategory, force=force,
        )
        return load_skill_file(Path(result["skill"]))

    def test_invisible_until_publication_and_independent_of_builder(self):
        rec = self.build(self.root / "build")
        staged = stage(self.state, rec, kind="script", inputs={"source": "fixture"})
        self.assertFalse(drawer_root(self.state).exists())
        ticket, snapshot = next(pending(self.state))
        original = (snapshot.path.parent / "scripts/check.py").read_bytes()
        (rec.path.parent / "scripts/check.py").write_bytes(b"not reviewed")
        self.assertEqual(staged["revision"], ticket["revision"])
        published = publish_stage(self.state, ticket)
        records, _ = discover_skills([drawer_root(self.state)])
        self.assertEqual([r.path for r in records], [Path(published["skill"])])
        self.assertEqual((records[0].path.parent / "scripts/check.py").read_bytes(), original)
        catalog = json.loads((drawer_root(self.state) / "catalog.json").read_text())
        self.assertEqual([item["slug"] for item in catalog["skills"]], ["migration-check"])
        self.assertEqual(list(pending(self.state)), [])
        evidence = self.state / "skill-sources" / ticket["revision"]
        self.assertEqual(json.loads((evidence / "ticket.json").read_text()), ticket)
        self.assertEqual((evidence / ticket["slug"] / "scripts/check.py").read_bytes(), original)
        with self.assertRaisesRegex(ValueError, "no pending proposal"):
            publish_stage(self.state, ticket)

    def test_retry_finishes_indexes_and_queue_without_reactivating_or_rearchiving(self):
        active = self.build(self.state)
        proposed = self.build(self.root / "build", revision=2)
        stage(self.state, proposed, kind="script", force=True)
        ticket, _ = next(pending(self.state))
        with patch("skill_drawer.staging.rebuild_indexes", side_effect=OSError("index failure")):
            with self.assertRaisesRegex(OSError, "index failure"):
                publish_stage(self.state, ticket)

        self.assertIn(b"print(2)", (active.path.parent / "scripts/check.py").read_bytes())
        self.assertEqual(next(pending(self.state))[0], ticket)
        with self.assertRaisesRegex(ValueError, "publication already started"):
            discard(self.state, ticket["revision"])
        inode = active.path.parent.stat().st_ino
        evidence = self.state / "skill-sources" / ticket["revision"]
        self.assertEqual(json.loads((evidence / "ticket.json").read_text()), ticket)
        rename = Path.rename

        def fail_queue_rename(path, destination):
            if destination == evidence / "completed":
                raise OSError("queue failure")
            return rename(path, destination)

        with patch.object(Path, "rename", fail_queue_rename):
            with self.assertRaisesRegex(OSError, "queue failure"):
                publish_stage(self.state, ticket)
        self.assertEqual(next(pending(self.state))[0], ticket)
        self.assertTrue(publish_stage(self.state, ticket)["published"])
        self.assertEqual(list(pending(self.state)), [])
        self.assertEqual(active.path.parent.stat().st_ino, inode)
        backup, = (drawer_root(self.state) / "archive").glob("replace-*/migration-check")
        self.assertIn(b"print(1)", (backup / "scripts/check.py").read_bytes())

    def test_tampering_with_supporting_file_blocks_approval(self):
        rec = self.build(self.root / "build")
        stage(self.state, rec, kind="script")
        ticket, snapshot = next(pending(self.state))
        source = snapshot.path.parent / "scripts/check.py"
        source.write_bytes(source.read_bytes() + b"\nprint('changed')\n")
        with self.assertRaisesRegex(ValueError, "bundle changed"):
            publish_stage(self.state, ticket)
        self.assertFalse((drawer_root(self.state) / "drawers").exists())
        self.assertTrue(discard(self.state, ticket["revision"]))

    def test_replacement_refuses_stale_bundle_even_when_guide_is_unchanged(self):
        active = self.build(self.state)
        proposed = self.build(self.root / "build", revision=2)
        stage(self.state, proposed, kind="script", force=True)
        ticket, _ = next(pending(self.state))
        source = active.path.parent / "scripts/check.py"
        source.write_bytes(b"print('concurrent change')\n")
        with self.assertRaisesRegex(ValueError, "target changed"):
            publish_stage(self.state, ticket)
        self.assertEqual(source.read_bytes(), b"print('concurrent change')\n")
        self.assertEqual(next(pending(self.state))[0], ticket)

    def test_replacement_archives_the_reviewed_base(self):
        active = self.build(self.state)
        proposed = self.build(self.root / "build", revision=2)
        stage(self.state, proposed, kind="script", force=True)
        ticket, _ = next(pending(self.state))
        publish_stage(self.state, ticket)
        archived, = (drawer_root(self.state) / "archive").glob("replace-*/migration-check")
        self.assertIn(b"print(1)", (archived / "scripts/check.py").read_bytes())
        self.assertIn(b"print(2)", (active.path.parent / "scripts/check.py").read_bytes())

    def test_source_and_staged_symlinks_are_rejected(self):
        rec = self.build(self.root / "build")
        link = rec.path.parent / "escape"
        link.symlink_to(rec.path)
        with self.assertRaisesRegex(ValueError, "not a regular bundle file"):
            stage(self.state, rec, kind="script")
        self.assertEqual(list(pending(self.state)), [])
        link.unlink()
        stage(self.state, rec, kind="script")
        ticket, snapshot = next(pending(self.state))
        (snapshot.path.parent / "escape").symlink_to(rec.path)
        with self.assertRaisesRegex(ValueError, "not a regular bundle file"):
            publish_stage(self.state, ticket)
        self.assertTrue(discard(self.state, ticket["revision"]))
        self.assertTrue(rec.path.is_file())

    def test_discard_invalidates_approval_even_for_identical_restage(self):
        rec = self.build(self.root / "build")
        stage(self.state, rec, kind="script")
        old, _ = next(pending(self.state))
        with self.assertRaises(FileExistsError):
            stage(self.state, rec, kind="script", force=True)
        self.assertTrue(discard(self.state, old["revision"]))
        self.assertEqual(list(pending(self.state)), [])
        stage(self.state, rec, kind="script")
        self.assertFalse(discard(self.state, old["revision"]))
        new, _ = next(pending(self.state))
        self.assertNotEqual(old["revision"], new["revision"])
        with self.assertRaisesRegex(ValueError, "approval does not match"):
            publish_stage(self.state, old)

    def test_rejects_slug_published_in_another_bucket_after_staging(self):
        rec = self.build(self.root / "build")
        stage(self.state, rec, kind="script")
        ticket, _ = next(pending(self.state))
        self.build(self.state, subcategory="elsewhere")
        with self.assertRaisesRegex(FileExistsError, "slug already exists"):
            publish_stage(self.state, ticket)
        self.assertEqual(next(pending(self.state))[0], ticket)
