"""Tests for the reference excerpts made available to a reviewer."""

import os
import tempfile
import unittest
from pathlib import Path

from skill_drawer.drawer import load_skill_file
from skill_drawer.excerpts import excerpts


class ExcerptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "guide"
        self.root.mkdir()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def record(self, body):
        return load_skill_file(self.write("SKILL.md", body))

    def test_only_explicit_local_markdown_paths(self):
        for path in ("references/nested/how.md", "references/unmentioned.md", "references/remote.md",
                     "references/absolute.md", "references/short.md", "references/code.py",
                     "references/traverse.md", "notes.md", "reference/old.md", "scripts/manual.md"):
            self.write(path, "Installed procedure." if "how.md" in path else "Not requested.")
        rec = self.record(
            "---\nname: example\ndescription: references/unmentioned.md\n---\n"
            "Read [the procedure](./references/nested/how.md#details) and `references/nested/how.md`.\n"
            "[Remote](https://example.test/references/remote.md) [Absolute](/references/absolute.md)\n"
            "`references/short.md.exe` `references/code.py` `references/nested/../traverse.md`\n"
            "`notes.md` `reference/old.md` `scripts/manual.md`\n"
        )
        self.assertEqual(excerpts(rec, {"procedure"}), [
            {"path": "references/nested/how.md", "text": "Installed procedure.", "truncated": False},
        ])

    def test_private_files_and_links_are_not_exposed(self):
        outside = self.write("secret/guide.md", "Private contents.")
        ledger = self.write("references/sources.md", "Private provenance.")
        self.write("references/nested/Synthesis.MD", "Private decisions.")
        self.write("references/projects.md", "Private projects.")
        (self.root / "references/link.md").symlink_to(outside)
        (self.root / "references/dir").symlink_to(outside.parent, target_is_directory=True)
        os.link(ledger, self.root / "references/alias.md")
        if hasattr(os, "mkfifo"):  # Windows has no named pipes on the filesystem
            os.mkfifo(self.root / "references/pipe.md")
        rec = self.record(
            "`references/sources.md` `references/nested/Synthesis.MD` `references/projects.md` "
            "`references/link.md` `references/dir/guide.md` `references/alias.md` `references/pipe.md`"
        )
        self.assertEqual(excerpts(rec, {"private"}), [])

    def test_reference_directory_symlink_is_not_followed(self):
        outside = self.write("secret/guide.md", "Private contents.")
        (self.root / "references").symlink_to(outside.parent, target_is_directory=True)
        self.assertEqual(excerpts(self.record("`references/guide.md`"), {"private"}), [])

    def test_ranks_late_passage_and_breaks_ties_by_path(self):
        self.write("references/z.md", "Typography spacing.")
        self.write("references/a.md", "Spacing.")
        self.write("references/b.md", "Spacing.")
        self.write("references/late.md", "Generic introduction. " * 400 + "\n\n"
                   "## Baseline\n\nTypography spacing baseline: align the grid.")
        result = excerpts(self.record("references/b.md references/z.md references/a.md references/late.md"),
                          {"typography", "spacing", "baseline"})
        self.assertEqual([entry["path"] for entry in result], ["references/late.md", "references/z.md"])
        self.assertIn("align the grid", result[0]["text"])
        self.assertTrue(result[0]["truncated"])
        self.assertEqual(excerpts(self.record("references/b.md references/a.md"), {"spacing"}), [
            {"path": "references/a.md", "text": "Spacing.", "truncated": False},
            {"path": "references/b.md", "text": "Spacing.", "truncated": False},
        ])

    def test_byte_budget_and_scan_cutoff(self):
        self.write("references/a.md", "a界" * 17000 + "\n\nOutlier phrase.")
        self.write("references/b.md", "Outlier.\n\n" + "é🌳" * 800)
        self.write("references/c.md", "No match.")
        result = excerpts(self.record("references/a.md references/b.md references/c.md"), {"outlier", "phrase"})
        self.assertEqual([entry["path"] for entry in result], ["references/b.md", "references/a.md"])
        self.assertTrue(all(entry["truncated"] for entry in result))
        self.assertLessEqual(sum(len(entry["text"].encode("utf-8")) for entry in result), 2400)
        self.assertNotIn("Outlier phrase", result[1]["text"])
