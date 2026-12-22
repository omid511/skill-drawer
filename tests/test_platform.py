"""Cross-platform helper and OS-scheduler tests."""

from __future__ import annotations

import os
from pathlib import Path
import plistlib
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from skill_drawer import _platform, maintain, review_schedule


class PlatformHelperTests(unittest.TestCase):
    def test_file_lock_blocks_concurrent_nonblocking_holder(self) -> None:
        with TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / ".lock"
            with _platform.file_lock(lock_path, nonblocking=True):
                with self.assertRaises(BlockingIOError):
                    with _platform.file_lock(lock_path, nonblocking=True):
                        pass

    def test_assert_no_symlink_ancestors_rejects_symlinks(self) -> None:
        with TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            link_dir = Path(tmp) / "link"
            try:
                link_dir.symlink_to(real_dir, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable in this environment")
            with self.assertRaises(OSError):
                _platform.assert_no_symlink_ancestors(link_dir / "file.md")
            self.assertTrue(_platform.is_linked(link_dir / "file.md"))
            self.assertFalse(_platform.is_linked(real_dir / "file.md"))

    def test_trusted_root_system_link_allowed_while_deeper_links_rejected(self) -> None:
        with TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            link_dir = Path(tmp) / "link"
            try:
                link_dir.symlink_to(real_dir, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable in this environment")
            # Deep user-created symlinks are never trusted system links.
            self.assertFalse(_platform.is_trusted_system_link(link_dir))
            # Simulated root-level link (like macOS /var -> /private/var) is expanded safely.
            orig = _platform.is_trusted_system_link
            canon_link = _platform.system_canonical(link_dir.parent) / link_dir.name
            with patch.object(_platform, "is_trusted_system_link",
                              side_effect=lambda p, info=None: Path(p) in {link_dir, canon_link} or orig(p, info)):
                self.assertFalse(_platform.is_linked(link_dir / "sub"))
                self.assertEqual(_platform.system_canonical(link_dir / "sub"), real_dir.resolve() / "sub")

    def test_windows_env_path_fallbacks_honor_xdg_first(self) -> None:
        with TemporaryDirectory() as tmp:
            xdg = str(Path(tmp) / "xdg")
            appdata = str(Path(tmp) / "appdata")
            local = str(Path(tmp) / "local")
            with patch.object(_platform, "IS_WINDOWS", True):
                with patch.dict(os.environ, {"APPDATA": appdata, "LOCALAPPDATA": local}, clear=False):
                    env_clean = {k: v for k, v in os.environ.items() if not k.startswith("XDG_")}
                    env_clean.update({"APPDATA": appdata, "LOCALAPPDATA": local})
                    with patch.dict(os.environ, env_clean, clear=True):
                        self.assertEqual(_platform.config_home(), Path(appdata))
                        self.assertEqual(_platform.state_home(), Path(local))
                        self.assertEqual(_platform.data_home(), Path(local))
                    with patch.dict(os.environ, {**env_clean, "XDG_CONFIG_HOME": xdg}, clear=True):
                        self.assertEqual(_platform.config_home(), Path(xdg))

    def test_schedule_previews_macos_launchd_and_windows_schtasks(self) -> None:
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            with patch.object(maintain, "IS_MACOS", True), patch.object(maintain, "IS_WINDOWS", False):
                res = maintain.configure_schedule(state, install=False)
                self.assertEqual(res["backend"], "launchd")
                parsed = plistlib.loads(res["plist_xml"].encode("utf-8"))
                self.assertEqual(parsed["Label"], "com.skill-drawer.maintain")
                self.assertIn("maintain", parsed["ProgramArguments"])

            with patch.object(maintain, "IS_MACOS", False), patch.object(maintain, "IS_WINDOWS", True):
                res = maintain.configure_schedule(state, install=False)
                self.assertEqual(res["backend"], "schtasks")
                self.assertIn("schtasks", res["schtasks_command"])

            with patch.object(review_schedule, "IS_MACOS", True), patch.object(review_schedule, "IS_WINDOWS", False), \
                 patch.object(review_schedule.shutil, "which", return_value="/usr/local/bin/skill-drawer"):
                res = review_schedule.schedule(state, "Sun *-*-* 03:30:00", install=False, remove=False)
                self.assertEqual(res["backend"], "launchd")
                self.assertIn("com.skill-drawer.review.plist", res["units"])

    def test_minimal_linux_container_without_systemctl_gives_clear_error(self) -> None:
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            with patch.object(maintain, "IS_MACOS", False), patch.object(maintain, "IS_WINDOWS", False), \
                 patch.object(maintain, "IS_LINUX", True), \
                 patch.object(maintain.shutil, "which", side_effect=lambda name: None if name == "systemctl" else "/usr/bin/skill-drawer"):
                with self.assertRaisesRegex(RuntimeError, "systemctl not available"):
                    maintain.configure_schedule(state, install=True)


if __name__ == "__main__":
    unittest.main()
