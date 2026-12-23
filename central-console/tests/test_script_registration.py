"""script_registration 도메인 테스트: 신규 커스텀 수집 블록 등록.

~/.aki/tmp 아래 레포 임시 사본에 plan() 결과를 기록하고, 실제 생성기
(convert-mysql-collectors.py, build-pg-queries.py, render-tier-intervals.py)를 subprocess 로 돌려
등록/비활성 블록이 exporter 입력에 반영·제외되는지 확인한다. 실DB/클라우드/외부 네트워크는 쓰지 않는다.
"""
import sys
sys.dont_write_bytecode = True
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import script_assignments as SA  # noqa: E402
from dbops_console import script_registration as SR  # noqa: E402
from dbops_console.collection import ConfigError  # noqa: E402
from dbops_console.errors import ConsoleError  # noqa: E402

TIERS = ("realtime", "standard", "deep")
ENGINES = ("mysql", "postgresql", "sqlserver", "oracle")
CONFIG = "custom-metrics/script-assignments.yaml"
GENERATOR = "scripts/lib/dbops_assignments.py"
MYSQL_GENERATED = "custom-metrics/mysql/sql-exporter/%s.yaml"
IGNORE = shutil.ignore_patterns("node_modules", ".git", "__pycache__", ".pytest_cache", "private-state", "dist")
REJECTED = (ConfigError, ConsoleError)
TMP_BASE = os.environ.get("DBOPS_TEST_TMP", str(Path.home() / ".aki/tmp"))


import functools


def _run_fixed(argv, **kwargs):
    """Run a test child process without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def m(column, usage, description="registration test column"):
    return {"column": column, "usage": usage, "description": description}


CASES = {
    "mysql": {"tier": "standard", "name": "aki_reg_mysql_threads",
              "query": "SELECT VARIABLE_NAME AS reg_name, VARIABLE_VALUE AS reg_value\n"
                       "FROM performance_schema.global_status\n"
                       "WHERE VARIABLE_NAME IN ('Threads_connected', 'Threads_running')",
              "metrics": [m("reg_name", "LABEL"), m("reg_value", "GAUGE")]},
    "postgresql": {"tier": "deep", "name": "aki_reg_pg_commits",
                   "query": "WITH s AS (SELECT datname, xact_commit FROM pg_stat_database WHERE datname IS NOT NULL)\n"
                            "SELECT datname AS reg_db, xact_commit AS reg_commits FROM s",
                   "metrics": [m("reg_db", "LABEL"), m("reg_commits", "COUNTER")]},
    "sqlserver": {"tier": "realtime", "name": "aki_reg_mssql_sessions",
                  "query": "SELECT status AS reg_status, COUNT(*) AS reg_sessions\n"
                           "FROM sys.dm_exec_sessions WHERE is_user_process = 1 GROUP BY status",
                  "metrics": [m("reg_status", "LABEL"), m("reg_sessions", "GAUGE")]},
    "oracle": {"tier": "standard", "name": "aki_reg_ora_waits",
               "query": "SELECT wait_class AS reg_class, COUNT(*) AS reg_waiting\n"
                        "FROM v$session WHERE type = 'USER' GROUP BY wait_class",
               "metrics": [m("reg_class", "LABEL"), m("reg_waiting", "GAUGE")]},
}


def norm(sql):
    return " ".join(str(sql).split()).rstrip(";").lower()


def tree_digest(root):
    out = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            out[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def is_subsequence(small, big):
    it = iter(big)
    return all(any(line == other for other in it) for line in small)


def _run(repo, *argv, check=True):
    proc = _run_fixed([sys.executable, "-B", *map(str, argv)], cwd=str(repo), capture_output=True,
                          text=True, encoding="utf-8", timeout=180)
    if check and proc.returncode != 0:
        raise AssertionError("%s failed rc=%s: %s" % (argv[0], proc.returncode, proc.stderr[-800:]))
    return proc


def exposed(label, text):
    return any(tok == label or tok.startswith(label + "_") for tok in re.findall(r"[A-Za-z0-9_]+", text))


class _Repo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(dir=TMP_BASE)
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.repo = Path(cls._tmp.name) / REPO.name
        shutil.copytree(REPO, cls.repo, ignore=IGNORE)

    def setUp(self):
        for rel in ("custom-metrics", "scripts"):
            shutil.rmtree(self.repo / rel)
            shutil.copytree(REPO / rel, self.repo / rel, ignore=IGNORE)
        self.gen = SA._gen(self.repo)

    # helpers -------------------------------------------------------------
    def payload(self, case_engine, **override):
        case = CASES[case_engine]
        doc = {"engine": case_engine, "tier": case["tier"], "name": case["name"], "query": case["query"],
               "metrics": [dict(x) for x in case["metrics"]], "enabled": True,
               "source_hash": SR.read(self.repo)["source_hash"]}
        doc.update(override)
        return doc

    def plan(self, payload):
        result = SR.plan(self.repo, payload)
        self.assertEqual(len(result), 3)
        files, previous, meta = result
        self.assertIsNone(previous)
        self.assertIsInstance(meta, dict)
        self.assertTrue(files)
        return files, meta

    def write(self, files):
        for change in files:
            path = self.repo / change["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(change["after_text"])

    def rejected(self, payload, msg=None):
        before = tree_digest(self.repo / "custom-metrics")
        with self.assertRaises(REJECTED, msg=msg or repr(payload)[:300]):
            SR.plan(self.repo, payload)
        self.assertEqual(tree_digest(self.repo / "custom-metrics"), before, "rejected plan must not write")

    def source(self, engine, tier, variant="official"):
        return self.gen.tier_source(engine, tier, variant)

    def names(self, fmt, text, rel="?"):
        return [name for name, _ in self.gen.units(fmt, text, rel)]

    def unit_map(self, fmt, text, rel="?"):
        return dict(self.gen.units(fmt, text, rel))

    def allowed_paths(self, engine, tier, enabled):
        paths = {self.source(engine, tier)[0]}
        if engine == "oracle":
            paths.add(self.source(engine, tier, "community")[0])
        if engine == "mysql":
            paths.add(MYSQL_GENERATED % tier)
        if not enabled:
            paths.add(CONFIG)
        return paths

    def unit_sql_and_columns(self, fmt, unit):
        if fmt in ("mysqld_exporter", "postgres_exporter"):
            return unit["query"], [next(iter(x)) for x in unit["metrics"]]
        if fmt == "sql_exporter":
            query = unit["query"]["query"] if unit["query"] is not None else unit["metrics"][0]["query"]
            cols = []
            for metric in unit["metrics"]:
                cols += list(metric.get("key_labels") or []) + list(metric.get("values") or [])
            return query, cols
        return unit["request"], list(unit.get("labels") or []) + list(unit.get("metricsdesc") or {})

    def new_units(self, change, engine, tier, variant="official"):
        rel, fmt = self.source(engine, tier, variant)
        before = self.unit_map(fmt, change["before_text"], rel)
        after = self.unit_map(fmt, change["after_text"], rel)
        return before, after, [n for n in after if n not in before], fmt

    def assert_preserved(self, change, engine, tier, variant="official"):
        before, after, added, fmt = self.new_units(change, engine, tier, variant)
        self.assertEqual([n for n in after if n in before], list(before), "existing block order kept")
        for name in before:
            self.assertEqual(after[name], before[name], "existing block %s untouched" % name)
        old = [l for l in change["before_text"].splitlines() if l.strip()]
        new = change["after_text"].splitlines()
        self.assertTrue(is_subsequence(old, new), "every existing line and comment kept in order: %s" % change["path"])
        return added, after, fmt

    def assert_registered_unit(self, engine, tier, change, variant="official"):
        name = CASES[engine]["name"]
        added, after, fmt = self.assert_preserved(change, engine, tier, variant)
        self.assertTrue(added, change["path"])
        for unit in added:
            self.assertTrue(unit == name or unit.startswith(name + "_"), (unit, name))
        sql, cols = self.unit_sql_and_columns(fmt, after[added[0]])
        if engine == "postgresql":
            self.assertIn(norm(CASES[engine]["query"]), norm(sql))
            self.assertIs(after[added[0]]["master"], True)
        else:
            self.assertEqual(norm(sql), norm(CASES[engine]["query"]))
        all_cols = set()
        for unit in added:
            all_cols |= set(self.unit_sql_and_columns(fmt, after[unit])[1])
        self.assertEqual(all_cols, {x["column"] for x in CASES[engine]["metrics"]})
        return added

    def generator_units(self, engine, tier, variant="official"):
        """실제 생성기가 tier 에 내보내는 블록 텍스트/이름."""
        if engine == "mysql":
            _run(self.repo, self.repo / "scripts/convert-mysql-collectors.py")
            return (self.repo / (MYSQL_GENERATED % tier)).read_text(encoding="utf-8")
        if engine == "postgresql":
            out = _run(self.repo, self.repo / "scripts/build-pg-queries.py", "--tiers", tier, "-").stdout
            return " ".join(sorted((yaml.safe_load(out) or {}).keys()))
        rel, fmt = self.source(engine, tier, variant)
        out = _run(self.repo, self.repo / "scripts/render-tier-intervals.py", engine, tier, self.repo / rel).stdout
        return " ".join(self.names(fmt, out))

    def register(self, engine, enabled):
        snapshot = tree_digest(self.repo / "custom-metrics")
        case = CASES[engine]
        files, meta = self.plan(self.payload(engine, enabled=enabled))
        self.assertEqual(tree_digest(self.repo / "custom-metrics"), snapshot, "plan must not write")
        paths = {f["path"] for f in files}
        self.assertLessEqual(paths, self.allowed_paths(engine, case["tier"], enabled), paths)
        self.assertIn(self.source(engine, case["tier"])[0], paths)
        for f in files:
            current = self.repo / f["path"]
            self.assertEqual(f["before_text"], current.read_text(encoding="utf-8") if current.exists() else None, f["path"])
            self.assertNotEqual(f["before_text"], f["after_text"])
        if enabled:
            self.assertNotIn(CONFIG, paths, "enabled registration needs no placement override")
        self.write(files)
        return {f["path"]: f for f in files}, meta, snapshot


class TestReadContract(_Repo):
    def test_read_is_side_effect_free_and_declares_four_sql_engines(self):
        before = tree_digest(self.repo / "custom-metrics")
        first, second = SR.read(self.repo), SR.read(self.repo)
        self.assertEqual(tree_digest(self.repo / "custom-metrics"), before)
        self.assertRegex(first["source_hash"], r"^[0-9a-f]{64}$")
        self.assertEqual(first["source_hash"], second["source_hash"])
        rows = {row["engine"]: row for row in first["engines"]}
        for engine in ENGINES:
            self.assertIs(rows[engine]["supported"], True, engine)
            self.assertIn("reason", rows[engine])
        for engine, row in rows.items():
            if engine not in ENGINES:
                self.assertIs(row["supported"], False, engine)
                self.assertTrue(row["reason"], engine)
        self.assertTrue(first["notes"])
        self.assertTrue(all(isinstance(n, str) and n for n in first["notes"]))

    def test_source_hash_changes_with_sources_and_generator(self):
        start = SR.read(self.repo)["source_hash"]
        for rel in (self.source("sqlserver", "deep")[0], GENERATOR):
            path = self.repo / rel
            original = path.read_bytes()
            path.write_bytes(original + b"\n# drift\n")
            self.assertNotEqual(SR.read(self.repo)["source_hash"], start, rel)
            path.write_bytes(original)
        self.assertEqual(SR.read(self.repo)["source_hash"], start)


class TestFourEnginesComposition(_Repo):
    def test_enabled_registration_reaches_generators_and_keeps_other_content(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                tier = CASES[engine]["tier"]
                changes, meta, snapshot = self.register(engine, True)
                main = changes[self.source(engine, tier)[0]]
                self.assert_registered_unit(engine, tier, main)
                after = tree_digest(self.repo / "custom-metrics")
                touched = {p[len("custom-metrics/"):] for p in changes}
                self.assertEqual({k: v for k, v in after.items() if k not in touched},
                                 {k: v for k, v in snapshot.items() if k not in touched},
                                 "unrelated files byte-identical")
                self.assertTrue(exposed(CASES[engine]["name"], self.generator_units(engine, tier)))
                for other in TIERS:
                    if other != tier:
                        self.assertFalse(exposed(CASES[engine]["name"], self.generator_units(engine, other)), other)
                items = [i for i in SA.read(self.repo)["items"] if i["engine"] == engine
                         and i["label"].startswith(CASES[engine]["name"])]
                self.assertTrue(items)
                for item in items:
                    self.assertEqual((item["source_tier"], item["tier"], item["enabled"], item["supported"]),
                                     (tier, tier, True, True))
                self.assertTrue(isinstance(meta.get("notes"), list))

    def test_disabled_registration_is_stored_but_excluded_by_generators(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                tier = CASES[engine]["tier"]
                changes, _, _ = self.register(engine, False)
                self.assertIn(CONFIG, changes)
                self.assert_registered_unit(engine, tier, changes[self.source(engine, tier)[0]])
                assignments = self.gen.parse_config(changes[CONFIG]["after_text"], CONFIG)
                entries = assignments[engine]
                self.assertTrue(entries)
                for script_id, spec in entries.items():
                    self.assertTrue(script_id.startswith("%s/%s" % (tier, CASES[engine]["name"])), script_id)
                    self.assertEqual(spec, {"tier": tier, "enabled": False})
                for t in TIERS:
                    self.assertFalse(exposed(CASES[engine]["name"], self.generator_units(engine, t)), (engine, t))
                items = [i for i in SA.read(self.repo)["items"] if i["engine"] == engine
                         and i["label"].startswith(CASES[engine]["name"])]
                self.assertTrue(items)
                self.assertTrue(all(i["enabled"] is False and i["supported"] for i in items))
        config = self.gen.parse_config((self.repo / CONFIG).read_text(encoding="utf-8"), CONFIG)
        self.assertEqual(set(config), set(ENGINES), "each engine's disabled entry merged, none dropped")

    def test_disabled_registration_preserves_existing_assignments(self):
        existing = next(i for i in SA.read(self.repo)["items"] if i["engine"] == "sqlserver" and i["supported"]
                        and i["source_tier"] == "deep")
        changes, _, _ = SA.plan(self.repo, {"kind": "assignments", "source_hash": SA.read(self.repo)["source_hash"],
                                            "items": [{"engine": "sqlserver", "script_id": existing["script_id"],
                                                       "tier": "standard", "enabled": True}]})
        self.write(changes)
        self.register("mysql", False)
        config = self.gen.parse_config((self.repo / CONFIG).read_text(encoding="utf-8"), CONFIG)
        self.assertEqual(config["sqlserver"][existing["script_id"]], {"tier": "standard", "enabled": True})
        self.assertTrue(config["mysql"])


class TestMySQLGenerated(_Repo):
    def test_generated_output_equals_converter_and_other_tiers_unchanged(self):
        before = {t: (self.repo / (MYSQL_GENERATED % t)).read_bytes() for t in TIERS}
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.setUp()
                tier = CASES["mysql"]["tier"]
                changes, _, _ = self.register("mysql", enabled)
                generated = MYSQL_GENERATED % tier
                if enabled:
                    self.assertIn(generated, changes)
                    self.assertIs(changes[generated].get("generated"), True)
                planned = {p: c["after_text"] for p, c in changes.items() if p.startswith("custom-metrics/mysql/sql-exporter/")}
                _run(self.repo, self.repo / "scripts/convert-mysql-collectors.py")
                for t in TIERS:
                    rel = MYSQL_GENERATED % t
                    actual = (self.repo / rel).read_bytes()
                    if rel in planned:
                        self.assertEqual(planned[rel].encode("utf-8"), actual, "plan == converter output")
                    else:
                        self.assertEqual(actual, before[t], rel)
                text = (self.repo / generated).read_text(encoding="utf-8")
                self.assertEqual(exposed(CASES["mysql"]["name"], text), enabled)
                if enabled:
                    self.assertIn("%s_reg_value" % CASES["mysql"]["name"], text)


class TestOracleVariants(_Repo):
    def test_official_and_community_are_handled_explicitly(self):
        tier = CASES["oracle"]["tier"]
        changes, _, _ = self.register("oracle", True)
        official = self.source("oracle", tier)[0]
        community = self.source("oracle", tier, "community")[0]
        added = self.assert_registered_unit("oracle", tier, changes[official])
        self.assertTrue(exposed(CASES["oracle"]["name"], self.generator_units("oracle", tier)))
        self.assertIn(community, changes, "official and community copies both receive the new context")
        community_added = self.assert_registered_unit("oracle", tier, changes[community], "community")
        self.assertEqual(community_added, added, "same context in official and community")
        self.assertTrue(exposed(CASES["oracle"]["name"], self.generator_units("oracle", tier, "community")))
        for other in TIERS:
            if other != tier:
                for variant in ("official", "community"):
                    rel = self.source("oracle", other, variant)[0]
                    self.assertEqual((self.repo / rel).read_bytes(), (REPO / rel).read_bytes(), rel)


class TestRejections(_Repo):
    def test_duplicate_existing_and_cross_tier_names(self):
        self.write(self.plan(self.payload("mysql"))[0])
        self.rejected(self.payload("mysql"), "same name twice")
        self.rejected(self.payload("mysql", tier="deep"), "same name in another tier")
        for engine in ENGINES:
            rel, fmt = self.source(engine, "realtime")
            existing = self.names(fmt, (self.repo / rel).read_text(encoding="utf-8"), rel)[0]
            for tier in TIERS:
                self.rejected(self.payload(engine, name=existing, tier=tier), (engine, existing, tier))

    def test_duplicate_emitted_metric_names(self):
        realtime = yaml.safe_load_all((self.repo / "custom-metrics/mysql/realtime.yaml").read_text(encoding="utf-8"))
        blocks = {k: v for doc in realtime if doc for k, v in doc.items()}
        self.assertIn("active_sessions", [next(iter(x)) for x in blocks["mysql_rt_active_sessions_total"]["metrics"]])
        self.rejected(self.payload("mysql", name="mysql_rt_active_sessions",
                                   query="SELECT COUNT(*) AS total_active_sessions FROM performance_schema.threads",
                                   metrics=[m("total_active_sessions", "GAUGE")]),
                      "emitted name collides with existing block metric")
        self.write(self.plan(self.payload("mysql", name="aki_foo_bar", query="SELECT 1 AS value",
                                          metrics=[m("value", "GAUGE")]))[0])
        self.rejected(self.payload("mysql", name="aki_foo", query="SELECT 1 AS bar_value",
                                   metrics=[m("bar_value", "GAUGE")]),
                      "aki_foo + bar_value == aki_foo_bar + value")
        self.rejected(self.payload("mysql", name="aki_foo", tier="deep", query="SELECT 1 AS bar_value",
                                   metrics=[m("bar_value", "GAUGE")]), "cross tier emitted collision")
        self.rejected(self.payload("mysql", name="aki_dup_cols", query="SELECT 1 AS a, 2 AS a",
                                   metrics=[m("a", "GAUGE"), m("a", "COUNTER")]), "duplicate columns")

    def test_invalid_sql(self):
        bad = [
            "INSERT INTO t VALUES (1)", "DELETE FROM t", "UPDATE t SET a = 1", "DROP TABLE t",
            "SELECT 1 AS reg_value; SELECT 2 AS reg_name", "SELECT 1 AS reg_value; DROP TABLE t",
            "SHOW GLOBAL STATUS", "EXPLAIN SELECT 1", "SET GLOBAL max_connections = 1",
            "SELECT SLEEP(10) AS reg_value", "SELECT 1 AS reg_value INTO OUTFILE '/tmp/x'",
            "SELECT /*! 1 */ AS reg_value", "", "   ", "-- only comment", "SELECT 1 AS reg_value\x00",
            "CALL p()", "WITH x AS (DELETE FROM t RETURNING 1) SELECT 1 AS reg_value",
        ]
        for sql in bad:
            self.rejected(self.payload("mysql", query=sql), sql)
        for sql in ("SELECT pg_terminate_backend(pid) AS reg_commits, datname AS reg_db FROM pg_stat_activity",
                    "SELECT FROM WHERE AS reg_commits", "SELECT $$x$$ AS reg_db, 1 AS reg_commits",
                    "SELECT pg_read_file('/etc/passwd') AS reg_db, 1 AS reg_commits",
                    'SELECT passwd AS reg_commits, datname AS reg_db FROM "pg_shadow"',
                    'SELECT rolpassword AS reg_commits, datname AS reg_db FROM pg_catalog."pg_authid"'):
            self.rejected(self.payload("postgresql", query=sql), sql)
        self.rejected(self.payload("sqlserver", query="SELECT 1 AS reg_sessions, 'a' AS reg_status; EXEC xp_cmdshell 'dir'"))
        self.rejected(self.payload("oracle", query="SELECT UTL_HTTP.REQUEST('http://x') AS reg_class, 1 AS reg_waiting FROM dual"))
        self.rejected(self.payload("mysql", query="".join(("SELECT 1 AS reg_value FROM t WHERE x IN (",
                                                         ",".join(["1"] * 12000), ")"))), "query too long")

    def test_invalid_names_columns_metrics_and_types(self):
        for name in ("", "1abc", "a-b", "a b", "../x", "x/y", "a" * 51, "a:b", "a.b", "é", None, 5, ["a"],
                     "aki_name\n", "aki_name\r\n", " aki_name", "Aki_name", "AKI"):
            self.rejected(self.payload("mysql", name=name), repr(name))
        for column in ("a" * 65, "1col", "a-b", "", None, "reg value", "reg_value\n", "Reg_value", "reg_value "):
            self.rejected(self.payload("mysql", query="SELECT 1 AS reg_value",
                                       metrics=[m(column, "GAUGE"), m("reg_value", "GAUGE")]), repr(column))
        metrics_cases = [
            [], None, "reg_value", [m("reg_name", "LABEL")], [m("reg_value", "HISTOGRAM")],
            [m("reg_value", "DISCARD")], [m("reg_value", "gauge2")], [m("reg_value", None)],
            [{"column": "reg_value", "usage": "GAUGE"}], [{**m("reg_value", "GAUGE"), "metric_name": "x"}],
            [m("reg_value", "GAUGE", None)], [m("reg_value", "GAUGE", 5)], ["reg_value"], [["reg_value", "GAUGE"]],
            [m("c%02d" % i, "GAUGE") for i in range(17)], [m("reg_value", "GAUGE", "d" * 201)],
        ]
        for metrics in metrics_cases:
            self.rejected(self.payload("mysql", metrics=metrics), repr(metrics)[:120])
        for field, values in {"engine": ("redis", "dynamodb", "MySQL", "../mysql", "", None, 1, ["mysql"]),
                              "tier": ("hourly", "Standard", "", None, 1, ["standard"]),
                              "enabled": ("true", 1, 0, None, "false"),
                              "query": (None, 1, ["SELECT 1"], {"sql": "SELECT 1"}),
                              "source_hash": ("", None, 1, "0" * 64)}.items():
            for value in values:
                self.rejected(self.payload("mysql", **{field: value}), "%s=%r" % (field, value))
        for missing in ("engine", "tier", "name", "query", "metrics", "enabled", "source_hash"):
            doc = self.payload("mysql")
            doc.pop(missing)
            self.rejected(doc, "missing %s" % missing)
        for extra in ({"path": "custom-metrics/mysql/standard.yaml"}, {"file": "../../x.yaml"},
                      {"command": "rm -rf /"}, {"content": "x: 1"}, {"variant": "community"}, {"id": "x"}):
            self.rejected({**self.payload("mysql"), **extra}, repr(extra))
        for doc in (None, [], "x", 1):
            with self.assertRaises(REJECTED):
                SR.plan(self.repo, doc)

    def test_limits_accepted_at_boundary(self):
        name = "a" + "b" * 49
        column = "c" * 64
        files, _ = self.plan(self.payload("mysql", name=name, query="SELECT 1 AS %s, 'x' AS reg_name" % column,
                                          metrics=[m(column, "GAUGE"), m("reg_name", "LABEL")]))
        self.assertTrue(files)
        files, _ = self.plan(self.payload("mysql", metrics=[m("reg_name", "LABEL"), m("reg_value", "GAUGE", "d" * 200)]))
        self.assertTrue(files)
        cols = [m("c%02d" % i, "GAUGE") for i in range(16)]
        files, _ = self.plan(self.payload("mysql", name="aki_sixteen", metrics=cols,
                                          query="SELECT " + ", ".join("%d AS c%02d" % (i, i) for i in range(16))))
        self.assertTrue(files)

    def test_unsupported_engine_rows_are_not_registrable(self):
        for row in SR.read(self.repo)["engines"]:
            if not row["supported"]:
                self.rejected(self.payload("mysql", engine=row["engine"]), row["engine"])


class TestManualOverlay(_Repo):
    def test_noncanonical_manual_overlay_blocks_disabled_registration_without_rewrite(self):
        existing = next(i for i in SA.read(self.repo)["items"] if i["engine"] == "sqlserver" and i["supported"]
                        and i["source_tier"] == "deep")
        manual = ("# manual note kept by operators\nversion: 1\nengines:\n  sqlserver:\n    %s:\n"
                  "      tier: standard   # moved by hand\n      enabled: true\n" % existing["script_id"])
        self.gen.parse_config(manual, CONFIG)
        (self.repo / CONFIG).write_text(manual, encoding="utf-8", newline="\n")
        self.rejected(self.payload("mysql", enabled=False), "commented manual overlay must not be rewritten")
        self.assertEqual((self.repo / CONFIG).read_text(encoding="utf-8"), manual)
        self.assertEqual([i for i in SA.read(self.repo)["items"] if i["label"].startswith(CASES["mysql"]["name"])], [])


class TestStaleSources(_Repo):
    def test_stale_hash_after_source_or_generator_change(self):
        for rel in (self.source("mysql", "standard")[0], self.source("oracle", "deep", "community")[0],
                    GENERATOR, "scripts/convert-mysql-collectors.py"):
            with self.subTest(rel=rel):
                self.setUp()
                doc = self.payload("mysql")
                path = self.repo / rel
                path.write_bytes(path.read_bytes() + b"\n# changed after read\n")
                self.rejected(doc, rel)

    def test_plan_is_deterministic_for_unchanged_sources(self):
        doc = self.payload("sqlserver")
        first, second = SR.plan(self.repo, doc), SR.plan(self.repo, doc)
        self.assertEqual([(f["path"], f["after_text"]) for f in first[0]],
                         [(f["path"], f["after_text"]) for f in second[0]])
        self.assertEqual(first[2], second[2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
