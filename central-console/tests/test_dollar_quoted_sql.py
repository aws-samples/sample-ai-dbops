"""PostgreSQL 달러 인용 본문은 읽기 전용 SQL 로 다시 검사한다 (2026-12-01 라이브: standard 주기 신규 등록 불가)."""
import unittest
from pathlib import Path

import yaml

from dbops_console import custom_scripts as CS
from dbops_console.collection import ConfigError

REPO = Path(__file__).resolve().parents[2]


class DollarQuotedSqlTests(unittest.TestCase):
    def test_shipped_standard_query_passes(self):
        doc = yaml.safe_load((REPO / "installer/custom-metrics/postgresql/standard.yaml").read_text(encoding="utf-8"))
        query = doc["pg_std_top_sql_by_time"]["query"]
        self.assertIn("$extension_query$", query)
        self.assertEqual(CS.validate_sql(query, "postgresql", "pg_std_top_sql_by_time", []), 1)

    def test_tagged_body_must_be_read_only(self):
        for sql in ("SELECT query_to_xml($q$ DELETE FROM t $q$, true, true, '')",
                    "SELECT query_to_xml($q$ SELECT pg_terminate_backend(pid) FROM pg_stat_activity $q$, true, true, '')"):
            with self.assertRaises(ConfigError):
                CS.validate_sql(sql, "postgresql", "t", [])

    def test_blocks_and_unterminated_quotes_are_refused(self):
        for sql in ("DO $$ BEGIN PERFORM pg_sleep(1); END $$", "SELECT $a$ x", "SELECT 1; $t$ x $t$"):
            with self.assertRaises(ConfigError):
                CS.validate_sql(sql, "postgresql", "t", [])

    def test_other_engines_still_refuse_dollar_quotes(self):
        with self.assertRaises(ConfigError):
            CS.validate_sql("SELECT $a$ x $a$", "mysql", "t", [])


if __name__ == "__main__":
    unittest.main()
