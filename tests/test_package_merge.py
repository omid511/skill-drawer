import unittest

from skill_drawer.package_merge import merge_text, replace_section, section


class MergeTextTests(unittest.TestCase):
    def test_adjacent_edits_preserve_exact_line_endings(self):
        base = "one\r\ntwo\r\nthree"
        self.assertEqual(
            merge_text(base, "ONE\r\ntwo\r\nthree", "one\r\nTWO\r\nthree"),
            "ONE\r\nTWO\r\nthree",
        )

    def test_insert_at_delete_boundary_and_disjoint_insert(self):
        base = "a\nb\nc\n"
        local = "a\nc\n"
        upstream = "a\nbefore\nb\nc\nafter\n"
        self.assertEqual(merge_text(base, local, upstream), "a\nbefore\nc\nafter\n")
        self.assertEqual(merge_text(base, upstream, local), "a\nbefore\nc\nafter\n")

    def test_shared_edit_is_applied_once(self):
        base = "a\nb\nc\n"
        self.assertEqual(
            merge_text(base, "a\nadded\nb\nC\n", "a\nadded\nb\nc\n"),
            "a\nadded\nb\nC\n",
        )

    def test_conflicts(self):
        for base, local, upstream in (
            ("a\nb\n", "a\nlocal\n", "a\nupstream\n"),
            ("a\nb\n", "a\nlocal\nb\n", "a\nupstream\nb\n"),
            ("a\nb\nc\nd\n", "a\nd\n", "a\nb\ninsert\nc\nd\n"),
            ("a\n", "a", "a\nb\n"),
        ):
            with self.subTest(local=local, upstream=upstream), self.assertRaises(ValueError):
                merge_text(base, local, upstream)


class SectionTests(unittest.TestCase):
    def test_nested_and_fenced_headings_with_literal_target(self):
        text = (
            "# Guide\n\n## Find `x` ###\n\nfirst\n"
            "```md\n## Find `x`\n## Not a boundary\n```\n"
            "~~~\n## Find `x`\n~~~\n"
            "### Nested\nstill inside\n\n## Later\nuntouched"
        )
        self.assertEqual(
            section(text, "Find `x`"),
            "first\n```md\n## Find `x`\n## Not a boundary\n```\n"
            "~~~\n## Find `x`\n~~~\n### Nested\nstill inside\n",
        )
        self.assertEqual(
            replace_section(text, "Find `x`", "updated"),
            "# Guide\n\n## Find `x` ###\n\nupdated\n\n## Later\nuntouched",
        )

    def test_frontmatter_is_unchanged(self):
        metadata = "---\r\n# Target\r\nname: original\r\n---\r\n"
        body = "\r\n## Target\r\nold\r\n"
        self.assertEqual(section(metadata + body, None), body)
        self.assertEqual(replace_section(metadata + body, None, "new"), metadata + "new")
        self.assertEqual(
            replace_section(metadata + body, "Target", "new"),
            metadata + "\r\n## Target\r\nnew",
        )
        self.assertEqual(replace_section("---\nname: x\n---", None, "new"), "---\nname: x\n---\nnew")

    def test_section_joins(self):
        self.assertEqual(replace_section("# Target", "Target", "new"), "# Target\nnew")
        self.assertEqual(
            replace_section("## Target\r\n\r\n# Later", "Target", "new"),
            "## Target\r\nnew\r\n\r\n# Later",
        )
        self.assertEqual(
            replace_section("## Target\n\nold\n\n# Later", "Target", ""),
            "## Target\n\n\n# Later",
        )

    def test_missing_ambiguous_and_malformed(self):
        for text, heading in (
            ("# Targeted\n", "Target"),
            ("# Target\n## Target ###\n", "Target"),
            ("---\nname: incomplete\n# Target\n", None),
            ("# Target\n```md\n## Later\n", "Target"),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                replace_section(text, heading, "new")
