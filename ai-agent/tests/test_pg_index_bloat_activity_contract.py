"""
get_index_bloat / get_pg_stat_activity 인자계약 오프라인 단위 시험.

검증 근거: ai-agent/diagnostics/registry_manifest.json 의 postgresql.get_index_bloat,
postgresql.get_pg_stat_activity 파라미터 선언. registry.validate_arguments 는 **전달된
인자만** 돌려주므로(기본값을 주입하지 않는다) 기본값·상한·env 게이트는 함수 본문에도
있어야 한다. 그래서 직접 호출 경로와 registry dispatcher 경로를 모두 시험한다.

DB/AWS 접근 없음: psycopg2 연결은 SQL 문자열로 분기하는 스텁으로 대체하고, 실행된
SQL 목록을 그대로 단정한다. 따라서 이 시험이 보장하는 것은 이 저장소 코드의 분기·
상한·거부 논리이며, 실제 PostgreSQL 동작이나 실측 bloat 값은 아니다.

Covered:
  1. 기본 호출은 물리스캔 0회 — pgstatindex 를 한 번도 실행하지 않고, 실측 bloat/
     REINDEX 권고를 만들지 않는다(method=catalog_candidates, min_bloat_pct_applied=False).
  2. SQL 실행 순서: statement_timeout -> lock_timeout -> 카탈로그 조회 -> (opt-in 시) pgstatindex.
  3. 시간/잠금 상한이 인자값 그대로 서버측에 걸린다. 상한 초과 인자는 거부된다.
  4. 취소(fail-closed): statement_timeout 또는 lock_timeout 을 못 걸면 조회 자체를 하지 않는다.
  5. 확장 부재: pgstatindex 실패는 크기추정으로 조용히 폴백하지 않고 PARTIAL 상태로 남는다.
  6. 물리스캔 opt-in 이중 관문: AIOPS_PG_INDEX_PHYSICAL_SCAN_ENABLED=true + 호출 인자,
     단일 B-tree, 크기 예산 이내만 허용. 미충족은 BLOCKED 이고 연결조차 열지 않거나
     pgstatindex 를 실행하지 않는다.
  7. 거부 입력: bool 자리의 문자열, 범위 초과 정수, NaN/Inf, bool-as-int.
  8. get_pg_stat_activity(include_background) 범위 계약과 거부 입력.
  9. _jsonable 이 NaN/Inf/거대정수를 None 으로 만들어 엄격 JSON 직렬화를 깨지 않는다.
 10. registry dispatcher: opt-in 파라미터는 allow_opt_in 과 env 가 모두 있어야 통과한다.

범위 밖(이 시험이 보장하지 않는 것): tools/__init__.py 는 패키지 import 시 db_action_tools /
prometheus_tools 까지 즉시 끌어오므로(쓰기 도구, numpy, requests 의존) `tools` 패키지 전체
import 은 이 오프라인 계약시험의 대상이 아니다. 아래 dispatcher 시험은 registry 가 제공하는
importer 이음새로 manifest 가 가리키는 소스 파일만 해석한다.
"""

import datetime
import decimal
import json
import math
import os
import sys
import types
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.abspath(os.path.join(_HERE, ".."))

# --- 의존 모듈: 설치된 실모듈을 먼저 쓰고, 없을 때만 스텁으로 대체한다 --------------
# 조건 없이 sys.modules 에 빈 ModuleType 을 꽂으면, 같은 pytest 세션에서 실제
# security/psycopg2 를 import 하는 다른 시험이 'unknown location' ImportError 로 깨진다
# (test_diagnostic_registry 의 드라이버 import 시험이 mysql_diagnostic_tools 를 읽을 때
# 재현됨). 이 모듈에는 복원 훅이 없으므로, 애초에 실모듈을 가리지 않는 것이 격리 방법이다.
_AGENT_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if _AGENT_DIR not in sys.path:
    sys.path.insert(0, _AGENT_DIR)

try:
    import psycopg2  # noqa: F401
    import psycopg2.extensions  # noqa: F401
    import psycopg2.extras  # noqa: F401
except Exception:  # noqa: BLE001 — 드라이버 미설치 환경에서만 스텁으로 대체
    _pg = sys.modules.get("psycopg2") or types.ModuleType("psycopg2")
    sys.modules["psycopg2"] = _pg
    if not hasattr(_pg, "extensions"):
        _ext = types.ModuleType("psycopg2.extensions")

        class _Conn:  # only used as a type annotation in the module under test
            pass

        _ext.connection = _Conn
        _pg.extensions = _ext
        sys.modules["psycopg2.extensions"] = _ext
    if not hasattr(_pg, "extras"):
        _extras = types.ModuleType("psycopg2.extras")
        _extras.RealDictCursor = object
        _pg.extras = _extras
        sys.modules["psycopg2.extras"] = _extras
    if not hasattr(_pg, "connect"):
        _pg.connect = lambda *a, **kw: None
    if not hasattr(_pg, "Error"):
        _pg.Error = type("Error", (Exception,), {})

try:
    import boto3  # noqa: F401
except Exception:  # noqa: BLE001
    _b3 = sys.modules.get("boto3") or types.ModuleType("boto3")
    if not hasattr(_b3, "client"):  # 다른 시험이 boto3.client 를 patch 한다
        _b3.client = lambda *a, **kw: None
    sys.modules["boto3"] = _b3

# strands 는 이 환경에 설치되지 않는다(설치 금지). @tool 은 본문을 그대로 돌려주는 스텁.
if "strands" not in sys.modules:
    sys.modules["strands"] = types.ModuleType("strands")
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

try:
    import security.action_guard  # noqa: F401
    import security.sql_validator  # noqa: F401
except Exception:  # noqa: BLE001 — 실모듈을 읽을 수 없는 환경에서만 스텁
    for _pkg_name, _attrs in (
        ("security", []),
        ("security.sql_validator", ["check_sql_injection", "check_injection_patterns",
                                    "validate_identifier", "validate_identifier_mysql"]),
        ("security.action_guard", ["GuardError", "bind_target", "require_approval",
                                   "resolve_credential", "verify_connected_host"]),
    ):
        _m = sys.modules.get(_pkg_name) or types.ModuleType(_pkg_name)
        for _a in _attrs:
            if not hasattr(_m, _a):
                setattr(_m, _a, (lambda *a, **kw: None) if _a[0].islower()
                        else type(_a, (Exception,), {}))
        sys.modules[_pkg_name] = _m
        if "." in _pkg_name:  # keep `security.sql_validator` reachable as an attribute too
            _parent, _child = _pkg_name.rsplit(".", 1)
            setattr(sys.modules[_parent], _child, _m)

    # validate_single_read_query 는 {"safe": bool, "reason": str} 계약이므로 범용 None 스텁으로
    # 채우면 호출부에서 TypeError 가 된다. import 만 필요한 범위라 통과값을 준다.
    _sv = sys.modules["security.sql_validator"]
    if not hasattr(_sv, "validate_single_read_query"):
        _sv.validate_single_read_query = lambda sql, *a, **kw: {"safe": True, "reason": "test_stub"}

sys.path.insert(0, os.path.join(_AGENT_ROOT, "tools"))

import db_diagnostic_tools as ddt  # noqa: E402

NOW = datetime.datetime(2026, 11, 5, 3, 0, 0, tzinfo=datetime.timezone.utc)
ENV_FLAG = "AIOPS_PG_INDEX_PHYSICAL_SCAN_ENABLED"


def _index_row(oid=16384, size=1048577, am="btree", relkind="i", valid=True, ready=True):
    return {
        "schemaname": "public", "tablename": "orders", "index_name": "orders_pkey",
        "index_oid": oid, "table_oid": 16000, "dbid": 5,
        "index_size_bytes": size, "index_size": "1 MB",
        "idx_scan": 10, "idx_tup_read": 100, "idx_tup_fetch": 90,
        "access_method": am, "relkind": relkind,
        "indisvalid": valid, "indisready": ready,
        "observed_at": NOW,
    }


def _density_row(avg_leaf_density=55.0):
    return {
        "avg_leaf_density": avg_leaf_density, "leaf_fragmentation": 12.5,
        "leaf_pages": 100, "empty_pages": 1, "deleted_pages": 2,
        "observed_at": NOW,
    }


class _StubCursor:
    def __init__(self, state):
        self._state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._state["executed"].append((" ".join(sql.split()), params))
        self._state["last"] = sql
        for frag, exc in self._state["fail_on"]:
            if frag in sql:
                raise exc

    def fetchall(self):
        sql = self._state["last"]
        if "pgstatindex" in sql:
            return list(self._state["density"])
        if "pg_stat_user_indexes" in sql:
            return list(self._state["indexes"])
        if "pg_stat_activity" in sql:
            return list(self._state["sessions"])
        return []


class _StubConn:
    def __init__(self, state):
        self._state = state

    def cursor(self, cursor_factory=None):
        return _StubCursor(self._state)

    def close(self):
        self._state["closed"] = True


def _conn_factory(indexes=(), density=(), sessions=(), fail_on=()):
    state = {"executed": [], "last": "", "indexes": list(indexes),
             "density": list(density), "sessions": list(sessions),
             "fail_on": list(fail_on), "closed": False, "connections": 0}

    def factory(credential_type="readonly"):
        state["connections"] += 1
        return _StubConn(state)

    return state, factory


def _sql_only(state):
    return [sql for sql, _params in state["executed"]]


class IndexBloatDefaultPath(unittest.TestCase):
    def test_default_call_runs_no_physical_scan_and_claims_no_measured_bloat(self):
        state, factory = _conn_factory(indexes=[_index_row()])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_index_bloat()
        sqls = _sql_only(state)
        self.assertEqual(sqls[0], "SET statement_timeout = 2000")
        self.assertEqual(sqls[1], "SET lock_timeout = 250")
        self.assertIn("pg_stat_user_indexes", sqls[2])
        self.assertEqual(len(sqls), 3, sqls)
        self.assertEqual([s for s in sqls if "pgstatindex" in s], [])
        self.assertEqual(result["method"], "catalog_candidates")
        self.assertFalse(result["min_bloat_pct_applied"])
        self.assertEqual(result["physical_scan_status"], "NOT_REQUESTED")
        self.assertEqual(result["collection_status"], "OK")
        self.assertIsNone(result["reclaimable_bloat_bytes"])
        self.assertNotIn("density", result)
        self.assertEqual(result["budgets"], {"target_index_oid": 0, "max_index_bytes": 67108864,
                                             "duration_ms": 2000, "lock_timeout_ms": 250})
        self.assertTrue(state["closed"])

    def test_default_path_unaffected_by_missing_pgstattuple_extension(self):
        state, factory = _conn_factory(
            indexes=[_index_row()],
            fail_on=[("pgstatindex", Exception("function pgstatindex does not exist"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_index_bloat()
        self.assertEqual(result["collection_status"], "OK")
        self.assertEqual(result["method"], "catalog_candidates")
        self.assertEqual([s for s in _sql_only(state) if "pgstatindex" in s], [])

    def test_candidate_truncation_is_reported_not_silently_cut(self):
        rows = [_index_row(oid=20000 + i, size=2000000 - i) for i in range(21)]
        state, factory = _conn_factory(indexes=rows)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_index_bloat()
        self.assertEqual(result["indexes_found"], 20)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["collection_status"], "TRUNCATED")

    def test_catalog_permission_failure_is_partial_not_empty_success(self):
        state, factory = _conn_factory(
            indexes=[_index_row()],
            fail_on=[("pg_stat_user_indexes", Exception("permission denied"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_index_bloat()
        self.assertEqual(result["collection_status"], "PARTIAL")
        self.assertIsNone(result["indexes_found"])
        self.assertTrue(result["source_status"]["catalog"].startswith("UNAVAILABLE"))


class IndexBloatBudgets(unittest.TestCase):
    def test_custom_bounds_are_applied_verbatim_at_the_maximum(self):
        state, factory = _conn_factory(indexes=[_index_row()])
        with patch.object(ddt, "_get_db_connection", factory):
            ddt.get_index_bloat(duration_ms=5000, lock_timeout_ms=1000)
        sqls = _sql_only(state)
        self.assertEqual(sqls[0], "SET statement_timeout = 5000")
        self.assertEqual(sqls[1], "SET lock_timeout = 1000")

    def test_statement_timeout_not_enforced_blocks_before_any_query(self):
        state, factory = _conn_factory(
            indexes=[_index_row()],
            fail_on=[("SET statement_timeout", Exception("permission denied"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_index_bloat()
        self.assertEqual(result["collection_status"], "BLOCKED")
        self.assertIn("statement_timeout_not_enforced", result["error"])
        self.assertEqual([s for s in _sql_only(state) if "pg_stat_user_indexes" in s], [])

    def test_lock_timeout_not_set_blocks_before_any_query(self):
        state, factory = _conn_factory(
            indexes=[_index_row()],
            fail_on=[("SET lock_timeout", Exception("permission denied"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_index_bloat()
        self.assertEqual(result["collection_status"], "BLOCKED")
        self.assertTrue(result["physical_scan_status"].startswith("LOCK_BUDGET_NOT_SET"))
        self.assertEqual([s for s in _sql_only(state) if "pg_stat_user_indexes" in s], [])

    def test_connection_failure_is_error_not_zero_findings(self):
        def boom(credential_type="readonly"):
            raise RuntimeError("no secret")

        with patch.object(ddt, "_get_db_connection", boom):
            result = ddt.get_index_bloat()
        self.assertEqual(result["collection_status"], "ERROR")
        self.assertEqual(result["error_code"], "CONNECTION_FAILED")
        self.assertIsNone(result["indexes_found"])


class IndexBloatPhysicalScanOptIn(unittest.TestCase):
    def test_requested_without_operator_env_blocks_without_connecting(self):
        state, factory = _conn_factory(indexes=[_index_row()])
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_FLAG, None)
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
        self.assertEqual(result["collection_status"], "BLOCKED")
        self.assertEqual(result["error_code"], "PHYSICAL_SCAN_NOT_ENABLED")
        self.assertEqual(result["physical_scan_status"], "TRUSTED_OPERATOR_ENABLE_REQUIRED")
        self.assertEqual(state["connections"], 0)

    def test_env_value_must_be_exactly_true(self):
        state, factory = _conn_factory(indexes=[_index_row()])
        for value in ("1", "True", "yes", "TRUE", ""):
            with patch.dict(os.environ, {ENV_FLAG: value}):
                with patch.object(ddt, "_get_db_connection", factory):
                    result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
            self.assertEqual(result["error_code"], "PHYSICAL_SCAN_NOT_ENABLED", value)
        self.assertEqual(state["connections"], 0)

    def test_requested_without_target_is_invalid_input_without_connecting(self):
        state, factory = _conn_factory(indexes=[_index_row()])
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(physical_scan=True)
        self.assertEqual(result["collection_status"], "INVALID_INPUT")
        self.assertEqual(result["invalid_field"], "target_index_oid")
        self.assertEqual(state["connections"], 0)

    def test_single_eligible_btree_target_is_scanned_once(self):
        state, factory = _conn_factory(indexes=[_index_row()], density=[_density_row(55.0)])
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
        scans = [(sql, params) for sql, params in state["executed"] if "pgstatindex" in sql]
        self.assertEqual(len(scans), 1)
        self.assertEqual(scans[0][1], (16384,))
        self.assertEqual(result["method"], "pgstatindex_leaf_density")
        self.assertEqual(result["physical_scan_status"], "OK")
        self.assertEqual(result["density"]["leaf_free_pct"], 45.0)
        self.assertEqual(result["density"]["index_oid"], 16384)
        self.assertTrue(result["density"]["meets_leaf_free_threshold"])
        self.assertEqual(result["leaf_free_threshold_pct"], 30)

    def test_oversized_target_is_blocked_before_scanning(self):
        state, factory = _conn_factory(indexes=[_index_row(size=67108865)],
                                       density=[_density_row()])
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
        self.assertEqual(result["collection_status"], "BLOCKED")
        self.assertEqual(result["physical_scan_status"], "INELIGIBLE_OR_OVER_BUDGET")
        self.assertEqual([s for s in _sql_only(state) if "pgstatindex" in s], [])

    def test_non_btree_or_invalid_target_is_blocked_before_scanning(self):
        cases = [
            _index_row(am="gin"),
            _index_row(relkind="r"),
            _index_row(valid=False),
            _index_row(ready=False),
            _index_row(oid=99999),
            _index_row(size=None),
        ]
        for row in cases:
            state, factory = _conn_factory(indexes=[row], density=[_density_row()])
            with patch.dict(os.environ, {ENV_FLAG: "true"}):
                with patch.object(ddt, "_get_db_connection", factory):
                    result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
            self.assertEqual(result["physical_scan_status"], "INELIGIBLE_OR_OVER_BUDGET", row)
            self.assertEqual([s for s in _sql_only(state) if "pgstatindex" in s], [])

    def test_more_than_one_candidate_is_not_scanned(self):
        state, factory = _conn_factory(indexes=[_index_row(), _index_row(oid=16385)],
                                       density=[_density_row()])
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
        self.assertEqual(result["physical_scan_status"], "INELIGIBLE_OR_OVER_BUDGET")
        self.assertEqual([s for s in _sql_only(state) if "pgstatindex" in s], [])

    def test_missing_extension_on_opt_in_path_is_partial_not_size_fallback(self):
        state, factory = _conn_factory(
            indexes=[_index_row()],
            fail_on=[("pgstatindex", Exception("function pgstatindex(regclass) does not exist"))])
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
        self.assertEqual(result["collection_status"], "PARTIAL")
        self.assertTrue(result["physical_scan_status"].startswith("UNAVAILABLE"))
        self.assertEqual(result["method"], "catalog_candidates")
        self.assertNotIn("density", result)

    def test_unobserved_density_is_partial(self):
        state, factory = _conn_factory(indexes=[_index_row()],
                                       density=[_density_row(avg_leaf_density=None)])
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(physical_scan=True, target_index_oid=16384)
        self.assertEqual(result["collection_status"], "PARTIAL")
        self.assertEqual(result["physical_scan_status"], "UNOBSERVED_DENSITY")


class IndexBloatRejectedInput(unittest.TestCase):
    def _reject(self, field, **kwargs):
        state, factory = _conn_factory(indexes=[_index_row()])
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_index_bloat(**kwargs)
        self.assertEqual(result["collection_status"], "INVALID_INPUT", kwargs)
        self.assertEqual(result["invalid_field"], field, kwargs)
        self.assertEqual(state["connections"], 0, kwargs)
        self.assertIsNone(result["indexes_found"])

    def test_string_truthiness_cannot_turn_on_physical_scan(self):
        for value in ("true", "false", "0", 1, 0, None, [], {}):
            self._reject("physical_scan", physical_scan=value, target_index_oid=16384)

    def test_out_of_range_and_non_finite_numbers_are_rejected(self):
        self._reject("min_bloat_pct", min_bloat_pct=101)
        self._reject("min_bloat_pct", min_bloat_pct=-1)
        self._reject("min_bloat_pct", min_bloat_pct=float("nan"))
        self._reject("min_bloat_pct", min_bloat_pct=float("inf"))
        self._reject("min_bloat_pct", min_bloat_pct=True)
        self._reject("min_bloat_pct", min_bloat_pct="30")
        self._reject("target_index_oid", target_index_oid=-1)
        self._reject("target_index_oid", target_index_oid=4294967296)
        self._reject("max_index_bytes", max_index_bytes=268435457)
        self._reject("max_index_bytes", max_index_bytes=0)
        self._reject("duration_ms", duration_ms=5001)
        self._reject("duration_ms", duration_ms=0)
        self._reject("lock_timeout_ms", lock_timeout_ms=1001)
        self._reject("lock_timeout_ms", lock_timeout_ms=0)


class StatActivityScope(unittest.TestCase):
    def _session(self, state="active", btype="client backend"):
        return {"pid": 42, "usename": "app", "datname": "appdb", "state": state,
                "wait_event_type": None, "wait_event": None, "query_text": "SELECT 1",
                "query_start": NOW, "running_seconds": 3, "xact_start": NOW,
                "xact_seconds": 3, "backend_type": btype}

    def test_default_scope_is_client_backend_only(self):
        state, factory = _conn_factory(sessions=[self._session()])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_pg_stat_activity()
        sql = _sql_only(state)[0]
        self.assertIn("backend_type = 'client backend'", sql)
        self.assertEqual(result["scope"], "client backend only")
        self.assertEqual(result["total_connections"], 1)
        self.assertEqual(result["active_queries"], 1)

    def test_include_background_widens_scope_explicitly(self):
        state, factory = _conn_factory(sessions=[self._session(btype="autovacuum worker")])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_pg_stat_activity(include_background=True)
        sql = _sql_only(state)[0]
        self.assertNotIn("backend_type = 'client backend'", sql)
        self.assertIn("pid != pg_backend_pid()", sql)
        self.assertEqual(result["scope"], "all backends")

    def test_non_bool_include_background_is_rejected_without_connecting(self):
        for value in ("true", "false", 1, 0, None):
            state, factory = _conn_factory(sessions=[self._session()])
            with patch.object(ddt, "_get_db_connection", factory):
                result = ddt.get_pg_stat_activity(include_background=value)
            self.assertEqual(result["collection_status"], "INVALID_INPUT", value)
            self.assertEqual(result["invalid_field"], "include_background", value)
            self.assertIsNone(result["scope"])
            self.assertEqual(result["sessions"], [])
            self.assertEqual(state["connections"], 0, value)


class JsonableNonFinite(unittest.TestCase):
    def test_non_finite_and_huge_values_become_null(self):
        self.assertIsNone(ddt._jsonable(float("nan")))
        self.assertIsNone(ddt._jsonable(float("inf")))
        self.assertIsNone(ddt._jsonable(float("-inf")))
        self.assertIsNone(ddt._jsonable(decimal.Decimal("NaN")))
        self.assertIsNone(ddt._jsonable(decimal.Decimal("Infinity")))
        self.assertIsNone(ddt._jsonable(1 << 257))

    def test_finite_values_are_preserved(self):
        self.assertEqual(ddt._jsonable(1.5), 1.5)
        self.assertEqual(ddt._jsonable(decimal.Decimal("2.5")), 2.5)
        self.assertEqual(ddt._jsonable(7), 7)
        self.assertIs(ddt._jsonable(True), True)
        self.assertEqual(ddt._jsonable(NOW), NOW.isoformat())

    def test_result_rows_serialize_under_strict_json(self):
        rows = [dict(_index_row(), idx_scan=float("nan"), idx_tup_read=decimal.Decimal("NaN"))]
        state, factory = _conn_factory(indexes=rows)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_index_bloat()
        payload = json.dumps(result, allow_nan=False)
        self.assertIn('"idx_scan": null', payload)
        self.assertIn('"idx_tup_read": null', payload)


class RegistryDispatcherContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if _AGENT_ROOT not in sys.path:
            sys.path.insert(0, _AGENT_ROOT)
        from diagnostics import registry as registry_module

        cls.registry_module = registry_module
        cls.reg = registry_module.load_registry()

    def test_validate_arguments_passes_through_only_supplied_values(self):
        self.assertEqual(self.reg.validate_arguments("postgresql.get_index_bloat"), {})
        self.assertEqual(
            self.reg.validate_arguments("postgresql.get_index_bloat", {"min_bloat_pct": 40}),
            {"min_bloat_pct": 40})

    def _resolve_from_manifest_source(self, name):
        """registry.resolve 경로를 그대로 쓰되 import 만 이미 읽은 그 소스 파일로 고정한다.

        tools 패키지 __init__ 이 쓰기(action) 도구와 numpy/requests 까지 즉시 import 하므로
        패키지 통째 import 은 오프라인에서 성립하지 않는다. 가짜 action guard 를 만들어
        우회하지 않고, registry 가 공개한 importer 이음새로 manifest 가 선언한 모듈 경로가
        실제로 이 파일인지 먼저 단정한 뒤 해석한다. _assert_safe_entry / _unwrap_tool /
        선언 대조는 그대로 수행된다.
        """
        spec = self.reg.spec(name)
        expected = os.path.join(_AGENT_ROOT, *spec.module.split(".")) + ".py"
        self.assertEqual(os.path.abspath(ddt.__file__), os.path.abspath(expected))
        requested = []

        def importer(module_name):
            requested.append(module_name)
            return ddt

        func = self.reg.resolve(name, importer=importer)
        self.assertEqual(requested, [spec.module])
        return func

    def test_manifest_declares_the_signature_the_source_enforces(self):
        import inspect

        func = self._resolve_from_manifest_source("postgresql.get_index_bloat")
        sig = inspect.signature(func)
        spec = self.reg.spec("postgresql.get_index_bloat")
        for param in spec.parameters:
            self.assertIn(param.name, sig.parameters)
            self.assertEqual(sig.parameters[param.name].default, param.default, param.name)
        activity = inspect.signature(
            self._resolve_from_manifest_source("postgresql.get_pg_stat_activity"))
        self.assertIs(activity.parameters["include_background"].default, False)

    def test_opt_in_parameter_needs_allow_opt_in_and_operator_env(self):
        with self.assertRaises(self.registry_module.OptInRequired):
            self.reg.validate_arguments("postgresql.get_index_bloat", {"physical_scan": True})
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_FLAG, None)
            with self.assertRaises(self.registry_module.OptInRequired):
                self.reg.validate_arguments("postgresql.get_index_bloat",
                                            {"physical_scan": True}, allow_opt_in=True)
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            self.assertEqual(
                self.reg.validate_arguments("postgresql.get_index_bloat",
                                            {"physical_scan": True, "target_index_oid": 16384},
                                            allow_opt_in=True),
                {"physical_scan": True, "target_index_oid": 16384})

    def test_dispatcher_rejects_out_of_range_and_unknown_arguments(self):
        with self.assertRaises(self.registry_module.ArgumentError):
            self.reg.validate_arguments("postgresql.get_index_bloat", {"duration_ms": 5001})
        with self.assertRaises(self.registry_module.ArgumentError):
            self.reg.validate_arguments("postgresql.get_index_bloat", {"max_index_bytes": 268435457})
        with self.assertRaises(self.registry_module.ArgumentError):
            self.reg.validate_arguments("postgresql.get_index_bloat", {"lock_timeout_ms": 1001})
        with self.assertRaises(self.registry_module.ArgumentError):
            self.reg.validate_arguments("postgresql.get_index_bloat", {"physical_scan_now": True})

    def test_source_parity_for_the_two_repaired_tools(self):
        report = self.reg.verify_sources()
        mine = [e for e in report["errors"]
                if "postgresql.get_index_bloat" in e or "postgresql.get_pg_stat_activity" in e]
        self.assertEqual(mine, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
