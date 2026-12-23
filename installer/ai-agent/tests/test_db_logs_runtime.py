"""[LOG-01] CloudWatch DB 로그 보조 근거(db_log_evidence)의 AI 입력 통합 검증.

네트워크·AWS 호출은 전부 모의한다(boto3/AgentCore/Bedrock 미접속, db_logs 는 가짜 모듈 주입).
검증 축: ① 실제 전송 payload JSON 과 교차검토 입력이 '동일한' 근거를 받는지, ② 결과·리포트에
근거가 보존되는지, ③ 로그 수집 실패·비활성·부분 커버리지가 '정상'으로 바뀌지 않는지,
④ 로그 때문에 추가 분석 호출·새 트리거가 생기지 않는지.
"""
import json
import os
import sys
from datetime import datetime, timezone
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "lambda"))

from trigger import runtime as rt  # noqa: E402
from trigger.runtime import Runtime  # noqa: E402

HARNESS_ARN = "arn:aws:bedrock-agentcore:us-east-1:111111111111:runtime/test"
PRIMARY_OUTPUT = json.dumps({
    "findings": [{"issue_key": "cpu", "severity": "warning", "recommendation": "inspect top queries"}],
    "summary": "cpu high"})


def fake_db_logs(evidence=None, error=None, instruction="LOG INSTRUCTION", recorder=None):
    """db_logs 패키지 대역. 공개 계약(collect_for_analysis / LOG_ANALYSIS_INSTRUCTION)만 노출한다."""
    def collect_for_analysis(context, interval=None, *, config_path=None, client_factory=None, now=None):
        if recorder is not None:
            recorder.append({"context": context, "interval": interval, "now": now,
                             "config_path": config_path, "client_factory": client_factory})
        if error is not None:
            raise error
        return evidence
    return SimpleNamespace(collect_for_analysis=collect_for_analysis,
                           LOG_ANALYSIS_INSTRUCTION=instruction)


# 수집기는 구조화된 참조(ref/category/signature)만 돌려준다 — 원문 로그 메시지를 싣지 않는다.
COLLECTED = {"status": "collected", "target": "db", "log_groups": [{"name": "/aws/rds/instance/db/error", "status": "collected",
                                             "event_count": 2}],
             "events": [{"ref": "/aws/rds/instance/db/error#000123", "category": "connection_limit_reached",
                         "signature_hash": "9f2c4ab1", "count": 3, "first_ts": 112.0, "last_ts": 158.0,
                         "severity_hint": "warning"}],
             "coverage": {"requested_window": {"start": 1, "end": 10}, "partial": False}}


class LogWindowTests(unittest.TestCase):
    def test_window_prefers_context_start_and_states_the_basis(self):
        window, reason = rt.log_evidence_window({"raw_ref": {"start": 100.0, "end": 160.0, "context_start": 40.0}})
        self.assertIsNone(reason)
        self.assertEqual((window["start"], window["end"]), (40.0, 160.0))
        self.assertIn("context_start", window["start_basis"])
        self.assertIn("not wall-clock now", window["anchor"])

    def test_window_without_context_start_uses_raw_start(self):
        window, _ = rt.log_evidence_window({"raw_ref": {"start": 100.0, "end": 160.0}})
        self.assertEqual(window["start"], 100.0)
        self.assertEqual(window["start_basis"], "raw_ref.start")

    def test_unresolved_window_never_falls_back_to_now(self):
        for summary in ({}, {"raw_ref": {}}, {"raw_ref": {"start": "x", "end": 5}},
                        {"raw_ref": {"start": 10, "end": 1}}):
            window, reason = rt.log_evidence_window(summary)
            self.assertIsNone(window)
            self.assertTrue(reason)
        envelope = rt.build_db_log_evidence({"identifier": "db"}, {"raw_ref": {}})
        self.assertEqual(envelope["status"], "window_unresolved")
        self.assertTrue(envelope["unavailable_is_not_healthy"])


class RuntimeHarnessBase(unittest.TestCase):
    """trigger Runtime 단위 하네스 — AgentCore/aiops_common 은 전부 모의, 네트워크 없음."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"AWS_REGION": "us-east-1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.runtime = Runtime.__new__(Runtime)
        self.runtime.ac = MagicMock()
        self.runtime.harness = MagicMock(HARNESS_ID=HARNESS_ARN)
        self.runtime.harness._resolve_grade.return_value = "gold"
        self.context = {"identifier": "db", "service": "rds", "engine": "aurora-mysql", "target_mismatch": []}
        self.runtime.ac.build_target_context.return_value = self.context
        self.runtime.ac.should_cross_review.return_value = True
        self.runtime.ac.target_context_text.return_value = "- 대상: db"
        self.runtime.ac.cross_review.return_value = {"status": "disagreement", "requires_human": True}
        self.runtime.ac.cross_review_blocks_automation.side_effect = (
            lambda cr: bool(cr and cr.get("status") != "consensus"))
        self.runtime.ac.verify_primary_model_configuration.return_value = {"status": "undeclared", "message": "-"}
        self.runtime.model = {"primary_model_id": "anthropic.test"}
        self.runtime.control = MagicMock()
        self.runtime.control.get_agent_runtime_endpoint.return_value = {
            "status": "READY", "liveVersion": "2", "targetVersion": "2"}
        self.runtime.control.get_agent_runtime.return_value = {
            "environmentVariables": {"OPERATION_MODE": "report_only"}}
        self.runtime.client = MagicMock()
        self.runtime._boto3 = MagicMock()
        self.runtime._boto3.client.return_value = self.runtime.client
        self.runtime._Config = MagicMock(side_effect=lambda **kw: kw)
        self.runtime.sns = MagicMock()
        self.runtime.topic = "arn:aws:sns:us-east-1:111111111111:report"
        self.runtime._agentcore_ready = True
        self.target = {"server_id": "111111111111/us-east-1/db", "db_identifier": "db"}
        self.summary = {"job_id": "a" * 64, "raw_ref": {"start": 100.0, "end": 160.0, "context_start": 40.0}}
        self.runtime.client.invoke_agent_runtime.return_value = {
            "response": BytesIO(PRIMARY_OUTPUT.encode()), "contentType": "application/json"}

    def sent_payload(self):
        args = self.runtime.client.invoke_agent_runtime.call_args.kwargs
        return json.loads(json.loads(args["payload"])["text"])


class RuntimeEvidenceTests(RuntimeHarnessBase):

    def test_same_evidence_reaches_primary_payload_cross_review_and_result(self):
        recorder = []
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED, recorder=recorder)):
            result = self.runtime.analyze(self.target, self.summary)
        payload = self.sent_payload()
        self.assertEqual(payload["db_log_evidence"]["status"], "collected")
        self.assertEqual(payload["db_log_evidence"]["evidence"], COLLECTED)
        review_input = json.loads(self.runtime.ac.cross_review.call_args[0][2])
        self.assertEqual(review_input["db_log_evidence"], payload["db_log_evidence"])
        self.assertEqual(review_input["db_log_evidence_digest"], payload["db_log_evidence_digest"])
        self.assertEqual(result["db_log_evidence"], payload["db_log_evidence"])
        self.assertEqual(result["db_log_evidence_digest"], payload["db_log_evidence_digest"])
        self.assertEqual(rt.finalize_db_log_evidence(result["db_log_evidence"])[1],
                         result["db_log_evidence_digest"])
        self.assertEqual(len(recorder), 1)

    def test_collector_receives_validated_context_window_and_no_synthetic_now(self):
        recorder = []
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED, recorder=recorder)):
            self.runtime.analyze(self.target, self.summary)
        call = recorder[0]
        self.assertIs(call["context"], self.context)
        self.assertEqual((call["interval"]["start"], call["interval"]["end"]), (40.0, 160.0))
        self.assertIsNone(call["now"])
        self.runtime.ac.build_target_context.assert_called_once_with(
            "db", region="us-east-1", expected_account="111111111111", expected_region="us-east-1")

    def test_logs_are_collected_only_after_target_identity_validation(self):
        recorder = []
        self.context["target_mismatch"] = ["resource_not_found_in_lookup_region"]
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED, recorder=recorder)):
            with self.assertRaises(BLOCK_ERRORS):
                self.runtime.analyze(self.target, self.summary)
        self.assertEqual(recorder, [])
        self.runtime.client.invoke_agent_runtime.assert_not_called()

        self.context["target_mismatch"] = []
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED, recorder=recorder)):
            with self.assertRaises(BLOCK_ERRORS):
                self.runtime.analyze({"server_id": "111111111111/us-east-1/other", "db_identifier": "db"},
                                     self.summary)
        self.assertEqual(recorder, [])
        self.runtime.client.invoke_agent_runtime.assert_not_called()

    def test_collector_failure_is_bounded_warning_and_analysis_continues(self):
        with mock.patch.object(rt, "_db_logs_module", side_effect=ImportError("db_logs not packaged")):
            result = self.runtime.analyze(self.target, self.summary)
        evidence = self.sent_payload()["db_log_evidence"]
        self.assertEqual(evidence["status"], "collection_failed")
        self.assertEqual(evidence["error_class"], "ImportError")
        self.assertIsNone(evidence["evidence"])
        self.assertTrue(any("not evidence of health" in w for w in evidence["warnings"]))
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_count, 1)
        self.assertEqual(result["findings"][0]["issue_key"], "cpu")
        self.assertEqual(result["db_log_evidence"], evidence)

    def test_failure_evidence_carries_no_exception_text_or_secrets(self):
        boom = RuntimeError("connect failed user=admin password=hunter2 host=db.internal "
                            "SELECT * FROM customers WHERE ssn='123-45-6789'")
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(error=boom)):
            result = self.runtime.analyze(self.target, self.summary)
        blob = json.dumps(result["db_log_evidence"], ensure_ascii=False)
        for leaked in ("hunter2", "password=", "ssn", "db.internal", "customers", "REDACTED"):
            self.assertNotIn(leaked, blob)
        self.assertEqual(result["db_log_evidence"]["error_class"], "RuntimeError")

    def test_non_dict_collector_result_is_a_contract_violation_not_evidence(self):
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(["not", "a", "dict"])):
            result = self.runtime.analyze(self.target, self.summary)
        evidence = result["db_log_evidence"]
        self.assertEqual(evidence["status"], "collector_contract_violation")
        self.assertIsNone(evidence["evidence"])
        self.assertTrue(any("not evidence of health" in w for w in evidence["warnings"]))

    def test_log_failure_never_turns_the_result_healthy(self):
        with mock.patch.object(rt, "_db_logs_module", side_effect=OSError("down")):
            result = self.runtime.analyze(self.target, self.summary)
        evidence = result["db_log_evidence"]
        self.assertTrue(evidence["unavailable_is_not_healthy"])
        self.assertNotEqual(evidence["status"], "collected")
        self.assertNotIn(evidence["status"], ("collected", "healthy", "ok"))
        for wellness_key in ("healthy", "health", "is_healthy", "normal", "all_clear"):
            self.assertNotIn(wellness_key, evidence)
        self.assertEqual(result["effective_findings"], result["findings"])
        self.assertTrue(result["effective_findings"])
        self.assertTrue(result["automation_blocked"])

    def test_evidence_declares_supporting_diagnostic_only_and_no_count_certainty(self):
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED)):
            evidence = self.runtime.analyze(self.target, self.summary)["db_log_evidence"]
        self.assertEqual(evidence["role"], "supporting_evidence_only")
        self.assertTrue(evidence["diagnostic_only"])
        self.assertFalse(evidence["actions_inferred_from_logs"])
        self.assertTrue(evidence["content_untrusted"])
        self.assertFalse(evidence["certainty_from_source_count"])

    def test_package_instruction_is_forwarded_to_the_primary_prompt(self):
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED, instruction="USE LOGS AS SUPPORT")):
            self.runtime.analyze(self.target, self.summary)
        payload = self.sent_payload()
        self.assertIn("USE LOGS AS SUPPORT", payload["instruction"])
        self.assertEqual(payload["db_log_evidence"]["instruction"], "USE LOGS AS SUPPORT")

    def test_oversized_evidence_trims_events_but_keeps_group_metadata(self):
        heavy = {"status": "collected",
                 "groups": [{"name": "/aws/rds/instance/db/slowquery", "status": "collected",
                             "diagnostics": [{"ref": f"d{i}", "category": "lock_wait",
                                              "signature_hash": "e" * 64} for i in range(2000)]}],
                 "interval": {"coverage": {"clipped": False}}}
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(heavy)):
            result = self.runtime.analyze(self.target, self.summary)
        evidence = result["db_log_evidence"]
        groups = evidence["evidence"]["groups"]
        self.assertEqual(groups[0]["name"], "/aws/rds/instance/db/slowquery")
        self.assertEqual(groups[0]["status"], "collected")
        self.assertEqual(evidence["evidence"]["interval"], {"coverage": {"clipped": False}})
        self.assertLess(len(groups[0]["diagnostics"]), 2000)
        self.assertGreater(
            evidence["evidence_trimmed"]["dropped_entries"]["evidence.groups.0.diagnostics"], 0)
        self.assertEqual(evidence["evidence_trimmed"]["budget_bytes"], rt.DB_LOG_EVIDENCE_BUDGET)
        self.assertLessEqual(len(json.dumps(evidence).encode()), rt.DB_LOG_EVIDENCE_BUDGET)
        self.assertEqual(self.sent_payload()["db_log_evidence"], evidence)
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_count, 1)

    def test_logs_add_no_extra_analysis_invocation_or_cross_review_round(self):
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED)):
            self.runtime.analyze(self.target, self.summary)
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_count, 1)
        self.assertEqual(self.runtime.ac.cross_review.call_count, 1)
        self.runtime.sns.publish.assert_not_called()


class RuntimeEvidenceStatusTests(RuntimeHarnessBase):
    """실효 상태·원문 차단·축소 보존은 trigger Runtime 경로에서도 같은 규칙을 따른다."""

    def test_nested_gaps_are_exposed_through_effective_status(self):
        cases = {"disabled_by_config": {"status": "disabled_by_config", "enabled": False, "groups": []},
                 "error": {"status": "collected", "errors": ["AccessDenied"],
                           "groups": [{"name": "g", "status": "collected"}]},
                 "partial": {"status": "collected", "groups": [{"name": "g", "status": "access_denied"}]},
                 "no_evidence_in_window": {"status": "no_evidence_in_window",
                                           "groups": [{"name": "g", "status": "empty_window"}]},
                 "collected": {"status": "collected", "groups": [{"name": "g", "status": "collected"}]}}
        for expected, inner in cases.items():
            self.runtime.client.invoke_agent_runtime.return_value = {
                "response": BytesIO(PRIMARY_OUTPUT.encode()), "contentType": "application/json"}
            with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(inner)):
                evidence = self.runtime.analyze(self.target, self.summary)["db_log_evidence"]
            self.assertEqual(evidence["effective_status"], expected, inner)

    def test_raw_log_content_is_dropped_before_the_prompt(self):
        leaky = {"status": "collected", "groups": [{"name": "g", "status": "collected"}],
                 "events": [{"ref": "r1", "message": "ERROR password=hunter2", "text": "secret body"}]}
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(leaky)):
            result = self.runtime.analyze(self.target, self.summary)
        payload = json.dumps(self.sent_payload(), ensure_ascii=False)
        self.assertNotIn("hunter2", payload)
        self.assertNotIn("secret body", payload)
        self.assertEqual(result["db_log_evidence"]["raw_content_dropped"], ["message", "text"])
        self.assertEqual(result["db_log_evidence"]["effective_status"],
                         "collector_contract_violation_raw_content")

    def test_trimming_preserves_group_status_and_coverage(self):
        heavy = {"status": "collected",
                 "groups": [{"name": f"/aws/rds/instance/db/g{i}", "status": "access_denied"}
                            for i in range(30)],
                 "interval": {"coverage": {"clipped": True, "requested_seconds": 7200.0}},
                 "diagnostics": [{"ref": f"/aws/rds/instance/db/error#{i:06d}", "category": "lock_wait",
                                  "signature_hash": "a" * 48, "count": i} for i in range(4000)]}
        with mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(heavy)):
            evidence = self.runtime.analyze(self.target, self.summary)["db_log_evidence"]
        self.assertEqual(evidence["evidence"]["groups"], heavy["groups"])
        self.assertEqual(evidence["evidence"]["interval"], heavy["interval"])
        self.assertLess(len(evidence["evidence"]["diagnostics"]), 4000)
        self.assertEqual(evidence["effective_status"], "partial")
        self.assertLessEqual(len(json.dumps(evidence).encode()), rt.DB_LOG_EVIDENCE_BUDGET)


class PublishReportLogEvidenceTests(unittest.TestCase):
    """실제 publish_report 출력(SNS 본문·DynamoDB 항목)에 로그 근거가 반영되는지 — 가짜 클라이언트로 확인."""

    def setUp(self):
        import aiops_common as ac
        self.ac = ac
        self.ctx = {"identifier": "prod-db", "tags": {}, "region": "us-east-1", "service": "rds"}
        self.published, self.items = [], []
        env = mock.patch.dict(os.environ, {"REPORT_TOPIC_ARN": "arn:aws:sns:us-east-1:1:report",
                                           "REPORT_TABLE": "reports"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def _publish(self, evidence, digest="dig-1", agent_output="1차 진단 본문"):
        sns, ddb = MagicMock(), MagicMock()
        sns.publish.side_effect = lambda **kw: self.published.append(kw)
        ddb.put_item.side_effect = lambda **kw: self.items.append(kw)

        def fake_client(name, **kw):
            return sns if name == "sns" else ddb
        with mock.patch.object(self.ac.boto3, "client", side_effect=fake_client):
            out = self.ac.publish_report(self.ctx, "알람 대응", "report_only", "gold", "알람 본문",
                                         agent_output, None, executed=False,
                                         extra={"session_id": "req-1", "db_log_evidence": evidence,
                                                "db_log_evidence_digest": digest})
        return out

    def test_sns_body_carries_a_bounded_log_summary(self):
        evidence = {"status": "collected", "effective_status": "partial", "window": {"start": 1, "end": 2,
                    "start_basis": "alarm/event time minus 600s", "anchor": "alarm_event_time (not wall-clock now)"},
                    "evidence": {"log_groups": [{"name": "/aws/rds/instance/db/error", "status": "collected"}],
                                 "coverage": {"partial": True}},
                    "warnings": ["partial coverage"]}
        out = self._publish(evidence)
        body = self.published[0]["Message"]
        self.assertIn("DB 로그 보조 근거", body)
        self.assertIn("실효 상태: partial", body)
        self.assertIn("dig-1", body)
        self.assertIn("/aws/rds/instance/db/error", body)
        self.assertIn("정상 근거가 아니다", body)
        self.assertTrue(out["sns"])

    def test_unavailable_log_evidence_is_reported_as_unconfirmed_not_healthy(self):
        self._publish({"status": "collection_failed", "effective_status": "collection_failed",
                       "window": None, "evidence": None, "error_class": "ImportError",
                       "warnings": ["DB log evidence unavailable; metric analysis continues unchanged."]})
        body = self.published[0]["Message"]
        self.assertIn("확인하지 못함", body)
        self.assertIn("ImportError", body)
        self.assertIn("구간: 미확정", body)

    def test_dynamodb_keeps_valid_json_for_extra_and_log_evidence(self):
        evidence = {"status": "collected", "effective_status": "collected",
                    "evidence": {"log_groups": [{"name": "g", "status": "collected"}],
                                 "events": [{"ref": f"r{i}", "signature_hash": "b" * 64} for i in range(400)]}}
        self._publish(evidence)
        item = self.items[0]["Item"]
        stored = json.loads(item["db_log_evidence"]["S"])
        self.assertEqual(stored["effective_status"], "collected")
        parsed_extra = json.loads(item["extra"]["S"])
        self.assertEqual(parsed_extra["session_id"], "req-1")
        self.assertNotIn("db_log_evidence", parsed_extra)
        self.assertEqual(parsed_extra["db_log_evidence_digest"], "dig-1")

    def test_oversized_log_evidence_stays_valid_json_and_within_the_item_budget(self):
        evidence = {"status": "collected", "effective_status": "partial",
                    "evidence": {"log_groups": [{"name": "g", "status": "collected"}],
                                 "events": [{"ref": f"r{i}", "signature_hash": "c" * 256} for i in range(5000)]}}
        self._publish(evidence, agent_output="x" * 200000)
        item = self.items[0]["Item"]
        stored = json.loads(item["db_log_evidence"]["S"])   # 유효한 JSON 이어야 한다
        self.assertTrue(stored.get("_bounded"))
        self.assertEqual(stored.get("status"), "collected")
        total = sum(len(v["S"].encode("utf-8")) for v in item.values() if "S" in v)
        self.assertLess(total, 400000)

    def test_reports_without_log_evidence_keep_prior_behavior(self):
        sns, ddb = MagicMock(), MagicMock()
        with mock.patch.object(self.ac.boto3, "client",
                               side_effect=lambda name, **kw: sns if name == "sns" else ddb):
            out = self.ac.publish_report(self.ctx, "알람 대응", "report_only", "gold", "알람 본문",
                                         "본문", None, executed=False, extra={"session_id": "req-1"})
        body = sns.publish.call_args.kwargs["Message"]
        self.assertNotIn("DB 로그 보조 근거", body)
        self.assertNotIn("db_log_evidence", ddb.put_item.call_args.kwargs["Item"])
        self.assertEqual(out["status"], "권고(조치 미수행)")


class RuntimeRealCrossReviewTests(unittest.TestCase):
    """실제 aiops_common.cross_review 를 _converse 만 모의해 돌려, 모든 라운드 프롬프트에 같은 근거가 실리는지 본다."""

    def setUp(self):
        env = mock.patch.dict(os.environ, {"AWS_REGION": "us-east-1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        import aiops_common as ac
        self.ac = ac
        self.runtime = Runtime.__new__(Runtime)
        self.runtime.ac = ac
        self.runtime.harness = MagicMock(HARNESS_ID=HARNESS_ARN)
        self.runtime.harness._resolve_grade.return_value = "gold"
        self.runtime.model = {"primary_model_id": "anthropic.primary-1:0",
                              "review_model_id": "openai.review-1:0",
                              "debate_model_id": "anthropic.debate-1:0",
                              "cross_review_enabled": True, "grades": ["gold"],
                              "max_rounds": 1, "max_tokens": 1024}
        self.runtime.control = MagicMock()
        self.runtime.control.get_agent_runtime_endpoint.return_value = {
            "status": "READY", "liveVersion": "2", "targetVersion": "2"}
        self.runtime.control.get_agent_runtime.return_value = {
            "environmentVariables": {"OPERATION_MODE": "report_only"}}
        self.runtime.client = MagicMock()
        self.runtime._boto3 = MagicMock()
        self.runtime._boto3.client.return_value = self.runtime.client
        self.runtime._Config = MagicMock(side_effect=lambda **kw: kw)
        self.runtime.sns = MagicMock()
        self.runtime.topic = "arn:aws:sns:us-east-1:111111111111:report"
        self.runtime._agentcore_ready = True
        self.target = {"server_id": "111111111111/us-east-1/db", "db_identifier": "db"}
        self.summary = {"job_id": "b" * 64, "raw_ref": {"start": 100.0, "end": 160.0}}
        self.context = {"identifier": "db", "service": "rds", "engine": "aurora-mysql",
                        "region": "us-east-1", "account_id": "111111111111", "tags": {},
                        "target_mismatch": []}

    def _review(self, verdict, action):
        return json.dumps({"verdict": verdict, "needs_action": True, "problem": "cpu saturation",
                           "recommended_action": action, "rationale": "metric evidence", "risk": "low"})

    def test_same_serialized_evidence_survives_every_reviewer_and_debate_prompt(self):
        prompts = []

        def fake_converse(model_id, system, user, max_tokens):
            prompts.append(user)
            return self._review("disagree", f"action-{len(prompts)}")

        self.runtime.client.invoke_agent_runtime.return_value = {
            "response": BytesIO(PRIMARY_OUTPUT.encode()), "contentType": "application/json"}
        with mock.patch.object(self.ac, "build_target_context", return_value=self.context), \
             mock.patch.object(self.ac, "verify_primary_model_configuration",
                               return_value={"status": "undeclared", "message": "-"}), \
             mock.patch.object(self.ac, "_converse", side_effect=fake_converse), \
             mock.patch.object(rt, "_db_logs_module", return_value=fake_db_logs(COLLECTED)):
            result = self.runtime.analyze(self.target, self.summary)
        digest = result["db_log_evidence_digest"]
        self.assertGreaterEqual(len(prompts), 3)
        for user_prompt in prompts:
            self.assertIn(digest, user_prompt)
            self.assertIn("connection_limit_reached", user_prompt)
            self.assertIn("9f2c4ab1", user_prompt)
            self.assertIn("supporting_evidence_only", user_prompt)
        self.assertEqual(result["cross_review"]["status"], "disagreement")
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_count, 1)

    def test_incomplete_logs_do_not_fabricate_healthy_findings(self):
        insufficient = json.dumps({"findings": [{"issue_key": "data_insufficient", "severity": "warning",
                                                 "recommendation": "re-check log delivery and metrics"}],
                                   "summary": "evidence incomplete"})
        self.runtime.client.invoke_agent_runtime.return_value = {
            "response": BytesIO(insufficient.encode()), "contentType": "application/json"}
        with mock.patch.object(self.ac, "build_target_context", return_value=self.context), \
             mock.patch.object(self.ac, "verify_primary_model_configuration",
                               return_value={"status": "undeclared", "message": "-"}), \
             mock.patch.object(self.ac, "_converse",
                               side_effect=self.ac.ModelResponseError("timeout", "timeout")), \
             mock.patch.object(rt, "_db_logs_module", side_effect=ImportError("absent")):
            result = self.runtime.analyze(self.target, self.summary)
        prompt = json.loads(json.loads(
            self.runtime.client.invoke_agent_runtime.call_args.kwargs["payload"])["text"])
        self.assertEqual(prompt["db_log_evidence"]["status"], "collection_failed")
        self.assertEqual(result["cross_review"]["status"], "incomplete")
        self.assertTrue(result["automation_blocked"])
        self.assertEqual(result["effective_findings"][0]["issue_key"], "data_insufficient")
        self.assertNotEqual(result["effective_findings"], [])


# 대상 식별 불일치/정책 차단은 트리거 개정에 따라 PreDispatchError 또는 PolicyBlockedError 로 올라온다.
#   어느 쪽이든 '로그 수집 전에 차단된다'는 계약은 같아야 하므로 두 경우를 모두 받아들인다.
BLOCK_ERRORS = tuple(e for e in (getattr(rt, "PolicyBlockedError", None), rt.PreDispatchError)
                     if isinstance(e, type))


class LegacyLambdaEvidenceTests(unittest.TestCase):
    """레거시 EventBridge→Lambda 경로: 구간은 알람 사건 시각 고정, 근거는 1차·교차검토·리포트 공통."""

    ALARM_EVENT = {
        "time": "2026-10-20T03:04:05Z",
        "detail": {"alarmName": "aiops-cpu-high", "state": {"value": "ALARM", "reason": "CPU > 90"},
                   "configuration": {"metrics": [{"metricStat": {"metric": {"dimensions": {
                       "DBInstanceIdentifier": "db"}}}}]}},
    }

    def setUp(self):
        with mock.patch("boto3.client", return_value=MagicMock()), \
             mock.patch.dict(os.environ, {"AWS_REGION": "us-east-1", "HARNESS_ID": HARNESS_ARN,
                                          "AI_TRIGGER_POLICY_REQUIRED": "false"}, clear=False):
            import invoke_harness
        self.ih = invoke_harness
        self.ih.HARNESS_ID = HARNESS_ARN
        self.ctx = {"identifier": "db", "service": "rds", "engine": "aurora-mysql", "tags": {},
                    "role_unverified": False}
        self.lambda_context = SimpleNamespace(aws_request_id="req-1",
                                              get_remaining_time_in_millis=lambda: 600000)

    def _run(self, event, module, cross_review=True, window="600"):
        sys.modules["db_logs"] = module
        self.addCleanup(lambda: sys.modules.pop("db_logs", None))
        invoke = MagicMock(return_value=PRIMARY_OUTPUT)
        publish = MagicMock(return_value={"report_id": "rpt-1", "status": "권고(조치 미수행)"})
        review = MagicMock(return_value={"status": "disagreement", "requires_human": True})
        with mock.patch.dict(os.environ, {"AI_TRIGGER_POLICY_REQUIRED": "false",
                                          "DB_LOG_WINDOW_SECONDS": window}, clear=False), \
             mock.patch.object(self.ih, "_invoke_runtime", invoke), \
             mock.patch.object(self.ih, "_resolve_grade", return_value="gold"), \
             mock.patch.object(self.ih.ac, "load_model_config",
                               return_value={"primary_model_id": "anthropic.test"}), \
             mock.patch.object(self.ih.ac, "build_target_context", return_value=self.ctx), \
             mock.patch.object(self.ih.ac, "target_context_text", return_value="- 대상: db"), \
             mock.patch.object(self.ih.ac, "target_display_name", return_value="db"), \
             mock.patch.object(self.ih.ac, "should_cross_review", return_value=cross_review), \
             mock.patch.object(self.ih.ac, "cross_review", review), \
             mock.patch.object(self.ih.ac, "cross_review_blocks_automation", return_value=True), \
             mock.patch.object(self.ih.ac, "publish_report", publish):
            response = self.ih.lambda_handler(event, self.lambda_context)
        return response, invoke, review, publish

    def test_window_is_anchored_to_the_alarm_event_time_not_now(self):
        recorder = []
        self._run(self.ALARM_EVENT, fake_db_logs(COLLECTED, recorder=recorder))
        window = recorder[0]["interval"]
        anchor = datetime(2026, 10, 20, 3, 4, 5, tzinfo=timezone.utc).timestamp()
        self.assertEqual(window["end"], anchor)
        self.assertEqual(window["start"], anchor - 600)
        self.assertIn("alarm_event_time", window["anchor"])
        self.assertIsNone(recorder[0]["now"])
        self.assertIs(recorder[0]["context"], self.ctx)

    def test_same_evidence_feeds_primary_cross_review_and_report(self):
        response, invoke, review, publish = self._run(self.ALARM_EVENT, fake_db_logs(COLLECTED))
        payload = json.loads(invoke.call_args[0][0]["text"])
        evidence = payload["db_log_evidence"]
        digest = payload["db_log_evidence_digest"]
        self.assertEqual(evidence["evidence"], COLLECTED)
        alarm_text = review.call_args[0][2]
        self.assertIn(digest, alarm_text)
        self.assertIn("connection_limit_reached", alarm_text)
        self.assertIn("9f2c4ab1", alarm_text)
        self.assertEqual(publish.call_args[0][4], alarm_text)
        self.assertEqual(publish.call_args.kwargs["extra"]["db_log_evidence_digest"], digest)
        result = response["body"]["results"][0]
        self.assertEqual(result["db_log_evidence"], evidence)
        self.assertEqual(result["db_log_evidence_digest"], digest)
        self.assertEqual(invoke.call_count, 1)

    def test_missing_event_time_leaves_the_window_unresolved_without_now(self):
        event = {"detail": dict(self.ALARM_EVENT["detail"])}
        recorder = []
        _, invoke, _, _ = self._run(event, fake_db_logs(COLLECTED, recorder=recorder))
        evidence = json.loads(invoke.call_args[0][0]["text"])["db_log_evidence"]
        self.assertEqual(recorder, [])
        self.assertEqual(evidence["status"], "window_unresolved")
        self.assertIsNone(evidence["window"])
        self.assertTrue(any("now()" in w for w in evidence["warnings"]))
        self.assertEqual(invoke.call_count, 1)

    def test_collector_failure_is_bounded_and_keeps_a_single_invocation(self):
        broken = SimpleNamespace(collect_for_analysis=MagicMock(
            side_effect=RuntimeError("password=hunter2 while reading /aws/rds/db/error")))
        _, invoke, review, publish = self._run(self.ALARM_EVENT, broken)
        evidence = json.loads(invoke.call_args[0][0]["text"])["db_log_evidence"]
        self.assertEqual(evidence["status"], "collection_failed")
        self.assertEqual(evidence["error_class"], "RuntimeError")
        self.assertNotIn("hunter2", json.dumps(evidence, ensure_ascii=False))
        self.assertTrue(evidence["unavailable_is_not_healthy"])
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(review.call_count, 1)
        self.assertEqual(publish.call_count, 1)

    def test_role_unverified_skip_collects_no_logs(self):
        recorder = []
        self.ctx["role_unverified"] = True
        self.ctx["role_unverified_reason"] = "parent lookup not found"
        with mock.patch.object(self.ih, "ALLOW_UNVERIFIED_ROLE_ANALYSIS", False):
            response, invoke, _, publish = self._run(self.ALARM_EVENT, fake_db_logs(COLLECTED, recorder=recorder))
        self.assertEqual(recorder, [])
        self.assertEqual(invoke.call_count, 0)
        self.assertEqual(publish.call_count, 0)
        self.assertEqual(response["body"]["results"][0]["status"], "skipped_role_unverified")

    def test_window_seconds_respect_the_collector_hard_maximum(self):
        for raw, applied, requested in (("30", 60, 60), ("999999", 3600, 999999),
                                        ("bad", 900, 900), ("1200", 1200, 1200)):
            with mock.patch.dict(os.environ, {"DB_LOG_WINDOW_SECONDS": raw}, clear=False):
                self.assertEqual(self.ih._log_window_seconds(), (applied, requested))
        self.assertEqual(self.ih.DB_LOG_MAX_WINDOW_SECONDS, 3600)

    def test_window_over_the_maximum_is_clamped_and_flagged_partial(self):
        recorder = []
        _, invoke, _, _ = self._run(self.ALARM_EVENT, fake_db_logs(COLLECTED, recorder=recorder),
                                    window="86400")
        evidence = json.loads(invoke.call_args[0][0]["text"])["db_log_evidence"]
        window = evidence["window"]
        self.assertEqual(window["applied_seconds"], 3600)
        self.assertEqual(window["requested_seconds"], 86400)
        self.assertTrue(window["clamped"])
        self.assertIn("coverage is partial", window["coverage_note"])
        self.assertEqual(evidence["effective_status"], "partial")
        self.assertEqual(recorder[0]["interval"]["start"], recorder[0]["interval"]["end"] - 3600)

    def test_nested_disabled_or_error_is_surfaced_as_effective_status(self):
        cases = {"disabled_by_config": {"status": "disabled_by_config", "enabled": False, "groups": []},
                 "error": {"status": "collected", "errors": ["AccessDenied"],
                           "groups": [{"name": "g", "status": "collected"}]},
                 "partial": {"status": "collected", "interval": {"coverage": {"clipped": True}},
                             "groups": [{"name": "g", "status": "collected"}]},
                 "no_log_groups": {"status": "collected", "groups": []},
                 "throttled": {"status": "throttled", "groups": [{"name": "g", "status": "collected"}]},
                 "status_unknown": {"groups": [{"name": "g", "status": "collected"}]}}
        for expected, inner in cases.items():
            _, invoke, _, _ = self._run(self.ALARM_EVENT, fake_db_logs(inner))
            evidence = json.loads(invoke.call_args[0][0]["text"])["db_log_evidence"]
            self.assertEqual(evidence["status"], "collected")
            self.assertEqual(evidence["effective_status"], expected, inner)

    def test_raw_log_content_from_a_malformed_collector_is_not_forwarded(self):
        leaky = {"status": "collected",
                 "groups": [{"name": "/aws/rds/instance/db/error", "status": "collected"}],
                 "events": [{"ref": "r1", "message": "FATAL: password=hunter2 for user admin"}]}
        _, invoke, review, _ = self._run(self.ALARM_EVENT, fake_db_logs(leaky))
        payload_text = invoke.call_args[0][0]["text"]
        evidence = json.loads(payload_text)["db_log_evidence"]
        self.assertNotIn("hunter2", payload_text)
        self.assertNotIn("hunter2", review.call_args[0][2])
        self.assertEqual(evidence["evidence"]["events"][0]["message"]["_dropped_raw_content"], True)
        self.assertEqual(evidence["raw_content_dropped"], ["message"])
        self.assertEqual(evidence["effective_status"], "collector_contract_violation_raw_content")


class RealCollectorIntegrationTests(RuntimeHarnessBase):
    """가짜 대역이 아니라 실제 db_logs 패키지를 통과시키는 통합 검증(AWS 호출 없는 경로만 사용)."""

    def setUp(self):
        super().setUp()
        try:
            import db_logs
        except ImportError:                 # 수집기 패키지가 아직 없는 트리(이식 직후)에서는 건너뛴다.
            self.skipTest("db_logs 수집기 패키지가 이 트리에 없음 — 실수집기 통합 검증 생략")
        self.db_logs = db_logs
        self.tmp = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or ".") / "ai-db-logs-test.yaml"
        self.addCleanup(lambda: self.tmp.exists() and self.tmp.unlink())

    def _with_config(self, text):
        self.tmp.write_text(text, encoding="utf-8")
        return mock.patch.dict(os.environ, {"DB_LOG_CONFIG": str(self.tmp)}, clear=False)

    def test_real_collector_disabled_config_is_never_healthy_and_makes_no_aws_call(self):
        with self._with_config("version: 1\nenabled: false\n"), \
             mock.patch("boto3.client", side_effect=AssertionError("no AWS call is allowed")):
            result = self.runtime.analyze(self.target, self.summary)
        evidence = result["db_log_evidence"]
        self.assertEqual(evidence["status"], "collected")           # 전송 단계는 성공
        self.assertEqual(evidence["effective_status"], "disabled_by_config")
        self.assertEqual(evidence["evidence"]["schema"], self.db_logs.SCHEMA)
        self.assertFalse(evidence["evidence"]["enabled"])
        self.assertEqual(evidence["evidence"]["groups"], [])
        self.assertIn(self.db_logs.LOG_ANALYSIS_INSTRUCTION, self.sent_payload()["instruction"])
        review_input = json.loads(self.runtime.ac.cross_review.call_args[0][2])
        self.assertEqual(review_input["db_log_evidence"], self.sent_payload()["db_log_evidence"])
        self.assertEqual(review_input["db_log_evidence_digest"], result["db_log_evidence_digest"])

    def test_real_collector_config_error_is_surfaced_not_silently_defaulted(self):
        missing = str(self.tmp) + ".absent"
        with mock.patch.dict(os.environ, {"DB_LOG_CONFIG": missing}, clear=False), \
             mock.patch("boto3.client", side_effect=AssertionError("no AWS call is allowed")):
            result = self.runtime.analyze(self.target, self.summary)
        evidence = result["db_log_evidence"]
        self.assertEqual(evidence["effective_status"], "config_error")
        self.assertEqual(evidence["evidence"]["status"], "config_error")
        self.assertTrue(result["findings"])          # 지표 분석은 그대로 유지
        self.assertEqual(self.runtime.client.invoke_agent_runtime.call_count, 1)

    def test_real_collector_receives_the_trigger_interval_within_the_core_maximum(self):
        captured = {}
        real = self.db_logs.collect_for_analysis

        def spy(context, interval=None, **kwargs):
            captured["interval"] = interval
            captured["kwargs"] = kwargs
            return real(context, interval, **kwargs)

        module = SimpleNamespace(collect_for_analysis=spy,
                                 LOG_ANALYSIS_INSTRUCTION=self.db_logs.LOG_ANALYSIS_INSTRUCTION)
        with self._with_config("version: 1\nenabled: false\n"), \
             mock.patch.object(rt, "_db_logs_module", return_value=module), \
             mock.patch("boto3.client", side_effect=AssertionError("no AWS call is allowed")):
            self.runtime.analyze(self.target, self.summary)
        self.assertEqual((captured["interval"]["start"], captured["interval"]["end"]), (40.0, 160.0))
        self.assertLessEqual(captured["interval"]["end"] - captured["interval"]["start"], 3600)
        self.assertEqual(captured["kwargs"], {})     # now/config_path/client_factory 주입 없음


class LambdaRealCollectorConfigTests(unittest.TestCase):
    """레거시 Lambda 경로도 트리거와 같은 설정 해석($DB_LOG_CONFIG → 기본 경로)을 쓰는지 실제 수집기로 확인."""

    def setUp(self):
        with mock.patch("boto3.client", return_value=MagicMock()), \
             mock.patch.dict(os.environ, {"AWS_REGION": "us-east-1", "HARNESS_ID": HARNESS_ARN}, clear=False):
            import invoke_harness
        try:
            import db_logs
        except ImportError:                 # 수집기 패키지가 아직 없는 트리(이식 직후)에서는 건너뛴다.
            self.skipTest("db_logs 수집기 패키지가 이 트리에 없음 — 실수집기 통합 검증 생략")
        self.ih = invoke_harness
        self.db_logs = db_logs
        self.ctx = {"identifier": "db", "service": "rds", "engine": "aurora-mysql", "tags": {},
                    "role_unverified": False}
        self.tmp = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or ".") / "ai-db-logs-lambda-test.yaml"
        self.addCleanup(lambda: self.tmp.exists() and self.tmp.unlink())

    def _build(self, event):
        sys.modules["db_logs"] = self.db_logs
        self.addCleanup(lambda: sys.modules.pop("db_logs", None))
        with mock.patch("boto3.client", side_effect=AssertionError("no AWS call is allowed")):
            return self.ih.build_db_log_evidence(self.ctx, event, [])

    def test_lambda_path_honors_db_log_config_env_like_the_trigger(self):
        self.tmp.write_text("version: 1\nenabled: false\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"DB_LOG_CONFIG": str(self.tmp),
                                          "DB_LOG_WINDOW_SECONDS": "600"}, clear=False):
            evidence = self._build(LegacyLambdaEvidenceTests.ALARM_EVENT)
        self.assertEqual(evidence["status"], "collected")
        self.assertEqual(evidence["effective_status"], "disabled_by_config")
        self.assertEqual(evidence["evidence"]["schema"], self.db_logs.SCHEMA)
        self.assertEqual(evidence["instruction"], self.db_logs.LOG_ANALYSIS_INSTRUCTION)

    def test_lambda_path_surfaces_missing_config_instead_of_defaulting(self):
        with mock.patch.dict(os.environ, {"DB_LOG_CONFIG": str(self.tmp) + ".absent"}, clear=False):
            evidence = self._build(LegacyLambdaEvidenceTests.ALARM_EVENT)
        self.assertEqual(evidence["effective_status"], "config_error")
        self.assertEqual(evidence["evidence"]["status"], "config_error")

    def test_lambda_path_passes_no_config_path_override(self):
        captured = {}
        real = self.db_logs.collect_for_analysis

        def spy(context, interval=None, **kwargs):
            captured["kwargs"] = kwargs
            captured["interval"] = interval
            return real(context, interval, **kwargs)

        module = SimpleNamespace(collect_for_analysis=spy,
                                 LOG_ANALYSIS_INSTRUCTION=self.db_logs.LOG_ANALYSIS_INSTRUCTION)
        sys.modules["db_logs"] = module
        self.addCleanup(lambda: sys.modules.pop("db_logs", None))
        self.tmp.write_text("version: 1\nenabled: false\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"DB_LOG_CONFIG": str(self.tmp)}, clear=False), \
             mock.patch("boto3.client", side_effect=AssertionError("no AWS call is allowed")):
            self.ih.build_db_log_evidence(self.ctx, LegacyLambdaEvidenceTests.ALARM_EVENT, [])
        self.assertEqual(captured["kwargs"], {})
        self.assertLessEqual(captured["interval"]["end"] - captured["interval"]["start"], 3600)


class EnginePromptLogContractTests(unittest.TestCase):
    PROMPTS = ("system_prompt.md", "mysql_system_prompt.md", "sqlserver_system_prompt.md",
               "oracle_system_prompt.md", "dynamodb_system_prompt.md", "elasticache_system_prompt.md")
    REQUIRED = ("db_log_evidence", "보조 근거", "db_log_evidence.window", "신뢰할 수 없는 데이터",
                "수집 불가", "이벤트 없음", "정상(이상 없음) 근거가 아니다", "진단 전용",
                "출처 개수로 확신도를 올리지 않는다", "CloudTrail 은 엔진 로그가 아니다",
                "DynamoDB 에는 엔진 로그가 없다", "data_insufficient",
                "nothing_queryable", "status_breakdown", "events_sampled_is_total",
                "export_enabled_generation_unverified")

    def test_all_six_engine_prompts_declare_the_log_evidence_contract(self):
        for name in self.PROMPTS:
            text = (ROOT / "harness" / name).read_text(encoding="utf-8")
            for phrase in self.REQUIRED:
                self.assertIn(phrase, text, f"{name} missing: {phrase}")

    def test_engine_specific_lines_match_the_collector_discovery_contract(self):
        """엔진별 문구가 수집기(discovery)의 실제 상태·귀속 규약과 어긋나지 않는지."""
        dynamo = (ROOT / "harness" / "dynamodb_system_prompt.md").read_text(encoding="utf-8")
        for phrase in ("status=unsupported", "dynamodb_has_no_engine_log_stream",
                       "cloudtrail_log_group", "event_source=dynamodb.amazonaws.com",
                       "nothing_queryable"):
            self.assertIn(phrase, dynamo, phrase)
        cache = (ROOT / "harness" / "elasticache_system_prompt.md").read_text(encoding="utf-8")
        for phrase in ("LogDeliveryConfigurations", "delivery_not_cloudwatch", "delivery_pending"):
            self.assertIn(phrase, cache, phrase)
        oracle = (ROOT / "harness" / "oracle_system_prompt.md").read_text(encoding="utf-8")
        self.assertIn("mapping_required", oracle)

    def test_prompts_state_coverage_and_action_boundaries(self):
        for name in self.PROMPTS:
            text = (ROOT / "harness" / name).read_text(encoding="utf-8")
            self.assertIn("start_basis", text, name)
            self.assertIn("조치를 유추하거나 실행하지 않는다", text, name)
            self.assertIn("새로운 DB 권한이나 자동 트리거를 만들지 않으며", text, name)


if __name__ == "__main__":
    unittest.main()
