"""
Offline unit tests — get_mysql_metadata_lock_detail 호출체(실DB/AWS 접속 없음).

순수 함수(scripts/tests/test_mysql_mdl_detail.py)와 달리 여기서는 **도구가 소유한 것**을
mock 으로 검증한다:
  1. 동시 실행 차단(비차단 락) — 진행 중이면 연결조차 시도하지 않는가.
  2. 대상 전(before) 검증 — bound engine 누락/비 MySQL/대상 불일치를 거부하는가.
  3. 쿨다운 — 같은 사건의 재수집 간격 제한이 실제로 적용되는가.
  4. 타임아웃 **강제** — SET 후 재조회로 확인하고, 확인 실패 시 조회를 중단하는가.
  5. 대상 후(after) 재검증 — 수집 중 재바인딩 시 결과를 폐기하는가.
  6. raw SQL 기본 미조회 — 기본 경로의 쿼리에 SQL 본문 컬럼이 없는가.
  7. 실패(연결/권한/미계측)가 '경합 없음'(빈 성공)으로 치환되지 않는가.
  8. 96 KiB 공용 transport cap 과 연결 종료.
  9. KILL/DML/DDL 문을 실행하지 않는가.
"""

import os
import sys
import types
import unittest
from unittest.mock import patch

for _mod_name in ("boto3", "pymysql", "strands"):
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = types.ModuleType(_mod_name)
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

# 스텁은 '추가'만 한다 — 다른 테스트가 먼저 만든 security 스텁을 덮지 않는다.
for _pkg_name, _attrs in (
    ("security", []),
    ("security.sql_validator", ["check_injection_patterns",
                                "check_sql_injection", "validate_identifier"]),
    ("security.action_guard", ["GuardError", "bind_target", "current_target",
                               "require_approval", "resolve_credential",
                               "verify_connected_host"]),
):
    _m = sys.modules.get(_pkg_name) or types.ModuleType(_pkg_name)
    for _a in _attrs:
        if not hasattr(_m, _a):
            setattr(_m, _a,
                    (lambda *a, **kw: None) if _a[0].islower() else type(_a, (Exception,), {}))
    sys.modules[_pkg_name] = _m

_sv = sys.modules["security.sql_validator"]
if getattr(_sv, "check_injection_patterns", None) is None or \
        _sv.check_injection_patterns("SELECT 1") is None:
    _sv.check_injection_patterns = lambda *a, **kw: {
        "safe": True, "threats_found": [], "risk_level": "NONE"}
if getattr(_sv, "check_sql_injection", None) is None or \
        _sv.check_sql_injection("SELECT 1") is None:
    _sv.check_sql_injection = lambda *a, **kw: {
        "safe": True, "threats_found": [], "risk_level": "NONE"}

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

import mysql_mdl_detail as mdl  # noqa: E402
import mysql_diagnostic_tools as mdt  # noqa: E402


# ─────────────────────────────────────────────────────────────────────────────
# 테스트용 커서/연결 — SQL 내용으로 분기하고 실행된 문장을 모두 기록한다.
# ─────────────────────────────────────────────────────────────────────────────

def _row(status, ltype, thread, obj="t1", schema="app", **kw):
    r = {"observed_at": "2026-10-25 10:00:00.000000",
         "object_type": "TABLE", "object_schema": schema, "object_name": obj,
         "object_instance_begin": 1000 + thread,
         "lock_type": ltype, "lock_duration": "TRANSACTION", "lock_status": status,
         "owner_thread_id": thread, "processlist_id": 100 + thread,
         "processlist_user": "app", "processlist_host": "10.0.0.1",
         "processlist_db": schema, "processlist_command": "Query",
         "processlist_state": "Waiting for table metadata lock",
         "processlist_time_seconds": 42,
         "trx_id": None, "trx_state": None, "trx_started": None,
         "trx_age_seconds": None, "trx_rows_locked": None, "trx_rows_modified": None}
    r.update(kw)
    return r


class FakeCursor:
    def __init__(self, plan):
        self.plan = plan
        self._rows = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.closed = True
        return False

    def execute(self, sql, args=None):
        self.plan["executed"].append((sql, args))
        hook = self.plan.get("on_execute")
        if hook:
            hook(sql, args)
        for key, value in self.plan["responses"]:
            if key in sql:
                if isinstance(value, Exception):
                    raise value
                self._rows = value
                return
        self._rows = []

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, plan):
        self.plan = plan
        self.closed = False

    def cursor(self):
        return FakeCursor(self.plan)

    def close(self):
        self.closed = True
        self.plan["closed"] = True


def make_plan(lock_rows=None, effective_timeout=mdl.QUERY_TIMEOUT_MS,
              instrument_enabled=True, sys_view_present=True, sys_rows=None,
              self_thread=77, overrides=None):
    responses = [
        ("@@SESSION.max_execution_time", [{"ms": effective_timeout}]),
        ("setup_instruments",
         [{"NAME": mdl.MDL_INSTRUMENT,
           "ENABLED": "YES" if instrument_enabled else "NO", "TIMED": "YES"}]),
        ("PROCESSLIST_ID = CONNECTION_ID()",
         [{"tid": self_thread}] if self_thread is not None else []),
        ("information_schema.VIEWS",
         [{"TABLE_NAME": "schema_table_lock_waits"}] if sys_view_present else []),
        ("sys.schema_table_lock_waits", sys_rows or []),
        ("performance_schema.metadata_locks", lock_rows or []),
    ]
    for key, value in (overrides or []):
        responses.insert(0, (key, value))
    return {"responses": responses, "executed": [], "closed": False}


_UNSET = object()


class MdlToolTestBase(unittest.TestCase):
    def setUp(self):
        mdt._MDL_DETAIL_LAST_RUN.clear()
        if mdt._MDL_DETAIL_RUN_LOCK.locked():       # 앞선 테스트 잔여 상태 방지
            mdt._MDL_DETAIL_RUN_LOCK.release()
        self.target = {"db_identifier": "prod-mysql-1", "engine": "aurora-mysql",
                       "grade": "gold", "incident_id": ""}

    def run_tool(self, plan=None, target=_UNSET, targets=None, **kwargs):
        plan = plan if plan is not None else make_plan()
        seq = list(targets) if targets else None
        tgt = self.target if target is _UNSET else target

        def _ct():
            if seq:
                return seq.pop(0)
            return tgt

        with patch.object(mdt, "_mdl_current_target", side_effect=_ct), \
                patch.object(mdt, "_get_mysql_connection",
                             return_value=FakeConn(plan)) as conn_mock:
            result = mdt.get_mysql_metadata_lock_detail(**kwargs)
        self.plan = plan
        self.conn_mock = conn_mock
        return result


# ─────────────────────────────────────────────────────────────────────────────
# 1. 동시 실행 차단
# ─────────────────────────────────────────────────────────────────────────────

class ConcurrencyGuard(MdlToolTestBase):
    def test_second_concurrent_call_is_refused_without_connecting(self):
        mdt._MDL_DETAIL_RUN_LOCK.acquire()
        try:
            with patch.object(mdt, "_get_mysql_connection") as conn_mock:
                out = mdt.get_mysql_metadata_lock_detail(incident_id="inc-1")
            self.assertEqual(out["status"], mdt.MDL_STATUS_CONCURRENT)
            self.assertEqual(out["reason"], "ALREADY_RUNNING")
            conn_mock.assert_not_called()
        finally:
            mdt._MDL_DETAIL_RUN_LOCK.release()

    def test_refusal_is_not_an_empty_success(self):
        mdt._MDL_DETAIL_RUN_LOCK.acquire()
        try:
            with patch.object(mdt, "_get_mysql_connection"):
                out = mdt.get_mysql_metadata_lock_detail()
        finally:
            mdt._MDL_DETAIL_RUN_LOCK.release()
        self.assertTrue(out["partial"])
        self.assertNotEqual(out["status"], "OK")
        self.assertIsNone(out["objects_in_contention"])
        self.assertIn("경합 없음", out["locks"]["note"])

    def test_lock_is_released_after_normal_run(self):
        self.run_tool()
        self.assertFalse(mdt._MDL_DETAIL_RUN_LOCK.locked())

    def test_lock_is_released_even_when_connection_fails(self):
        with patch.object(mdt, "_mdl_current_target", return_value=self.target), \
                patch.object(mdt, "_get_mysql_connection", side_effect=RuntimeError("boom")):
            out = mdt.get_mysql_metadata_lock_detail(incident_id="inc-x")
        self.assertEqual(out["reason"], "CONNECTION_FAILED")
        self.assertFalse(mdt._MDL_DETAIL_RUN_LOCK.locked())

    def test_concurrency_scope_states_it_is_not_distributed(self):
        out = self.run_tool()
        self.assertTrue(out["concurrency"]["acquired"])
        self.assertIn("분산 락이 아니", out["concurrency"]["scope"])


# ─────────────────────────────────────────────────────────────────────────────
# 2. 대상/엔진 결속 검증 (before)
# ─────────────────────────────────────────────────────────────────────────────

class BoundTargetVerification(MdlToolTestBase):
    def test_unbound_target_is_refused(self):
        out = self.run_tool(target=None)
        self.assertEqual(out["status"], mdt.MDL_STATUS_TARGET_UNVERIFIED)
        self.assertEqual(out["reason"], "TARGET_NOT_BOUND")
        self.conn_mock.assert_not_called()

    def test_missing_bound_engine_is_refused(self):
        out = self.run_tool(target={"db_identifier": "prod-mysql-1", "engine": ""})
        self.assertEqual(out["reason"], "BOUND_ENGINE_MISSING")
        self.conn_mock.assert_not_called()

    def test_none_bound_engine_is_refused(self):
        out = self.run_tool(target={"db_identifier": "prod-mysql-1", "engine": None})
        self.assertEqual(out["reason"], "BOUND_ENGINE_MISSING")
        self.conn_mock.assert_not_called()

    def test_non_mysql_bound_engine_is_refused(self):
        out = self.run_tool(target={"db_identifier": "prod-pg-1", "engine": "aurora-postgresql"})
        self.assertEqual(out["reason"], "BOUND_ENGINE_NOT_MYSQL")
        self.conn_mock.assert_not_called()

    def test_missing_db_identifier_is_refused(self):
        out = self.run_tool(target={"db_identifier": "", "engine": "mysql"})
        self.assertEqual(out["reason"], "TARGET_MISSING")
        self.conn_mock.assert_not_called()

    def test_requested_target_mismatch_is_refused(self):
        out = self.run_tool(requested_target="other-mysql-9")
        self.assertEqual(out["status"], mdt.MDL_STATUS_TARGET_UNVERIFIED)
        self.assertEqual(out["reason"], "TARGET_MISMATCH")
        self.conn_mock.assert_not_called()

    def test_mysql_family_aliases_are_accepted(self):
        for engine in ("mysql", "aurora-mysql", "aurora_mysql", "rds-mysql", "mariadb"):
            out = self.run_tool(target={"db_identifier": "db-1", "engine": engine})
            self.assertIn(out["status"], ("OK", "PARTIAL"), engine)
            mdt._MDL_DETAIL_LAST_RUN.clear()

    def test_target_verification_scope_is_reported(self):
        out = self.run_tool()
        self.assertIn("문자열 동일성", out["target_verification"]["scope"])
        self.assertFalse(out["target_verification"]["rebound_during_collection"])


# ─────────────────────────────────────────────────────────────────────────────
# 3. 대상 후(after) 재검증
# ─────────────────────────────────────────────────────────────────────────────

class TargetRecheckAfterCollection(MdlToolTestBase):
    def test_rebound_during_collection_discards_result(self):
        plan = make_plan(lock_rows=[_row("GRANTED", "EXCLUSIVE", 1),
                                    _row("PENDING", "EXCLUSIVE", 2)])
        out = self.run_tool(plan=plan, targets=[
            {"db_identifier": "prod-mysql-1", "engine": "mysql"},
            {"db_identifier": "prod-mysql-2", "engine": "mysql"}])
        self.assertEqual(out["status"], mdt.MDL_STATUS_TARGET_CHANGED)
        self.assertEqual(out["reason"], "TARGET_REBOUND")
        self.assertEqual(out["pairs"], [])
        self.assertEqual(out["target_verification"]["db_identifier_before"], "prod-mysql-1")
        self.assertEqual(out["target_verification"]["db_identifier_after"], "prod-mysql-2")

    def test_engine_change_during_collection_discards_result(self):
        out = self.run_tool(targets=[
            {"db_identifier": "db-1", "engine": "mysql"},
            {"db_identifier": "db-1", "engine": "aurora-postgresql"}])
        self.assertEqual(out["status"], mdt.MDL_STATUS_TARGET_CHANGED)
        self.assertEqual(out["reason"], "BOUND_ENGINE_NOT_MYSQL")

    def test_target_lost_during_collection_discards_result(self):
        out = self.run_tool(targets=[{"db_identifier": "db-1", "engine": "mysql"}, None])
        self.assertEqual(out["status"], mdt.MDL_STATUS_TARGET_CHANGED)
        self.assertEqual(out["reason"], "TARGET_NOT_BOUND")

    def test_both_before_and_after_checks_run(self):
        out = self.run_tool()
        self.assertTrue(out["target_verification"]["before"]["allowed"])
        self.assertTrue(out["target_verification"]["after"]["allowed"])

    def test_connection_is_closed_even_when_target_changed(self):
        plan = make_plan()
        self.run_tool(plan=plan, targets=[
            {"db_identifier": "a", "engine": "mysql"},
            {"db_identifier": "b", "engine": "mysql"}])
        self.assertTrue(plan["closed"])


# ─────────────────────────────────────────────────────────────────────────────
# 4. 쿨다운
# ─────────────────────────────────────────────────────────────────────────────

class CooldownEnforcement(MdlToolTestBase):
    def test_second_run_same_incident_is_cooled_down(self):
        first = self.run_tool(incident_id="inc-7")
        self.assertIn(first["status"], ("OK", "PARTIAL"))
        second = self.run_tool(incident_id="inc-7")
        self.assertEqual(second["status"], mdt.MDL_STATUS_COOLDOWN)
        self.assertEqual(second["reason"], "COOLDOWN_ACTIVE")
        self.assertGreater(second["cooldown"]["retry_after_seconds"], 0)

    def test_cooldown_refusal_does_not_connect(self):
        self.run_tool(incident_id="inc-8")
        out = self.run_tool(incident_id="inc-8")
        self.conn_mock.assert_not_called()
        self.assertTrue(out["partial"])

    def test_different_incident_is_not_cooled_down(self):
        self.run_tool(incident_id="inc-a")
        out = self.run_tool(incident_id="inc-b")
        self.assertIn(out["status"], ("OK", "PARTIAL"))

    def test_blank_incident_shares_unscoped_bucket(self):
        self.run_tool(incident_id="")
        out = self.run_tool(incident_id="   ")
        self.assertEqual(out["status"], mdt.MDL_STATUS_COOLDOWN)

    def test_cooldown_note_distinguishes_from_concurrency_guard(self):
        self.run_tool(incident_id="inc-9")
        out = self.run_tool(incident_id="inc-9")
        self.assertIn("동시 실행 차단은", out["note"])


# ─────────────────────────────────────────────────────────────────────────────
# 5. 타임아웃 강제
# ─────────────────────────────────────────────────────────────────────────────

class TimeoutEnforcement(MdlToolTestBase):
    def test_session_timeout_is_set_and_read_back(self):
        out = self.run_tool()
        stmts = [s for s, _ in self.plan["executed"]]
        self.assertTrue(any("SET SESSION MAX_EXECUTION_TIME" in s for s in stmts))
        self.assertTrue(any("@@SESSION.max_execution_time" in s for s in stmts))
        self.assertTrue(out["timeout"]["enforced"])
        self.assertEqual(out["timeout"]["effective_ms"], mdl.QUERY_TIMEOUT_MS)
        self.assertEqual(out["timeout"]["requested_ms"], mdl.QUERY_TIMEOUT_MS)

    def test_timeout_value_is_bound_not_interpolated(self):
        self.run_tool()
        for sql, args in self.plan["executed"]:
            if "SET SESSION MAX_EXECUTION_TIME" in sql:
                self.assertIn("%s", sql)
                self.assertEqual(args, (mdl.QUERY_TIMEOUT_MS,))
                break
        else:
            self.fail("SET SESSION MAX_EXECUTION_TIME 문을 실행하지 않았다")

    def test_higher_effective_timeout_aborts_collection(self):
        plan = make_plan(effective_timeout=30000,
                         lock_rows=[_row("PENDING", "EXCLUSIVE", 2)])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["status"], mdt.MDL_STATUS_TIMEOUT_NOT_ENFORCED)
        self.assertFalse(any("metadata_locks" in s for s, _ in plan["executed"]))
        self.assertTrue(plan["closed"])

    def test_zero_effective_timeout_is_treated_as_unbounded(self):
        out = self.run_tool(plan=make_plan(effective_timeout=0))
        self.assertEqual(out["status"], mdt.MDL_STATUS_TIMEOUT_NOT_ENFORCED)

    def test_unreadable_timeout_aborts_collection(self):
        plan = make_plan(overrides=[("@@SESSION.max_execution_time",
                                     RuntimeError("no such variable"))])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["status"], mdt.MDL_STATUS_TIMEOUT_NOT_ENFORCED)
        self.assertEqual(out["timeout"]["error_type"], "RuntimeError")

    def test_every_collection_query_also_carries_a_hint(self):
        self.run_tool()
        for sql, _ in self.plan["executed"]:
            if "performance_schema" in sql or "sys.schema_table_lock_waits" in sql \
                    or "information_schema.VIEWS" in sql:
                self.assertIn("MAX_EXECUTION_TIME", sql)


# ─────────────────────────────────────────────────────────────────────────────
# 6. raw SQL 기본 미조회
# ─────────────────────────────────────────────────────────────────────────────

class FlagValidation(MdlToolTestBase):
    """플래그는 truthiness 로 해석하지 않는다.

    include_sql="false" 가 True 로 뒤집히면 기본 경로가 원문 SQL 컬럼을 조회해
    버린다. 그래서 연결 전에 거부하거나 정확히 해석한다.
    """

    def test_false_string_does_not_turn_sql_fetching_on(self):
        out = self.run_tool(plan=make_plan(lock_rows=[_row("PENDING", "EXCLUSIVE", 2)]),
                            include_sql="false")
        mdl_sql = [s for s, _ in self.plan["executed"] if "metadata_locks ml" in s][0]
        self.assertNotIn("PROCESSLIST_INFO", mdl_sql)
        self.assertFalse(out["sql_included"])

    def test_true_string_is_honoured(self):
        out = self.run_tool(plan=make_plan(lock_rows=[_row("PENDING", "EXCLUSIVE", 2)]),
                            include_sql="yes")
        self.assertTrue(out["sql_included"])

    def test_unparseable_flag_is_refused_without_connecting(self):
        with patch.object(mdt, "_get_mysql_connection") as conn_mock:
            out = mdt.get_mysql_metadata_lock_detail(include_sql="whenever")
        conn_mock.assert_not_called()
        self.assertEqual(out["error_type"], "InvalidArgument")
        self.assertEqual(out["locks"], [])
        self.assertTrue(out["input_validation"]["rejected"])

    def test_refusal_does_not_hold_the_run_lock(self):
        with patch.object(mdt, "_get_mysql_connection"):
            mdt.get_mysql_metadata_lock_detail(use_sys_view="sometimes")
        self.assertFalse(mdt._MDL_DETAIL_RUN_LOCK.locked())

    def test_sys_view_flag_string_is_parsed_not_trusted(self):
        out = self.run_tool(plan=make_plan(lock_rows=[_row("PENDING", "EXCLUSIVE", 2)]),
                            use_sys_view="0")
        joined = " ".join(s for s, _ in self.plan["executed"])
        self.assertNotIn("schema_table_lock_waits", joined)
        # "0" 은 False 로 해석되므로 sys 뷰 교차 관측 자체가 수행되지 않는다.
        self.assertIsNone(out["sys_view"])


class RawSqlOptIn(MdlToolTestBase):
    def test_default_query_does_not_fetch_sql_text(self):
        out = self.run_tool(plan=make_plan(lock_rows=[_row("PENDING", "EXCLUSIVE", 2)]))
        mdl_sql = [s for s, _ in self.plan["executed"] if "metadata_locks ml" in s][0]
        self.assertNotIn("PROCESSLIST_INFO", mdl_sql)
        self.assertNotIn("trx_query", mdl_sql)
        self.assertFalse(out["sql_included"])

    def test_default_response_has_no_sql_fields(self):
        rows = [_row("PENDING", "EXCLUSIVE", 2,
                     processlist_sql="SELECT * FROM t WHERE email='a@b.com'",
                     trx_sql="ALTER TABLE t ADD c INT")]
        out = self.run_tool(plan=make_plan(lock_rows=rows))
        for lock in out["locks"]["locks"]:
            self.assertNotIn("session_sql", lock)
            self.assertNotIn("trx_sql", lock)
        self.assertNotIn("a@b.com", repr(out))

    def test_opt_in_fetches_and_redacts_sql(self):
        rows = [_row("PENDING", "EXCLUSIVE", 2,
                     processlist_sql="SELECT * FROM t WHERE email='a@b.com'")]
        out = self.run_tool(plan=make_plan(lock_rows=rows), include_sql=True)
        mdl_sql = [s for s, _ in self.plan["executed"] if "metadata_locks ml" in s][0]
        self.assertIn("PROCESSLIST_INFO", mdl_sql)
        self.assertTrue(out["sql_included"])
        self.assertNotIn("a@b.com", repr(out))

    def test_kill_statements_are_never_executed(self):
        self.run_tool(plan=make_plan(
            sys_rows=[{"object_schema": "app", "object_name": "t1",
                       "waiting_thread_id": 2, "blocking_thread_id": 1}],
            lock_rows=[_row("GRANTED", "EXCLUSIVE", 1), _row("PENDING", "EXCLUSIVE", 2)]))
        for sql, _ in self.plan["executed"]:
            upper = sql.upper()
            self.assertNotIn("KILL", upper)
            for verb in ("INSERT ", "UPDATE ", "DELETE ", "ALTER ", "DROP ", "CREATE "):
                self.assertNotIn(verb, upper)
            self.assertTrue(upper.strip().startswith("SELECT") or
                            upper.strip().startswith("SET SESSION"), sql[:60])

    def test_sys_kill_columns_are_not_selected(self):
        self.run_tool()
        for sql, _ in self.plan["executed"]:
            self.assertNotIn("sql_kill_blocking", sql)


# ─────────────────────────────────────────────────────────────────────────────
# 7. 실패/미계측이 '경합 없음'이 되지 않는가
# ─────────────────────────────────────────────────────────────────────────────

class FailuresAreNotSilentZeros(MdlToolTestBase):
    def test_connection_failure_is_reported_as_error(self):
        with patch.object(mdt, "_mdl_current_target", return_value=self.target), \
                patch.object(mdt, "_get_mysql_connection", side_effect=RuntimeError("x")):
            out = mdt.get_mysql_metadata_lock_detail(incident_id="i1")
        self.assertEqual(out["status"], mdl.STATUS_ERROR)
        self.assertEqual(out["error_type"], "RuntimeError")
        self.assertTrue(out["partial"])
        self.assertIsNone(out["objects_in_contention"])

    def test_permission_denied_on_mdl_query(self):
        plan = make_plan(overrides=[("metadata_locks ml",
                                     RuntimeError("SELECT command denied to user"))])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["status"], mdl.STATUS_PERMISSION_DENIED)
        self.assertEqual(out["reason"], "MDL_QUERY_FAILED")
        self.assertIn("경합 없음", out["note"])

    def test_missing_table_is_reported_as_not_supported(self):
        plan = make_plan(overrides=[("metadata_locks ml",
                                     RuntimeError("Table 'x' doesn't exist"))])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["status"], mdl.STATUS_NOT_SUPPORTED)

    def test_error_message_body_is_not_echoed(self):
        plan = make_plan(overrides=[("metadata_locks ml",
                                     RuntimeError("secret-host:3306 denied for user admin"))])
        out = self.run_tool(plan=plan)
        self.assertNotIn("secret-host", repr(out))

    def test_instrument_disabled_is_surfaced(self):
        out = self.run_tool(plan=make_plan(instrument_enabled=False))
        self.assertEqual(out["instrumentation"]["status"], mdl.STATUS_NOT_INSTRUMENTED)
        self.assertIn("instrumentation:NOT_INSTRUMENTED", out["limitations"])
        self.assertEqual(out["evidence_level"], mdl.EVIDENCE_UNKNOWN_PARTIAL)

    def test_instrument_query_failure_is_not_read_as_disabled(self):
        plan = make_plan(overrides=[("setup_instruments",
                                     RuntimeError("access denied"))])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["instrumentation"]["status"], mdl.STATUS_PERMISSION_DENIED)
        self.assertEqual(out["instrumentation"]["error_type"], "RuntimeError")

    def test_empty_result_with_instrumentation_on_is_not_observed(self):
        out = self.run_tool(plan=make_plan(lock_rows=[]))
        self.assertEqual(out["locks"]["status"], mdl.STATUS_NOT_OBSERVED)
        self.assertEqual(out["evidence_level"], mdl.EVIDENCE_UNKNOWN_PARTIAL)

    def test_sys_view_absent_is_not_supported_not_zero(self):
        out = self.run_tool(plan=make_plan(sys_view_present=False))
        self.assertEqual(out["sys_view"]["status"], mdl.STATUS_NOT_SUPPORTED)
        self.assertIn("sys_view:NOT_SUPPORTED", out["limitations"])

    def test_sys_view_disabled_by_caller_is_reported_as_not_used(self):
        out = self.run_tool(use_sys_view=False)
        self.assertIsNone(out["sys_view"])
        self.assertIn("sys_view:NOT_USED", out["limitations"])


# ─────────────────────────────────────────────────────────────────────────────
# 8. 수집 결과 계약
# ─────────────────────────────────────────────────────────────────────────────

class CollectionContract(MdlToolTestBase):
    def test_candidate_pairs_never_confirm_blocker(self):
        plan = make_plan(lock_rows=[_row("GRANTED", "EXCLUSIVE", 1),
                                    _row("PENDING", "EXCLUSIVE", 2)])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["blocker_determination"], mdl.BLOCKER_NOT_DETERMINED)
        self.assertTrue(out["pairs"])
        for pair in out["pairs"]:
            self.assertEqual(pair["evidence_level"], mdl.EVIDENCE_CANDIDATE)
            self.assertEqual(pair["blocker_determination"], mdl.BLOCKER_NOT_DETERMINED)
            self.assertTrue(pair["not_determined_reasons"])

    def test_self_thread_is_excluded_by_bind_param(self):
        self.run_tool(plan=make_plan(self_thread=77))
        for sql, args in self.plan["executed"]:
            if "metadata_locks ml" in sql:
                self.assertEqual(args, (77,))
                break
        else:
            self.fail("metadata_locks 조회를 실행하지 않았다")

    def test_unresolved_self_thread_is_reported_as_limitation(self):
        out = self.run_tool(plan=make_plan(self_thread=None))
        self.assertFalse(out["self_thread_excluded"])
        self.assertIn("self_thread:NOT_RESOLVED", out["limitations"])
        for sql, args in self.plan["executed"]:
            if "metadata_locks ml" in sql:
                self.assertEqual(args, (-1,))

    def test_non_pairable_statuses_are_surfaced(self):
        plan = make_plan(lock_rows=[_row("GRANTED", "EXCLUSIVE", 1),
                                    _row("PENDING", "EXCLUSIVE", 2),
                                    _row("VICTIM", "EXCLUSIVE", 3),
                                    _row("TIMEOUT", "EXCLUSIVE", 4)])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["other_status_count"], 2)
        self.assertIn("locks:NON_PAIRABLE_STATUS(2)", out["limitations"])

    def test_sys_view_cross_observation_does_not_confirm(self):
        plan = make_plan(
            lock_rows=[_row("GRANTED", "EXCLUSIVE", 1), _row("PENDING", "EXCLUSIVE", 2)],
            sys_rows=[{"object_schema": "app", "object_name": "t1",
                       "waiting_thread_id": 2, "blocking_thread_id": 1}])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["sys_view"]["cross_observed"], 1)
        self.assertEqual(out["blocker_determination"], mdl.BLOCKER_NOT_DETERMINED)
        self.assertTrue(all(p["sys_view_cross_observed"] for p in out["pairs"]))

    def test_snapshot_is_declared_non_atomic(self):
        out = self.run_tool()
        self.assertFalse(out["snapshot_atomic"])

    def test_observed_at_comes_from_server_row(self):
        plan = make_plan(lock_rows=[_row("PENDING", "EXCLUSIVE", 2)])
        out = self.run_tool(plan=plan)
        self.assertEqual(out["observed_at"], "2026-10-25 10:00:00.000000")

    def test_connection_is_always_closed(self):
        plan = make_plan()
        self.run_tool(plan=plan)
        self.assertTrue(plan["closed"])


# ─────────────────────────────────────────────────────────────────────────────
# 9. 96 KiB 공용 transport cap
# ─────────────────────────────────────────────────────────────────────────────

class TransportCapAtToolLevel(MdlToolTestBase):
    def test_reported_cap_is_96_kib(self):
        out = self.run_tool()
        self.assertEqual(out["response_byte_cap"], 96 * 1024)
        self.assertEqual(mdl.RESPONSE_BYTE_CAP, 98304)

    def test_large_snapshot_response_stays_within_cap(self):
        rows = []
        for i in range(150):
            name = "table_with_a_long_name_%03d" % i
            rows.append(_row("GRANTED", "EXCLUSIVE", i * 2 + 1, obj=name))
            rows.append(_row("PENDING", "EXCLUSIVE", i * 2 + 2, obj=name))
        out = self.run_tool(plan=make_plan(lock_rows=rows))
        self.assertLessEqual(mdl._byte_size(out), mdl.RESPONSE_BYTE_CAP)
        self.assertTrue(out["response_truncated_by_byte_cap"])
        self.assertIn("response:BYTE_CAP_TRUNCATED", out["limitations"])

    def test_row_fetch_limit_bounds_the_query(self):
        self.run_tool()
        for sql, _ in self.plan["executed"]:
            if "metadata_locks ml" in sql:
                self.assertIn("LIMIT %d" % mdl.LOCK_ROW_FETCH_LIMIT, sql)


if __name__ == "__main__":
    unittest.main(verbosity=2)
