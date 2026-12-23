"""
2026-11-09 교정 계약 회귀 시험 — tools/workshop_diagnostic_tools.py 8사례(mysql/postgresql 11~14).

실 DB / AWS / 네트워크 접속 없음. test_workshop_diagnostics 의 스텁·가짜 커서를 그대로 쓴다.
검증 대상은 판정 계약(후보/UNKNOWN/절단/NULL 비보정)이며 실 서버 SQL 결과의 정확성은 검증하지 않는다.
"""

import os
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_workshop_diagnostics as base  # noqa: E402  (스텁 설치 포함)

w = base.w
FakeCursor = base.FakeCursor
run_case = base.run_case
collector_sql = base.collector_sql
BOUND_MYSQL = base.BOUND_MYSQL
BOUND_PG = base.BOUND_PG


def ids_of(out):
    return [f["id"] for f in out["findings"]]


def finding(out, finding_id):
    return next(f for f in out["findings"] if f["id"] == finding_id)


class EnvelopeContractTest(unittest.TestCase):
    def test_catalog_and_envelope_keep_live_verified_false(self):
        catalog = w.list_workshop_diagnostic_cases()
        self.assertIs(catalog["live_verified"], False)
        self.assertIs(catalog["strict_runtime_requirement_verified"], False)
        self.assertEqual(len(catalog["cases"]), 8)
        self.assertEqual(w.REGISTERED_TOOLS, ("list_workshop_diagnostic_cases", "diagnose_workshop_case"))
        canonical, _ = collector_sql("mysql_rt_lock_wait_edges")
        out = run_case("mysql", 14, FakeCursor({canonical: [
            {"edge_count": 0, "distinct_blockers": 0, "distinct_waiters": 0, "chained_blockers": 0}]}),
            BOUND_MYSQL)
        self.assertIs(out["live_verified"], False)
        self.assertIs(out["strict_runtime_requirement_verified"], False)
        self.assertEqual(out["safety"]["mode"], "report_only")
        self.assertFalse(out["safety"]["performed_writes"])


class CanonicalNullGateTest(unittest.TestCase):
    def test_required_null_is_degraded_not_zero(self):
        canonical, _ = collector_sql("mysql_rt_lock_wait_edges")
        cur = FakeCursor({canonical: [{"edge_count": 2, "distinct_blockers": 1, "distinct_waiters": 2,
                                       "chained_blockers": None}]})
        out = run_case("mysql", 14, cur, BOUND_MYSQL)
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("lock_wait_edges", out["degraded_required_sources"])
        status = out["raw_metrics"]["lock_wait_edges"]["status"]
        self.assertTrue(status.startswith("DEGRADED: required_field_null_or_non_numeric"))
        self.assertIn("chained_blockers", status)

    def test_nan_and_non_numeric_are_gated(self):
        gate = w._required_null_gate("pg_std_toast_dead_tuples",
                                     [{"toast_relations": float("nan"), "toast_relations_dead_gt_10k": "x",
                                       "toast_dead_tuples_total": 1}])
        self.assertEqual(gate["violations"], {"toast_relations": 1, "toast_relations_dead_gt_10k": 1})

    def test_contract_nullable_field_is_not_gated(self):
        gate = w._required_null_gate("mysql_rt_metadata_lock_pending",
                                     [{"pending_count": 2, "pending_objects": 1, "max_pending_seconds": None}])
        self.assertEqual(gate["violations"], {})


class Mysql11Test(unittest.TestCase):
    def _run(self, canonical_rows, detail_rows):
        canonical, _ = collector_sql("mysql_std_scan_overhead_locks")
        return run_case("mysql", 11, FakeCursor({canonical: canonical_rows,
                                                 w._MY11_TRX_DETAIL: detail_rows}), BOUND_MYSQL)

    def test_overhead_is_candidate_not_index_confirmation(self):
        row = {"conn_id": 42, "state": "RUNNING", "rows_locked": 300001, "rows_modified": 1,
               "scan_overhead_locks": 300000}
        out = self._run([row], [dict(row, trx_isolation_level="READ COMMITTED")])
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        f = finding(out, "MY11-SCAN-OVERHEAD")
        self.assertEqual(f["severity"], "medium")
        self.assertIs(f["evidence"]["index_absence_confirmed"], False)
        self.assertEqual(f["evidence"]["cause_status"], "candidate_unconfirmed")
        self.assertIs(f["evidence"]["thresholds"]["calibrated"], False)
        self.assertEqual(w._MY11_MIN_OVERHEAD, 1000)
        self.assertEqual(w._MY11_MIN_RATIO, 100)
        self.assertIs(out["case_assessment"]["index_absence_confirmed"], False)

    def test_rows_modified_zero_gives_undefined_ratio(self):
        row = {"conn_id": 7, "state": "RUNNING", "rows_locked": 5000, "rows_modified": 0,
               "scan_overhead_locks": 5000}
        out = self._run([row], [row])
        self.assertIsNone(out["case_assessment"]["lock_to_modify_ratio"])
        self.assertEqual(out["verdict"]["level"], "DETECTED")

    def test_canonical_required_null_is_unknown(self):
        out = self._run([{"conn_id": 7, "state": "RUNNING", "rows_locked": 5000, "rows_modified": None,
                          "scan_overhead_locks": None}], [])
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("scan_overhead_locks", out["degraded_required_sources"])

    def test_detail_null_is_not_zero_candidate_absence(self):
        out = self._run([], [{"conn_id": 9, "rows_locked": None, "rows_modified": 1,
                              "scan_overhead_locks": None}])
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("MY11-DETAIL-NULL-FIELDS", ids_of(out))

    def test_detail_conn_absent_from_canonical_reports_filter_gap(self):
        out = self._run([], [{"conn_id": 42, "rows_locked": 300001, "rows_modified": 1,
                              "scan_overhead_locks": 300000}])
        self.assertIn("MY11-CANONICAL-FILTER-GAP", ids_of(out))


class Mysql12Test(unittest.TestCase):
    def setUp(self):
        w._my12_baselines.clear()
        self.addCleanup(w._my12_baselines.clear)
        self.canonical, _ = collector_sql("mysql_std_statement_attrib_by_user")

    def rows(self, batch=900, web=0, batch_tmp=1000, include_web=True):
        out = [{"user_name": "batch", "tmp_disk_tables": batch, "tmp_tables": batch_tmp,
                "rows_examined": 10 ** 6, "statements": 40}]
        if include_web:
            out.append({"user_name": "web", "tmp_disk_tables": web, "tmp_tables": 1000,
                        "rows_examined": 10 ** 4, "statements": 40})
        return out

    def call(self, rows, bound=BOUND_MYSQL, clock=100.0, error=None):
        cur = FakeCursor({self.canonical: rows},
                         errors_by_sql={self.canonical: error} if error else None)
        with patch.object(w, "_my12_clock", lambda: clock):
            return run_case("mysql", 12, cur, bound)

    def test_first_call_unknown_even_when_cumulative_zero(self):
        out = self.call(self.rows(batch=0))
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertEqual(out["case_assessment"]["temporal_evidence"]["status"], "NO_BASELINE_CUMULATIVE_ONLY")
        self.assertIn("MY12-TEMPORAL-EVIDENCE-MISSING", ids_of(out))

    def test_second_call_increase_is_candidate_only(self):
        first = self.call(self.rows(batch=900), clock=100.0)
        self.assertEqual(first["verdict"]["level"], "UNKNOWN")
        second = self.call(self.rows(batch=950, batch_tmp=1100), clock=160.0)
        self.assertEqual(second["verdict"]["level"], "DETECTED")
        a = second["case_assessment"]
        self.assertTrue(a["observed_increase_candidate"])
        self.assertEqual(a["claim_level"], "candidate_only")
        self.assertIs(a["current_incident_claimed"], False)
        self.assertIs(a["root_cause_claimed"], False)
        self.assertIs(a["same_sql_attribution_proven"], False)
        self.assertEqual(a["statistics_continuity"], "unproven")
        self.assertEqual(a["temporal_evidence"]["window_seconds"], 60.0)
        f = finding(second, "MY12-WINDOW-DELTA")
        self.assertNotEqual(f["severity"], "high")
        self.assertIn("후보", f["statement"])
        self.assertEqual(a["temporal_evidence"]["per_user"]["batch"]["tmp_disk_tables_delta"], 50)

    def test_no_increase_with_all_users_computed_is_not_detected(self):
        self.call(self.rows(), clock=100.0)
        out = self.call(self.rows(), clock=130.0)
        self.assertEqual(out["verdict"]["level"], "NOT_DETECTED_IN_SAMPLE")

    def test_decrease_is_reset_suspected_unknown(self):
        self.call(self.rows(batch=900), clock=100.0)
        out = self.call(self.rows(batch=10), clock=130.0)
        self.assertEqual(out["case_assessment"]["temporal_evidence"]["status"], "COUNTER_RESET_SUSPECTED")
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_same_instant_is_clock_not_advancing(self):
        self.call(self.rows(batch=900), clock=100.0)
        out = self.call(self.rows(batch=950), clock=100.0)
        self.assertEqual(out["case_assessment"]["temporal_evidence"]["status"], "CLOCK_NOT_ADVANCING")
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_monotonic_window_ignores_wall_clock_regression(self):
        key = ("db", "mysql", "INC")
        w._my12_temporal(key, self.rows(batch=900), now_mono=10.0, now_epoch=2000.0)
        t = w._my12_temporal(key, self.rows(batch=950), now_mono=40.0, now_epoch=1000.0)
        self.assertEqual(t["status"], "DELTA_OBSERVED")
        self.assertEqual(t["window_seconds"], 30.0)
        self.assertTrue(t["wall_clock_regressed"])

    def test_collection_failure_discards_baseline(self):
        self.call(self.rows(batch=900), clock=100.0)
        failed = self.call(self.rows(), clock=130.0, error=RuntimeError("access denied"))
        self.assertEqual(failed["verdict"]["level"], "UNKNOWN")
        self.assertEqual(failed["case_assessment"]["temporal_evidence"]["baseline_discarded"], 1)
        after = self.call(self.rows(batch=990), clock=400.0)
        self.assertEqual(after["case_assessment"]["temporal_evidence"]["status"], "NO_BASELINE_CUMULATIVE_ONLY")
        self.assertEqual(after["verdict"]["level"], "UNKNOWN")

    def test_connection_failure_discards_baseline(self):
        self.call(self.rows(batch=900), clock=100.0)
        self.assertEqual(len(w._my12_baselines), 1)

        def boom(*a, **kw):
            raise RuntimeError("connect timeout")

        with patch.object(w, "current_target", lambda: BOUND_MYSQL), \
                patch.object(w, "_get_mysql_connection", boom):
            failed = w.diagnose_workshop_case("mysql", 12)
        self.assertEqual(failed["verdict"]["level"], "UNKNOWN")
        self.assertEqual(failed["my12_baseline_discarded"], 1)
        after = self.call(self.rows(batch=990), clock=400.0)
        self.assertEqual(after["case_assessment"]["temporal_evidence"]["status"], "NO_BASELINE_CUMULATIVE_ONLY")
        self.assertEqual(after["verdict"]["level"], "UNKNOWN")

    def test_required_null_counter_discards_and_is_unknown(self):
        self.call(self.rows(batch=900), clock=100.0)
        bad = self.rows()
        bad[0]["tmp_disk_tables"] = None
        out = self.call(bad, clock=130.0)
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("statement_attrib_by_user", out["degraded_required_sources"])
        self.assertEqual(w._my12_baselines, {})

    def test_baseline_is_isolated_per_incident(self):
        self.call(self.rows(batch=900), bound=BOUND_MYSQL, clock=100.0)
        other = dict(BOUND_MYSQL, incident_id="INC-OTHER")
        out = self.call(self.rows(batch=950), bound=other, clock=160.0)
        self.assertEqual(out["case_assessment"]["temporal_evidence"]["status"], "NO_BASELINE_CUMULATIVE_ONLY")
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_invalid_baseline_is_not_compared(self):
        key = ("db", "mysql", "INC")
        w._my12_baselines[key] = {"users": {"batch": {"tmp_disk_tables": 1}}}
        t = w._my12_temporal(key, self.rows(), now_mono=50.0)
        self.assertEqual(t["status"], "BASELINE_INVALID")

    def test_user_missing_now_without_increase_is_unknown(self):
        self.call(self.rows(), clock=100.0)
        out = self.call(self.rows(include_web=False), clock=130.0)
        self.assertEqual(out["case_assessment"]["temporal_evidence"]["per_user"]["web"]["status"], "MISSING_NOW")
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_top_n_limit_reported(self):
        rows = [{"user_name": "u{}".format(i), "tmp_disk_tables": 1, "tmp_tables": 1,
                 "rows_examined": 1, "statements": 1} for i in range(w._MY12_CANONICAL_TOP_N)]
        out = self.call(rows)
        self.assertIn("MY12-TOP-N-LIMIT", ids_of(out))

    def test_concurrent_calls_are_serialized_by_lock(self):
        self.assertTrue(hasattr(w._my12_baseline_lock, "acquire"))
        key = ("db", "mysql", "INC")
        statuses, errors = [], []

        def worker(i):
            try:
                statuses.append(w._my12_temporal(key, self.rows(batch=900 + i), now_mono=100.0 + i)["status"])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(statuses.count("NO_BASELINE_CUMULATIVE_ONLY"), 1)
        self.assertEqual(len(statuses), 16)
        self.assertEqual(len(w._my12_baselines), 1)

    def test_finding_text_does_not_claim_sql_attribution(self):
        out = self.call(self.rows())
        text = finding(out, "MY12-TMP-DISK-ATTRIB")["statement"]
        self.assertIn("입증하지 않는다", text)
        self.assertNotIn("'어떤 계정'으로만 구분된다", text)


class Mysql13Test(unittest.TestCase):
    def _run(self, detail, pending=None, instrument=None, by_type=None):
        pending_sql, _ = collector_sql("mysql_rt_metadata_lock_pending")
        by_type_sql, _ = collector_sql("mysql_std_mdl_contention_by_type")
        rows = {pending_sql: pending if pending is not None else
                [{"pending_count": 2, "pending_objects": 2, "max_pending_seconds": 30}],
                by_type_sql: by_type or [],
                w._MY13_MDL_DETAIL: detail}
        if instrument is not None:
            rows[w._MY13_MDL_INSTRUMENT] = instrument
        return run_case("mysql", 13, FakeCursor(rows), BOUND_MYSQL)

    @staticmethod
    def row(conn, name, lock_type, status, schema="shop"):
        return {"conn_id": conn, "object_type": "TABLE", "object_schema": schema, "object_name": name,
                "lock_type": lock_type, "lock_status": status, "conn_seconds": 5}

    def test_detail_sql_orders_pending_first(self):
        self.assertIn("CASE WHEN ml.LOCK_STATUS = 'PENDING' THEN 0 ELSE 1 END", w._MY13_MDL_DETAIL)
        self.assertTrue(w._validate_mysql_read_sql(w._MY13_MDL_DETAIL)["safe"])

    def test_objects_are_classified_separately(self):
        out = self._run([
            self.row(10, "orders", "SHARED_READ", "GRANTED"),
            self.row(20, "orders", "EXCLUSIVE", "PENDING"),
            # conn 10 은 다른 객체(items)에서는 대기자일 뿐이다 — 객체 간 섞지 않는다
            self.row(10, "items", "SHARED_READ", "PENDING"),
            self.row(30, "items", "SHARED_WRITE", "GRANTED"),
        ])
        roles = out["mdl_role_summary"]
        self.assertEqual(roles["root_holder_candidates"], 2)
        self.assertEqual(roles["pending_ddl_middle"], 1)
        self.assertEqual(roles["queued_waiters"], 1)
        self.assertIn("MY13-MULTI-OBJECT", ids_of(out))

    def test_unidentified_owner_is_not_root(self):
        out = self._run([
            self.row(None, "orders", "SHARED_READ", "GRANTED"),
            self.row(20, "orders", "EXCLUSIVE", "PENDING"),
        ])
        self.assertEqual(out["mdl_role_summary"]["root_holder_candidates"], 0)
        self.assertEqual(out["mdl_role_summary"]["owner_unidentified"], 1)
        self.assertIn("MY13-OWNER-UNIDENTIFIED", ids_of(out))

    def test_instrument_disabled_is_unknown(self):
        out = self._run([], instrument=[{"instrument_name": "wait/lock/metadata/sql/mdl", "enabled": "NO"}])
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("MY13-INSTRUMENT-DISABLED", ids_of(out))

    def test_truncated_detail_defers_root_severity(self):
        rows = [self.row(20, "orders", "EXCLUSIVE", "PENDING")]
        rows += [self.row(100 + i, "orders", "SHARED_READ", "GRANTED") for i in range(w._ROW_LIMIT - 1)]
        out = self._run(rows)
        self.assertTrue(out["raw_metrics"]["mdl_detail"]["truncated"])
        root = finding(out, "MY13-ROOT-HOLDER")
        self.assertEqual(root["severity"], "info")
        self.assertIn("보류", root["statement"])
        self.assertIn("MY13-DETAIL-TRUNCATED", ids_of(out))

    def test_complete_detail_keeps_root_high(self):
        out = self._run([self.row(10, "orders", "SHARED_READ", "GRANTED"),
                         self.row(20, "orders", "EXCLUSIVE", "PENDING")])
        self.assertEqual(finding(out, "MY13-ROOT-HOLDER")["severity"], "high")

    def test_null_max_pending_seconds_is_unobserved_not_zero(self):
        out = self._run([self.row(20, "orders", "EXCLUSIVE", "PENDING")],
                        pending=[{"pending_count": 1, "pending_objects": 1, "max_pending_seconds": None}])
        f = finding(out, "MY13-MDL-PENDING")
        self.assertIsNone(f["evidence"]["max_pending_seconds"])
        self.assertIn("미관측", f["statement"])
        self.assertEqual(out["verdict"]["level"], "DETECTED")

    def test_null_pending_count_is_unknown(self):
        out = self._run([], pending=[{"pending_count": None, "pending_objects": 0, "max_pending_seconds": 0}])
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_no_conditional_tool_is_offered(self):
        out = self._run([self.row(10, "orders", "SHARED_READ", "GRANTED"),
                         self.row(20, "orders", "EXCLUSIVE", "PENDING")])
        for step in out["action_plan"]["conditional"]:
            self.assertIsNone(step["tool"])


class Mysql14Test(unittest.TestCase):
    @staticmethod
    def edge(waiter, blocker, **extra):
        row = {"waiter_conn_id": waiter, "blocker_conn_id": blocker}
        row.update(extra)
        return row

    def _run(self, rows, edge_count=None, chained=1):
        canonical, _ = collector_sql("mysql_rt_lock_wait_edges")
        agg = {"edge_count": len(rows) if edge_count is None else edge_count,
               "distinct_blockers": 1, "distinct_waiters": 1, "chained_blockers": chained}
        return run_case("mysql", 14, FakeCursor({canonical: [agg], w._MY14_EDGE_DETAIL: rows}), BOUND_MYSQL)

    def test_depth_follows_longest_branch_not_first_blocker(self):
        shape = w._chain_shape([self.edge(5, 1), self.edge(5, 2), self.edge(2, 3), self.edge(3, 4)])
        self.assertEqual(shape["max_chain_depth"], 3)
        self.assertEqual(shape["roots"], [1, 4])
        self.assertEqual(shape["multi_blocker_waiters"], {"5": [1, 2]})
        self.assertTrue(shape["graph_complete"])

    def test_conn_and_thread_namespaces_are_not_merged(self):
        rows = [self.edge(1, 7), {"waiter_conn_id": 2, "blocker_conn_id": None,
                                  "waiter_thread_id": 50, "blocker_thread_id": 7}]
        shape = w._chain_shape(rows)
        self.assertIn(7, shape["roots"])
        self.assertIn("thread:7", shape["roots"])
        self.assertIn("identity_namespace_thread_id_fallback", shape["incomplete_reasons"])
        self.assertEqual(shape["actionable_root_conn_ids"], [])

    def test_cycle_blocks_root_conclusion(self):
        out = self._run([self.edge(1, 2), self.edge(2, 1)])
        shape = out["lock_chain_shape"]
        self.assertIn("cycle_detected", shape["incomplete_reasons"])
        self.assertEqual(shape["actionable_root_conn_ids"], [])
        self.assertNotEqual(shape["root_status"], "verifiable_candidate")
        self.assertIn("MY14-CYCLE", ids_of(out))

    def test_conn_id_zero_is_a_valid_identity(self):
        shape = w._chain_shape([self.edge(1, 0)])
        self.assertEqual(shape["roots"], [0])
        self.assertEqual(shape["actionable_root_conn_ids"], [0])

    def test_aggregate_detail_mismatch_has_no_actionable_root(self):
        out = self._run([self.edge(3, 2), self.edge(2, 1)], edge_count=3)
        shape = out["lock_chain_shape"]
        self.assertFalse(shape["graph_complete"])
        self.assertEqual(shape["actionable_root_conn_ids"], [])
        self.assertIn("MY14-GRAPH-INCOMPLETE", ids_of(out))

    def test_truncated_detail_has_no_actionable_root(self):
        shape = w._chain_shape([self.edge(2, 1)], truncated=True)
        self.assertEqual(shape["actionable_root_conn_ids"], [])

    def test_complete_graph_keeps_approval_path(self):
        out = self._run([self.edge(3, 2), self.edge(2, 1)])
        self.assertTrue(out["lock_chain_shape"]["graph_complete"])
        self.assertEqual(out["lock_chain_shape"]["actionable_root_conn_ids"], [1])
        self.assertFalse(out["action_plan"]["automatic_writes_performed"])
        for step in out["action_plan"]["conditional"]:
            if step.get("tool") and "kill_blocking_query" in str(step["tool"]):
                self.assertTrue(step["requires_approval"])



class PostgresBase(unittest.TestCase):
    """PG 검증기(pglast 필요)는 기존 시험과 같이 통과값으로 대체한다."""

    def setUp(self):
        patcher = patch.object(w, "validate_single_read_query",
                               lambda sql_text, *a, **kw: {"safe": True, "reason": "test_stub"})
        patcher.start()
        self.addCleanup(patcher.stop)
        w._yaml_cache.clear()


def horizon_tool(status="OK", candidates=None, non_session=None, degraded_sources=None):
    detail = {"collection_status": "OK" if status == "OK" else "PARTIAL",
              "attribution": {"level": "CANDIDATE", "degraded_sources": degraded_sources or []},
              "non_session_holders": non_session or {},
              "session_candidates": candidates or []}
    return lambda: {"origin": "reused_tool", "tool": "get_pg_vacuum_horizon_sessions",
                    "status": status if status == "OK" else "DEGRADED: collection_status=PARTIAL",
                    "detail": detail}


class Pg11Test(PostgresBase):
    def _run(self, horizon_rows, cohort_rows, tool):
        horizon = w.load_collector_query("pg_std_vacuum_horizon")["sql"]
        cohort = w.load_collector_query("pg_std_vacuum_horizon_session_cohort")["sql"]
        cur = FakeCursor({horizon: horizon_rows, cohort: cohort_rows})
        with patch.object(w, "_reuse_horizon_session_tool", tool):
            return run_case("postgresql", 11, cur, BOUND_PG)

    def test_holding_fact_detected_but_severity_unverified_below_threshold(self):
        out = self._run([{"source": "backend", "max_xid_age": 12}],
                        [{"cohort": "xmin_only", "session_count": 1}], horizon_tool())
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        self.assertEqual(w._PG11_MIN_XID_AGE, 1000)
        sev = out["case_assessment"]["severity_assessment"]
        self.assertEqual(sev["status"], "unverified")
        self.assertIs(sev["threshold_reached"], False)
        self.assertIs(sev["calibrated"], False)
        self.assertIs(out["case_assessment"]["holding_fact"]["single_pid_root_cause"], False)
        self.assertIn("PG11-SEVERITY-UNVERIFIED", ids_of(out))

    def test_non_session_holder_only_is_detected_consistently(self):
        out = self._run([{"source": "backend", "max_xid_age": 0},
                         {"source": "replication_slot", "max_xid_age": 5000}],
                        [], horizon_tool())
        self.assertEqual(out["case_assessment"]["holding_fact"]["status"],
                         "NON_SESSION_HOLDER_EVIDENCE_PRESENT")
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        self.assertIn("PG11-NON-SESSION-HOLDER", ids_of(out))

    def test_visibility_limited_without_evidence_is_unknown(self):
        out = self._run([{"source": "backend", "max_xid_age": 3}],
                        [{"cohort": "no_holding_evidence", "session_count": 4,
                          "idle_in_transaction_sessions": 2}],
                        horizon_tool(status="PARTIAL", degraded_sources=["pg_stat_activity"]))
        self.assertEqual(out["case_assessment"]["holding_fact"]["status"], "NO_EVIDENCE_VISIBILITY_LIMITED")
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_null_session_count_is_not_zero(self):
        out = self._run([{"source": "backend", "max_xid_age": 3}],
                        [{"cohort": "xmin_only", "session_count": None}], horizon_tool())
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_session_split_keeps_non_evidence_out_of_targets(self):
        cands = [{"pid": 1, "holding_evidence_in_sample": True, "backend_xmin_age": 12},
                 {"pid": 2, "holding_evidence_in_sample": False, "state": "idle in transaction"}]
        out = self._run([{"source": "backend", "max_xid_age": 12}],
                        [{"cohort": "xmin_only", "session_count": 1}], horizon_tool(candidates=cands))
        split = finding(out, "PG11-SESSION-SPLIT")["evidence"]
        self.assertEqual([c["pid"] for c in split["inspect_candidates"]], [1])
        self.assertEqual([c["pid"] for c in split["not_action_targets"]], [2])


class Pg12Test(PostgresBase):
    def _run(self, phys, logical):
        canonical = w.load_collector_query("pg_opt_pgstattuple_bloat")["sql"]
        anchor = "AND c.relpages BETWEEN 1 AND 131072"
        narrowed = canonical.replace(anchor, "AND n.nspname = 'workshop_12'\n"
                                     "        AND c.relname IN ('space_a', 'space_b')\n"
                                     "        " + anchor)
        cur = FakeCursor({
            w._PG12_PRECHECK: [{"installed_version": "1.5", "default_version": "1.5",
                                "function_present": True, "execute_privilege": True}],
            w._PG12_LOGICAL_CONTRAST: [{"schema_name": "public", "table_name": "big", "n_live_tup": 1,
                                        "n_dead_tup": 900, "dead_pct_estimate": 99.0}],
            w._PG12_LOGICAL_FIXTURE: logical,
            narrowed: phys,
        })
        return run_case("postgresql", 12, cur, BOUND_PG, include_physical_scan=True)

    @staticmethod
    def phys(a_dead, a_free, b_dead, b_free):
        return [{"schema_name": "workshop_12", "table_name": "space_a", "dead_tuple_percent": a_dead,
                 "free_percent": a_free, "table_len": 8192000},
                {"schema_name": "workshop_12", "table_name": "space_b", "dead_tuple_percent": b_dead,
                 "free_percent": b_free, "table_len": 8192000}]

    @staticmethod
    def logical(a, b):
        return [{"schema_name": "workshop_12", "table_name": "space_a", "dead_pct_estimate": a},
                {"schema_name": "workshop_12", "table_name": "space_b", "dead_pct_estimate": b}]

    def test_similar_logical_and_differing_maintenance_is_detected(self):
        out = self._run(self.phys(42.0, 3.0, 1.0, 60.0), self.logical(0.5, 0.7))
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        self.assertIn("PG12-MAINTENANCE-DECISION-DIFFERS", ids_of(out))
        self.assertEqual(out["case_assessment"]["standard_ambiguity"], "standard_estimates_similar")
        self.assertIs(out["case_assessment"]["calibrated"], False)

    def test_physical_spread_alone_is_not_ambiguity_resolution(self):
        # 표준 추정이 이미 두 테이블을 구분하면 물리 편차가 커도 판별 조건이 아니다.
        out = self._run(self.phys(42.0, 3.0, 1.0, 60.0), self.logical(40.0, 1.0))
        self.assertEqual(out["case_assessment"]["standard_ambiguity"], "standard_already_distinguishes")
        self.assertEqual(out["verdict"]["level"], "NOT_DETECTED_IN_SAMPLE")
        self.assertNotIn("PG12-MAINTENANCE-DECISION-DIFFERS", ids_of(out))

    def test_null_physical_field_is_unknown(self):
        out = self._run(self.phys(42.0, None, 1.0, 60.0), self.logical(0.5, 0.7))
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")

    def test_null_logical_estimate_is_unknown(self):
        out = self._run(self.phys(42.0, 3.0, 1.0, 60.0), self.logical(0.5, None))
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("PG12-EVIDENCE-INCOMPLETE", ids_of(out))

    def test_missing_logical_fixture_row_is_unknown(self):
        out = self._run(self.phys(42.0, 3.0, 1.0, 60.0), self.logical(0.5, 0.7)[:1])
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("logical_row:workshop_12.space_b", out["case_assessment"]["missing_evidence"])


def pg13_index(name, verdict, idx_scan=0, stats=True, **extra):
    row = {"schema_name": "public", "table_name": "orders", "index_name": name, "index_bytes": 8192,
           "idx_scan": idx_scan, "usage_stats_present": stats, "is_primary": False, "is_unique": False,
           "is_valid": True, "is_ready": True, "is_replica_identity": False, "backs_constraint": False,
           "internal_dependency": False, "has_identical_peer": False, "is_partial": False,
           "partial_predicate": "", "drop_verdict": verdict}
    row.update(extra)
    return row


class Pg13Test(PostgresBase):
    def _run(self, detail, window=True, safety_rows=None):
        safety = w.load_collector_query("pg_deep_index_drop_safety")["sql"]
        scope = w.load_collector_query("pg_deep_index_drop_scope")["sql"]
        rows = {safety: safety_rows or [{"drop_verdict": "REVIEW", "index_count": 1}],
                scope: [{"candidate_indexes": len(detail), "scope_skipped": 0}],
                w._PG13_INDEX_DETAIL: detail}
        if window:
            rows[w._PG13_STATS_WINDOW] = [{"stats_reset": "2026-11-01", "stats_window_seconds": 86400}]
        return run_case("postgresql", 13, FakeCursor(rows), BOUND_PG, schema="public", table="orders")

    def test_detail_sql_does_not_coalesce_missing_usage_stats(self):
        self.assertNotIn("COALESCE(s.idx_scan", w._PG13_INDEX_DETAIL)
        self.assertIn("WHEN idx_scan IS NULL OR idx_scan = 0 THEN 'needs_review'", w._PG13_INDEX_DETAIL)

    def test_review_only_with_window_is_not_detected(self):
        out = self._run([pg13_index("orders_note_idx", "needs_review")])
        self.assertEqual(out["verdict"]["level"], "NOT_DETECTED_IN_SAMPLE")
        self.assertEqual(out["case_assessment"]["observation_window"]["unused_claim"],
                         "observed_since_stats_reset")

    def test_identical_peers_without_usage_stats_are_unknown(self):
        out = self._run([pg13_index("a_idx", "needs_review", idx_scan=None, stats=False, has_identical_peer=True),
                         pg13_index("b_idx", "needs_review", idx_scan=None, stats=False, has_identical_peer=True)])
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("PG13-USAGE-STATS-MISSING", ids_of(out))
        self.assertEqual(out["case_assessment"]["identical_peer_usage_unknown"], 2)

    def test_truncated_detail_without_protection_is_unknown(self):
        out = self._run([pg13_index("i{}".format(i), "in_use", idx_scan=10) for i in range(w._ROW_LIMIT)])
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("PG13-DETAIL-TRUNCATED", ids_of(out))
        self.assertIs(out["case_assessment"]["detail_truncated"], True)

    def test_protected_low_usage_is_keep_not_drop(self):
        out = self._run([pg13_index("orders_pkey", "blocked", is_primary=True, is_unique=True,
                                    backs_constraint=True),
                         pg13_index("orders_note_idx", "needs_review")], window=False)
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        self.assertEqual(finding(out, "PG13-PROTECTED")["severity"], "medium")
        self.assertIn("PG13-LOW-USAGE-CONTRAST", ids_of(out))
        self.assertIn("PG13-OBSERVATION-WINDOW-UNKNOWN", ids_of(out))
        self.assertEqual(out["case_assessment"]["purpose"], "drop_protection_candidates_not_incident")
        contrast = out["case_assessment"]["low_usage_contrast"]
        self.assertEqual([r["index_name"] for r in contrast["protected_keep"]], ["orders_pkey"])
        self.assertEqual([r["index_name"] for r in contrast["investigate_further"]], ["orders_note_idx"])
        self.assertNotIn("drop_index", [s.get("tool") for s in out["action_plan"]["conditional"]])


def toast_pair(**over):
    row = {"parent_schema": "public", "parent_table": "docs", "parent_stats_present": True,
           "toast_stats_present": True, "parent_live_tup": 10000, "parent_dead_tup": 20,
           "parent_dead_pct": 0.2, "parent_reloptions": None, "toast_reloptions": None,
           "toast_table": "pg_toast_1", "toast_live_tup": 5000, "toast_dead_tup": 120000,
           "toast_dead_pct": 96.0, "toast_bytes": 1024000}
    row.update(over)
    return row


class Pg14Test(PostgresBase):
    AGG = {"toast_dead_tuples_total": 120000, "toast_relations": 1, "toast_relations_dead_gt_10k": 1,
           "toast_dead_pct_max": 96.0}

    def _run(self, pairs, agg=None):
        canonical = w.load_collector_query("pg_std_toast_dead_tuples")["sql"]
        return run_case("postgresql", 14, FakeCursor({canonical: [agg or self.AGG],
                                                      w._PG14_TOAST_PAIRS: pairs}), BOUND_PG)

    def test_parent_without_stats_is_not_clean(self):
        for over in ({"parent_stats_present": False}, {"parent_stats_present": None},
                     {"parent_live_tup": None, "parent_dead_tup": None}):
            out = self._run([toast_pair(**over)])
            self.assertNotIn("PG14-PARENT-CLEAN-TOAST-BLOATED", ids_of(out), over)
            self.assertIn("PG14-PARENT-STATS-MISSING", ids_of(out), over)

    def test_non_numeric_and_missing_flag_are_unknown(self):
        for bad in ("abc", float("nan"), float("inf")):
            self.assertEqual(w._pg14_parent_state(toast_pair(parent_dead_pct=bad)), "unknown", bad)
        no_flag = toast_pair()
        del no_flag["parent_stats_present"]
        self.assertEqual(w._pg14_parent_state(no_flag), "unknown")
        self.assertEqual(w._pg14_toast_state(toast_pair(toast_stats_present=None)), "unknown")

    def test_clean_parent_with_bloated_toast_is_detected(self):
        out = self._run([toast_pair()])
        self.assertEqual(out["verdict"]["level"], "DETECTED")
        self.assertEqual(finding(out, "PG14-PARENT-CLEAN-TOAST-BLOATED")["severity"], "high")

    def test_reloption_precedence(self):
        self.assertEqual(w._pg14_autovacuum(toast_pair(parent_reloptions="{autovacuum_enabled=false}",
                                                       toast_reloptions="{autovacuum_enabled=true}"))
                         ["toast_effective_setting"], "toast_explicit_true")
        self.assertEqual(w._pg14_autovacuum(toast_pair(toast_reloptions="{autovacuum_enabled=off}"))
                         ["toast_effective_setting"], "toast_explicit_false")
        self.assertEqual(w._pg14_autovacuum(toast_pair(parent_reloptions="{autovacuum_enabled=false}"))
                         ["toast_effective_setting"], "toast_unset_parent_false_may_apply")

    def test_aggregate_null_is_unknown_not_zero(self):
        out = self._run([], agg=dict(self.AGG, toast_relations_dead_gt_10k=None))
        self.assertEqual(out["verdict"]["level"], "UNKNOWN")
        self.assertIn("toast_dead_tuples_dbwide", out["degraded_required_sources"])


if __name__ == "__main__":
    unittest.main()
