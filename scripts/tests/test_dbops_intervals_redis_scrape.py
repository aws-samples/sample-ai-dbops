"""redis realtime override -> SCRAPE_INTERVAL/SCRAPE_TIMEOUT 순수 config/CLI 시험(네트워크·kubectl·AWS 없음).

실행: PYTHONUTF8=1 python scripts/tests/test_dbops_intervals_redis_scrape.py
"""
import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import dbops_intervals  # noqa: E402
from dbops_intervals import cli  # noqa: E402
from dbops_intervals.config import (  # noqa: E402
    IntervalConfigError,
    engine_scrape_params,
    scrape_timeout_seconds,
    tier_seconds,
)

DURATION = re.compile(r"^[1-9][0-9]{0,2}s$")
BASE = """\
tiers:
  realtime:
    unit: seconds
    interval: 10
{rt_extra}  standard:
    unit: minutes
    interval: 1
  deep:
    unit: hours
    interval: 1
{engine_tiers}"""


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



def make_cfg(engine_tiers="", rt_extra=""):
    return BASE.format(engine_tiers=engine_tiers, rt_extra=rt_extra)


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def cfg(self, text):
        path = self.dir / "monitoring-config.yaml"
        path.write_text(text, encoding="utf-8", newline="\n")
        return str(path)

    def run_cli(self, path, *args, require=True):
        argv = ["--config", path] + (["--require-config"] if require else []) + list(args)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()


class ScrapeParamsConfigTest(_Base):
    def test_unset_returns_empty(self):
        for text in (make_cfg(), make_cfg("engine_tiers:\n  mysql:\n    realtime: 5\n"),
                     make_cfg("engine_tiers:\n  redis: {}\n"),
                     make_cfg("engine_tiers:\n  redis:\n    realtime: null\n")):
            self.assertEqual(engine_scrape_params("redis", self.cfg(text), required=True), {}, text)

    def test_explicit_override(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n"))
        self.assertEqual(engine_scrape_params("redis", p, required=True),
                         {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})

    def test_every_value_is_strict_and_timeout_not_above_interval(self):
        for n in range(1, 61):
            p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: %d\n" % n))
            got = engine_scrape_params("redis", p, required=True)
            self.assertEqual(sorted(got), ["SCRAPE_INTERVAL", "SCRAPE_TIMEOUT"])
            for val in got.values():
                self.assertRegex(val, DURATION)
            interval, timeout = int(got["SCRAPE_INTERVAL"][:-1]), int(got["SCRAPE_TIMEOUT"][:-1])
            self.assertEqual(interval, n)
            self.assertTrue(1 <= timeout <= interval, (n, timeout))
            self.assertEqual(timeout, scrape_timeout_seconds(n))

    def test_boundaries(self):
        p1 = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 1\n"))
        self.assertEqual(engine_scrape_params("redis", p1), {"SCRAPE_INTERVAL": "1s", "SCRAPE_TIMEOUT": "1s"})
        p60 = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 60\n"))
        self.assertEqual(engine_scrape_params("redis", p60), {"SCRAPE_INTERVAL": "60s", "SCRAPE_TIMEOUT": "48s"})

    def test_invalid_values_rejected(self):
        for raw in ("0", "61", "-1", "abc", "7.5", "true", "[7]", "{a: 1}", "'1e1'", "''"):
            p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: %s\n" % raw))
            with self.assertRaises(IntervalConfigError, msg=raw):
                engine_scrape_params("redis", p, required=True)

    def test_min_max_intersection(self):
        base = make_cfg("engine_tiers:\n  redis:\n    realtime: %d\n", "    min: 5\n    max: 20\n")
        for ok in (5, 20):
            p = self.cfg(base % ok)
            self.assertEqual(engine_scrape_params("redis", p)["SCRAPE_INTERVAL"], "%ds" % ok)
        for bad in (4, 21, 1, 60):
            p = self.cfg(base % bad)
            with self.assertRaises(IntervalConfigError, msg=bad):
                engine_scrape_params("redis", p)

    def test_standard_and_deep_rejected_on_every_path(self):
        for tier in ("standard", "deep"):
            p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n    %s: 1\n" % tier))
            with self.assertRaises(IntervalConfigError):
                engine_scrape_params("redis", p, required=True)
            for engine in ("redis", "mysql", "postgresql"):
                with self.assertRaises(IntervalConfigError, msg=(tier, engine)):
                    tier_seconds("realtime", p, required=True, engine=engine)
            for args in (("seconds", "realtime", "--engine", "redis"), ("prom", "standard", "--engine", "mysql"),
                         ("scrape-params", "redis")):
                rc, out, err = self.run_cli(p, *args)
                self.assertEqual((rc, out), (1, ""), args)
                self.assertIn("dbops_intervals:", err)

    def test_standard_without_realtime_is_also_rejected(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    standard: 1\n"))
        with self.assertRaises(IntervalConfigError):
            engine_scrape_params("redis", p)

    def test_structure_errors(self):
        for text in ("engine_tiers: 7\n", "engine_tiers:\n  redis: 7\n", "engine_tiers:\n  mongodb:\n    realtime: 5\n",
                     "engine_tiers:\n  redis:\n    realtime: 7\n  mongodb: {}\n"):
            with self.assertRaises(IntervalConfigError, msg=text):
                engine_scrape_params("redis", self.cfg(make_cfg(text)))

    def test_other_engines_empty_and_unchanged(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n  mysql:\n    realtime: 3\n    standard: 2\n"))
        for engine in ("mysql", "postgresql", "sqlserver", "oracle", "valkey", "mongodb", ""):
            self.assertEqual(engine_scrape_params(engine, p, required=True), {}, engine)
        self.assertEqual(tier_seconds("realtime", p, required=True, engine="mysql"), 3)
        self.assertEqual(tier_seconds("standard", p, required=True, engine="mysql"), 120)
        self.assertEqual(tier_seconds("realtime", p, required=True, engine="postgresql"), 10)
        self.assertEqual(tier_seconds("realtime", p, required=True), 10)
        self.assertEqual(tier_seconds("realtime", p, required=True, engine="redis"), 7)

    def test_redis_does_not_fall_back_to_common_realtime(self):
        p = self.cfg(make_cfg("engine_tiers:\n  mysql:\n    realtime: 3\n"))
        self.assertEqual(engine_scrape_params("redis", p, required=True), {})

    def test_missing_config(self):
        missing = str(self.dir / "nope.yaml")
        self.assertEqual(engine_scrape_params("redis", missing, required=False), {})
        with self.assertRaises(IntervalConfigError):
            engine_scrape_params("redis", missing, required=True)

    def test_bad_common_realtime_still_rejected(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n").replace("interval: 10", "interval: 99"))
        with self.assertRaises(IntervalConfigError):
            engine_scrape_params("redis", p)

    def test_set_tier_interval_keeps_engine_tiers(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n"))
        dbops_intervals.set_tier_interval("realtime", "12", p)
        self.assertEqual(engine_scrape_params("redis", p), {"SCRAPE_INTERVAL": "7s", "SCRAPE_TIMEOUT": "5s"})
        self.assertEqual(tier_seconds("realtime", p), 12)

    def test_render_identity_unchanged_by_redis_override(self):
        text = "# redis lua\nINFO all\n"
        with_ov = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n"))
        a = dbops_intervals.render("redis", "realtime", text, config_path=with_ov)
        base_dir = self.dir / "b"
        base_dir.mkdir()
        without = base_dir / "monitoring-config.yaml"
        without.write_text(make_cfg(), encoding="utf-8", newline="\n")
        b = dbops_intervals.render("redis", "realtime", text, config_path=str(without))
        self.assertEqual(a, b)


class ScrapeParamsCliTest(_Base):
    LINE = re.compile(r"^SCRAPE_(INTERVAL|TIMEOUT)=[1-9][0-9]{0,2}s$")

    def test_cli_output_lines(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n"))
        rc, out, err = self.run_cli(p, "scrape-params", "redis")
        self.assertEqual((rc, out, err), (0, "SCRAPE_INTERVAL=7s\nSCRAPE_TIMEOUT=5s\n", ""))
        for line in out.splitlines():
            self.assertRegex(line, self.LINE)

    def test_cli_unset_is_silent_rc0(self):
        for text in (make_cfg(), make_cfg("engine_tiers:\n  mysql:\n    realtime: 5\n")):
            p = self.cfg(text)
            self.assertEqual(self.run_cli(p, "scrape-params", "redis"), (0, "", ""))
            self.assertEqual(self.run_cli(p, "scrape-params", "mysql"), (0, "", ""))

    def test_cli_error_goes_to_stderr_rc1(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 99\n"))
        rc, out, err = self.run_cli(p, "scrape-params", "redis")
        self.assertEqual((rc, out), (1, ""))
        self.assertTrue(err.startswith("dbops_intervals:"), err)

    def test_cli_require_config_missing(self):
        rc, out, err = self.run_cli(str(self.dir / "none.yaml"), "scrape-params", "redis", require=True)
        self.assertEqual((rc, out), (1, ""))
        rc, out, err = self.run_cli(str(self.dir / "none.yaml"), "scrape-params", "redis", require=False)
        self.assertEqual((rc, out, err), (0, "", ""))

    def test_module_entry_point_subprocess(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 15\n"))
        env = dict(os.environ, PYTHONPATH=str(LIB), PYTHONUTF8="1")
        proc = _run_argv([sys.executable, "-m", "dbops_intervals", "--config", p, "--require-config",
                               "scrape-params", "redis"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr),
                         (0, "SCRAPE_INTERVAL=15s\nSCRAPE_TIMEOUT=12s\n", ""))

    def test_existing_validate_and_seconds_unchanged(self):
        p = self.cfg(make_cfg("engine_tiers:\n  redis:\n    realtime: 7\n  mysql:\n    standard: 2\n"))
        self.assertEqual(self.run_cli(p, "seconds", "realtime")[:2], (0, "10\n"))
        self.assertEqual(self.run_cli(p, "seconds", "realtime", "--engine", "redis")[:2], (0, "7\n"))
        self.assertEqual(self.run_cli(p, "seconds", "standard", "--engine", "mysql")[:2], (0, "120\n"))
        self.assertEqual(self.run_cli(p, "validate")[0], 0)


class ReExportTest(unittest.TestCase):
    def test_package_reexport(self):
        self.assertIs(dbops_intervals.engine_scrape_params, engine_scrape_params)
        self.assertIn("engine_scrape_params", dbops_intervals.__all__)
        for name in dbops_intervals.__all__:
            self.assertTrue(hasattr(dbops_intervals, name), name)


if __name__ == "__main__":
    unittest.main()
