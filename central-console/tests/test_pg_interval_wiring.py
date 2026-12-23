"""PG 등급 합본(gold/silver/bronze/none)에 수집 주기(cache_seconds)가 배선되고,
콘솔 readback 이 exporter 가 실제로 읽는 등급 CM 을 바이트 단위로 대조하는지 고정한다. 오프라인 전용."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import yaml

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import apply_config as A  # noqa: E402
from dbops_console.collection import sha256_text  # noqa: E402

CONFIG = REPO / "custom-metrics" / "monitoring-config.yaml"


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _build(tiers, config=None, env=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith("PG_") and k != "DBOPS_INTERVAL_CONFIG"}
    if config:
        e["DBOPS_INTERVAL_CONFIG"] = str(config)
    e.update(env or {})
    e["PYTHONUTF8"] = "1"
    out = _run_fixed([sys.executable, str(REPO / "scripts/build-pg-queries.py"), "-", "--tiers", tiers],
                         capture_output=True, text=True, encoding="utf-8", env=e)
    assert out.returncode == 0, out.stderr[-500:]
    return yaml.safe_load(out.stdout)


def _tier_names(tier):
    return set(yaml.safe_load((REPO / ("custom-metrics/postgresql/%s.yaml" % tier)).read_text(encoding="utf-8")))


class BuilderIntervalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        text = CONFIG.read_text(encoding="utf-8")
        cls.cfg = Path(cls.tmp) / "mc.yaml"
        data = yaml.safe_load(text)
        data["tiers"]["realtime"]["interval"] = 30
        data["tiers"]["standard"]["interval"] = 5
        cls.cfg.write_text(yaml.safe_dump(data), encoding="utf-8")
        data["engine_tiers"] = {"postgresql": {"standard": 2}}
        cls.cfg2 = Path(cls.tmp) / "mc2.yaml"
        cls.cfg2.write_text(yaml.safe_dump(data), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_default_unchanged(self):
        gold = _build("realtime,standard,deep")
        for name in _tier_names("realtime") & set(gold):
            self.assertNotIn("cache_seconds", gold[name], name)   # realtime 기본(10s)은 기존대로 캐시 없음
        for name in _tier_names("standard") & set(gold):
            self.assertGreaterEqual(gold[name].get("cache_seconds", 0), 30)
            self.assertLessEqual(gold[name]["cache_seconds"], 300)

    def test_changed_intervals_reach_every_grade(self):
        rt = _tier_names("realtime")
        std = _tier_names("standard")
        for tiers in ("realtime,standard,deep", "realtime,standard", "realtime"):
            got = _build(tiers, self.cfg)
            for name in rt & set(got):
                self.assertEqual(got[name]["cache_seconds"], 30, (tiers, name))
            for name in std & set(got):
                self.assertGreaterEqual(got[name]["cache_seconds"], 300, (tiers, name))

    def test_short_file_value_is_not_kept_after_increase(self):
        got = _build("realtime,standard", self.cfg)
        raw = yaml.safe_load((REPO / "custom-metrics/postgresql/standard.yaml").read_text(encoding="utf-8"))
        shorter = [n for n, v in raw.items() if v.get("cache_seconds", 10 ** 6) < 300 and n in got]
        self.assertTrue(shorter)
        for name in shorter:
            self.assertEqual(got[name]["cache_seconds"], 300, name)
        longer = [n for n, v in raw.items() if v.get("cache_seconds", 0) > 300 and n in got]
        for name in longer:
            self.assertEqual(got[name]["cache_seconds"], raw[name]["cache_seconds"])

    def test_engine_override_wins(self):
        got = _build("realtime,standard", self.cfg2)
        for name in _tier_names("standard") & set(got):
            self.assertGreaterEqual(got[name]["cache_seconds"], 120, name)
            self.assertLessEqual(got[name]["cache_seconds"], 300)
        self.assertTrue(any(got[n]["cache_seconds"] == 120 for n in _tier_names("standard") & set(got)))

    def test_none_grade_has_no_tier_blocks(self):
        got = _build("", self.cfg)
        self.assertFalse((_tier_names("realtime") | _tier_names("standard")) & set(got))

    def test_invalid_config_fails_instead_of_silent_default(self):
        bad = Path(self.tmp) / "bad.yaml"
        bad.write_text("tiers:\n  realtime:\n    interval: abc\n", encoding="utf-8")
        e = {k: v for k, v in os.environ.items()}
        e["DBOPS_INTERVAL_CONFIG"] = str(bad)
        e["PYTHONUTF8"] = "1"
        out = _run_fixed([sys.executable, str(REPO / "scripts/build-pg-queries.py"), "-"],
                             capture_output=True, text=True, encoding="utf-8", env=e)
        self.assertNotEqual(out.returncode, 0)


    def _fails_with(self, mutate):
        data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        mutate(data)
        bad = Path(self.tmp) / "strict.yaml"
        bad.write_text(yaml.safe_dump(data), encoding="utf-8")
        e = dict(os.environ, PYTHONUTF8="1", DBOPS_INTERVAL_CONFIG=str(bad))
        e = {k: v for k, v in e.items() if not k.startswith("PG_")}
        out = _run_fixed([sys.executable, str(REPO / "scripts/build-pg-queries.py"), "-"],
                             capture_output=True, text=True, encoding="utf-8", env=e)
        self.assertNotEqual(out.returncode, 0, out.stdout[:100])
        self.assertIn("수집 주기 설정이 잘못됐다", out.stderr + out.stdout)

    def test_strict_zero_unit_and_override_range(self):
        self._fails_with(lambda d: d["tiers"]["standard"].update(interval=0))
        self._fails_with(lambda d: d["tiers"]["standard"].update(interval=-5))
        self._fails_with(lambda d: d["tiers"]["standard"].update(unit="weeks"))
        self._fails_with(lambda d: d["tiers"]["realtime"].update(unit="minutes"))
        self._fails_with(lambda d: d["tiers"]["deep"].update(interval=25))
        self._fails_with(lambda d: d.update(engine_tiers={"postgresql": {"standard": 0}}))
        self._fails_with(lambda d: d.update(engine_tiers={"postgresql": {"realtime": 61}}))
        self._fails_with(lambda d: d.update(engine_tiers={"postgresql": {"deep": "x"}}))
        self._fails_with(lambda d: d["tiers"]["standard"].update(max=10, interval=11))


class ConsoleReadbackTest(unittest.TestCase):
    def test_grade_expected_matches_builder_output(self):
        for grade, tiers in A.PG_GRADE_TIERS.items():
            expected = A.rendered_pg_grade(REPO, grade)
            out = _run_fixed(
                [sys.executable, str(REPO / "scripts/build-pg-queries.py"), "-", "--tiers", ",".join(tiers)],
                capture_output=True, text=True, encoding="utf-8",
                env={k: v for k, v in dict(os.environ, PYTHONUTF8="1").items()
                     if not k.startswith("PG_") and k != "DBOPS_INTERVAL_CONFIG"})
            self.assertEqual(out.returncode, 0, out.stderr[-300:])
            self.assertEqual(expected, out.stdout.replace("\r\n", "\n"), grade)

    def test_grade_render_does_not_require_aki_home_directory(self):
        with tempfile.TemporaryDirectory() as home, patch("dbops_console.apply_config.Path.home", return_value=Path(home) / "no-aki-home"):
            self.assertIn("pg_rt_", A.rendered_pg_grade(REPO, "gold"))

    def test_proposed_interval_changes_expected_grade(self):
        text = CONFIG.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        data["tiers"]["standard"]["interval"] = 7
        changed = text.replace("interval: 1           # 기본 1분", "interval: 7           # 기본 1분", 1)
        self.assertNotEqual(changed, text)
        base = A.rendered_pg_grade(REPO, "silver")
        new = A.rendered_pg_grade(REPO, "silver", {"custom-metrics/monitoring-config.yaml": changed})
        self.assertNotEqual(sha256_text(base), sha256_text(new))
        self.assertIn("cache_seconds: 420", new)

    def test_scripts_plan_has_grade_readbacks(self):
        plan = A.plan(REPO, "scripts", {"engine": "postgresql"})
        ids = [s["id"] for s in plan["steps"] if s["kind"] == "readback"]
        for grade in A.PG_GRADE_TIERS:
            self.assertIn("content-postgresql-grade-%s" % grade, ids)
        step = next(s for s in plan["steps"] if s["id"] == "content-postgresql-grade-gold")
        self.assertEqual(step["expect"]["configmap_data"]["key"], "queries.yaml")
        self.assertEqual(step["expect"]["verifies"], "exact")

    def test_mismatch_is_detected(self):
        plan = A.plan(REPO, "scripts", {"engine": "postgresql"})

        def runner(stale):
            def run(argv, *, cwd, timeout):
                if argv[0] != "kubectl":
                    return {"returncode": 0, "stdout": "", "stderr": ""}
                name = argv[5]
                if name.rsplit("-", 1)[1] in A.PG_GRADE_TIERS:
                    grade = name.rsplit("-", 1)[1]
                    body = "old: {}\n" if stale else A.rendered_pg_grade(REPO, grade)
                    data = {"queries.yaml": body}
                else:
                    tier = name.rsplit("-", 1)[1]
                    data = {tier + ".yaml": A.rendered_tier(REPO, "postgresql", tier)}
                return {"returncode": 0, "stdout": json.dumps(
                    {"metadata": {"name": name, "namespace": argv[2]}, "data": data}), "stderr": ""}
            return run

        for stale, want in ((False, True), (True, False)):
            result = A.verify(plan, runner(stale))
            grade_items = [r for r in result["readback"] if "grade" in r["id"]]
            self.assertEqual(len(grade_items), 4)
            self.assertEqual(all(r["ok"] for r in grade_items), want)


if __name__ == "__main__":
    unittest.main()
