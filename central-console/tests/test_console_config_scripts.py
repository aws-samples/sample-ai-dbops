"""커스텀 쿼리(custom_scripts) 도메인 테스트. 원본 코퍼스 보존과 악성 SQL 거부를 함께 검증한다."""
import sys
import unittest
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
REPO = CONSOLE.parent
sys.path.insert(0, str(CONSOLE))

from dbops_console import custom_scripts as S  # noqa: E402
from dbops_console.collection import ConfigError  # noqa: E402

DENY = [
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity",
    'SELECT pg_catalog."pg_reload_conf"()',
    "SELECT set_config('work_mem','64MB',false)",
    "WITH x AS (SELECT pg_cancel_backend(1)) SELECT * FROM x",
    "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
    "SELECT 1; DROP TABLE t",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT dblink('host=x','SELECT 1')",
    "SELECT lo_import('/etc/passwd')",
    "SELECT pg_sleep(10)",
    "SELECT * FROM pg_authid",
    "SELECT pg_stat_reset()",
    "SELECT /*! SET GLOBAL max_connections=1 */ 1",
    "SELECT $$ DROP TABLE t $$",
]
ALLOW = [
    "SELECT count(*) AS value FROM pg_stat_activity",
    "EXPLAIN SELECT 1",
    "SELECT 'DROP TABLE t' AS label",
    "SELECT 1 -- ; DROP TABLE t",
]


class TestCatalog(unittest.TestCase):
    def setUp(self):
        self.rows = S.catalog(REPO)

    def test_rows_have_contract_fields(self):
        self.assertTrue(self.rows)
        for row in self.rows:
            for key in ("path", "engine", "tier", "format", "content", "sha256", "bytes",
                        "max_bytes", "editable", "validation_note"):
                self.assertIn(key, row)
            self.assertIn(row["engine"], S.ENGINES)

    def test_generated_and_lua_are_not_editable(self):
        for row in self.rows:
            if "sql-exporter" in row["path"] or row["path"].endswith(".lua"):
                self.assertFalse(row["editable"], row["path"])

    def test_every_editable_original_validates(self):
        checked = 0
        for row in self.rows:
            if not row["editable"]:
                continue
            S.validate(REPO, {"path": row["path"], "content": row["content"]})
            checked += 1
        self.assertGreater(checked, 0)

    def test_read_script_matches_catalog(self):
        row = next(item for item in self.rows if item["editable"])
        self.assertEqual(S.read_script(REPO, row["path"])["sha256"], row["sha256"])


class TestPathSafety(unittest.TestCase):
    def test_outside_catalog_rejected(self):
        for bad in ("../../etc/passwd", "/etc/passwd", "config.yaml",
                    "custom-metrics/../config.yaml", "custom-metrics/\x00x.yaml"):
            with self.assertRaises(ConfigError):
                S.read_script(REPO, bad)


class TestMaliciousSQL(unittest.TestCase):
    def test_denied_statements(self):
        for sql in DENY:
            with self.assertRaises(ConfigError, msg=sql):
                S.validate_sql(sql, "postgresql", "test", [])

    def test_allowed_statements(self):
        for sql in ALLOW:
            S.validate_sql(sql, "postgresql", "test", [])

    def test_masking_keeps_quoted_identifiers(self):
        masked = S.mask_sql('SELECT pg_catalog."pg_terminate_backend"(1)')
        self.assertIn("pg_terminate_backend", masked)

    def test_masking_hides_string_literals(self):
        masked = S.mask_sql("SELECT has_function_privilege('x','EXECUTE')")
        self.assertNotIn("EXECUTE", masked)


class TestBuildChanges(unittest.TestCase):
    def setUp(self):
        self.row = next(item for item in S.catalog(REPO) if item["editable"])

    def test_no_op_returns_empty(self):
        self.assertEqual(S.build_changes(REPO, {"path": self.row["path"],
                                                "content": self.row["content"]}), [])

    def test_change_carries_before_hash(self):
        changes = S.build_changes(REPO, {"path": self.row["path"],
                                         "content": self.row["content"] + "\n# review\n"})
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["before_sha256"], self.row["sha256"])
        self.assertEqual(changes[0]["path"], self.row["path"])

    def test_noneditable_rejected(self):
        blocked = next(item for item in S.catalog(REPO) if not item["editable"])
        with self.assertRaises(ConfigError):
            S.build_changes(REPO, {"path": blocked["path"], "content": blocked["content"]})

    def test_oversize_rejected(self):
        with self.assertRaises(ConfigError):
            S.validate(REPO, {"path": self.row["path"],
                              "content": "-- x\n" * (S.MAX_SCRIPT_BYTES // 2)})


if __name__ == "__main__":
    unittest.main()
