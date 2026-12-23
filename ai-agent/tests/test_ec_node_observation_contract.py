"""ElastiCache 노드 행 소비 계약 — tools/diagnostic_observation.normalize_rows.

AWS/DB/네트워크/자식 프로세스 없음. 순수 dict 입력과 모듈 직접 적재만 쓴다.

고정하는 계약(A~F):
  A. 알려진 생산자 사유가 든 노드 행은 OK 로 읽히지 않고, count/complete_input_count 가
     None, input_completeness 가 UNKNOWN 이 된다.
  B. 강등 사유는 access_denied/error/partial/unresolved_target/
     unresolved_node_dimension 만이며 최악값이 행 순서와 무관하게 결정된다.
  C. lifecycle/미지 status(active/idle/replica/unknown 등)는 강등 사유가 아니다.
  D. no_data 는 목록 완결성과 분리되고 행 입력값은 그대로 보존된다.
  E. 원본 raw/observation 은 불변이며, 이미 내려간 status 가 OK 로 승격되지 않는다.
     전 엔진 일반 경로(다른 source/rows_key)와 50행 초과 의미는 바뀌지 않는다.
  F. 민감 값은 bounded safe_rows 단계에서 이미 제거된 채로만 집계에 쓰인다.

실행: python ../run_offline_file.py ai-agent/tests/test_ec_node_observation_contract.py
"""

import copy
import importlib.util
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT = os.path.dirname(_HERE)
_MODULE_PATH = os.path.join(_AGENT, "tools", "diagnostic_observation.py")

if _AGENT not in sys.path:
    sys.path.insert(0, _AGENT)

_spec = importlib.util.spec_from_file_location("_ec_obs_contract", _MODULE_PATH)
obs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(obs)

DEGRADED = ("access_denied", "error", "partial", "unresolved_target",
            "unresolved_node_dimension")
LIFECYCLE = ("active", "idle", "replica", "primary", "unknown", "", "ok", "OK")


def node(node_id="0001", status=None, **extra):
    row = {"cache_cluster_id": "cc-1", "cache_node_id": node_id}
    if status is not None:
        row["status"] = status
    row.update(extra)
    return row


def ec(rows, top_status="ok", **extra):
    payload = {"status": top_status, "nodes": rows, "count": len(rows)}
    payload.update(extra)
    return payload


class A_KnownReasonNeverReadsAsOk(unittest.TestCase):

    def test_each_known_reason_degrades_and_nulls_the_counts(self):
        for reason in DEGRADED:
            with self.subTest(reason=reason):
                out = obs.normalize_rows(ec([node(status=reason)]), "nodes", "elasticache")
                self.assertNotEqual(out["status"], "OK")
                self.assertIsNone(out["count"])
                self.assertIsNone(out["complete_input_count"])
                self.assertEqual(out["input_completeness"], "UNKNOWN")

    def test_one_denied_row_among_healthy_rows_still_degrades(self):
        out = obs.normalize_rows(
            ec([node("0001", "ok"), node("0002", "access_denied"), node("0003", "ok")]),
            "nodes", "elasticache")
        self.assertEqual(out["status"], "PERMISSION_DENIED")
        self.assertIsNone(out["count"])
        self.assertEqual(out["row_status_contract"]["degraded_rows"], 1)
        self.assertEqual(out["row_status_contract"]["ok_rows"], 2)

    def test_contract_block_is_absent_outside_the_declared_shape(self):
        self.assertIsNone(obs.normalize_rows(
            {"status": "ok", "rows": [node(status="access_denied")]},
            "rows", "elasticache")["row_status_contract"])
        self.assertIsNone(obs.normalize_rows(
            ec([node(status="access_denied")]), "nodes", "cloudwatch")["row_status_contract"])


class B_ReasonVocabularyAndOrderIndependence(unittest.TestCase):

    def test_worst_reason_wins_regardless_of_row_order(self):
        rows = [node("0001", "partial"), node("0002", "error"),
                node("0003", "access_denied"), node("0004", "ok")]
        expected = "PERMISSION_DENIED"
        for shift in range(len(rows)):
            ordered = rows[shift:] + rows[:shift]
            with self.subTest(shift=shift):
                out = obs.normalize_rows(ec(ordered), "nodes", "elasticache")
                self.assertEqual(out["status"], expected)
                self.assertEqual(out["row_status_contract"]["degraded_reasons"],
                                 ["access_denied", "error", "partial"])

    def test_error_outranks_partial_and_denied_outranks_error(self):
        pairs = ((["partial", "error"], "ERROR"),
                 (["error", "access_denied"], "PERMISSION_DENIED"),
                 (["partial", "unresolved_target"], "PARTIAL"))
        for statuses, expected in pairs:
            with self.subTest(statuses=statuses):
                rows = [node("%04d" % i, s) for i, s in enumerate(statuses)]
                self.assertEqual(
                    obs.normalize_rows(ec(rows), "nodes", "elasticache")["status"], expected)

    def test_cloudwatch_uppercase_vocabulary_folds_onto_the_same_tokens(self):
        """CW 생산자는 OK|PARTIAL|NO_DATA 를 쓴다(대소문자 무시로 같은 토큰)."""
        out = obs.normalize_rows(ec([node("0001", "PARTIAL"), node("0002", "OK")]),
                                 "nodes", "elasticache")
        self.assertEqual(out["status"], "PARTIAL")
        self.assertEqual(out["row_status_contract"]["degraded_reasons"], ["partial"])

    def test_issue_codes_are_not_read_as_a_status(self):
        out = obs.normalize_rows(
            ec([node("0001", "OK", issues=["MULTI_NODE_PER_NODE_SERIES_ONLY",
                                           "CACHE_NODE_CAP"])]),
            "nodes", "elasticache")
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["row_status_contract"]["degraded_rows"], 0)
        self.assertEqual(out["rows"][0]["issues"],
                         ["MULTI_NODE_PER_NODE_SERIES_ONLY", "CACHE_NODE_CAP"])


class C_LifecycleAndUnknownAreNotReasons(unittest.TestCase):

    def test_lifecycle_and_unknown_values_do_not_degrade(self):
        for value in LIFECYCLE:
            with self.subTest(value=value):
                out = obs.normalize_rows(ec([node(status=value)]), "nodes", "elasticache")
                self.assertEqual(out["status"], "OK")
                self.assertEqual(out["count"], 1)
                self.assertEqual(out["input_completeness"], "COMPLETE")
                self.assertEqual(out["row_status_contract"]["degraded_rows"], 0)

    def test_unknown_values_are_counted_not_used_as_reasons(self):
        out = obs.normalize_rows(ec([node("0001", "idle"), node("0002", "DRAINING"),
                                     node("0003", 7)]),
                                 "nodes", "elasticache")
        contract = out["row_status_contract"]
        self.assertEqual(contract["unknown_status_rows"], 3)
        self.assertEqual(contract["degraded_reasons"], [])
        self.assertIsNone(contract["degraded_status"])

    def test_missing_status_key_is_not_a_reason(self):
        out = obs.normalize_rows(ec([node("0001")]), "nodes", "elasticache")
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["row_status_contract"]["unknown_status_rows"], 1)


class D_NoDataIsSeparatedFromListCompleteness(unittest.TestCase):

    def test_no_data_rows_keep_the_list_complete(self):
        out = obs.normalize_rows(ec([node("0001", "no_data"), node("0002", "ok")]),
                                 "nodes", "elasticache")
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["complete_input_count"], 2)
        self.assertEqual(out["input_completeness"], "COMPLETE")
        contract = out["row_status_contract"]
        self.assertEqual(contract["no_data_rows"], 1)
        self.assertEqual(contract["degraded_rows"], 0)
        self.assertIs(contract["no_data_affects_list_completeness"], False)

    def test_no_data_row_values_are_preserved_not_zeroed(self):
        row = node("0001", "NO_DATA", engine_cpu_avg=None, datapoints=0,
                   metrics={"EngineCPUUtilization": {"status": "no_data", "value": None,
                                                     "datapoints": 0}})
        out = obs.normalize_rows(ec([row]), "nodes", "elasticache")
        kept = out["rows"][0]
        self.assertIsNone(kept["engine_cpu_avg"])
        self.assertEqual(kept["datapoints"], 0)
        self.assertIsNone(kept["metrics"]["EngineCPUUtilization"]["value"])
        self.assertEqual(kept["status"], "NO_DATA")

    def test_no_data_and_a_known_reason_together_still_degrade(self):
        out = obs.normalize_rows(ec([node("0001", "no_data"), node("0002", "error")]),
                                 "nodes", "elasticache")
        self.assertEqual(out["status"], "ERROR")
        self.assertIsNone(out["complete_input_count"])
        self.assertEqual(out["row_status_contract"]["no_data_rows"], 1)


class E_NoPromotionAndOriginalsUnchanged(unittest.TestCase):

    def test_degraded_top_level_status_is_never_promoted_to_ok(self):
        for top in ("access_denied", "error", "partial", "no_data"):
            with self.subTest(top=top):
                out = obs.normalize_rows(ec([node("0001", "ok")], top_status=top),
                                         "nodes", "elasticache")
                self.assertNotEqual(out["status"], "OK")
                self.assertIsNone(out["count"])

    def test_truncated_input_stays_truncated_not_ok(self):
        rows = [node("%04d" % i, "ok") for i in range(obs.MAX_ROWS + 5)]
        out = obs.normalize_rows(ec(rows), "nodes", "elasticache")
        self.assertEqual(out["status"], "TRUNCATED")
        self.assertIsNone(out["count"])
        # 일반 경로 의미 보존: 원본 입력 수는 그대로 남는다.
        self.assertEqual(out["received_row_count"], obs.MAX_ROWS + 5)
        self.assertEqual(out["complete_input_count"], obs.MAX_ROWS + 5)

    def test_truncated_input_with_a_degraded_row_drops_the_complete_count(self):
        rows = [node("%04d" % i, "ok") for i in range(obs.MAX_ROWS + 5)]
        rows[0] = node("0000", "access_denied")
        out = obs.normalize_rows(ec(rows), "nodes", "elasticache")
        self.assertEqual(out["status"], "TRUNCATED")
        self.assertIsNone(out["complete_input_count"])
        self.assertEqual(out["input_completeness"], "UNKNOWN")
        self.assertEqual(out["received_row_count"], obs.MAX_ROWS + 5)

    def test_raw_input_and_observation_are_not_mutated(self):
        raw = ec([node("0001", "access_denied"), node("0002", "ok")])
        snapshot = copy.deepcopy(raw)
        out = obs.normalize_rows(raw, "nodes", "elasticache")
        self.assertEqual(raw, snapshot)
        self.assertEqual(out["observation"]["source_status"], obs.source_status(snapshot))
        self.assertEqual(out["observation"]["status"], obs.observation(
            snapshot, "elasticache", None, None)["status"])

    def test_other_engines_are_untouched_by_the_row_rule(self):
        raw = {"status": "ok", "rows": [{"state": "idle", "status": "error"}]}
        out = obs.normalize_rows(raw, "rows", "postgresql")
        self.assertEqual(out["status"], "OK")
        self.assertEqual(out["count"], 1)
        self.assertIsNone(out["row_status_contract"])

    def test_general_over_limit_semantics_are_unchanged_for_other_sources(self):
        rows = [{"n": i} for i in range(obs.MAX_ROWS + 3)]
        out = obs.normalize_rows({"status": "ok", "rows": rows}, "rows", "postgresql")
        self.assertEqual(out["status"], "TRUNCATED")
        self.assertEqual(out["received_row_count"], obs.MAX_ROWS + 3)
        self.assertEqual(out["complete_input_count"], obs.MAX_ROWS + 3)


class F_BoundedRedactedInspectionOnly(unittest.TestCase):

    def test_sensitive_row_fields_are_redacted_before_inspection(self):
        """집계는 safe_payload 사본만 본다: 민감 **키**는 이미 사라진 상태다.

        safe_payload 는 자유 텍스트 익명화기가 아니다(모듈 docstring). 생산자 note 같은
        비민감 키의 본문은 그대로 보존되며, 이 계약이 그것을 추가로 가리지는 않는다 —
        비밀 억제는 생산자 책임이라는 기존 한계를 그대로 고정한다.
        """
        row = node("0001", "error", error="boto3 AccessDenied: arn:aws:iam::123/secret",
                   connection_string="redis://u:p@h:6379",
                   note="DescribeCacheClusters 권한을 확인한다.")
        out = obs.normalize_rows(ec([row]), "nodes", "elasticache")
        kept = out["rows"][0]
        self.assertNotIn("error", kept)
        self.assertNotIn("connection_string", kept)
        self.assertEqual(out["status"], "ERROR")
        serialized = repr(out)
        for secret in ("AccessDenied", "arn:aws:iam::123/secret", "redis://u:p@h:6379"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(kept["note"], "DescribeCacheClusters 권한을 확인한다.")
        self.assertGreaterEqual(out["observation"]["transport"]["redacted_fields"], 2)

    def test_inspection_is_bounded_to_max_rows(self):
        rows = [node("%04d" % i, "ok") for i in range(obs.MAX_ROWS + 10)]
        out = obs.normalize_rows(ec(rows), "nodes", "elasticache")
        contract = out["row_status_contract"]
        self.assertEqual(contract["max_rows_inspected"], obs.MAX_ROWS)
        self.assertLessEqual(contract["inspected_rows"], obs.MAX_ROWS)
        self.assertLessEqual(len(out["rows"]), obs.MAX_ROWS)

    def test_rows_without_the_node_id_field_are_not_inspected(self):
        out = obs.normalize_rows(
            ec([{"status": "access_denied"}, {"cache_cluster_id": "cc-1",
                                              "status": "error"}]),
            "nodes", "elasticache")
        contract = out["row_status_contract"]
        self.assertEqual(contract["rows_without_node_id_field"], 2)
        self.assertEqual(contract["inspected_rows"], 0)
        self.assertEqual(contract["degraded_rows"], 0)
        self.assertEqual(out["status"], "OK")

    def test_none_node_id_rows_are_inspected_because_the_field_is_present(self):
        for reason in ("unresolved_target", "unresolved_node_dimension"):
            with self.subTest(reason=reason):
                out = obs.normalize_rows(ec([node(None, reason)]), "nodes", "elasticache")
                self.assertEqual(out["status"], "PARTIAL")
                self.assertEqual(out["row_status_contract"]["inspected_rows"], 1)
                self.assertIsNone(out["rows"][0]["cache_node_id"])

    def test_non_dict_rows_are_ignored_without_an_exception(self):
        out = obs.normalize_rows(ec([node("0001", "ok"), "access_denied", None, 3]),
                                 "nodes", "elasticache")
        self.assertEqual(out["row_status_contract"]["inspected_rows"], 1)
        self.assertEqual(out["row_status_contract"]["degraded_rows"], 0)

    def test_empty_node_list_reports_an_empty_contract(self):
        out = obs.normalize_rows(ec([]), "nodes", "elasticache")
        contract = out["row_status_contract"]
        self.assertEqual(contract["inspected_rows"], 0)
        self.assertEqual(contract["degraded_rows"], 0)
        self.assertEqual(contract["scope"], "elasticache.nodes")


if __name__ == "__main__":
    unittest.main(verbosity=2)
