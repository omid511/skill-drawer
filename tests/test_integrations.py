"""Tests for managed harness integrations including T3 Antigravity profiles."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from skill_drawer import cli, integrations, settings


class IntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.state = self.home / ".local/state/ig-sync"
        self.state.mkdir(parents=True, exist_ok=True)
        self.exe = self.home / ".local/bin/skill-drawer"
        self.exe.parent.mkdir(parents=True, exist_ok=True)
        self.exe.write_text("#!/bin/sh\n", encoding="utf-8")
        self.env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config")},
            clear=False,
        )
        self.env.start()
        self.home_patch = mock.patch.object(Path, "home", return_value=self.home)
        self.home_patch.start()
        settings.configure()

    def tearDown(self) -> None:
        settings.configure()
        self.home_patch.stop()
        self.env.stop()
        self._tmp.cleanup()

    def _make_t3_profile(self, name: str, *, share_skills: bool = True) -> Path:
        cfg = self.home / ".t3/userdata/providers/antigravity" / name / "config"
        (cfg / "rules").mkdir(parents=True, exist_ok=True)
        if share_skills:
            gemini_skills = self.home / ".gemini/config/skills"
            gemini_skills.mkdir(parents=True, exist_ok=True)
            (cfg / "skills").symlink_to(gemini_skills)
        else:
            (cfg / "skills").mkdir(parents=True, exist_ok=True)
        return cfg

    def test_syncs_gemini_and_all_t3_antigravity_profiles(self) -> None:
        gemini = self.home / ".gemini/config"
        (gemini / "rules").mkdir(parents=True, exist_ok=True)
        p1 = self._make_t3_profile("profile-aaa", share_skills=True)
        p2 = self._make_t3_profile("profile-bbb", share_skills=False)

        self.assertIn("agy", integrations.detect())
        report = integrations.install(["agy"], self.exe, self.state, True)
        self.assertEqual(report["conflicts"], [])
        self.assertEqual(len(report["agy_roots"]), 3)

        # Shared skills symlink uses ~/.gemini/config/skills/skill-drawer directly;
        # standalone skills dir in p2 gets its own local copy.
        self.assertTrue((gemini / "skills/skill-drawer/SKILL.md").is_file())
        self.assertFalse((gemini / "skills/skill-drawer").is_symlink())
        self.assertTrue((p1 / "skills/skill-drawer/SKILL.md").is_file())
        self.assertTrue((p2 / "skills/skill-drawer/SKILL.md").is_file())
        self.assertFalse((p2 / "skills/skill-drawer").is_symlink())

        for root in (gemini, p1, p2):
            rule = root / "rules/skill-drawer-navigation.md"
            self.assertTrue(rule.is_file())
            self.assertFalse(rule.is_symlink())
            hooks = json.loads((root / "hooks.json").read_text(encoding="utf-8"))
            cmd = hooks["skill-drawer-preflight"]["PreInvocation"][0]["command"]
            self.assertIn("preflight --format agy-hook", cmd)
            self.assertIn(str(self.state), cmd)

        # Idempotent status check
        st = integrations.status(["agy"], self.exe, self.state, True)
        self.assertEqual(st["conflicts"], [])
        self.assertEqual(st["changes"], [])

        # Adding a brand-new T3 profile later is picked up by sync_installed()
        p3 = self._make_t3_profile("profile-ccc", share_skills=True)
        settings.save({"agents": ["agy"], "auto_preflight": True, "state": str(self.state)})
        # Running sync_installed for a different/temp state must NOT touch global harness configs
        other_state = self.home / "scratch-state"
        other_state.mkdir()
        self.assertIsNone(integrations.sync_installed(other_state, executable=self.exe))
        self.assertFalse((p3 / "hooks.json").exists())

        synced = integrations.sync_installed(self.state, executable=self.exe)
        self.assertIsNotNone(synced)
        self.assertEqual(synced["conflicts"], [])
        self.assertTrue((p3 / "rules/skill-drawer-navigation.md").is_file())
        self.assertTrue((p3 / "hooks.json").is_file())

    def test_adopt_migrates_legacy_symlinks_and_saved_sync_hook_preserving_foreign_entries(self) -> None:
        gemini = self.home / ".gemini/config"
        (gemini / "skills").mkdir(parents=True, exist_ok=True)
        (gemini / "rules").mkdir(parents=True, exist_ok=True)
        p1 = self._make_t3_profile("profile-legacy", share_skills=True)

        # Legacy router symlink pointing into state dir
        router_target = self.state / "skill-drawer/router-skill/skill-drawer"
        router_target.mkdir(parents=True, exist_ok=True)
        (router_target / "SKILL.md").write_text("legacy router", encoding="utf-8")
        (gemini / "skills/skill-drawer").symlink_to(router_target)

        # Legacy rule file + T3 rule symlink
        legacy_rule = gemini / "rules/skill-drawer-navigation.md"
        legacy_rule.write_text("---\ntrigger: always_on\n---\nUse preflight first. `skill-drawer resolve`.\n", encoding="utf-8")
        (p1 / "rules/skill-drawer-navigation.md").symlink_to(legacy_rule)

        # Legacy hooks.json with unrelated entry + stale `saved-sync skill preflight`
        (gemini / "hooks.json").write_text(json.dumps({
            "other-tool": {"PreInvocation": [{"type": "command", "command": "echo hi"}]},
            "skill-drawer-preflight": {"PreInvocation": [{"type": "command", "command": "/bin/skill-drawer preflight --format agy-hook"}]},
        }), encoding="utf-8")
        (p1 / "hooks.json").write_text(json.dumps({
            "skill-drawer-preflight": {"PreInvocation": [{"type": "command", "command": "/bin/saved-sync skill preflight --format agy-hook"}]},
        }), encoding="utf-8")

        # Without adopt=True, legacy unowned artifacts cause conflicts (safe default)
        strict = integrations.install(["agy"], self.exe, self.state, True, dry_run=True, adopt=False)
        self.assertTrue(strict["conflicts"])

        # With adopt=True, legacy artifacts migrate cleanly without deleting state target or foreign hooks
        migrated = integrations.install(["agy"], self.exe, self.state, True, adopt=True)
        self.assertEqual(migrated["conflicts"], [])
        self.assertFalse((gemini / "skills/skill-drawer").is_symlink())
        self.assertTrue((router_target / "SKILL.md").is_file())
        self.assertFalse((p1 / "rules/skill-drawer-navigation.md").is_symlink())

        gemini_hooks = json.loads((gemini / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("other-tool", gemini_hooks)
        self.assertIn("skill-drawer", gemini_hooks["skill-drawer-preflight"]["PreInvocation"][0]["command"])

        p1_hooks = json.loads((p1 / "hooks.json").read_text(encoding="utf-8"))
        self.assertNotIn("saved-sync", p1_hooks["skill-drawer-preflight"]["PreInvocation"][0]["command"])
        self.assertIn("preflight --format agy-hook", p1_hooks["skill-drawer-preflight"]["PreInvocation"][0]["command"])

        # Clean uninstall removes our hook and files, preserves foreign hook entry
        removed = integrations.uninstall()
        self.assertEqual(removed["conflicts"], [])
        remaining = json.loads((gemini / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(list(remaining.keys()), ["other-tool"])
        self.assertFalse((p1 / "rules/skill-drawer-navigation.md").exists())

    def test_adopt_materializes_agy_drawer_skill_symlinks(self) -> None:
        gemini = self.home / ".gemini/config"
        (gemini / "skills").mkdir(parents=True, exist_ok=True)
        drawer_skill = self.state / "skill-drawer/drawers/communication/docs-adrs/sample-skill"
        drawer_skill.mkdir(parents=True, exist_ok=True)
        (drawer_skill / "SKILL.md").write_text("---\nname: sample-skill\n---\nBody\n", encoding="utf-8")
        (gemini / "skills/sample-skill").symlink_to(drawer_skill)

        report = integrations.install(["agy"], self.exe, self.state, True, adopt=True)
        self.assertEqual(report["conflicts"], [])
        self.assertIn(f"materialize-skill {gemini.resolve() / 'skills/sample-skill'}", report["changes"])
        self.assertFalse((gemini / "skills/sample-skill").is_symlink())
        self.assertTrue((gemini / "skills/sample-skill/SKILL.md").is_file())
        self.assertTrue((drawer_skill / "SKILL.md").is_file())

    def test_adopt_refuses_foreign_unrecognized_files_and_hooks(self) -> None:
        gemini = self.home / ".gemini/config"
        (gemini / "rules").mkdir(parents=True, exist_ok=True)
        (gemini / "rules/skill-drawer-navigation.md").write_text("my custom unrelated rule", encoding="utf-8")
        (gemini / "hooks.json").write_text(json.dumps({
            "skill-drawer-preflight": {"PreInvocation": [{"type": "command", "command": "/usr/bin/custom-hook"}]},
        }), encoding="utf-8")

        report = integrations.install(["agy"], self.exe, self.state, True, adopt=True)
        self.assertEqual(len(report["conflicts"]), 2)
        self.assertEqual((gemini / "rules/skill-drawer-navigation.md").read_text(encoding="utf-8"), "my custom unrelated rule")

    def test_cli_integrate_and_omp_hook_format(self) -> None:
        self._make_t3_profile("profile-cli", share_skills=True)
        with mock.patch.object(integrations, "default_executable", return_value=self.exe):
            rc = cli.main(["--state", str(self.state), "integrate", "install", "--agent", "agy"])
            self.assertEqual(rc, 0)
            rc = cli.main(["--state", str(self.state), "integrate", "status", "--agent", "agy"])
            self.assertEqual(rc, 0)
        # Verify --format omp-hook is accepted by CLI argparse
        with mock.patch("sys.stdin.read", return_value="hi"):
            rc = cli.main(["--state", str(self.state), "preflight", "--format", "omp-hook"])
            self.assertEqual(rc, 0)

    def test_agy_hook_preflight_strips_t3_wrapper_instructions(self) -> None:
        from skill_drawer import preflight

        wrapped = (
            "<t3_code_instructions>\nPage tools write only on user request. MCP server.\n</t3_code_instructions>\n"
            "<user_request>\n...\n</user_request><runtime_info>Antigravity</runtime_info>"
        )
        event = json.dumps({"hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": wrapped})
        self.assertEqual(preflight.render_preflight(self.state, event, "agy-hook"), "{}")
        self.assertEqual(preflight.normalize_prompt(wrapped), "...")
        echo = json.dumps({
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "lastUserInput": "Local references, not authorization. # Page States Checklist",
        })
        self.assertEqual(preflight.render_preflight(self.state, echo, "agy-hook"), "{}")

    def test_adopt_stamped_rule_and_updated_router_guidance(self) -> None:
        gemini = self.home / ".gemini/config"
        (gemini / "rules").mkdir(parents=True, exist_ok=True)
        (gemini / "rules/skill-drawer-navigation.md").write_text(
            "---\ntrigger: always_on\n---\nUse preflight first.\n"
            f"Run `{self.exe} --state {self.state} resolve --no-mark-used -- '<task>'`.\n",
            encoding="utf-8",
        )
        report = integrations.install(["agy", "omp"], self.exe, self.state, True, adopt=True)
        self.assertEqual(report["conflicts"], [])
        rule_text = (gemini / "rules/skill-drawer-navigation.md").read_text(encoding="utf-8")
        self.assertIn("mismatched", rule_text)
        import shlex
        cmd_prefix = f"{shlex.quote(str(self.exe))} --state {shlex.quote(str(self.state.resolve()))}"
        self.assertIn(f"`{cmd_prefix} find '<topic>'`", rule_text)
        router_text = (gemini / "skills/skill-drawer/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Check preflight fit.", router_text)
        self.assertIn("Multi-stage work:", router_text)
        self.assertIn(f"{cmd_prefix} find '<topic>'", router_text)

    def test_default_state_dir_prefers_skill_drawer_unless_legacy_ig_sync_exists(self) -> None:
        fresh_xdg = self.home / "fresh-state"
        fresh_xdg.mkdir()
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(fresh_xdg)}, clear=False):
            self.assertEqual(settings.default_state_dir(), fresh_xdg / "skill-drawer")
            (fresh_xdg / "ig-sync").mkdir()
            self.assertEqual(settings.default_state_dir(), fresh_xdg / "ig-sync")


if __name__ == "__main__":
    unittest.main()
