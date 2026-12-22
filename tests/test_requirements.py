import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skill_drawer import requirements
from skill_drawer.drawer import _parse_frontmatter


class RequirementsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.project = self.home / "project"
        self.project.mkdir()
        from skill_drawer._platform import IS_WINDOWS
        env = {"PATH": str(self.home), "HOME": str(self.home)}
        if IS_WINDOWS:
            env.update({"USERPROFILE": str(self.home), "PATHEXT": ".EXE;.CMD;.BAT"})
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(requirements.Path, "cwd", return_value=self.project))
        self.run_probe = self.enterContext(patch.object(requirements.subprocess, "run", side_effect=AssertionError("unexpected execution")))

    def executable(self, name):
        from skill_drawer._platform import IS_WINDOWS
        path = self.home / (f"{name}.cmd" if IS_WINDOWS and "." not in name else name)
        path.touch()
        path.chmod(0o700)
        return path

    def test_present_absent_and_flat_frontmatter(self):
        self.executable("available-tool")
        (self.home / "local.conf").touch()
        (self.home / "folder.conf").mkdir()
        os.environ["DRAWER_SET"] = "sensitive-env-value"
        meta, _ = _parse_frontmatter("""---
requires-commands: [available-tool, absent-tool]
requires-runtimes: [available-tool]
requires-env:
  - DRAWER_SET
  - DRAWER_UNSET
requires-files: [~/local.conf, ~/folder.conf, ~/absent.conf]
---
""")
        rows = requirements.check(meta)
        self.assertEqual([(r["kind"], r["name"], r["status"]) for r in rows], [
            ("command", "available-tool", "ready"), ("command", "absent-tool", "missing"),
            ("runtime", "available-tool", "ready"),
            ("env", "DRAWER_SET", "ready"), ("env", "DRAWER_UNSET", "missing"),
            ("file", "~/local.conf", "ready"), ("file", "~/folder.conf", "missing"),
            ("file", "~/absent.conf", "missing"),
        ])
        self.assertNotIn("sensitive-env-value", repr(rows))
        self.assertEqual(requirements.check({"requires-env": "", "requires-files": []}), [])

    def test_malicious_metadata_is_invalid_and_not_echoed(self):
        with patch.object(requirements.shutil, "which", side_effect=AssertionError("unexpected lookup")):
            rows = requirements.check({
                "requires-commands": ["/bin/sh", "$(secret-command)", {"secret-key": "secret-value"}],
                "requires-runtimes": ["python>=3.12; secret-command", "python>=03"],
                "requires-env": "SECRET=secret-value",
                "requires-files": ["~/file\nsecret-value", "$HOME/secret-value"],
                "requires-mcp": ["https://example.test/secret-value"],
            })
        self.assertEqual(len(rows), 9)
        self.assertTrue(all(row["status"] == "invalid" and row["name"] == "" for row in rows))
        self.assertNotIn("secret", repr(rows))

    @unittest.skipUnless(sys.executable, "no interpreter path")
    def test_minimum_uses_current_python_but_never_path_shadow(self):
        from skill_drawer._platform import IS_WINDOWS
        py_link = self.home / ("python3.exe" if IS_WINDOWS else "python3")
        py_link.symlink_to(sys.executable)
        self.executable("node")
        self.executable("other-runtime")
        major, minor = sys.version_info[:2]
        rows = requirements.check({"requires-runtimes": [
            f"python3>={major}.{minor}", f"python3>={major}.{minor + 1}",
            "node>=1.0", "other-runtime>=1.0", "absent-runtime>=1.0",
        ]})
        self.assertEqual([r["status"] for r in rows], ["ready", "missing", "unverified", "unverified", "missing"])
        self.assertEqual(rows[1]["reason"], "version-mismatch")
        py_link.unlink()
        self.executable("python3")
        self.assertEqual(requirements.check({"requires-runtimes": ["python3>=1.0"]})[0]["status"], "unverified")
        self.run_probe.assert_not_called()

    def test_mcp_configured_disabled_absent_and_secret_protection(self):
        (self.home / ".claude.json").write_text(json.dumps({
            "mcpServers": {"active": {"url": "https://example.test/config-secret", "headers": {"Authorization": "header-secret"}}},
            "projects": {str(self.project): {"disabledMcpjsonServers": ["off-project"]}},
        }), encoding="utf-8")
        (self.project / ".mcp.json").write_text(json.dumps({"mcpServers": {"off-project": {"command": "never-run"}}}), encoding="utf-8")
        codex = self.home / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text(
            '[mcp_servers.active-codex]\ncommand = "never-run"\n'
            '[mcp_servers.off-codex]\nenabled = false\ncommand = "never-run"\n', encoding="utf-8",
        )
        rows = requirements.check({"requires-mcp": ["active", "active-codex", "off-project", "off-codex", "not-configured"]})
        self.assertEqual([(r["status"], r.get("reason")) for r in rows], [
            ("ready", None), ("ready", None), ("missing", "disabled"),
            ("missing", "disabled"), ("missing", None),
        ])
        self.assertNotIn("secret", repr(rows))
        self.assertNotIn("never-run", repr(rows))
        self.run_probe.assert_not_called()

    def test_unreadable_mcp_configuration_is_not_reported_missing(self):
        config = self.home / ".claude.json"
        for content in (b'{"malformed": "hidden-secret"', b" " * (requirements._MCP_LIMIT + 1)):
            config.write_bytes(content)
            row, = requirements.check({"requires-mcp": ["unknown"]})
            self.assertEqual(row["status"], "unverified")
            self.assertNotIn("hidden-secret", repr(row))
        if not hasattr(os, "mkfifo"):  # Windows has no named pipes on the filesystem
            return
        config.unlink()
        os.mkfifo(config)
        row, = requirements.check({"requires-mcp": ["unknown"]})
        self.assertEqual(row["status"], "unverified")
