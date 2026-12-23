"""script_assignments 도메인 + 실제 생성기 소비 테스트.

임시 레포 사본(custom-metrics + scripts)에 콘솔 plan() 결과를 기록한 뒤 실제 생성기
(convert-mysql-collectors.py, build-pg-queries.py, render-tier-intervals.py, dbops-intervals.py render)
를 subprocess 로 돌려 이동/제외가 exporter 입력에 반영되는지 확인한다. 원본 레포는 쓰지 않는다.
"""
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import apply_config as A  # noqa: E402
from dbops_console import script_assignments as SA  # noqa: E402
from dbops_console.collection import ConfigError  # noqa: E402

TIERS = ("realtime", "standard", "deep")
CONFIG = "custom-metrics/script-assignments.yaml"


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def _copy_repo(dest):
    shutil.copytree(REPO / "custom-metrics", dest / "custom-metrics",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO / "scripts", dest / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "tests", "*.log"))


def _write_changes(repo, changes):
    for change in changes:
        path = repo / change["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(change["after_text"])


def _run(repo, *argv, check=True):
    proc = _run_fixed([sys.executable, *map(str, argv)], cwd=str(repo), capture_output=True,
                          text=True, encoding="utf-8", timeout=180)
    if check and proc.returncode != 0:
        raise AssertionError("%s failed rc=%s: %s" % (argv[0], proc.returncode, proc.stderr[-800:]))
    return proc


def _has(label, text):
    """sql_exporter 변환은 노출명을 <블록명>_<값 컬럼> 으로 만든다(mysql_rt_x → mysql_rt_x_value)."""
    return any(tok == label or tok.startswith(label + "_") for tok in re.findall(r"[A-Za-z0-9_]+", text))


class _TempRepo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        _copy_repo(self.repo)
        self.addCleanup(self._tmp.cleanup)
        self.gen = SA._gen(self.repo)

    def read(self):
        return SA.read(self.repo)

    def pick(self, engine, source_tier, index=0):
        rows = [i for i in self.read()["items"]
                if i["engine"] == engine and i["source_tier"] == source_tier and i["supported"]]
        return rows[index]

    def plan(self, items, engine=None, source_hash=None):
        payload = {"kind": "assignments", "items": items,
                   "source_hash": source_hash or self.read()["source_hash"]}
        if engine:
            payload["engine"] = engine
        return SA.plan(self.repo, payload)

    def apply(self, items, engine=None):
        changes, previous, meta = self.plan(items, engine)
        _write_changes(self.repo, changes)
        return changes, previous, meta

    def unit_names(self, engine, tier, text, variant="official"):
        _, fmt = self.gen.tier_source(engine, tier, variant)
        return [name for name, _ in self.gen.units(fmt, text)]

    def render_tier(self, engine, tier, variant="official"):
        relative = self.gen.tier_source(engine, tier, variant)[0]
        return _run(self.repo, self.repo / "scripts/render-tier-intervals.py", engine, tier,
                    self.repo / relative).stdout


class TestReadContract(_TempRepo):
    def test_items_and_engines(self):
        result = self.read()
        self.assertEqual(result["config_path"], CONFIG)
        self.assertTrue(result["source_hash"])
        for item in result["items"]:
            for key in ("engine", "script_id", "label", "source_tier", "tier", "enabled", "path",
                        "supported", "reason"):
                self.assertIn(key, item)
        engines = {row["engine"]: row for row in result["engines"]}
        self.assertEqual(set(engines), {"mysql", "postgresql", "sqlserver", "oracle", "redis", "dynamodb"})
        for engine in ("mysql", "postgresql", "sqlserver", "oracle"):
            self.assertTrue(engines[engine]["supported"])
            self.assertGreater(engines[engine]["item_count"], 0)
        self.assertFalse(engines["redis"]["supported"])
        self.assertFalse(engines["dynamodb"]["supported"])
        self.assertEqual(engines["dynamodb"]["item_count"], 0)
        redis = [i for i in result["items"] if i["engine"] == "redis"]
        self.assertTrue(redis and not any(i["supported"] for i in redis))

    def test_ids_are_stable_source_tier_and_name(self):
        for item in self.read()["items"]:
            if item["supported"]:
                self.assertEqual(item["script_id"], "%s/%s" % (item["source_tier"], item["label"]))
                self.assertEqual((item["tier"], item["enabled"]), (item["source_tier"], True))


class TestNoConfigIsIdentity(_TempRepo):
    def test_compose_file_returns_original_text(self):
        self.assertFalse((self.repo / CONFIG).exists())
        for engine in self.gen.ENGINES:
            for tier in TIERS:
                for variant in (("official", "community") if engine == "oracle" else ("official",)):
                    relative = self.gen.tier_source(engine, tier, variant)[0]
                    path = self.repo / relative
                    text = path.read_text(encoding="utf-8")
                    self.assertEqual(self.gen.compose_file(engine, tier, str(path), text), text, relative)

    def test_mysql_generated_matches_without_config(self):
        before = {t: (self.repo / ("custom-metrics/mysql/sql-exporter/%s.yaml" % t)).read_bytes()
                  for t in TIERS}
        _run(self.repo, self.repo / "scripts/convert-mysql-collectors.py")
        after = {t: (self.repo / ("custom-metrics/mysql/sql-exporter/%s.yaml" % t)).read_bytes()
                 for t in TIERS}
        self.assertEqual(before, after)


class TestGeneratorsConsumeAssignments(_TempRepo):
    def test_mysql_move_and_disable_reach_sql_exporter(self):
        moved = self.pick("mysql", "realtime", 0)
        off = self.pick("mysql", "standard", 0)
        changes, _, meta = self.apply([
            {"engine": "mysql", "script_id": moved["script_id"], "tier": "deep", "enabled": True},
            {"engine": "mysql", "script_id": off["script_id"], "tier": "standard", "enabled": False}])
        paths = {c["path"] for c in changes}
        self.assertIn(CONFIG, paths)
        self.assertIn("custom-metrics/mysql/sql-exporter/realtime.yaml", paths)
        planned = {c["path"]: c["after_text"] for c in changes}
        _run(self.repo, self.repo / "scripts/convert-mysql-collectors.py")
        out = {t: (self.repo / ("custom-metrics/mysql/sql-exporter/%s.yaml" % t)).read_text(encoding="utf-8")
               for t in TIERS}
        for t in TIERS:
            rel = "custom-metrics/mysql/sql-exporter/%s.yaml" % t
            if rel in planned:
                self.assertEqual(planned[rel], out[t], "plan 생성물 == 실제 변환기 출력")
        self.assertFalse(_has(moved["label"], out["realtime"]))
        self.assertTrue(_has(moved["label"], out["deep"]))
        self.assertFalse(_has(off["label"], out["standard"]))
        self.assertTrue(meta["moved"] and meta["disabled"])
        # 원본 tier 파일은 그대로다.
        self.assertEqual((self.repo / moved["path"]).read_bytes(), (REPO / moved["path"]).read_bytes())

    def test_postgresql_grade_build_moves_and_excludes(self):
        moved = self.pick("postgresql", "deep", 0)
        off = self.pick("postgresql", "standard", 0)
        self.apply([
            {"engine": "postgresql", "script_id": moved["script_id"], "tier": "realtime", "enabled": True},
            {"engine": "postgresql", "script_id": off["script_id"], "tier": "standard", "enabled": False}])
        bronze = yaml.safe_load(_run(self.repo, self.repo / "scripts/build-pg-queries.py", "--tiers",
                                     "realtime", "-").stdout)
        gold = yaml.safe_load(_run(self.repo, self.repo / "scripts/build-pg-queries.py", "--tiers",
                                   "realtime,standard,deep", "-").stdout)
        self.assertIn(moved["label"], bronze)
        self.assertNotIn(off["label"], gold)

    def test_postgresql_disabled_is_not_reintroduced_by_legacy_copy(self):
        off = self.pick("postgresql", "realtime", 0)
        full_before = yaml.safe_load(_run(self.repo, self.repo / "scripts/build-pg-queries.py", "-").stdout)
        self.apply([{"engine": "postgresql", "script_id": off["script_id"], "tier": "realtime",
                     "enabled": False}])
        full_after = yaml.safe_load(_run(self.repo, self.repo / "scripts/build-pg-queries.py", "-").stdout)
        spec = yaml.safe_load((self.repo / off["path"]).read_text(encoding="utf-8"))[off["label"]]
        norm = " ".join(str(spec["query"]).split()).lower()
        for name, other in full_after.items():
            self.assertNotEqual(" ".join(str(other.get("query", "")).split()).lower(), norm, name)
        self.assertLess(len(full_after), len(full_before))

    def test_sqlserver_and_oracle_render_paths(self):
        mss = self.pick("sqlserver", "realtime", 0)
        ora = self.pick("oracle", "standard", 0)
        self.apply([{"engine": "sqlserver", "script_id": mss["script_id"], "tier": "standard", "enabled": True},
                    {"engine": "oracle", "script_id": ora["script_id"], "tier": "deep", "enabled": True}])
        self.assertNotIn(mss["label"], self.unit_names("sqlserver", "realtime",
                                                       self.render_tier("sqlserver", "realtime")))
        self.assertIn(mss["label"], self.unit_names("sqlserver", "standard",
                                                    self.render_tier("sqlserver", "standard")))
        self.assertNotIn(ora["label"], self.unit_names("oracle", "standard", self.render_tier("oracle", "standard")))
        self.assertIn(ora["label"], self.unit_names("oracle", "deep", self.render_tier("oracle", "deep")))
        community = self.render_tier("oracle", "deep", "community")
        self.assertIn(ora["label"], self.unit_names("oracle", "deep", community, "community"))

    def test_publish_render_paths_and_console_readback_agree(self):
        mss = self.pick("sqlserver", "deep", 0)
        self.apply([{"engine": "sqlserver", "script_id": mss["script_id"], "tier": "realtime", "enabled": True}])
        config = self.repo / "custom-metrics/monitoring-config.yaml"
        for tier in TIERS:
            src = self.repo / ("custom-metrics/sqlserver/%s.yaml" % tier)
            out = Path(self._tmp.name) / ("q-%s.yaml" % tier)
            _run(self.repo, self.repo / "scripts/dbops-intervals.py", "--config", config, "--require-config",
                 "render", "sqlserver", tier, src, "--out", out)
            published = out.read_text(encoding="utf-8")
            self.assertEqual(published, A.rendered_tier(self.repo, "sqlserver", tier), tier)
            self.assertEqual(published, self.render_tier("sqlserver", tier), tier)
        self.assertIn(mss["label"], self.unit_names("sqlserver", "realtime",
                                                    A.rendered_tier(self.repo, "sqlserver", "realtime")))

    def test_console_readback_with_unsaved_config_matches_saved(self):
        mss = self.pick("sqlserver", "standard", 1)
        changes, _, _ = self.plan([{"engine": "sqlserver", "script_id": mss["script_id"], "tier": "deep",
                                    "enabled": False}])
        proposed = {c["path"]: c["after_text"] for c in changes}
        unsaved = {t: A.rendered_tier(self.repo, "sqlserver", t, proposed) for t in TIERS}
        bindings_unsaved = A.source_bindings(self.repo, "sqlserver", proposed)
        _write_changes(self.repo, changes)
        self.assertEqual(unsaved, {t: A.rendered_tier(self.repo, "sqlserver", t) for t in TIERS})
        self.assertEqual(bindings_unsaved, A.source_bindings(self.repo, "sqlserver"))
        self.assertIn(CONFIG, bindings_unsaved)

    def test_stale_assignment_fails_generators_closed(self):
        (self.repo / CONFIG).write_text(
            "version: 1\nengines:\n  sqlserver:\n    realtime/does_not_exist:\n      tier: deep\n"
            "      enabled: true\n  mysql:\n    realtime/does_not_exist:\n      tier: deep\n"
            "      enabled: true\n", encoding="utf-8")
        rti = _run(self.repo, self.repo / "scripts/render-tier-intervals.py", "sqlserver", "realtime",
                   self.repo / "custom-metrics/sqlserver/realtime.yaml", check=False)
        self.assertNotEqual(rti.returncode, 0)
        conv = _run(self.repo, self.repo / "scripts/convert-mysql-collectors.py", check=False)
        self.assertNotEqual(conv.returncode, 0)


class TestPlanGuards(_TempRepo):
    def test_source_hash_required_and_drift_refused(self):
        item = self.pick("sqlserver", "realtime", 0)
        row = {"engine": "sqlserver", "script_id": item["script_id"], "tier": "deep", "enabled": True}
        with self.assertRaises(ConfigError):
            SA.plan(self.repo, {"kind": "assignments", "items": [row]})
        stale = self.read()["source_hash"]
        path = self.repo / "custom-metrics/sqlserver/deep.yaml"
        path.write_text(path.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.plan([row], source_hash=stale)

    def test_unsupported_and_unknown_rejected(self):
        for row in ({"engine": "redis", "script_id": "lua/redis-custom-metrics", "tier": "deep", "enabled": True},
                    {"engine": "dynamodb", "script_id": "realtime/x", "tier": "deep", "enabled": True},
                    {"engine": "mysql", "script_id": "realtime/no_such_block", "tier": "deep", "enabled": True},
                    {"engine": "mysql", "script_id": self.pick("mysql", "realtime")["script_id"],
                     "tier": "hourly", "enabled": True},
                    {"engine": "mysql", "script_id": self.pick("mysql", "realtime")["script_id"],
                     "tier": "deep", "enabled": "yes"},
                    {"engine": "mysql", "script_id": self.pick("mysql", "realtime")["script_id"],
                     "tier": "deep", "enabled": True, "sql": "DROP TABLE t"}):
            with self.assertRaises(ConfigError, msg=str(row)):
                self.plan([row])

    def test_duplicate_item_rejected(self):
        sid = self.pick("mysql", "realtime")["script_id"]
        row = {"engine": "mysql", "script_id": sid, "tier": "deep", "enabled": True}
        with self.assertRaises(ConfigError):
            self.plan([row, dict(row)])

    def test_emptying_a_collector_is_rejected(self):
        rows = [{"engine": "sqlserver", "script_id": i["script_id"], "tier": "realtime", "enabled": False}
                for i in self.read()["items"] if i["engine"] == "sqlserver" and i["source_tier"] == "realtime"]
        with self.assertRaises(ConfigError):
            self.plan(rows, engine="sqlserver")

    def test_unsafe_sql_still_rejected_when_moved(self):
        path = self.repo / "custom-metrics/postgresql/deep.yaml"
        data = path.read_text(encoding="utf-8")
        item = self.pick("postgresql", "deep", 0)
        spec = yaml.safe_load(data)[item["label"]]
        injected = data.replace(str(spec["query"]).strip().splitlines()[0],
                                "SELECT pg_terminate_backend(pid) AS x FROM pg_stat_activity --", 1)
        self.assertNotEqual(injected, data)
        path.write_text(injected, encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.plan([{"engine": "postgresql", "script_id": item["script_id"], "tier": "realtime",
                        "enabled": True}])

    def test_merge_preserves_other_engines_and_reset_removes_entry(self):
        my = self.pick("mysql", "realtime")
        mss = self.pick("sqlserver", "realtime")
        self.apply([{"engine": "mysql", "script_id": my["script_id"], "tier": "deep", "enabled": True}])
        self.apply([{"engine": "sqlserver", "script_id": mss["script_id"], "tier": "deep", "enabled": True}],
                   engine="sqlserver")
        rows = {(i["engine"], i["script_id"]): i for i in self.read()["items"]}
        self.assertEqual(rows[("mysql", my["script_id"])]["tier"], "deep")
        self.assertEqual(rows[("sqlserver", mss["script_id"])]["tier"], "deep")
        self.apply([{"engine": "mysql", "script_id": my["script_id"], "tier": "realtime", "enabled": True}])
        config = yaml.safe_load((self.repo / CONFIG).read_text(encoding="utf-8"))
        self.assertNotIn("mysql", config.get("engines") or {})
        self.assertIn("sqlserver", config["engines"])

    def test_unchanged_rows_produce_no_file_change_even_before_the_config_exists(self):
        (self.repo / CONFIG).unlink(missing_ok=True)
        rows = [{k: i[k] for k in ("engine", "script_id", "tier", "enabled")}
                for i in self.read()["items"] if i["engine"] == "mysql" and i["supported"]]
        changes, _, _ = self.plan(rows)
        self.assertEqual(changes, [])

    def test_plan_meta_and_bindings(self):
        item = self.pick("oracle", "realtime")
        changes, previous, meta = self.plan([{"engine": "oracle", "script_id": item["script_id"],
                                              "tier": "standard", "enabled": True}])
        for key in ("source_bindings", "source_hash", "after_source_bindings", "after_source_hash",
                    "affected_sources", "generated_outputs", "moved", "disabled", "warnings", "notes"):
            self.assertIn(key, meta)
        self.assertEqual(previous["kind"], "assignments")
        self.assertNotEqual(meta["source_hash"], meta["after_source_hash"])
        proposed = {c["path"]: c["after_text"] for c in changes}
        self.assertIn(CONFIG, A.source_bindings(self.repo, "oracle", proposed))
        with self.assertRaises(ConfigError):
            A.source_bindings(self.repo, "redis", proposed)


if __name__ == "__main__":
    unittest.main()
