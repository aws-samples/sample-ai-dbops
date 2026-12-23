"""
Unit tests for get_pg_vacuum_horizon_sessions() — PG VACUUM horizon session attribution.

Design source: dbops-workshop-additional-scenarios-20261016/05_hll_vacuum_session_attribution_ko.md
(PostgreSQL half). No DB/AWS access: the psycopg2 connection is replaced by a stub whose
cursor dispatches on the SQL text, so these tests exercise only this repo's own
classification / bounding / redaction / status logic.

Covered:
  1. backend_xmin = NULL with backend_xid != NULL is NOT dropped (xid_only cohort,
     counted as holding evidence) — the main miss the design doc warns about.
  2. An old session with both XID fields NULL is reported as no_holding_evidence and is
     never presented as a holder.
  3. 20-session bound: 21 fetched rows -> exactly 20 reported, truncated=True,
     collection_status=TRUNCATED, attribution level CANDIDATES_TRUNCATED.
  4. observed_sql_kind classification (current / last_observed / unknown) and
     snapshot_opening_sql always UNKNOWN / HISTORY_NOT_AVAILABLE.
  5. SQL redaction: string/numeric/dollar-quoted literals masked, raw literal never
     returned, unbalanced quoting fails closed.
  6. Native rds_tools.postgres_get_av_diag(): absent -> NOT_AVAILABLE; present but not
     opted in -> NOT_RUN; present + opt-in -> executed rows surfaced.
  7. Permission failure on a non-session source -> status kept, level PARTIAL,
     non_session_holders value stays None (not an empty "no holders" list).
  8. Read-only guarantee: no write/DDL/kill statement is ever executed, and the result
     never names a single definitive blocker.
"""

import datetime
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import db_diagnostic_tools as ddt  # noqa: E402


NOW = datetime.datetime(2026, 10, 16, 3, 0, 0, tzinfo=datetime.timezone.utc)


def _session(pid, xmin=None, xid=None, state="idle in transaction", query="SELECT 1",
             xact_age=600.0):
    """One pg_stat_activity row as the module's SQL would return it."""
    if state == "active":
        kind = "current"
    elif state is None or state == "disabled" or query is None:
        kind = "unknown"
    else:
        kind = "last_observed"
    return {
        "observed_at": NOW,
        "datname": "appdb",
        "pid": pid,
        "backend_start": NOW - datetime.timedelta(seconds=3600),
        "xact_start": NOW - datetime.timedelta(seconds=xact_age),
        "usename": "app",
        "application_name": "batch",
        "client_addr": "10.0.0.5",
        "backend_type": "client backend",
        "state": state,
        "wait_event_type": "Client",
        "wait_event": "ClientRead",
        "backend_xid": xid,
        "backend_xid_age": 1500 if xid else None,
        "backend_xmin": xmin,
        "backend_xmin_age": 1200 if xmin else None,
        "xact_age_seconds": xact_age,
        "query_start": NOW - datetime.timedelta(seconds=xact_age),
        "state_change": NOW - datetime.timedelta(seconds=xact_age - 1),
        "observed_sql": query,
        "observed_sql_kind": kind,
    }


def _make_conn(sessions, slots=None, prepared=None, feedback=None,
               native_signatures=None, native_rows=None, fail_on=()):
    """
    Stub connection. `fail_on` is a tuple of SQL substrings that must raise, used to
    simulate PERMISSION_DENIED / NOT_SUPPORTED without touching a DB.
    """
    executed = []
    cursor = MagicMock()
    state = {"last": ""}

    def execute(sql, params=None):
        executed.append(sql)
        state["last"] = sql
        for frag in fail_on:
            if frag in sql:
                raise Exception("simulated failure: permission denied for " + frag)

    def fetchall():
        sql = state["last"]
        if "pg_stat_activity" in sql:
            return list(sessions)
        if "pg_replication_slots" in sql:
            return list(slots or [])
        if "pg_prepared_xacts" in sql:
            return list(prepared or [])
        if "pg_stat_replication" in sql:
            return list(feedback or [])
        if "pg_proc" in sql:
            return list(native_signatures or [])
        if "postgres_get_av_diag" in sql:
            return list(native_rows or [])
        return []

    cursor.execute.side_effect = execute
    cursor.fetchall.side_effect = fetchall

    cm = MagicMock()
    cm.__enter__.return_value = cursor
    cm.__exit__.return_value = False
    conn = MagicMock()
    conn.cursor.return_value = cm
    conn.notices = ["NOTICE:  no aggressive vacuum blocker found"]
    return conn, executed


def _run(conn, **kwargs):
    with patch.object(ddt, "_get_db_connection", return_value=conn):
        return ddt.get_pg_vacuum_horizon_sessions(**kwargs)


class TestXidOnlySession(unittest.TestCase):
    """backend_xmin NULL + backend_xid non-NULL must survive (write txn holder)."""

    def test_xid_only_session_is_kept_and_counted(self):
        conn, _ = _make_conn([_session(101, xmin=None, xid="4242")])
        r = _run(conn)
        self.assertEqual(r["session_candidate_count"], 1)
        cand = r["session_candidates"][0]
        self.assertEqual(cand["pid"], 101)
        self.assertIsNone(cand["backend_xmin"])
        self.assertEqual(cand["backend_xid"], "4242")
        self.assertEqual(cand["holding_cohort"], "xid_only")
        self.assertTrue(cand["holding_evidence_in_sample"])
        self.assertEqual(r["cohort_summary"]["xid_only"], 1)
        self.assertEqual(r["attribution"]["holding_evidence_sessions"], 1)
        self.assertEqual(r["attribution"]["level"], "CANDIDATE")

    def test_identity_key_includes_backend_start(self):
        conn, _ = _make_conn([_session(101, xid="4242")])
        cand = _run(conn)["session_candidates"][0]
        self.assertTrue(cand["identity_key"].startswith("101@"))
        self.assertIn("2026-10-16", cand["identity_key"])

    def test_cohorts_for_all_combinations(self):
        conn, _ = _make_conn([
            _session(1, xmin="100", xid="200"),
            _session(2, xmin=None, xid="201"),
            _session(3, xmin="102", xid=None),
            _session(4, xmin=None, xid=None),
        ])
        r = _run(conn)
        got = {c["pid"]: c["holding_cohort"] for c in r["session_candidates"]}
        self.assertEqual(got, {1: "xmin_and_xid", 2: "xid_only",
                               3: "xmin_only", 4: "no_holding_evidence"})
        self.assertEqual(r["attribution"]["holding_evidence_sessions"], 3)


class TestNoFalseAttribution(unittest.TestCase):
    def test_old_session_without_xid_fields_is_not_a_holder(self):
        conn, _ = _make_conn([_session(55, xmin=None, xid=None, xact_age=9999)])
        r = _run(conn)
        cand = r["session_candidates"][0]
        self.assertEqual(cand["holding_cohort"], "no_holding_evidence")
        self.assertFalse(cand["holding_evidence_in_sample"])
        self.assertEqual(r["attribution"]["level"], "NO_HOLDING_EVIDENCE_IN_SAMPLE")
        self.assertEqual(r["attribution"]["holding_evidence_sessions"], 0)

    def test_result_never_names_a_single_blocker(self):
        conn, _ = _make_conn([_session(1, xmin="100"), _session(2, xmin="101")])
        r = _run(conn)
        for forbidden in ("blocker", "root_cause", "culprit", "responsible_pid"):
            self.assertNotIn(forbidden, r)
        self.assertIn("후보", r["attribution"]["note"])

    def test_permission_failure_is_not_no_holders(self):
        conn, _ = _make_conn([_session(1, xmin="100")],
                             fail_on=("pg_replication_slots",))
        r = _run(conn)
        self.assertTrue(r["source_status"]["pg_replication_slots"].startswith("UNAVAILABLE"))
        self.assertIsNone(r["non_session_holders"]["replication_slots"])
        self.assertEqual(r["collection_status"], "PARTIAL")
        self.assertEqual(r["attribution"]["level"], "CANDIDATE_PARTIAL")
        self.assertIn("pg_replication_slots", r["attribution"]["degraded_sources"])

    def test_session_query_failure_yields_unknown_not_empty_ok(self):
        conn, _ = _make_conn([], fail_on=("pg_stat_activity",))
        r = _run(conn)
        self.assertEqual(r["collection_status"], "UNKNOWN")
        self.assertEqual(r["attribution"]["level"], "UNKNOWN")
        self.assertEqual(r["session_candidate_count"], 0)


class TestBounding(unittest.TestCase):
    def test_21_rows_truncate_to_20(self):
        conn, _ = _make_conn([_session(1000 + i, xmin=str(i)) for i in range(21)])
        r = _run(conn)
        self.assertEqual(r["session_candidate_count"], 20)
        self.assertTrue(r["truncated"])
        self.assertEqual(r["collection_status"], "TRUNCATED")
        self.assertEqual(r["attribution"]["level"], "CANDIDATES_TRUNCATED")

    def test_20_rows_are_not_truncated(self):
        conn, _ = _make_conn([_session(1000 + i, xmin=str(i)) for i in range(20)])
        r = _run(conn)
        self.assertEqual(r["session_candidate_count"], 20)
        self.assertFalse(r["truncated"])
        self.assertEqual(r["collection_status"], "OK")

    def test_fetch_limit_is_limit_plus_one(self):
        conn, executed = _make_conn([_session(1)])
        _run(conn)
        activity_sql = [s for s in executed if "pg_stat_activity" in s]
        self.assertEqual(len(activity_sql), 1)
        self.assertIn("LIMIT %s", activity_sql[0])
        r = _run(conn)
        self.assertEqual(r["limits"]["rows_fetched_for_truncation_check"], 21)
        self.assertEqual(r["limits"]["max_sessions_reported"], 20)

    def test_statement_timeout_is_set(self):
        conn, executed = _make_conn([_session(1)])
        _run(conn)
        self.assertTrue(any("SET statement_timeout = 2000" in s for s in executed))


class TestSqlClassification(unittest.TestCase):
    def test_kinds(self):
        conn, _ = _make_conn([
            _session(1, xmin="1", state="active", query="SELECT a FROM t"),
            _session(2, xmin="2", state="idle in transaction", query="SELECT b FROM t"),
            _session(3, xmin="3", state="idle in transaction", query=None),
        ])
        r = _run(conn)
        kinds = {c["pid"]: c["observed_sql_kind"] for c in r["session_candidates"]}
        self.assertEqual(kinds, {1: "current", 2: "last_observed", 3: "unknown"})

    def test_null_sql_stays_none_not_empty_string(self):
        conn, _ = _make_conn([_session(3, xmin="3", query=None)])
        self.assertIsNone(_run(conn)["session_candidates"][0]["observed_sql_masked"])

    def test_snapshot_opening_sql_is_always_unknown(self):
        conn, _ = _make_conn([_session(1, xmin="1", state="active",
                                       query="SELECT * FROM t")])
        r = _run(conn)
        self.assertEqual(r["snapshot_opening_sql"]["status"], "UNKNOWN")
        self.assertEqual(r["snapshot_opening_sql"]["reason"], "HISTORY_NOT_AVAILABLE")


class TestRedaction(unittest.TestCase):
    def test_string_and_numeric_literals_are_masked(self):
        raw = "SELECT * FROM orders WHERE email='user@example.com' AND id=4242"
        conn, _ = _make_conn([_session(1, xmin="1", query=raw)])
        masked = _run(conn)["session_candidates"][0]["observed_sql_masked"]
        self.assertNotIn("user@example.com", masked)
        self.assertNotIn("4242", masked)
        self.assertIn("FROM orders", masked)

    def test_escaped_quote_literal_is_masked(self):
        raw = "SELECT 1 FROM t WHERE name='O''Brien'"
        self.assertEqual(ddt._mask_sql_literals(raw), "SELECT ? FROM t WHERE name=?")

    def test_dollar_quoted_body_is_masked(self):
        raw = "DO $tag$ secret_token_abc $tag$"
        masked = ddt._mask_sql_literals(raw)
        self.assertNotIn("secret_token_abc", masked)

    def test_unbalanced_quote_fails_closed(self):
        self.assertEqual(ddt._mask_sql_literals("SELECT * FROM t WHERE s='unclosed"),
                         "REDACTED: unbalanced_literal")

    def test_identifiers_with_digits_survive(self):
        self.assertEqual(ddt._mask_sql_literals("SELECT col1 FROM tbl2"),
                         "SELECT col1 FROM tbl2")

    def test_masked_sql_is_length_capped(self):
        raw = "SELECT " + ("x" * 2000)
        self.assertEqual(len(ddt._mask_sql_literals(raw)), 512)

    def test_raw_sql_key_is_not_returned(self):
        raw = "SELECT * FROM t WHERE token='sensitive'"
        conn, _ = _make_conn([_session(1, xmin="1", query=raw)])
        cand = _run(conn)["session_candidates"][0]
        self.assertNotIn("observed_sql", cand)
        self.assertNotIn("sensitive", repr(cand))


class TestNativeDiagnostic(unittest.TestCase):
    def test_absent_function_is_not_available(self):
        conn, executed = _make_conn([_session(1, xmin="1")], native_signatures=[])
        r = _run(conn, run_native_diag=True)
        native = r["native_diagnostic"]
        self.assertIs(native["exists"], False)
        self.assertTrue(native["execution_status"].startswith("NOT_AVAILABLE"))
        self.assertFalse(native["executed"])
        self.assertFalse(any("postgres_get_av_diag()" in s for s in executed))

    def test_present_but_not_opted_in_is_not_run(self):
        sig = [{"nspname": "rds_tools", "proname": "postgres_get_av_diag",
                "arguments": ""}]
        conn, executed = _make_conn([_session(1, xmin="1")], native_signatures=sig)
        r = _run(conn)  # default run_native_diag=False
        native = r["native_diagnostic"]
        self.assertIs(native["exists"], True)
        self.assertTrue(native["execution_status"].startswith("NOT_RUN"))
        self.assertFalse(native["executed"])
        self.assertIsNone(native["rows"])
        self.assertFalse(any("FROM rds_tools.postgres_get_av_diag()" in s
                             for s in executed))

    def test_present_and_opted_in_returns_metadata_and_typed_projection_only(self):
        sig = [{"nspname": "rds_tools", "proname": "postgres_get_av_diag",
                "arguments": ""}]
        rows = [{"blocker_type": "long running transaction", "pid": 777,
                 "suggested_action": "contact the application owner"}]
        conn, executed = _make_conn([_session(1, xmin="1")],
                                    native_signatures=sig, native_rows=rows)
        r = _run(conn, run_native_diag=True)
        native = r["native_diagnostic"]
        self.assertTrue(native["executed"])
        self.assertEqual(native["execution_status"], "OK")
        self.assertTrue(any("postgres_get_av_diag()" in s for s in executed))
        # raw rows are never returned; only count + typed fields
        self.assertIsNone(native["rows"])
        self.assertTrue(native["rows_status"].startswith("OMITTED_SENSITIVE"))
        self.assertEqual(native["row_count"], 1)
        proj = native["row_projection"][0]
        self.assertEqual(proj["typed_fields"]["pid"], 777)
        self.assertEqual(proj["typed_fields"]["blocker_type"], "long running transaction")
        self.assertIn("suggested_action", proj["omitted_fields"])
        self.assertTrue(proj["suggested_action_present"])
        self.assertNotIn("contact the application owner", repr(native))
        self.assertFalse(native["schema_verified"])

    def test_call_failure_is_not_run_with_reason(self):
        sig = [{"nspname": "rds_tools", "proname": "postgres_get_av_diag",
                "arguments": ""}]
        conn, _ = _make_conn([_session(1, xmin="1")], native_signatures=sig,
                             fail_on=("postgres_get_av_diag()",))
        native = _run(conn, run_native_diag=True)["native_diagnostic"]
        self.assertTrue(native["execution_status"].startswith("NOT_RUN"))
        self.assertFalse(native["executed"])

    def test_existence_check_failure_leaves_exists_unknown(self):
        conn, _ = _make_conn([_session(1, xmin="1")], fail_on=("pg_proc",))
        native = _run(conn, run_native_diag=True)["native_diagnostic"]
        self.assertIsNone(native["exists"])
        self.assertTrue(native["execution_status"].startswith("NOT_AVAILABLE"))


class TestReadOnly(unittest.TestCase):
    FORBIDDEN = ("INSERT", "UPDATE ", "DELETE", "DROP", "ALTER", "CREATE",
                 "VACUUM", "pg_terminate_backend", "pg_cancel_backend", "COMMIT",
                 "ROLLBACK", "ALTER SYSTEM")

    def test_no_write_or_kill_statements_executed(self):
        sig = [{"nspname": "rds_tools", "proname": "postgres_get_av_diag",
                "arguments": ""}]
        conn, executed = _make_conn([_session(1, xmin="1")], native_signatures=sig,
                                    native_rows=[{"blocker_type": "x"}])
        _run(conn, run_native_diag=True)
        joined = " ".join(executed).upper()
        for frag in self.FORBIDDEN:
            self.assertNotIn(frag.upper(), joined, "read-only violation: " + frag)

    def test_safety_block_declares_report_only(self):
        conn, _ = _make_conn([_session(1, xmin="1")])
        r = _run(conn)
        self.assertEqual(r["safety"]["mode"], "report_only")
        self.assertFalse(r["safety"]["performed_writes"])

    def test_connection_is_closed(self):
        conn, _ = _make_conn([_session(1, xmin="1")])
        _run(conn)
        conn.close.assert_called_once()



class TestOrdering(unittest.TestCase):
    """Ranking must not depend on GREATEST's NULL handling."""

    def test_order_by_uses_coalesced_ages(self):
        sql = ddt._PG_HORIZON_SESSION_QUERY
        self.assertIn("GREATEST(COALESCE(age(backend_xid), -1), "
                      "COALESCE(age(backend_xmin), -1)) DESC", sql)
        self.assertNotIn("GREATEST(age(backend_xid), age(backend_xmin)) DESC NULLS LAST", sql)

    def test_order_preserved_as_returned_by_db(self):
        # xid_only first, then xmin_only, then no-evidence: the tool must not re-sort
        # in a way that buries single-axis holders.
        conn, _ = _make_conn([
            _session(1, xmin=None, xid="900"),
            _session(2, xmin="800", xid=None),
            _session(3, xmin=None, xid=None),
        ])
        r = _run(conn)
        self.assertEqual([c["pid"] for c in r["session_candidates"]], [1, 2, 3])
        self.assertEqual([c["holding_cohort"] for c in r["session_candidates"]],
                         ["xid_only", "xmin_only", "no_holding_evidence"])


class TestErrorSanitization(unittest.TestCase):
    def test_status_excludes_raw_db_message(self):
        conn, _ = _make_conn([_session(1, xmin="1")], fail_on=("pg_prepared_xacts",))
        status = _run(conn)["source_status"]["pg_prepared_xacts"]
        self.assertTrue(status.startswith("UNAVAILABLE: pg_prepared_xacts: "))
        self.assertNotIn("simulated failure", status)
        self.assertNotIn("permission denied for", status)
        self.assertIn("Exception", status)

    def test_error_tag_includes_sqlstate_only_when_plausible(self):
        class _E(Exception):
            pgcode = "42501"

        class _Bad(Exception):
            pgcode = "secret value with spaces"

        self.assertEqual(ddt._error_tag(_E("boom at 'secret'")), "_E sqlstate=42501")
        self.assertEqual(ddt._error_tag(_Bad("boom")), "_Bad")
        self.assertEqual(ddt._error_tag(ValueError("password='x'")), "ValueError")

    def test_statement_timeout_failure_is_reported_not_fatal(self):
        conn, _ = _make_conn([_session(1, xmin="1")], fail_on=("SET statement_timeout",))
        r = _run(conn)
        self.assertTrue(r["limits"]["statement_timeout_status"].startswith("NOT_SET: "))
        self.assertNotIn("simulated failure", r["limits"]["statement_timeout_status"])
        self.assertEqual(r["session_candidate_count"], 1)


class TestRedactionCoverage(unittest.TestCase):
    def test_line_comment_contents_are_masked(self):
        masked = ddt._mask_sql_literals("SELECT 1 -- token=abc123 for user bob")
        self.assertNotIn("abc123", masked)
        self.assertNotIn("bob", masked)

    def test_block_comment_contents_are_masked(self):
        masked = ddt._mask_sql_literals("SELECT /* pw=hunter2 */ a FROM t")
        self.assertNotIn("hunter2", masked)

    def test_double_quoted_identifier_is_masked(self):
        masked = ddt._mask_sql_literals('SELECT * FROM "secret_tenant_42"')
        self.assertNotIn("secret_tenant_42", masked)
        self.assertEqual(masked, "SELECT * FROM ?")

    def test_unbalanced_double_quote_fails_closed(self):
        self.assertEqual(ddt._mask_sql_literals('SELECT * FROM "unclosed'),
                         "REDACTED: unbalanced_literal")


class TestNativeOutputRedaction(unittest.TestCase):
    SIG = [{"nspname": "rds_tools", "proname": "postgres_get_av_diag", "arguments": ""}]

    def test_native_freeform_values_are_omitted_not_masked(self):
        rows = [{"blocker_type": "long running transaction", "pid": 777,
                 "blocker_sql": "SELECT * FROM billing WHERE card='4111111111111111'",
                 "owner_note": "unquoted secret 4111111111111111 without quotes",
                 "suggested_action": "contact owner of tenant_acme"}]
        conn, _ = _make_conn([_session(1, xmin="1")], native_signatures=self.SIG,
                             native_rows=rows)
        native = _run(conn, run_native_diag=True)["native_diagnostic"]
        blob = repr(native)
        self.assertNotIn("4111111111111111", blob)
        self.assertNotIn("tenant_acme", blob)
        proj = native["row_projection"][0]
        self.assertEqual(proj["typed_fields"]["pid"], 777)
        self.assertEqual(sorted(proj["omitted_fields"]),
                         ["blocker_sql", "owner_note", "suggested_action"])

    def test_native_notice_text_is_omitted_with_count_only(self):
        conn, _ = _make_conn([_session(1, xmin="1")], native_signatures=self.SIG,
                             native_rows=[{"blocker_type": "x"}])
        conn.notices = ["NOTICE:  blocker query: SELECT * FROM t WHERE ssn='123-45-6789'",
                        "NOTICE:  second line"]
        native = _run(conn, run_native_diag=True)["native_diagnostic"]
        self.assertIsNone(native["notices"])
        self.assertEqual(native["notices_count"], 2)
        self.assertTrue(native["notices_status"].startswith("OMITTED_SENSITIVE"))
        self.assertNotIn("123-45-6789", repr(native))

    def test_native_call_is_not_echoed_into_status_with_values(self):
        conn, _ = _make_conn([_session(1, xmin="1")], native_signatures=self.SIG,
                             fail_on=("postgres_get_av_diag()",))
        native = _run(conn, run_native_diag=True)["native_diagnostic"]
        self.assertNotIn("simulated failure", native["execution_status"])
        self.assertIn("rds_tools.postgres_get_av_diag()", native["execution_status"])



class TestConnectionFailure(unittest.TestCase):
    def test_connection_error_is_status_not_exception(self):
        class _OpErr(Exception):
            pgcode = "08006"

        with patch.object(ddt, "_get_db_connection",
                          side_effect=_OpErr("could not connect to host db-1 user app "
                                             "password=secret")):
            r = ddt.get_pg_vacuum_horizon_sessions()
        self.assertTrue(r["source_status"]["connection"].startswith("ERROR: _OpErr"))
        self.assertIn("sqlstate=08006", r["source_status"]["connection"])
        self.assertNotIn("password=secret", repr(r))
        self.assertEqual(r["collection_status"], "UNKNOWN")
        self.assertEqual(r["attribution"]["level"], "UNKNOWN")
        self.assertEqual(r["session_candidates"], [])
        self.assertIn("connection", r["attribution"]["degraded_sources"])
        self.assertEqual(r["safety"]["mode"], "report_only")


class TestDollarQuoteBoundary(unittest.TestCase):
    def test_digit_leading_dollar_tag_fails_closed(self):
        self.assertEqual(ddt._mask_sql_literals("SELECT $1f$secret$1f$"),
                         "REDACTED: unbalanced_dollar_quote")

    def test_unterminated_block_comment_fails_closed(self):
        self.assertEqual(ddt._mask_sql_literals("SELECT pg_sleep(1) /* secret"),
                         "REDACTED: unbalanced_literal")

    def test_valid_dollar_quote_body_is_replaced_without_delimiters(self):
        masked = ddt._mask_sql_literals("DO $body$ secret_token $body$")
        self.assertNotIn("secret_token", masked)
        self.assertNotIn("$", masked)

    def test_parameter_placeholders_are_not_false_positives(self):
        masked = ddt._mask_sql_literals("SELECT a FROM t WHERE id=$1 AND tenant=$2")
        self.assertNotIn("REDACTED", masked)
        self.assertIn("FROM t", masked)

    def test_passthrough_keys_are_length_capped(self):
        row = {"blocker_type": "x" * 1000, "pid": 1}
        proj = ddt._native_row_projection(row)
        self.assertIn("blocker_type", proj["omitted_fields"])  # too long for enum regex
        self.assertEqual(proj["typed_fields"]["pid"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
