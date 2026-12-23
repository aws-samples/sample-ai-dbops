"""Pinned host MySQL client installation without a network or real pip invocation."""
import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


HOST = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("install_mysql_client_tested", HOST / "install-mysql-client.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallMysqlClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = Path(temporary.name) / "app"
        (self.app / "scripts").mkdir(parents=True)
        (self.app / installer.SOURCE).write_bytes(b"#!/usr/bin/env python3\nprint('fixture')\n")
        (self.app / installer.REQUIREMENTS).write_bytes(installer.PIN)
        self.target = Path(temporary.name) / "bin" / "dbops-mysql"
        self.target.parent.mkdir()

    def test_pin_matches_the_shipped_single_package_requirement(self):
        root = HOST.parents[1]
        self.assertEqual((root / installer.REQUIREMENTS).read_bytes(), installer.PIN)
        self.assertEqual((root / "installer" / installer.REQUIREMENTS).read_bytes(), installer.PIN)

    def test_absent_client_installs_from_hash_pinned_release(self):
        calls = []
        with patch.object(installer, "installed_version", side_effect=[None, b"1.2.3"]), \
                patch.object(installer.subprocess, "run", side_effect=lambda *a, **kw: calls.append((a, kw))):
            self.assertEqual(installer.install(self.app, "/opt/dbops-runtime/bin/python", self.target), "installed")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o755)
        self.assertEqual(self.target.read_bytes(), b"#!/opt/dbops-runtime/bin/python\nprint('fixture')\n")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][0][1:4], ["-m", "pip", "install"])
        for required in ("--only-binary=:all:", "--require-hashes", "--no-deps", "-r"):
            self.assertIn(required, calls[0][0][0])
        self.assertEqual(calls[0][0][0].count("--no-deps"), 1)
        self.assertEqual(calls[0][1]["stdout"], subprocess.PIPE)
        self.assertEqual(calls[0][1]["stderr"], subprocess.PIPE)

    def test_matching_version_and_bytes_skips_pip_and_replacement(self):
        with patch.object(installer, "installed_version", return_value=b"1.2.3"), \
                patch.object(installer.subprocess, "run", side_effect=AssertionError("no pip")):
            self.assertEqual(installer.install(self.app, sys.executable, self.target), "installed")
            original = self.target.stat().st_mtime_ns
            with patch.object(installer.stat, "S_IMODE", return_value=0o755):
                self.assertEqual(installer.install(self.app, sys.executable, self.target), "unchanged")
        self.assertEqual(self.target.stat().st_mtime_ns, original)

    def test_bad_pin_and_pip_failure_leave_existing_client_untouched(self):
        self.target.write_bytes(b"old client")
        (self.app / installer.REQUIREMENTS).write_text("PyMySQL==0.0.0\n")
        with self.assertRaises(installer.InstallError):
            installer.install(self.app, sys.executable, self.target)
        (self.app / installer.REQUIREMENTS).write_bytes(installer.PIN)
        with patch.object(installer, "installed_version", return_value=None), \
                patch.object(installer.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["pip"])):
            with self.assertRaises(installer.InstallError):
                installer.install(self.app, sys.executable, self.target)
        self.assertEqual(self.target.read_bytes(), b"old client")

    def test_atomic_replace_failure_preserves_old_binary_and_cleans_temporary(self):
        self.target.write_bytes(b"old executable")
        self.target.chmod(0o700)
        with patch.object(installer, "installed_version", return_value=b"1.2.3"), \
                patch.object(installer.os, "replace", side_effect=OSError("fixture rename failed")):
            with self.assertRaises(OSError):
                installer.install(self.app, sys.executable, self.target)
        self.assertEqual(self.target.read_bytes(), b"old executable")
        self.assertEqual(sorted(path.name for path in self.target.parent.iterdir()), ["dbops-mysql"])

    def test_cli_error_is_constant_and_never_echoes_pip_output(self):
        with patch.object(installer, "installed_version", return_value=None), \
                patch.object(installer.subprocess, "run", side_effect=subprocess.CalledProcessError(
                    1, ["pip"], output=b"proxy user secret", stderr=b"proxy user secret")), \
                patch.object(installer.sys, "argv", ["install-mysql-client.py", "--app", str(self.app),
                                                      "--target", str(self.target)]), \
                patch.object(installer.sys, "stderr") as stderr:
            self.assertEqual(installer.main(), 1)
        self.assertNotIn("secret", str(stderr.write.call_args_list))
        self.assertIn("Host MySQL client installation failed", "".join(call.args[0] for call in stderr.write.call_args_list))

    def test_target_symlink_is_refused_even_after_version_check(self):
        other = self.target.parent / "other"
        other.write_bytes(b"outside")
        if os.name == "nt":
            with patch.object(installer.Path, "is_symlink", side_effect=lambda: True):
                with self.assertRaises(installer.InstallError):
                    installer.install(self.app, sys.executable, self.target)
        else:
            self.target.symlink_to(other)
            with patch.object(installer, "installed_version", return_value=b"1.2.3"):
                with self.assertRaises(installer.InstallError):
                    installer.install(self.app, sys.executable, self.target)
        self.assertEqual(other.read_bytes(), b"outside")

    def test_changed_bytes_or_permissions_are_repaired(self):
        with patch.object(installer, "installed_version", return_value=b"1.2.3"):
            installer.install(self.app, sys.executable, self.target)
            self.target.write_bytes(b"outdated")
            self.assertEqual(installer.install(self.app, sys.executable, self.target), "installed")
            self.assertIn(b"print('fixture')", self.target.read_bytes())
            self.target.chmod(0o600)
            self.assertEqual(installer.install(self.app, sys.executable, self.target), "installed")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o755)


if __name__ == "__main__":
    unittest.main()
