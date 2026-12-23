"""PostgreSQL 수집기가 서버의 모든 데이터베이스에서 테이블 지표를 낸다.

수집기(postgres_exporter v0.16.0)는 서버의 모든 데이터베이스에 접속하지만 (PG_EXPORTER_AUTO_DISCOVER_DATABASES),
내장 테이블 통계(pg_stat_user_tables_*)는 접속 주소의 데이터베이스(postgres) 하나에서만 냈고, 우리 테이블 쿼리
여럿도 `master: true` 로 그 데이터베이스에 묶여 있었다. 업무 테이블은 보통 다른 데이터베이스에 있다.

  - 내장 수집기를 끄고, 이름 · 종류 · 라벨 · 설명이 같은 쿼리(pg_stat_user_tables)를 데이터베이스마다 실행한다
  - 묶여 있던 테이블 단위 쿼리 아홉 개를 데이터베이스마다 실행하고 database 라벨을 붙인다
"""
import json
import os
import functools
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

INSTALLER = Path(__file__).resolve().parents[2]
QUERIES = INSTALLER / "custom-metrics"

# postgres_exporter v0.16.0 collector/pg_stat_user_tables.go 의 지표: (이름, 종류, 설명). 설명은 글자 그대로여야 한다:
# 새 쿼리 파일이 먼저 반영되고 수집기 옵션이 아직 예전이면 두 출처가 같은 지표를 함께 내는데, 설명이나 종류가 다르면
# 수집기가 수집 전체를 오류로 돌려준다.
BUILT_IN = [
    ("seq_scan", "COUNTER", "Number of sequential scans initiated on this table"),
    ("seq_tup_read", "COUNTER", "Number of live rows fetched by sequential scans"),
    ("idx_scan", "COUNTER", "Number of index scans initiated on this table"),
    ("idx_tup_fetch", "COUNTER", "Number of live rows fetched by index scans"),
    ("n_tup_ins", "COUNTER", "Number of rows inserted"),
    ("n_tup_upd", "COUNTER", "Number of rows updated"),
    ("n_tup_del", "COUNTER", "Number of rows deleted"),
    ("n_tup_hot_upd", "COUNTER", "Number of rows HOT updated (i.e., with no separate index update required)"),
    ("n_live_tup", "GAUGE", "Estimated number of live rows"),
    ("n_dead_tup", "GAUGE", "Estimated number of dead rows"),
    ("n_mod_since_analyze", "GAUGE", "Estimated number of rows changed since last analyze"),
    ("last_vacuum", "GAUGE", "Last time at which this table was manually vacuumed (not counting VACUUM FULL)"),
    ("last_autovacuum", "GAUGE", "Last time at which this table was vacuumed by the autovacuum daemon"),
    ("last_analyze", "GAUGE", "Last time at which this table was manually analyzed"),
    ("last_autoanalyze", "GAUGE", "Last time at which this table was analyzed by the autovacuum daemon"),
    ("vacuum_count", "COUNTER", "Number of times this table has been manually vacuumed (not counting VACUUM FULL)"),
    ("autovacuum_count", "COUNTER", "Number of times this table has been vacuumed by the autovacuum daemon"),
    ("analyze_count", "COUNTER", "Number of times this table has been manually analyzed"),
    ("autoanalyze_count", "COUNTER", "Number of times this table has been analyzed by the autovacuum daemon"),
    ("size_bytes", "GAUGE", "Total disk space used by this table, in bytes, including all indexes and TOAST data"),
]
UNPINNED = {
    "postgresql/standard.yaml": ["pg_std_table_scan_stats", "pg_std_hot_update_ratio", "pg_std_toast_dead_tuples"],
    "postgresql/deep.yaml": ["pg_deep_table_bloat", "pg_deep_index_bloat", "pg_deep_unused_indexes", "pg_deep_table_xid_age",
                             "pg_deep_autovacuum_progress", "pg_deep_toast_analysis"],
}
# 이 지표를 쓰는 곳 (이름을 바꾸지 않았으므로 그대로 동작해야 한다)
USED = ("n_dead_tup", "n_live_tup", "seq_scan", "seq_tup_read", "last_autovacuum", "autovacuum_count", "n_tup_upd", "n_tup_del")

def _run(argv, **kwargs):
    """Run argv without a shell; refuses non-list argv and shell=True."""
    if not isinstance(argv, (list, tuple)) or not argv or kwargs.get("shell"):
        raise ValueError("argv must be a non-empty list and shell must stay False")
    return functools.partial(subprocess.run, **kwargs)(list(argv))


def blocks(relative):
    """쿼리 파일의 블록들 (문서가 여럿인 파일도 있다: 하나로 합친다)."""
    merged = {}
    for doc in yaml.safe_load_all((QUERIES / relative).read_text(encoding="utf-8")):
        merged.update(doc or {})
    return merged


def columns(block):
    return [(name, meta["usage"], meta["description"]) for item in block["metrics"] for name, meta in item.items()]


def built(tiers):
    """배포가 등급마다 만드는 쿼리 파일 (scripts/build-pg-queries.py --tiers …)."""
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "queries.yaml"
        done = _run([sys.executable, str(INSTALLER / "scripts" / "build-pg-queries.py"), str(out), "--tiers", tiers],
                              capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        if done.returncode:
            raise AssertionError(done.stdout + done.stderr)
        return yaml.safe_load(out.read_text(encoding="utf-8"))


class TableStatisticsFromEveryDatabase(unittest.TestCase):
    def setUp(self):
        self.block = blocks("postgresql-custom-queries.yaml")["pg_stat_user_tables"]

    def test_the_query_emits_the_metrics_of_the_built_in_collector_under_the_same_names(self):
        found = columns(self.block)
        self.assertEqual([c[:2] for c in found[:3]], [("datname", "LABEL"), ("schemaname", "LABEL"), ("relname", "LABEL")])
        self.assertEqual(found[3:], BUILT_IN)
        for name in USED:
            self.assertIn(name, [c[0] for c in found])

    def test_it_runs_in_every_database_and_says_which_one(self):
        self.assertIs(self.block["master"], False)
        query = self.block["query"]
        self.assertIn("current_database() AS datname", query)
        self.assertIn("FROM pg_stat_user_tables", query)
        self.assertNotIn(";", query)

    def test_values_follow_the_built_in_collector_and_tables_are_capped_per_database(self):
        query = self.block["query"]
        for stamp in ("last_vacuum", "last_autovacuum", "last_analyze", "last_autoanalyze"):
            self.assertIn(f"COALESCE(EXTRACT(EPOCH FROM {stamp})::bigint, 0) AS {stamp}", query)       # 유닉스 초, 없으면 0
        self.assertIn("pg_total_relation_size(relid) AS size_bytes", query)
        self.assertRegex(query, r"ORDER BY \(COALESCE\(n_live_tup, 0\) \+ COALESCE\(n_dead_tup, 0\)\) DESC, relid\s+LIMIT 500\s*$")

    def test_every_grade_gets_it(self):
        for tiers in ("", "realtime", "realtime,standard", "realtime,standard,deep"):
            block = built(tiers).get("pg_stat_user_tables")
            self.assertIsNotNone(block, f"tiers={tiers!r}")
            self.assertIs(block["master"], False)
            self.assertNotIn("cache_seconds", block, f"tiers={tiers!r}")          # 매 수집마다 (내장 수집기와 같다)

    def test_both_collector_definitions_switch_the_built_in_collector_off_and_keep_visiting_every_database(self):
        for relative in ("deploy.sh", "auto-discovery/templates/postgresql-exporter-template.yaml"):
            text = (INSTALLER / relative).read_text(encoding="utf-8")
            self.assertEqual(text.count('- "--no-collector.stat_user_tables"'), 1, relative)
            self.assertRegex(text, r'PG_EXPORTER_AUTO_DISCOVER_DATABASES\s*\n\s*value: "true"', relative)
            self.assertIn('value: "rdsadmin,template0,template1"', text, relative)
            self.assertIn("--extend.query-path=/etc/postgres-exporter/queries.yaml", text, relative)

    def test_the_publish_contract_knows_the_new_query(self):
        contract = json.loads((QUERIES / "postgresql" / "publish-contract.json").read_text(encoding="utf-8"))
        self.assertEqual(contract["source_of"]["pg_stat_user_tables"], "postgresql-custom-queries.yaml")
        self.assertEqual(set(contract["spec_hashes"]), set(contract["sql_hashes"]))
        self.assertEqual(set(contract["spec_hashes"]), set(contract["source_of"]))


class TableQueriesNoLongerPinnedToTheFirstDatabase(unittest.TestCase):
    def test_nine_table_queries_run_in_every_database_with_a_database_label(self):
        for relative, names in UNPINNED.items():
            doc = blocks(relative)
            for name in names:
                block = doc[name]
                self.assertIs(block["master"], False, name)
                self.assertEqual(columns(block)[0][:2], ("database", "LABEL"), name)
                self.assertTrue(block["query"].startswith("SELECT current_database() AS database, q.*\nFROM ("), name)
                self.assertTrue(block["query"].rstrip().endswith(") q"), name)

    def test_every_query_that_runs_per_database_has_a_label_that_tells_the_databases_apart(self):
        """master: false 인데 데이터베이스 라벨이 없으면 데이터베이스마다 같은 라벨의 시계열이 겹쳐 수집이 깨진다."""
        for relative in ("postgresql-custom-queries.yaml", "postgresql-nonaws-custom-queries.yaml", "postgresql/realtime.yaml",
                         "postgresql/standard.yaml", "postgresql/deep.yaml"):
            for name, block in blocks(relative).items():
                if isinstance(block, dict) and block.get("master") is False:
                    labels = [c[0] for c in columns(block) if c[1] == "LABEL"]
                    self.assertTrue({"database", "datname"} & set(labels), f"{relative}:{name} labels={labels}")
                    self.assertIn("current_database()", block["query"], f"{relative}:{name}")

    def test_the_built_file_carries_them_per_database(self):
        gold = built("realtime,standard,deep")
        for names in UNPINNED.values():
            for name in names:
                self.assertIs(gold[name]["master"], False, name)


if __name__ == "__main__":
    unittest.main()
