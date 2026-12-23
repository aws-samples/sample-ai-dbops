"""Optional real-SQL checks for the cleanup helper's PostgreSQL path.

Runs only when DBOPS_PGREAL_BIN points at a folder with initdb, pg_ctl and psql.
The server is a throwaway one on 127.0.0.1; no AWS call and no shared database.
"""
import functools
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import unittest


def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


TOOL = Path(__file__).resolve().parent / "tools" / "pgreal.sh"
def _test_bash():
    """bash named by DBOPS_TEST_BASH, else the one on PATH (None skips these tests)."""
    return os.environ.get("DBOPS_TEST_BASH") or shutil.which("bash")


BASH = _test_bash()
PG_BIN = os.environ.get("DBOPS_PGREAL_BIN", "")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(PG_BIN and BASH, "set DBOPS_PGREAL_BIN to run the real PostgreSQL checks")
class RealPostgresCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pgreal-")
        cls.env = dict(os.environ, PG_BIN=PG_BIN, PGREAL_DIR=cls.tmp, PGREAL_PORT=str(_free_port()))
        # The server inherits handles from pg_ctl, so never give it a pipe to hold open.
        with open(os.path.join(cls.tmp, "start.out"), "wb") as out:
            tool_argv = [BASH, str(TOOL), "start"]
            rc = _run(tool_argv, env=cls.env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, timeout=180).returncode
        if rc != 0:
            raise RuntimeError("temporary PostgreSQL did not start: " + Path(cls.tmp, "start.out").read_text(errors="replace"))

    @classmethod
    def tearDownClass(cls):
        with open(os.path.join(cls.tmp, "stop.out"), "wb") as out:
            tool_argv = [BASH, str(TOOL), "stop"]
            _run(tool_argv, env=cls.env, stdin=subprocess.DEVNULL,
                           stdout=out, stderr=subprocess.STDOUT, timeout=120)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_tool(self, *args):
        out_path = os.path.join(self.tmp, "run.out")
        with open(out_path, "wb") as out:
            tool_argv = [BASH, str(TOOL), *args]
            _run(tool_argv, env=self.env, stdin=subprocess.DEVNULL,
                           stdout=out, stderr=subprocess.STDOUT, timeout=300)
        return Path(out_path).read_text(encoding="utf-8", errors="replace")

    def scenario(self, name):
        """Return (list rc, delete rc, states, text) and check what must hold in every scenario."""
        text = self.run_tool("scenario", name)
        rcs = [int(x) for x in re.findall(r"^rc=(\d+)$", text, re.M)]
        states = dict(re.findall(r"^(before|after list|after delete): (.*)$", text, re.M))
        self.assertEqual(len(rcs), 2, text)
        hits = re.findall(r"^secret_hits .*:(\d+)$", text, re.M)
        self.assertEqual(hits, ["0"] * 4, text)
        for label in ("before", "after list", "after delete"):
            self.assertIn("keep_me=1 dbadmin=1", states.get(label, ""), text)
        self.assertEqual(states["before"], states["after list"], text)
        return rcs[0], rcs[1], states, text

    def assert_cleaned(self, name):
        list_rc, delete_rc, states, text = self.scenario(name)
        self.assertEqual((list_rc, delete_rc), (0, 0), text)
        self.assertTrue(states["after delete"].startswith("roles=- schema=0"), text)

    def assert_blocked(self, name, message=None):
        list_rc, delete_rc, states, text = self.scenario(name)
        self.assertEqual((list_rc, delete_rc), (1, 1), text)
        self.assertEqual(states["before"], states["after delete"], text)
        if message:
            self.assertIn(message, text)

    def test_happy_path_then_rerun(self):
        self.assert_cleaned("happy")
        rerun = self.run_tool("rerun")
        self.assertRegex(rerun, r"(?m)^rc=0$")
        self.assertIn("after rerun: roles=- schema=0", rerun)

    def test_default_privileges_inside_workshop_schema_do_not_block(self):
        self.assert_cleaned("exporter")

    def test_global_default_privileges_still_block(self):
        self.assert_blocked("exporter_global", "실습 스키마 밖")

    def test_unexpected_object_blocks(self):
        self.assert_blocked("unexpected", "예상 외 객체")

    def test_object_outside_schema_blocks(self):
        self.assert_blocked("external", "실습 스키마 밖")

    def test_missing_admin_option_blocks(self):
        self.assert_blocked("noadmin", "정리할 권한이 없어")


if __name__ == "__main__":
    unittest.main()
