# -*- coding: utf-8 -*-
"""Packaging tests (v8.1): frozen data dir + version.

Run: python3 tests/test_packaging.py
No GUI, no network, no real devices. Each case uses its own temp
dirs and restores every patched global afterwards.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from winftpx import __version__  # noqa: E402
from winftpx import __main__ as entry  # noqa: E402


class TestVersion(unittest.TestCase):
    def test_version_is_packaging_release(self):
        self.assertEqual(__version__, "8.1.0")


class TestFrozenDataDir(unittest.TestCase):
    def setUp(self):
        self._old_frozen = getattr(sys, "frozen", None)
        self._had_frozen = hasattr(sys, "frozen")
        self._old_xdg = os.environ.get("XDG_DATA_HOME")
        self._old_appdata = os.environ.get("APPDATA")
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self):
        if self._had_frozen:
            sys.frozen = self._old_frozen
        elif hasattr(sys, "frozen"):
            delattr(sys, "frozen")
        if self._old_xdg is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self._old_xdg
        if self._old_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self._old_appdata
        self.tmp.cleanup()

    def test_not_frozen_uses_project_dir(self):
        if hasattr(sys, "frozen"):
            delattr(sys, "frozen")
        self.assertEqual(entry._data_dir(),
                         Path(entry.__file__).resolve().parent.parent)

    def test_frozen_linux_uses_xdg_data_home(self):
        sys.frozen = True
        os.environ["XDG_DATA_HOME"] = str(self.tmp_path / "xdg")
        self.assertEqual(entry._data_dir(), self.tmp_path / "xdg" / "winftpx")

    def test_frozen_migrates_devices_json_from_exe_dir(self):
        sys.frozen = True
        os.environ["XDG_DATA_HOME"] = str(self.tmp_path / "xdg")
        exe_dir = self.tmp_path / "exe"
        exe_dir.mkdir()
        (exe_dir / "devices.json").write_text('{"devices": []}',
                                              encoding="utf-8")
        real_exe = sys.executable
        old_executable = sys.executable
        try:
            sys.executable = str(exe_dir / "winftpx")
            data = entry._data_dir()
        finally:
            sys.executable = old_executable
        self.assertEqual((data / "devices.json").read_text(encoding="utf-8"),
                         '{"devices": []}')

    def test_is_frozen_signals(self):
        # Nuitka injects __compiled__; PyInstaller sets sys.frozen.
        sys.frozen = True
        self.assertTrue(entry._is_frozen())
        delattr(sys, "frozen")
        self.assertFalse(entry._is_frozen())


if __name__ == "__main__":
    unittest.main(verbosity=2)
