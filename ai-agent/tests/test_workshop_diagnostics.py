"""
Unit tests for tools/workshop_diagnostic_tools.py — Workshop 추가 케이스 11~14 진단.

실 DB / 실 AWS 접속 없음. psycopg2 / pymysql / boto3 / strands 는 스텁이고, 커서는
"실행된 SQL 문자열 -> 반환 행" 규칙으로 디스패치하는 가짜 커서다. 따라서 이 테스트는
이 저장소 자신의 로직(canonical 정의 로딩, fail-closed 상태, 역할 분류, 판정 레벨,
마스킹, 읽기 전용 보장)만 검증한다. 수집 SQL 이 실제 서버에서 올바른 값을 돌려주는지는
여기서 검증되지 않는다.

Covered:
  1. 카탈로그: 8개 케이스(mysql/postgresql x 11~14)가 모두 등록되고 디스패치된다.
  2. 등록 경계: 지원하지 않는 조합은 UNSUPPORTED, 대상 미결속/엔진 불일치는 BLOCKED.
  3. canonical 정의 로딩: custom-metrics/ 의 MySQL 수집기 5종이 실제로 로드되고
     _validate_mysql_read_sql 를 통과한다 (SQL 리터럴 안의 'UPDATE'/'lock' 때문에
     거부되지 않는다 — 이 회귀가 전체 수집기를 막았다).
  4. fail-closed: 정의 디렉터리가 없으면 sql=None + UNAVAILABLE 이고, 판정은
     '정상'이 아니라 UNKNOWN 이며 조치 제안이 비어 있다.
  5. 필수 소스 오류(권한 등)는 NOT_DETECTED_IN_SAMPLE 이 아니라 UNKNOWN.
  6. MySQL 11 탐지 + 격리수준 주석, 증거 SQL 리터럴 마스킹.
  7. MySQL 13: 중간 DDL 과 root 보유자 분류, MDL 자동 해소 경로 없음 명시.
  8. MySQL 14: root blocker 와 중간 고리 구분.
  9. PostgreSQL 12: 기본(opt-in 미지정) 호출은 NOT_RUN + UNKNOWN, 확장 미설치/권한 없음도 구분.
 10. PostgreSQL 14: 부모↔TOAST 대조를 못 읽으면 전역 합계를 테이블에 귀속하지 않는다.
 11. 행 상한(40) 초과 시 truncated=True.
 12. 읽기 전용: 어떤 경로에서도 쓰기/DDL/KILL 문을 실행하지 않는다.
"""

import os
import sys
import types
import unittest
from unittest.mock import patch

# --- 서드파티/런타임 의존 스텁 (이 테스트는 외부 접속을 하지 않는다) ------------------
for _mod_name in ("boto3", "strands"):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = types.ModuleType(_mod_name)
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

_pg = sys.modules.get("psycopg2") or types.ModuleType("psycopg2")
if not hasattr(_pg, "extensions"):
    _ext = types.ModuleType("psycopg2.extensions")
    _ext.connection = type("_Conn", (), {})
    _pg.extensions = _ext
    sys.modules["psycopg2.extensions"] = _ext
if not hasattr(_pg, "extras"):
    _extras = types.ModuleType("psycopg2.extras")
    _extras.RealDictCursor = object
    _pg.extras = _extras
    sys.modules["psycopg2.extras"] = _extras
if not hasattr(_pg, "sql"):
    _sqlmod = types.ModuleType("psycopg2.sql")
    for _attr in ("SQL", "Identifier", "Composed", "Literal"):
        setattr(_sqlmod, _attr, object)
    _pg.sql = _sqlmod
    sys.modules["psycopg2.sql"] = _sqlmod
if not hasattr(_pg, "Error"):
    _pg.Error = type("Error", (Exception,), {})
if not hasattr(_pg, "connect"):
    _pg.connect = lambda *a, **kw: None
sys.modules["psycopg2"] = _pg

_my = sys.modules.get("pymysql") or types.ModuleType("pymysql")
if not hasattr(_my, "cursors"):
    _my.cursors = types.SimpleNamespace(DictCursor=object)
if not hasattr(_my, "err"):
    _my.err = types.SimpleNamespace(OperationalError=type("OperationalError", (Exception,), {}))
if not hasattr(_my, "connect"):
    _my.connect = lambda *a, **kw: None
sys.modules["pymysql"] = _my

_AI_AGENT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _AI_AGENT_ROOT not in sys.path:
    sys.path.insert(0, _AI_AGENT_ROOT)

from tools import workshop_diagnostic_tools as w  # noqa: E402


# --- 가짜 커서/연결 ----------------------------------------------------------------
class FakeCursor:
    """실행된 SQL 원문을 키로 하는 디스패치 커서. 등록되지 않은 SQL 은 빈 결과."""

    def __init__(self, rows_by_sql=None, errors_by_sql=None):
        self.rows_by_sql = dict(rows_by_sql or {})
        self.errors_by_sql = dict(errors_by_sql or {})
        self.executed = []
        self._rows = []

    def execute(self, sql_text, params=None):
        self.executed.append((sql_text, params))
        if sql_text in self.errors_by_sql:
            self._rows = []
            raise self.errors_by_sql[sql_text]
        self._rows = self.rows_by_sql.get(sql_text, [])

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self, *args, **kwargs):
        return self._cursor

    def close(self):
        pass


BOUND_MYSQL = {"db_identifier": "wk-mysql-1", "engine": "aurora-mysql",
               "grade": "silver", "incident_id": "INC-1"}
BOUND_PG = {"db_identifier": "wk-pg-1", "engine": "aurora-postgresql",
            "grade": "silver", "incident_id": "INC-2"}

# 허용되는 선행 키워드. SET statement_timeout 은 세션 한정 읽기 보호 설정이므로 허용한다.
# (칼럼명 last_vacuum 처럼 본문에 나타나는 단어가 아니라 '문장의 첫 키워드'로 판정한다.)
ALLOWED_PREFIXES = ("SELECT", "WITH", "SHOW", "SET STATEMENT_TIMEOUT")


def collector_sql(name):
    loaded = w.load_collector_query(name)
    return loaded["sql"], loaded["status"]


def run_case(engine, case_id, cursor, bound, **kwargs):
    getter = "_get_mysql_connection" if engine == "mysql" else "_get_db_connection"
    with patch.object(w, "current_target", lambda: bound), \
         patch.object(w, getter, lambda *a, **kw: FakeConn(cursor)):
        return w.diagnose_workshop_case(engine, case_id, **kwargs)


def assert_no_writes(testcase, cursor):
    """실행된 모든 문장이 단일 읽기 문장인지 확인한다 (쓰기/DDL/다중문장 금지)."""
    for sql_text, _params in cursor.executed:
        normalized = " ".join(str(sql_text).upper().split())
        testcase.assertTrue(normalized.startswith(ALLOWED_PREFIXES),
                            "읽기 문장이 아닌 실행: {}".format(normalized[:120]))
        body = normalized.rstrip(";")
        testcase.assertNotIn(";", body,
                             "다중 문장 실행: {}".format(normalized[:120]))


class WorkshopCatalogTest(unittest.TestCase):
    def test_all_eight_cases_registered_and_dispatchable(self):
        catalog = w.list_workshop_diagnostic_cases()
        self.assertEqual(len(catalog["cases"]), 8)
        self.assertEqual(sorted(catalog["case_keys"]), sorted(w._CASE_RUNNERS))
        for engine in ("mysql", "postgresql"):
            for case_id in (11, 12, 13, 14):
                self.assertIn("{}-{}".format(engine, case_id), w._CASE_RUNNERS)
        # 노출되는 @tool 은 2개이며 그 2개로 8케이스를 모두 다룬다.
        self.assertEqual(list(catalog["registered_tools"]),
                         ["list_workshop_diagnostic_cases", "diagnose_workshop_case"])
        self.assertIn("실 DB", catalog["verification_status"])

    def test_unsupported_and_unbound_are_refused(self):
        with patch.object(w, "current_target", lambda: BOUND_MYSQL):
            self.assertEqual(w.diagnose_workshop_case("mysql", 7)["status"], "UNSUPPORTED")
        with patch.object(w, "current_target", lambda: None):
            self.assertEqual(w.diagnose_workshop_case("mysql", 11)["status"], "BLOCKED")
        with patch.object(w, "current_target", lambda: BOUND_PG):
            self.assertEqual(w.diagnose_workshop_case("mysql", 11)["status"], "BLOCKED")

    def test_invalid_scope_identifier_is_rejected_before_connecting(self):
        with patch.object(w, "current_target", lambda: BOUND_PG):
            out = w.diagnose_workshop_case("postgresql", 14, schema="public; DROP TABLE t")
        self.assertEqual(out["status"], "REJECTED")
        self.assertIn("invalid_schema", out["reason"])


class CollectorLoadingTest(unittest.TestCase):
    """canonical 정의는 이 모듈에 복제되지 않고 custom-metrics/ 에서 읽힌다."""

    MYSQL_COLLECTORS = ("mysql_std_scan_overhead_locks", "mysql_std_statement_attrib_by_user",
                        "mysql_std_mdl_contention_by_type", "mysql_rt_metadata_lock_pending",
                        "mysql_rt_lock_wait_edges")

    def test_mysql_collectors_load_and_pass_read_only_validation(self):
        for name in self.MYSQL_COLLECTORS:
            sql_text, status = collector_sql(name)
            self.assertEqual(status, "OK", "{} 로드 실패: {}".format(name, status))
            self.assertTrue(sql_text.strip().upper().startswith("SELECT"))

    def test_sql_text_literals_do_not_trigger_forbidden_keyword_scan(self):
        """리터럴/별칭 안의 'UPDATE'·'lock' 때문에 읽기 쿼리가 거부되면 안 된다."""
        sql_text = ("SELECT /*+ MAX_EXECUTION_TIME(15000) */ COUNT(*) AS lock_count "
                    "FROM performance_schema.metadata_locks "
                    "WHERE LOCK_STATUS = 'PENDING' AND x LIKE 'UPDATE%' AND y = 'delete from t'")
        self.assertTrue(w._validate_mysql_read_sql(sql_text)["safe"])

    def test_actual_write_statement_is_still_rejected(self):
        for bad in ("UPDATE t SET a = 1", "SELECT 1; DROP TABLE t",
                    "SELECT * FROM t FOR UPDATE", "DELETE FROM t"):
            self.assertFalse(w._validate_mysql_read_sql(bad)["safe"], bad)

    def test_missing_custom_metrics_dir_fails_closed(self):
        missing = os.path.join(_AI_AGENT_ROOT, "__no_such_custom_metrics__")
        with patch.dict(os.environ, {w.CUSTOM_METRICS_DIR_ENV: missing}):
            loaded = w.load_collector_query("mysql_rt_lock_wait_edges")
        self.assertIsNone(loaded["sql"])
        self.assertTrue(loaded["status"].startswith("UNAVAILABLE: collector_file_missing"))
        self.assertIn("custom-metrics", loaded["prerequisite"])

    def test_unregistered_collector_is_not_silently_empty(self):
        loaded = w.load_collector_query("no_such_collector")
        self.assertIsNone(loaded["sql"])
        self.assertEqual(loaded["status"], "UNAVAILABLE: collector_not_registered")

    def test_validator_rejection_blocks_sql_use(self):
        with patch.object(w, "_validate_collector_sql",
                          lambda engine_dir, sql_text: {"safe": False, "reason": "stubbed_reject",
                                                        "validator": "stub"}):
            loaded = w.load_collector_query("mysql_rt_lock_wait_edges")
        self.assertIsNone(loaded["sql"])
        self.assertIn("stubbed_reject", loaded["status"])


class MysqlCaseTest(unittest.TestCase):
    def setUp(self):
        w._my12_baselines.clear()
        self.addCleanup(w._my12_baselines.clear)

    def test_case_11_detects_lock_amplification_and_masks_sql(self):
        canonical, status = collector_sql("mysql_std_scan_overhead_locks")
        self.assertEqual(status, "OK")
        cur = FakeCursor({
            canonical: [{"conn_id": 42, "state": "RUNNING", "rows_locked": 500000,
                         "rows_modified": 1, "scan_overhead_locks": 499999}],
            w._MY11_TRX_DETAIL: [{"conn_id": 42, "conn_user": "app", "conn_db": "shop",
                                  "rows_locked": 500000, "rows_modified": 1,
                                  "scan_overhead_locks": 499999, "lock_structs": 3,
                                  "trx_age_seconds": 120,
                                  "trx_isolation_level": "REPEATABLE READ",
                                  "observed_sql": "UPDATE orders SET s = 'x' WHERE memo = 'secret-value'"}],
        })
        out = run_case("mysql", 11, cur, BOUND_MYSQL)
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        ids = [f["id"] for f in out["findings"]]
        self.assertIn("MY11-SCAN-OVERHEAD", ids)
        self.assertIn("MY11-ISOLATION", ids)
        self.assertFalse(out["safety"]["performed_writes"])
        masked = out["raw_metrics"]["trx_detail"]["rows"][0]["observed_sql"]
        self.assertNotIn("secret-value", str(masked))
        assert_no_writes(self, cur)

    def test_case_11_required_source_error_is_unknown_not_healthy(self):
        canonical, _ = collector_sql("mysql_std_scan_overhead_locks")
        cur = FakeCursor(errors_by_sql={canonical: RuntimeError("access denied")})
        out = run_case("mysql", 11, cur, BOUND_MYSQL)
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertEqual(out["collection_status"], "UNKNOWN")
        self.assertIn("scan_overhead_locks", out["degraded_required_sources"])

    def test_case_12_reports_attribution_without_writes(self):
        # 계약 변경(2026-11-09 교정): 누적 카운터만 있는 첫 호출은 시간창 증거가 없으므로 UNKNOWN 이다.
        #   같은 대상의 두 번째 호출에서 증가가 관측돼야 DETECTED(두 호출 사이 증가 후보)가 된다.
        canonical, _ = collector_sql("mysql_std_statement_attrib_by_user")

        def cursor(batch_tmp_disk):
            return FakeCursor({
                canonical: [{"user_name": "batch", "tmp_disk_tables": batch_tmp_disk, "tmp_tables": 1000,
                             "no_index_used": 50, "select_full_join": 2, "rows_examined": 10 ** 7,
                             "statements": 40},
                            {"user_name": "web", "tmp_disk_tables": 0, "tmp_tables": 1000,
                             "no_index_used": 0, "select_full_join": 0, "rows_examined": 10 ** 4,
                             "statements": 40}],
                w._MY12_SESSION_VARS: [{"user_name": "batch", "tmp_table_size": 16777216,
                                        "max_heap_table_size": 16777216, "thread_count": 2}],
            })

        clock = iter([100.0, 160.0])
        with patch.object(w, "_my12_clock", lambda: next(clock)):
            cur = cursor(900)
            out = run_case("mysql", 12, cur, BOUND_MYSQL)
            self.assertEqual(out["verdict"]["level"], "UNKNOWN")
            self.assertFalse(out["action_plan"]["automatic_writes_performed"])
            assert_no_writes(self, cur)
            cur2 = cursor(950)
            out2 = run_case("mysql", 12, cur2, BOUND_MYSQL)
        self.assertEqual(out2["verdict"]["level"], "DETECTED")
        self.assertFalse(out2["action_plan"]["automatic_writes_performed"])
        assert_no_writes(self, cur2)

    def test_case_13_separates_middle_ddl_from_root_holder(self):
        pending_sql, _ = collector_sql("mysql_rt_metadata_lock_pending")
        by_type_sql, _ = collector_sql("mysql_std_mdl_contention_by_type")
        cur = FakeCursor({
            pending_sql: [{"pending_count": 3, "pending_objects": 1, "max_pending_seconds": 300}],
            by_type_sql: [{"lock_type": "EXCLUSIVE", "lock_status": "PENDING",
                           "lock_count": 1, "max_session_seconds": 300}],
            w._MY13_MDL_DETAIL: [
                # root: 먼저 SHARED 를 보유한 트랜잭션
                {"conn_id": 10, "conn_user": "app", "object_schema": "shop", "object_name": "orders",
                 "lock_type": "SHARED_READ", "lock_status": "GRANTED", "conn_state": "Sleep",
                 "conn_seconds": 900, "observed_sql": "SELECT * FROM orders WHERE id = 7"},
                # 중간 DDL: GRANTED SHARED_UPGRADABLE + PENDING EXCLUSIVE 를 동시에 가진다
                {"conn_id": 20, "conn_user": "ddl", "object_schema": "shop", "object_name": "orders",
                 "lock_type": "SHARED_UPGRADABLE", "lock_status": "GRANTED", "conn_state": "Query",
                 "conn_seconds": 300, "observed_sql": "ALTER TABLE orders ADD COLUMN c INT"},
                {"conn_id": 20, "conn_user": "ddl", "object_schema": "shop", "object_name": "orders",
                 "lock_type": "EXCLUSIVE", "lock_status": "PENDING", "conn_state": "Query",
                 "conn_seconds": 300, "observed_sql": "ALTER TABLE orders ADD COLUMN c INT"},
                # 뒤에서 막힌 평범한 읽기
                {"conn_id": 30, "conn_user": "web", "object_schema": "shop", "object_name": "orders",
                 "lock_type": "SHARED_READ", "lock_status": "PENDING", "conn_state": "Query",
                 "conn_seconds": 10, "observed_sql": "SELECT count(*) FROM orders"},
            ],
        })
        out = run_case("mysql", 13, cur, BOUND_MYSQL)
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        ids = [f["id"] for f in out["findings"]]
        for expected in ("MY13-MDL-PENDING", "MY13-MIDDLE-DDL", "MY13-ROOT-HOLDER",
                         "MY13-QUEUED-READERS"):
            self.assertIn(expected, ids)
        roles = out["mdl_role_summary"]
        self.assertEqual(roles["pending_ddl_middle"], 2)  # conn 20 의 두 행
        self.assertEqual(roles["root_holder_candidates"], 1)  # conn 10
        self.assertEqual(roles["queued_waiters"], 1)  # conn 30
        # MDL 은 자동 해소 경로가 없다는 사실이 계획에 남아야 한다.
        plan_text = str(out["action_plan"])
        self.assertIn("kill_blocking_query", plan_text)
        self.assertIn("skipped", plan_text)
        self.assertIn("ROLLBACK", plan_text)
        for step in out["action_plan"]["conditional"]:
            self.assertIsNone(step["tool"])  # 자동 실행 도구를 제시하지 않는다
        assert_no_writes(self, cur)

    def test_case_14_distinguishes_root_from_middle_link(self):
        canonical, _ = collector_sql("mysql_rt_lock_wait_edges")
        cur = FakeCursor({
            canonical: [{"edge_count": 2, "distinct_blockers": 2, "distinct_waiters": 2,
                         "chained_blockers": 1}],
            w._MY14_EDGE_DETAIL: [
                {"waiter_conn_id": 3, "blocker_conn_id": 2, "object_schema": "shop",
                 "object_name": "orders", "lock_type": "RECORD", "lock_mode": "X",
                 "wait_seconds": 30, "waiter_observed_sql": "UPDATE orders SET a = 1 WHERE id = 3",
                 "blocker_observed_sql": "UPDATE orders SET a = 1 WHERE id = 2"},
                {"waiter_conn_id": 2, "blocker_conn_id": 1, "object_schema": "shop",
                 "object_name": "orders", "lock_type": "RECORD", "lock_mode": "X",
                 "wait_seconds": 60, "waiter_observed_sql": "UPDATE orders SET a = 1 WHERE id = 2",
                 "blocker_observed_sql": "SELECT * FROM orders WHERE id = 1 FOR UPDATE"},
            ],
        })
        out = run_case("mysql", 14, cur, BOUND_MYSQL)
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        shape = out["lock_chain_shape"]
        self.assertEqual(shape["roots"], [1])
        self.assertEqual(shape["middles"], [2])
        self.assertGreaterEqual(shape["max_chain_depth"], 2)
        self.assertIn("MY14-CHAINED-BLOCKING", [f["id"] for f in out["findings"]])
        assert_no_writes(self, cur)

    def test_row_limit_marks_truncated(self):
        canonical, _ = collector_sql("mysql_rt_lock_wait_edges")
        rows = [{"waiter_conn_id": i, "blocker_conn_id": i + 1000} for i in range(w._ROW_LIMIT)]
        cur = FakeCursor({canonical: [{"edge_count": 40, "distinct_blockers": 40,
                                       "distinct_waiters": 40, "chained_blockers": 0}],
                          w._MY14_EDGE_DETAIL: rows})
        out = run_case("mysql", 14, cur, BOUND_MYSQL)
        self.assertTrue(out["raw_metrics"]["edge_detail"]["truncated"])
        self.assertEqual(out["raw_metrics"]["edge_detail"]["row_count"], w._ROW_LIMIT)


class PostgresCaseTest(unittest.TestCase):
    """PG canonical 정의 검증은 pglast 가 필요하다 — 검증기는 테스트에서 통과값으로 대체한다."""

    def setUp(self):
        self._patcher = patch.object(w, "validate_single_read_query",
                                     lambda sql_text, *a, **kw: {"safe": True,
                                                                 "reason": "test_stub"})
        self._patcher.start()
        w._yaml_cache.clear()
        self.addCleanup(self._patcher.stop)

    def test_case_12_default_call_is_opt_in_pending_not_healthy(self):
        cur = FakeCursor({
            w._PG12_PRECHECK: [{"installed_version": "1.5", "default_version": "1.5",
                                "function_present": True, "execute_privilege": True}],
            w._PG12_LOGICAL_CONTRAST: [{"schema_name": "public", "table_name": "t",
                                        "n_live_tup": 1000, "n_dead_tup": 10,
                                        "dead_pct_estimate": 1.0, "last_vacuum": None,
                                        "last_autovacuum": None, "heap_bytes": 8192000}],
        })
        out = run_case("postgresql", 12, cur, BOUND_PG)
        physical = out["raw_metrics"]["physical_space_pgstattuple"]
        self.assertEqual(physical["status"], "NOT_RUN: opt_in_required(include_physical_scan=True)")
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("physical_space_pgstattuple", out["degraded_required_sources"])
        self.assertNotIn(w.load_collector_query("pg_opt_pgstattuple_bloat")["sql"],
                         [sql for sql, _ in cur.executed])
        assert_no_writes(self, cur)

    def test_case_12_extension_absent_and_no_privilege_are_distinguished(self):
        absent = FakeCursor({w._PG12_PRECHECK: [{"installed_version": None,
                                                 "default_version": "1.5",
                                                 "function_present": False,
                                                 "execute_privilege": None}]})
        out = run_case("postgresql", 12, absent, BOUND_PG, include_physical_scan=True)
        self.assertEqual(out["raw_metrics"]["physical_space_pgstattuple"]["status"],
                         "UNAVAILABLE: pgstattuple_extension_not_installed")
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

        no_priv = FakeCursor({w._PG12_PRECHECK: [{"installed_version": "1.5",
                                                  "default_version": "1.5",
                                                  "function_present": True,
                                                  "execute_privilege": False}]})
        out2 = run_case("postgresql", 12, no_priv, BOUND_PG, include_physical_scan=True)
        self.assertEqual(out2["raw_metrics"]["physical_space_pgstattuple"]["status"],
                         "UNAVAILABLE: no_execute_privilege_on_pgstattuple")
        self.assertEqual(out2["verdict"]["level"], "UNKNOWN")

    def test_case_12_opt_in_runs_canonical_collector(self):
        canonical = w.load_collector_query("pg_opt_pgstattuple_bloat")["sql"]
        self.assertIsNotNone(canonical)
        anchor = "AND c.relpages BETWEEN 1 AND 131072"
        narrowed = canonical.replace(anchor, "AND n.nspname = 'workshop_12'\n"
                                     "        AND c.relname IN ('space_a', 'space_b')\n"
                                     "        " + anchor)
        self.assertNotEqual(narrowed, canonical)
        cur = FakeCursor({
            w._PG12_PRECHECK: [{"installed_version": "1.5", "default_version": "1.5",
                                "function_present": True, "execute_privilege": True}],
            w._PG12_LOGICAL_CONTRAST: [{"schema_name": "workshop_12", "table_name": "space_a",
                                        "n_live_tup": 1000, "n_dead_tup": 5,
                                        "dead_pct_estimate": 0.5, "heap_bytes": 8192000}],
            # 계약 변경: opt-in 실측 시 같은 두 fixture 의 논리 추정(_PG12_LOGICAL_FIXTURE)도 필수 소스다.
            w._PG12_LOGICAL_FIXTURE: [{"schema_name": "workshop_12", "table_name": "space_a",
                                       "n_live_tup": 1000, "n_dead_tup": 5, "dead_pct_estimate": 0.5},
                                      {"schema_name": "workshop_12", "table_name": "space_b",
                                       "n_live_tup": 1000, "n_dead_tup": 6, "dead_pct_estimate": 0.6}],
            narrowed: [{"schema_name": "workshop_12", "table_name": "space_a", "dead_tuple_percent": 42.0,
                        "free_percent": 30.0, "table_len": 8192000},
                       {"schema_name": "workshop_12", "table_name": "space_b", "dead_tuple_percent": 2.0,
                        "free_percent": 70.0, "table_len": 8192000}],
        })
        out = run_case("postgresql", 12, cur, BOUND_PG, include_physical_scan=True)
        physical = out["raw_metrics"]["physical_space_pgstattuple"]
        self.assertEqual(physical["status"], "OK")
        self.assertIn(narrowed, [sql for sql, _ in cur.executed])
        self.assertNotIn(canonical, [sql for sql, _ in cur.executed])
        self.assertEqual(physical["cache_seconds_in_definition"], 86400)
        self.assertNotEqual(out["verdict"]["level"], "UNKNOWN")
        assert_no_writes(self, cur)

    def test_case_12_missing_one_fixture_is_unknown_not_healthy(self):
        canonical = w.load_collector_query("pg_opt_pgstattuple_bloat")["sql"]
        anchor = "AND c.relpages BETWEEN 1 AND 131072"
        narrowed = canonical.replace(anchor, "AND n.nspname = 'workshop_12'\n"
                                     "        AND c.relname IN ('space_a', 'space_b')\n"
                                     "        " + anchor)
        cur = FakeCursor({
            w._PG12_PRECHECK: [{"installed_version": "1.5", "default_version": "1.5",
                                "function_present": True, "execute_privilege": True}],
            narrowed: [{"schema_name": "workshop_12", "table_name": "space_a",
                        "dead_tuple_percent": 3.0, "free_percent": 30.0}],
        })
        out = run_case("postgresql", 12, cur, BOUND_PG, include_physical_scan=True)
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertEqual(out["raw_metrics"]["physical_space_pgstattuple"]["status"],
                         "UNAVAILABLE: pg12_fixture_pair_incomplete")
        self.assertEqual(out["raw_metrics"]["physical_space_pgstattuple"]["missing_fixture_tables"],
                         [("workshop_12", "space_b")])
        assert_no_writes(self, cur)

    def test_case_14_does_not_attribute_dbwide_aggregate_without_pairs(self):
        canonical = w.load_collector_query("pg_std_toast_dead_tuples")["sql"]
        cur = FakeCursor(
            rows_by_sql={canonical: [{"toast_dead_tuples_total": 250000, "toast_relations": 12,
                                      "toast_relations_dead_gt_10k": 2, "toast_dead_pct_max": 61.2}]},
            errors_by_sql={w._PG14_TOAST_PAIRS: RuntimeError("permission denied for pg_class")},
        )
        out = run_case("postgresql", 14, cur, BOUND_PG)
        ids = [f["id"] for f in out["findings"]]
        self.assertIn("PG14-TOAST-DBWIDE", ids)
        self.assertIn("PG14-ATTRIBUTION-UNAVAILABLE", ids)
        self.assertNotIn("PG14-PARENT-CLEAN-TOAST-BLOATED", ids)
        self.assertEqual(out["collection_status"], "PARTIAL")
        assert_no_writes(self, cur)

    def test_case_14_attributes_bloat_when_pairs_available(self):
        canonical = w.load_collector_query("pg_std_toast_dead_tuples")["sql"]
        cur = FakeCursor({
            canonical: [{"toast_dead_tuples_total": 250000, "toast_relations": 12,
                         "toast_relations_dead_gt_10k": 2, "toast_dead_pct_max": 61.2}],
            # parent/toast_stats_present 는 교정된 대조 SQL 이 반환하는 열이다(없으면 unknown 으로 본다).
            w._PG14_TOAST_PAIRS: [{"parent_schema": "public", "parent_table": "docs",
                                   "parent_stats_present": True, "toast_stats_present": True,
                                   "parent_live_tup": 10000, "parent_dead_tup": 20,
                                   "parent_dead_pct": 0.2, "parent_reloptions": None,
                                   "toast_table": "pg_toast_12345", "toast_live_tup": 5000,
                                   "toast_dead_tup": 120000, "toast_dead_pct": 96.0,
                                   "toast_bytes": 1024000}],
        })
        out = run_case("postgresql", 14, cur, BOUND_PG)
        ids = [f["id"] for f in out["findings"]]
        self.assertIn("PG14-PARENT-CLEAN-TOAST-BLOATED", ids)
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        self.assertIn("public.docs", str(out["before_after_check"]["before"]))
        assert_no_writes(self, cur)

    def test_case_13_runs_and_never_offers_drop_index_tool(self):
        safety = w.load_collector_query("pg_deep_index_drop_safety")["sql"]
        scope = w.load_collector_query("pg_deep_index_drop_scope")["sql"]
        cur = FakeCursor({
            safety: [{"drop_verdict": "BLOCKED_CONSTRAINT", "index_count": 2},
                     {"drop_verdict": "REVIEW", "index_count": 1}],
            scope: [{"scanned_indexes": 3}],
            w._PG13_INDEX_DETAIL: [
                {"schema_name": "public", "table_name": "orders", "index_name": "orders_pkey",
                 "is_unique": True, "is_primary": True, "constraint_name": "orders_pkey",
                 "is_replica_identity": False, "is_partial": False, "is_valid": True,
                 "backs_constraint": True, "drop_verdict": "blocked",
                 "idx_scan": 0, "index_bytes": 8192},
                {"schema_name": "public", "table_name": "orders", "index_name": "orders_dup_idx",
                 "is_unique": False, "is_primary": False, "constraint_name": None,
                 "is_replica_identity": False, "is_partial": False, "is_valid": True,
                 "drop_verdict": "duplicate_candidate", "idx_scan": 0, "index_bytes": 8192,
                 "duplicate_of": "orders_other_idx"},
            ],
        })
        out = run_case("postgresql", 13, cur, BOUND_PG, schema="public", table="orders")
        self.assertIn(out["verdict"]["level"], ("DETECTED", "NOT_DETECTED_IN_SAMPLE"))
        self.assertIn("PG13-PROTECTED", [f["id"] for f in out["findings"]])
        tools_offered = [s.get("tool") for s in out["action_plan"]["conditional"]]
        self.assertNotIn("drop_index", tools_offered)
        assert_no_writes(self, cur)

    def test_case_11_reuses_existing_horizon_session_tool(self):
        horizon = w.load_collector_query("pg_std_vacuum_horizon")["sql"]
        cohort = w.load_collector_query("pg_std_vacuum_horizon_session_cohort")["sql"]
        cur = FakeCursor({
            horizon: [{"oldest_xmin_age": 50000, "xid_age_max": 50000}],
            cohort: [{"cohort": "xid_holder", "session_count": 2, "max_xact_seconds": 3600}],
        })
        with patch.object(w, "_reuse_horizon_session_tool",
                          lambda: {"origin": "reused_tool", "tool": "get_pg_vacuum_horizon_sessions",
                                   "status": "OK", "detail": {"collection_status": "OK",
                                                              "sessions": []}}):
            out = run_case("postgresql", 11, cur, BOUND_PG)
        self.assertIn(out["verdict"]["level"], ("DETECTED", "NOT_DETECTED_IN_SAMPLE", "UNKNOWN"))
        assert_no_writes(self, cur)


class ConnectionFailureTest(unittest.TestCase):
    def test_connection_failure_is_unknown_not_healthy(self):
        def boom(*a, **kw):
            raise RuntimeError("connect timeout")

        with patch.object(w, "current_target", lambda: BOUND_MYSQL), \
             patch.object(w, "_get_mysql_connection", boom):
            out = w.diagnose_workshop_case("mysql", 11)
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertEqual(out["collection_status"], "UNKNOWN")
        self.assertEqual(out["action_plan"]["conditional"], [])
        self.assertFalse(out["safety"]["performed_writes"])


if __name__ == "__main__":
    unittest.main()
