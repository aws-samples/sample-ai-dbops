"""
Offline unit tests — MySQL HLL/purge 세션·SQL 귀속 (실DB/AWS 접속 없음).

검증 대상:
  1. SQL 리터럴 제거가 fail-closed 인가 (실패 시 원문 비노출).
  2. 수집 상한 (후보 20건, 이력 20건, LIMIT 21 로 잘림 탐지).
  3. P_S statement 이력의 현재 트랜잭션 귀속은 nesting 이 검증될 때만 주장하는가.
  4. 스냅샷을 연 최초 SQL 은 어떤 경로에서도 날조되지 않는가(항상 UNKNOWN).
  5. SHOW ENGINE INNODB STATUS 파서가 Read View 를 '관측'으로만 쓰고
     최장 트랜잭션을 blocker 로 단정하지 않는가.
  6. 사건당 30초 쿨다운(단일 프로세스 범위) 판정.
  7. 권한 부족/이력 유실이 빈 결과·0·정상으로 치환되지 않는가.
  8. 집계 메트릭 라벨에 세션 식별자(conn_id)/SQL 이 없는가.
"""

import io
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _AGENT_DIR not in sys.path:
    # 제품 모듈이 'security.*' 를 패키지 경로로 import 한다. ai-agent 디렉터리가 sys.path 에
    # 있어야 단독 수집(pytest 단일 파일)에서도 저장소의 실제 security 를 쓴다.
    sys.path.insert(0, _AGENT_DIR)

# 미설치 런타임 의존성(strands)만 제한적으로 스텁한다 — 데코레이터만 통과시킨다.
# boto3/pymysql/yaml/psycopg2 와 security 는 저장소/환경의 실모듈을 쓴다. 빈 ModuleType 으로
# 가리면 (1) 같은 세션의 다른 시험에서 실모듈 import 가 'unknown location' 으로 깨지고
# (2) 실제 import 실패가 가짜 통과로 덮인다.
if "strands" not in sys.modules:
    sys.modules["strands"] = types.ModuleType("strands")
if not hasattr(sys.modules["strands"], "tool"):
    sys.modules["strands"].tool = lambda f=None, **kw: (f if f else (lambda g: g))

# security 는 저장소 안의 실제 패키지다. 패키지 자체가 없을 때(ModuleNotFoundError)만 드러내고,
# 내부 ImportError 는 catch 하지 않는다 — 가짜 no-op 스텁으로 돌려 PASS 시키지 않는다.
import security.sql_validator  # noqa: F401,E402
import security.action_guard  # noqa: F401,E402

_TOOLS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")
sys.path.insert(0, _TOOLS_DIR)
_REPO_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")

import mysql_purge_session_evidence as ev  # noqa: E402
import mysql_diagnostic_tools as mdt  # noqa: E402


# ─────────────────────────────────────────────────────────────────────────────
# 1. redaction (fail-closed)
# ─────────────────────────────────────────────────────────────────────────────

class TestRedaction(unittest.TestCase):
    def test_string_and_numeric_literals_removed(self):
        r = ev.redact_sql("SELECT * FROM orders WHERE email='a@b.com' AND amount=12345")
        self.assertEqual(r["status"], ev.STATUS_REDACTED)
        self.assertNotIn("a@b.com", r["sql"])
        self.assertNotIn("12345", r["sql"])
        self.assertIn("orders", r["sql"])

    def test_hex_and_comment_literals_removed(self):
        r = ev.redact_sql("SELECT /* hint 'x' */ id FROM t1 WHERE k=0xDEADBEEF -- tail 'y'")
        self.assertEqual(r["status"], ev.STATUS_REDACTED)
        self.assertNotIn("DEADBEEF", r["sql"])
        self.assertNotIn("tail", r["sql"])

    def test_identifier_digits_preserved(self):
        r = ev.redact_sql("SELECT col_2 FROM t1 JOIN t2 ON t1.id = t2.id")
        self.assertIn("col_2", r["sql"])
        self.assertIn("t2", r["sql"])

    def test_fail_closed_on_unterminated_quote(self):
        # 리터럴 경계가 깨진 입력: 제거 실패를 감지하면 원문을 반환하지 않아야 한다.
        raw = "SELECT * FROM t WHERE name='unterminated_secret"
        r = ev.redact_sql(raw)
        self.assertEqual(r["status"], ev.STATUS_REDACTION_FAILED)
        self.assertIsNone(r["sql"])
        self.assertNotIn("unterminated_secret", str(r))

    def test_fail_closed_on_redaction_exception(self):
        with patch.object(ev, "_SQ_LITERAL_RE") as fake:
            fake.sub.side_effect = RuntimeError("boom")
            r = ev.redact_sql("SELECT 1 FROM t WHERE a='b'")
        self.assertEqual(r["status"], ev.STATUS_REDACTION_FAILED)
        self.assertIsNone(r["sql"])

    def test_none_is_not_observed_not_empty_string(self):
        r = ev.redact_sql(None)
        self.assertEqual(r["status"], ev.STATUS_NOT_OBSERVED)
        self.assertIsNone(r["sql"])
        self.assertIn("idle", r["reason"])

    def test_backtick_identifiers_masked_by_default(self):
        r = ev.redact_sql("SELECT `password_secret` FROM t")
        self.assertEqual(r["status"], ev.STATUS_REDACTED)
        self.assertNotIn("password_secret", r["sql"])
        self.assertEqual(r["sql"], "SELECT `?` FROM t")

    def test_backtick_identifiers_masked_alongside_quoted_literals(self):
        r = ev.redact_sql("SELECT `tenant_42`.`col` FROM `db1`.`t` "
                          "WHERE a=12345 AND b='secret-value'")
        self.assertEqual(r["status"], ev.STATUS_REDACTED)
        for leaked in ("tenant_42", "db1", "12345", "secret-value"):
            self.assertNotIn(leaked, r["sql"])

    def test_unbalanced_backtick_fails_closed(self):
        r = ev.redact_sql("SELECT `unbalanced_tenant FROM t")
        self.assertEqual(r["status"], ev.STATUS_REDACTION_FAILED)
        self.assertIsNone(r["sql"])
        self.assertNotIn("unbalanced_tenant", str(r))

    def test_unmasked_backtick_residual_fails_closed(self):
        # 마스킹 단계가 무력화되어도 잔여 검사가 원문 노출을 막아야 한다.
        # finditer 는 패치 전 원본을 캡처해 사용한다(패치 객체 자기호출 방지).
        real_finditer = ev._BACKTICK_IDENT_RE.finditer
        with patch.object(ev, "_BACKTICK_IDENT_RE") as fake:
            fake.sub.side_effect = lambda repl, text: text
            fake.finditer.side_effect = real_finditer
            r = ev.redact_sql("SELECT `tenant_42` FROM t")
        self.assertEqual(r["status"], ev.STATUS_REDACTION_FAILED)
        self.assertIsNone(r["sql"])
        self.assertNotIn("tenant_42", str(r))

    def test_unquoted_identifiers_remain_documented_limitation(self):
        # 인용되지 않은 식별자는 진단 목적상 남는다 — 보장 범위를 문서화한 대로 검증한다.
        r = ev.redact_sql("SELECT plain_col FROM plain_table WHERE k=1")
        self.assertIn("plain_table", r["sql"])
        # 줄바꿈/들여쓰기에 무관하게 한계 문구가 문서화되어 있는지 확인한다.
        module_doc = " ".join((ev.__doc__ or "").split())
        func_doc = " ".join((ev.redact_sql.__doc__ or "").split())
        self.assertIn("비노출을 보장하지 않는다", module_doc)
        self.assertIn("인용되지 않은 식별자는 남는다", func_doc)

    def test_opt_out_leaves_backtick_identifiers(self):
        r = ev.redact_sql("SELECT `tenant_42` FROM t", mask_backtick_identifiers=False)
        self.assertEqual(r["status"], ev.STATUS_REDACTED)
        self.assertIn("tenant_42", r["sql"])

    def test_bounded_length_and_truncation_flag(self):
        r = ev.redact_sql("".join(("SELECT ", ", ".join(f"c{i}" for i in range(400)), " FROM t")))
        self.assertTrue(r["truncated"])
        self.assertLessEqual(len(r["sql"]), ev.SQL_TEXT_MAX_LEN)


# ─────────────────────────────────────────────────────────────────────────────
# 2. 수집 상한
# ─────────────────────────────────────────────────────────────────────────────

class TestBounds(unittest.TestCase):
    def test_queries_use_limit_21(self):
        self.assertIn("LIMIT 21", ev.build_candidate_query())
        self.assertIn("LIMIT 21", ev.build_statement_history_query())
        self.assertEqual(ev.CANDIDATE_FETCH_LIMIT, ev.CANDIDATE_REPORT_LIMIT + 1)
        self.assertEqual(ev.HISTORY_FETCH_LIMIT, ev.HISTORY_REPORT_LIMIT + 1)

    def test_candidate_query_does_not_filter_idle_transactions(self):
        self.assertNotIn("trx_query IS NOT NULL", ev.build_candidate_query())

    def test_history_table_allowlist(self):
        ev.build_statement_history_query("events_statements_history_long")
        with self.assertRaises(ValueError):
            ev.build_statement_history_query("mysql.user WHERE 1=1 -- ")

    def test_candidates_capped_at_20_with_truncation_flag(self):
        rows = [{"connection_id": i, "ps_thread_id": 100 + i, "trx_age_seconds": i}
                for i in range(21)]
        out = ev.normalize_candidates(rows)
        self.assertEqual(out["returned"], 20)
        self.assertTrue(out["truncated"])
        self.assertTrue(all(c["evidence_level"] == ev.EVIDENCE_CANDIDATE
                            for c in out["candidates"]))
        self.assertTrue(all(c["purge_blocker_determination"] == "NOT_DETERMINED"
                            for c in out["candidates"]))

    def test_candidates_none_is_error_not_empty(self):
        out = ev.normalize_candidates(None)
        self.assertEqual(out["status"], ev.STATUS_ERROR)
        self.assertIn("후보 없음", out["note"])

    def test_history_capped_at_20_with_truncation_flag(self):
        rows = [{"EVENT_ID": i, "NESTING_EVENT_ID": 5, "NESTING_EVENT_TYPE": "TRANSACTION",
                 "SQL_TEXT": "SELECT 1"} for i in range(21)]
        out = ev.attribute_statement_history(77, {"EVENT_ID": 5}, rows)
        self.assertEqual(out["returned"], 20)
        self.assertTrue(out["truncated"])


# ─────────────────────────────────────────────────────────────────────────────
# 3~4. 현재 트랜잭션 귀속 / 최초 SQL 날조 금지
# ─────────────────────────────────────────────────────────────────────────────

class TestStatementAttribution(unittest.TestCase):
    def test_verified_only_when_nesting_matches(self):
        rows = [{"EVENT_ID": 11, "NESTING_EVENT_ID": 5, "NESTING_EVENT_TYPE": "TRANSACTION",
                 "SQL_TEXT": "SELECT a FROM t WHERE id=1"}]
        out = ev.attribute_statement_history(77, {"EVENT_ID": 5}, rows)
        self.assertEqual(out["link_status"], "VERIFIED_CURRENT_TRANSACTION")
        self.assertEqual(out["statements"][0]["attribution"], "VERIFIED_CURRENT_TRANSACTION")

    def test_unverified_when_nesting_id_differs(self):
        rows = [{"EVENT_ID": 11, "NESTING_EVENT_ID": 4, "NESTING_EVENT_TYPE": "TRANSACTION",
                 "SQL_TEXT": "SELECT 1"}]
        out = ev.attribute_statement_history(77, {"EVENT_ID": 5}, rows)
        self.assertEqual(out["link_status"], "UNVERIFIED_LINK")
        self.assertEqual(out["statements"][0]["attribution"], "UNVERIFIED_LINK")
        self.assertEqual(out["verified_current_transaction_count"], 0)

    def test_no_transaction_event_blocks_attribution(self):
        rows = [{"EVENT_ID": 11, "NESTING_EVENT_ID": 4, "NESTING_EVENT_TYPE": "TRANSACTION",
                 "SQL_TEXT": "SELECT 1"}]
        out = ev.attribute_statement_history(77, None, rows)
        self.assertEqual(out["link_status"], "NO_TRANSACTION_EVENT")

    def test_empty_history_is_history_lost_not_no_sql(self):
        out = ev.attribute_statement_history(77, {"EVENT_ID": 5}, [])
        self.assertEqual(out["link_status"], ev.STATUS_HISTORY_LOST)
        self.assertIn("아니다", out["snapshot_opening_sql_reason"])

    def test_not_instrumented_is_explicit(self):
        out = ev.attribute_statement_history(77, {"EVENT_ID": 5}, None, history_available=False)
        self.assertEqual(out["link_status"], ev.STATUS_NOT_INSTRUMENTED)

    def test_none_history_rows_is_history_lost(self):
        out = ev.attribute_statement_history(77, {"EVENT_ID": 5}, None)
        self.assertEqual(out["link_status"], ev.STATUS_HISTORY_LOST)

    def test_snapshot_opening_sql_never_fabricated(self):
        rows = [{"EVENT_ID": 11, "NESTING_EVENT_ID": 5, "NESTING_EVENT_TYPE": "TRANSACTION",
                 "SQL_TEXT": "SELECT * FROM fixture"}]
        for trx_event, hist, avail in (
            ({"EVENT_ID": 5}, rows, True),
            (None, rows, True),
            ({"EVENT_ID": 5}, [], True),
            ({"EVENT_ID": 5}, None, False),
        ):
            out = ev.attribute_statement_history(77, trx_event, hist, history_available=avail)
            self.assertEqual(out["snapshot_opening_sql"], "UNKNOWN")
            self.assertIsNotNone(out["snapshot_opening_sql_reason"])

    def test_history_sql_is_redacted(self):
        rows = [{"EVENT_ID": 11, "NESTING_EVENT_ID": 5, "NESTING_EVENT_TYPE": "TRANSACTION",
                 "SQL_TEXT": "SELECT * FROM t WHERE token='SECRET-TOKEN-1'"}]
        out = ev.attribute_statement_history(77, {"EVENT_ID": 5}, rows)
        self.assertNotIn("SECRET-TOKEN-1", str(out))


# ─────────────────────────────────────────────────────────────────────────────
# 5. INNODB STATUS Read View 파서 (opt-in)
# ─────────────────────────────────────────────────────────────────────────────

_STATUS_OK = """
------------
TRANSACTIONS
------------
---TRANSACTION 421011, ACTIVE 312 sec
MySQL thread id 77, OS thread handle 1, query id 9 app 10.0.0.1 Sleep
Trx read view will not see trx with id >= 421012, sees < 421005
---TRANSACTION 421013, ACTIVE 3 sec
MySQL thread id 78, OS thread handle 2, query id 10
END OF INNODB MONITOR OUTPUT
"""


class TestInnodbStatusParser(unittest.TestCase):
    def test_read_view_observed_per_block(self):
        out = ev.parse_innodb_status_read_views(_STATUS_OK)
        self.assertEqual(out["status"], ev.STATUS_OK)
        by_thread = {t["mysql_thread_id"]: t for t in out["transactions"]}
        self.assertTrue(by_thread[77]["read_view_observed"])
        self.assertEqual(by_thread[77]["evidence_level"], ev.EVIDENCE_READ_VIEW_OBSERVED)
        self.assertFalse(by_thread[78]["read_view_observed"])
        self.assertEqual(by_thread[78]["evidence_level"], ev.EVIDENCE_CANDIDATE)

    def test_oldest_transaction_is_not_declared_blocker(self):
        out = ev.parse_innodb_status_read_views(_STATUS_OK)
        self.assertTrue(all(t["purge_blocker_determination"] == "NOT_DETERMINED"
                            for t in out["transactions"]))
        self.assertIn("blocker", out["note"])

    def test_incomplete_output_is_truncated_status(self):
        partial = _STATUS_OK.replace("END OF INNODB MONITOR OUTPUT", "")
        out = ev.parse_innodb_status_read_views(partial)
        self.assertEqual(out["status"], ev.STATUS_TRUNCATED)
        self.assertFalse(out["complete_output"])

    def test_missing_and_empty_output_are_distinguished(self):
        self.assertEqual(ev.parse_innodb_status_read_views(None)["status"],
                         ev.STATUS_NOT_OBSERVED)
        self.assertEqual(ev.parse_innodb_status_read_views("   ")["status"],
                         ev.STATUS_NOT_SUPPORTED)


# ─────────────────────────────────────────────────────────────────────────────
# 6. 쿨다운
# ─────────────────────────────────────────────────────────────────────────────

class TestCooldown(unittest.TestCase):
    def test_min_interval_is_30_seconds(self):
        self.assertEqual(ev.MIN_COOLDOWN_SECONDS, 30)

    def test_first_run_allowed_then_blocked_within_30s(self):
        store = {}
        first = ev.check_incident_cooldown("inc-1", 1000.0, store)
        self.assertTrue(first["allowed"])
        store["inc-1"] = 1000.0
        again = ev.check_incident_cooldown("inc-1", 1029.0, store)
        self.assertFalse(again["allowed"])
        self.assertEqual(again["reason"], "COOLDOWN_ACTIVE")
        self.assertAlmostEqual(again["retry_after_seconds"], 1.0, places=3)

    def test_allowed_after_30s(self):
        out = ev.check_incident_cooldown("inc-1", 1030.0, {"inc-1": 1000.0})
        self.assertTrue(out["allowed"])

    def test_clock_skew_blocked(self):
        out = ev.check_incident_cooldown("inc-1", 990.0, {"inc-1": 1000.0})
        self.assertFalse(out["allowed"])
        self.assertEqual(out["reason"], "CLOCK_SKEW")

    def test_scope_disclaims_concurrency_guard(self):
        out = ev.check_incident_cooldown("inc-1", 1000.0, {})
        self.assertIn("동시 실행 방지 아님", out["scope"])


# ─────────────────────────────────────────────────────────────────────────────
# 7. Tool 레벨 (mock 연결)
# ─────────────────────────────────────────────────────────────────────────────

def _fake_conn(candidate_rows, trx_event=None, history_rows=None,
               innodb_status_text=None, candidate_error=None, history_error=None):
    cursor = MagicMock()
    cursor._last_sql = ""
    executed = []

    def execute(sql, *args, **kwargs):
        cursor._last_sql = sql
        executed.append(sql)
        if "innodb_trx" in sql and candidate_error:
            raise candidate_error
        if "events_statements_history" in sql and history_error:
            raise history_error

    def fetchall():
        if "innodb_trx" in cursor._last_sql:
            return candidate_rows
        if "events_statements" in cursor._last_sql:
            return history_rows
        return []

    def fetchone():
        if "events_transactions_current" in cursor._last_sql:
            return trx_event
        if "INNODB STATUS" in cursor._last_sql:
            return {"Status": innodb_status_text}
        return None

    cursor.execute.side_effect = execute
    cursor.fetchall.side_effect = fetchall
    cursor.fetchone.side_effect = fetchone

    cm = MagicMock()
    cm.__enter__.return_value = cursor
    cm.__exit__.return_value = False
    conn = MagicMock()
    conn.cursor.return_value = cm
    return conn, executed


_CANDIDATE_ROW = {
    "connection_id": 77, "ps_thread_id": 177, "trx_id": "421011",
    "trx_state": "RUNNING", "trx_isolation_level": "REPEATABLE READ",
    "trx_age_seconds": 312, "trx_rows_locked": 0, "trx_rows_modified": 0,
    "PROCESSLIST_USER": "app", "PROCESSLIST_COMMAND": "Sleep",
    "current_trx_sql": None,
    "current_process_sql": "SELECT * FROM fixture WHERE k='SECRET-VALUE'",
}


class TestToolLevel(unittest.TestCase):
    def setUp(self):
        mdt._PURGE_EVIDENCE_LAST_RUN.clear()

    def test_readonly_credential_used(self):
        conn, _ = _fake_conn([_CANDIDATE_ROW])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn) as getconn:
            mdt.get_mysql_purge_session_evidence("inc-ro")
        self.assertEqual(getconn.call_args.args[0], "readonly")

    def test_backtick_identifier_not_leaked_by_tool(self):
        row = dict(_CANDIDATE_ROW,
                   current_process_sql="SELECT * FROM `tenant_42`.`orders` WHERE k='SECRET-VALUE'")
        conn, _ = _fake_conn([row])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-ident")
        rendered = str(out)
        self.assertNotIn("tenant_42", rendered)
        self.assertNotIn("SECRET-VALUE", rendered)

    def test_no_raw_sql_literal_in_output(self):
        conn, _ = _fake_conn([_CANDIDATE_ROW])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-redact")
        self.assertNotIn("SECRET-VALUE", str(out))
        sql_field = out["candidates"]["candidates"][0]["current_process_sql"]
        self.assertEqual(sql_field["status"], ev.STATUS_REDACTED)
        self.assertIn("?", sql_field["sql"])

    def test_cooldown_blocks_immediate_repeat(self):
        conn, _ = _fake_conn([_CANDIDATE_ROW])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            first = mdt.get_mysql_purge_session_evidence("inc-cool")
            second = mdt.get_mysql_purge_session_evidence("inc-cool")
        self.assertEqual(first["status"], "OK")
        self.assertEqual(second["status"], "COOLDOWN")
        self.assertFalse(second["cooldown"]["allowed"])
        self.assertIn("동시 실행 방지 장치가 아니다", second["note"])

    def test_no_kill_or_ddl_statements_executed(self):
        conn, executed = _fake_conn([_CANDIDATE_ROW])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            mdt.get_mysql_purge_session_evidence("inc-ro2")
        joined = " ".join(executed).upper()
        for forbidden in ("KILL", "ALTER", "DROP", "CREATE", "UPDATE ", "DELETE ", "SET GLOBAL"):
            self.assertNotIn(forbidden, joined)

    def test_innodb_status_is_opt_in(self):
        conn, executed = _fake_conn([_CANDIDATE_ROW], innodb_status_text=_STATUS_OK)
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-optout")
        self.assertNotIn("INNODB STATUS", " ".join(executed))
        self.assertIsNone(out["innodb_status"])
        self.assertIn("innodb_status:NOT_COLLECTED(opt-in)", out["summary"]["limitations"])

    def test_innodb_status_opt_in_elevates_evidence_level(self):
        conn, executed = _fake_conn([_CANDIDATE_ROW], innodb_status_text=_STATUS_OK)
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-optin", include_innodb_status=True)
        self.assertIn("SHOW ENGINE INNODB STATUS", " ".join(executed))
        self.assertEqual(out["summary"]["evidence_level"], ev.EVIDENCE_READ_VIEW_OBSERVED)
        self.assertEqual(out["summary"]["purge_blocker_determination"], "NOT_DETERMINED")

    def test_permission_denied_not_reported_as_empty(self):
        conn, _ = _fake_conn(None, candidate_error=Exception(
            "SELECT command denied to user 'ro'@'%' for table 'innodb_trx'"))
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-denied")
        self.assertEqual(out["status"], ev.STATUS_PERMISSION_DENIED)
        self.assertEqual(out["candidates"]["returned"], 0)
        self.assertIn("아니다", out["candidates"]["note"])
        self.assertEqual(out["summary"]["evidence_level"], ev.EVIDENCE_UNKNOWN_PARTIAL)

    def test_query_error_message_body_not_leaked(self):
        # 예외 메시지에 SQL/식별자가 섞여 있어도 결과에 원문이 실려서는 안 된다.
        conn, _ = _fake_conn(None, candidate_error=Exception(
            "You have an error near: SELECT secret_col FROM vault WHERE token='LEAK-1'"))
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-leak")
        rendered = str(out)
        self.assertNotIn("LEAK-1", rendered)
        self.assertNotIn("secret_col", rendered)
        self.assertEqual(out["error_type"], "Exception")

    def test_innodb_status_error_message_body_not_leaked(self):
        conn, _ = _fake_conn([_CANDIDATE_ROW])
        boom = Exception("PROCESS denied: SHOW ENGINE INNODB STATUS token='LEAK-2'")
        cursor = conn.cursor().__enter__()
        passthrough = cursor.execute.side_effect

        def raise_on_status(sql, *a, **kw):
            if "INNODB STATUS" in sql:
                raise boom
            return passthrough(sql, *a, **kw)

        cursor.execute.side_effect = raise_on_status
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-leak2", include_innodb_status=True)
        self.assertNotIn("LEAK-2", str(out))
        self.assertEqual(out["innodb_status"]["error_type"], "Exception")
        self.assertEqual(out["summary"]["evidence_level"], ev.EVIDENCE_CANDIDATE)

    def test_connection_failure_is_error_status_not_empty(self):
        with patch.object(mdt, "_get_mysql_connection",
                          side_effect=Exception("could not connect: host=db pw='LEAK-3'")):
            out = mdt.get_mysql_purge_session_evidence("inc-noconn")
        self.assertEqual(out["status"], ev.STATUS_ERROR)
        self.assertNotIn("LEAK-3", str(out))
        self.assertEqual(out["error_type"], "Exception")
        self.assertEqual(out["candidates"]["returned"], 0)
        self.assertEqual(out["summary"]["evidence_level"], ev.EVIDENCE_UNKNOWN_PARTIAL)
        self.assertTrue(out["summary"]["partial"])

    def test_incident_id_optional_falls_back_to_shared_bucket(self):
        conn, _ = _fake_conn([_CANDIDATE_ROW])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            first = mdt.get_mysql_purge_session_evidence()
            second = mdt.get_mysql_purge_session_evidence()
        self.assertEqual(first["status"], "OK")
        self.assertEqual(second["status"], "COOLDOWN")
        self.assertIn("unscoped", mdt._PURGE_EVIDENCE_LAST_RUN)

    def test_history_failure_degrades_to_not_instrumented(self):
        conn, _ = _fake_conn([_CANDIDATE_ROW], trx_event={"EVENT_ID": 5},
                             history_error=Exception("Table 'events_statements_history' doesn't exist"))
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-nohist")
        self.assertEqual(out["statement_history"][0]["link_status"], ev.STATUS_NOT_INSTRUMENTED)
        self.assertEqual(out["summary"]["snapshot_opening_sql"], "UNKNOWN")
        self.assertTrue(out["summary"]["partial"])

    def test_missing_ps_thread_id_recorded_explicitly(self):
        row = dict(_CANDIDATE_ROW, ps_thread_id=None)
        conn, _ = _fake_conn([row])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-nothread")
        self.assertEqual(out["statement_history"][0]["link_status"], ev.STATUS_NOT_OBSERVED)

    def test_connection_always_closed(self):
        conn, _ = _fake_conn([_CANDIDATE_ROW])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            mdt.get_mysql_purge_session_evidence("inc-close")
        conn.close.assert_called_once()

    # [residual-closure-20261105] 플래그 검증 호출부 복원 회귀 방지.
    #   유효한 단어('false'/'no'/'off'/'0' 와 'true'/'yes'/'on'/'1')는 helper 해석대로
    #   bool 로 바뀌고, 해석할 수 없는 문자열만 InvalidArgument 로 거절된다.

    def test_unparseable_flag_is_refused_before_connecting(self):
        with patch.object(mdt, "_get_mysql_connection") as getconn:
            out = mdt.get_mysql_purge_session_evidence(
                "inc-badflag", include_innodb_status="probably")
        getconn.assert_not_called()
        self.assertEqual(out["error_type"], "InvalidArgument")
        self.assertEqual(out["candidates"], [])
        self.assertTrue(out["input_validation"]["rejected"])

    def test_false_string_does_not_enable_innodb_status(self):
        conn, executed = _fake_conn([_CANDIDATE_ROW], innodb_status_text=_STATUS_OK)
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence(
                "inc-falsestr", include_innodb_status="false")
        self.assertNotIn("SHOW ENGINE INNODB STATUS", " ".join(executed))
        self.assertIsNone(out["innodb_status"])

    def test_false_string_does_not_enable_statement_history(self):
        conn, executed = _fake_conn([_CANDIDATE_ROW], trx_event={"EVENT_ID": 5},
                                    history_rows=[])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence(
                "inc-nohiststr", include_statement_history="false")
        self.assertNotIn("events_statements", " ".join(executed))
        self.assertEqual(out["statement_history"], [])

    def test_true_string_is_accepted_as_opt_in(self):
        conn, executed = _fake_conn([_CANDIDATE_ROW], innodb_status_text=_STATUS_OK)
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence(
                "inc-truestr", include_innodb_status="true")
        self.assertIn("SHOW ENGINE INNODB STATUS", " ".join(executed))
        self.assertEqual(out["status"], "OK")

    def test_refused_flag_does_not_consume_the_cooldown_slot(self):
        with patch.object(mdt, "_get_mysql_connection"):
            refused = mdt.get_mysql_purge_session_evidence(
                "inc-cooldown-keep", include_statement_history="nah")
        self.assertEqual(refused["error_type"], "InvalidArgument")
        conn, _ = _fake_conn([_CANDIDATE_ROW])
        with patch.object(mdt, "_get_mysql_connection", return_value=conn):
            out = mdt.get_mysql_purge_session_evidence("inc-cooldown-keep")
        self.assertEqual(out["status"], "OK")


# ─────────────────────────────────────────────────────────────────────────────
# 8. 메트릭 정의 (offline 파일 검사)
# ─────────────────────────────────────────────────────────────────────────────

class TestMetricDefinitions(unittest.TestCase):
    def _load(self):
        import yaml
        path = os.path.join(_REPO_ROOT, "custom-metrics", "mysql", "standard.yaml")
        with io.open(path, encoding="utf-8") as f:
            docs = list(yaml.safe_load_all(f))
        merged = {}
        for d in docs:
            if isinstance(d, dict):
                merged.update(d)
        return merged

    def test_legacy_readview_holder_name_and_labels_preserved(self):
        spec = self._load()["mysql_std_readview_holder"]
        labels = [list(m.keys())[0] for m in spec["metrics"]
                  if list(m.values())[0].get("usage") == "LABEL"]
        self.assertIn("conn_id", labels)

    def test_aggregate_metric_has_no_session_or_sql_labels(self):
        spec = self._load()["mysql_std_open_trx_age_aggregate"]
        labels = [list(m.keys())[0] for m in spec["metrics"]
                  if list(m.values())[0].get("usage") == "LABEL"]
        self.assertEqual(sorted(labels), ["isolation_level", "state"])
        for forbidden in ("conn_id", "pid", "thread_id", "sql", "query", "digest", "user", "host"):
            self.assertNotIn(forbidden, labels)
        self.assertIn("LIMIT 20", spec["query"])

    def test_readview_holder_description_no_longer_claims_holder_proof(self):
        spec = self._load()["mysql_std_readview_holder"]
        descriptions = " ".join(list(m.values())[0].get("description", "")
                                for m in spec["metrics"])
        self.assertNotIn("HLL/purge 차단", descriptions)



# ─────────────────────────────────────────────────────────────────────────────
# blocker_assessment (v5 MY09 회귀: NOT_DETERMINED 만 보고 정답 가설 반증)
# ─────────────────────────────────────────────────────────────────────────────

class TestBlockerAssessment(unittest.TestCase):
    def _cands(self, age, iso="REPEATABLE READ"):
        return {"status": ev.STATUS_OK, "returned": 1, "candidates": [
            {"connection_id": 77, "trx_id": "t1", "trx_started": "2026-11-12 18:49:29",
             "trx_age_seconds": age, "trx_isolation_level": iso, "trx_rows_modified": 0}]}

    def test_old_snapshot_trx_is_likely(self):
        a = ev.assess_blocker_likelihood(self._cands(402))
        self.assertEqual(a["status"], "LIKELY")
        self.assertEqual(a["connection_id"], 77)
        self.assertIn("확정이 아니다", a["note"])

    def test_young_or_read_committed_is_not_likely(self):
        self.assertEqual(ev.assess_blocker_likelihood(self._cands(60))["status"], "NOT_LIKELY_IN_SAMPLE")
        self.assertEqual(ev.assess_blocker_likelihood(self._cands(900, "READ COMMITTED"))["status"],
                         "NOT_LIKELY_IN_SAMPLE")

    def test_read_view_observed_counts_even_without_rr(self):
        status = {"transactions": [{"mysql_thread_id": 77, "read_view_observed": True}]}
        a = ev.assess_blocker_likelihood(self._cands(900, "READ COMMITTED"), status)
        self.assertEqual(a["status"], "LIKELY")

    def test_no_candidates_is_not_assessed(self):
        a = ev.assess_blocker_likelihood({"status": ev.STATUS_NOT_OBSERVED, "candidates": []})
        self.assertEqual(a["status"], "NOT_ASSESSED")

    def test_summary_carries_assessment_and_keeps_not_determined(self):
        s = ev.summarize_evidence(self._cands(402))
        self.assertEqual(s["purge_blocker_determination"], "NOT_DETERMINED")
        self.assertEqual(s["blocker_assessment"]["status"], "LIKELY")


if __name__ == "__main__":
    unittest.main(verbosity=2)
