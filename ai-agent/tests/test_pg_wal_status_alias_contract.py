"""
get_wal_status 결함수리 + get_pg_unused_indexes 위임 alias + docstring 사실정합 오프라인 단위시험.

DB/AWS 접근 없음: psycopg2 연결은 SQL 문자열로 분기하는 스텁으로 대체하고 실행된 SQL 과
트랜잭션 복구 호출을 그대로 단정한다. 따라서 이 시험이 보장하는 것은 이 저장소 코드의
분기·상한·상태표기이며, 실제 PostgreSQL/Aurora 반환값이나 실측 WAL 량은 아니다.

Covered:
  WAL 1. pg_ls_waldir() 실패는 0 이 아니라 None + 사유코드로 남고 status=PARTIAL 이다
         (회귀 대상: `wal_info.get("wal_total_bytes") or 0` → wal_total_size_mb 0.0 오보).
  WAL 2. 실제로 측정된 0 은 0 으로 보존된다(0 과 '모름'을 구분).
  WAL 3. 조회는 성공했지만 값이 NULL 이면 MB 도 None 이다.
  WAL 4. Decimal/정수/비수치 타입: 수치는 MB 로 환산되고 비수치·bool 은 None 이다.
  WAL 5. standby(pg_is_in_recovery=true)는 pg_last_wal_replay_lsn 으로 읽고 lsn_source 로 공시한다.
  WAL 5b. standby 에서는 pg_walfile_name() 을 SQL 에 넣지 않는다 — 실 PostgreSQL 은 복구 중
         이 함수를 sqlstate 55000 으로 거부하므로(PG17 xlogfuncs.c pg_walfile_name:
         RecoveryInProgress()), 스텁도 같은 형태로 거부하고 current_wal_file=None + 사유,
         LSN·누적 오프셋 보존을 단정한다.
  WAL 5c. standby 의 replay LSN 이 NULL 이면 current_lsn_unavailable 로 미관측을 공시한다.
  WAL 5d. LSN 은 단일 표본이다 — 한 행에서 LSN 함수를 한 번만 호출한다(OFFSET 0 서브셀렉트).
  WAL 6. 실패 프로브 뒤 같은 연결로 설정을 더 읽는다 — autocommit 이 아니면 rollback 을
         하고(aborted txn 25P02 방지), autocommit 이면 불필요한 rollback 을 하지 않는다.
  WAL 7. 전 소스 실패는 status=NO_DATA 이고 연결은 한 번 닫힌다. 값은 0 으로 채우지 않는다.
  WAL 8. 조회 수 상한: 실행 SQL 은 5 개(max_queries)를 넘지 않는다
         (2026-11-06 승인: pg_stat_wal 통합으로 4 → 5).
  WAL 8b. pg_stat_wal(5번째 조회)은 값을 그대로 담고 optional_sources 로 공시한다.
  WAL 8c. pg_stat_wal 실패(PG13 뷰 부재 / Aurora pg_stat_get_wal() 미지원 / 권한)는 0 이 아니라
         None + 사유코드로 남고, 핵심 네 소스의 status 계약(OK/PARTIAL/NO_DATA)을 바꾸지 않는다.
  WAL 9. 누적 LSN 오프셋과 생성률을 다른 키로 분리한다(률은 단일 표본에서 None + 사유).
  WAL 10. 실패 사유에 SQL 전문/값이 섞이지 않는다(예외 클래스명·sqlstate 만).
  ALIAS 11~15. 평평한 본문 공유(데코레이터 객체 호출 없음), 동일 SQL/반환, min_age_days
         가 SQL 필터가 아님을 공시, 기존 이름·시그니처 보존.
  DOC 16~21. docstring 첫 문장이 실제 동작과 일치한다(manifest description 유도원).
  DOC 22~23. get_wal_status docstring 은 standby 파일명 금지 사실을, get_unused_indexes
         docstring 은 경과일 필터가 없다는 사실을 말한다('일정 기간 이상' 문구 금지).

범위 밖: manifest/gateway 선언 동기(다른 소유자), 실제 MCP 호출, 배포, 실측값.
"""

import ast
import datetime
import decimal
import os
import sys
import types
import unittest
from unittest.mock import patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.abspath(os.path.join(_HERE, ".."))

# 설치된 실모듈을 먼저 쓴다. 같은 pytest 세션의 다른 시험(registry dispatch 등)이
# 실제 security/psycopg2 를 import 하므로, 설치돼 있는데도 ModuleType 스텁을 sys.modules
# 에 꽂으면 그 시험들이 'unknown location' ImportError 로 깨진다(세션 오염).
sys.path.insert(0, _AGENT_ROOT)

try:
    import psycopg2  # noqa: F401
    import psycopg2.extensions  # noqa: F401
    import psycopg2.extras  # noqa: F401
except Exception:  # noqa: BLE001 — 드라이버 미설치 환경에서만 스텁으로 대체
    _pg = sys.modules.get("psycopg2") or types.ModuleType("psycopg2")
    sys.modules["psycopg2"] = _pg
    if not hasattr(_pg, "extensions"):
        _ext = types.ModuleType("psycopg2.extensions")

        class _Conn:  # 모듈의 타입 주석에만 쓰인다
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
    # 같은 세션의 다른 시험이 boto3.client 를 patch 한다 — 속성이 없으면 깨진다.
    if not hasattr(_b3, "client"):
        _b3.client = lambda *a, **kw: None
    sys.modules["boto3"] = _b3

# strands 는 이 환경에 설치되지 않는다(설치 금지). @tool 은 본문을 그대로 돌려주는
# 스텁으로 두고, 데코레이터 반환 형태에 의존하지 않는다는 사실 자체를 아래에서 시험한다.
if "strands" not in sys.modules:
    sys.modules["strands"] = types.ModuleType("strands")
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

try:
    import security.sql_validator  # noqa: F401
    import security.action_guard  # noqa: F401
except Exception:  # noqa: BLE001 — 실모듈을 못 읽는 환경에서만 스텁
    for _pkg_name, _attrs in (
        ("security", []),
        ("security.sql_validator", ["check_sql_injection", "validate_identifier",
                                    "validate_single_read_query"]),
        ("security.action_guard", ["GuardError", "bind_target", "require_approval",
                                   "resolve_credential", "verify_connected_host"]),
    ):
        _m = sys.modules.get(_pkg_name) or types.ModuleType(_pkg_name)
        for _a in _attrs:
            if not hasattr(_m, _a):
                setattr(_m, _a, (lambda *a, **kw: None) if _a[0].islower()
                        else type(_a, (Exception,), {}))
        sys.modules[_pkg_name] = _m
        if "." in _pkg_name:
            _parent, _child = _pkg_name.rsplit(".", 1)
            setattr(sys.modules[_parent], _child, _m)

sys.path.insert(0, os.path.join(_AGENT_ROOT, "tools"))

import db_diagnostic_tools as ddt  # noqa: E402

PG_SOURCE = os.path.join(_AGENT_ROOT, "tools", "db_diagnostic_tools.py")
CW_SOURCE = os.path.join(_AGENT_ROOT, "tools", "cloudwatch_tools.py")

RESET_TIME = datetime.datetime(2026, 10, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)

SETTINGS_ROWS = [
    {"name": "wal_level", "setting": "logical", "unit": None},
    {"name": "max_wal_size", "setting": "2048", "unit": "MB"},
]

STAT_WAL_ROWS = [
    {"wal_records": 12345, "wal_fpi": 67, "wal_bytes": 8912345,
     "wal_buffers_full": 0, "stats_reset": RESET_TIME},
]


class _PgError(Exception):
    """pgcode 를 들고 있는 psycopg2 오류 대역."""

    def __init__(self, message, pgcode=None):
        super().__init__(message)
        self.pgcode = pgcode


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
                # autocommit 연결은 실패 statement 가 트랜잭션을 남기지 않는다.
                # autocommit 이 아니면 서버 트랜잭션이 aborted 로 남는다.
                if not self._state["autocommit"]:
                    self._state["aborted"] = True
                raise exc
        if self._state["in_recovery"] and "pg_walfile_name" in sql:
            # 실 PostgreSQL: pg_walfile_name() 은 복구 중 실행이 금지된다
            # (PG17 xlogfuncs.c pg_walfile_name -> ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE).
            # 스텁이 이것을 허용하면 standby 계약이 거짓 OK 가 되므로 같은 형태로 거부한다.
            if not self._state["autocommit"]:
                self._state["aborted"] = True
            raise _PgError("pg_walfile_name() cannot be executed during recovery", "55000")
        if self._state.get("aborted"):
            # 실 PostgreSQL: 실패 statement 뒤 트랜잭션은 aborted 로 남아 이후 모든
            # 조회가 25P02 로 거부된다. rollback 이 그 상태를 푼다.
            raise _PgError("current transaction is aborted", "25P02")

    def fetchall(self):
        sql = self._state["last"]
        if "pg_is_in_recovery" in sql:
            return [{"in_recovery": self._state["in_recovery"]}]
        if "pg_wal_lsn_diff" in sql:
            rows = [dict(row) for row in self._state["lsn_rows"]]
            if "NULL::text AS current_wal_file" in sql:
                # SQL 이 파일명을 고르지 않았으면 서버도 NULL 을 돌려준다.
                for row in rows:
                    row["current_wal_file"] = None
            return rows
        if "pg_ls_waldir" in sql:
            return list(self._state["waldir_rows"])
        if "pg_settings" in sql:
            return list(self._state["settings_rows"])
        if "pg_stat_wal" in sql:
            return list(self._state["stat_wal_rows"])
        if "pg_stat_user_indexes" in sql:
            return list(self._state["indexes"])
        return []

    def fetchone(self):
        if "pg_stat_get_db_stat_reset_time" in self._state["last"]:
            return {"reset_time": RESET_TIME}
        rows = self.fetchall()
        return rows[0] if rows else None


class _StubConn:
    def __init__(self, state):
        self._state = state
        self.autocommit = state["autocommit"]

    def cursor(self, cursor_factory=None):
        if self._state.get("cursor_raises"):
            raise self._state["cursor_raises"]
        return _StubCursor(self._state)

    def rollback(self):
        self._state["rollbacks"] += 1
        self._state["aborted"] = False

    def close(self):
        self._state["closed"] += 1


def _lsn_row():
    return {"current_lsn": "1/A2B3C4D8",
            "current_wal_file": "000000010000000100000A2B",
            "total_wal_lsn_offset_bytes": 7042177752,
            "total_wal_generated": "6559 MB"}


def _conn_factory(waldir_rows=None, lsn_rows=None, settings_rows=None, indexes=(),
                  fail_on=(), in_recovery=False, autocommit=True, cursor_raises=None,
                  stat_wal_rows=None):
    state = {"executed": [], "last": "", "rollbacks": 0, "closed": 0, "aborted": False,
             "in_recovery": in_recovery, "autocommit": autocommit,
             "cursor_raises": cursor_raises,
             "lsn_rows": list(lsn_rows if lsn_rows is not None else [_lsn_row()]),
             "waldir_rows": list(waldir_rows if waldir_rows is not None
                                 else [{"wal_files_count": 12, "wal_total_bytes": 201326592}]),
             "settings_rows": list(settings_rows if settings_rows is not None else SETTINGS_ROWS),
             "stat_wal_rows": list(stat_wal_rows if stat_wal_rows is not None else STAT_WAL_ROWS),
             "indexes": list(indexes), "fail_on": list(fail_on), "connections": 0}

    def factory(credential_type="readonly"):
        state["connections"] += 1
        return _StubConn(state)

    return state, factory


def _docstring(source_path, function_name):
    tree = ast.parse(open(source_path, "r", encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            return ast.get_docstring(node) or ""
    return ""


def _sql_only(state):
    return [sql for sql, _params in state["executed"]]


def _first_sentence(source_path, function_name):
    tree = ast.parse(open(source_path, "r", encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == function_name:
            text = ast.get_docstring(node)
            if text is None:
                return None
            return text.strip().splitlines()[0].strip()
    return None


class WalStatusRepair(unittest.TestCase):
    def test_waldir_failure_is_none_with_reason_not_zero_usage(self):
        state, factory = _conn_factory(
            fail_on=[("pg_ls_waldir", _PgError("permission denied for function pg_ls_waldir", "42501"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        info = result["wal_info"]
        self.assertIsNone(info["wal_files_count"])
        self.assertIsNone(info["wal_total_bytes"])
        self.assertIsNone(info["wal_total_size_mb"])      # 회귀 방지: 0.0 금지
        self.assertNotEqual(info["wal_total_size_mb"], 0.0)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("wal_directory", result["unavailable"])
        self.assertTrue(result["sources"]["wal_directory"].startswith("UNAVAILABLE: pg_ls_waldir:"))
        # 후속 설정 조회는 성공해야 한다(실패 프로브가 연결을 망치지 않는다)
        self.assertEqual(result["sources"]["settings"], "OK")
        self.assertEqual(result["settings"]["wal_level"], "logical")

    def test_measured_zero_stays_zero(self):
        state, factory = _conn_factory(waldir_rows=[{"wal_files_count": 0, "wal_total_bytes": 0}])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        info = result["wal_info"]
        self.assertEqual(info["wal_files_count"], 0)
        self.assertEqual(info["wal_total_bytes"], 0)
        self.assertEqual(info["wal_total_size_mb"], 0.0)
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["unavailable"], {})

    def test_successful_query_with_null_total_is_none_not_zero(self):
        state, factory = _conn_factory(waldir_rows=[{"wal_files_count": 0, "wal_total_bytes": None}])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertEqual(result["sources"]["wal_directory"], "OK")
        self.assertEqual(result["wal_info"]["wal_files_count"], 0)
        self.assertIsNone(result["wal_info"]["wal_total_bytes"])
        self.assertIsNone(result["wal_info"]["wal_total_size_mb"])

    def test_numeric_types_are_converted_and_non_numeric_is_unknown(self):
        cases = [
            (decimal.Decimal("1073741824"), 1024.0),
            (1572864, 1.5),
            (1572864.0, 1.5),
            ("1073741824", None),     # 문자열은 측정값으로 쓰지 않는다
            (True, None),             # bool 은 수치가 아니다
            (float("nan"), None),     # _jsonable 이 None 으로 만든다
        ]
        for raw, expected in cases:
            with self.subTest(raw=repr(raw)):
                state, factory = _conn_factory(
                    waldir_rows=[{"wal_files_count": 3, "wal_total_bytes": raw}])
                with patch.object(ddt, "_get_db_connection", factory):
                    result = ddt.get_wal_status()
                self.assertEqual(result["wal_info"]["wal_total_size_mb"], expected)

    def test_standby_uses_replay_lsn_and_publishes_source(self):
        state, factory = _conn_factory(in_recovery=True)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        sqls = _sql_only(state)
        lsn_sql = [s for s in sqls if "pg_wal_lsn_diff" in s]
        self.assertEqual(len(lsn_sql), 1)
        self.assertIn("pg_last_wal_replay_lsn()", lsn_sql[0])
        self.assertNotIn("pg_current_wal_lsn()", lsn_sql[0])
        self.assertEqual(result["wal_info"]["lsn_source"], "pg_last_wal_replay_lsn")
        self.assertTrue(result["wal_info"]["in_recovery"])
        self.assertEqual(result["status"], "OK")

    def test_stub_rejects_pg_walfile_name_during_recovery_like_real_pg(self):
        # 스텁 충실도 가드: 이 거부가 사라지면 아래 standby 단정이 거짓 OK 가 된다.
        state, factory = _conn_factory(in_recovery=True)
        cursor = factory("readonly").cursor()
        with self.assertRaises(_PgError) as caught:
            cursor.execute("SELECT pg_walfile_name(pg_last_wal_replay_lsn())")
        self.assertEqual(caught.exception.pgcode, "55000")
        self.assertEqual(state["in_recovery"], True)

    def test_standby_does_not_call_walfile_name_and_keeps_lsn(self):
        state, factory = _conn_factory(in_recovery=True)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        lsn_sql = [s for s in _sql_only(state) if "pg_wal_lsn_diff" in s][0]
        self.assertNotIn("pg_walfile_name", lsn_sql)
        self.assertIn("NULL::text AS current_wal_file", lsn_sql)
        self.assertEqual(result["sources"]["wal_lsn"], "OK")
        info = result["wal_info"]
        self.assertIsNone(info["current_wal_file"])
        self.assertEqual(info["current_wal_file_unavailable"],
                         "STANDBY_RECOVERY_PG_WALFILE_NAME_FORBIDDEN_55000")
        # LSN 과 누적 오프셋은 그대로 보존된다(행 전체가 실패하지 않는다).
        self.assertEqual(info["current_lsn"], "1/A2B3C4D8")
        self.assertEqual(info["total_wal_lsn_offset_bytes"], 7042177752)
        self.assertEqual(info["total_wal_generated"], "6559 MB")
        self.assertNotIn("current_lsn_unavailable", info)
        self.assertEqual(result["status"], "OK")

    def test_standby_null_replay_lsn_is_published_as_not_observed(self):
        rows = [{"current_lsn": None, "current_wal_file": None,
                 "total_wal_lsn_offset_bytes": None, "total_wal_generated": None}]
        state, factory = _conn_factory(in_recovery=True, lsn_rows=rows)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        info = result["wal_info"]
        self.assertIsNone(info["current_lsn"])
        self.assertEqual(info["current_lsn_unavailable"],
                         "STANDBY_REPLAY_LSN_NOT_OBSERVED_NULL")
        self.assertEqual(info["current_wal_file_unavailable"],
                         "STANDBY_RECOVERY_PG_WALFILE_NAME_FORBIDDEN_55000")
        self.assertEqual(state["rollbacks"], 0)

    def test_primary_uses_current_lsn(self):
        state, factory = _conn_factory(in_recovery=False)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        lsn_sql = [s for s in _sql_only(state) if "pg_wal_lsn_diff" in s][0]
        self.assertIn("pg_current_wal_lsn()", lsn_sql)
        self.assertEqual(result["wal_info"]["lsn_source"], "pg_current_wal_lsn")

    def test_primary_wal_probe_55000_does_not_imply_reader(self):
        state, factory = _conn_factory(
            in_recovery=False,
            fail_on=[("pg_wal_lsn_diff", _PgError("WAL function unavailable", "55000"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertFalse(result["role_evidence"]["in_recovery"])
        self.assertEqual(result["role_evidence"]["status"], "OK")
        self.assertIsNone(result["wal_info"]["current_lsn"])
        self.assertEqual(result["wal_info"]["current_lsn_unavailable"], "WAL_PROBE_QUERY_FAILED")
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn("DescribeDBClusters", result["role_evidence"]["note"])
        self.assertIn("does not identify which function failed", result["compatibility_notes"][0])
        self.assertIn("must not be interpreted as recovery or a reader", result["compatibility_notes"][0])
        self.assertLessEqual(result["queries_executed"], result["max_queries"])

    def test_successful_wal_probe_has_no_failure_compatibility_note(self):
        state, factory = _conn_factory(in_recovery=True)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertTrue(result["role_evidence"]["in_recovery"])
        self.assertEqual(result["compatibility_notes"], [])

    def test_primary_keeps_wal_file_name_without_unavailable_key(self):
        state, factory = _conn_factory(in_recovery=False)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        lsn_sql = [s for s in _sql_only(state) if "pg_wal_lsn_diff" in s][0]
        self.assertIn("pg_walfile_name(s.lsn)", lsn_sql)
        info = result["wal_info"]
        self.assertEqual(info["current_wal_file"], "000000010000000100000A2B")
        self.assertNotIn("current_wal_file_unavailable", info)

    def test_lsn_row_is_a_single_sample(self):
        for in_recovery, fn in ((False, "pg_current_wal_lsn"), (True, "pg_last_wal_replay_lsn")):
            with self.subTest(in_recovery=in_recovery):
                state, factory = _conn_factory(in_recovery=in_recovery)
                with patch.object(ddt, "_get_db_connection", factory):
                    ddt.get_wal_status()
                lsn_sql = [s for s in _sql_only(state) if "pg_wal_lsn_diff" in s][0]
                # 같은 행의 LSN·누적 오프셋이 같은 표본이어야 한다: 함수 호출은 한 번.
                self.assertEqual(lsn_sql.count(fn + "()"), 1, lsn_sql)
                self.assertIn("OFFSET 0", lsn_sql)
                self.assertEqual(lsn_sql.count("pg_wal_lsn_diff(s.lsn"), 2)

    def test_non_autocommit_connection_is_rolled_back_before_next_query(self):
        state, factory = _conn_factory(
            autocommit=False,
            fail_on=[("pg_ls_waldir", _PgError("function pg_ls_waldir does not exist", "42883"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertEqual(state["rollbacks"], 1)
        self.assertEqual(result["sources"]["settings"], "OK")   # aborted txn 이 아니다
        self.assertEqual(result["settings"]["max_wal_size"], "2048 MB")
        self.assertIsNone(result["wal_info"]["wal_total_size_mb"])

    def test_autocommit_connection_does_not_rollback_needlessly(self):
        state, factory = _conn_factory(
            autocommit=True,
            fail_on=[("pg_ls_waldir", _PgError("permission denied", "42501"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertEqual(state["rollbacks"], 0)
        self.assertEqual(result["sources"]["settings"], "OK")

    def test_all_sources_failing_is_no_data_without_fabricated_values(self):
        state, factory = _conn_factory(
            autocommit=False,
            fail_on=[("pg_is_in_recovery", _PgError("permission denied", "42501")),
                     ("pg_wal_lsn_diff", _PgError("recovery is in progress", "55000")),
                     ("pg_ls_waldir", _PgError("permission denied", "42501")),
                     ("pg_settings", _PgError("permission denied", "42501"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertEqual(result["status"], "NO_DATA")
        self.assertEqual(sorted(result["unavailable"]),
                         ["recovery_state", "settings", "wal_directory", "wal_lsn"])
        self.assertEqual(sorted(result["optional_sources"]), ["pg_stat_wal"])
        self.assertIsNone(result["settings"])
        for key in ("current_lsn", "total_wal_lsn_offset_bytes", "wal_files_count",
                    "wal_total_bytes", "wal_total_size_mb"):
            self.assertIsNone(result["wal_info"][key])
        self.assertIsNone(result["wal_info"]["in_recovery"])
        self.assertEqual(state["closed"], 1)
        self.assertEqual(state["connections"], 1)

    def test_closed_connection_raises_instead_of_reporting_zero(self):
        broken = _PgError("connection already closed")
        state, factory = _conn_factory(cursor_raises=broken)
        with patch.object(ddt, "_get_db_connection", factory):
            with self.assertRaises(_PgError):
                ddt.get_wal_status()
        self.assertEqual(state["closed"], 1)

    def test_query_count_is_bounded(self):
        state, factory = _conn_factory()
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertEqual(len(_sql_only(state)), 5)
        self.assertEqual(result["queries_executed"], 5)
        self.assertEqual(result["max_queries"], ddt._WAL_STATUS_MAX_QUERIES)
        self.assertEqual(ddt._WAL_STATUS_MAX_QUERIES, 5)
        self.assertLessEqual(result["queries_executed"], result["max_queries"])
        # 다섯 번째가 pg_stat_wal 이고, 그 외 조회가 늘지 않았다.
        sqls = _sql_only(state)
        self.assertEqual(len([s for s in sqls if "pg_stat_wal" in s]), 1)
        self.assertEqual(len([s for s in sqls if "pg_ls_waldir" in s]), 1)
        self.assertEqual(len([s for s in sqls if "pg_settings" in s]), 1)

    def test_pg_stat_wal_values_are_kept_and_published_as_optional_source(self):
        state, factory = _conn_factory()
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertEqual(result["wal_info"]["pg_stat_wal"], {
            "wal_records": 12345, "wal_fpi": 67, "wal_bytes": 8912345,
            "wal_buffers_full": 0,
            # _read_rows 가 _jsonable 로 정규화하므로 timestamptz 는 isoformat 문자열이다.
            "stats_reset": RESET_TIME.isoformat()})
        self.assertNotIn("pg_stat_wal_unavailable", result["wal_info"])
        self.assertEqual(result["optional_sources"], {"pg_stat_wal": "OK"})
        self.assertEqual(result["optional_unavailable"], {})
        self.assertEqual(result["status"], "OK")
        # PG18 에서 제거된 컬럼은 SQL 에 없다.
        stat_sql = [s for s in _sql_only(state) if "pg_stat_wal" in s][0]
        for removed in ("wal_write", "wal_sync", "wal_write_time", "wal_sync_time"):
            self.assertNotIn(removed, stat_sql)

    def test_pg_stat_wal_failure_is_none_with_reason_and_keeps_core_status(self):
        # PG13(뷰 부재)·Aurora(pg_stat_get_wal 미지원)·권한 거부를 같은 형태로 본다.
        for message, code in (("relation \"pg_stat_wal\" does not exist", "42P01"),
                              ("function pg_stat_get_wal() is not supported", "0A000"),
                              ("permission denied", "42501")):
            with self.subTest(code=code):
                state, factory = _conn_factory(
                    fail_on=[("pg_stat_wal", _PgError(message, code))])
                with patch.object(ddt, "_get_db_connection", factory):
                    result = ddt.get_wal_status()
                info = result["wal_info"]
                self.assertIsNone(info["pg_stat_wal"])
                self.assertEqual(info["pg_stat_wal_unavailable"], "PG_STAT_WAL_QUERY_FAILED")
                self.assertEqual(result["optional_sources"]["pg_stat_wal"],
                                 "UNAVAILABLE: pg_stat_wal: _PgError sqlstate={}".format(code))
                self.assertEqual(result["optional_unavailable"],
                                 {"pg_stat_wal": result["optional_sources"]["pg_stat_wal"]})
                # 핵심 네 소스 계약은 그대로다 — 실패가 섞여 status 가 바뀌지 않는다.
                self.assertEqual(sorted(result["sources"]),
                                 ["recovery_state", "settings", "wal_directory", "wal_lsn"])
                self.assertEqual(result["unavailable"], {})
                self.assertEqual(result["status"], "OK")
                self.assertEqual(result["queries_executed"], 5)

    def test_pg_stat_wal_failure_rolls_back_non_autocommit_connection(self):
        state, factory = _conn_factory(
            autocommit=False,
            fail_on=[("pg_stat_wal", _PgError("relation does not exist", "42P01"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertEqual(state["rollbacks"], 1)
        self.assertFalse(state["aborted"])
        self.assertEqual(state["closed"], 1)
        self.assertEqual(result["sources"]["settings"], "OK")

    def test_pg_stat_wal_empty_result_is_not_zero(self):
        state, factory = _conn_factory(stat_wal_rows=[])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        self.assertIsNone(result["wal_info"]["pg_stat_wal"])
        self.assertEqual(result["wal_info"]["pg_stat_wal_unavailable"],
                         "PG_STAT_WAL_NO_ROW_OBSERVED")
        self.assertEqual(result["optional_sources"],
                         {"pg_stat_wal": "UNAVAILABLE: pg_stat_wal: NO_ROW_OBSERVED"})
        self.assertEqual(result["optional_unavailable"],
                         {"pg_stat_wal": "UNAVAILABLE: pg_stat_wal: NO_ROW_OBSERVED"})
        # 선택 소스가 UNAVAILABLE 이어도 핵심 네 소스 status 계약은 그대로다.
        self.assertEqual(result["status"], "OK")

    def test_pg_stat_wal_is_read_on_a_standby_reader_without_forbidden_functions(self):
        """reader(standby)에서도 pg_stat_wal 은 읽되 복구 금지 함수는 부르지 않는다.

        pg_stat_wal 은 뷰 조회라 복구 중에도 거부되지 않는다(standby 자신의 WAL 카운터).
        반면 pg_walfile_name() 은 55000 으로 거부되므로 SQL 에 들어가면 안 된다.
        """
        state, factory = _conn_factory(in_recovery=True)
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        sqls = _sql_only(state)
        stat_sql = [s for s in sqls if "pg_stat_wal" in s]
        self.assertEqual(len(stat_sql), 1)
        # 뷰 직접 조회여야 한다 — 복구 중 금지 함수/쓰기 호출이 섞이지 않는다.
        self.assertIn("FROM pg_stat_wal", stat_sql[0])
        for forbidden in ("pg_walfile_name", "pg_switch_wal", "pg_stat_get_wal(",
                          "pg_stat_reset", "pg_ls_waldir"):
            self.assertNotIn(forbidden, stat_sql[0])
        self.assertNotIn("pg_walfile_name", " ".join(sqls))
        # standby 계약(LSN 소스·파일명 미관측)과 선택 소스가 함께 성립한다.
        self.assertEqual(result["wal_info"]["lsn_source"], "pg_last_wal_replay_lsn")
        self.assertTrue(result["wal_info"]["in_recovery"])
        self.assertEqual(result["optional_sources"], {"pg_stat_wal": "OK"})
        self.assertEqual(result["wal_info"]["pg_stat_wal"]["wal_records"], 12345)
        self.assertEqual(result["queries_executed"], 5)
        self.assertEqual(result["status"], "OK")

    def test_pg_stat_wal_failure_on_standby_keeps_the_standby_contract(self):
        state, factory = _conn_factory(
            in_recovery=True,
            fail_on=[("pg_stat_wal", _PgError("function pg_stat_get_wal() is not supported",
                                              "0A000"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        info = result["wal_info"]
        self.assertIsNone(info["pg_stat_wal"])
        self.assertEqual(info["pg_stat_wal_unavailable"], "PG_STAT_WAL_QUERY_FAILED")
        self.assertEqual(info["current_wal_file_unavailable"],
                         "STANDBY_RECOVERY_PG_WALFILE_NAME_FORBIDDEN_55000")
        self.assertEqual(info["lsn_source"], "pg_last_wal_replay_lsn")
        self.assertEqual(result["unavailable"], {})
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["queries_executed"], 5)

    def test_pg14_gating_is_error_based_without_an_extra_version_query(self):
        """PG14 미만/Aurora 미지원은 조회 실패 사유로 다룬다 — 버전 탐지 조회를 늘리지 않는다."""
        state, factory = _conn_factory()
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        sqls = _sql_only(state)
        self.assertEqual(len(sqls), 5)
        for probe in ("server_version", "current_setting", "version()", "SHOW "):
            self.assertNotIn(probe, " ".join(sqls))
        self.assertEqual(result["queries_executed"], ddt._WAL_STATUS_MAX_QUERIES)

    def test_cumulative_offset_and_generation_rate_are_separate_keys(self):
        state, factory = _conn_factory()
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        info = result["wal_info"]
        self.assertEqual(info["total_wal_lsn_offset_bytes"], 7042177752)
        self.assertEqual(info["total_wal_generated"], "6559 MB")
        self.assertEqual(info["total_wal_generated_scope"], "CUMULATIVE_LSN_OFFSET_SINGLE_SAMPLE")
        self.assertIsNone(info["wal_generation_rate_bytes_per_sec"])
        self.assertEqual(info["wal_generation_rate_unavailable"], "SINGLE_LSN_SAMPLE_NO_RATE")
        lsn_sql = [s for s in _sql_only(state) if "pg_wal_lsn_diff" in s][0]
        self.assertIn("'0/0'::pg_lsn", lsn_sql)

    def test_failure_reason_carries_no_sql_or_message_text(self):
        state, factory = _conn_factory(
            fail_on=[("pg_ls_waldir", _PgError(
                "permission denied for function pg_ls_waldir: SELECT count(*) FROM pg_ls_waldir()",
                "42501"))])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_wal_status()
        reason = result["sources"]["wal_directory"]
        self.assertEqual(reason, "UNAVAILABLE: pg_ls_waldir: _PgError sqlstate=42501")
        self.assertNotIn("SELECT", reason)
        self.assertNotIn("permission denied", reason)


class UnusedIndexAlias(unittest.TestCase):
    INDEX_ROW = {"schemaname": "public", "tablename": "orders", "index_name": "orders_idx",
                 "idx_scan": 0, "idx_tup_read": 0, "index_size": "1 MB",
                 "index_size_bytes": 1048576}

    def test_alias_and_original_run_the_same_sql_and_return_the_same_shape(self):
        results = {}
        sqls = {}
        for name in ("get_unused_indexes", "get_pg_unused_indexes"):
            state, factory = _conn_factory(indexes=[dict(self.INDEX_ROW)])
            with patch.object(ddt, "_get_db_connection", factory):
                results[name] = getattr(ddt, name)()
            sqls[name] = _sql_only(state)
        self.assertEqual(sqls["get_unused_indexes"], sqls["get_pg_unused_indexes"])
        self.assertEqual(results["get_unused_indexes"], results["get_pg_unused_indexes"])
        self.assertEqual(results["get_pg_unused_indexes"]["unused_indexes_found"], 1)

    def test_alias_delegates_to_plain_helper_not_a_decorated_object(self):
        # @tool 데코레이터가 돌려주는 객체를 호출하지 않는다(런타임 데코레이터 형태 비의존).
        calls = []
        with patch.object(ddt, "_collect_unused_indexes",
                          lambda min_age_days=30: calls.append(min_age_days) or {"ok": True}):
            self.assertEqual(ddt.get_pg_unused_indexes(45), {"ok": True})
            self.assertEqual(ddt.get_unused_indexes(), {"ok": True})
        self.assertEqual(calls, [45, 30])

    def test_min_age_days_is_published_as_not_applied(self):
        state, factory = _conn_factory(indexes=[dict(self.INDEX_ROW)])
        with patch.object(ddt, "_get_db_connection", factory):
            result = ddt.get_pg_unused_indexes(90)
        self.assertEqual(result["min_age_days_requested"], 90)
        self.assertFalse(result["min_age_days_applied"])
        self.assertEqual(result["age_basis"], "stats_reset_time")
        self.assertEqual(result["stats_reset_time"], str(RESET_TIME))
        index_sql = [s for s in _sql_only(state) if "pg_stat_user_indexes" in s][0]
        self.assertNotIn("interval", index_sql.lower())
        self.assertIn("LIMIT 30", index_sql)
        self.assertEqual([p for _s, p in state["executed"] if p is not None], [])

    def test_existing_names_and_signatures_are_preserved(self):
        import inspect
        for name in ("get_unused_indexes", "get_pg_unused_indexes", "_collect_unused_indexes"):
            self.assertTrue(hasattr(ddt, name), name)
            signature = inspect.signature(getattr(ddt, name))
            self.assertEqual(list(signature.parameters), ["min_age_days"], name)
            self.assertEqual(signature.parameters["min_age_days"].default, 30, name)

    def test_alias_name_is_read_verb_and_pg_scoped(self):
        self.assertTrue("get_pg_unused_indexes".startswith("get_"))
        for token in ("delete", "drop", "reindex", "set_", "kill"):
            self.assertNotIn(token, "get_pg_unused_indexes")


class DocstringFactParity(unittest.TestCase):
    def test_get_locks_first_sentence_matches_code(self):
        self.assertEqual(
            _first_sentence(PG_SOURCE, "get_locks"),
            "현재 Lock 현황과 Blocking Chain을 조회합니다 (읽기 전용, statement_timeout 30s·SQL 200자 절단 적용; 행 수 상한 없음).")

    def test_get_pg_stat_activity_first_sentence_matches_code(self):
        self.assertEqual(
            _first_sentence(PG_SOURCE, "get_pg_stat_activity"),
            "현재 실행 중인 쿼리와 세션 상태를 조회합니다 (읽기 전용, statement_timeout 30s·SQL 300자 절단 적용; 행 수 상한 없음).")

    def test_locks_and_activity_really_have_no_row_cap(self):
        source = open(PG_SOURCE, "r", encoding="utf-8").read()
        tree = ast.parse(source)
        for name in ("get_locks", "get_pg_stat_activity"):
            with self.subTest(function=name):
                node = [n for n in ast.walk(tree)
                        if isinstance(n, ast.FunctionDef) and n.name == name][0]
                body = ast.get_source_segment(source, node)
                self.assertNotIn("LIMIT", body.upper())

    def test_get_wal_status_first_sentence_matches_repair(self):
        self.assertEqual(
            _first_sentence(PG_SOURCE, "get_wal_status"),
            "WAL (Write-Ahead Log) 상태를 조회합니다. 측정되지 않은 항목은 0 이 아니라 None 과 사유 코드로 공시합니다.")

    def test_get_wal_status_docstring_states_standby_walfile_restriction(self):
        text = _docstring(PG_SOURCE, "get_wal_status")
        self.assertIn("pg_walfile_name", text)
        self.assertIn("55000", text)
        self.assertIn("current_wal_file_unavailable", text)
        self.assertIn("current_lsn_unavailable", text)

    def test_get_wal_status_docstring_states_five_queries_and_pg_stat_wal_limits(self):
        text = _docstring(PG_SOURCE, "get_wal_status")
        self.assertIn("조회는 다섯 번", text)
        self.assertNotIn("조회는 네 번", text)
        self.assertIn("pg_stat_wal", text)
        self.assertIn("PG14+", text)
        self.assertIn("optional_sources", text)

    def test_unused_indexes_docstring_does_not_claim_an_age_filter(self):
        for name in ("get_unused_indexes", "get_pg_unused_indexes"):
            with self.subTest(function=name):
                text = _docstring(PG_SOURCE, name)
                self.assertNotIn("일정 기간 이상", text)
                self.assertIn("경과일 필터가 없어", text)

    def test_get_index_bloat_docstring_stays_korean(self):
        sentence = _first_sentence(PG_SOURCE, "get_index_bloat")
        self.assertIsNotNone(sentence)
        self.assertTrue(any("\uac00" <= ch <= "\ud7a3" for ch in sentence), sentence)

    def test_cloudwatch_os_metrics_first_sentence_matches_code(self):
        if not os.path.exists(CW_SOURCE):
            self.skipTest("cloudwatch_tools.py not in this edition")
        sentence = _first_sentence(CW_SOURCE, "get_os_metrics")
        if sentence is None:
            self.skipTest("get_os_metrics not defined in this edition")
        self.assertEqual(
            sentence,
            "CloudWatch AWS/RDS에서 OS 관련 메트릭을 평면 키로 조회합니다(Enhanced Monitoring 로그 아님).")
        source = open(CW_SOURCE, "r", encoding="utf-8").read()
        tree = ast.parse(source)
        node = [n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == "get_os_metrics"][0]
        body = "\n".join(ast.get_source_segment(source, stmt) or ""
                         for stmt in node.body[1:])   # docstring 제외한 실제 코드
        self.assertNotIn("RDSOSMetrics", body)
        self.assertNotIn("logs", body)
        self.assertIn('Namespace="AWS/RDS"', body)
        # Validate the public result, not the old literal assignment spelling.
        # The time-window implementation uses a metric/key table and a loop.
        import importlib.util
        spec = importlib.util.spec_from_file_location("_cw_os_fact_contract", CW_SOURCE)
        cw = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cw)
        stamp = datetime.datetime.now(datetime.timezone.utc)
        datapoints = [{"Timestamp": stamp, "Average": 41.2}]
        calls = []

        def read_metrics(**kwargs):
            calls.append(kwargs)
            return {"Datapoints": list(datapoints) if kwargs["MetricName"] == "CPUUtilization" else []}

        client = types.SimpleNamespace(get_metric_statistics=read_metrics)
        with patch.object(cw, "_get_cw_client", return_value=client), \
                patch.object(cw, "_resolve_cw_dim", return_value="DBInstanceIdentifier"):
            result = cw.get_os_metrics("fixture-db")
            self.assertEqual(result["os_metrics"], {"cpu_utilization_pct": 41.2})
            self.assertEqual(len(calls), 7)
            self.assertTrue(all(c["Namespace"] == "AWS/RDS" for c in calls))
            self.assertTrue(all(c["Dimensions"] == [
                {"Name": "DBInstanceIdentifier", "Value": "fixture-db"}] for c in calls))
            datapoints.clear()
            empty = cw.get_os_metrics("fixture-db")
            self.assertEqual(empty["os_metrics"], {}, "missing CPU must not become zero")

    def test_cloudwatch_wait_events_first_sentence_states_denominator(self):
        if not os.path.exists(CW_SOURCE):
            self.skipTest("cloudwatch_tools.py not in this edition")
        sentence = _first_sentence(CW_SOURCE, "get_wait_events")
        if sentence is None:
            self.skipTest("get_wait_events not defined in this edition")
        self.assertEqual(
            sentence,
            "반환된 Top N Wait Event 안에서의 비율을 조회합니다(분모는 observed_top_waits_aas, 전체 DB 비율 아님).")


if __name__ == "__main__":
    unittest.main()
